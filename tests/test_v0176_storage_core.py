"""v0.17.6 后端核心+存储域修复回归测试（B-M1~B-M4 / B-L1~B-L16）。

覆盖：
- B-M1 损坏密钥隔离重建：隔离取证 + 新密钥生成 + M-1 审计链（历史密文
  告警）自动生效；IO 级失败（目录/权限）保持旧降级契约（test_maintenance 锁定）；
- B-M2 bulk_import 行级坏行跳过计数（备份不可信输入不中断其余行）；
- B-M3 Embedding 响应 NaN/Inf/非数字/float32 溢出分量统一 EmbeddingError；
- B-M4 embed 候选循环总时间预算封顶（黑洞服务不再挂起 ~80s）；
- B-L1 jobs 先进先出按 rowid（插入序）而非 id（随机 uuid 前缀）；
- B-L4 vector_store.set_error 落库前 PII 脱敏；
- B-L5 token_store.summary 读路径去写事务后聚合回归；
- B-L7 select_representatives 向量覆盖按 id 集合检查（等量不等集不 KeyError）；
- B-L8 find_similar 极短历史内容不再恒命中；
- B-L10 mood bulk_import 备注与写入路径同口径截断；
- B-L11 settings get 损坏回落系统默认（与 get_all 口径一致）；
- B-L13 流式断开（GeneratorExit）已消耗 usage 经 finally 记账且不重复；
- B-L14 persona_catalog 重入保留 is_active/created_at；
- B-L16 环境变量范围钳制（_env_int/_env_float lo/hi + MemoraConfig 端到端）。
"""
from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from memora.config import MemoraConfig, _env_float, _env_int
from memora.core import crypto, embeddings, llm_client
from memora.core.embeddings import EmbeddingClient, EmbeddingError
from memora.core.llm_client import LLMClient
from memora.core.source_selection import select_representatives
from memora.services.container import Services
from memora.storage.db import Database
from memora.storage.job_store import JobStore
from memora.storage.memory_store import MemoryStore
from memora.storage.mood_store import MoodStore
from memora.storage.persona_store import PersonaStore
from memora.storage.settings_store import SettingsStore
from memora.storage.token_store import TokenStore
from memora.storage.vector_store import VectorStore

# ── B-M1：损坏密钥隔离与重建 ────────────────────────────────────


def _insert_ciphertext_message(svc: Services) -> None:
    """直接向 messages 表写一条密文（模拟历史加密数据）。"""
    enc = crypto.encrypt("历史敏感内容")
    with svc.db.transaction() as conn:
        conn.execute(
            "INSERT INTO messages (message_id, session_id, role, content_enc,"
            " created_at) VALUES ('m1', 's1', 'user', ?, "
            "'2026-01-01T00:00:00')", (enc,))


def _reset_crypto(monkeypatch) -> None:
    """模拟「进程重启」：清 crypto 模块级缓存（test_v0175 同款范式）。

    _degraded 一并复位：mark_orphaned_ciphertext 置位后无其他复位点，
    跨测试残留会让后续用例误判降级状态。
    """
    monkeypatch.setattr(crypto, "_key", None)
    monkeypatch.setattr(crypto, "_key_path", None)
    monkeypatch.setattr(crypto, "_key_generated", False)
    monkeypatch.setattr(crypto, "_degraded", "")


def test_corrupt_key_quarantined_and_regenerated(tmp_path, monkeypatch):
    """B-M1：非 hex 损坏密钥 → 隔离取证 + 重新生成 + 审计链告警。

    此前：损坏被静默吞掉降级明文，用户看不到「历史密文不可恢复」警示
    （审计链依赖 _key_generated 置位，而损坏路径不置位）。
    """
    svc = Services(data_dir=tmp_path, db_path=tmp_path / "c.db")
    _insert_ciphertext_message(svc)
    svc.close()

    # 密钥文件损坏：非 hex 内容
    (tmp_path / "secret.key").write_text("not-a-hex-key!", encoding="ascii")
    _reset_crypto(monkeypatch)

    svc2 = Services(data_dir=tmp_path, db_path=tmp_path / "c.db")
    st = crypto.get_status()
    # M-1 审计链自动生效：init 隔离 → 审计见「文件不存在」→ 生成新密钥
    # → 探测到历史密文 → 降级告警
    assert st["encrypted"] is False
    assert "密钥文件丢失" in st["reason"]
    assert crypto.was_key_newly_generated()
    # 损坏文件隔离保留取证（内容原样）
    corrupts = list(tmp_path.glob("secret.key.corrupt-*"))
    assert len(corrupts) == 1
    assert corrupts[0].read_text(encoding="ascii") == "not-a-hex-key!"
    # 新密钥已生成：合法 64 位 hex（32 字节）
    new_hex = (tmp_path / "secret.key").read_text(encoding="ascii").strip()
    assert len(new_hex) == 64
    assert len(bytes.fromhex(new_hex)) == 32
    svc2.close()


