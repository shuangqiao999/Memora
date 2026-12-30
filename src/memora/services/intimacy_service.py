"""亲密度自动评估服务 — LLM 按最近聊天内容打分（-100 ~ +100）。

设计要点：
- 只按聊天内容打分、与消息条数无关：每次评估取该会话最近窗口消息，
  由模型对这段内容体现的情感亲密程度做整体判断；
- 不可手动修改：只提供只读查询，无写入 API，也不进人格文件
  （编译系统提示词时由 PersonaService 读取最新评估注入关系语气，
  取代原手动维护的 relationship_state）；
- 结果追加写入 intimacy_evals 表；显示值 = 最近 3 次评估的移动平均，
  单次评估相对当前值最多变动 ±10（v0.5.0 平滑限幅，防单轮跳变）；
- 未配置模型 → 静默跳过；调用失败只记日志，绝不影响聊天主流程。
"""
from __future__ import annotations

import logging
from collections.abc import Callable

from ..core import prompts
from ..core.llm_client import LLMClient

logger = logging.getLogger(__name__)

# 分值 → 关系状态文字（降序阈值，score >= threshold 即命中）
INTIMACY_LEVELS: tuple[tuple[int, str], ...] = (
    (60, "亲密无间"),
    (30, "亲近信赖"),
    (10, "熟悉融洽"),
    (-9, "普通交流"),
    (-30, "略有距离"),
    (-60, "比较疏远"),
    (-101, "十分疏远"),
)

_WINDOW_MESSAGES = 24        # 取最近 24 条（约 12 个来回）
_MAX_TRANSCRIPT_CHARS = 3000  # 转录字符上限（控制 token 成本）
_MIN_MESSAGES = 2            # 至少一个完整来回才评估
_MAX_STEP = 10               # 单次评估最大变动（±10 限幅，v0.5.0）
_SMOOTH_WINDOW = 3           # 显示值 = 最近 N 次评估的移动平均（平滑抖动）


def level_for(score: int) -> str:
    """按分值映射关系状态文字（保证数值与文字永远一致）。"""
    for threshold, label in INTIMACY_LEVELS:
        if score >= threshold:
            return label
    return INTIMACY_LEVELS[-1][1]


