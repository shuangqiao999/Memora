"""日志脱敏（v0.5.0 隐私加固）：防止用户隐私经日志/错误回溯外泄。

- mask(text)：对文本中的常见个人敏感信息（手机号/身份证号/银行卡号/
  邮箱地址）打码；
- MaskFilter：logging 过滤器，对日志消息、字符串参数与异常回溯统一
  脱敏；由 create_app 在启动时安装到现有日志处理器（幂等）。

设计原则：脱敏失败绝不阻断日志输出（宁可漏码、不可丢日志）。
"""
from __future__ import annotations

import logging
import re
import traceback

# 顺序敏感：长号码必须排在短号码之前，避免被短模式先截断后残留尾段。
# - 身份证号（18 位含校验位）最先；
# - 银行卡号（16-19 位）次之：16-19 位且以 1[3-9] 开头的号码若先走手机号
#   模式会只吃掉前 11 位、残留 5-8 位明文（v0.17.2 修复），故整段先吞；
# - 手机号（11 位）最后兜底（此时 ≥16 位的连续数字已被卡号模式处理）。
_PATTERNS: tuple[tuple[re.Pattern, str], ...] = (
    # 身份证号（18 位，含末位 X）
    (re.compile(r"\d{6}(?:19|20)\d{2}(?:0[1-9]|1[0-2])"
                r"(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx]"),
     "[身份证号已脱敏]"),
    # 银行卡号（16-19 位连续数字）——先于手机号，整段吞掉长号码
    (re.compile(r"\d{16,19}"), "[卡号已脱敏]"),
    # 手机号（11 位，1[3-9] 开头）
    (re.compile(r"1[3-9]\d{9}"), "[手机号已脱敏]"),
    # 邮箱地址
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "[邮箱已脱敏]"),
)


def mask(text: str) -> str:
    """对文本中的常见 PII 模式打码（幂等；空串直通）。"""
    if not text:
        return text or ""
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text


class MaskFilter(logging.Filter):
    """日志过滤器：消息文本、字符串参数与异常回溯统一脱敏。"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.msg, str):
                record.msg = mask(record.msg)
            if record.args:
                args = (record.args if isinstance(record.args, tuple)
                        else (record.args,))
                record.args = tuple(mask(a) if isinstance(a, str) else a
                                    for a in args)
            # 异常回溯：预渲染并打码（logging.Formatter 优先使用
            # 已缓存的 exc_text，不会重复渲染）
            if record.exc_info and not record.exc_text:
                record.exc_text = mask(
                    "".join(traceback.format_exception(*record.exc_info)))
        except Exception:  # 脱敏失败不阻断日志（宁可漏码、不可丢日志）
            pass
        return True


def install_mask_filter() -> None:
    """把脱敏过滤器安装到所有现有日志处理器与兜底处理器（幂等）。

    覆盖 root / uvicorn 全家 / memora 的处理器；logger 级过滤器只对
    本 logger 直接发出的记录生效， propagated 记录须由处理器级过滤器
    拦截，因此安装到处理器上。lastResort 兜底处理器（无处理器时
    WARNING+ 走 stderr）同样安装。
    """
    filt = MaskFilter()
    targets: list[logging.Handler] = list(logging.getLogger().handlers)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "memora"):
        targets.extend(logging.getLogger(name).handlers)
    if logging.lastResort is not None:
        targets.append(logging.lastResort)
    for handler in targets:
        if not any(isinstance(f, MaskFilter) for f in handler.filters):
            handler.addFilter(filt)
