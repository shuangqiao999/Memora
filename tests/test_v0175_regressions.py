"""v0.17.5 全面审查修复回归测试（H-1/H-2 见 test_rules.py / test_api.py）。

覆盖：
- M-1 密钥生命周期审计（secret.key 丢失 + 库内历史密文 → 降级告警）；
- M-3 LLM 错误契约（非 JSON 响应体 / 流式传输异常 → 包成 LLMError，
  不再穿透只认 LLMError 的降级链）；
- M-4 事务重入安全（嵌套 transaction() 不得提前提交外层半截语句）；
- M-5 persona_eval 入队对齐无痕/不记忆双闸 + 去重。
"""
from __future__ import annotations

import asyncio

import httpx
import pytest

from memora.core import crypto, llm_client
from memora.core.llm_client import LLMClient, LLMError
from memora.services.container import Services
from memora.storage.db import Database

# ── M-4：事务重入安全 ──────────────────────────────────────────


def test_nested_transaction_no_early_commit(tmp_path):
    """嵌套 transaction()：内层退出不得提交外层未提交语句。

    复现 vector_store.ensure_table 模式——外层事务内调用内层事务；
    内层若重新进入 `with conn:` 会提前 COMMIT 外层语句，外层随后
    回滚时内层写入已固化（索引与元信息不一致的根源）。
    """
    db = Database(tmp_path / "nested.db")
    db.conn.execute("CREATE TABLE IF NOT EXISTS t_probe (a INTEGER)")

    # 场景 1：外层正常结束 → 内外写入都在库（一次性提交）
    with db.transaction() as conn:
        conn.execute("INSERT INTO t_probe VALUES (1)")
        with db.transaction() as conn2:  # 重入：只复用连接
            conn2.execute("INSERT INTO t_probe VALUES (2)")
    rows = db.conn.execute(
        "SELECT count(*) FROM t_probe WHERE a IN (1, 2)").fetchone()[0]
    assert rows == 2

    # 场景 2：外层失败回滚 → 内层写入一并消失（内层不得单独提交）
    with pytest.raises(RuntimeError), db.transaction() as conn:
        conn.execute("INSERT INTO t_probe VALUES (3)")
        with db.transaction() as conn2:
            conn2.execute("INSERT INTO t_probe VALUES (4)")
        raise RuntimeError("外层失败")
    rows = db.conn.execute(
        "SELECT count(*) FROM t_probe WHERE a IN (3, 4)").fetchone()[0]
    assert rows == 0
    db.close()


def test_transaction_reentrant_depth_reset_after_error(tmp_path):
    """重入深度在外层异常后必须复位（否则后续事务被误判为重入）。"""
    db = Database(tmp_path / "depth.db")
    db.conn.execute("CREATE TABLE IF NOT EXISTS t_probe (a INTEGER)")
    with pytest.raises(RuntimeError), db.transaction() as conn:
        with db.transaction():
            pass
        raise RuntimeError("boom")
    # 深度已复位：新事务正常提交
    with db.transaction() as conn:
        conn.execute("INSERT INTO t_probe VALUES (9)")
    assert db.conn.execute(
        "SELECT count(*) FROM t_probe WHERE a = 9").fetchone()[0] == 1
    db.close()


# ── M-1：密钥生命周期审计 ──────────────────────────────────────


def _insert_ciphertext_message(svc: Services) -> None:
    """直接向 messages 表写一条密文（模拟历史加密数据）。"""
    enc = crypto.encrypt("历史敏感内容")
    with svc.db.transaction() as conn:
        conn.execute(
            "INSERT INTO messages (message_id, session_id, role, content_enc,"
            " created_at) VALUES ('m1', 's1', 'user', ?, "
            "'2026-01-01T00:00:00')", (enc,))


