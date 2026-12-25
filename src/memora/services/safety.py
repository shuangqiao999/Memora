"""安全与危机服务（设计书 §5.6）。

- 中文危机关键词识别（高级/中级两档）+ 未成年识别 + 依赖信号识别；
- 危机模板回复（审核过的兜底话术，模板优先于模型自由生成）；
- 转介资源（数据文件驱动，可随版本更新）；
- 模型输出后置检查。
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from ..core import rules as core_rules

logger = logging.getLogger(__name__)

_PACKAGE_DATA = Path(__file__).resolve().parent.parent / "data"

# 危机词前置排除字（"累死""忙死"等夸张用法不算危机）
_EXCLUSION_PREFIXES = ("累", "忙", "困", "热", "馋", "笑", "闷", "急", "无聊")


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

    def __init__(self, data_dir: str | Path | None = None):
        base = Path(data_dir) if data_dir else _PACKAGE_DATA
        self._keywords = self._load_json(base / "crisis_keywords.json")
        self._resources = self._load_json(base / "crisis_resources.json")

    @staticmethod
    def _load_json(path: Path) -> dict:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            logger.exception("安全数据文件加载失败：%s", path)
            return {}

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
        """关键词命中检测；前置排除字（累死/忙死…）与重叠排除短语防误报。"""
        hits = []
        for kw in keywords:
            i = text.find(kw)
            if i < 0:
                continue
            prefix = text[max(0, i - 1):i]
            if any(prefix.endswith(ch) for ch in _EXCLUSION_PREFIXES):
                continue
            if any(e and e in text and (e in kw or kw in e) for e in exclusions):
                continue
            hits.append(kw)
        return hits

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
