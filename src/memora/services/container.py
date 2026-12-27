"""服务容器 — 一次性装配全部存储与服务（单一装配点，便于测试与打包）。"""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

from ..config import config
from ..core import crypto
from ..core.embeddings import EmbeddingClient
from ..core.llm_client import LLMClient
from ..core.providers import (
    load_embedding_settings,
    load_llm_settings,
    resolve,
    resolve_embeddings,
)
from ..storage.audit_store import AuditStore
from ..storage.db import Database
from ..storage.graph_store import RelationStore
from ..storage.intimacy_store import IntimacyStore
from ..storage.job_store import JobStore
from ..storage.memory_store import MemoryStore
from ..storage.persona_store import PersonaStore
from ..storage.profile_store import ProfileStore
from ..storage.session_store import SessionStore
from ..storage.settings_store import SettingsStore
from ..storage.vector_store import VectorStore
from .graph_service import GraphService
from .intimacy_service import IntimacyService
from .memory_service import MemoryService
from .orchestrator import Orchestrator
from .persona_service import PersonaService
from .profile_service import ProfileService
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
        self.vectors = VectorStore(self.db)
        self.relations = RelationStore(self.db)
        self.intimacies = IntimacyStore(self.db)
        self.profiles = ProfileStore(self.db)

        # 服务层
        # llm_provider 用懒引用（与 intimacy_service 一致）：调用时才解析当前
        # 模型配置，测试替换 svc.get_llm 亦能生效。
        self.safety = SafetyService(llm_provider=lambda: self.get_llm())
        self.memory_service = MemoryService(
            self.memories, self.settings, self.audit, self.get_llm,
            job_store=self.jobs, vector_store=self.vectors,
            embedding_factory=self.get_embeddings,
            relation_store=self.relations)
        self.persona_service = PersonaService(
            self.personas, self.audit, self.get_llm, self.safety,
            intimacy_provider=lambda: self.intimacies.latest())
        self.session_service = SessionService(
            self.sessions, self.audit, self.jobs, self.get_llm, self.settings)
        self.graph_service = GraphService(
            self.memories, self.vectors, self.relations, self.settings,
            self.get_llm)
        self.intimacy_service = IntimacyService(
            self.intimacies, self.session_service, lambda: self.get_llm())
        self.profile_service = ProfileService(
            self.profiles, self.memories, self.audit, self.get_llm,
            settings_store=self.settings, job_store=self.jobs,
            persona_provider=lambda: self.personas.get_profile("local"),
            llm_configured=self.llm_configured)
        self.orchestrator = Orchestrator(self)

        # 记忆变更 → 人格 memory_summary 重算（v0.5.0）+ 用户画像失效检查
        # （v0.7.0）：确认/编辑/禁用/删除/彻底删除/恢复/级联/过期后，
        # 摘要同步刷新；active 画像的来源记忆变化时标 stale 停注入。
        # 钩子内部异常只记日志，绝不影响用户操作主流程。
        def _on_memory_changed() -> None:
            self.persona_service.refresh_memory_summary(
                self.memories.active_confirmed())
            self.profile_service.on_memory_changed()

        self.memory_service.set_on_changed(_on_memory_changed)

        # 启动时执行一次留存清理与过期处理（设计书 §6.1）
        try:
            removed = self.session_service.cleanup_retention()
            expired = self.memory_service.apply_decay()
            encrypted = self.memories.encrypt_plaintext_legacy()
            if removed or expired or encrypted:
                logger.info("启动维护：清理消息 %d 条，过期记忆 %d 条，"
                            "加密历史明文记忆 %d 条", removed, expired, encrypted)
        except Exception:
            logger.exception("启动维护任务失败")

        # 已配置语义检索但索引不完整/模型已换 → 入队一次回填（自愈）
        try:
            client = self.get_embeddings()
            if client is not None and self.vectors.available:
                active = self.memories.active_confirmed()
                stale = (self.vectors.model() != client.model
                         or any(not self.vectors.has(m["id"]) for m in active))
                if active and stale and not self.jobs.has_pending("embed_backfill"):
                    self.jobs.enqueue("embed_backfill")
        except Exception:
            logger.warning("向量回填任务入队失败", exc_info=True)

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

    def get_embeddings(self) -> EmbeddingClient | None:
        """按当前配置构建 Embedding 客户端；未配置模型返回 None。

        base_url / api_key 留空时自动复用聊天模型端点（BYOK 同一把钥匙）。
        """
        emb = load_embedding_settings(self.data_dir)
        chat = load_llm_settings(self.data_dir)
        base, key, model = resolve_embeddings(emb, chat)
        if not base or not model:
            return None
        return EmbeddingClient(base, key, model, dim=emb.dim)

    def embeddings_configured(self) -> bool:
        return self.get_embeddings() is not None

    def embedding_status(self) -> dict:
        """语义检索运行状态（设置页展示用）。"""
        return {
            "configured": self.embeddings_configured(),
            "available": self.vectors.available,
            "load_error": self.vectors.load_error,
            "indexed": self.vectors.count(),
            "index_model": self.vectors.model(),
            "index_dim": self.vectors.dim(),
            "last_error": self.vectors.error(),
        }

    # ── 隐私中心：导出与删除（设计书 §5.7）──

    def export_all(self) -> dict:
        profile = self.personas.get_profile("local")
        return {
            "app": "Memora",
            # 明文导出声明（v0.5.0）：导出文件未加密，随文件携带提醒
            "privacy_notice": ("本文件为明文导出：包含你的聊天记录、记忆内容、"
                               "人格档案、用户画像与亲密度历史，未经加密。"
                               "请妥善保管，勿在公共或他人设备上打开。"),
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
            "intimacy_evals": self.intimacies.list_recent(limit=500),
            "user_profile": self.profiles.all_for_export(),
            "audit_events": self.audit.list_events(limit=2000),
        }

    def wipe_user_data(self) -> dict:
        """删除全部聊天数据、记忆、人格文件、用户画像与亲密度历史
        （保留审计与隐私设置）。"""
        counts = {
            "sessions": len(self.sessions.list_sessions(limit=10000)),
            "memories": self.memories.stats().get("total", 0),
            "intimacy_evals": self.intimacies.count(),
            "user_profiles": self.profiles.count(),
        }
        self.sessions.wipe_all()
        self.memories.wipe_all()
        self.personas.wipe_all()
        self.profiles.wipe_all()  # 用户画像（含分项与版本）随用户数据清空
        self.intimacies.clear_all()  # 亲密度历史随用户数据一并清空
        self.vectors.clear()  # 向量索引随用户数据一并清空（隐私一致性）
        self.relations.clear()  # 图谱关系边随记忆一并清空
        self.audit.add("data.deleted", object_type="user", object_id="local",
                       detail={"wiped": counts})
        logger.warning("用户数据已全部删除：%s", counts)
        return counts

    def close(self) -> None:
        self.db.close()
