"""规则记忆抽取 + 敏感信息识别 — 确定性正则快速路（设计书 §5.3「规则优先」）。

零模型成本、可测试、可解释；模型抽取（memory_service._llm_extract）作为补充路。
"""
from __future__ import annotations

import re

# ── 规则抽取：每条规则 → (类型, 敏感度, 置信度, 正则, 提取函数) ──
# 提取函数接收 regex match，返回记忆内容字符串（None 表示丢弃）

_NAME_PATTERNS = [
    # 叫我 / 喊我 / 称呼我 XXX
    re.compile(r"(?:叫我|喊我|称呼我|叫(?:我)?作为)([\u4e00-\u9fa5A-Za-z0-9·]{1,12}?)(?:就好|就行|可以|呗|。|，|,|\s|$)"),
    # 我叫 XXX（后面不能跟动词性成分）
    # v0.17.5 修复：原写法第一分支「我叫做」无捕获组，命中后 group(1) 为
    # None 导致 _clean(None) 崩溃、拖垮整个抽取任务；现合并为带统一捕获组
    re.compile(r"(?:我叫做|我叫)(?![好是想在有不]) ?([\u4e00-\u9fa5·]{2,8})(?:。|，|,|！|!|\s|$)"),
]

_BIRTHDAY_RE = re.compile(
    r"(?:我的生日|生日)(?:是|在|定为)?\s*"
    r"(\d{4}年\d{1,2}月\d{1,2}日|\d{1,2}月\d{1,2}[日号]|\d{4}-\d{1,2}-\d{1,2})")

_LIKE_RE = re.compile(r"我(?:真的|特别|最|很)?喜欢([^，。！？\n；;]{1,24})")
_DISLIKE_RE = re.compile(r"我(?:真的|特别|最|很)?(?:讨厌|不喜欢|反感)([^，。！？\n；;]{1,24})")

_LIVE_RE = re.compile(r"我住(?:在|于)?([^，。！？\n；;]{2,20}?)(?:的|，|。|,|$)")
_WORK_RE = re.compile(r"我在([^，。！？\n；;]{2,20}?)(?:工作|上班|任职|读(?:书|大学)|上学)")

_FORBIDDEN_RE = re.compile(
    r"(?:不要|别再|别|不想|不许|不准)(?:再)?(?:提|说|聊|讨论|讲|问|打听)"
    r"([^，。！？\n；;]{1,16})")
_NO_MEMORY_RE = re.compile(
    r"(?:不要|别)(?:把)?(?:这个|这些|这件事)?(?:记|记住|存)(?:下来|着)?")

# 边界句式扫描（v0.4.1 内容级二次兜底）：不依赖抽取路的类型标签，
# 对候选自身文本重扫——命中即强制人工确认（「自动确认」开关无效）。
# 动词面比抽取路更宽（含「别问/不想聊」等口语指令），话题部分可空。
_BOUNDARY_SCAN_RE = re.compile(
    r"(?:不要|别再|不许|不准|不想|别)(?:再)?(?:提|说|聊|讨论|讲|问|打听)")

_AGE_RE = re.compile(r"我今年\s*(\d{1,2})\s*岁")
_MINOR_KEYWORDS = ["我是小学生", "我是初中生", "我是未成年人", "我未满十八",
                   "我还是未成年"]
# 年级表达：上/读 + 小学/初中/高中 及具体年级（「我上初二」「我读高三」等）
_GRADE_RE = re.compile(
    r"我(?:现在)?(?:在)?(?:上|读)(?:小学|初中|高中|初一|初二|初三|高一|高二|高三)")

# 敏感类别关键词（设计书 §5.3-4：健康、财务、身份、性取向、未成年人）
_SENSITIVE_KEYWORDS = {
    "健康": ["抑郁", "焦虑症", "失眠", "住院", "手术", "吃药", "心理医生",
             "双相", "确诊", "癌症", "艾滋", "性病", "怀孕", "流产"],
    "财务": ["负债", "欠了", "网贷", "信用卡逾期", "破产", "工资多少", "存款"],
    "身份": ["身份证号", "护照号", "住址是", "门牌号"],
    "性取向": ["性取向", "同性恋", "双性恋", "跨性别"],
    "家庭隐私": ["离婚", "去世", "坐牢", "家暴"],
}


def _clean(text: str) -> str:
    # B005：此处语义正是「去掉字符串两端任意标点字符」，多字符 strip 即正确用法
    return text.strip(" ，。、！？!.,;；:：~~ ")  # noqa: B005


