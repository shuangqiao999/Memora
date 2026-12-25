"""服务容器 — 一次性装配全部存储与服务（单一装配点，便于测试与打包）。"""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

from ..config import config
from ..core import crypto
from ..core.llm_client import LLMClient
from ..core.providers import load_llm_settings, resolve
from ..storage.audit_store import AuditStore
from ..storage.db import Database
from ..storage.job_store import JobStore
from ..storage.memory_store import MemoryStore
from ..storage.persona_store import PersonaStore
from ..storage.session_store import SessionStore
from ..storage.settings_store import SettingsStore
from .memory_service import MemoryService
from .orchestrator import Orchestrator
from .persona_service import PersonaService
from .safety import SafetyService
from .session_service import SessionService

logger = logging.getLogger(__name__)


class Services:

    def __init__(self, data_dir: str | Path | None = None,
                 db_path: str | Path | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir else config.data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        crypto.init(self.data_dir)

        db_path = Path(db_path) if db_path else config.db_path
        self.db = Database(db_path)

        # 存储层
        self.settings = SettingsStore(self.db)
        self.sessions = SessionStore(self.db)
        self.memories = MemoryStore(self.db)
        self.personas = PersonaStore(self.db)
        self.audit = AuditStore(self.db)
        self.jobs = JobStore(self.db)

        # 服务层
        self.safety = SafetyService()
        self.memory_service = MemoryService(
            self.memories, self.settings, self.audit, self.get_llm)
        self.persona_service = PersonaService(
            self.personas, self.audit, self.get_llm, self.safety)
        self.session_service = SessionService(
            self.sessions, self.audit, self.jobs, self.get_llm, self.settings)
        self.orchestrator = Orchestrator(self)

        # 启动时执行一次留存清理与过期处理（设计书 §6.1）
        try:
            removed = self.session_service.cleanup_retention()
            expired = self.memory_service.apply_decay()
            if removed or expired:
                logger.info("启动维护：清理消息 %d 条，过期记忆 %d 条",
                            removed, expired)
        except Exception:
            logger.exception("启动维护任务失败")

    # ── 模型适配 ──

    def get_llm(self) -> LLMClient | None:
        """按当前持久化配置构建 LLM 客户端；未配置返回 None。"""
        s = load_llm_settings(self.data_dir)
        base, key, model = resolve(s)
        if not base or not model:
            return None
        return LLMClient(base, key, model)

    def llm_configured(self) -> bool:
        return self.get_llm() is not None

    # ── 隐私中心：导出与删除（设计书 §5.7）──

    def export_all(self) -> dict:
        profile = self.personas.get_profile("local")
        return {
            "app": "Memora",
            "exported_at": datetime.now().isoformat(timespec="seconds"),
            "settings": self.settings.get_all(),
            "sessions": self.sessions.all_sessions_for_export(),
            "messages": self.sessions.all_messages_for_export(),
            "memories": self.memories.all_for_export(),
            "persona": profile.get("persona") if profile else None,
            "persona_versions": [
                {k: v for k, v in ver.items() if k != "persona"}
                for ver in self.personas.list_versions("local", limit=200)
            ],
            "audit_events": self.audit.list_events(limit=2000),
        }

    def wipe_user_data(self) -> dict:
        """删除全部聊天数据、记忆与人格文件（保留审计与隐私设置）。"""
        counts = {
            "sessions": len(self.sessions.list_sessions(limit=10000)),
            "memories": self.memories.stats().get("total", 0),
        }
        self.sessions.wipe_all()
        self.memories.wipe_all()
        self.personas.wipe_all()
        self.audit.add("data.deleted", object_type="user", object_id="local",
                       detail={"wiped": counts})
        logger.warning("用户数据已全部删除：%s", counts)
        return counts

    def close(self) -> None:
        self.db.close()