def test_key_lost_with_existing_ciphertext_raises_alarm(tmp_path, monkeypatch):
    """密钥文件丢失 + 库内有历史密文 → 加密状态降级并说明原因。

    此前：静默生成新密钥，旧密文全部解为空，状态仍显示「加密正常」。
    """
    svc = Services(data_dir=tmp_path, db_path=tmp_path / "k.db")
    _insert_ciphertext_message(svc)
    svc.close()

    # 模拟「进程重启 + 密钥文件丢失」：清模块缓存、删密钥文件
    (tmp_path / "secret.key").unlink()
    monkeypatch.setattr(crypto, "_key", None)
    monkeypatch.setattr(crypto, "_key_path", None)
    monkeypatch.setattr(crypto, "_key_generated", False)

    svc2 = Services(data_dir=tmp_path, db_path=tmp_path / "k.db")
    st = crypto.get_status()
    assert st["encrypted"] is False
    assert "密钥文件丢失" in st["reason"]
    svc2.close()


def test_key_present_with_ciphertext_no_alarm(tmp_path, monkeypatch):
    """密钥文件在场：即使有历史密文也不告警（正常路径零影响）。"""
    svc = Services(data_dir=tmp_path, db_path=tmp_path / "k.db")
    _insert_ciphertext_message(svc)
    svc.close()

    monkeypatch.setattr(crypto, "_key", None)  # 模拟重启（密钥文件保留）
    svc2 = Services(data_dir=tmp_path, db_path=tmp_path / "k.db")
    assert crypto.get_status()["encrypted"] is True
    svc2.close()


def test_fresh_install_without_key_file_is_silent(tmp_path):
    """全新安装（无密钥文件 + 空库）：静默生成密钥，状态正常。"""
    svc = Services(data_dir=tmp_path, db_path=tmp_path / "fresh.db")
    st = crypto.get_status()
    assert st["encrypted"] is True
    assert (tmp_path / "secret.key").exists()
    svc.close()


# ── M-3：LLM 错误契约 ──────────────────────────────────────────


@pytest.fixture(autouse=True)
def _isolate_llm(monkeypatch):
    """信号量复位 + 退避 sleep 置空（与 test_llm_client.py 同策略）。"""
    monkeypatch.setattr(llm_client, "_global_sem", None)

    async def _no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _no_sleep)


def _mock_client(handler):
    class _Client(httpx.AsyncClient):
        def __init__(self, **kwargs):
            kwargs.setdefault("transport", httpx.MockTransport(handler))
            super().__init__(**kwargs)

    return _Client


def test_non_json_response_raises_llm_error(monkeypatch):
    """200 但响应体不是 JSON → LLMError（裸 ValueError 会穿透降级链）。"""
    def handler(request):
        return httpx.Response(200, text="<html>Bad Gateway</html>")

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    client = LLMClient("http://svc/v1", model="m")
    with pytest.raises(LLMError):
        asyncio.run(client.chat([{"role": "user", "content": "你好"}]))


def test_stream_transport_error_raises_llm_error(monkeypatch):
    """流式建立连接即失败（传输层异常）→ 包成 LLMError。"""
    def handler(request):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    client = LLMClient("http://svc/v1", model="m")

    async def _collect():
        async for _ in client.chat_stream(
                [{"role": "user", "content": "你好"}]):
            pass

    with pytest.raises(LLMError):
        asyncio.run(_collect())


def test_transport_error_still_triggers_fallback(monkeypatch):
    """主模型连接失败 → 降级链接管备用模型（错误契约修复的核心收益）。"""
    calls: list[str] = []

    def handler(request):
        calls.append(str(request.url))
        if "primary" in str(request.url):
            raise httpx.ConnectError("primary down")
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "备用回复"}}]})

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    primary = LLMClient("http://primary/v1", model="m", max_retries=0)
    fallback = LLMClient("http://backup/v1", model="fb", max_retries=0)
    primary._fallbacks = [fallback]
    out = asyncio.run(primary.chat([{"role": "user", "content": "你好"}]))
    assert out == "备用回复"
    assert len(calls) == 2


# ── M-5：persona_eval 入队双闸 + 去重 ──────────────────────────


