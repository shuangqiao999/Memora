"""日志脱敏测试（v0.5.0）：PII 模式打码、MaskFilter 消息/回溯脱敏、
安装幂等性与真实处理器输出验证。"""
from __future__ import annotations

import logging
import sys

from memora.core.logmask import MaskFilter, install_mask_filter, mask


def test_mask_pii_patterns():
    assert mask("联系我 13812345678 谢谢") == "联系我 [手机号已脱敏] 谢谢"
    # 身份证（18 位含校验位）优先于银行卡号匹配
    assert mask("身份证 11010120050101123X") == "身份证 [身份证号已脱敏]"
    assert mask("卡号 6222021234567890123") == "卡号 [卡号已脱敏]"
    assert mask("邮箱 foo.bar@example.com") == "邮箱 [邮箱已脱敏]"
    # 边界：空串直通、无隐私文本不变、幂等（重复打码不再变化）
    assert mask("") == ""
    assert mask("普通文本无隐私") == "普通文本无隐私"
    once = mask("手机 13812345678")
    assert mask(once) == once


def test_mask_filter_masks_msg_and_traceback():
    f = MaskFilter()
    rec = logging.LogRecord("t", logging.INFO, __file__, 1,
                            "手机号 13912345678", None, None)
    assert f.filter(rec) is True
    assert "13912345678" not in rec.msg
    assert "[手机号已脱敏]" in rec.msg

    # 字符串参数同样打码
    rec2 = logging.LogRecord("t", logging.INFO, __file__, 1,
                             "用户 %s", ("卡号 6222020022334455667",), None)
    assert f.filter(rec2)
    assert "6222020022334455667" not in rec2.args[0]

    # 异常回溯：预渲染并打码（Formatter 优先用已缓存的 exc_text）
    try:
        raise ValueError("泄露 15800001111 了")
    except ValueError:
        rec3 = logging.LogRecord("t", logging.ERROR, __file__, 1, "失败",
                                 None, sys.exc_info())
    assert f.filter(rec3)
    assert rec3.exc_text and "15800001111" not in rec3.exc_text
    assert "[手机号已脱敏]" in rec3.exc_text


def test_install_idempotent(caplog):
    """install_mask_filter 幂等（重复安装不叠加过滤器），且安装后
    真实日志输出经处理器脱敏。"""
    install_mask_filter()
    install_mask_filter()
    root = logging.getLogger()
    for h in root.handlers:
        n = sum(1 for f in h.filters if isinstance(f, MaskFilter))
        assert n <= 1

    caplog.set_level(logging.ERROR, logger="memora.test")
    logging.getLogger("memora.test").error("手机号 13712345678")
    assert "[手机号已脱敏]" in caplog.text
    assert "13712345678" not in caplog.text


# ── v0.17.5 回归：新模式 + 容器参数脱敏 + 标量保护 ─────────────


def test_mask_legacy_id_and_landline():
    # 老式 15 位身份证（6 位地区 + 2 位年 + 2 位月 + 2 位日 + 3 位顺序）
    assert mask("旧证 110101900101301 完毕") == "旧证 [身份证号已脱敏] 完毕"
    # 固定电话（带/不带连字符）
    assert mask("办公 010-12345678") == "办公 [固话已脱敏]"
    assert mask("办公 075512345678 谢谢") == "办公 [固话已脱敏] 谢谢"
    # 新模式不误伤：11 位手机号仍走手机号模式、普通短数字串不变
    assert mask("手机 13812345678") == "手机 [手机号已脱敏]"
    assert mask("订单 20260101123") == "订单 20260101123"
    # 18 位身份证仍优先于 15 位模式
    assert mask("身份证 11010120050101123X") == "身份证 [身份证号已脱敏]"


def test_mask_filter_masks_container_args():
    """容器参数（dict/list）携带 PII 时同样打码（v0.17.5）。"""
    f = MaskFilter()
    rec = logging.LogRecord("t", logging.INFO, __file__, 1,
                            "用户 %s", ({"phone": "13812345678"},), None)
    assert f.filter(rec)
    rendered = str(rec.args[0])
    assert "13812345678" not in rendered
    assert "[手机号已脱敏]" in rendered


def test_mask_filter_keeps_numeric_scalars():
    """数值标量参数不得被替换——浮点 str() 表示可能碰巧命中数字模式
    （小数部分 16 位连续数字形似卡号），替换会破坏 %d/%.1f 数值格式化
    （v0.17.5 修复过程中实测到的 TypeError 回归）。"""
    f = MaskFilter()
    delay = 1.9483746291827364  # 小数部分 16 位，形似卡号
    rec = logging.LogRecord("t", logging.WARNING, __file__, 1,
                            "第 %d 次，%.1fs 后重试：%s",
                            (1, delay, "connection refused"), None)
    assert f.filter(rec)
    # 标量参数原样保留（不被转成字符串）
    assert rec.args[0] == 1
    assert isinstance(rec.args[1], float)
    # 日志消息可正常格式化（修复前此处抛 TypeError: must be real number）
    assert "1.9s" in rec.getMessage()
