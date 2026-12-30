"""定时自动备份服务（v0.16.0）。

设计原则：
- 默认关闭，用户在隐私页显式开启并选择间隔与保留份数；
- 由后台 worker 定期巡检（与主动关心同一模式），到期复用
  export_all 生成整体 JSON 备份，写入 data_dir/backups/ 目录；
- 保留策略：仅保留最近 auto_backup_keep 份，更旧的自动清理
  （文件名含时间戳，字典序即时间序）；
- 备份文件为明文（与手动导出一致，文件内附带 privacy_notice 警示），
  只存本机、绝不上传；Memora 不做静默云备份；
- 用户数据彻底删除（wipe_user_data）时备份一并清除（隐私一致性）；
- 恢复走既有 /data/import 的合并语义（按 ID 合并不覆盖本机数据）。
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import time
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

BACKUP_DIR_NAME = "backups"
BACKUP_PREFIX = "memora-backup-"
# 合法备份文件名（防路径穿越：拒绝分隔符/绝对路径/..）：
# memora-backup-YYYYMMDD-HHMMSS[-N].json（-N 为同秒冲突后缀）
_NAME_RE = re.compile(r"^memora-backup-\d{8}-\d{6}(?:-\d+)?\.json$")

_DEFAULT_INTERVAL_H = 24
_DEFAULT_KEEP = 7
_MAX_INTERVAL_H = 24 * 30  # 间隔上限 30 天
_MAX_KEEP = 50             # 保留份数上限
# .tmp 半成品残留清理阈值（v0.17.6 A-L5）：mtime 超过 1 小时才清——
# 保守避开并发写入中的半成品（run_backup 原子写，并发窗口极小）
_TMP_MAX_AGE_S = 3600


def is_backup_name(name: str) -> bool:
    """文件名是否为合法备份名（路由层校验共用）。"""
    return bool(_NAME_RE.match(name or ""))


def _backup_dir(svc) -> Path:
    return Path(svc.data_dir) / BACKUP_DIR_NAME


def _backup_files(d: Path) -> list[Path]:
    if not d.is_dir():
        return []
    return [p for p in d.iterdir() if p.is_file() and is_backup_name(p.name)]


def _interval_hours(svc) -> int:
    """备份间隔（小时）；非法/非正值回退默认，超上限截断。"""
    try:
        v = int(svc.settings.get(
            "auto_backup_interval_hours", _DEFAULT_INTERVAL_H))
    except (TypeError, ValueError):
        return _DEFAULT_INTERVAL_H
    if v <= 0:
        return _DEFAULT_INTERVAL_H
    return min(v, _MAX_INTERVAL_H)


def _keep_count(svc) -> int:
    """保留份数；非法回退默认，范围 1..50。"""
    try:
        v = int(svc.settings.get("auto_backup_keep", _DEFAULT_KEEP))
    except (TypeError, ValueError):
        return _DEFAULT_KEEP
    return max(1, min(v, _MAX_KEEP))


def _new_name(d: Path) -> str:
    """生成不冲突的备份文件名（同一秒内重复备份加 -N 后缀）。"""
    base = f"{BACKUP_PREFIX}{datetime.now():%Y%m%d-%H%M%S}"
    name = f"{base}.json"
    i = 2
    while (d / name).exists():
        name = f"{base}-{i}.json"
        i += 1
    return name


def list_backups(svc) -> list[dict]:
    """现有备份清单（新→旧）：name / size / created_at。"""
    out: list[dict] = []
    for p in _backup_files(_backup_dir(svc)):
        try:
            st = p.stat()
        except OSError:
            continue
        out.append({"name": p.name, "size": st.st_size,
                    "created_at": datetime.fromtimestamp(
                        st.st_mtime).isoformat(timespec="seconds")})
    out.sort(key=lambda x: str(x["name"]), reverse=True)
    return out


def delete_backup(svc, name: str) -> bool:
    """删除单个备份；非法文件名或不存在返回 False。"""
    if not is_backup_name(name):
        return False
    p = _backup_dir(svc) / name
    if not p.is_file():
        return False
    with contextlib.suppress(OSError):
        p.unlink()
        return True
    return False


def clear_backups(svc) -> int:
    """删除全部备份文件（用户数据清空时调用）；返回删除数。

    v0.17.6（A-L5）：.tmp 半成品同为明文用户数据，一并清除
    （隐私一致性——wipe 后不得留有数据残留）。
    """
    n = 0
    d = _backup_dir(svc)
    for p in _backup_files(d):
        with contextlib.suppress(OSError):
            p.unlink()
            n += 1
    for p in d.glob("*.tmp"):
        with contextlib.suppress(OSError):
            p.unlink()
            n += 1
    return n


def _cleanup_stale_tmp(d: Path) -> int:
    """清理备份目录中异常退出遗留的 .tmp 半成品（v0.17.6 A-L5）。

    run_backup 原子写（write .tmp → os.replace）在两步之间被杀会永久残留
    name+".tmp"：无界累积、占用磁盘，且内容为明文用户数据。仅清理 mtime
    超过 _TMP_MAX_AGE_S 的残留，防误清并发写入中的半成品。返回清理数。
    """
    now = time.time()
    removed = 0
    try:
        entries = list(d.glob("*.tmp"))
    except OSError:
        return 0
    for p in entries:
        try:
            if now - p.stat().st_mtime <= _TMP_MAX_AGE_S:
                continue  # 近期文件：可能是并发中的半成品，保守不清
            p.unlink()
            removed += 1
        except OSError:
            continue
    if removed:
        logger.info("清理过期备份 .tmp 残留 %d 个", removed)
    return removed


def _apply_retention(svc, d: Path) -> int:
    """只保留最近 _keep_count 份备份；返回清理数。"""
    keep = _keep_count(svc)
    files = sorted(_backup_files(d), key=lambda p: p.name, reverse=True)
    removed = 0
    for p in files[keep:]:
        with contextlib.suppress(OSError):
            p.unlink()
            removed += 1
    return removed


def run_backup(svc) -> dict:
    """立即生成一份整体备份（复用 export_all）；返回文件信息。

    成功后刷新 auto_backup_last_at 并写审计；保留策略同步清理旧份。
    失败（磁盘满/权限等）向上抛 OSError，由调用方（worker/路由）兜底。

    v0.17.6（H-1b）：export_all 的完整性校验失败（存在无法解密的历史
    密文）向上抛 ExportIntegrityError——此时不产出任何文件、保留策略
    不运行，防止空内容备份经保留策略逐步淘汰完好旧份。
    """
    data = svc.export_all()
    d = _backup_dir(svc)
    d.mkdir(parents=True, exist_ok=True)
    # v0.17.6（A-L5）：顺手清理历史异常退出遗留的 .tmp 半成品
    # （write_text 与 os.replace 之间被杀进程的残留，无界累积）
    _cleanup_stale_tmp(d)
    name = _new_name(d)
    path = d / name
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    # v0.17.2（M3）：原子写——同目录临时文件 + os.replace 改名。写入中途
    # 进程被杀 / 磁盘满会在合法时间戳文件名下残留截断文件：出现在列表、
    # 占用保留名额、恢复时失败。失败时清理半成品并照常向上抛。
    tmp = path.with_name(name + ".tmp")
    try:
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise
    removed = _apply_retention(svc, d)
    svc.settings.set("auto_backup_last_at",
                     datetime.now().isoformat(timespec="seconds"))
    size = path.stat().st_size
    svc.audit.add("data.backup", object_type="user", object_id="local",
                  detail={"file": name, "bytes": size, "removed": removed})
    logger.info("数据备份完成：%s（%d 字节，清理旧份 %d）", name, size, removed)
    return {"file": name, "size": size, "removed": removed}


def maybe_backup(svc) -> bool:
    """worker 巡检入口：真正执行了备份返回 True。

    语义：未开启恒 False；从未备份过（或时间戳损坏）首轮立即备份；
    之后仅在距上次备份达到间隔时触发。备份失败向上抛，由 worker
    捕获记录（下轮巡检自动重试——last_at 未推进，间隔条件仍满足）。
    """
    if not svc.settings.get("auto_backup_enabled", False):
        return False
    last_raw = str(svc.settings.get("auto_backup_last_at", "") or "")
    last: datetime | None = None
    try:
        last = datetime.fromisoformat(last_raw)
    except ValueError:
        last = None
    if last is not None:
        elapsed = (datetime.now() - last).total_seconds()
        if elapsed < _interval_hours(svc) * 3600:
            return False
    run_backup(svc)
    return True