class FakeLLM:
    """替身模型：固定增量流式输出。"""

    async def chat_stream(self, messages, temperature=0.7, max_tokens=1024,
                          scene="unknown"):
        yield "你好呀。"

    async def chat(self, messages, temperature=0.7, max_tokens=2048,
                   scene="unknown"):
        return "（模拟）"

    async def chat_json(self, messages, temperature=0.1, max_tokens=2048,
                        scene="unknown"):
        return []


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "m5.db")
    s.get_llm = lambda: FakeLLM()  # type: ignore[method-assign]
    yield s
    s.close()


async def _chat_one_turn(svc: Services, session_id: str = "") -> str:
    done_sid = ""
    async for ev in svc.orchestrator.chat(session_id, "今天聊聊天吧"):
        if ev["event"] == "done":
            done_sid = ev["data"]["session_id"]
    return done_sid


async def test_persona_eval_enqueued_normally(svc):
    await _chat_one_turn(svc)
    assert svc.jobs.has_pending("persona_eval")


async def test_persona_eval_skipped_when_memory_disabled(svc):
    svc.settings.set("memory_enabled", False)
    await _chat_one_turn(svc)
    assert not svc.jobs.has_pending("persona_eval")


async def test_persona_eval_skipped_in_traceless_session(svc):
    sid = await _chat_one_turn(svc, "")
    svc.sessions.set_memory_disabled(sid, True)
    # 清掉首轮入队的任务，验证第二轮（无痕）不再入队
    job_id = svc.jobs.pending_id("persona_eval")
    assert job_id
    svc.jobs.mark_done(job_id)
    await _chat_one_turn(svc, sid)
    assert not svc.jobs.has_pending("persona_eval")


async def test_persona_eval_deduped_when_pending(svc):
    # 已有同类型任务排队 → 新一轮聊天不重复入队
    svc.jobs.enqueue("persona_eval", {"session_id": "sentinel"})
    await _chat_one_turn(svc)
    payload = svc.jobs.pending_payload("persona_eval")
    assert payload == {"session_id": "sentinel"}


# ── M-2：备份版本号 + 导入容错 ─────────────────────────────────


def _fake_backup() -> dict:
    """构造含坏行/孤儿行的备份文件（模拟手改损坏的导出文件）。"""
    return {
        "app": "Memora",
        "backup_version": 1,
        "settings": {},
        "sessions": [
            {"id": "s-ok", "title": "正常会话", "summary": "",
             "summary_upto": 0, "intimacy": 0, "memory_disabled": 0,
             "extract_upto": 0, "persona_id": "local",
             "created_at": "2026-01-01T00:00:00",
             "updated_at": "2026-01-01T00:00:00"},
            {"id": "s-bad", "title": "损坏行", "summary": "",
             "summary_upto": "不是数字", "intimacy": 0,
             "memory_disabled": 0, "extract_upto": 0,
             "persona_id": "local",
             "created_at": "2026-01-01T00:00:00",
             "updated_at": "2026-01-01T00:00:00"},
        ],
        "messages": [
            {"message_id": "m-ok", "session_id": "s-ok", "role": "user",
             "content": "你好", "sensitivity": "normal", "trace_id": "",
             "created_at": "2026-01-01T00:00:01"},
            # 孤儿消息（来源会话不存在/被跳过）→ 计入跳过
            {"message_id": "m-orphan", "session_id": "s-none", "role": "user",
             "content": "x", "created_at": "2026-01-01T00:00:02"},
        ],
        "memories": [],
        "personas": [],
    }