def test_corrupt_key_wrong_length_regenerated_silently(tmp_path, monkeypatch):
    """B-M1：合法 hex 但长度异常（30 字节 ≠ 32）同样隔离重建。

    空库无历史密文 → 不告警（审计链只在有历史密文时警示），但密钥
    必须重建且损坏文件保留取证。
    """
    (tmp_path / "secret.key").write_text("aa" * 30, encoding="ascii")
    _reset_crypto(monkeypatch)

    svc = Services(data_dir=tmp_path, db_path=tmp_path / "c2.db")
    st = crypto.get_status()
    assert st["encrypted"] is True  # 空库：无历史密文，不降级
    assert crypto.was_key_newly_generated()
    corrupts = list(tmp_path.glob("secret.key.corrupt-*"))
    assert len(corrupts) == 1
    assert corrupts[0].read_text(encoding="ascii") == "aa" * 30
    new_hex = (tmp_path / "secret.key").read_text(encoding="ascii").strip()
    assert len(bytes.fromhex(new_hex)) == 32
    svc.close()


def test_valid_key_not_quarantined(tmp_path, monkeypatch):
    """B-M1 反向守卫：完好密钥绝不被探测误隔离（正常路径零影响）。"""
    svc = Services(data_dir=tmp_path, db_path=tmp_path / "c3.db")
    key_hex = (tmp_path / "secret.key").read_text(encoding="ascii").strip()
    svc.close()

    _reset_crypto(monkeypatch)
    svc2 = Services(data_dir=tmp_path, db_path=tmp_path / "c3.db")
    assert list(tmp_path.glob("secret.key.corrupt-*")) == []
    assert crypto.get_status()["encrypted"] is True
    assert not crypto.was_key_newly_generated()
    assert (tmp_path / "secret.key").read_text(encoding="ascii").strip() == key_hex
    svc2.close()


# ── B-M2：bulk_import 行级坏行跳过 ─────────────────────────────


def test_bulk_import_skips_bad_rows_keeps_good(tmp_path):
    """B-M2：数值字段非法的备份行跳过计数，其余行照常导入。

    此前：insert 的 float()/int() 抛 ValueError/TypeError 穿透 →
    已成功行已提交（半完成态）+ 重试死锁。
    """
    db = Database(tmp_path / "bi.db")
    ms = MemoryStore(db)
    rows = [
        {"id": "g1", "content": "好行一", "confidence": 0.9},
        {"id": "b1", "content": "坏置信度行", "confidence": "abc"},
        {"id": "b2", "content": "坏locked行", "locked": []},
        {"id": "g2", "content": "好行二", "type": "preference"},
        "not-a-dict",
    ]
    imported, skipped = ms.bulk_import(rows)
    assert imported == 2
    assert skipped == 3
    assert ms.get("g1") is not None
    assert ms.get("g2") is not None
    assert ms.get("b1") is None and ms.get("b2") is None
    # 幂等语义不变：已存在行再导入仍跳过
    imported2, skipped2 = ms.bulk_import([rows[0]])
    assert (imported2, skipped2) == (0, 1)
    db.close()


# ── B-M3：Embedding 响应分量校验 ───────────────────────────────


def test_parse_rejects_dirty_components():
    """B-M3：NaN/Inf/非数字/float32 溢出分量统一 EmbeddingError。

    json.loads 默认接受 NaN/Infinity 字面量；超 float32 范围数值序列化
    溢出为 Inf——此类向量入库后 KNN 距离为 NaN，穿过距离过滤污染检索。
    """
    client = EmbeddingClient("http://svc/v1", model="m")
    bad_payloads = [
        ({"data": [{"embedding": [0.1, float("nan")]}]}, "NaN"),
        ({"data": [{"embedding": [float("inf")]}]}, "Inf"),
        ({"data": [{"embedding": ["abc"]}]}, "不是数字"),
        ({"data": [{"embedding": [None]}]}, "None"),
        ({"data": [{"embedding": [1e300]}]}, "float32"),
        ({"embeddings": [[0.1, float("nan")]]}, "NaN"),
        ({"embedding": ["x"]}, "不是数字"),
        ([[float("nan")]], "NaN"),
    ]
    for payload, needle in bad_payloads:
        with pytest.raises(EmbeddingError, match=needle):
            client._parse(payload, 1)
    # 正常向量照常通过
    assert client._parse({"data": [{"embedding": [0.1, -0.2, 3.5]}]}, 1) \
        == [[0.1, -0.2, 3.5]]


