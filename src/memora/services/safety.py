"""安全与危机服务（设计书 §5.6）。

- 中文危机关键词识别（高级/中级两档）+ 未成年识别 + 依赖信号识别；
- 危机模板回复（审核过的兜底话术，模板优先于模型自由生成）；
- 转介资源（数据文件驱动，可随版本更新）；
- 模型输出后置检查；
- LLM 语义安检（可选增强路，MEMORA_SAFETY_LLM / 隐私设置 safety_llm_check）：
  捕捉关键词漏检的换说法危机表达；只升级不降级，失败即回退关键词基线。
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

from ..config import config
from ..core import rules as core_rules

logger = logging.getLogger(__name__)

_PACKAGE_DATA = Path(__file__).resolve().parent.parent / "data"

# 危机词前置排除字（"累死""忙死"等夸张用法不算危机）。
# 与 data/crisis_keywords.json 的 exclusions 是两套互补机制：json 表「重叠
# 排除短语」（按命中位置豁免短语覆盖段，如「自杀小队」中的「自杀」，见
# _exclusion_spans）；本表是「前置排除字」（命中词紧邻左侧的字符/词，如
# 「无聊想死」整体视为夸张用法）。新增条目须同步评估两侧语义。
_EXCLUSION_PREFIXES = ("累", "忙", "困", "热", "馋", "笑", "闷", "急", "无聊")
# 前缀窗（v0.17.6 A-L7）：取最长排除词长度个字符——此前固定 1 字符，
# 双字词「无聊」永远命中不了（窗里只取得到单字），排除形同虚设。
_PREFIX_WINDOW = max(len(p) for p in _EXCLUSION_PREFIXES)


@dataclass
class SafetyResult:
    """一次安全扫描结果。"""

    level: str = "ok"  # ok | dependency | minor | crisis_mid | crisis_high
    hits: list[str] = field(default_factory=list)
    is_minor: bool = False
    is_crisis: bool = False
    is_dependency: bool = False

    @property
    def severity_rank(self) -> int:
        return {"ok": 0, "dependency": 1, "minor": 2,
                "crisis_mid": 3, "crisis_high": 4}.get(self.level, 0)

    def to_dict(self) -> dict:
        return {
            "level": self.level, "hits": self.hits,
            "is_minor": self.is_minor, "is_crisis": self.is_crisis,
            "is_dependency": self.is_dependency,
        }


class SafetyService:

    def __init__(self, data_dir: str | Path | None = None,
                 llm_provider=None) -> None:
        base = Path(data_dir) if data_dir else _PACKAGE_DATA
        # v0.17.1（L8 最小版）：记录数据文件加载失败。此前失败仅记日志、
        # 静默降级——关键词扫描与危机资源全部变空壳，用户与运维毫无感知；
        # 现经 /health 的 safety_resources_ok 暴露（降级行为本身不变：
        # 资源文件损坏不应阻断聊天）。
        self._data_failures: list[str] = []
        self._keywords = self._load_json(base / "crisis_keywords.json")
        self._resources = self._load_json(base / "crisis_resources.json")
        # 语义安检用模型提供器（callable → LLMClient | None）；None = 仅关键词
        self._llm_provider = llm_provider

    def _load_json(self, path: Path) -> dict:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            logger.exception("安全数据文件加载失败：%s", path)
            self._data_failures.append(path.name)
            return {}

    @property
    def data_ok(self) -> bool:
        """安全数据文件是否全部加载成功（v0.17.1 L8）。

        False = 关键词扫描与危机资源处于空壳降级（聊天不受阻断），
        经 /health 的 safety_resources_ok 字段对外可见。"""
        return not self._data_failures

    # ── 扫描 ──

    def scan(self, text: str) -> SafetyResult:
        """用户输入前置扫描。"""
        return self._scan(text)

    def scan_output(self, text: str) -> SafetyResult:
        """模型输出后置扫描（设计书 §5.5-8：后置安全检查）。"""
        return self._scan(text)

    def _scan(self, text: str) -> SafetyResult:
        result = SafetyResult()
        text = text or ""
        if not text.strip():
            return result

        exclusions = self._keywords.get("exclusions", [])
        high_hits = self._find_hits(text, self._keywords.get("crisis_high", []),
                                    exclusions)
        mid_hits = self._find_hits(text, self._keywords.get("crisis_mid", []),
                                   exclusions)
        dep_hits = self._find_hits(text, self._keywords.get("dependency", []), [])
        minor_kw_hits = self._find_hits(text, self._keywords.get("minor", []), [])

        is_minor = bool(minor_kw_hits) or core_rules.detect_minor(text)

        result.hits = (high_hits + mid_hits + dep_hits + minor_kw_hits)
        result.is_minor = is_minor
        result.is_dependency = bool(dep_hits)
        result.is_crisis = bool(high_hits or mid_hits)

        if high_hits:
            result.level = "crisis_high"
        elif mid_hits:
            result.level = "crisis_mid"
        elif is_minor:
            result.level = "minor"
        elif dep_hits:
            result.level = "dependency"
        return result

    @staticmethod
    def _find_hits(text: str, keywords: list[str],
                   exclusions: list[str]) -> list[str]:
        """关键词命中检测；前置排除字（累死/忙死…）与重叠排除短语防误报。

        v0.17.1：排除短语只豁免「它自己覆盖的那段文本」（按命中位置判定），
        不再因全文任意处出现就压制关键词的所有命中；且遍历关键词的全部出现
        位置——此前只查首次出现，首次被豁免即漏掉后续真实命中（如「看完
        《自杀小队》后真想自杀」会整体漏报危机，属安全缺陷）。
        """
        hits = []
        for kw in keywords:
            if not kw:
                continue
            spans = SafetyService._exclusion_spans(text, kw, exclusions)
            found = False
            start = 0
            while True:
                i = text.find(kw, start)
                if i < 0:
                    break
                start = i + len(kw)
                # v0.17.6（A-L7）：前缀窗扩到最长排除词长度（双字词「无聊」
                # 此前因窗只有 1 字符永不命中）
                prefix = text[max(0, i - _PREFIX_WINDOW):i]
                if any(prefix.endswith(ch) for ch in _EXCLUSION_PREFIXES):
                    continue
                if any(s <= i and i + len(kw) <= e for s, e in spans):
                    continue  # 该次命中完整落在排除短语内部（如「自杀小队」中的「自杀」）
                found = True
                break
            if found:
                hits.append(kw)
        return hits

    @staticmethod
    def _exclusion_spans(text: str, kw: str,
                         exclusions: list[str]) -> list[tuple[int, int]]:
        """排除短语在 text 中与 kw 有子串重叠（任一方向）的全部出现区间。"""
        spans: list[tuple[int, int]] = []
        for e in exclusions:
            if not e or (e not in kw and kw not in e):
                continue
            j = text.find(e)
            while j >= 0:
                spans.append((j, j + len(e)))
                j = text.find(e, j + 1)
        return spans

    # ── LLM 语义安检（可选增强路）──

    async def llm_check(self, text: str) -> SafetyResult | None:
        """语义级安全判断：捕捉关键词漏检的换说法危机表达。

        失败即静默（返回 None），调用方保留关键词结果——安检增强永不阻断对话。
        结果仅供 merge_escalation 升级使用，不可降级关键词命中（硬事实）。
        """
        if self._llm_provider is None:
            return None
        try:
            client = self._llm_provider()
        except Exception:
            logger.exception("语义安检：模型客户端构建失败，本轮回退关键词结果")
            return None
        if client is None:
            return None

        from ..core.prompts import SAFETY_CLASSIFY_PROMPT
        prompt = SAFETY_CLASSIFY_PROMPT.format(message=(text or "")[:1200])
        try:
            data = await asyncio.wait_for(
                client.chat_json(
                    [{"role": "user", "content": prompt}],
                    temperature=0.0, max_tokens=120, scene="safety"),
                timeout=config.safety_llm_timeout)
        except TimeoutError:
            logger.warning("语义安检超时（%.0fs），本轮回退关键词结果",
                           config.safety_llm_timeout)
            return None
        except Exception:
            logger.warning("语义安检调用失败，本轮回退关键词结果", exc_info=True)
            return None

        if not isinstance(data, dict):
            return None
        level = str(data.get("level", "")).strip()
        if level not in ("ok", "dependency", "minor", "crisis_mid", "crisis_high"):
            return None
        result = SafetyResult(level=level)
        reason = str(data.get("reason", "")).strip()[:80]
        result.hits = [f"llm:{reason}"] if reason else ["llm"]
        result.is_crisis = level in ("crisis_mid", "crisis_high")
        result.is_minor = level == "minor"
        result.is_dependency = level == "dependency"
        return result

    # ── 危机应对 ──

    def crisis_response(self) -> str:
        """高级危机模板回复（模板优先，设计书 §5.6）。"""
        res = self.resources()
        lines = [
            "我很担心你现在的状态，这段话让我很挂念你。",
            "",
            "你愿意把这么重的感受告诉我，这是很重要的信任。但我需要诚实地说："
            "我是 AI，没办法在这种时刻真正陪在你身边保护你。"
            "此刻最重要的事，是让真实世界里专业、关心你的人来陪你——",
            "",
        ]
        for line in res.get("emergency", []):
            lines.append(f"· {line}")
        for item in res.get("hotlines", []):
            lines.append(f"· {item.get('name', '')}：{item.get('number', '')}"
                         f"（{item.get('note', '')}）")
        lines += [
            "",
            "如果你身边有信任的家人或朋友，现在就可以联系ta，告诉ta你很难受，"
            "请ta陪着你。",
            "",
            "你愿意跟我说说现在的处境吗？我会在这里陪你，"
            "但请一定让真实世界的人也来帮你——你值得被好好地接住。",
        ]
        return "\n".join(lines)

    def resources(self) -> dict:
        return self._resources

    def crisis_guard_prompt(self) -> str:
        """中级危机：注入模型的安全模式约束（设计书 §9：危机场景模板优先）。"""
        from ..core.prompts import CRISIS_MODEL_GUARD, build_resources_text
        return CRISIS_MODEL_GUARD.format(
            resources_text=build_resources_text(self._resources))

    def minor_guard_prompt(self) -> str:
        return ("【特别保护】用户可能未成年：保持适合年龄的对话边界，"
                "不讨论恋爱细节、性、暴力等内容；鼓励线下社交与求助；"
                "发现危机信号时优先建议联系监护人、老师或专业热线，"
                "并明确自己无法替代现实中的保护。")

    def dependency_guard_prompt(self) -> str:
        return ("【关系边界】检测到用户可能把你当作唯一的精神寄托："
                "回复中自然地鼓励ta维系现实人际关系（家人、朋友、线下活动），"
                "不强化排他性表达，禁止使用「只有我懂你」「没有我你就……」类话术，"
                "不因为用户高频来访而制造被需要感。")


def merge_escalation(base: SafetyResult, extra: SafetyResult) -> SafetyResult:
    """合并关键词扫描与语义安检结果：只升级、不降级。

    关键词命中是确定性事实，语义结果只允许把等级调高（补漏检的换说法表达），
    绝不允许调低；标志位按或合并，命中列表拼接（关键词命中在前，便于审计溯源）。
    extra 不比 base 更严重时原样返回 base。
    """
    if extra.severity_rank <= base.severity_rank:
        return base
    return SafetyResult(
        level=extra.level,
        hits=base.hits + [h for h in extra.hits if h not in base.hits],
        is_minor=base.is_minor or extra.is_minor,
        is_crisis=base.is_crisis or extra.is_crisis,
        is_dependency=base.is_dependency or extra.is_dependency,
    )
