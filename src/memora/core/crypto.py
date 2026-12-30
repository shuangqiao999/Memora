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
import uuid
from datetime import datetime
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

logger = logging.getLogger(__name__)

_PREFIX = "enc:v1:"
_key: bytes | None = None
_key_path: Path | None = None
_warned = False
# 本次进程内密钥是否「新生成」（此前密钥文件不存在，或存在但损坏被
# 隔离重建——v0.17.6 B-M1）——v0.17.5（M-1）：容器启动时据此探测库内
# 是否已有历史密文，有则说明旧密钥已不可用，旧密文将永久不可解，
# 必须大声告警而非静默显示「加密正常」。
_key_generated = False
# 写路径降级原因（v0.8.0）：密钥在场但 AESGCM 失败时置位，
# 经 get_status() 暴露给前端——此前只写日志，用户无感知
_degraded = ""
# 首次取键互斥锁（v0.17.1）：见 _get_key 内说明
_key_lock = threading.Lock()
# 解密失败计数（v0.17.6 H-1b）：decrypt 失败时静默返回空串，与真实空
# 内容不可区分。导出/备份路径据此计数器做完整性校验——计数 >0 说明
# 存在解不开的历史密文，必须中止导出，而不是产出「看似完好、实为
# 空内容」的备份（再经保留策略淘汰完好旧份 → 不可逆数据丢失）。
_decrypt_failures = 0
_failures_lock = threading.Lock()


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
    # v0.17.6（B-M1）：即时探测并隔离损坏密钥——容器密钥审计
    # （_audit_encryption_key）在首次取键之前检查「secret.key 是否存在」，
    # 损坏文件若还在原处审计会直接返回，M-1 审计链（探测历史密文 →
    # UI 横幅）被绕过。隔离后审计看到「文件不存在」→ 生成新密钥
    # （_key_generated=True）→ 探测历史密文 → 警示，全链自动生效。
    _probe_corrupt_key()


def _probe_corrupt_key() -> None:
    """init() 时的即时损坏探测：仅在「文件存在且读得出内容但解析失败」
    时隔离（v0.17.6 B-M1，调用时机见 init 内说明）。

    IO 级失败（目录/权限不足）不隔离：无法判断内容，保持「降级明文」
    的旧契约（test_crypto_status_degraded_when_key_unreadable）。
    探测在 _key_lock 内进行（与 _get_key 的首次加载互斥）；init 调用
    频率极低，锁开销可忽略，不设锁外快速路径（mypy 会按函数入口收窄
    全局变量，双重检查会被误判 unreachable——同 _load_key_locked 的
    既有注释）。
    """
    with _key_lock:
        if _key is not None:  # 密钥已缓存在内存，文件状态与本进程无关
            return
        if _key_path is None or not _key_path.exists():
            return
        key = b""
        try:
            key = bytes.fromhex(_key_path.read_text(encoding="ascii").strip())
        except OSError:
            return  # IO 级失败：不隔离，留给 _load_key_locked 走降级契约
        except ValueError:
            pass  # 非 hex / 非法编码（UnicodeDecodeError 是其子类）→ 损坏
        if len(key) == 32:
            return  # 文件完好
        _quarantine_corrupt_key()


def _quarantine_corrupt_key() -> None:
    """把损坏的密钥文件改名保留取证（v0.17.6 B-M1）。

    改名为 secret.key.corrupt-<时间戳>-<随机后缀>：原文件留给用户取证
    （排查损坏原因 / 尝试找回密钥片段），同时让主路径看到「文件不存在」
    → 生成新密钥并置 _key_generated=True → 容器 M-1 审计链自动警示
    「历史密文不可恢复」。改名失败不阻断：调用方仍会生成新密钥。
    """
    if _key_path is None or not _key_path.exists():
        return
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = _key_path.with_name(
        f"{_key_path.name}.corrupt-{stamp}-{uuid.uuid4().hex[:6]}")
    try:
        os.replace(_key_path, target)
        logger.critical("加密密钥文件已损坏，隔离为 %s 并准备生成新密钥；"
                        "历史加密内容将无法恢复", target)
    except OSError:
        logger.critical("加密密钥文件 %s 已损坏且无法隔离（权限不足？），"
                        "将直接生成新密钥；历史加密内容将无法恢复", _key_path)


