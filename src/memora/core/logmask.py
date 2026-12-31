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
# - 银行卡号（16 位及以上连续数字，v0.17.6 B-L15 起开放上界）次之：
#   ≥16 位的连续数字若先走手机号模式会只吃掉前 11 位、残留尾段明文
#   （v0.17.2 修复），且开放上界堵住「20+ 位串只吞前 19 位」的泄漏
#   （B-L15），故整段先吞；
# - 老式身份证（15 位）再次：须先于手机号——15 位连续数字不会被
#   \d{16,} 匹配，但若放到手机号之后，手机号模式可能先吃掉其内部
#   11 位片段、残留明文尾段；
# - 手机号（11 位）再次（此时 ≥15 位的连续数字已被上面模式处理）；
# - 固定电话最后（要求区号 0 开头，与手机号/长号码互不抢占）。
_PATTERNS: tuple[tuple[re.Pattern, str], ...] = (
    # 身份证号（18 位，含末位 X）
    (re.compile(r"\d{6}(?:19|20)\d{2}(?:0[1-9]|1[0-2])"
                r"(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx]"),
     "[身份证号已脱敏]"),
    # 银行卡号（16 位及以上连续数字）——先于手机号，整段吞掉长号码。
    # v0.17.6（B-L15）：上界由 19 改为开放 \d{16,}。原 \d{16,19} 在 20+ 位
    # 连续数字串内贪婪匹配前 19 位后停止，残留尾段明文外泄（实测 25 位串
    # 残留 6 位）；开放式贪婪匹配吞掉整段连续数字，堵住该泄漏。更长的数字
    # 串（如订单号）被一并打码，符合「宁可多码」的隐私优先原则。
    # 注：手机号/老式身份证模式刻意不加尾边界守卫——加了会让「比目标长度
    # 多 1-2 位的连续串」整段不命中（泄漏更多），维持现有「尽量多码」权衡。
    (re.compile(r"\d{16,}"), "[卡号已脱敏]"),
    # 老式身份证号（15 位：6 位地区码 + 2 位年 + 2 位月 + 2 位日 + 3 位顺序码）
    # v0.17.5 补充；月份/日期要求合法结构以压低误报（年份仅 2 位，无更多约束）
    (re.compile(r"\d{8}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}(?!\d)"),
     "[身份证号已脱敏]"),
    # 手机号（11 位，1[3-9] 开头）
    (re.compile(r"1[3-9]\d{9}"), "[手机号已脱敏]"),
    # 固定电话（区号 3-4 位 + 号码 7-8 位，可带连字符；前后均不得紧跟
    # 数字/连字符——防止在更长的数字串内部误匹配子串，v0.17.5 实测教训）
    (re.compile(r"(?<!\d)0\d{2,3}-?\d{7,8}(?![\d-])"), "[固话已脱敏]"),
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
                new_args: list[object] = []
                for a in args:
                    if isinstance(a, str):
                        new_args.append(mask(a))
                    elif isinstance(a, (dict, list, tuple, set)):
                        # v0.17.5：容器参数（dict/list 等）可能携带 PII
                        # （如 logger.info("%s", 用户数据字典)）——渲染后
                        # 脱敏，仅当内容确实改变时替换为打码文本，否则保留
                        # 原对象（格式化行为零变化）。
                        rendered = str(a)
                        masked = mask(rendered)
                        new_args.append(masked if masked != rendered else a)
                    else:
                        # 标量参数（int/float/bool/None/异常对象）不脱敏：
                        # 其字符串表示可能碰巧命中数字模式（如浮点小数部分
                        # 16 位连续数字形似卡号），替换会破坏 %d/%.1f 等
                        # 数值格式化（实测 TypeError: must be real number）。
                        # 异常对象经 exc_info 路径另有回溯脱敏覆盖。
                        new_args.append(a)
                record.args = tuple(new_args)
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
