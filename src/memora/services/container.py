"""服务容器 — 一次性装配全部存储与服务（单一装配点，便于测试与打包）。"""
from __future__ import annotations

import logging
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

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
from ..storage.important_date_store import ImportantDateStore
from ..storage.intimacy_store import IntimacyStore
from ..storage.job_store import JobStore
from ..storage.memory_store import MemoryStore
from ..storage.mood_store import MoodStore
from ..storage.persona_store import PersonaStore
from ..storage.profile_store import ProfileStore
from ..storage.session_store import SessionStore
from ..storage.settings_store import SettingsStore
from ..storage.token_store import TokenStore
from ..storage.vector_store import VectorStore
from . import backup_service
from .graph_service import GraphService
from .intimacy_service import IntimacyService
from .memory_service import MemoryService
from .orchestrator import Orchestrator
from .persona_service import PersonaService, is_valid_topic_list
from .profile_service import ProfileService
from .safety import SafetyService
from .session_service import SessionService

logger = logging.getLogger(__name__)


class ExportIntegrityError(RuntimeError):
    """导出/备份因存在无法解密的数据而中止（v0.17.6 H-1b）。

    密钥缺失/不匹配/数据损坏时，decrypt 对历史密文静默返回空串——
    若照常导出会得到「格式完好但内容被掏空」的备份文件，再经备份
    保留策略逐步淘汰完好旧份，最终唯一副本也被掏空（不可逆丢失）。
    因此导出路径检测到解密失败即中止，宁可不产出也不产出坏备份。
    """

    def __init__(self, failures: int) -> None:
        super().__init__(f"导出中止：{failures} 条数据无法解密")
        self.failures = failures