# ── B-M4：embed 总时间预算 ─────────────────────────────────────


async def test_embed_budget_caps_blackhole(monkeypatch):
    """B-M4：服务黑洞挂起（接受连接不响应）→ 预算内抛 EmbeddingError。

    旧行为：4 端点 × 2 轮 × embed_timeout（默认 10s）≈ 80s 同步挂起
    聊天主流程。预算封顶后走既有降级；连接被拒等快速失败不受影响。
    """
    monkeypatch.setattr(embeddings, "_BUDGET_SLACK", 0.01)

    class _BlackHole(httpx.AsyncClient):
        async def post(self, *args, **kwargs):
            await asyncio.sleep(30)  # 黑洞：永不返回（wait_for 会取消）

    monkeypatch.setattr(httpx, "AsyncClient", _BlackHole)
    client = EmbeddingClient("http://svc/v1", model="m", timeout=0.05)
    t0 = time.monotonic()
    with pytest.raises(EmbeddingError, match="预算"):
        await client.embed(["你好"])
    elapsed = time.monotonic() - t0
    assert elapsed < 5.0  # 预算 ≈ 0.11s；旧代码挂起 ~80s+


# ── B-L1：jobs FIFO（rowid 插入序）─────────────────────────────


def _seed_two_jobs(db: Database, kind: str) -> None:
    """按插入序种两条 pending 任务；id 字母序与插入序故意相反。"""
    with db.transaction() as conn:
        for jid, seq in (("zzz_last", 1), ("aaa_first", 2)):
            conn.execute(
                "INSERT INTO jobs (id, kind, payload_json, status,"
                " created_at, updated_at) VALUES (?, ?, ?, 'pending',"
                " '2026-01-01T00:00:00', '2026-01-01T00:00:00')",
                (jid, kind, json.dumps({"seq": seq})))


def test_claim_next_fifo_by_insertion_order(tmp_path):
    """B-L1：claim_next 按插入序（rowid）领取——id 是随机 uuid 前缀非 FIFO。"""
    db = Database(tmp_path / "fifo.db")
    js = JobStore(db)
    _seed_two_jobs(db, "fifo")
    first = js.claim_next()
    assert first is not None and first["id"] == "zzz_last"  # 先插入者先领取
    assert first["payload"] == {"seq": 1}
    second = js.claim_next()
    assert second is not None and second["id"] == "aaa_first"
    assert js.claim_next() is None
    db.close()


def test_pending_id_and_payload_earliest_by_rowid(tmp_path):
    """B-L1：pending_id / pending_payload 同样返回最早插入行（合并入队用）。"""
    db = Database(tmp_path / "pend.db")
    js = JobStore(db)
    _seed_two_jobs(db, "ge")
    assert js.pending_id("ge") == "zzz_last"
    assert js.pending_payload("ge") == {"seq": 1}
    db.close()


# ── B-L4：vector_store 错误文本脱敏 ────────────────────────────


def test_set_error_masks_pii(tmp_path):
    """B-L4：错误文本落 vec_meta 前经 logmask 脱敏（可能回显用户查询）。"""
    db = Database(tmp_path / "vs.db")
    vs = VectorStore(db)
    if not vs.available:
        pytest.skip("sqlite-vec 不可用")
    vs.set_error("维度不符：查询 13812345678 与索引不一致")
    err = vs.error()
    assert "13812345678" not in err
    assert "[手机号已脱敏]" in err
    assert "维度不符" in err  # 非 PII 内容保留
    db.close()


# ── B-L5：token_store.summary 读路径回归 ───────────────────────


def test_token_summary_aggregates_without_write_txn(tmp_path):
    """B-L5 回归：summary 去掉写事务包裹后聚合结果不变（纯读走 _conn）。"""
    db = Database(tmp_path / "tk.db")
    ts = TokenStore(db)
    ts.record("chat", "m", 10, 5, 15, 2)
    s = ts.summary()
    assert s["totals"]["calls"] == 1
    assert s["totals"]["prompt_tokens"] == 10
    assert s["totals"]["completion_tokens"] == 5
    assert s["totals"]["total_tokens"] == 15
    assert s["totals"]["reasoning_tokens"] == 2
    assert s["scenes"][0]["scene"] == "chat"
    db.close()


