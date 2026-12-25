"""轻量 Embedding 客户端 — OpenAI 兼容 /embeddings 接口。

与 llm_client 同一风格（BYOK、httpx 直连），但更精简：
- 检索路径要求低延迟，默认超时短（config.embed_timeout），仅一次重试；
- 回填路径由 worker 调用，失败抛 EmbeddingError 由任务系统记录。
"""
from __future__ import annotations

import asyncio
import logging

import httpx

from ..config import config

logger = logging.getLogger(__name__)


class EmbeddingError(Exception):
    """Embedding 调用失败（网络、HTTP 错误或响应结构异常）。"""


class EmbeddingClient:

    def __init__(self, base_url: str, api_key: str = "", model: str = "",
                 timeout: float | None = None, dim: int = 0):
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key or ""
        self.model = model or ""
        self.timeout = timeout if timeout is not None else config.embed_timeout
        # 用户配置的期望维度（0 = 自动探测）；与服务实际返回不符时记录警告
        self.dim = max(0, int(dim or 0))

    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    async def embed(self, texts: list[str]) -> list[list[float]]:
        """批量向量化；失败抛 EmbeddingError（瞬时故障自动重试一次）。"""
        if not self.base_url or not self.model:
            raise EmbeddingError("未配置 Embedding 服务")
        payload = {"model": self.model, "input": list(texts)}
        last_err: Exception | None = None
        for attempt in range(2):
            try:
                async with httpx.AsyncClient(
                        timeout=httpx.Timeout(self.timeout,
                                              connect=min(10.0, self.timeout))) as client:
                    resp = await client.post(
                        f"{self.base_url}/embeddings",
                        json=payload, headers=self._headers())
                if resp.status_code == 200:
                    return self._parse(resp.json(), len(texts))
                body = resp.text[:200]
                if resp.status_code == 429 or resp.status_code >= 500:
                    # 限流/服务端错误：可重试
                    last_err = EmbeddingError(
                        f"Embedding 服务返回 HTTP {resp.status_code}：{body}")
                else:
                    raise EmbeddingError(
                        f"Embedding 服务返回 HTTP {resp.status_code}：{body}")
            except EmbeddingError:
                raise
            except Exception as e:  # noqa: BLE001 — 网络层异常，可重试
                last_err = e
            if attempt == 0:
                await asyncio.sleep(0.5)
        raise EmbeddingError(f"Embedding 调用失败：{last_err}")

    @staticmethod
    def _parse(data, expect: int) -> list[list[float]]:
        """解析 OpenAI 兼容响应：data[] 按 index 排序，校验维度一致。"""
        if not isinstance(data, dict):
            raise EmbeddingError("Embedding 响应不是 JSON 对象")
        items = data.get("data")
        if not isinstance(items, list) or not items:
            raise EmbeddingError("Embedding 响应缺少 data 数组")
        items = sorted(items, key=lambda x: x.get("index", 0)
                       if isinstance(x, dict) else 0)
        vecs: list[list[float]] = []
        for it in items[:expect]:
            if not isinstance(it, dict):
                raise EmbeddingError("Embedding 响应条目格式错误")
            vec = it.get("embedding")
            if not isinstance(vec, list) or not vec:
                raise EmbeddingError("Embedding 响应缺少 embedding 向量")
            vecs.append([float(x) for x in vec])
        if len(vecs) != expect:
            raise EmbeddingError(
                f"Embedding 响应数量不符：期望 {expect} 条，实际 {len(vecs)} 条")
        if len({len(v) for v in vecs}) != 1:
            raise EmbeddingError("Embedding 响应向量维度不一致")
        return vecs

    async def test_connection(self) -> tuple[bool, str, int]:
        """连通性测试，返回 (成功与否, 说明, 向量维度)。"""
        try:
            vecs = await self.embed(["连接测试"])
            return True, f"连接成功，向量维度 {len(vecs[0])}", len(vecs[0])
        except EmbeddingError as e:
            return False, str(e)[:200], 0
        except Exception as e:  # noqa: BLE001
            return False, f"连接失败：{e}"[:200], 0
