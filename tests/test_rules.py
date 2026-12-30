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


# ── v0.17.5 回归：「我叫做」分支崩溃修复 + 代词垃圾记忆防护 ──

def test_wommingjiao_no_crash_and_extracts():
    # H-1：原正则第一分支「我叫做」无捕获组 → group(1)=None → _clean(None)
    # 崩溃，拖垮整个抽取任务。修复后应正常提取且不再抛异常。
    cands = rules.extract_rules("我叫做小明")
    assert any("小明" in c["content"] for c in cands)
    assert all(c["source"] == "rule" for c in cands)


def test_wommingjiao_with_punctuation():
    # 带句末标点同样不崩溃、能提取
    cands = rules.extract_rules("我叫做阿蓝。")
    assert any("阿蓝" in c["content"] for c in cands)


def test_wowoai_still_works():
    # 原「我叫X」分支不受影响
    cands = rules.extract_rules("我叫小红")
    assert any("小红" in c["content"] for c in cands)


def test_pronoun_instruction_not_extracted_as_name():
    # 「我叫你过来一下」是指令而非称呼，不得产出高置信垃圾记忆
    cands = rules.extract_rules("我叫你过来一下。")
    name_cands = [c for c in cands if c.get("pattern") in ("name", "address")]
    assert name_cands == []


def test_extract_rules_never_raises_on_varied_input():
    # 防御性：各种畸形输入都不应让 extract_rules 抛异常
    for text in ["我叫做", "我叫", "我叫做你", "叫我", "叫我你", "我叫做你他她",
                 "我叫你他她就好", None, "我叫\n你", "叫我123"]:
        rules.extract_rules(text)  # 不应抛出
