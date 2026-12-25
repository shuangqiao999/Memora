"""字段级加密 — AES-256-GCM（设计书审查报告 P0-2：MVP 以本地密钥文件替代
SQLCipher/KMS；密钥存 data/secret.key，后续可整体迁移）。

密文格式：enc:v1:<base64(nonce||ciphertext||tag)>；无前缀视为明文直通
（兼容未加密的历史数据与降级场景）。
"""
from __future__ import annotations

import base64
import logging
import os
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

logger = logging.getLogger(__name__)

_PREFIX = "enc:v1:"
_key: bytes | None = None
_key_path: Path | None = None
_warned = False


def init(data_dir: str | Path) -> None:
    """应用启动时调用，指定密钥文件位置。"""
    global _key_path
    _key_path = Path(data_dir) / "secret.key"


def _get_key() -> bytes | None:
    global _key, _warned
    if _key is not None:
        return _key
    if _key_path is None:
        return None
    try:
        if _key_path.exists():
            _key = bytes.fromhex(_key_path.read_text(encoding="ascii").strip())
        else:
            _key = AESGCM.generate_key(bit_length=256)
            _key_path.parent.mkdir(parents=True, exist_ok=True)
            _key_path.write_text(_key.hex(), encoding="ascii")
            try:
                os.chmod(_key_path, 0o600)
            except OSError:
                pass
        if len(_key) != 32:
            raise ValueError("密钥长度异常")
        return _key
    except Exception:
        logger.exception("加密密钥加载/生成失败，本次运行降级为明文存储")
        _warned = True
        return None


def encrypt(plaintext: str) -> str:
    """加密字符串；密钥不可用时降级明文（仅告警一次）。"""
    if plaintext == "":
        return plaintext
    key = _get_key()
    if key is None:
        global _warned
        if not _warned:
            logger.warning("字段加密不可用，数据将以明文保存")
            _warned = True
        return plaintext
    try:
        aes = AESGCM(key)
        nonce = os.urandom(12)
        ct = aes.encrypt(nonce, plaintext.encode("utf-8"), None)
        return _PREFIX + base64.b64encode(nonce + ct).decode("ascii")
    except Exception:
        logger.exception("加密失败，降级明文保存")
        return plaintext


def decrypt(value: str) -> str:
    """解密；无 enc:v1: 前缀的值原样返回（明文兼容）。"""
    if not value:
        return ""
    if not value.startswith(_PREFIX):
        return value
    key = _get_key()
    if key is None:
        return ""
    try:
        raw = base64.b64decode(value[len(_PREFIX):])
        return AESGCM(key).decrypt(raw[:12], raw[12:], None).decode("utf-8")
    except Exception:
        logger.warning("解密失败（密钥不匹配或数据损坏），按空内容处理")
        return ""


def is_encrypted(value: str) -> bool:
    return bool(value) and value.startswith(_PREFIX)
