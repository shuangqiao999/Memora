"""安全与危机服务测试（设计书 §5.6）。"""
from __future__ import annotations

from memora.services.safety import SafetyService

svc = SafetyService()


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