def _write_key_atomic(key: bytes) -> None:
    """原子落盘密钥（v0.17.6 B-M1）。

    此前 write_text 非原子：写入中途崩溃恰好造成「文件存在但截断」的
    危险态（即 B-M1 要处理的损坏场景之一）。改为：同目录 tmp 文件写入
    → flush + fsync → os.replace 原子改名 → chmod 0o600。
    """
    if _key_path is None:
        return
    tmp = _key_path.with_name(f"{_key_path.name}.tmp-{os.getpid()}")
    try:
        with open(tmp, "w", encoding="ascii") as f:
            f.write(key.hex())
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, _key_path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
    # 仅 POSIX 生效；Windows 上 chmod 近似空操作（只清只读位），
    # 文件保护依赖用户目录 ACL——保持调用以兼容 POSIX 部署。
    with contextlib.suppress(OSError):
        os.chmod(_key_path, 0o600)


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

    v0.17.6（B-M1）：区分「文件不存在」（首次生成，现状保留）与「文件
    存在但内容损坏」——后者不再静默吞异常降级明文（历史密文已不可恢复，
    用户却看不到「历史密文不可恢复」警示，因为审计链依赖
    _key_generated 置位）：隔离损坏文件保留取证 → 生成新密钥 → 置
    _key_generated，让 M-1 审计链（探测历史密文 → UI 横幅）自动生效。
    读取的 IO 级失败（目录/权限）仍按旧契约降级明文。
    """
    global _key, _warned, _key_generated
    if _key is not None:  # 双重检查：等锁期间可能已被其他线程生成
        return
    if _key_path is None:
        return
    if _key_path.exists():
        key = b""
        try:
            key = bytes.fromhex(_key_path.read_text(encoding="ascii").strip())
        except OSError:
            # IO 级失败无法判断内容（密钥路径是目录/权限不足等）：
            # 保持旧降级契约——本次运行明文存储并告警
            logger.exception("加密密钥文件读取失败，本次运行降级为明文存储")
            _warned = True
            return
        except ValueError:
            pass  # 非 hex / 非法编码（UnicodeDecodeError 是其子类）→ 损坏
        if len(key) == 32:
            _key = key
            return
        # 内容损坏（非 hex / 非法编码 / 长度异常）：隔离取证后走下方
        # 生成新密钥路径（_key_generated 置位 → 审计链探测历史密文）
        _quarantine_corrupt_key()
    try:
        # 首次生成，或损坏密钥隔离后的重新生成
        _key = AESGCM.generate_key(bit_length=256)
        _key_generated = True  # v0.17.5（M-1）：供启动审计探测历史密文
        _key_path.parent.mkdir(parents=True, exist_ok=True)
        _write_key_atomic(_key)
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


def _count_decrypt_failure() -> None:
    """记录一次解密失败（v0.17.6 H-1b，供导出/备份完整性校验）。"""
    global _decrypt_failures
    with _failures_lock:
        _decrypt_failures += 1


def take_decrypt_failures() -> int:
    """读取并清零解密失败计数（v0.17.6 H-1b）。

    导出/备份路径在构建数据前调用一次（清掉历史残留），构建完成后再
    调用一次：非零即存在解不开的历史密文，应中止导出而非产出空内容备份。
    """
    global _decrypt_failures
    with _failures_lock:
        n = _decrypt_failures
        _decrypt_failures = 0
    return n


def decrypt(value: str) -> str:
    """解密；无 enc:v1: 前缀的值原样返回（明文兼容）。"""
    if not value:
        return ""
    if not value.startswith(_PREFIX):
        return value
    key = _get_key()
    if key is None:
        _count_decrypt_failure()  # v0.17.6 H-1b：密文在但密钥不可用
        return ""
    try:
        raw = base64.b64decode(value[len(_PREFIX):])
        return AESGCM(key).decrypt(raw[:12], raw[12:], None).decode("utf-8")
    except Exception:
        logger.warning("解密失败（密钥不匹配或数据损坏），按空内容处理")
        _count_decrypt_failure()  # v0.17.6 H-1b：密钥不匹配/数据损坏
        return ""


def is_encrypted(value: str) -> bool:
    return bool(value) and value.startswith(_PREFIX)


def ensure_key() -> None:
    """强制加载（或首次生成）密钥——把惰性加载提前到启动期（v0.17.5）。

    密钥问题在启动时暴露，而不是拖到第一次写入才降级。
    """
    _get_key()


def was_key_newly_generated() -> bool:
    """当前密钥是否为本次进程新生成（此前 secret.key 不存在或损坏被隔离）。"""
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
