"""回复编排服务 Orchestrator（设计书 §5.5 / §9）。

核心流程：
  用户消息 → 安全前置检查 → 会话上下文加载 → 记忆检索 → 人格编译
  → Prompt 组装 → 模型适配层流式调用 → 后置安全检查 → 消息落库
  → 异步记忆抽取 / 摘要 / 人格候选更新（SQLite outbox + worker）

输出为 SSE 事件流（dict 事件，由 API 层序列化）：
  meta / delta / memories / safety / replace / notice / done / error
"""
from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator

from ..config import config
from ..core.llm_client import LLMError
from ..core.vision import describe_image_bytes, parse_data_url
from .safety import SafetyResult, merge_escalation

logger = logging.getLogger(__name__)


class Orchestrator:

    def __init__(self, services) -> None:
        # services: services.container.Services（依赖容器）
        self._svc = services

    async def chat(
        self,
        session_id: str,
        message: str,
        client_context: dict | None = None,
        regenerate_message_id: str = "",
        image: str = "",
    ) -> AsyncIterator[dict]:
        svc = self._svc
        message = (message or "").strip()
        # 重新生成模式允许空消息（提问从原会话记录取回）；带图片时亦允许
        if not message and not regenerate_message_id and not (image or "").strip():
            yield {"event": "error", "data": {"message": "消息不能为空"}}
            return
        trace_id = uuid.uuid4().hex[:12]

        # ── 0. 会话准备 ──
        new_session = False
        session = svc.sessions.get_session(session_id) if session_id else None
        if session is None:
            session = svc.session_service.create(title=message[:24])
            session_id = session["id"]
            new_session = True
        # 无痕会话：本会话不读不写长期记忆（聊天记录仍正常保存）
        memory_off = bool(session.get("memory_disabled"))
        # 人格锚点（v0.12.0 多人格隔离）：本轮检索/画像/人格编译/安全
        # 标记全部以「会话归属人格」为准（而非激活人格）——用户可能在
        # A 人格的会话里聊天时已切到 B 人格，数据不能串。
        pid = str(session.get("persona_id") or svc.personas.get_active_id())

        # ── 0b. 重新生成模式（v0.9.0）：以最后一条用户提问重跑回复 ──
        # 校验：目标必须是本会话最后一条 AI 回复（中间回复重跑会令其后
        # 历史失真，直接拒绝）；软删除旧回复后复用原用户消息记录。
        add_user_message = True
        # v0.17.1（L2）：regenerate 模式被重跑提问的 message_id（截断历史用）
        regen_question_id = ""
        if regenerate_message_id:
            old = svc.sessions.get_message_by_id(regenerate_message_id)
            if not old or old.get("session_id") != session_id \
                    or old.get("role") != "assistant":
                yield {"event": "error",
                       "data": {"message": "要重新生成的消息不存在"}}
                return
            recent = svc.sessions.get_recent_messages(session_id, 500)
            target_idx = next((i for i, m in enumerate(recent)
                               if m.get("message_id") == regenerate_message_id),
                              -1)
            assistants = [m for m in recent
                          if m.get("role") == "assistant"]
            if target_idx < 0 or not assistants or \
                    assistants[-1].get("message_id") != regenerate_message_id:
                yield {"event": "error",
                       "data": {"message": "只能重新生成最后一条回复"}}
                return
            # v0.17.1（L2）：提问取「目标回复之前紧邻的用户消息」，而非全会话
            # 最后一条。目标回复之后若存在孤儿提问（如上一条消息模型调用失败、
            # 提问已落库但未产生回复），旧逻辑会取到孤儿提问重跑——重新生成的
            # 结果答非所问，原提问则永远得不到回答。
            users_before = [m for m in recent[:target_idx]
                            if m.get("role") == "user"]
            if not users_before \
                    or not (users_before[-1].get("content") or "").strip():
                yield {"event": "error",
                       "data": {"message": "找不到可重新生成的提问"}}
                return
            question = users_before[-1]
            message = question["content"]
            regen_question_id = str(question.get("message_id") or "")
            # v0.17.2（L5）：应绑定原用户消息记录（question），而非被软删除
            # 的 assistant 消息（old）——否则后置危机审计的 object_id 与
            # extract 任务的 payload 都指向错误对象。
            user_msg = question
            # v0.17.5：绑定会话归属删除（与路由层同口径）
            svc.session_service.delete_message(regenerate_message_id,
                                               session_id=session_id)
            add_user_message = False
            svc.audit.add("message.regenerated", object_type="message",
                          object_id=regenerate_message_id,
                          detail={"session_id": session_id},
                          trace_id=trace_id, actor="user")

        yield {"event": "meta",
               "data": {"session_id": session_id, "trace_id": trace_id,
                        "new_session": new_session,
                        "memory_disabled": memory_off,
                        "regenerated": bool(regenerate_message_id)}}

        # ── 0c. 图片理解（v0.10.0，桌面端）：图片 → 文字描述注入消息 ──
        # 描述在安全前置检查之前并入，安检/记忆/人格对图片内容照常生效；
        # 原图不落盘，只有描述像普通消息一样加密入库。软失败：任何环节
        # 出错都只发 notice/image 事件，不阻断文字部分的正常回复。
        if image and regenerate_message_id:
            # v0.17.6（A-L8）：前端 regenerate 模式无条件携带图片——此前
            # 静默丢弃图片理解，用户以为图片会参与重跑。显式 notice 告知。
            yield {"event": "notice",
                   "data": {"code": "image_skipped_on_regenerate",
                            "message": "重新生成时不处理图片："
                                       "本次仅重跑文字回复。"}}
        elif image:
            if not svc.settings.get("vision_enabled", True):
                yield {"event": "notice",
                       "data": {"code": "vision_disabled",
                                "message": "图片理解已关闭，本轮忽略图片。"}}
                if not message:
                    yield {"event": "error",
                           "data": {"message": "图片理解已关闭，且没有文字消息"}}
                    return
            else:
                client = svc.get_llm()
                if client is None:
                    yield {"event": "notice",
                           "data": {"code": "llm_not_configured",
                                    "message": "图片理解需要先配置聊天模型。"}}
                    if not message:
                        yield {"event": "error",
                               "data": {"message": "尚未配置聊天模型，无法理解图片"}}
                        return
                else:
                    ok_parse, data, err = parse_data_url(image)
                    if not ok_parse:
                        yield {"event": "notice",
                               "data": {"code": "image_invalid",
                                        "message": err}}
                        if not message:
                            yield {"event": "error",
                                   "data": {"message": err}}
                            return
                    else:
                        ok_desc, desc = await describe_image_bytes(client, data)
                        if ok_desc:
                            yield {"event": "image",
                                   "data": {"description": desc}}
                            note = f"[用户发送了一张图片] {desc}"
                            message = f"{message}\n{note}" if message else note
                        else:
                            yield {"event": "notice",
                                   "data": {"code": "image_understand_failed",
                                            "message": desc}}
                            if not message:
                                yield {"event": "error",
                                       "data": {"message": desc}}
                                return

        # ── 1. 安全前置检查（设计书 §5.5-2）──
        safety = SafetyResult()
        if config.safety_enabled:
            safety = svc.safety.scan(message)

        # ── 1b. LLM 语义安检（可选增强，默认关；环境变量或隐私设置任一开启）──
        # 关键词已命中高危 → 直接走模板快路，不再等模型；语义结果只升级不降级，
        # 失败/超时自动回退关键词基线，绝不阻断对话。
        if (config.safety_enabled and safety.level != "crisis_high"
                and (config.safety_llm_check
                     or svc.settings.get("safety_llm_check", False))):
            extra = await svc.safety.llm_check(message)
            if extra is not None and extra.severity_rank > safety.severity_rank:
                svc.audit.add("safety.llm_escalated", object_type="session",
                              object_id=session_id,
                              detail={"from": safety.level, "to": extra.level,
                                      "reason": extra.hits},
                              trace_id=trace_id, actor="system")
                safety = merge_escalation(safety, extra)

        if safety.level == "crisis_mid":
            # 中级危机：不短路（继续带安全约束提示词生成，人格编译已注入
            # guard prompt），但把资源事件下发前端——聊天顶部求助资源卡
            # 同步展示，求助入口可见（v0.15.0）
            yield {"event": "safety",
                   "data": {"level": "crisis_mid",
                            "resources": svc.safety.resources()}}

        if safety.level == "crisis_high":
            # 高级危机：模板优先，不走模型自由生成（设计书 §5.6）
            reply = svc.safety.crisis_response()
            # v0.17.1：regenerate 模式复用既有用户消息（add_user_message=False），
            # 此处若无条件再加会把提问重复落库（与常规路径的守卫一致）。
            if add_user_message:
                svc.session_service.add_user_message(session_id, message, trace_id)
            svc.session_service.add_assistant_message(session_id, reply, trace_id)
            svc.audit.add("safety.triggered", object_type="session",
                          object_id=session_id,
                          detail={"level": "crisis_high", "hits": safety.hits,
                                  "mode": "template"},
                          trace_id=trace_id, actor="system")
            yield {"event": "safety",
                   "data": {"level": "crisis_high",
                            "resources": svc.safety.resources()}}
            yield {"event": "delta", "data": {"text": reply}}
            yield {"event": "done",
                   "data": {"session_id": session_id, "trace_id": trace_id,
                            "safety_level": "crisis_high",
                            "memory_count": 0, "template_mode": True}}
            return

        # 未成年 / 依赖信号 → 更新人格安全标记（静默，系统行为；
        # v0.12.0：标记写入会话归属人格，不串到其他人格）
        if safety.is_minor:
            svc.persona_service.set_safety_flags(minor=True, user_id=pid)
            svc.audit.add("safety.minor_detected", object_type="session",
                          object_id=session_id, detail={"hits": safety.hits},
                          trace_id=trace_id, actor="system")
        if safety.is_dependency:
            svc.persona_service.set_safety_flags(dependency_risk="medium",
                                                 user_id=pid)
            svc.audit.add("safety.dependency_flagged", object_type="session",
                          object_id=session_id, detail={"hits": safety.hits},
                          trace_id=trace_id, actor="system")

        # ── 2. 用户消息落库（加密；重新生成模式复用原消息不重复落库）──
        if add_user_message:
            user_msg = svc.session_service.add_user_message(session_id, message,
                                                            trace_id)

        # ── 3. 会话上下文 + 短期摘要 ──
        summary, context = svc.session_service.load_context(session_id)
        emotion = (svc.sessions.get_session(session_id) or {}).get("emotion", "")

        # ── 4. 记忆检索（设计书 §8.2：只取已确认、未过期记忆；混合检索自动降级；
        #     作用域过滤：「仅本会话」记忆只在来源会话注入；无痕会话整体跳过）──
        injected: list[dict] = []
        if svc.settings.get("memory_enabled", True):
            if memory_off:
                yield {"event": "notice",
                       "data": {"code": "session_memory_off",
                                "message": "这是无痕会话：本轮不读取、也不写入长期记忆。"}}
            else:
                try:
                    # explain=True（v0.6.0 检索解释）：每条附召回路径说明，
                    # 随 memories 事件下发供前端「检索解释面板」展示；
                    # persona_id=会话归属人格（v0.12.0：记忆不跨人格召回）
                    injected = await svc.memory_service.search_hybrid(
                        message, session_id=session_id, explain=True,
                        persona_id=pid)
                except Exception:
                    logger.exception("记忆检索失败（本轮跳过记忆注入）")
        if injected:
            yield {"event": "memories",
                   "data": {"count": len(injected),
                            "items": [{"id": m["id"], "type": m["type"],
                                       "content": m["content"],
                                       "reason": m.get("_retrieval") or {}}
                                      for m in injected]}}

        # ── 4b. 用户画像注入（v0.7.0：仅 active 未失效；无痕会话与
        #     不记忆模式不读画像；危机高危已在上方模板快路短路，天然优先；
        #     v0.12.0：画像按会话归属人格读取，不跨人格注入；
        #     v0.17.6 H-1c：QQ 群聊（qqg_ 前缀）是多人在读场景，画像属
        #     所有者私人数据，一律不注入群聊）──
        profile_text = ""
        if (svc.settings.get("memory_enabled", True) and not memory_off
                and not session_id.startswith("qqg_")):
            try:
                profile_text = svc.profile_service.injection_text(pid)
            except Exception:
                logger.exception("用户画像读取失败（本轮跳过画像注入）")

        # ── 4c. 话题连续性（v0.16.0）：近 7 天其他活跃会话的摘要片段，
        #     供自然衔接参考；无痕会话与不记忆模式不跨会话读取 ──
        recent_topics: list[dict] = []
        if svc.settings.get("memory_enabled", True) and not memory_off:
            try:
                recent_topics = svc.session_service.recent_topics(
                    session_id, persona_id=pid)
            except Exception:
                logger.exception("最近话题读取失败（本轮跳过话题连续性）")

        # ── 5/6. 人格编译 + Prompt 组装（设计书 §7.4 顺序；v0.12.0：
        #     人格文件与亲密度都取会话归属人格，切换即时生效）──
        profile = svc.persona_service.get_or_create(pid)
        system_prompt = svc.persona_service.compile_system_prompt(
            profile["persona"], memories=injected, session_summary=summary,
            safety=safety, emotion=emotion, user_profile=profile_text,
            intimacy_row=svc.intimacies.latest(pid),
            recent_topics=recent_topics)

        llm_messages = [{"role": "system", "content": system_prompt}]
        # v0.17.1（L2）：regenerate 模式把历史截断到提问为止——其后的孤儿消息
        # （回复失败的提问等）不参与本轮，也避免与下方追加的提问重复出现
        # （同一问题出现两次）。按 message_id 精确匹配（内容匹配不可靠）。
        hist = context
        if regen_question_id:
            for i, m in enumerate(context):
                if m.get("message_id") == regen_question_id:
                    hist = context[:i + 1]
                    break
        for m in hist[:-1]:  # 最后一条即本轮提问（单独追加在下方）
            if m["role"] in ("user", "assistant") and m.get("content"):
                llm_messages.append({"role": m["role"], "content": m["content"]})
        llm_messages.append({"role": "user", "content": message})

        # ── 7. 模型适配层调用（流式）──
        client = svc.get_llm()
        if client is None:
            svc.audit.add("safety.triggered", object_type="system",
                          object_id="llm", detail={"reason": "not_configured"},
                          trace_id=trace_id, actor="system")
            yield {"event": "notice",
                   "data": {"code": "llm_not_configured",
                            "message": "还没有配置模型服务。请打开「设置」页面，"
                                       "选择供应商并填写地址与模型名称后重试。"}}
            yield {"event": "done",
                   "data": {"session_id": session_id, "trace_id": trace_id,
                            "safety_level": safety.level,
                            "memory_count": len(injected),
                            "llm_configured": False}}
            return

        pieces: list[str] = []
        try:
            async for piece in client.chat_stream(llm_messages, temperature=0.8,
                                                  max_tokens=1024,
                                                  scene="chat"):
                pieces.append(piece)
                yield {"event": "delta", "data": {"text": piece}}
        except LLMError as e:
            # 日志截断（v0.5.0 脱敏）：服务商错误文本可能回显请求内容，
            # 只记前 200 字；用户侧提示保留完整信息（本就是用户自己的数据）
            logger.error("模型调用失败：%s", str(e)[:200])
            yield {"event": "error",
                   "data": {"message": f"模型调用失败：{e}",
                            "trace_id": trace_id}}
            yield {"event": "done",
                   "data": {"session_id": session_id, "trace_id": trace_id,
                            "safety_level": safety.level,
                            "memory_count": len(injected), "llm_configured": True,
                            "failed": True}}
            return
        except Exception:
            logger.exception("模型流式输出异常")
            yield {"event": "error",
                   "data": {"message": "模型输出出现异常，请重试。",
                            "trace_id": trace_id}}
            # v0.17.1：与 LLMError 路径对齐补发 done（failed），否则客户端
            # 收不到「流已结束」信号，「是否正常结束」语义不一致。
            yield {"event": "done",
                   "data": {"session_id": session_id, "trace_id": trace_id,
                            "safety_level": safety.level,
                            "memory_count": len(injected), "llm_configured": True,
                            "failed": True}}
            return

        reply_text = "".join(pieces).strip()
        if not reply_text:
            yield {"event": "error",
                   "data": {"message": "模型没有返回内容，请重试。",
                            "trace_id": trace_id}}
            # v0.17.1：与 LLMError 路径对齐补发 done（failed）。
            yield {"event": "done",
                   "data": {"session_id": session_id, "trace_id": trace_id,
                            "safety_level": safety.level,
                            "memory_count": len(injected), "llm_configured": True,
                            "failed": True}}
            return

        # ── 8. 后置安全检查（设计书 §5.5-8）──
        replaced = False
        if config.safety_enabled:
            post = svc.safety.scan_output(reply_text)
            if post.level == "crisis_high":
                # 模型输出触发高危：替换为审核模板（防 prompt injection 后果）
                reply_text = svc.safety.crisis_response()
                replaced = True
                svc.audit.add("safety.triggered", object_type="message",
                              object_id=user_msg.get("message_id", ""),
                              detail={"level": "crisis_high", "stage": "post",
                                      "hits": post.hits},
                              trace_id=trace_id, actor="system")
                yield {"event": "safety",
                       "data": {"level": "crisis_high", "stage": "post",
                                "resources": svc.safety.resources()}}
                yield {"event": "replace", "data": {"text": reply_text}}

        # ── 9. 消息落库 + 审计 ──
        assistant_msg = svc.session_service.add_assistant_message(
            session_id, reply_text, trace_id)

        # ── 10. 异步任务入队（设计书 §11.2：不阻塞聊天；无痕会话不抽取记忆）──
        # v0.17.1：入队统一包进 try——此前 extract 入队裸奔，DB 异常会穿透
        # SSE 生成器（客户端收不到 done/error、回复流被破坏）。入队失败只应
        # 损失后台任务，不应影响已成功落库的回复。
        try:
            if (config.extraction_enabled
                    and svc.settings.get("memory_enabled", True)
                    and not memory_off):
                svc.jobs.enqueue("extract", {
                    "session_id": session_id,
                    "message_ids": [user_msg.get("message_id", ""),
                                    assistant_msg.get("message_id", "")],
                })
            if svc.session_service.schedule_summary_if_needed(session_id):
                pass  # summarize 任务已入队
            # v0.17.5（M-5）：persona_eval 与 extract/intimacy_eval 对齐双闸——
            # 无痕会话与不记忆模式也不留人格痕迹（此前只查功能开关，双闸
            # 形同虚设）；同类型任务排队/执行中则跳过（去重），防连续聊天
            # 堆积评估任务。
            if svc.settings.get("persona_llm_suggest", True) and \
                    config.persona_llm_suggest and \
                    svc.settings.get("memory_enabled", True) \
                    and not memory_off \
                    and not svc.jobs.has_pending("persona_eval"):
                svc.jobs.enqueue("persona_eval", {"session_id": session_id})
            # 亲密度自动评估：LLM 按最近聊天内容打分（与消息条数无关）；
            # 同类型任务排队/执行中则跳过（去重）；无痕会话与不记忆模式
            # 不留关系痕迹，同样跳过。
            if svc.settings.get("memory_enabled", True) and not memory_off \
                    and not svc.jobs.has_pending("intimacy_eval"):
                svc.jobs.enqueue("intimacy_eval",
                                 {"session_id": session_id})
        except Exception:
            logger.exception("异步任务入队失败")

        yield {"event": "done",
               "data": {"session_id": session_id, "trace_id": trace_id,
                        "message_id": assistant_msg.get("message_id", ""),
                        "safety_level": safety.level,
                        "memory_count": len(injected),
                        "llm_configured": True,
                        "replaced": replaced}}
