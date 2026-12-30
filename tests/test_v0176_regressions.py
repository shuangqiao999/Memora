"""v0.17.6 高危修复回归测试（第五轮深度审查 H-1a/H-1b/H-1c）。

- H-1a 多会话串扰：/health 附带 Windows 终端会话 ID（Rust 壳据此
  拒绝跨会话复用后端，防快速用户切换/RDP 下跨用户数据串扰）；
- H-1b 备份掏空链：decrypt 失败计数 + export_all 完整性校验——存在
  无法解密的数据时 /data/export 与 /data/backup 以 409 拒绝，绝不产出
  「看似完好、实为空内容」的备份（保留策略否则会用空备份淘汰完好
  旧份 → 不可逆数据丢失）；
- H-1c QQ 群聊隐私隔离：话题摘要按会话渠道前缀过滤、记忆注入群聊
  隔离（全局记忆对群聊不可见）、群聊记忆抽取绑定本群、群聊跳过
  用户画像注入。
"""
from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from memora.api import create_app
from memora.core import crypto
from memora.services.container import ExportIntegrityError, Services


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "v0176.db")
    yield s
    s.close()


@pytest.fixture()
def client(svc):
    with TestClient(create_app(svc)) as c:
        yield c


@pytest.fixture(autouse=True)
def _clean_decrypt_counter():
    """解密失败计数是进程级全局状态：每个用例前后都清零，杜绝串扰。"""
    crypto.take_decrypt_failures()
    yield
    crypto.take_decrypt_failures()


def _corrupt_summary(svc, session_id: str) -> None:
    """向会话摘要写入无法解密的假密文（模拟密钥丢失/损坏场景）。"""
    with svc.db.transaction() as conn:
        conn.execute(
            "UPDATE sessions SET summary_enc = ? WHERE id = ?",
            ("enc:v1:QUJD", session_id))


# ── H-1a 多会话隔离 ──────────────────────────────────────────


def test_health_includes_session_id(client):
    payload = client.get("/api/v1/health").json()
    assert "session_id" in payload      # 新增字段，旧版壳忽略（向后兼容）
    if os.name == "nt":
        from memora.api.routes import _windows_session_id
        sid = _windows_session_id()
        assert isinstance(sid, int) and sid > 0
        # 与进程内直调一致（结果有缓存，两次调用相同）
        assert payload["session_id"] == sid
    else:
        assert payload["session_id"] is None


# ── H-1b 导出/备份完整性 ─────────────────────────────────────


def test_decrypt_failure_counter(svc):
    assert crypto.decrypt("enc:v1:QUJD") == ""   # 假密文 → 空串
    assert crypto.take_decrypt_failures() == 1   # 且被计数
    assert crypto.take_decrypt_failures() == 0   # take 即清零
    assert crypto.decrypt("明文") == "明文"       # 明文直通不计数
    assert crypto.take_decrypt_failures() == 0


def test_export_aborts_when_undecryptable(svc):
    svc.sessions.ensure_session("desk_ok", "完好会话")
    svc.sessions.set_summary("desk_ok", "正常摘要", 0)
    healthy = svc.export_all()
    assert any(s["id"] == "desk_ok" and s["summary"] == "正常摘要"
               for s in healthy["sessions"])

    _corrupt_summary(svc, "desk_ok")
    with pytest.raises(ExportIntegrityError) as ei:
        svc.export_all()
    assert ei.value.failures >= 1

    # strict=False：显式降级仍产出（摘要被掏空为空串——仅供应急）
    loose = svc.export_all(strict=False)
    assert any(s["id"] == "desk_ok" and s["summary"] == ""
               for s in loose["sessions"])


def test_api_export_and_backup_reject_undecryptable(svc, client):
    svc.sessions.ensure_session("desk_api", "接口会话")
    svc.sessions.set_summary("desk_api", "摘要内容", 0)
    assert client.post("/api/v1/data/export").status_code == 200

    _corrupt_summary(svc, "desk_api")
    before = len(svc.audit.list_events(10, 0, "data.exported"))
    r = client.post("/api/v1/data/export")
    assert r.status_code == 409
    assert "无法解密" in r.json()["detail"]
    # 中止即不写审计（没有产出就没有新的「已导出」记录）
    assert len(svc.audit.list_events(10, 0, "data.exported")) == before

    b = client.post("/api/v1/data/backup")
    assert b.status_code == 409
    # 关键：不产出空备份 → 保留策略不运行 → 完好旧份安全
    assert not (svc.data_dir / "backups").exists()