# ── B-L7：来源选择覆盖检查 ─────────────────────────────────────


def test_select_representatives_set_coverage_not_count():
    """B-L7：覆盖检查按 id 集合——「等量不等集」降级而不 KeyError。

    旧实现只比数量：部分 id 缺失 + 恰好等量多余 id 时 nvec[best["id"]]
    抛 KeyError，违反本模块「脏数据绝不抛异常」承诺。
    """
    pool = [{"id": f"m{i}", "confidence": 0.5, "created_at": ""}
            for i in range(1, 6)]
    ranked = list(pool)
    vectors = {f"m{i}": [1.0, 0.0] for i in range(1, 5)}
    vectors["m9"] = [0.0, 1.0]  # 与 pool 等量但集合不等（缺 m5）
    out = select_representatives(pool, vectors, ranked, limit=3)
    assert [m["id"] for m in out] == ["m1", "m2", "m3"]  # 降级 → 质量序
    # 正常路径（覆盖完整）仍走 MMR 选满 limit 条
    ok_vecs = {f"m{i}": [1.0, 0.0] for i in range(1, 6)}
    assert len(select_representatives(pool, ok_vecs, ranked, limit=3)) == 3


# ── B-L8：find_similar 短内容守卫 ──────────────────────────────


def test_find_similar_short_history_no_false_hit(tmp_path):
    """B-L8：极短历史内容（「好」）不再对任意新内容恒命中。

    空/短内容是任何内容的子串，`c in content` 恒真会让去重全库误命中；
    正常长度的双向包含判断照常工作。
    """
    db = Database(tmp_path / "fs.db")
    ms = MemoryStore(db)
    ms.insert({"id": "s1", "content": "好"})
    hits = ms.find_similar("今天天气很好啊", limit=5)
    assert "s1" not in [h["id"] for h in hits]
    # 正常长度包含判断仍生效（c in content 方向）
    ms.insert({"id": "s2", "content": "喜欢喝奶茶"})
    hits2 = ms.find_similar("喜欢喝奶茶和咖啡", limit=5)
    assert "s2" in [h["id"] for h in hits2]
    assert "s1" not in [h["id"] for h in hits2]
    db.close()


# ── B-L10：mood 导入备注截断 ───────────────────────────────────


def test_mood_bulk_import_truncates_note(tmp_path):
    """B-L10：导入侧备注与写入路径（set_entry）同口径截断 _NOTE_MAX=500。"""
    db = Database(tmp_path / "mo.db")
    ms = MoodStore(db)
    n = ms.bulk_import([
        {"day": "2026-01-01", "mood": "good", "note": "长" * 600},
    ])
    assert n == 1
    entry = ms.get("2026-01-01")
    assert entry is not None
    assert len(entry["note"]) == 500
    db.close()


# ── B-L11：settings 损坏回落口径 ───────────────────────────────


def test_settings_corrupt_falls_back_to_system_default(tmp_path):
    """B-L11：行存在但 JSON 损坏 → 回落系统默认（与 get_all 口径一致）。

    此前回落调用方传入的 default：同一损坏键经 get/get_all 两条路径
    得到两种结果。
    """
    db = Database(tmp_path / "st.db")
    ss = SettingsStore(db)
    with db.transaction() as conn:
        conn.execute(
            "UPDATE settings SET value_json = '{broken' "
            "WHERE key = 'memory_enabled'")
    assert ss.get("memory_enabled", False) is True  # DEFAULT_SETTINGS 值
    assert ss.get_all()["memory_enabled"] is True   # 两条路径口径一致
    # 系统默认没有的键：仍回落调用方 default（无默认可参考）
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO settings (key, value_json, updated_at)"
            " VALUES ('custom_key', '{bad', '2026-01-01T00:00:00')")
    assert ss.get("custom_key", "fallback") == "fallback"
    db.close()


# ── B-L13：流式断开 usage 记账 ─────────────────────────────────


