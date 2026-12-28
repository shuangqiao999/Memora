"""人格卡导出/导入验收（v0.15.0）：导出内容、导入语义、名称冲突、上限与 API。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from memora.api import create_app
from memora.services.container import Services


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "cards.db")
    yield s
    s.close()


@pytest.fixture()
def client(svc):
    with TestClient(create_app(svc)) as c:
        yield c


def _identity_pid(svc, name: str) -> str:
    ident = svc.persona_service.create_identity(name)
    return str(ident["persona"]["persona_id"])


# ── 导出 ──

def test_export_card_shape(svc):
    pid = _identity_pid(svc, "小忆")
    card = svc.persona_service.export_card(pid)
    assert card["format"] == "memora-persona-card"
    assert card["version"] == 1
    assert card["app"] == "Memora"
    assert card["name"] == "小忆"
    assert card["persona_id"] == pid
    assert card["persona"]  # 人格档案非空
    assert isinstance(card["locked_fields"], list)
    # 只含人格本身：不带待确认提议/版本历史/聊天记录
    assert "pending" not in card
    assert "versions" not in card
    assert "messages" not in card


def test_export_card_missing_raises(svc):
    with pytest.raises(ValueError):
        svc.persona_service.export_card("no_such_persona")


# ── 导入语义 ──

def test_import_card_roundtrip_new_identity(svc):
    pid = _identity_pid(svc, "小忆")
    card = svc.persona_service.export_card(pid)
    before_active = svc.personas.get_active_id()

    entry = svc.persona_service.import_card(card)
    new_pid = entry["persona_id"]
    assert new_pid and new_pid != pid          # 一律新人格
    assert len(svc.persona_service.list_identities()) == 3  # 默认+小忆+导入
    # 内容一致
    new_prof = svc.personas.get_profile(new_pid)
    old_prof = svc.personas.get_profile(pid)
    assert new_prof["persona"]["stable_traits"] == \
        old_prof["persona"]["stable_traits"]
    # 导入不改变当前激活人格
    assert svc.personas.get_active_id() == before_active
    # 原有人格不受影响
    assert svc.personas.get_profile(pid) is not None


def test_import_card_name_conflict_gets_suffix(svc):
    pid = _identity_pid(svc, "小忆")
    card = svc.persona_service.export_card(pid)
    entry = svc.persona_service.import_card(card)
    assert entry["name"] == "小忆（导入）"  # 同名 → 自动加后缀


def test_import_card_invalid_raises(svc):
    with pytest.raises(ValueError):
        svc.persona_service.import_card("not-a-dict")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        svc.persona_service.import_card({"format": "other"})
    with pytest.raises(ValueError):
        svc.persona_service.import_card(
            {"format": "memora-persona-card", "persona": {}})


def test_import_card_respects_limit(svc):
    # 默认 1 个 + 新建 7 个 = 8（上限）→ 导入拒绝
    for i in range(7):
        _identity_pid(svc, f"人格{i}")
    assert len(svc.persona_service.list_identities()) == \
        svc.persona_service.MAX_PERSONAS
    with pytest.raises(ValueError):
        svc.persona_service.import_card({
            "format": "memora-persona-card",
            "persona": {"stable_traits": {}},
        })


def test_import_card_carries_locked_fields(svc):
    pid = _identity_pid(svc, "小忆")
    card = svc.persona_service.export_card(pid)
    card["locked_fields"] = ["stable_traits", "boundaries"]
    entry = svc.persona_service.import_card(card)
    prof = svc.personas.get_profile(entry["persona_id"])
    assert prof["locked_fields"] == ["stable_traits", "boundaries"]


# ── API ──

def test_api_card_export_download(svc, client):
    pid = _identity_pid(svc, "小忆")
    r = client.get(f"/api/v1/persona/identities/{pid}/card")
    assert r.status_code == 200
    card = r.json()
    assert card["format"] == "memora-persona-card"
    assert card["name"] == "小忆"
    # 中文文件名走 RFC 5987；ASCII 回退名保证兼容
    disp = r.headers.get("Content-Disposition", "")
    assert "memora-persona.memora" in disp
    assert "filename*=UTF-8''" in disp
    # 不存在 → 404
    r = client.get("/api/v1/persona/identities/no_such/card")
    assert r.status_code == 404


def test_api_card_import_roundtrip(svc, client):
    pid = _identity_pid(svc, "小忆")
    card = client.get(f"/api/v1/persona/identities/{pid}/card").json()
    before_active = svc.personas.get_active_id()

    r = client.post("/api/v1/persona/identities/import-card", json=card)
    assert r.status_code == 200
    body = r.json()
    assert body["identity"]["name"] == "小忆（导入）"
    assert body["active_id"] == before_active  # 当前人格不变

    # 非法 JSON → 400；格式不对 → 400
    r = client.post("/api/v1/persona/identities/import-card",
                    content=b"not json",
                    headers={"Content-Type": "application/json"})
    assert r.status_code == 400
    r = client.post("/api/v1/persona/identities/import-card",
                    json={"format": "wrong"})
    assert r.status_code == 400