def extract_rules(text: str) -> list[dict]:
    """从文本中做规则抽取，返回候选记忆列表。

    每项：{type, content, confidence, sensitivity, source: "rule", pattern}
    """
    out: list[dict] = []
    text = text or ""

    def add(mtype: str, content: str, conf: float, sens: str = "normal",
            pattern: str = "") -> None:
        content = _clean(content)
        if len(content) < 1:
            return
        out.append({
            "type": mtype, "content": content, "confidence": conf,
            "sensitivity": sens, "source": "rule", "pattern": pattern,
        })

    # 称呼 / 姓名
    for pat in _NAME_PATTERNS:
        for m in pat.finditer(text):
            raw = m.group(1)
            if not raw:  # 防御：捕获组未参与匹配时跳过（防 None.strip 崩溃）
                continue
            name = _clean(raw)
            # v0.17.5：排除代词/疑问词开头——「我叫你过来一下」之类是指令
            # 而非称呼（与 _LIKE_RE/_DISLIKE_RE 的代词前缀防护对齐）
            if (name and not name.startswith(("你", "他", "她", "谁", "什么"))
                    and name != "谁啊"):
                add("fact", f"希望被称为「{name}」", 0.9, "normal", "name")
                add("preference", f"喜欢的称呼：{name}", 0.85, "normal", "address")

    # 生日（审查意见 #3：生日是稳定事实而非事件——fact 型不挂 TTL、
    # 衰减极慢，避免半年后生日记忆自动过期/掉出检索排名）
    for m in _BIRTHDAY_RE.finditer(text):
        add("fact", f"生日是 {m.group(1)}", 0.9, "normal", "birthday")

    # 喜好
    for m in _LIKE_RE.finditer(text):
        obj = _clean(m.group(1))
        if obj and len(obj) >= 2 and not obj.startswith(("你", "他", "她")):
            add("preference", f"喜欢：{obj}", 0.75, "normal", "like")
    for m in _DISLIKE_RE.finditer(text):
        obj = _clean(m.group(1))
        if obj and len(obj) >= 2 and not obj.startswith(("你", "他", "她")):
            add("preference", f"不喜欢：{obj}", 0.75, "normal", "dislike")

    # 居住地 / 工作
    for m in _LIVE_RE.finditer(text):
        add("fact", f"住在 {m.group(1)}", 0.8, "normal", "live")
    for m in _WORK_RE.finditer(text):
        add("fact", f"在 {m.group(1)} 工作/学习", 0.8, "normal", "work")

    # 禁忌话题（boundary 类，高置信）
    for m in _FORBIDDEN_RE.finditer(text):
        topic = _clean(m.group(1))
        if topic:
            add("boundary", f"不希望被提及的话题：{topic}", 0.9, "normal", "forbidden")

    # 不希望被记住
    if _NO_MEMORY_RE.search(text):
        add("boundary", "用户表示不希望某些内容被记住（需人工确认范围）",
            0.6, "sensitive", "no_memory")

    # 敏感类别
    sens_hit = detect_sensitive(text)
    if sens_hit:
        for topic in sens_hit:
            out.append({
                "type": "fact", "content": f"涉及敏感信息（{topic}），需用户确认",
                "confidence": 0.7, "sensitivity": "sensitive",
                "source": "rule", "pattern": f"sensitive:{topic}",
            })

    return out


def detect_sensitive(text: str) -> list[str]:
    """返回命中的敏感类别列表（健康/财务/身份/性取向/家庭隐私）。"""
    hits = []
    for topic, words in _SENSITIVE_KEYWORDS.items():
        if any(w in (text or "") for w in words):
            hits.append(topic)
    return hits


def detect_boundary(text: str) -> list[str]:
    """返回命中的边界句式片段（v0.4.1 内容级二次兜底）。

    覆盖「不要再提/别问/不想聊/不许说/不准打听」等用户明确指令；
    与 detect_sensitive 配合，在记忆入库前对候选自身文本重扫，
    命中即强制 candidate——不信任上游（尤其模型路）的类型与敏感标签。
    """
    text = text or ""
    return sorted({m.group(0) for m in _BOUNDARY_SCAN_RE.finditer(text)})


def detect_minor(text: str) -> bool:
    """未成年人识别（设计书 §5.6：未成年人风险专门策略）。"""
    text = text or ""
    if any(k in text for k in _MINOR_KEYWORDS) or _GRADE_RE.search(text):
        return True
    m = _AGE_RE.search(text)
    if m:
        try:
            return int(m.group(1)) < 18
        except ValueError:
            return False
    return False
