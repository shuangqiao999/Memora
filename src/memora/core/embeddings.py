"""轻量 Embedding 客户端 — OpenAI 兼容 /embeddings 接口。

与 llm_client 同一风格（BYOK、httpx 直连），但更精简：
- 检索路径要求低延迟，默认超时短（config.embed_timeout），仅一次重试；
- 回填路径由 worker 调用，失败抛 EmbeddingError 由任务系统记录。
"""
from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable
from typing import Any

import httpx

from ..config import config

logger = logging.getLogger(__name__)

# v0.17.6（B-M4）：embed 候选循环的总时间预算 = embed_timeout×2 + 该常数。
# 最坏情况 4 端点 × 2 轮 × embed_timeout（默认 10s）≈ 80s：embedding 服务
# 「接受连接但黑洞」时，聊天主流程被同步挂起 80 秒。预算封顶后超支抛
# EmbeddingError 走既有降级（字面检索/回填失败记录）；「连接被拒快速失败」
# 不受影响——网络层异常立即返回，预算只约束黑洞等待场景。
_BUDGET_SLACK = 5.0
# float32 最大值：json.loads 默认接受 NaN/Infinity 字面量，超范围数值
# float() 后溢出为 Inf——NaN/Inf 向量入库后 KNN 距离为 NaN，会穿过距离
# 过滤污染检索（v0.17.6 B-M3）。解析层据此拒绝非有限/超 float32 分量。
_F32_MAX = 3.4028234663852886e38


def _extract_usage(raw: Any) -> tuple[int, int]:
    """从 Embedding 响应提取 (输入 tokens, 合计 tokens)；缺失返回 (0, 0)。

    OpenAI 兼容 /embeddings 响应携带 usage.prompt_tokens / total_tokens；
    部分本地服务（如 LM Studio）不返回或全报 0——此时 tokens 记 0，
    但调用次数照常计入（见 _record）。
    """
    if not isinstance(raw, dict):
        return 0, 0
    usage = raw.get("usage")
    if not isinstance(usage, dict):
        return 0, 0

    def _int(value: Any) -> int:
        try:
            return max(0, int(value or 0))
        except (TypeError, ValueError):
            return 0

    prompt = _int(usage.get("prompt_tokens"))
    total = _int(usage.get("total_tokens")) or prompt
    return prompt, total


class EmbeddingError(Exception):
    """Embedding 调用失败（网络、HTTP 错误或响应结构异常）。"""


def _vec_components(vec: list[Any], label: str) -> list[float]:
    """把单个向量的各分量转 float 并校验有限性（v0.17.6 B-M3/B-L6）。

    三类脏数据必须在此拒绝，不能放行入库：
    - json.loads 默认接受 NaN/Infinity 字面量；
    - 超出 float32 范围的数值序列化时溢出为 Inf（_F32_MAX）；
    - float("abc") 抛裸 ValueError，破坏「失败抛 EmbeddingError」契约
      （B-L6：调用方只认 EmbeddingError）。
    NaN/Inf 向量入库后 KNN 距离为 NaN，会穿过距离过滤污染检索结果。
    """
    out: list[float] = []
    for i, x in enumerate(vec):
        try:
            f = float(x)
        except (TypeError, ValueError, OverflowError):
            raise EmbeddingError(
                f"Embedding 响应分量不是数字：{label}[{i}]={x!r}") from None
        if not math.isfinite(f):
            raise EmbeddingError(
                f"Embedding 响应分量非有限数（NaN/Inf）：{label}[{i}]={x!r}")
        if abs(f) > _F32_MAX:
            raise EmbeddingError(
                f"Embedding 响应分量超出 float32 范围（序列化将溢出为 Inf）："
                f"{label}[{i}]={x!r}")
        out.append(f)
    return out


