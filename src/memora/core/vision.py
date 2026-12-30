"""图片理解（v0.10.0）— 用已配置的聊天模型（OpenAI 兼容 vision）生成图片描述。

QQ 机器人与桌面端共用：把用户发来的图片转成一段中文描述，再注入现有文本
聊天管道（安全前置检查 / 记忆抽取 / 人格 / 亲密度全部照常生效）。设计原则：

- **只存描述、不存图片二进制**：图片经模型转成文字后，像普通消息一样加密入库；
  原图不落盘，隐私、导出/导入与存储全部保持简单。
- **复用已配置模型**：不新增依赖、不新增服务商——图片发送给你已经配置好的
  聊天模型（与聊天文字同一家）。选本地模型（如 Ollama 的 llava / qwen-vl）
  即可全本地理解。
- **软失败**：模型未配置 / 不支持 vision / 下载失败 / 超时 → 返回友好提示，
  绝不抛异常阻断聊天。
- **MIME 以魔数嗅探为准**：不信任客户端声明的类型，杜绝伪装内容。
"""
from __future__ import annotations

import base64
import logging
import re
from urllib.parse import urljoin

import httpx

from .llm_client import LLMClient, LLMError

logger = logging.getLogger(__name__)

# 单张图片上限（字节）：8MB，前端与后端双重校验
MAX_IMAGE_BYTES = 8 * 1024 * 1024

# v0.17.5：有界重定向——QQ 附件链接可能重定向到 CDN 域名，但自动跟随
# 无跳数上限（重定向环会挂满超时）且不再校验目标协议。改为手动逐跳：
# 每跳重验 http/https 协议、最多 _MAX_REDIRECTS 跳。
_MAX_REDIRECTS = 5
_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})

# 支持的图片 MIME（与魔数嗅探结果对应）
ALLOWED_MIMES = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp"})

# 图片描述提示词：陪伴视角、第三人称中立、要求如实带出风险信号
VISION_PROMPT = (
    "你是一个细致的观察者。请用中文详细描述这张图片的内容"
    "（人物/物品/场景/画面中的文字/情绪氛围等），让看不到这张图的人"
    "也能想象出来。描述会作为用户消息用于陪伴聊天，请自然、具体、简洁。"
    "如果图片涉及自伤、暴力、危险物品等危机信号，请务必如实描述出来，"
    "以便系统提供相应的关心与支持。如果无法看清图片内容，请直接说明。"
)


def sniff_mime(data: bytes) -> str:
    """按魔数嗅探图片 MIME；不识别返回空串。"""
    if not data:
        return ""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    # WEBP：RIFF <size> WEBP
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


def validate_image(data: bytes) -> tuple[bool, str, str]:
    """校验图片字节：返回 (是否可用, 嗅探到的 MIME, 失败原因)。"""
    if not data:
        return False, "", "图片内容为空"
    if len(data) > MAX_IMAGE_BYTES:
        return False, "", "图片过大（上限 8MB）"
    mime = sniff_mime(data)
    if not mime:
        return False, "", "无法识别的图片格式（支持 JPG/PNG/GIF/WebP）"
    return True, mime, ""


async def describe_image_bytes(
    client: LLMClient, data: bytes,
) -> tuple[bool, str]:
    """把图片字节转成中文描述。返回 (是否成功, 描述或失败原因)。

    绝不抛异常：任何失败（未配置/vision 不支持/超时/响应异常）都以
    (False, 友好原因) 返回，由调用方决定如何提示用户。
    """
    ok, mime, err = validate_image(data)
    if not ok:
        return False, err
    b64 = base64.b64encode(data).decode("ascii")
    messages: list[dict] = [{
        "role": "user",
        "content": [
            {"type": "text", "text": VISION_PROMPT},
            {"type": "image_url",
             "image_url": {"url": f"data:{mime};base64,{b64}"}},
        ],
    }]
    try:
        text = await client.chat(messages, temperature=0.4, max_tokens=800,
                                 scene="vision")
    except LLMError as e:
        logger.warning("图片理解失败：%s", str(e)[:200])
        return False, "图片理解失败（模型可能不支持读图），请换用支持视觉的模型或直接用文字描述给我"
    except Exception as e:  # noqa: BLE001
        logger.exception("图片理解异常")
        return False, f"图片理解出错：{str(e)[:120]}"
    text = (text or "").strip()
    if not text:
        return False, "模型没有给出图片描述，请再试一次或直接用文字告诉我"
    return True, text


def parse_data_url(url: str) -> tuple[bool, bytes, str]:
    """解析 data URL（桌面端上传 / QQ 附件转存的图片）。

    接受 ``data:<mime>;base64,<payload>`` 或裸 base64（无 data: 前缀时
    按二进制直接处理）。返回 (是否可用, 字节, 失败原因)；MIME 以魔数
    嗅探为准，声明值仅作参考。
    """
    raw = (url or "").strip()
    if not raw:
        return False, b"", "图片内容为空"
    mime_hint = ""
    if raw[:5].lower() == "data:":
        m = re.match(r"^data:([^;,]*)\s*;\s*base64\s*,", raw, re.IGNORECASE)
        if not m:
            return False, b"", "仅支持 base64 编码的 data URL 图片"
        mime_hint = m.group(1).strip().lower()
        raw = raw[m.end():]
    try:
        data = base64.b64decode(raw, validate=True)
    except Exception:  # noqa: BLE001
        return False, b"", "图片编码无效（base64 解码失败）"
    return True, data, mime_hint


async def download_image(url: str, timeout: float = 30.0) -> tuple[bool, bytes, str]:
    """下载远程图片（QQ 附件 URL 等）。返回 (是否可用, 字节, 失败原因)。

    仅接受 http/https；流式读取并在超过 MAX_IMAGE_BYTES 时立即中断，
    防止超大附件撑爆内存。重定向手动逐跳跟随（每跳重验协议、跳数有界，
    v0.17.5）。任何网络/协议错误都以 (False, 原因) 返回。
    """
    if not url.lower().startswith(("http://", "https://")):
        return False, b"", "附件链接不是 http(s) 地址"
    chunks: list[bytes] = []
    try:
        current = url
        for _hop in range(_MAX_REDIRECTS + 1):
            async with (
                httpx.AsyncClient(timeout=timeout) as client,
                client.stream("GET", current) as resp,
            ):
                status = resp.status_code
                if status in _REDIRECT_CODES:
                    # v0.17.5：手动逐跳——每跳重验协议、跳数有界
                    nxt = urljoin(
                        current, str(resp.headers.get("Location") or ""))
                    if not nxt.lower().startswith(("http://", "https://")):
                        return False, b"", "附件重定向目标不是 http(s) 地址"
                    current = nxt
                    continue
                if status != 200:
                    return False, b"", f"附件下载失败（HTTP {status}）"
                total = 0
                async for piece in resp.aiter_bytes(64 * 1024):
                    total += len(piece)
                    if total > MAX_IMAGE_BYTES:
                        return False, b"", "图片过大（上限 8MB）"
                    chunks.append(piece)
                break
        else:
            return False, b"", "附件重定向次数过多（疑似重定向环）"
    except httpx.HTTPError as e:
        logger.warning("附件下载失败：%s", str(e)[:200])
        return False, b"", "附件下载失败（网络错误）"
    except Exception as e:  # noqa: BLE001
        logger.exception("附件下载异常")
        return False, b"", f"附件下载出错：{str(e)[:120]}"
    if not chunks:
        return False, b"", "附件内容为空"
    return True, b"".join(chunks), ""