async def test_stream_disconnect_still_records_usage(monkeypatch):
    """B-L13：客户端断开（生成器 aclose）→ 已消耗 usage 经 finally 记账。

    旧实现 _record 只在循环正常走完时执行：传输中断/断开时已消耗
    token 不记账。正常走完路径恰好记一次（finally 不重复）。
    """
    monkeypatch.setattr(llm_client, "_global_sem", None)
    # usage chunk 在前（部分服务端中途下发）、内容在后——取回内容即已捕获 usage
    sse = ('data: {"choices":[],"usage":{"prompt_tokens":12,"completion_tokens":'
           '6,"total_tokens":18}}\n\n'
           'data: {"choices":[{"delta":{"content":"你"}}]}\n\n'
           "data: [DONE]\n\n")

    def handler(request):
        return httpx.Response(200, text=sse)

    class _Client(httpx.AsyncClient):
        def __init__(self, **kwargs):
            kwargs.setdefault("transport", httpx.MockTransport(handler))
            super().__init__(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    recorded: list[tuple] = []
    client = LLMClient("http://svc/v1", model="m",
                       record_usage=lambda *a: recorded.append(a))
    gen = client._stream_with_options([], 0.7, 100, "chat")
    assert await gen.__anext__() == "你"
    await gen.aclose()  # 模拟客户端断开：GeneratorExit → finally 记账
    await asyncio.sleep(0.01)  # 让内层生成器的清理任务在同一事件循环内跑完
    assert recorded == [("chat", "m", 12, 6, 18, 0)]
    # 正常走完：恰好记一次（finally 不重复记账）
    recorded.clear()
    pieces = [c async for c in client.chat_stream([], scene="chat")]
    assert "".join(pieces) == "你"
    assert recorded == [("chat", "m", 12, 6, 18, 0)]


# ── B-L14：persona_catalog 重入 ────────────────────────────────


def test_add_catalog_entry_reentry_preserves_state(tmp_path):
    """B-L14：重入只更新 name/updated_at，is_active/created_at 保留。

    旧实现 INSERT OR REPLACE 删旧行插新行：激活人格被重入调用直接
    deactivate、created_at 重置。
    """
    db = Database(tmp_path / "pc.db")
    ps = PersonaStore(db)
    ps.add_catalog_entry("p1", "旧名")
    with db.transaction() as conn:
        conn.execute(
            "UPDATE persona_catalog SET created_at = '2020-01-01T00:00:00' "
            "WHERE persona_id = 'p1'")
    assert ps.set_active("p1") is True
    ps.add_catalog_entry("p1", "新名")  # 重入
    row = db.conn.execute(
        "SELECT * FROM persona_catalog WHERE persona_id = 'p1'").fetchone()
    assert row["is_active"] == 1                    # 未被清 0
    assert row["name"] == "新名"                    # name 正常更新
    assert row["created_at"] == "2020-01-01T00:00:00"  # 未被重置
    db.close()


# ── B-L16：环境变量范围钳制 ────────────────────────────────────


def test_env_int_float_clamping(monkeypatch):
    """B-L16：越界值钳到边界并告警；非法值仍回退默认。"""
    monkeypatch.setenv("M_TEST_I", "99999")
    assert _env_int("M_TEST_I", 8700, lo=1, hi=65535) == 65535
    monkeypatch.setenv("M_TEST_I", "-5")
    assert _env_int("M_TEST_I", 6, lo=1, hi=100) == 1
    monkeypatch.setenv("M_TEST_I", "abc")
    assert _env_int("M_TEST_I", 8700, lo=1, hi=65535) == 8700
    monkeypatch.setenv("M_TEST_F", "3.5")
    assert _env_float("M_TEST_F", 0.62, lo=0.0, hi=2.0) == 2.0
    monkeypatch.setenv("M_TEST_F", "-0.5")
    assert _env_float("M_TEST_F", 0.62, lo=0.0, hi=2.0) == 0.0
    # 仅下限场景（rrf_k 负值有除零风险，无上限语义）
    monkeypatch.setenv("M_TEST_I", "-3")
    assert _env_int("M_TEST_I", 60, lo=0) == 0


def test_memora_config_clamps_env(monkeypatch):
    """B-L16 端到端：MemoraConfig 重读环境变量时按界钳制。"""
    monkeypatch.setenv("MEMORA_PORT", "99999")
    monkeypatch.setenv("MEMORA_MEMORY_TOPK", "-1")
    monkeypatch.setenv("MEMORA_VECTOR_MAX_DISTANCE", "5")
    monkeypatch.setenv("MEMORA_RRF_K", "-10")
    c = MemoraConfig()
    assert c.port == 65535
    assert c.memory_top_k == 1
    assert c.vector_max_distance == 2.0
    assert c.rrf_k == 0
