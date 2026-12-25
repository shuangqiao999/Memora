"""轻量 LLM 适配器 — OpenAI 兼容 API（chat / 流式 / JSON），参照 StrategyForge
core/llm_client.py 模式：全局并发信号量、指数退避重试、结构化响应解析。"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from typing import Any, AsyncIterator

import httpx

from ..config import config

logger = logging.getLogger(__name__)

_global_sem: asyncio.Semaphore | None = None


def _ensure_sem() -> asyncio.Semaphore:
    global _global_sem
    if _global_sem is None:
        _global_sem = asyncio.Semaphore(max(1, config.llm_max_concurrent))
    return _global_sem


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


async def fetch_model_list(base_url: str, api_key: str = "",
                           timeout: float = 10.0) -> list[str]:
    """经 OpenAI 兼容 GET /models 端点拉取模型列表（设置页「拉取模型列表」用）。

    兼容 OpenAI 标准（data[].id）与部分服务的裸数组/name 字段。
    """
    base = (base_url or "").rstrip("/")
    if not base:
        raise LLMError("未提供模型服务地址")
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        async with httpx.AsyncClient(
                timeout=httpx.Timeout(timeout, connect=5.0)) as client:
            resp = await client.get(f"{base}/models", headers=headers)
    except Exception as e:  # noqa: BLE001
        raise LLMError(f"无法连接模型服务：{e}") from e
    if resp.status_code != 200:
        raise LLMError(
            f"模型服务返回 HTTP {resp.status_code}：{resp.text[:200]}")
    try:
        data = resp.json()
    except Exception as e:
        raise LLMError("模型服务响应不是合法 JSON") from e
    items = data.get("data") if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise LLMError("模型服务响应格式异常（缺少 data 数组）")
    ids: list[str] = []
    for it in items:
        mid = (it.get("id") or it.get("name")) if isinstance(it, dict) else it
        if mid:
            ids.append(str(mid))
    return sorted(set(ids))


class LLMClient:
    """OpenAI 兼容客户端。所有调用统一经全局并发信号量。"""

    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        model: str = "",
        timeout: float | None = None,
        max_retries: int | None = None,
    ):
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key or ""
        self.model = model or ""
        self.timeout = timeout if timeout is not None else config.llm_timeout
        self.max_retries = (
            max_retries if max_retries is not None else config.llm_max_retries
        )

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
                    return resp.json()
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

    # ── 公开接口 ──

    async def chat(
        self,
        messages: list[dict[str, str]],
        temperature: float = 0.7,
        max_tokens: int = 2048,
    ) -> str:
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        async with httpx.AsyncClient() as client:
            data = await self._post(client, payload)
        return self._extract_content(data)

    async def chat_stream(
        self,
        messages: list[dict[str, str]],
        temperature: float = 0.7,
        max_tokens: int = 2048,
    ) -> AsyncIterator[str]:
        """流式输出，逐块 yield 文本增量。"""
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": True,
        }
        url = f"{self.base_url}/chat/completions"
        async with _ensure_sem():
            async with httpx.AsyncClient(timeout=self._timeout(streaming=True)) as client:
                async with client.stream(
                    "POST", url, json=payload, headers=self._headers(),
                ) as resp:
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
                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}
                        piece = delta.get("content")
                        if piece:
                            yield str(piece)

    async def chat_json(
        self,
        messages: list[dict[str, str]],
        temperature: float = 0.1,
        max_tokens: int = 2048,
    ) -> Any:
        """要求模型输出 JSON 并解析；解析失败重试一次。"""
        text = await self.chat(messages, temperature=temperature,
                               max_tokens=max_tokens)
        result = parse_json_block(text)
        if result is None:
            retry_msgs = messages + [
                {"role": "assistant", "content": text[:500]},
                {"role": "user", "content": "上一次输出无法解析为 JSON。"
                                           "请只输出合法 JSON，不要任何解释或围栏。"},
            ]
            text = await self.chat(retry_msgs, temperature=0.0, max_tokens=max_tokens)
            result = parse_json_block(text)
        return result

    async def test_connection(self) -> tuple[bool, str]:
        """连通性测试，返回 (成功与否, 说明)。"""
        if not self.base_url or not self.model:
            return False, "请先填写服务地址和模型名称"
        try:
            reply = await self.chat(
                [{"role": "user", "content": "你好，请回复「连接成功」"}],
                temperature=0.0, max_tokens=32,
            )
            return True, f"连接成功。模型回复：{reply[:60]}"
        except LLMError as e:
            return False, str(e)[:200]
        except Exception as e:  # noqa: BLE001
            return False, f"连接失败：{e}"[:200]
