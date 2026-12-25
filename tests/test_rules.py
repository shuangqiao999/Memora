"""规则记忆抽取测试（设计书 §5.3「规则优先」）。"""
from __future__ import annotations

from memora.core import rules


def test_name_extraction():
    cands = rules.extract_rules("以后叫我阿蓝就好")
    assert any("阿蓝" in c["content"] for c in cands)
    assert all(c["source"] == "rule" for c in cands)


def test_birthday_extraction():
    cands = rules.extract_rules("我的生日是3月14日，记得提醒我")
    assert any("3月14日" in c["content"] for c in cands)


def test_dislike_extraction():
    cands = rules.extract_rules("我最讨厌被催婚")
    assert any("被催婚" in c["content"] for c in cands)


def test_like_extraction():
    cands = rules.extract_rules("我特别喜欢喝奶茶")
    assert any("奶茶" in c["content"] for c in cands)


def test_forbidden_topic():
    cands = rules.extract_rules("不要再提我前男友这件事")
    assert any(c["type"] == "boundary" for c in cands)


def test_sensitive_detection():
    hits = rules.detect_sensitive("我最近失眠很严重，在看心理医生")
    assert "健康" in hits


def test_minor_detection():
    assert rules.detect_minor("我今年17岁")
    assert not rules.detect_minor("我今年28岁")
    assert rules.detect_minor("我上初二了")


def test_empty_text():
    assert rules.extract_rules("") == []
