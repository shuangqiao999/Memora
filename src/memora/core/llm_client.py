"""轻量 LLM 适配器 — OpenAI 兼容 API（chat / 流式 / JSON），参照 StrategyForge
core/llm_client.py 模式：全局并发信号量、指数退避重试、结构化响应解析。"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx

from ..config import config

logger = logging.getLogger(__name__)

# 按事件循环分桶的并发信号量（v0.17.1）：Python 3.10+ 的 asyncio.Semaphore
# 会在「首次 acquire」的事件循环上绑定（_LoopBoundMixin），从另一个循环使用
# 直接抛 RuntimeError。本应用有两个循环都会调用 LLM——主 uvicorn 循环与 QQ
# 机器人独立线程循环（qq_bot._thread_main 的 new_event_loop）——共享单一全局
# 信号量会让后到的一侧「所有」LLM 调用失败（桌面聊天或 QQ 回复全部兜底报
# 「模型输出出现异常」，且极难排查）。故按循环分桶、各循环独立并发上限。
# 变量名/类型保留模块级 dict | None：测试以置 None 复位（见 test_llm_client
# / test_token_usage 的 _isolate fixture），None 时下方按需重建。
_global_sem: dict[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None


def _ensure_sem() -> asyncio.Semaphore:
    global _global_sem
    loop = asyncio.get_running_loop()
    if _global_sem is None:
        _global_sem = {}
    sem = _global_sem.get(loop)
    if sem is None:
        # 清理已关闭的循环，避免字典无界增长（QQ 机器人反复重启会新建循环）；
        # is_closed 仅是属性读取，GIL 下跨线程安全。
        for dead in [lp for lp in _global_sem if lp.is_closed()]:
            del _global_sem[dead]
        sem = _global_sem[loop] = asyncio.Semaphore(
            max(1, config.llm_max_concurrent))
    return sem


class LLMError(Exception):
    """LLM 调用失败（重试耗尽或响应结构异常）。"""

    def __init__(self, msg: str, status: int = 0, body: str = ""):
        super().__init__(msg)
        self.status = status
        self.body = body


def parse_json_block(text: str) -> Any:
    """从模型输出中稳健地解析 JSON（容忍 ```json 围栏与前后废话）。"""
    text = (text or "").strip()
    if not text:
        return None
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if m:
        text = m.group(1).strip()
    try:
        return json.loads(text)
    except Exception:
        pass
    for open_ch, close_ch in (("[", "]"), ("{", "}")):
        i, j = text.find(open_ch), text.rfind(close_ch)
        if 0 <= i < j:
            try:
                return json.loads(text[i : j + 1])
            except Exception:
                continue
    return None


def _extract_model_ids(data: Any) -> list[str] | None:
    """从多种响应结构宽松提取模型名；无法识别返回 None。

    兼容：OpenAI {"data":[{"id"|"name"}]}、Ollama 原生 {"models":[{"name"}]}、
    裸数组（字符串或对象）。
    """
    items = None
    if isinstance(data, dict):
        if isinstance(data.get("data"), list):
            items = data["data"]
        elif isinstance(data.get("models"), list):
            items = data["models"]
    elif isinstance(data, list):
        items = data
    if items is None:
        return None
    ids: list[str] = []
    for it in items:
        mid = ((it.get("id") or it.get("name") or it.get("model"))
               if isinstance(it, dict) else it)
        if mid:
            ids.append(str(mid))
    return ids


def parse_usage(usage: Any) -> dict[str, int] | None:
    """从 OpenAI 兼容响应的 usage 字段提取 token 用量。

    兼容思考模型的细分字段 completion_tokens_details.reasoning_tokens
    （OpenAI 约定；顶层 reasoning_tokens 作回退）。usage 缺失或全零
    返回 None——调用方据此决定不记账。
    """
    if not isinstance(usage, dict):
        return None

    def _int(value: Any) -> int:
        try:
            return max(0, int(value or 0))
        except (TypeError, ValueError):
            return 0

    prompt = _int(usage.get("prompt_tokens"))
    completion = _int(usage.get("completion_tokens"))
    total = _int(usage.get("total_tokens")) or prompt + completion
    details = usage.get("completion_tokens_details")
    reasoning = (_int(details.get("reasoning_tokens"))
                 if isinstance(details, dict) else 0)
    if not reasoning:
        reasoning = _int(usage.get("reasoning_tokens"))
    if not (prompt or completion or total):
        return None
    return {"prompt_tokens": prompt, "completion_tokens": completion,
            "total_tokens": total, "reasoning_tokens": reasoning}


async def fetch_model_list(base_url: str, api_key: str = "",
                           timeout: float = 10.0) -> list[str]:
    """从模型服务拉取可用模型列表（设置页「拉取模型列表」用）。

    先试 OpenAI 兼容 GET /models；失败（404/结构无法识别）自动回退
    Ollama 原生 GET /api/tags。响应结构兼容见 _extract_model_ids。
    全部失败时错误信息附各端点响应片段，便于定位对方服务结构。
    """
    base = (base_url or "").rstrip("/")
    if not base:
        raise LLMError("未提供模型服务地址")
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    root = base[:-3].rstrip("/") if base.endswith("/v1") else base
    candidates = [f"{base}/models"]
    # LM Studio 等服务的路由挂在 /v1 下：无 /v1 后缀时补试 {base}/v1/models
    # （这类服务对未知路径常返回 200 + {"error":…}，不能就此判定成功）
    if not base.endswith("/v1"):
        candidates.append(f"{base}/v1/models")
    if f"{root}/api/tags" not in candidates:
        candidates.append(f"{root}/api/tags")

    failures: list[str] = []
    async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=5.0)) as client:
        for url in candidates:
            try:
                resp = await client.get(url, headers=headers)
            except Exception as e:  # noqa: BLE001
                failures.append(f"{url} 无法连接：{e}")
                continue
            if resp.status_code != 200:
                failures.append(f"{url} HTTP {resp.status_code}：{resp.text[:80]}")
                continue
            try:
                data = resp.json()
            except Exception:
                failures.append(f"{url} 响应非 JSON：{resp.text[:80]}")
                continue
            ids = _extract_model_ids(data)
            if ids is None:
                failures.append(f"{url} 结构无法识别：{resp.text[:120]}")
                continue
            return sorted(set(ids))
    raise LLMError("未能拉取模型列表：" + "；".join(failures)[:300])


class LLMClient:
    """OpenAI 兼容客户端。所有调用统一经全局并发信号量。"""

    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        model: str = "",
        timeout: float | None = None,
        max_retries: int | None = None,
        record_usage: Callable[
            [str, str, int, int, int, int], None] | None = None,
        fallbacks: list[dict] | None = None,
    ):
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key or ""
        self.model = model or ""
        self.timeout = timeout if timeout is not None else config.llm_timeout
        self.max_retries = (
            max_retries if max_retries is not None else config.llm_max_retries
        )
        # 用量记录钩子（容器注入 TokenStore.record）：
        # (scene, model, prompt, completion, total, reasoning)
        self._record_usage = record_usage
        # 模型降级链（v0.16.0）：主模型调用失败时按序切换备用模型。
        # 备用客户端自身不再带降级（链只有一层）；重试关闭——主模型
        # 已按配置重试过，降级链应快速换模型而非再等退避。
        # 地址/Key 留空的备用项复用主模型端点（同一服务多模型场景）。
        self._fallbacks: list[LLMClient] = [
            LLMClient(
                (fb.get("base_url") or "").strip() or self.base_url,
                (fb.get("api_key") or "").strip() or self.api_key,
                str(fb.get("model") or "").strip(),
                max_retries=0,
                record_usage=self._record_usage,
            )
            for fb in (fallbacks or [])
            if isinstance(fb, dict) and str(fb.get("model") or "").strip()
        ]

    @property
    def fallback_models(self) -> list[str]:
        """备用模型名列表（设置页回显/状态展示用）。"""
        return [fb.model for fb in self._fallbacks]

    # ── 内部工具 ──

    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    def _timeout(self, streaming: bool = False) -> httpx.Timeout:
        return httpx.Timeout(
            config.llm_generation_timeout if streaming else self.timeout,
            connect=config.llm_connect_timeout,
        )

    @staticmethod
    def _retryable(status: int) -> bool:
        return status == 429 or status >= 500

    async def _post(self, client: httpx.AsyncClient, payload: dict) -> dict:
        """POST /chat/completions，带指数退避重试。返回响应 JSON。"""
        url = f"{self.base_url}/chat/completions"
        last_err: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                async with _ensure_sem():
                    resp = await client.post(
                        url, json=payload, headers=self._headers(),
                        timeout=self._timeout(),
                    )
                if resp.status_code == 200:
                    try:
                        return resp.json()
                    except ValueError as e:
                        # v0.17.5（M-3）：响应体不是合法 JSON 时必须包成
                        # LLMError——否则裸 ValueError 会穿透只认 LLMError
                        # 的降级链（chat/chat_json 的 except LLMError），
                        # 备用模型永远没机会接管。
                        raise LLMError(
                            f"模型服务返回非 JSON 响应：{resp.text[:200]}"
                        ) from e
                if self._retryable(resp.status_code) and attempt < self.max_retries:
                    raise httpx.HTTPStatusError(
                        f"HTTP {resp.status_code}", request=resp.request, response=resp)
                body = resp.text[:300]
                raise LLMError(
                    f"模型服务返回 HTTP {resp.status_code}：{body}",
                    status=resp.status_code, body=body)
            except (httpx.TransportError, httpx.HTTPStatusError) as e:
                last_err = e
                if attempt < self.max_retries:
                    delay = min(30.0, (2 ** attempt) + random.random())
                    logger.warning("LLM 调用失败（第 %d 次），%.1fs 后重试：%s",
                                   attempt + 1, delay, e)
                    await asyncio.sleep(delay)
                    continue
            except LLMError:
                raise
        raise LLMError(f"模型调用失败（已重试 {self.max_retries} 次）：{last_err}")

    @staticmethod
    def _extract_content(data: Any) -> str:
        if not isinstance(data, dict):
            raise LLMError(f"LLM 响应不是 JSON 对象：{str(data)[:200]}")
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LLMError(
                f"LLM 响应缺少 choices：{json.dumps(data, ensure_ascii=False)[:200]}")
        msg = choices[0].get("message") if isinstance(choices[0], dict) else None
        if not isinstance(msg, dict):
            raise LLMError("LLM 响应缺少 choices[0].message")
        content = msg.get("content")
        if content is None:
            return ""
        if isinstance(content, list):
            parts = [b.get("text", "") for b in content
                     if isinstance(b, dict) and isinstance(b.get("text"), str)]
            content = "".join(parts)
        return str(content)

    def _record(self, scene: str, usage: Any) -> None:
        """把本次调用的 token 用量交给记录器（容器注入）；失败只记日志。"""
        if self._record_usage is None:
            return
        parsed = parse_usage(usage)
        if not parsed:
            return
        try:
            self._record_usage(scene, self.model, parsed["prompt_tokens"],
                               parsed["completion_tokens"],
                               parsed["total_tokens"],
                               parsed["reasoning_tokens"])
        except Exception:  # noqa: BLE001 — 记账失败绝不影响对话主流程
            logger.warning("Token 用量记录失败", exc_info=True)

    # ── 公开接口 ──

    async def _chat_once(self, messages: list[dict[str, Any]],
                         temperature: float, max_tokens: int,
                         scene: str) -> str:
        """单次非流式调用（不含降级切换）。"""
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        async with httpx.AsyncClient() as client:
            data = await self._post(client, payload)
        # 先记账再提取内容：响应结构异常时服务端已消耗的 token 也要计入
        self._record(scene, data.get("usage") if isinstance(data, dict) else None)
        return self._extract_content(data)

    async def chat(
        self,
        messages: list[dict[str, Any]],
        temperature: float = 0.7,
        max_tokens: int = 2048,
        scene: str = "unknown",
    ) -> str:
        """非流式调用；失败时按序切换备用模型（v0.16.0 降级链）。

        chat_json 建立在 chat 之上，自动继承降级能力。
        """
        try:
            return await self._chat_once(messages, temperature,
                                         max_tokens, scene)
        except LLMError as e:
            return await self._chat_fallback(e, messages, temperature,
                                             max_tokens, scene)

    async def _chat_fallback(self, first_err: LLMError,
                             messages: list[dict[str, Any]],
                             temperature: float, max_tokens: int,
                             scene: str) -> str:
        """主模型失败后逐个尝试备用模型；全部失败抛出最后一个错误。"""
        err = first_err
        for fb in self._fallbacks:
            logger.warning("模型调用失败，降级到备用模型 %s：%s",
                           fb.model, str(err)[:120])
            try:
                return await fb._chat_once(messages, temperature,
                                           max_tokens, scene)
            except LLMError as e:
                err = e
                logger.warning("备用模型 %s 也失败：%s",
                               fb.model, str(e)[:120])
        raise err

    async def chat_stream(
        self,
        messages: list[dict[str, Any]],
        temperature: float = 0.7,
        max_tokens: int = 2048,
        scene: str = "unknown",
    ) -> AsyncIterator[str]:
        """流式输出，逐块 yield 文本增量。

        模型降级链（v0.16.0）：失败时仅在尚未输出任何内容的前提下才
        允许切换备用模型——已开始输出后重发会造成内容重复；
        stream_options 兼容降级见 _stream_with_options。
        """
        yielded = False
        try:
            async for piece in self._stream_with_options(
                    messages, temperature, max_tokens, scene):
                yielded = True
                yield piece
        except LLMError as e:
            if yielded or not self._fallbacks:
                raise
            err = e
            for fb in self._fallbacks:
                logger.warning("模型流式调用失败，降级到备用模型 %s：%s",
                               fb.model, str(err)[:120])
                started = False
                try:
                    async for piece in fb._stream_with_options(
                            messages, temperature, max_tokens, scene):
                        started = True
                        yield piece
                    return
                except LLMError as e2:
                    if started:
                        raise  # 备用模型已开始输出，不可再换（内容会重复）
                    err = e2
                    logger.warning("备用模型 %s 流式也失败：%s",
                                   fb.model, str(e2)[:120])
            raise err from None

    async def _stream_with_options(
        self,
        messages: list[dict[str, Any]],
        temperature: float,
        max_tokens: int,
        scene: str,
    ) -> AsyncIterator[str]:
        """单次流式调用（不含降级切换）。

        附带 stream_options.include_usage 以获取流末尾 chunk 的用量
        （OpenAI 兼容约定）；服务器不识别该字段而返回 400/422 时，
        自动降级为不带该字段重试一次（此时尚未输出任何内容，安全）。
        """
        base: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": True,
        }
        holder: dict[str, Any] = {}
        streamed = False
        try:
            for with_usage in (True, False):
                payload = dict(base)
                if with_usage:
                    payload["stream_options"] = {"include_usage": True}
                try:
                    async for piece in self._stream_impl(payload, holder):
                        streamed = True
                        yield piece
                    break
                except LLMError as e:
                    # 流开始前的拒绝可能是服务器不识别 stream_options：
                    # 降级去掉该字段重试一次；已开始输出后不可重试（会重复）
                    if with_usage and not streamed and e.status in (400, 422):
                        logger.info("流式请求被拒（HTTP %d），"
                                    "去掉 stream_options 重试", e.status)
                        continue
                    raise
        finally:
            # v0.17.6（B-L13）：用量记账放 finally——此前 _record 只在循环
            # 正常走完时执行，流中断（传输异常）或客户端断开（GeneratorExit）
            # 时已消耗的 token 不记账。_record 对缺失 usage 是 no-op；
            # finally 在生成器生命周期（正常走完或 aclose）恰好执行一次，
            # 正常路径记过后异常路径不会重复。
            self._record(scene, holder.get("usage"))

    async def _stream_impl(
        self, payload: dict[str, Any], holder: dict[str, Any],
    ) -> AsyncIterator[str]:
        url = f"{self.base_url}/chat/completions"
        try:
            async with (
                _ensure_sem(),
                httpx.AsyncClient(timeout=self._timeout(streaming=True)) as client,
                client.stream("POST", url, json=payload,
                              headers=self._headers()) as resp,
            ):
                if resp.status_code != 200:
                    body = (await resp.aread())[:300].decode("utf-8", "replace")
                    raise LLMError(
                        f"模型服务返回 HTTP {resp.status_code}：{body}",
                        status=resp.status_code, body=body)
                async for line in resp.aiter_lines():
                    line = line.strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line[len("data:"):].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except Exception:
                        continue
                    if not isinstance(chunk, dict):
                        continue
                    # 用量 chunk 通常在流末尾（choices 为空数组）
                    usage = parse_usage(chunk.get("usage"))
                    if usage:
                        holder["usage"] = usage
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}
                    piece = delta.get("content")
                    if piece:
                        yield str(piece)
        except httpx.HTTPError as e:
            # v0.17.5（M-3）：连接建立/流式传输中的传输层异常（连接被重置、
            # 超时、读取中断）必须包成 LLMError——否则裸 httpx 异常穿透只认
            # LLMError 的降级链。上层仍按「是否已开始输出」决定能否降级。
            raise LLMError(f"模型服务通信异常：{e}") from e

    async def chat_json(
        self,
        messages: list[dict[str, Any]],
        temperature: float = 0.1,
        max_tokens: int = 2048,
        scene: str = "unknown",
    ) -> Any:
        """要求模型输出 JSON 并解析；解析失败重试一次。

        空输出特例（v0.11.1）：思考型模型会把 token 预算耗在内部推理上，
        预算紧张时可见输出为 0 字符——此时纠正提示词重试无济于事，先按
        3 倍预算（上限 6144）原样重试一次；仍无结果再走纠正重试。
        （实测教训：画像生成 800 预算下 26 条记忆 → 空输出 → 静默失败）
        """
        # 每次内部重试都是真实 API 调用 → chat() 内逐次记账（scene 透传）
        text = await self.chat(messages, temperature=temperature,
                               max_tokens=max_tokens, scene=scene)
        result = parse_json_block(text)
        if result is None and not (text or "").strip():
            big = min(max_tokens * 3, 6144)
            if big > max_tokens:
                text = await self.chat(messages, temperature=temperature,
                                       max_tokens=big, scene=scene)
                result = parse_json_block(text)
        if result is None:
            retry_msgs = messages + [
                {"role": "assistant", "content": text[:500]},
                {"role": "user", "content": "上一次输出无法解析为 JSON。"
                                           "请只输出合法 JSON，不要任何解释或围栏。"},
            ]
            text = await self.chat(retry_msgs, temperature=0.0,
                                   max_tokens=max_tokens, scene=scene)
            result = parse_json_block(text)
        return result

    async def test_connection(self) -> tuple[bool, str]:
        """连通性测试（含降级链），返回 (成功与否, 说明)。

        先试主模型，失败按序试备用模型（v0.16.0）；成功时说明中
        标明来自哪个模型，全部失败时汇总各模型错误片段。
        """
        if not self.base_url or not self.model:
            return False, "请先填写服务地址和模型名称"
        failures: list[str] = []
        for i, c in enumerate([self, *self._fallbacks]):
            try:
                reply = await c._chat_once(
                    [{"role": "user", "content": "你好，请回复「连接成功」"}],
                    0.0, 32, "test")
                if i == 0:
                    return True, f"连接成功。模型回复：{reply[:60]}"
                return True, f"备用模型 {c.model} 可用。模型回复：{reply[:60]}"
            except LLMError as e:
                failures.append(f"{c.model or c.base_url}：{str(e)[:80]}")
            except Exception as e:  # noqa: BLE001
                failures.append(f"{c.model or c.base_url}：{e}"[:100])
        return False, "连接失败：" + "；".join(failures)[:200]