class IntimacyService:

    def __init__(
        self,
        store,
        sessions,
        llm_factory: Callable[[], LLMClient | None],
        settings=None,
        persona_provider: Callable[[], str] | None = None,
    ) -> None:
        self._store = store
        self._sessions = sessions
        self._llm = llm_factory
        # v0.17.2（M2）：全局设置存储（evaluate 执行期复查 memory_enabled
        # 用）；可选——不传时仅复查会话级 memory_disabled。
        self._settings = settings
        # v0.17.6（A-L6）：激活人格提供器——会话 persona_id 缺失时的回退
        # 与编排器/worker/主动关心对齐（一律回退激活人格；此前硬编码
        # "local"，与其余路径「激活人格」口径不一致）。可选——不传时
        # 保持旧行为回退 "local"。
        self._persona_provider = persona_provider

    async def evaluate(self, session_id: str) -> dict | None:
        """评估某会话最近聊天窗口并追加结果；无法评估时返回 None。

        v0.12.0 多人格隔离：评估归属会话的人格——平滑限幅基准与写入
        行都用该人格的历史，关系进度不跨人格串扰。
        """
        session = self._sessions.get(session_id) if session_id else None
        if session is None:
            return None
        # v0.17.2（M2）：执行期复查记忆开关（双保险，对齐 _handle_extract）。
        # 任务排队 / LLM 调用期间用户可能关闭了全局记忆或把本会话切为无痕，
        # 此时不得留下关系痕迹——亲密度行会持续被编排器注入系统提示词，
        # 「无痕」承诺不能因队列时序被打破。
        if session.get("memory_disabled"):
            return None
        if self._settings is not None and \
                not self._settings.get("memory_enabled", True):
            return None
        # v0.17.6（A-L6）：人格回退口径对齐——会话 persona_id 缺失/为空时
        # 回退激活人格（与编排器/worker 一致），而非硬编码 "local"
        pid = str(session.get("persona_id") or "") \
            or (self._persona_provider() if self._persona_provider
                else "local")
        messages = self._sessions.get_messages(session_id,
                                               limit=_WINDOW_MESSAGES)
        lines: list[str] = []
        for m in messages:
            role = m.get("role")
            content = (m.get("content") or "").strip()
            if role not in ("user", "assistant") or not content:
                continue
            lines.append(f"{'用户' if role == 'user' else 'AI'}：{content}")
        if len(lines) < _MIN_MESSAGES:
            return None
        # 字符数控制：超长时丢弃最早的内容（优先保留近期对话）
        text = "\n".join(lines)
        while len(text) > _MAX_TRANSCRIPT_CHARS and lines:
            lines.pop(0)
            text = "\n".join(lines)
        if len(lines) < _MIN_MESSAGES:
            return None

        client = self._llm()
        if client is None:
            return None  # 未配置模型：静默跳过
        try:
            result = await client.chat_json(
                [{"role": "user",
                  "content": prompts.INTIMACY_SCORE_PROMPT.format(transcript=text)}],
                temperature=0.1, max_tokens=256, scene="intimacy")
        except Exception:
            logger.warning("亲密度评估调用失败（跳过本轮）", exc_info=True)
            return None

        score = self._parse_score(result)
        if score is None:
            return None
        reason = ""
        if isinstance(result, dict):
            reason = str(result.get("reason", ""))[:200]
        # 平滑限幅（v0.5.0）：单次评估相对当前有效亲密度最多变动 ±10，
        # 杜绝模型偶发高分/低分把关系数值打穿；首评（无历史）不限幅。
        # v0.12.0：基准历史只取会话归属人格的评估（关系进度独立）。
        prev = self._smoothed_score(
            self._store.list_recent(_SMOOTH_WINDOW, persona_id=pid))
        raw_score = score
        if prev is not None:
            score = max(prev - _MAX_STEP, min(prev + _MAX_STEP, score))
        row = self._store.add(score, level_for(score), reason, session_id,
                              persona_id=pid)
        logger.info("亲密度评估：原始 %d → 生效 %d（%s）会话=%s 人格=%s",
                    raw_score, score, row["level"], session_id, pid)
        return row

    @staticmethod
    def _smoothed_score(rows: list[dict]) -> int | None:
        """当前有效亲密度：最近 _SMOOTH_WINDOW 次评估的移动平均。

        从未评估时返回 None（首评不做限幅基准）。rows 由调用方按
        目标人格取好传入（v0.12.0：评估与查询各看各的人格历史）。
        """
        if not rows:
            return None
        return round(sum(int(r["score"]) for r in rows) / len(rows))

    @staticmethod
    def _parse_score(result) -> int | None:
        """解析模型输出并夹到 [-100, 100]；无法解析返回 None。"""
        if not isinstance(result, dict):
            return None
        try:
            score = int(round(float(result.get("score"))))
        except (TypeError, ValueError):
            return None
        return max(-100, min(100, score))

    def current(self) -> dict:
        """当前亲密度（只读）。从未评估时返回占位结构。

        显示值 = 最近 _SMOOTH_WINDOW 次评估的移动平均（v0.5.0 平滑），
        与写入时的 ±10 限幅配合：关系改善/恶化渐进呈现，不随单轮
        评估跳变。v0.12.0：读激活人格的评估历史（存储层 provider）。
        """
        score = self._smoothed_score(self._store.list_recent(_SMOOTH_WINDOW))
        if score is None:
            return {"score": None, "level": "尚未评估", "reason": "",
                    "updated_at": None, "eval_count": 0}
        row = self._store.latest()
        return {"score": score, "level": level_for(score),
                "reason": (row or {}).get("reason", ""),
                "updated_at": (row or {}).get("created_at"),
                "eval_count": self._store.count()}