class Services:

    def __init__(self, data_dir: str | Path | None = None,
                 db_path: str | Path | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir else config.data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        crypto.init(self.data_dir)

        db_path = Path(db_path) if db_path else config.db_path
        self.db = Database(db_path)

        # v0.17.5（M-1）：密钥生命周期审计——secret.key 缺失但库内已有
        # 密文，说明密钥文件曾丢失/被移动：主动探测并置降级告警。此前
        # 会静默生成新密钥，旧密文全部不可解而状态仍显示「加密正常」。
        self._audit_encryption_key()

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
        self.tokens = TokenStore(self.db)  # Token 用量统计（v0.14.0）
        self.important_dates = ImportantDateStore(self.db)  # 重要日子（v0.15.0）
        self.moods = MoodStore(self.db)  # 心情打卡（v0.16.0）

        # v0.17.6（A-L2）：数据清除与在途聊天流互斥——wipe_user_data 清空
        # 全库，若与聊天流并发执行，流会读写到正被删除的数据（上下文错乱 /
        # 写入已清空的表 / 报告统计漏算）。计数器 + 标志 + 锁三件套保证：
        # 有在途流时拒绝清除、清除进行中拒绝新流（两侧均 409 由调用方提示
        # 重试）。锁只包计数器的检查/置位（微秒级），绝不跨异步操作持有，
        # 不阻塞事件循环。
        self._chat_inflight = 0
        self._wiping = False
        self._stream_gate = threading.Lock()

        # v0.17.6（httpx 复用·缓修项）：模型客户端指纹缓存（实例级，非模块级
        # ——record_usage 绑定本容器 TokenStore，跨容器共享会把用量记错账）。
        # LLMClient / EmbeddingClient 均为无状态对象（不持连接、不持资源，
        # httpx.AsyncClient 在每次请求内部新建），按配置指纹缓存省去重复构建
        # 对象树（含降级链子客户端）；配置变更 → 指纹变更 → 自然失效，无状态
        # 对象直接 GC 无需清理。注意：此为对象级复用，非连接池级复用——常驻
        # httpx 客户端需事件循环绑定的生命周期管理，且与测试套件的类级
        # monkeypatch httpx.AsyncClient 范式冲突，风险大于收益，连接复用保留
        # 为已知局限（CHANGELOG 注明）。
        self._llm_cache: dict[tuple, LLMClient] = {}
        self._emb_cache: dict[tuple, EmbeddingClient] = {}

        # 激活人格提供器（v0.12.0 多人格隔离）：存储层未显式传
        # persona_id 的读写默认按当前激活人格过滤/归属；显式 None 为
        # 跨人格全局视图（向量回填/导出/过期清理/全库统计）
        def _active_pid() -> str:
            return self.personas.get_active_id()

        self.memories.set_persona_provider(_active_pid)
        self.sessions.set_persona_provider(_active_pid)
        self.intimacies.set_persona_provider(_active_pid)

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
            intimacy_provider=lambda: self.intimacies.latest(),
            on_identity_deleted=self._purge_persona_data)
        self.session_service = SessionService(
            self.sessions, self.audit, self.jobs, self.get_llm, self.settings)
        self.graph_service = GraphService(
            self.memories, self.vectors, self.relations, self.settings,
            self.get_llm)
        self.intimacy_service = IntimacyService(
            self.intimacies, self.session_service, lambda: self.get_llm(),
            settings=self.settings,  # v0.17.2（M2）：执行期复查记忆开关
            # v0.17.6（A-L6）：人格回退口径对齐激活人格
            persona_provider=lambda: self.personas.get_active_id())
        self.profile_service = ProfileService(
            self.profiles, self.memories, self.audit, self.get_llm,
            settings_store=self.settings, job_store=self.jobs,
            # v0.12.0：persona_provider 契约改为 (pid=None)→档案，None 解析
            # 激活人格（原硬编码 "local" 会把所有人格的未成年标记读成默认人格的）
            persona_provider=lambda pid=None: self.personas.get_profile(
                pid or self.personas.get_active_id()),
            persona_id_provider=lambda: self.personas.get_active_id(),
            llm_configured=self.llm_configured,
            vector_store=self.vectors)
        self.orchestrator = Orchestrator(self)

        # 记忆变更 → 人格 memory_summary 重算（v0.5.0）+ 用户画像失效检查
        # （v0.7.0）：确认/编辑/禁用/删除/彻底删除/恢复/级联/过期后，
        # 摘要同步刷新；active 画像的来源记忆变化时标 stale 停注入。
        # 钩子内部异常只记日志，绝不影响用户操作主流程。
        # v0.12.0：记忆按人格归属 → 遍历人格目录逐个人格刷新（本人格的
        # 摘要与画像），绝不动其他人格的数据。
        def _on_memory_changed() -> None:
            for it in self.personas.list_catalog():
                pid = it["persona_id"]
                self.persona_service.refresh_memory_summary(
                    self.memories.active_confirmed(persona_id=pid),
                    user_id=pid)
                self.profile_service.on_memory_changed(pid)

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
        # v0.12.0：向量索引全局（不分人格），完整性检查须覆盖全部人格
        try:
            client = self.get_embeddings()
            if client is not None and self.vectors.available:
                active = self.memories.active_confirmed(persona_id=None)
                stale = (self.vectors.model() != client.model
                         or any(not self.vectors.has(m["id"]) for m in active))
                if active and stale and not self.jobs.has_pending("embed_backfill"):
                    self.jobs.enqueue("embed_backfill")
        except Exception:
            logger.warning("向量回填任务入队失败", exc_info=True)

    # ── 密钥审计（v0.17.5 M-1）──

    def _audit_encryption_key(self) -> None:
        """密钥生命周期审计：仅在密钥文件缺失时探测库内历史密文。

        密钥文件在场则立即返回（零开销、零行为变化）；缺失时强制生成
        新密钥并探测库内是否已有 enc:v1: 密文——命中即说明密钥文件曾
        丢失且旧数据不可恢复，置降级状态经 get_status() 警示用户。
        审计尽力而为：任何失败都不阻断启动。
        """
        try:
            if (self.data_dir / "secret.key").exists():
                return
            crypto.ensure_key()
            if not crypto.was_key_newly_generated():
                return
            if self._db_has_encrypted_data():
                crypto.mark_orphaned_ciphertext()
        except Exception:
            logger.warning("加密密钥审计失败（不影响启动）", exc_info=True)

    def _db_has_encrypted_data(self) -> bool:
        """探测库内是否存在 enc:v1: 前缀密文（逐表检查，单表失败跳过）。

        覆盖全部字段级加密落库点：消息正文/会话摘要/记忆内容/心情备注。
        """
        probes = (
            ("messages", "content_enc"),
            ("memories", "content"),
            ("sessions", "summary_enc"),
            ("mood_entries", "note_enc"),
        )
        for table, col in probes:
            try:
                row = self.db.conn.execute(
                    f"SELECT 1 FROM {table} WHERE {col} LIKE ? LIMIT 1",
                    ("enc:v1:%",)).fetchone()
                if row:
                    return True
            except Exception:
                continue  # 表/列不存在（旧库架构差异）：跳过该表
        return False

    # ── 模型适配 ──

    def get_llm(self) -> LLMClient | None:
        """按当前持久化配置构建 LLM 客户端；未配置返回 None。

        含模型降级链（v0.16.0）：配置了 fallbacks 时主模型失败自动
        按序切换备用模型。同配置重复调用命中指纹缓存（见 _llm_cache 注释）。
        """
        s = load_llm_settings(self.data_dir)
        base, key, model = resolve(s)
        if not base or not model:
            return None
        # 指纹覆盖全部影响行为的入参；宁多算一次 miss 不可误 hit
        # （LLMClient 内部对 base/key/fallbacks 另有归一化，此处按原值
        # 计指纹只会产生多余 miss，不会产生错误共享）。
        fb_key = tuple(
            (str(f.get("base_url") or ""), str(f.get("api_key") or ""),
             str(f.get("model") or ""))
            for f in (s.fallbacks or []) if isinstance(f, dict))
        fp = (base, key, model, fb_key)
        cached = self._llm_cache.get(fp)
        if cached is not None:
            return cached
        client = LLMClient(base, key, model, record_usage=self.tokens.record,
                           fallbacks=s.fallbacks)
        if len(self._llm_cache) >= 32:
            # 指纹空间本应很小（用户手动切换模型才会增长）；超限兜底
            # 清空，防极端场景下无界累积。
            self._llm_cache.clear()
        self._llm_cache[fp] = client
        return client

    def llm_configured(self) -> bool:
        return self.get_llm() is not None

    def get_embeddings(self) -> EmbeddingClient | None:
        """按当前配置构建 Embedding 客户端；未配置模型返回 None。

        base_url / api_key 留空时自动复用聊天模型端点（BYOK 同一把钥匙）。
        同配置重复调用命中指纹缓存（见 _emb_cache 注释）。
        """
        emb = load_embedding_settings(self.data_dir)
        chat = load_llm_settings(self.data_dir)
        base, key, model = resolve_embeddings(emb, chat)
        if not base or not model:
            return None
        fp = (base, key, model, emb.dim)
        cached = self._emb_cache.get(fp)
        if cached is not None:
            return cached
        client = EmbeddingClient(base, key, model, dim=emb.dim,
                                 record_usage=self.tokens.record)
        if len(self._emb_cache) >= 32:
            self._emb_cache.clear()
        self._emb_cache[fp] = client
        return client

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

    def _purge_persona_data(self, persona_id: str) -> None:
        """人格级联删除（v0.12.0）：物理清除该人格的全部数据。

        记忆（含向量索引与图谱关系边）/ 会话与消息 / 亲密度历史 /
        用户画像（主行+分项+版本）按人格硬删，无任何软删残留。
        PersonaService.delete_identity 的钩子：先于人格文件删除执行，
        中途失败用户可重新触发完整删除（人格文件最后删，不丢关联数据）。
        """
        mem_ids = self.memories.purge_persona(persona_id)
        if mem_ids:
            if self.vectors.available:
                self.vectors.delete(mem_ids)
            for mid in mem_ids:
                self.relations.delete_for(mid)
        self.sessions.purge_persona(persona_id)
        self.intimacies.purge_persona(persona_id)
        self.profiles.wipe_profile(persona_id)
        logger.info("人格 %s 级联删除完成：记忆 %d 条（含向量/关系边）",
                    persona_id, len(mem_ids))

    def export_all(self, strict: bool = True) -> dict:
        """全量导出。strict（默认 True，v0.17.6 H-1b）：存在无法解密的
        历史密文时抛 ExportIntegrityError 中止，防空内容备份掏空备份链。
        """
        # 清掉导出窗口之外的历史解密失败残留（聊天路径等），只计本次
        crypto.take_decrypt_failures()
        active_id = self.personas.get_active_id()
        profile = self.personas.get_profile(active_id)
        catalog = self.personas.list_catalog()
        # v0.12.0：用户画像按人格全量导出（主行+分项+版本；无画像行的
        # 空壳人格不导出）。导入仍跳过画像（可由记忆重新生成）。
        user_profile: dict[str, Any] = {}
        for it in catalog:
            block = self.profiles.all_for_export(it["persona_id"])
            if block:
                user_profile[it["persona_id"]] = block
        payload: dict[str, Any] = {
            "app": "Memora",
            # v0.17.5（M-2）：备份格式版本号——导入端据此诊断跨版本兼容
            # 问题；未来格式变更时旧版导入端可识别并提示升级。
            "backup_version": 1,
            # 明文导出声明（v0.5.0）：导出文件未加密，随文件携带提醒
            "privacy_notice": ("本文件为明文导出：包含你的聊天记录、记忆内容、"
                               "人格档案、用户画像、亲密度历史、重要日子与"
                               "心情打卡，未经加密。请妥善保管，勿在公共或"
                               "他人设备上打开。"),
            "exported_at": datetime.now().isoformat(timespec="seconds"),
            "settings": self.settings.get_all(),
            "sessions": self.sessions.all_sessions_for_export(),
            "messages": self.sessions.all_messages_for_export(),
            "memories": self.memories.all_for_export(),
            "persona": profile.get("persona") if profile else None,
            # 多人格全量导出（v0.9.0）：导入时按 is_active 恢复激活态；
            # "persona" 键保留（激活人格），兼容旧版导入逻辑。
            # 未落库的空壳目录条目（如从未编辑过的默认人格）不导出
            "personas": [
                {"persona_id": it["persona_id"], "name": it.get("name", ""),
                 "is_active": it.get("is_active", False),
                 "persona": prof["persona"]}
                for it in catalog
                if (prof := self.personas.get_profile(it["persona_id"]))
                and prof.get("persona")
            ],
            "persona_versions": [
                {k: v for k, v in ver.items() if k != "persona"}
                for it in catalog
                for ver in self.personas.list_versions(it["persona_id"],
                                                       limit=200)
            ],
            # v0.12.0：亲密度历史全人格导出（行携带 persona_id，导入时
            # 重映射到本机新人格）
            "intimacy_evals": self.intimacies.list_recent(limit=500,
                                                          persona_id=None),
            "user_profile": user_profile,
            # 重要日子与心情打卡（v0.16.0 接线）：换机备份保真；心情
            # 备注在导出文件中为明文（与本文件其余内容同口径）
            "important_dates": self.important_dates.all_for_export(),
            "mood_entries": self.moods.all_for_export(),
            "audit_events": self.audit.list_events(limit=2000),
        }
        # v0.17.6（H-1b）：导出窗口内出现解密失败 → 中止导出。宁可不产出，
        # 也不产出「看似完好、实为空内容」的备份（保留策略会淘汰完好旧份）。
        if strict:
            failures = crypto.take_decrypt_failures()
            if failures:
                logger.error("导出完整性校验失败：%d 条数据无法解密，已中止",
                             failures)
                raise ExportIntegrityError(failures)
        return payload

    def import_all(self, data: dict,
                   settings_keys: dict | None = None) -> dict:
        """从备份文件恢复数据（v0.9.0，与 export_all 互逆）。

        合并语义（保护本地数据，绝不静默覆盖）：
        - 设置：仅白名单键覆盖（routes 传入 _SETTINGS_KEYS）；
        - 会话/消息/记忆：按 ID 合并，本地已存在的跳过（本地编辑优先）；
          消息内容用本机密钥重新加密（导出文件为明文，密钥不随文件迁移）；
        - 人格：导入为独立新人格并激活（不覆盖现有人格）；
        - 亲密度历史：按 (created_at, score) 去重追加；
        - 重要日子：按（名称+日期+重复方式）去重导入为独立新条目；
          心情打卡：按日期合并，本地已有该日跳过（本地优先），备注用
          本机密钥重新加密（v0.16.0）；
        - 用户画像/审计事件：不导入（画像可由记忆重新生成；审计是本地
          操作痕迹，不接受外部写入）。

        v0.12.0 归属重映射：人格先导入，得到 旧人格 ID → 新人格 ID
        映射；随后把记忆的 user_id / 会话的 persona_id / 亲密度行的
        persona_id 重映射到本机新人格——备份数据的记忆归属与作用域
        跟着人格走。未命中映射的归属保持原值（该人格若在本机存在则
        自然合并，如默认人格 "local"）。

        返回各部分导入/跳过统计，供前端展示导入报告。
        """
        if not isinstance(data, dict) or data.get("app") != "Memora":
            raise ValueError("不是有效的 Memora 备份文件"
                             "（缺少 app=Memora 标识）")
        # v0.17.5（M-2）：写库前整体结构预校验——核心列表字段类型异常
        # 立即报错，避免导入进行到一半才发现（人格已提交、会话/记忆
        # 未完成的半完成态）。
        for _key in ("sessions", "messages", "memories", "personas",
                     "intimacy_evals", "important_dates", "mood_entries"):
            _v = data.get(_key)
            if _v is not None and not isinstance(_v, list):
                raise ValueError(f"备份文件结构异常：{_key} 应为列表")
        report: dict[str, Any] = {}
        # 备份来源版本（旧版备份无此字段，视为 1）——随报告暴露便于诊断
        _src_ver = data.get("backup_version")
        report["backup_version"] = _src_ver if isinstance(_src_ver, int) else 1

        # 设置（白名单 + 类型校验）
        allowed = settings_keys or {}
        n_set = 0
        for key, value in (data.get("settings") or {}).items():
            expected = allowed.get(key)
            if expected is None or not isinstance(value, expected) \
                    or (expected is int and isinstance(value, bool)):
                continue
            # v0.17.6（A-M3）：no_memory_topics 元素级校验——非法元素
            # （int/dict）与类型不符同口径跳过，不计入导入数；脏元素一旦
            # 落库，消费点（提示词编译 join / 记忆抽取话题过滤）会抛
            # TypeError 全站聊天瘫痪
            if key == "no_memory_topics" and not is_valid_topic_list(value):
                continue
            self.settings.set(key, value)
            n_set += 1
        report["settings"] = n_set

        # 人格 → 独立新人格（多人格全量保真；旧版备份回退单人格）。
        # v0.12.0：必须先导入——拿到旧→新人格 ID 映射后重映射其余数据
        entries = data.get("personas")
        if not isinstance(entries, list) or not entries:
            legacy = data.get("persona")
            entries = ([{"name": "导入的人格", "persona": legacy,
                         "is_active": True}]
                       if isinstance(legacy, dict) and legacy else [])
        pid_map = self.persona_service.import_identities(entries)

        def _remap(rows: list[Any], field: str) -> None:
            """把归属人格字段重映射到本机新人格 ID（未映射保持原值）。"""
            for r in rows:
                if not isinstance(r, dict):
                    continue
                old = str(r.get(field) or "local")
                r[field] = pid_map.get(old, old)

        session_rows = data.get("sessions") or []
        memory_rows = data.get("memories") or []
        intimacy_rows = data.get("intimacy_evals") or []
        _remap(session_rows, "persona_id")
        _remap(memory_rows, "user_id")
        _remap(intimacy_rows, "persona_id")

        s_imp, s_skip = self.sessions.bulk_import_sessions(session_rows)
        m_imp, m_skip = self.sessions.bulk_import_messages(
            data.get("messages") or [])
        mem_imp, mem_skip = self.memories.bulk_import(memory_rows)
        int_n = self.intimacies.bulk_import(intimacy_rows)
        date_n = self.important_dates.bulk_import(
            data.get("important_dates") or [])
        mood_n = self.moods.bulk_import(data.get("mood_entries") or [])
        report["sessions"] = {"imported": s_imp, "skipped": s_skip}
        report["messages"] = {"imported": m_imp, "skipped": m_skip}
        report["memories"] = {"imported": mem_imp, "skipped": mem_skip}
        report["intimacy_evals"] = int_n
        report["important_dates"] = date_n
        report["mood_entries"] = mood_n

        n_p = len(pid_map)
        report["persona"] = f"imported({n_p})" if n_p else "skipped"
        report["user_profile"] = "skipped"  # 见 docstring：不导入
        report["audit_events"] = "skipped"

        self.audit.add("data.imported", object_type="user",
                       object_id="local", detail={
                           "sessions": s_imp, "messages": m_imp,
                           "memories": mem_imp, "persona": n_p})
        logger.info("备份导入完成：%s", report)
        return report

    # ── v0.17.6（A-L2）：清除与在途流互斥闸门 ──

    def begin_chat_stream(self) -> bool:
        """聊天流开始登记；清除进行中返回 False（调用方应拒绝并提示重试）。"""
        with self._stream_gate:
            if self._wiping:
                return False
            self._chat_inflight += 1
            return True

    def end_chat_stream(self) -> None:
        """聊天流结束注销（与 begin_chat_stream 配对，须在 finally 调用）。"""
        with self._stream_gate:
            self._chat_inflight = max(0, self._chat_inflight - 1)

    def begin_wipe(self) -> bool:
        """数据清除开始登记；存在在途聊天流时返回 False（调用方应拒绝重试）。"""
        with self._stream_gate:
            if self._chat_inflight > 0:
                return False
            self._wiping = True
            return True

    def end_wipe(self) -> None:
        """数据清除结束注销（与 begin_wipe 配对，须在 finally 调用）。"""
        with self._stream_gate:
            self._wiping = False

    def wipe_user_data(self) -> dict:
        """删除全部聊天数据、记忆、人格文件、用户画像、亲密度历史、
        重要日子、心情打卡、自动备份文件与 Token 用量统计
        （保留审计与隐私设置）。"""
        # v0.12.0：统计须显式全局视图（persona_id=None）——默认按激活
        # 人格过滤会让报告只算一个人格的数据，低估删除范围
        counts = {
            "sessions": len(self.sessions.list_sessions(
                limit=10000, persona_id=None)),
            "memories": self.memories.stats(persona_id=None).get("total", 0),
            "intimacy_evals": self.intimacies.count(persona_id=None),
            "user_profiles": self.profiles.count(),
            "token_usages": self.tokens.count(),
            "important_dates": len(self.important_dates.list_all()),
            "mood_entries": self.moods.count(),
        }
        self.sessions.wipe_all()
        self.memories.wipe_all()
        self.personas.wipe_all()
        self.profiles.wipe_all()  # 用户画像（含分项与版本）随用户数据清空
        self.intimacies.clear_all()  # 亲密度历史随用户数据一并清空
        self.tokens.clear_all()  # Token 用量统计随用户数据一并清空（v0.14.0）
        self.important_dates.wipe_all()  # 重要日子（v0.16.0 接线补齐）
        self.moods.wipe_all()  # 心情打卡随用户数据一并清空（v0.16.0）
        # 自动备份含同一份用户数据，须一并清除（隐私一致性，v0.16.0）
        counts["backups"] = backup_service.clear_backups(self)
        self.vectors.clear()  # 向量索引随用户数据一并清空（隐私一致性）
        self.relations.clear()  # 图谱关系边随记忆一并清空
        self.audit.add("data.deleted", object_type="user", object_id="local",
                       detail={"wiped": counts})
        logger.warning("用户数据已全部删除：%s", counts)
        return counts

    def close(self) -> None:
        self.db.close()