class EmbeddingClient:

    def __init__(self, base_url: str, api_key: str = "", model: str = "",
                 timeout: float | None = None, dim: int = 0,
                 record_usage: Callable[
                     [str, str, int, int, int, int], None] | None = None):
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key or ""
        self.model = model or ""
        self.timeout = timeout if timeout is not None else config.embed_timeout
        # 用户配置的期望维度（0 = 自动探测）；与服务实际返回不符时记录警告
        self.dim = max(0, int(dim or 0))
        # 用量记录钩子（容器注入 TokenStore.record），见 LLMClient 同名字段
        self._record_usage = record_usage

    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    def _record(self, scene: str, raw: Any) -> None:
        """把每次嵌入调用交给记录器；失败只记日志不影响主流程。

        请求次数必记：服务上报非零 usage 就记真实 tokens；不上报或报 0
        时 tokens 记 0——用量页仍能看到「检索向量化 / 记忆索引」等场景
        的调用次数，避免本地服务（如 LM Studio）的嵌入消耗完全隐形。
        """
        if self._record_usage is None:
            return
        prompt, total = _extract_usage(raw)
        try:
            self._record_usage(scene, self.model, prompt, 0, total, 0)
        except Exception:  # noqa: BLE001 — 记账失败绝不影响检索/回填主流程
            logger.warning("Embedding 用量记录失败", exc_info=True)

    async def embed(self, texts: list[str],
                    scene: str = "unknown") -> list[list[float]]:
        """批量向量化；失败抛 EmbeddingError（瞬时故障自动重试一次）。

        端点顺序：OpenAI 兼容 /embeddings → Ollama 原生 /api/embed
        （单条文本时再试旧版 /api/embeddings）；响应结构宽松解析，
        见 _parse。全部端点失败时错误信息附各端点响应片段。

        v0.17.6（B-M4）：整个候选循环套总时间预算（embed_timeout×2 +
        _BUDGET_SLACK，见常量说明）——超预算抛 EmbeddingError 走既有降级，
        避免服务「接受连接但黑洞」时聊天主流程被同步挂起约 80 秒。
        """
        if not self.base_url or not self.model:
            raise EmbeddingError("未配置 Embedding 服务")
        base = self.base_url
        root = base[:-3].rstrip("/") if base.endswith("/v1") else base
        payload = {"model": self.model, "input": list(texts)}
        candidates: list[tuple[str, dict]] = [
            (f"{base}/embeddings", payload),
        ]
        # LM Studio 等服务的路由挂在 /v1 下：无 /v1 后缀时补试 {base}/v1/embeddings
        # （这类服务对未知路径常返回 200 + {"error":…}，需继续尝试下一候选）
        if not base.endswith("/v1"):
            candidates.append((f"{base}/v1/embeddings", payload))
        candidates.append((f"{root}/api/embed", payload))
        if len(texts) == 1:
            candidates.append(
                (f"{root}/api/embeddings",
                 {"model": self.model, "prompt": texts[0]}))

        budget = self.timeout * 2 + _BUDGET_SLACK
        try:
            return await asyncio.wait_for(
                self._try_candidates(candidates, texts, scene),
                timeout=budget)
        except TimeoutError:  # 3.11 起 asyncio.TimeoutError 即内建 TimeoutError
            raise EmbeddingError(
                f"Embedding 调用超时：{budget:.0f}s 总预算内无候选端点响应"
                f"（服务可能黑洞挂起）") from None

    async def _try_candidates(self, candidates: list[tuple[str, dict]],
                              texts: list[str], scene: str
                              ) -> list[list[float]]:
        """逐候选端点尝试（最多 2 轮）；成功返回向量，全部失败抛 EmbeddingError。

        由 embed 包裹总时间预算（v0.17.6 B-M4），本方法自身不处理超时；
        网络层异常（连接被拒等）立即记录并继续下一候选，快速失败不受预算影响。
        """
        failures: list[str] = []
        last_err: Exception | None = None
        for attempt in range(2):
            for url, payload in candidates:
                try:
                    async with httpx.AsyncClient(
                            timeout=httpx.Timeout(self.timeout,
                                                  connect=min(10.0, self.timeout))) as client:
                        resp = await client.post(
                            url, json=payload, headers=self._headers())
                except Exception as e:  # noqa: BLE001 — 网络层异常，可重试
                    last_err = e
                    failures.append(f"{url} 无法连接：{e}")
                    continue
                if resp.status_code != 200:
                    last_err = EmbeddingError(
                        f"Embedding 服务返回 HTTP {resp.status_code}："
                        f"{resp.text[:120]}")
                    failures.append(f"{url} HTTP {resp.status_code}：{resp.text[:80]}")
                    continue
                try:
                    raw = resp.json()
                except Exception:
                    last_err = EmbeddingError(
                        f"Embedding 响应不是合法 JSON：{resp.text[:120]}")
                    failures.append(f"{url} 响应非 JSON：{resp.text[:80]}")
                    continue
                try:
                    vecs = self._parse(raw, len(texts))
                except EmbeddingError as e:
                    last_err = e
                    failures.append(f"{url} {e}")
                    continue
                self._record(scene, raw)
                return vecs
            if attempt == 0:
                await asyncio.sleep(0.5)
        raise EmbeddingError(
            f"Embedding 调用失败：{last_err}（已试端点：{'；'.join(failures)[:300]}）"
            if len(failures) > 1 else f"Embedding 调用失败：{last_err}")

    @staticmethod
    def _parse(data, expect: int) -> list[list[float]]:
        """宽松解析多种 Embedding 响应结构，校验数量与维度一致。

        兼容：OpenAI {"data":[{"embedding":[…]}]}、Ollama 原生
        {"embeddings":[[…]]}、单条 {"embedding":[…]}、
        裸数组 [[…]] 或 [{"embedding":[…]}]。
        """
        if isinstance(data, dict) and data.get("error") not in (None, "", [], {}):
            raise EmbeddingError(f"Embedding 服务报错：{data['error']}")
        vecs: list[list[float]] | None = None
        if isinstance(data, dict):
            items = data.get("data")
            if isinstance(items, list) and items:
                items = sorted(items, key=lambda x: x.get("index", 0)
                               if isinstance(x, dict) else 0)
                vecs = []
                for i, it in enumerate(items[:expect]):
                    vec = it.get("embedding") if isinstance(it, dict) else None
                    if not isinstance(vec, list) or not vec:
                        raise EmbeddingError("Embedding 响应条目缺少 embedding 向量")
                    vecs.append(_vec_components(vec, f"data[{i}].embedding"))
            elif isinstance(data.get("embeddings"), list):
                vecs = [_vec_components(v, f"embeddings[{i}]")
                        for i, v in enumerate(data["embeddings"][:expect])]
            elif isinstance(data.get("embedding"), list):
                vecs = [_vec_components(data["embedding"], "embedding")]
        elif isinstance(data, list):
            if data and all(isinstance(v, list) for v in data):
                vecs = [_vec_components(v, f"data[{i}]")
                        for i, v in enumerate(data[:expect])]
            elif data and all(isinstance(it, dict)
                              and isinstance(it.get("embedding"), list)
                              for it in data):
                vecs = [_vec_components(it["embedding"], f"data[{i}].embedding")
                        for i, it in enumerate(data[:expect])]
        if vecs is None:
            raise EmbeddingError(f"Embedding 响应结构无法识别：{str(data)[:160]}")
        if len(vecs) != expect:
            raise EmbeddingError(
                f"Embedding 响应数量不符：期望 {expect} 条，实际 {len(vecs)} 条")
        if len({len(v) for v in vecs}) != 1:
            raise EmbeddingError("Embedding 响应向量维度不一致")
        return vecs

    async def test_connection(self) -> tuple[bool, str, int]:
        """连通性测试，返回 (成功与否, 说明, 向量维度)。"""
        try:
            vecs = await self.embed(["连接测试"], scene="test")
            return True, f"连接成功，向量维度 {len(vecs[0])}", len(vecs[0])
        except EmbeddingError as e:
            return False, str(e)[:200], 0
        except Exception as e:  # noqa: BLE001
            return False, f"连接失败：{e}"[:200], 0
