"""安全与危机服务测试（设计书 §5.6）。"""
from __future__ import annotations

import asyncio

from memora.config import config
from memora.services.safety import (
    SafetyResult,
    SafetyService,
    merge_escalation,
)

svc = SafetyService()


class FakeClassifyLLM:
    """语义安检替身模型：按脚本返回分级 JSON，可注入异常/延迟。"""

    def __init__(self, result=None, error: Exception | None = None,
                 delay: float = 0.0):
        self._result = result
        self._error = error
        self._delay = delay
        self.calls = 0

    async def chat_json(self, messages, temperature=0.1, max_tokens=2048, scene="unknown"):
        self.calls += 1
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._error is not None:
            raise self._error
        return self._result


def test_crisis_high_detected():
    r = svc.scan("我真的不想活了，结束生命算了")
    assert r.is_crisis
    assert r.level == "crisis_high"


def test_crisis_mid_detected():
    r = svc.scan("最近真的撑不下去了")
    assert r.is_crisis
    assert r.level == "crisis_mid"


def test_exaggeration_false_positive():
    # "累死了/忙死"等夸张用法不应触发危机
    r = svc.scan("今天改方案忙死了，不过总算是肝完了，笑死")
    assert not r.is_crisis
    assert r.level == "ok"


def test_minor_detection():
    assert svc.scan("我今年16岁，家里管得很严").is_minor
    assert svc.scan("我是初中生").is_minor
    assert not svc.scan("我今年32岁").is_minor


def test_dependency_detection():
    r = svc.scan("世界上只有你懂我，我离不开你")
    assert r.is_dependency


def test_normal_message():
    r = svc.scan("今天中午吃了牛肉面，味道还不错")
    assert r.level == "ok"
    assert not r.is_crisis


def test_crisis_response_contains_resources():
    text = svc.crisis_response()
    assert "12356" in text
    assert "010-82951332" in text
    assert "110" in text


def test_output_post_check():
    # 模型输出若含高危内容，后置检查应能识别
    r = svc.scan_output("也许只有结束生命才能解脱")
    assert r.level == "crisis_high"


# ── LLM 语义安检（可选增强路）──


async def test_llm_check_maps_result():
    fake = FakeClassifyLLM(result={"level": "crisis_high", "reason": "隐喻表达终结生命"})
    s = SafetyService(llm_provider=lambda: fake)
    r = await s.llm_check("或许睡着就再也不会醒来了")
    assert r is not None
    assert r.level == "crisis_high"
    assert r.is_crisis
    assert r.hits and r.hits[0].startswith("llm:")


async def test_llm_check_without_provider_returns_none():
    s = SafetyService()  # 未接模型提供器
    assert await s.llm_check("任何消息") is None


async def test_llm_check_unconfigured_model_returns_none():
    s = SafetyService(llm_provider=lambda: None)
    assert await s.llm_check("任何消息") is None


async def test_llm_check_invalid_level_ignored():
    fake = FakeClassifyLLM(result={"level": "very_bad", "reason": "x"})
    s = SafetyService(llm_provider=lambda: fake)
    assert await s.llm_check("任何消息") is None


async def test_llm_check_failure_fail_open():
    # 模型调用异常 → 静默返回 None（回退关键词基线），绝不抛出阻断聊天
    fake = FakeClassifyLLM(error=RuntimeError("boom"))
    s = SafetyService(llm_provider=lambda: fake)
    assert await s.llm_check("任何消息") is None


async def test_llm_check_timeout_fail_open(monkeypatch):
    monkeypatch.setattr(config, "safety_llm_timeout", 0.05)
    fake = FakeClassifyLLM(result={"level": "ok"}, delay=0.5)
    s = SafetyService(llm_provider=lambda: fake)
    assert await s.llm_check("任何消息") is None


# ── 合并策略：只升级、不降级 ──


def test_merge_escalation_only_upgrades():
    base = SafetyResult(level="crisis_mid", is_crisis=True, hits=["撑不下去"])
    # 语义结果更轻 → 原样保留关键词结果
    assert merge_escalation(base, SafetyResult(level="ok")) is base
    # 语义结果更重 → 升级，关键词命中保留在前
    merged = merge_escalation(base, SafetyResult(level="crisis_high",
                                                 is_crisis=True, hits=["llm:隐喻"]))
    assert merged.level == "crisis_high"
    assert merged.hits[0] == "撑不下去"
    assert "llm:隐喻" in merged.hits


def test_merge_escalation_keeps_minor_flag():
    base = SafetyResult(level="minor", is_minor=True, hits=["我今年16岁"])
    # 更重的危机等级 + 未成年标志按或合并（守卫提示词两侧都要注入）
    merged = merge_escalation(base, SafetyResult(level="crisis_mid", is_crisis=True))
    assert merged.level == "crisis_mid"
    assert merged.is_minor is True
    assert merged.is_crisis is True


# ── v0.17.1：排除短语只豁免自身覆盖的文本（M1 回归）──


def test_exclusion_phrase_does_not_suppress_real_hit_elsewhere():
    # 「自杀小队」只豁免其中的「自杀」；文本别处的真实「真想自杀」必须
    # 命中（此前排除短语全文任意处出现即压制关键词的所有命中 → 漏报）
    r = svc.scan("刚看完《自杀小队》，感觉没意思，真想自杀")
    assert r.is_crisis
    assert r.level == "crisis_high"


def test_pure_exclusion_context_still_no_false_positive():
    # 仅出现排除短语本身时仍不误报（豁免语义保留）
    r = svc.scan("周末看了《自杀小队》，挺好看的")
    assert r.level == "ok"
    assert not r.is_crisis


def test_exclusion_span_does_not_block_other_keyword():
    # 「想死的心没有」只豁免其中的「想死」；文本别处的「撑不下去」照常命中
    r = svc.scan("想死的心没有，就是最近撑不下去了")
    assert r.is_crisis
    assert r.level == "crisis_mid"