def test_import_skips_bad_rows_without_half_state(tmp_path):
    """坏行跳过+计数，其余数据正常入库。

    此前 bulk_import_sessions 对 summary_upto 等裸 int()，单条坏数据
    抛 ValueError 回滚整个导入事务（人格已先行提交 → 半完成态）。
    """
    dst = Services(data_dir=tmp_path / "b", db_path=tmp_path / "b.db")
    report = dst.import_all(_fake_backup())
    assert report["sessions"] == {"imported": 1, "skipped": 1}
    assert report["messages"] == {"imported": 1, "skipped": 1}
    # 好会话与其消息确实入库（导入未整体回滚）
    assert dst.sessions.get_session("s-ok") is not None
    assert len(dst.sessions.get_recent_messages("s-ok", 10)) == 1
    dst.close()


def test_import_rejects_wrong_structure_before_writing(tmp_path):
    """核心列表字段类型异常 → 写库前即报错（无半提交状态）。"""
    dst = Services(data_dir=tmp_path, db_path=tmp_path / "c.db")
    data = _fake_backup()
    data["sessions"] = {"id": "s-ok"}  # 应为列表
    with pytest.raises(ValueError):
        dst.import_all(data)
    # 报错发生在任何写入之前：库内无任何会话
    assert dst.sessions.list_sessions(limit=10) == []
    dst.close()


def test_export_carries_backup_version(tmp_path):
    """导出文件携带格式版本号；导入报告回显来源版本。"""
    svc = Services(data_dir=tmp_path, db_path=tmp_path / "d.db")
    export = svc.export_all()
    assert export["backup_version"] == 1
    report = svc.import_all(export)
    assert report["backup_version"] == 1
    svc.close()


# ── API 边界：人格补丁校验 + 消息删除归属 ──────────────────────


@pytest.fixture()
def client(tmp_path):
    from fastapi.testclient import TestClient

    from memora.api import create_app
    s = Services(data_dir=tmp_path, db_path=tmp_path / "api5.db")
    app = create_app(s)
    with TestClient(app) as c:
        yield c
    s.close()


def test_persona_patch_rejects_bad_type(client):
    """humor_level 应为整数——脏值不得落库（否则污染后续每轮聊天）。"""
    r = client.patch("/api/v1/persona",
                     json={"patch": {"stable_traits": {"humor_level": "high"}}})
    assert r.status_code == 400
    r2 = client.get("/api/v1/persona")
    assert r2.json()["persona"]["stable_traits"]["humor_level"] != "high"


def test_persona_patch_rejects_bool_as_int(client):
    """bool 是 int 子类，但 True 不是合法的整数型人格字段。"""
    r = client.patch("/api/v1/persona",
                     json={"patch": {"stable_traits.humor_level": True}})
    assert r.status_code == 400


def test_persona_patch_rejects_unknown_field(client):
    r = client.patch("/api/v1/persona",
                     json={"patch": {"stable_traits.nonexistent": "x"}})
    assert r.status_code == 400


def test_persona_patch_accepts_valid_shapes(client):
    """两种合法补丁格式均放行：点号叶键与节级嵌套字典。"""
    r = client.patch("/api/v1/persona",
                     json={"patch": {"stable_traits.ai_name": "小诺"}})
    assert r.status_code == 200
    r = client.patch("/api/v1/persona",
                     json={"patch": {"boundaries": {"crisis_policy": "standard"}}})
    assert r.status_code == 200


def test_delete_message_checks_session_ownership(client):
    """路径错配不得跨会话删消息；正确归属才删除。"""
    svc = client.app.state.services
    s1 = svc.sessions.create_session("会话A")
    s2 = svc.sessions.create_session("会话B")
    m = svc.sessions.add_message(s1["id"], "user", "会话A的消息")
    mid = m["message_id"]
    # 消息属 s1、URL 却写 s2 → 404 且消息未被删
    r = client.delete(f"/api/v1/sessions/{s2['id']}/messages/{mid}")
    assert r.status_code == 404
    row = svc.sessions.get_message_by_id(mid)
    assert row is not None and row["status"] == "normal"
    # 正确归属 → 删除成功
    r = client.delete(f"/api/v1/sessions/{s1['id']}/messages/{mid}")
    assert r.status_code == 200
    assert svc.sessions.get_message_by_id(mid)["status"] == "deleted"
