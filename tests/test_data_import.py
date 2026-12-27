"""备份导出 → 导入闭环验收（v0.9.0）：合并语义、重新加密、多人格保真。"""
from __future__ import annotations

import pytest

from memora.api.routes import _SETTINGS_KEYS
from memora.services.container import Services


@pytest.fixture()
def src_data(tmp_path):
    """源库：写入一批可导出的数据，并在源库密钥仍激活时完成导出。

    注意：crypto 密钥为进程级单例（生产环境单实例），测试中先后创建
    两个 Services 会切换密钥 → 导出必须在创建目标库之前完成。
    """
    s = Services(data_dir=tmp_path / "src", db_path=tmp_path / "src.db")
    sess = s.session_service.create("测试会话")
    sid = sess["id"]
    s.session_service.add_user_message(sid, "我最喜欢喝珍珠奶茶")
    s.session_service.add_assistant_message(sid, "记下啦，珍珠奶茶！")
    s.memories.insert({"id": "mem-1", "type": "preference",
                       "content": "喜欢珍珠奶茶", "confidence": 0.9,
                       "status": "confirmed", "session_id": sid})
    s.intimacies.add(35, "亲近", "聊得很投机", session_id=sid)
    s.persona_service.update_by_user({"stable_traits": {"ai_name": "小贝"}})
    data = s.export_all()
    s.close()
    yield data


@pytest.fixture()
def dst(tmp_path, src_data):
    """目标库：全新空库（模拟换机/重装）。"""
    s = Services(data_dir=tmp_path / "dst", db_path=tmp_path / "dst.db")
    yield s, src_data
    s.close()


def test_roundtrip_on_fresh_install(dst):
    target, data = dst
    report = target.import_all(data, settings_keys=_SETTINGS_KEYS)
    # 会话与消息完整恢复（内容重新加密落库）
    assert report["sessions"]["imported"] == 1
    sessions = target.session_service.list_sessions()
    assert len(sessions) == 1
    msgs = target.session_service.get_messages(sessions[0]["id"])
    assert len(msgs) == 2
    assert "珍珠奶茶" in msgs[0]["content"]
    # 记忆恢复且可读
    assert report["memories"]["imported"] == 1
    m = target.memories.get("mem-1")
    assert m and m["content"] == "喜欢珍珠奶茶"
    # 人格恢复为独立新人格并激活（姓名跟随备份）
    ident = target.persona_service.get_active_identity()
    assert target.personas.get_profile(ident["id"])["persona"][
        "stable_traits"]["ai_name"] == "小贝"
    # 亲密度历史恢复
    assert target.intimacies.count() == 1


def test_import_is_not_plaintext(dst):
    target, data = dst
    target.import_all(data, settings_keys=_SETTINGS_KEYS)
    # 落库的消息内容必须是密文（本机密钥重新加密），而非导出明文
    row = target.db.conn.execute(
        "SELECT content_enc FROM messages LIMIT 1").fetchone()
    assert row["content_enc"].startswith("enc:v1:")


def test_reimport_idempotent(dst):
    target, data = dst
    first = target.import_all(data, settings_keys=_SETTINGS_KEYS)
    assert first["sessions"]["imported"] == 1
    second = target.import_all(data, settings_keys=_SETTINGS_KEYS)
    # 二次导入：会话/消息/记忆按 ID 跳过；亲密度去重；
    # 人格仍会新建（独立身份语义，不覆盖）
    assert second["sessions"]["imported"] == 0
    assert second["sessions"]["skipped"] == 1
    assert second["messages"]["imported"] == 0
    assert second["memories"]["imported"] == 0
    assert second["intimacy_evals"] == 0
    # v0.12.0：count() 默认按激活人格作用域——二次导入新建的人格已被
    # 激活，而历史归属首次导入的人格 → 断言改全局视图（语义不变：
    # 重复导入不产生双份历史）
    assert target.intimacies.count(persona_id=None) == 1


def test_local_data_not_overwritten(dst):
    target, data = dst
    target.import_all(data, settings_keys=_SETTINGS_KEYS)
    sid = target.session_service.list_sessions()[0]["id"]
    # 本地新增一条消息后再导入：已有消息不被覆盖，新消息照常跳过（同 ID）
    target.session_service.add_assistant_message(sid, "本地新消息")
    target.import_all(data, settings_keys=_SETTINGS_KEYS)
    msgs = target.session_service.get_messages(sid)
    assert any(m["content"] == "本地新消息" for m in msgs)


def test_invalid_file_rejected(dst):
    target, _ = dst
    with pytest.raises(ValueError):
        target.import_all({"app": "别的软件"}, settings_keys=_SETTINGS_KEYS)
    with pytest.raises(ValueError):
        target.import_all("不是字典", settings_keys=_SETTINGS_KEYS)


def test_orphan_messages_skipped(tmp_path):
    # 消息的来源会话不存在（残缺备份）→ 跳过不产生孤儿
    s = Services(data_dir=tmp_path / "o", db_path=tmp_path / "o.db")
    data = {"app": "Memora",
            "messages": [{"message_id": "orphan", "session_id": "无此会话",
                          "role": "user", "content": "孤儿消息"}]}
    report = s.import_all(data, settings_keys=_SETTINGS_KEYS)
    assert report["messages"]["imported"] == 0
    assert report["messages"]["skipped"] == 1
    s.close()


def test_legacy_single_persona_backup(tmp_path):
    # 旧版备份（只有 persona 键、无 personas 列表）也能导入
    s = Services(data_dir=tmp_path / "l", db_path=tmp_path / "l.db")
    data = {"app": "Memora",
            "persona": {"stable_traits": {"ai_name": "旧版人格"}}}
    report = s.import_all(data, settings_keys=_SETTINGS_KEYS)
    assert report["persona"].startswith("imported")
    ident = s.persona_service.get_active_identity()
    assert s.personas.get_profile(ident["id"])["persona"][
        "stable_traits"]["ai_name"] == "旧版人格"
    s.close()


def test_multi_persona_export_fidelity(tmp_path):
    # 多人格导出 → 导入：全部人格恢复，激活态保持
    s = Services(data_dir=tmp_path / "m", db_path=tmp_path / "m.db")
    s.persona_service.create_identity("人格甲")
    s.persona_service.update_by_user({"stable_traits": {"ai_name": "甲宝"}})
    s.persona_service.create_identity("人格乙")  # 激活乙
    s.persona_service.update_by_user({"stable_traits": {"ai_name": "乙宝"}})
    data = s.export_all()
    s.close()

    t = Services(data_dir=tmp_path / "m2", db_path=tmp_path / "m2.db")
    report = t.import_all(data, settings_keys=_SETTINGS_KEYS)
    # 默认人格从未编辑（未落库空壳）→ 不导出；甲、乙完整迁移
    assert report["persona"] == "imported(2)"
    active = t.persona_service.get_active_identity()
    names = {it["persona_id"]: it["name"]
             for it in t.persona_service.list_identities()}
    assert names.get(active["id"]) == "人格乙"  # 激活态跟随备份
    # 甲的内容完整迁移
    jia = [it for it in t.persona_service.list_identities()
           if it["name"] == "人格甲"][0]
    assert t.personas.get_profile(jia["persona_id"])["persona"][
        "stable_traits"]["ai_name"] == "甲宝"
    t.close()
