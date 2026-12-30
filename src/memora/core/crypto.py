"""字段级加密 — AES-256-GCM（设计书审查报告 P0-2：MVP 以本地密钥文件替代
SQLCipher/KMS；密钥存 data/secret.key，后续可整体迁移）。

密文格式：enc:v1:<base64(nonce||ciphertext||tag)>；无前缀视为明文直通
（兼容未加密的历史数据与降级场景）。
"""
from __future__ import annotations

import base64
import contextlib
import logging
import os
import threading
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

logger = logging.getLogger(__name__)

_PREFIX = "enc:v1:"
_key: bytes | None = None
_key_path: Path | None = None
_warned = False
# 本次进程内密钥是否「新生成」（此前密钥文件不存在）——v0.17.5（M-1）：
# 容器启动时据此探测库内是否已有历史密文，有则说明密钥文件丢失，
# 旧密文将永久不可解，必须大声告警而非静默显示「加密正常」。
_key_generated = False
# 写路径降级原因（v0.8.0）：密钥在场但 AESGCM 失败时置位，
# 经 get_status() 暴露给前端——此前只写日志，用户无感知
_degraded = ""
# 首次取键互斥锁（v0.17.1）：见 _get_key 内说明
_key_lock = threading.Lock()


def init(data_dir: str | Path) -> None:
    """应用启动时调用，指定密钥文件位置。

    密钥路径变化时丢弃缓存密钥（v0.9.0）：同一进程内先后服务不同
    数据目录（测试/多实例）时，避免跨目录复用密钥导致串库。
    """
    global _key_path, _key, _warned, _degraded, _key_generated
    new_path = Path(data_dir) / "secret.key"
    if _key_path is not None and _key_path != new_path:
        _key = None
        _warned = False
        _degraded = ""
        _key_generated = False
    _key_path = new_path


def _get_key() -> bytes | None:
    # 锁保护「首次生成」（v0.17.1）：主循环与 QQ 机器人线程可能同时发现密钥
    # 文件不存在，各自生成不同密钥并落盘、后写覆盖先写——先写入的密文将永远
    # 无法解密（静默数据丢失）。_key 缓存后此锁不再竞争，仅首次调用有锁开销。
    if _key is None and _key_path is not None:
        with _key_lock:
            _load_key_locked()
    return _key


def _load_key_locked() -> None:
    """持 _key_lock 加载/生成密钥（调用方必须已持锁）。

    独立成函数而非内联双重检查：mypy 会按上方快速路径把全局 _key 收窄为
    None，将跨线程的双重检查误判为 unreachable。
    """
    global _key, _warned, _key_generated
    if _key is not None:  # 双重检查：等锁期间可能已被其他线程生成
        return
    if _key_path is None:
        return
    try:
        if _key_path.exists():
            _key = bytes.fromhex(
                _key_path.read_text(encoding="ascii").strip())
        else:
            _key = AESGCM.generate_key(bit_length=256)
            _key_generated = True  # v0.17.5（M-1）：供启动审计探测历史密文
            _key_path.parent.mkdir(parents=True, exist_ok=True)
            _key_path.write_text(_key.hex(), encoding="ascii")
            # 仅 POSIX 生效；Windows 上 chmod 近似空操作（只清只读位），
            # 文件保护依赖用户目录 ACL——保持调用以兼容 POSIX 部署。
            with contextlib.suppress(OSError):
                os.chmod(_key_path, 0o600)
        if len(_key) != 32:
            raise ValueError("密钥长度异常")
    except Exception:
        logger.exception("加密密钥加载/生成失败，本次运行降级为明文存储")
        _warned = True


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
        global _degraded
        _degraded = "加密写入路径异常，部分数据可能以明文保存"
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


def ensure_key() -> None:
    """强制加载（或首次生成）密钥——把惰性加载提前到启动期（v0.17.5）。

    密钥问题在启动时暴露，而不是拖到第一次写入才降级。
    """
    _get_key()


def was_key_newly_generated() -> bool:
    """当前密钥是否为本次进程新生成（此前 secret.key 不存在）。"""
    return _key_generated


def mark_orphaned_ciphertext() -> None:
    """标记「密钥文件丢失 + 库内存在历史密文」（v0.17.5 M-1）。

    此时新密钥无法解开旧密文：历史加密内容将显示为空，但状态若仍报
    「加密正常」会误导用户错过唯一的挽回窗口（从备份恢复 secret.key）。
    置为降级状态，经 get_status() 暴露给前端醒目警示。
    """
    global _degraded
    _degraded = ("加密密钥文件丢失，且数据库中存在历史加密数据："
                 "已生成新密钥，历史加密内容无法恢复（将显示为空）。"
                 "如有 secret.key 备份，请立即恢复后重启；"
                 "新写入的数据将使用新密钥加密。")
    logger.critical(
        "密钥文件丢失但库内存在历史密文——历史加密数据不可恢复，"
        "已置加密降级状态提示用户（v0.17.5 M-1 审计）")


def get_status() -> dict:
    """存储加密状态（v0.8.0：暴露给 UI，替代静默降级）。

    返回 {"encrypted": bool, "reason": str}：
    - encrypted=True  密钥可用，新数据加密落库；
    - encrypted=False 密钥不可用或写路径降级，数据将以明文保存
      （前端据此显示醒目警示，不再只写日志）。
    """
    key = _get_key()
    if key is None:
        return {"encrypted": False,
                "reason": "加密密钥不可用，新数据将以明文保存"}
    if _degraded:
        return {"encrypted": False, "reason": _degraded}
    return {"encrypted": True, "reason": ""}
