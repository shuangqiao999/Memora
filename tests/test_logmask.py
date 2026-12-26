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