# ── H-1c QQ 群聊隐私隔离 ─────────────────────────────────────


def test_recent_topic_context_channel_isolation(svc):
    for sid, title in [("qqg_groupA", "群A"), ("qqg_groupB", "群B"),
                       ("qqxg_spoof", "伪装前缀"),
                       ("desktop_priv", "私聊会话")]:
        svc.sessions.ensure_session(sid, title)
    svc.sessions.set_summary("qqg_groupA", "群里聊了旅行", 0)
    svc.sessions.set_summary("qqg_groupB", "群里聊了美食", 0)
    svc.sessions.set_summary("qqxg_spoof", "陷阱会话", 0)
    svc.sessions.set_summary("desktop_priv", "私密内容", 0)

    # 当前会话是群聊 → 只见其他群聊；私聊/伪装前缀不得泄入
    # （qqxg_ 若用 LIKE 'qqg_%' 会因下划线通配误命中，故用 substr）
    got_a = {t["session_id"] for t in svc.sessions.recent_topic_context(
        exclude_session_id="qqg_groupA")}
    assert got_a == {"qqg_groupB"}
    # 当前会话非群聊 → 只见非群聊；群聊摘要不外流
    got_d = {t["session_id"] for t in svc.sessions.recent_topic_context(
        exclude_session_id="desktop_priv")}
    assert got_d == {"qqxg_spoof"}


def test_visible_in_group_isolation():
    from memora.services.memory_service import MemoryService
    base = {"status": "confirmed", "confidence": 0.95,
            "content": "记忆内容", "user_id": "local"}
    g = {**base, "scope": "global", "session_id": "desktop1"}
    s1 = {**base, "scope": "session", "session_id": "qqg_groupA"}

    # 群聊：全局记忆（可能抽取自私聊/桌面）一律不可见
    assert MemoryService._visible_in(g, "qqg_groupA") is False
    # 仅绑定本群的会话记忆可见
    assert MemoryService._visible_in(s1, "qqg_groupA") is True
    assert MemoryService._visible_in(s1, "qqg_groupB") is False
    # 私聊/桌面：原语义不变
    assert MemoryService._visible_in(g, "desktop2") is True
    assert MemoryService._visible_in(s1, "desktop2") is False


async def test_extract_group_memory_bound_to_group(svc):
    inserted = await svc.memory_service.extract(
        "qqg_groupE",
        [{"role": "user", "content": "以后叫我阿蓝就好"}],
        ["m-g1"])
    assert inserted
    # 群聊抽取的记忆绑定本群（scope=session），不升为全局
    assert all(m["scope"] == "session" and m["session_id"] == "qqg_groupE"
               for m in inserted)

    desk = await svc.memory_service.extract(
        "desktop_priv2",
        [{"role": "user", "content": "我的生日是5月20日"}],
        ["m-d1"])
    assert desk
    # 私聊/桌面维持全局口径
    assert all(m["scope"] == "global" for m in desk)


class _FakeLLM:
    """替身模型：返回固定增量（对照 test_orchestrator 范式）。"""

    async def chat_stream(self, messages, temperature=0.7, max_tokens=1024,
                          scene="unknown"):
        yield "你好呀"

    async def chat(self, messages, temperature=0.7, max_tokens=2048,
                   scene="unknown"):
        return "（模拟摘要）"

    async def chat_json(self, messages, temperature=0.1, max_tokens=2048,
                        scene="unknown"):
        return []


async def test_group_chat_skips_profile_injection(svc, monkeypatch):
    svc.get_llm = lambda: _FakeLLM()  # type: ignore[method-assign]
    calls: list[str] = []
    real = svc.profile_service.injection_text

    def spy(pid):
        calls.append(str(pid))
        return real(pid)

    monkeypatch.setattr(svc.profile_service, "injection_text", spy)

    svc.sessions.ensure_session("qqg_grpX", "群聊")
    async for _ in svc.orchestrator.chat("qqg_grpX", "大家好"):
        pass
    assert calls == []                      # 群聊：不读画像

    async for _ in svc.orchestrator.chat("", "你好"):
        pass
    assert len(calls) == 1                  # 常规会话：照常读取
