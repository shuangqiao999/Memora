import { useCallback, useEffect, useRef, useState } from "react";
import { api, streamChat } from "../api";
import type {
  BalanceReport, ChatMemoryRef, IntimacyState, MessageItem, MessageSearchResult,
  PersonaProfile, PrivacySettings, SafetyResources, SessionItem,
} from "../types";
import { EmptyState, formatTime } from "../components";
import { MicRecorder } from "../recorder";

interface Props {
  settings: PrivacySettings | null;
  persona: PersonaProfile | null;
  navCollapsed: boolean;
  onPersonaChange: () => void;
  onSettingsChange: () => void;
  onMemoryChange: () => void;
  showToast: (kind: "ok" | "err", text: string) => void;
}

interface DisplayMessage {
  key: string;
  role: "user" | "assistant" | "system";
  content: string;
  created_at: string;
  local?: boolean;
  // v0.9.0：服务端消息 ID（重新生成 / 朗读定位用；本地乐观消息为空）
  message_id?: string;
  // v0.17.1：会话内图片缩略图（data URL）。原图按隐私设计不落盘，
  // 刷新页面 / 切换会话后消失，仅本次会话内可见。
  image?: string;
}

const TONE_OPTIONS = [
  { value: "warm", label: "温暖贴心" },
  { value: "calm", label: "沉稳可靠" },
  { value: "playful", label: "活泼开朗" },
  { value: "concise", label: "简洁直接" },
];

// v0.15.0：本周一（YYYY-MM-DD，本地时区）——依赖平衡提醒卡的「不再提示」
// 按周记录（localStorage 仅本机），下周自动恢复
function weekMondayKey(): string {
  const d = new Date();
  d.setDate(d.getDate() - ((d.getDay() + 6) % 7));
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

// 检索路径标签（v0.6.0 检索解释面板）：把召回原因翻成用户语言
function retrievalPathLabel(reason?: ChatMemoryRef["reason"]): string {
  if (!reason?.path) return "记忆命中";
  if (reason.path === "both") return "双路融合（字面 + 语义）";
  if (reason.path === "semantic") {
    return reason.semantic_rank
      ? `语义召回（第 ${reason.semantic_rank} 位，换种说法也能匹配）`
      : "语义召回（换种说法也能匹配）";
  }
  return reason.literal_rank
    ? `字面命中（相关度第 ${reason.literal_rank} 位）`
    : "字面命中";
}

export default function ChatPage({
  settings, persona, navCollapsed, onPersonaChange, onSettingsChange, onMemoryChange, showToast,
}: Props) {
  const [sessions, setSessions] = useState<SessionItem[]>([]);
  const [sessionId, setSessionId] = useState<string>("");
  const [messages, setMessages] = useState<DisplayMessage[]>([]);
  const [input, setInput] = useState("");
  const [streaming, setStreaming] = useState(false);
  const [draft, setDraft] = useState("");
  const [memoryCount, setMemoryCount] = useState<number | null>(null);
  // 检索解释面板（v0.6.0）：本轮参考的记忆明细 + 展开状态
  const [memoryRefs, setMemoryRefs] = useState<ChatMemoryRef[]>([]);
  const [showMemoryPanel, setShowMemoryPanel] = useState(false);
  const [crisis, setCrisis] = useState<SafetyResources | null>(null);
  // v0.15.0：常驻求助入口——手动打开危机资源卡（资源首次加载后缓存）
  const [helpRes, setHelpRes] = useState<SafetyResources | null>(null);
  // v0.15.0：依赖平衡提醒卡（深夜/依赖信号达阈值时顶部温和提醒；可按周关闭）
  const [balance, setBalance] = useState<BalanceReport | null>(null);
  const [balanceDismissed, setBalanceDismissed] = useState(
    () => {
      try {
        return localStorage.getItem("memora_balance_dismissed")
          === weekMondayKey();
      } catch {
        return false;
      }
    },
  );
  const [notice, setNotice] = useState<string>("");
  const [intimacy, setIntimacy] = useState<IntimacyState | null>(null);
  const [showOnboarding, setShowOnboarding] = useState(false);
  const [onbName, setOnbName] = useState("");
  const [onbAiName, setOnbAiName] = useState("小忆");
  const [onbTone, setOnbTone] = useState("warm");
  // v0.9.0：全局搜索 / 语音朗读状态
  const [showSearch, setShowSearch] = useState(false);
  const [searchQ, setSearchQ] = useState("");
  const [searchResults, setSearchResults] = useState<MessageSearchResult[]>([]);
  const [searchLoading, setSearchLoading] = useState(false);
  const [searched, setSearched] = useState(false);
  const [speakingKey, setSpeakingKey] = useState("");
  // v0.10.0：图片附件（data URL 发送；原图不落盘，转文字描述后进入对话）
  const [imageData, setImageData] = useState("");
  const [imagePreview, setImagePreview] = useState("");
  // v0.17.6（F-L2）：图片预览 ObjectURL 生命周期——ref 跟踪当前 URL 供
  // 卸载兜底释放（此前带图离开聊天页会泄漏一个 blob）；设置入口统一为
  // setPreview，把 createObjectURL / revokeObjectURL 副作用移出 setState
  // updater（StrictMode dev 下 updater 双跑此前会多泄漏一个 blob）
  const imagePreviewRef = useRef("");
  const setPreview = useCallback((url: string) => {
    const old = imagePreviewRef.current;
    if (old && old !== url) URL.revokeObjectURL(old);
    imagePreviewRef.current = url;
    setImagePreview(url);
  }, []);
  // v0.17.1：刚发送图片的缩略图（仅内存）。done 后服务端消息只有文字
  // 描述，把缩略图重新挂回对应消息，本次会话内持续可见。
  const pendingImageRef = useRef("");
  // v0.17.2：在途聊天流的中止句柄。组件卸载 / 切换会话 / 退出语音模式时
  // 中止旧流，避免客户端已离开而后端仍继续消耗 LLM 生成。
  const streamAbortRef = useRef<AbortController | null>(null);
  // v0.11.0：麦克风语音听写（本地 sherpa-onnx 识别，录音不出本机）
  const [recording, setRecording] = useState(false);
  const [transcribing, setTranscribing] = useState(false);
  // null = 探测中；{available, enabled} = /asr/status 结果
  const [asrStatus, setAsrStatus] = useState<{ available: boolean; enabled: boolean } | null>(null);
  const bottomRef = useRef<HTMLDivElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const recorderRef = useRef<MicRecorder | null>(null);
  // v0.17.0：语音陪伴模式——听（本机识别）→ 自动发送 → 自动朗读
  // （系统本地语音）→ 继续听。严格串行：朗读期间麦克风关闭，
  // 杜绝「扬声器→麦克风」自对话回环。不落盘、不持久化：每次
  // 进入聊天页手动开启，刷新即回到关闭态（不悄悄开麦）。
  const [voiceMode, setVoiceMode] = useState(false);
  const [voicePhase, setVoicePhase] = useState<
    "listening" | "thinking" | "speaking">("listening");
  const voiceOnRef = useRef(false);
  // v0.17.6（F-M1）：会话 id 的 ref 镜像——语音循环在 await 间隙读取最新
  // 会话（闭包里的 state 是陈旧的），用于「会话被外部切走」的防御性检测
  const sessionIdRef = useRef(sessionId);
  sessionIdRef.current = sessionId;
  // 聆听 Promise 的 resolve：stopAndTranscribe(autoSend=true) 完成时
  // 交还识别文本（失败为空串），语音循环据此决定下一步
  const voiceResolveRef = useRef<((t: string) => void) | null>(null);
  const voiceEmptyStreak = useRef(0);
  // 循环内读最新设置（音色等中途改动即时生效，避免陈旧闭包）
  const settingsRef = useRef(settings);
  settingsRef.current = settings;

  // v0.17.5（F-2）：流式增量帧合并——SSE delta 极密（每秒可达数十个），
  // 此前每个 delta 触发一次整页 setState 重渲染，长回复在低配机器上明显
  // 卡顿。改为 ref 累积、每动画帧合并一次 setState（至多 ~60 次/秒，
  // 与 token 密度解耦）。
  const deltaBufRef = useRef("");
  const deltaRafRef = useRef<number | null>(null);
  const flushDelta = useCallback(() => {
    deltaRafRef.current = null;
    const t = deltaBufRef.current;
    if (!t) return;
    deltaBufRef.current = "";
    setDraft((d) => d + t);
  }, []);
  const pushDelta = useCallback((t: string) => {
    deltaBufRef.current += t;
    if (deltaRafRef.current === null) {
      deltaRafRef.current = window.requestAnimationFrame(flushDelta);
    }
  }, [flushDelta]);
  // 清空缓冲并取消未冲刷帧：done/replace/切换会话前必须调用——否则
  // 尾部 delta 会在消息重载之后落地，产生幽灵文本
  const clearDeltaBuf = useCallback(() => {
    deltaBufRef.current = "";
    if (deltaRafRef.current !== null) {
      window.cancelAnimationFrame(deltaRafRef.current);
      deltaRafRef.current = null;
    }
  }, []);

  // v0.17.5（F-2）：贴底滚动——仅当用户本就在底部附近才自动滚底；上滑
  // 回顾历史时不再被每个流式 delta 拽回底部（滑回底部即恢复贴底）。
  // 发送新消息 / 切换会话时强制重新贴底。
  const scrollBoxRef = useRef<HTMLDivElement>(null);
  const stickBottomRef = useRef(true);
  const handleScroll = useCallback(() => {
    const box = scrollBoxRef.current;
    if (!box) return;
    const distance = box.scrollHeight - box.scrollTop - box.clientHeight;
    stickBottomRef.current = distance < 80;
  }, []);

  // v0.17.5（低危）：延时任务统一登记——此前 setTimeout 裸用（如 done 后
  // 延迟再拉亲密度），组件卸载后回调仍会对已卸载组件 setState。统一
  // 登记、卸载时全部清除。
  const timersRef = useRef<number[]>([]);
  const later = useCallback((fn: () => void, ms: number) => {
    const id = window.setTimeout(() => {
      timersRef.current = timersRef.current.filter((t) => t !== id);
      fn();
    }, ms);
    timersRef.current.push(id);
  }, []);

  const visionEnabled = settings?.vision_enabled !== false;
  const asrReady = asrStatus !== null && asrStatus.available && asrStatus.enabled;

  // 语音识别状态探测（页面进入时一次；设置变更后 settings 刷新即重探测）
  useEffect(() => {
    let alive = true;
    api.getAsrStatus()
      .then((s) => { if (alive) setAsrStatus(s); })
      .catch(() => { if (alive) setAsrStatus({ available: false, enabled: false }); });
    return () => { alive = false; };
  }, [settings?.asr_enabled]);

  // v0.15.0：依赖平衡提醒探测（页面进入时一次；切页即重挂载自动重取）。
  // 关闭状态按周记在 localStorage，下周自动恢复；失败静默
  useEffect(() => {
    let alive = true;
    api.getBalanceReport()
      .then((r) => { if (alive) setBalance(r); })
      .catch(() => { /* 后端未就绪时静默 */ });
    return () => { alive = false; };
  }, []);

  const dismissBalance = () => {
    try {
      localStorage.setItem("memora_balance_dismissed", weekMondayKey());
    } catch {
      /* 隐私模式下 localStorage 不可用：仅本次隐藏 */
    }
    setBalanceDismissed(true);
  };

  // 组件卸载兜底：释放麦克风（语音陪伴模式一并停循环）+ 中止在途聊天流
  // （否则离开聊天页后后端仍会继续生成，白白消耗 LLM）。
  // v0.17.5：一并取消未冲刷的流式增量帧与全部登记的延时任务。
  useEffect(() => () => {
    voiceOnRef.current = false;
    recorderRef.current?.dispose();
    streamAbortRef.current?.abort();
    if (deltaRafRef.current !== null) {
      window.cancelAnimationFrame(deltaRafRef.current);
    }
    // v0.17.6（F-L2）：释放当前持有的图片预览 ObjectURL（此前带图离开
    // 聊天页会泄漏一个 blob）
    if (imagePreviewRef.current) {
      URL.revokeObjectURL(imagePreviewRef.current);
      imagePreviewRef.current = "";
    }
    timersRef.current.forEach((id) => window.clearTimeout(id));
    timersRef.current = [];
  }, []);

  // 停止录音 → 上传本机识别，返回识别文本（失败为空串）。
  // autoSend=true（语音陪伴模式）：文本不填入输入框。
  // prewav：超时自动停止时 MicRecorder 已编码好的 WAV（此时 stop 已调过）。
  const transcribeOnce = async (
    prewav?: Blob | null, autoSend = false,
  ): Promise<string> => {
    const rec = recorderRef.current;
    if (!rec) return "";
    setRecording(false);
    setTranscribing(true);
    try {
      const wav = prewav !== undefined ? prewav : await rec.stop();
      if (!wav) {
        if (!autoSend) showToast("err", "没有录到声音，请再试一次");
        return "";
      }
      const r = await api.transcribeAudio(wav);
      if (r.ok && r.text) {
        if (!autoSend) {
          setInput((old) => (old.trim() ? `${old.trim()} ${r.text}` : r.text!));
          textareaRef.current?.focus();
        }
        return r.text;
      }
      if (!autoSend) {
        showToast("err", r.message || "没有听清内容，请再说一次");
      }
      return "";
    } catch (e) {
      const msg = (e as Error).message || "";
      if (!autoSend) {
        if (/Permission|NotAllowed|denied/i.test(msg)) {
          showToast("err", "麦克风权限被拒绝，请在系统设置中允许 Memora 使用麦克风");
        } else if (/device|No mic|NotFound/i.test(msg)) {
          showToast("err", "未检测到麦克风设备");
        } else {
          showToast("err", `语音识别失败：${msg}`);
        }
      }
      return "";
    } finally {
      setTranscribing(false);
    }
  };

  const stopAndTranscribe = async (
    prewav?: Blob | null, autoSend = false,
  ): Promise<string> => {
    const result = await transcribeOnce(prewav, autoSend);
    if (autoSend) {
      // 语音陪伴模式：结果交还 listenOnce 的 Promise（唤醒循环；
      // 失败为空串，由循环决定继续听还是退出）
      const resolve = voiceResolveRef.current;
      voiceResolveRef.current = null;
      resolve?.(result);
    }
    return result;
  };

  // 麦克风开关（与语音陪伴模式互斥：循环进行中不可手动开麦）
  const toggleMic = async () => {
    if (transcribing || voiceOnRef.current) return;
    if (!recorderRef.current) recorderRef.current = new MicRecorder();
    const rec = recorderRef.current;
    if (rec.recording) {
      await stopAndTranscribe();
      return;
    }
    try {
      // v0.17.1：start() 挂起窗口内被取消（再次点击/退出语音模式）时
      // 返回 false——不得把 UI 置为录音中
      const ok = await rec.start((wav) => {
        // 超时自动停止：同样走识别流程（音频不丢）
        void stopAndTranscribe(wav);
      });
      setRecording(ok);
    } catch (e) {
      const msg = (e as Error).message || "";
      if (/Permission|NotAllowed|denied/i.test(msg)) {
        showToast("err", "麦克风权限被拒绝，请在系统设置中允许 Memora 使用麦克风");
      } else if (/device|No mic|NotFound/i.test(msg)) {
        showToast("err", "未检测到麦克风设备");
      } else {
        showToast("err", `无法开始录音：${msg}`);
      }
    }
  };

  const aiName = persona?.persona?.stable_traits?.ai_name || "小忆";
  const memoryEnabled = settings?.memory_enabled !== false;
  // 当前会话的无痕状态（会话列表刷新后自动更新）
  const currentSession = sessions.find((s) => s.id === sessionId);

  const refreshSessions = useCallback(async () => {
    try {
      setSessions(await api.listSessions());
    } catch {
      /* ignore */
    }
  }, []);

  // 亲密度（只读）：进入页面加载，每轮聊天结束后同步刷新
  const refreshIntimacy = useCallback(async () => {
    try {
      setIntimacy(await api.getIntimacy());
    } catch {
      /* ignore */
    }
  }, []);

  // ── v0.17.0：语音陪伴模式 ─────────────────────────────────
  // 严格串行循环：听（本机识别）→ 自动发送 → 流式收集回复 →
  // 自动朗读（同步端点，播完才 resolve）→ 继续听。朗读期间麦克风
  // 关闭，杜绝「扬声器→麦克风」自对话回环。再点语音按钮在最近的
  // 检查点退出（朗读中会先读完当前句）。不落盘、不持久化：刷新或
  // 离开聊天页即回到关闭态（不悄悄开麦）。

  /** 听一次：开始录音，「说完」（再点语音按钮或 300s 超时）后以
   *  识别文本 resolve；启动失败（权限/设备）toast 后 reject。 */
  const listenOnce = (): Promise<string> =>
    new Promise((resolve, reject) => {
      voiceResolveRef.current = resolve;
      // v0.17.5：防御性清理——创建新录音器前释放既有实例。手动录音
      // 切语音模式时旧实例会成孤儿（音轨/AudioContext/300s 定时器不释放、
      // 麦克风长开），此处兜底回收（已停止的实例 dispose 为空操作）。
      recorderRef.current?.dispose();
      const rec = new MicRecorder();
      recorderRef.current = rec;
      rec.start((wav) => {
        // 300s 超时自动停止：与手动停止走同一识别流程（音频不丢）
        void stopAndTranscribe(wav, true);
      }).catch((e) => {
        voiceResolveRef.current = null;
        recorderRef.current = null;
        const msg = (e as Error).message || "";
        if (/Permission|NotAllowed|denied/i.test(msg)) {
          showToast("err", "麦克风权限被拒绝，请在系统设置中允许 Memora 使用麦克风");
        } else if (/device|No mic|NotFound/i.test(msg)) {
          showToast("err", "未检测到麦克风设备");
        } else {
          showToast("err", `无法开始录音：${msg}`);
        }
        reject(e);
      });
    });

  const voiceLoop = async () => {
    if (voiceOnRef.current) return;
    voiceOnRef.current = true;
    setVoiceMode(true);
    // 循环串行推进：会话 id 本地跟踪（服务端新建会话时同步写回，
    // 避免读到陈旧的 state 闭包）
    let sid = sessionId;
    try {
      while (voiceOnRef.current) {
        // ① 听
        setVoicePhase("listening");
        const text = await listenOnce();
        if (!voiceOnRef.current) break;
        // v0.17.6（F-M1）：防御性双保险——语音模式中 loadSession/newChat
        // 入口已拦截切会话；若仍发现会话被外部切走（未来新增入口遗漏拦截），
        // 立即退出：绝不把识别文本发往旧会话、更不把旧会话消息覆盖进新视图
        if (sessionIdRef.current && sessionIdRef.current !== sid) {
          showToast("err", "已切换会话，退出语音陪伴模式");
          break;
        }
        const msg = text.trim();
        if (!msg) {
          // 没听到（误触/环境噪音）：再多听几次，连续空转就退出，
          // 防麦克风一直开着
          voiceEmptyStreak.current += 1;
          if (voiceEmptyStreak.current >= 3) {
            showToast("err", "连续几次都没有听到声音，先退出语音陪伴模式了");
            break;
          }
          continue;
        }
        voiceEmptyStreak.current = 0;
        // ② 自动发送 + 流式收集回复（聊天窗口同步显示）
        setVoicePhase("thinking");
        let reply = "";
        let failed = "";
        let done = false;
        // v0.17.2：持有中止句柄——退出语音模式 / 组件卸载时可中断本流，
        // 避免后端在客户端已停止后继续消耗 LLM 生成。
        const abortCtrl = new AbortController();
        streamAbortRef.current = abortCtrl;
        try {
          await streamChat(
            { session_id: sid, message: msg },
            {
              onMeta: (e) => {
                if (e.new_session || !sid) {
                  sid = e.session_id;
                  setSessionId(sid);
                }
              },
              onDelta: (t) => { reply += t; pushDelta(t); },
              onSafety: (e) => { if (e.resources) setCrisis(e.resources); },
              onNotice: (e) => setNotice(e.message),
              onDone: (e) => { done = true; if (e.session_id) sid = e.session_id; },
              onError: (e) => { failed = e.message; },
            },
            abortCtrl.signal,
          );
        } catch (e) {
          failed = (e as Error).message;
        }
        clearDeltaBuf();  // v0.17.5：流已结束，作废未冲刷的增量帧
        setDraft("");
        if (!voiceOnRef.current) break;
        if (failed || !done || !reply.trim()) {
          // v0.17.6（F-M1）：本流被主动中止（退出语音模式/卸载等）属预期
          // 退出，不误报「发送失败」（此前切会话语径会弹误导文案）；仅真实
          // 失败才提示并退出
          if (abortCtrl.signal.aborted) break;
          showToast("err", failed || "发送失败，已退出语音陪伴模式");
          break;
        }
        // 同步消息列表与统计（与正常发送的 done 后处理一致）
        try {
          const data = await api.getSession(sid);
          setMessages(
            data.messages.map((m: MessageItem) => ({
              key: String(m.id),
              role: m.role,
              content: m.content,
              created_at: m.created_at,
              message_id: m.message_id,
            })),
          );
        } catch {
          /* 保留本地视图（刷新会话即可见） */
        }
        refreshSessions();
        onMemoryChange();
        refreshIntimacy();
        later(refreshIntimacy, 2500);
        // ③ 朗读：同步端点，播完才 resolve → 再继续听。朗读失败
        // （无语音包等）不打断对话，跳过朗读继续听。
        setVoicePhase("speaking");
        try {
          await api.speakTTS(reply, settingsRef.current?.tts_voice || "");
        } catch {
          /* 朗读失败不打断对话 */
        }
      }
    } catch {
      /* listenOnce 启动失败：提示已在源头给出，退出即可 */
    } finally {
      voiceOnRef.current = false;
      voiceResolveRef.current = null;
      setVoiceMode(false);
      setVoicePhase("listening");
      recorderRef.current?.dispose();
      recorderRef.current = null;
      clearDeltaBuf();  // v0.17.5：退出语音模式时作废残留增量帧
      setDraft("");
    }
  };

  // 停止语音陪伴循环（语音按钮停止分支 / 删除当前会话共用）：置退出标记、
  // 中止在途流；若正在录音先停掉并交识别回调——循环在下一检查点退出
  const stopVoiceLoop = () => {
    voiceOnRef.current = false;
    streamAbortRef.current?.abort();
    const rec = recorderRef.current;
    if (rec?.recording) void stopAndTranscribe(undefined, true);
  };

  // 语音按钮：开启/停止循环。停止时若正在聆听先停录音（识别回调
  // 唤醒循环、循环在检查点退出）；朗读中则等当前句读完（同步朗读
  // 无法打断）。
  const toggleVoiceMode = () => {
    if (voiceOnRef.current) {
      // v0.17.2：若此刻正在流式生成，中止之（否则后端继续空耗 LLM）
      stopVoiceLoop();
      return;
    }
    if (!asrReady) return;
    voiceEmptyStreak.current = 0;
    void voiceLoop();
  };

  useEffect(() => {
    refreshSessions();
    refreshIntimacy();
  }, [refreshSessions, refreshIntimacy]);

  useEffect(() => {
    if (settings && !settings.onboarding_done) {
      setOnbAiName(persona?.persona?.stable_traits?.ai_name || "小忆");
      setShowOnboarding(true);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [settings?.onboarding_done]);

  useEffect(() => {
    // v0.17.5（F-2）：尊重用户滚动位置——上滑回顾历史时不拽回底部；
    // 流式中（draft 非空）用即时滚动：每个 delta 都调 smooth 会让动画
    // 不断互相打断，反而更卡。
    if (!stickBottomRef.current) return;
    bottomRef.current?.scrollIntoView({
      behavior: draft ? "auto" : "smooth",
    });
  }, [messages, draft, notice]);

  // v0.17.1：会话加载请求序号。快速连点不同会话时响应乱序到达——迟到的
  // 旧响应会覆盖已切走会话的消息列表（侧栏高亮 A、显示 B 的消息、下一条
  // 发错会话）。只有最新一次请求（含 newChat 作废旧响应）允许写状态。
  const loadSeqRef = useRef(0);

  const loadSession = useCallback(async (id: string) => {
    // v0.17.6（F-M1）：语音陪伴模式中拦截切会话——循环按快照 sid 持续写
    // 旧会话，流结束后还会把旧会话消息覆盖进切走后的视图（侧栏此前仅以
    // streaming 作守卫，语音循环不置 streaming，聆听/朗读阶段可点）。
    // 选入口拦截而非侧栏整体禁用：交互一致（可点但提示），且搜索结果等
    // 未来新增入口自动被覆盖
    if (voiceOnRef.current) {
      showToast("err", "语音陪伴模式中，请先点 🗣️ 退出再切换会话");
      return;
    }
    const seq = ++loadSeqRef.current;
    setSessionId(id);
    setDraft("");
    clearDeltaBuf();          // v0.17.5：作废上一会话可能残留的增量帧
    stickBottomRef.current = true;  // v0.17.5：切会话强制贴底
    setMemoryCount(null);
    setMemoryRefs([]);
    setShowMemoryPanel(false);
    setNotice("");
    setImageData("");
    setPreview("");
    // v0.17.2：切换会话即作废上一会话的在途图片缩略图与流式回复——避免旧
    // 缩略图挂到新会话、旧流继续消耗 LLM 并覆盖新会话视图。
    pendingImageRef.current = "";
    streamAbortRef.current?.abort();
    try {
      const data = await api.getSession(id);
      if (seq !== loadSeqRef.current) return; // 已有更新的切换/新对话：丢弃过期响应
      setMessages(
        data.messages.map((m: MessageItem) => ({
          key: String(m.id),
          role: m.role,
          content: m.content,
          created_at: m.created_at,
          message_id: m.message_id,
        })),
      );
    } catch (e) {
      if (seq !== loadSeqRef.current) return;
      showToast("err", `加载会话失败：${(e as Error).message}`);
    }
  }, [showToast, setPreview]);

  const newChat = () => {
    // v0.17.6（F-M1）：同 loadSession——语音模式中拦截新建对话（否则循环
    // 继续写旧会话并把旧消息覆盖进空视图）
    if (voiceOnRef.current) {
      showToast("err", "语音陪伴模式中，请先点 🗣️ 退出再新建对话");
      return;
    }
    loadSeqRef.current++; // 作废在途的 loadSession 响应（与序号守卫同一机制）
    setSessionId("");
    setMessages([]);
    setDraft("");
    clearDeltaBuf();              // v0.17.5：作废残留增量帧
    stickBottomRef.current = true; // v0.17.5：新对话强制贴底
    setMemoryCount(null);
    setMemoryRefs([]);
    setShowMemoryPanel(false);
    setNotice("");
    setCrisis(null);
    setImageData("");
    setPreview("");
    // v0.17.2：新对话即作废上一会话的在途图片缩略图与流式回复。
    pendingImageRef.current = "";
    streamAbortRef.current?.abort();
    textareaRef.current?.focus();
  };

  // 删除会话；名下有「仅本会话」记忆时确认框提示将一并清理（全局记忆保留）
  const removeSession = async (s: SessionItem) => {
    const n = s.scoped_memory_count ?? 0;
    const tip = n > 0
      ? `\n同时会清理其名下 ${n} 条「仅本会话」记忆（全局记忆保留）。`
      : "";
    if (!window.confirm(`删除该会话？其中的消息将一并删除，此操作不可恢复。${tip}`)) return;
    // v0.17.6（F-M1）：删除的是当前会话且正处语音陪伴模式——先退出循环
    // （否则 newChat 被语音模式拦截、循环还继续往正被删除的会话写）
    if (s.id === sessionId && voiceOnRef.current) stopVoiceLoop();
    try {
      const r = await api.deleteSession(s.id, n > 0);
      if (s.id === sessionId) newChat();
      refreshSessions();
      if (r.deleted_memories > 0) onMemoryChange();
      showToast("ok", "会话已删除");
    } catch (e) {
      showToast("err", (e as Error).message);
    }
  };

  // 无痕会话开关：开启后本会话不读不写长期记忆（聊天记录仍正常保存）
  const toggleSessionMemory = async (s: SessionItem) => {
    try {
      await api.setSessionMemory(s.id, !s.memory_disabled);
      refreshSessions();
      showToast(
        "ok",
        s.memory_disabled
          ? "已恢复本会话的长期记忆"
          : "已设为无痕会话：不读、不写长期记忆",
      );
    } catch (e) {
      showToast("err", (e as Error).message);
    }
  };

  // v0.9.0：会话导出 Markdown（纪念/分享回忆，纯本地文本）
  const exportMarkdown = async () => {
    if (!sessionId) return;
    try {
      await api.exportSessionMarkdown(sessionId);
      showToast("ok", "会话已导出为 Markdown 文件");
    } catch (e) {
      showToast("err", (e as Error).message);
    }
  };

  // v0.9.0：朗读一条回复（Windows 系统本地语音，离线不联网）
  const speak = async (m: DisplayMessage) => {
    // v0.17.1：语音陪伴模式聆听阶段麦克风全程开启——此时手动外放会被
    // 麦克风拾取，ASR 把 AI 自己的朗读转写为「用户输入」再发送，形成
    // 设计声明要杜绝的自对话回环。语音模式中禁用手动朗读（按钮已置灰）。
    if (speakingKey || !m.content.trim() || voiceOnRef.current) return;
    setSpeakingKey(m.key);
    try {
      const r = await api.speakTTS(m.content, settings?.tts_voice || "");
      if (!r.ok) showToast("err", r.message);
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setSpeakingKey("");
    }
  };

  // v0.9.0：全局消息搜索（弹窗内回车触发）
  const doSearch = async () => {
    const q = searchQ.trim();
    if (!q) {
      setSearchResults([]);
      setSearched(false);
      return;
    }
    setSearchLoading(true);
    try {
      const r = await api.searchMessages(q);
      setSearchResults(r.results);
      setSearched(true);
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setSearchLoading(false);
    }
  };

  // v0.10.0：选择图片附件（前端先校验类型/大小；发送时转 data URL）
  const pickImage = (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = "";  // 允许重复选择同一文件
    if (!file) return;
    if (!/^image\/(jpeg|png|gif|webp)$/.test(file.type)) {
      showToast("err", "仅支持 JPG / PNG / GIF / WebP 图片");
      return;
    }
    if (file.size > 8 * 1024 * 1024) {
      showToast("err", "图片过大（上限 8MB）");
      return;
    }
    // v0.17.2：读图是异步的（大图可达数百毫秒）。期间若切换了会话
    // （loadSeqRef 递增），丢弃本次结果，避免图片挂到错误的会话输入框。
    const seqAtPick = loadSeqRef.current;
    const reader = new FileReader();
    reader.onload = () => {
      if (seqAtPick !== loadSeqRef.current) return; // 已切换会话：作废
      const url = String(reader.result || "");
      if (!url.startsWith("data:image/")) return;
      setImageData(url);
      // 预览用本地 ObjectURL（发送后释放，不上传原图）。
      // v0.17.6（F-L2）：URL 先算好再进 setPreview——createObjectURL
      // 副作用不再放在 setState updater 内（StrictMode dev 双跑会多泄漏）
      setPreview(URL.createObjectURL(file));
    };
    reader.onerror = () => showToast("err", "读取图片失败");
    reader.readAsDataURL(file);
  };

  const clearImage = () => {
    setImageData("");
    setPreview("");
  };

  // 发送 / 重新生成共用流式管道（regenerateId 非空 = 重新生成最后回复）
  const startStream = async (regenerateId = "") => {
    // v0.17.1：语音陪伴模式下循环会自动发送并朗读，手动发送/重新生成会
    // 与语音循环并发跑第二条 streamChat——两路的 onDelta 交错混进同一个
    // 流式气泡、onDone 各自触发刷新互相覆盖。语音模式中拦截手动输入。
    if (voiceOnRef.current) {
      showToast("err", "语音陪伴模式中，请先退出再手动发送");
      return;
    }
    const text = input.trim();
    const sentImage = imageData;
    if ((!text && !sentImage && !regenerateId) || streaming) return;
    if (!regenerateId) {
      setInput("");
      setDraft("");
      clearImage();
    }
    setStreaming(true);
    setMemoryCount(null);
    setMemoryRefs([]);
    setShowMemoryPanel(false);
    setNotice("");
    if (!regenerateId) {
      const now = new Date().toISOString();
      pendingImageRef.current = sentImage;
      setMessages((prev) => [
        ...prev,
        {
          key: `local-u-${Date.now()}`,
          role: "user",
          // 带图发送立即显示缩略图（内存预览）；纯图无文字时不再用
          // 「🖼️ [图片]」图标占位——done 后缩略图重新挂回服务端消息
          content: text || (sentImage ? "" : "🖼️ [图片]"),
          image: sentImage || undefined,
          created_at: now,
          local: true,
        },
      ]);
    }
    // v0.17.2：每次发送/重新生成先中止可能残留的旧流，并持有新流的中止句柄
    // （组件卸载 / 切换会话 / 退出语音模式时可中断，避免后端在客户端离开后
    // 继续空耗 LLM）。
    streamAbortRef.current?.abort();
    const abortCtrl = new AbortController();
    streamAbortRef.current = abortCtrl;
    clearDeltaBuf();  // v0.17.5：作废上一轮流可能残留的未冲刷增量帧
    stickBottomRef.current = true;  // v0.17.5：发送即贴底
    // v0.17.5（F-3）：done 兜底标记——后端契约「error 必伴随 done」，但
    // 连接级中断（后端进程被杀 / 物理断连优雅关闭）仍可能让流正常结束
    // 而收不到 done：此前 UI 停在「生成中」无任何提示。
    let doneFired = false;
    let sawError = false;
    try {
      await streamChat(
        {
          session_id: sessionId,
          message: text,
          regenerate: regenerateId,
          image: sentImage || undefined,
        },
        {
          onMeta: (e) => {
            if (e.new_session || !sessionId) setSessionId(e.session_id);
          },
          onDelta: pushDelta,
          onImage: (e) => {
            // 失败原因以 notice 呈现；成功描述随 done 后的消息刷新可见
            if (e.message) setNotice(e.message);
          },
          onMemories: (e) => {
            setMemoryCount(e.count);
            setMemoryRefs(e.items ?? []);
            setShowMemoryPanel(false);
          },
          onSafety: (e) => {
            if (e.resources) setCrisis(e.resources);
          },
          onNotice: (e) => setNotice(e.message),
          onReplace: (e) => {
            clearDeltaBuf();  // v0.17.5：整体替换前作废缓冲，防幽灵文本
            setDraft(e.text);
          },
          onDone: async (e) => {
            doneFired = true;
            clearDeltaBuf();  // v0.17.5：done 后不再接受任何增量帧
            setDraft("");
            if (e.session_id) {
              // v0.17.6（F-M2）：onDone 是 async 但 streamChat 不等待它完成——
              // finally 的 setStreaming(false) 先落地，用户随即切会话时本请求
              // 可能仍在途；无守卫的 setMessages 会用旧会话消息覆盖新会话视图。
              // 复用 loadSeqRef 序号范式：发起前记快照，落地前比对（切会话/
              // 新建对话都会递增序号，与 loadSession 既有守卫同一机制）
              const seq = loadSeqRef.current;
              try {
                const data = await api.getSession(e.session_id);
                const list: DisplayMessage[] = data.messages.map(
                  (m: MessageItem) => ({
                    key: String(m.id),
                    role: m.role,
                    content: m.content,
                    created_at: m.created_at,
                    message_id: m.message_id,
                  }));
                // v0.17.1：把会话内缩略图重新挂回刚发送的用户消息
                // （服务端只存文字描述；重载后消失属隐私设计）
                const pending = pendingImageRef.current;
                if (pending) {
                  for (let i = list.length - 1; i >= 0; i--) {
                    if (list[i].role === "user") {
                      list[i].image = pending;
                      break;
                    }
                  }
                  pendingImageRef.current = "";
                }
                // 已切走会话：丢弃过期响应（F-M2）
                if (seq === loadSeqRef.current) setMessages(list);
              } catch {
                /* 保留本地视图 */
              }
            }
            refreshSessions();
            onMemoryChange();
            // 亲密度评估在回复后异步进行：立即拉一次，延迟再拉一次
            // 以拿到本轮评估结果
            refreshIntimacy();
            later(refreshIntimacy, 2500);
          },
          onError: (e) => {
            sawError = true;
            setNotice(e.message);
          },
        },
        abortCtrl.signal,
      );
      // v0.17.5（F-3）：流正常结束却没收到 done 事件——连接被掐断（非本端
      // 主动中止）。保留已生成的部分内容（draft 不清空），给出可见提示；
      // error 已提示过的不再重复（sawError）。
      if (!doneFired && !sawError && !abortCtrl.signal.aborted) {
        setNotice("与后端的连接中断，上方回复可能不完整；可重新发送或点击重新生成。");
      }
    } catch (e) {
      setNotice(`发送失败：${(e as Error).message}`);
    } finally {
      setStreaming(false);
    }
  };

  const send = () => startStream();

  // v0.9.0：重新生成——以最后一条用户提问重跑回复，替换旧回复
  const regenerate = (messageId: string) => startStream(messageId);

  const submitOnboarding = async () => {
    const patch: Record<string, unknown> = {
      "stable_traits.ai_name": onbAiName.trim() || "小忆",
      "stable_traits.tone": onbTone,
    };
    if (onbName.trim()) {
      patch["user_preferences.preferred_name"] = onbName.trim();
    }
    try {
      await api.patchPersona(patch);
      await api.patchSettings({ onboarding_done: true });
      setShowOnboarding(false);
      onPersonaChange();
      onSettingsChange();
      showToast("ok", "设置完成，开始聊天吧");
    } catch (e) {
      showToast("err", (e as Error).message);
    }
  };

  const handleKey = (e: React.KeyboardEvent) => {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      send();
    }
  };

  return (
    <div className="flex-1 flex min-h-0">
      {/* ── 会话列表 ── */}
      <div className="w-52 shrink-0 border-r border-slate-800 flex-col hidden md:flex">
        <div className="p-3 border-b border-slate-800">
          <button onClick={newChat} disabled={streaming} className="btn-primary w-full">
            ＋ 新建对话
          </button>
        </div>
        <div className={`flex-1 overflow-y-auto py-1 ${navCollapsed ? "pb-14" : ""}`}>
          {sessions.length === 0 && (
            <div className="text-xs text-slate-600 text-center py-6 px-3">
              还没有对话
            </div>
          )}
          {sessions.map((s) => (
            <div
              key={s.id}
              onClick={streaming ? undefined : () => loadSession(s.id)}
              className={`group mx-2 mb-0.5 px-2.5 py-2 rounded-lg cursor-pointer transition-colors ${
                s.id === sessionId
                  ? "bg-slate-800/80"
                  : "hover:bg-slate-800/40"
              }`}
            >
              <div className="flex items-center gap-1">
                <div className="flex-1 min-w-0 text-[13px] text-slate-200 truncate">
                  {s.memory_disabled && (
                    <span title="无痕会话：不读不写长期记忆">🔕 </span>
                  )}
                  {s.title || "新对话"}
                </div>
                <button
                  onClick={(e) => {
                    e.stopPropagation();
                    toggleSessionMemory(s);
                  }}
                  className={`opacity-0 group-hover:opacity-100 text-xs px-1 cursor-pointer ${
                    s.memory_disabled
                      ? "text-amber-400/80 hover:text-amber-300"
                      : "text-slate-500 hover:text-amber-400"
                  }`}
                  title={
                    s.memory_disabled
                      ? "恢复本会话的长期记忆"
                      : "设为无痕会话（不读、不写长期记忆）"
                  }
                >
                  {s.memory_disabled ? "🔔" : "🔕"}
                </button>
                <button
                  onClick={(e) => {
                    e.stopPropagation();
                    removeSession(s);
                  }}
                  className="opacity-0 group-hover:opacity-100 text-slate-500 hover:text-rose-400 text-xs px-1 cursor-pointer"
                  title="删除会话"
                >
                  ✕
                </button>
              </div>
              <div className="text-[10px] text-slate-600 mt-0.5">
                {formatTime(s.updated_at)}
              </div>
            </div>
          ))}
        </div>
      </div>

      {/* ── 聊天区 ── */}
      <div className="flex-1 flex flex-col min-w-0">
        {/* 工具栏：全局搜索 + 导出 Markdown（v0.9.0）| 亲密度指示 */}
        <div className="px-4 pt-2.5 flex items-center justify-between gap-2">
          <div className="flex items-center gap-1.5">
            <button
              onClick={() => setShowSearch(true)}
              title="在全部会话里搜索聊天内容（仅检索本机数据）"
              className="px-2.5 py-1 rounded-full bg-slate-900/70 border border-slate-800 text-[11px] text-slate-400 hover:text-amber-300 hover:border-amber-800/60 cursor-pointer transition-colors"
            >
              🔍 搜索
            </button>
            {sessionId && (
              <button
                onClick={exportMarkdown}
                title="把当前会话导出为 Markdown 文件，纪念或分享这段回忆"
                className="px-2.5 py-1 rounded-full bg-slate-900/70 border border-slate-800 text-[11px] text-slate-400 hover:text-amber-300 hover:border-amber-800/60 cursor-pointer transition-colors"
              >
                📄 导出
              </button>
            )}
            {/* v0.15.0：常驻求助入口——随时可查心理援助资源（本地内置，
                离线可用）；危机命中时资源卡也会自动弹出 */}
            <button
              onClick={async () => {
                try {
                  const r = helpRes ?? (await api.getSafetyResources());
                  setHelpRes(r);
                  setCrisis(r);
                } catch {
                  showToast("err", "求助资源加载失败");
                }
              }}
              title="查看心理援助资源（热线号码，本地内置离线可用）"
              className="px-2.5 py-1 rounded-full bg-slate-900/70 border border-slate-800 text-[11px] text-slate-400 hover:text-rose-300 hover:border-rose-800/60 cursor-pointer transition-colors"
            >
              🆘 求助
            </button>
          </div>
          <div
            className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-slate-900/70 border border-slate-800 text-[11px] cursor-default"
            title={
              intimacy && intimacy.score !== null
                ? `${intimacy.reason || "自动评估"}\n更新于 ${formatTime(intimacy.updated_at || "")} · 由 AI 根据最近聊天内容自动评估，不可手动修改`
                : "聊过几轮后，AI 会根据聊天内容自动评估并显示在这里"
            }
          >
            <span>💞</span>
            {intimacy && intimacy.score !== null ? (
              <span className="text-slate-400">
                亲密度{" "}
                <span
                  className={`font-mono font-semibold ${
                    intimacy.score >= 0 ? "text-rose-400" : "text-slate-300"
                  }`}
                >
                  {intimacy.score > 0 ? `+${intimacy.score}` : intimacy.score}
                </span>
                <span className="text-slate-600"> · </span>
                {intimacy.level}
              </span>
            ) : (
              <span className="text-slate-500">亲密度 · 待评估</span>
            )}
          </div>
        </div>

        {/* 危机资源横幅 */}
        {crisis && (
          <div className="m-3 mb-0 p-3.5 rounded-xl bg-rose-950/60 border border-rose-900 text-sm">
            <div className="flex items-start justify-between gap-2">
              <div className="font-medium text-rose-200">
                你不是一个人在面对这些
              </div>
              <button
                onClick={() => setCrisis(null)}
                className="text-rose-400 hover:text-rose-200 cursor-pointer"
              >
                ✕
              </button>
            </div>
            <ul className="mt-2 space-y-1 text-rose-300/90 text-[13px]">
              {crisis.emergency?.map((line, i) => (
                <li key={`e${i}`}>· {line}</li>
              ))}
              {crisis.hotlines?.map((h) => (
                <li key={h.number}>
                  · {h.name}：<span className="font-semibold">{h.number}</span>
                  （{h.note}）
                </li>
              ))}
            </ul>
            {crisis.disclaimer && (
              <div className="mt-2 text-[11px] text-rose-400/70">
                {crisis.disclaimer}
              </div>
            )}
          </div>
        )}

        {/* 依赖平衡提醒（v0.15.0）：深夜/依赖信号达阈值时的温和提醒 */}
        {balance && balance.enabled && balance.reminders.length > 0
          && !balanceDismissed && (
          <div className="mx-3 mt-3 p-3.5 rounded-xl bg-amber-950/40 border border-amber-900/60 text-sm">
            <div className="flex items-start justify-between gap-2">
              <div className="font-medium text-amber-200">
                🫂 本周小提醒
              </div>
              <button
                onClick={dismissBalance}
                title="知道了，本周不再提示"
                className="text-amber-400/70 hover:text-amber-200 cursor-pointer"
              >
                ✕
              </button>
            </div>
            <ul className="mt-2 space-y-1.5 text-amber-100/80 text-[13px] leading-relaxed">
              {balance.reminders.map((r) => (
                <li key={r.key}>· {r.text}</li>
              ))}
            </ul>
            <div className="mt-2 text-[11px] text-amber-500/60">
              由最近 {balance.stats.window_days} 天的本机聊天统计生成（零模型
              消耗）；可在「设置 → 陪伴与语音」关闭
            </div>
          </div>
        )}

        {/* 不记忆模式提示 */}
        {!memoryEnabled && (
          <div className="mx-3 mt-3 px-3 py-2 rounded-lg bg-slate-800/60 border border-slate-700 text-xs text-slate-400">
            🔕 不记忆模式已开启：本次聊天不会沉淀长期记忆。可在「记忆」页随时恢复。
          </div>
        )}

        {/* 无痕会话提示 */}
        {memoryEnabled && currentSession?.memory_disabled && (
          <div className="mx-3 mt-3 px-3 py-2 rounded-lg bg-slate-800/60 border border-slate-700 text-xs text-slate-400">
            🕶️ 无痕会话：本会话不读取、也不写入长期记忆（聊天记录仍按留存策略保存）。
            在左侧会话列表点 🔔 可恢复。
          </div>
        )}

        {/* 消息流 */}
        <div
          ref={scrollBoxRef}
          onScroll={handleScroll}
          className="flex-1 overflow-y-auto px-4 py-4 space-y-4"
        >
          {messages.length === 0 && !draft && (
            <div className="h-full flex items-center justify-center">
              <EmptyState
                icon="🌙"
                title={`你好，我是${aiName}`}
                desc={
                  memoryEnabled
                    ? "我会记住对你重要的事，也会守住你划下的边界。说点什么开始吧。"
                    : "不记忆模式下，我不会保存聊天内容。说点什么开始吧。"
                }
              />
            </div>
          )}

          {messages.map((m, idx) => (
            <div key={m.key}>
              {m.role === "system" ? (
                <div className="flex justify-center">
                  <div className="px-3 py-1.5 rounded-full bg-slate-800/70 text-xs text-slate-400">
                    {m.content}
                  </div>
                </div>
              ) : (
                <div className={`flex ${m.role === "user" ? "justify-end" : "justify-start"} gap-2.5 group`}>
                  {m.role === "assistant" && (
                    <div className="w-8 h-8 rounded-full bg-amber-900/40 border border-amber-800/50 flex items-center justify-center text-amber-400 text-sm shrink-0 mt-1">
                      {aiName.slice(0, 1)}
                    </div>
                  )}
                  {/* v0.9.0：AI 回复操作（hover 显示）——朗读 + 重新生成 */}
                  {m.role === "assistant" && (
                    <div className="flex flex-col gap-1 pt-1.5 shrink-0 opacity-0 group-hover:opacity-100 transition-opacity">
                      <button
                        onClick={() => speak(m)}
                        disabled={speakingKey !== "" || !m.content.trim() || voiceMode}
                        title={voiceMode
                          ? "语音陪伴模式中：聆听期间麦克风开启，手动朗读会造成自对话回环"
                          : "朗读这条回复（Windows 系统本地语音，完全离线）"}
                        className="w-6 h-6 rounded-md text-[11px] text-slate-500 hover:text-amber-300 hover:bg-slate-800 disabled:opacity-40 cursor-pointer"
                      >
                        {speakingKey === m.key ? "🔊" : "🔈"}
                      </button>
                      {!streaming && m.message_id &&
                        !messages.slice(idx + 1).some((x) => x.role === "assistant") && (
                        <button
                          onClick={() => regenerate(m.message_id || "")}
                          title="不满意？让 AI 重新生成这条回复"
                          className="w-6 h-6 rounded-md text-[11px] text-slate-500 hover:text-amber-300 hover:bg-slate-800 cursor-pointer"
                        >
                          ↻
                        </button>
                      )}
                    </div>
                  )}
                  <div
                    className={`max-w-[75%] rounded-2xl px-4 py-2.5 text-sm leading-relaxed whitespace-pre-wrap break-words ${
                      m.role === "user"
                        ? "bg-amber-700/25 border border-amber-800/40 text-amber-50 rounded-br-md"
                        : "bg-slate-900 border border-slate-800 text-slate-200 rounded-bl-md"
                    }`}
                  >
                    {/* v0.17.1：会话内图片缩略图（原图不落盘，仅内存可见） */}
                    {m.image && (
                      <img
                        src={m.image}
                        alt="发送的图片"
                        title="原图仅本次会话内预览，不写入磁盘"
                        className="max-w-full max-h-56 rounded-lg object-contain mb-1.5"
                      />
                    )}
                    {m.content}
                    <div className="text-[10px] text-slate-500 mt-1">
                      {formatTime(m.created_at)}
                    </div>
                  </div>
                </div>
              )}
              {/* 上一轮引用的记忆（v0.6.0：点击展开检索解释面板） */}
              {idx === messages.length - 1 && memoryCount !== null && memoryCount > 0 && m.role === "assistant" && (
                <div className="ml-10 mt-1 space-y-1">
                  <button
                    className="text-[10px] text-slate-600 hover:text-slate-400 cursor-pointer transition-colors"
                    title={memoryRefs.length ? "点击查看每条记忆的召回原因" : undefined}
                    onClick={() =>
                      memoryRefs.length && setShowMemoryPanel((v) => !v)}
                  >
                    🧠 本轮参考了 {memoryCount} 条记忆
                    {memoryRefs.length > 0 && (showMemoryPanel ? " ▾" : " ▸")}
                  </button>
                  {showMemoryPanel && memoryRefs.length > 0 && (
                    <div className="max-w-[75%] bg-slate-900/70 border border-slate-800 rounded-lg px-3 py-2 space-y-1.5">
                      <div className="text-[10px] text-slate-500">
                        检索解释：以下记忆被本轮参考的原因（仅本机展示）
                      </div>
                      {memoryRefs.map((r) => (
                        <div key={r.id} className="text-[11px] leading-relaxed">
                          <span className="text-amber-500/80">
                            {retrievalPathLabel(r.reason)}
                          </span>
                          <span className="text-slate-400"> · {r.content}</span>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              )}
            </div>
          ))}

          {/* 流式草稿 */}
          {draft && (
            <div className="flex justify-start gap-2.5">
              <div className="w-8 h-8 rounded-full bg-amber-900/40 border border-amber-800/50 flex items-center justify-center text-amber-400 text-sm shrink-0 mt-1">
                {aiName.slice(0, 1)}
              </div>
              <div className="max-w-[75%] rounded-2xl rounded-bl-md px-4 py-2.5 text-sm leading-relaxed whitespace-pre-wrap break-words bg-slate-900 border border-slate-800 text-slate-200">
                {draft}
                <span className="inline-block w-2 h-4 bg-amber-500/70 ml-0.5 animate-pulse align-text-bottom" />
              </div>
            </div>
          )}

          {notice && (
            <div className="flex justify-center">
              <div className="px-3.5 py-2 rounded-xl bg-amber-950/50 border border-amber-900/60 text-xs text-amber-300 max-w-md text-center">
                {notice}
              </div>
            </div>
          )}

          {streaming && !draft && (
            <div className="flex justify-start gap-2.5">
              <div className="w-8 h-8 rounded-full bg-amber-900/40 border border-amber-800/50 flex items-center justify-center text-amber-400 text-sm shrink-0">
                {aiName.slice(0, 1)}
              </div>
              <div className="px-4 py-3 rounded-2xl bg-slate-900 border border-slate-800 text-slate-500 text-sm">
                正在输入…
              </div>
            </div>
          )}
          <div ref={bottomRef} />
        </div>

        {/* 输入区 */}
        <div className="border-t border-slate-800 p-3">
          {/* v0.17.0：语音陪伴模式状态条（严格串行：听→发送→朗读→再听） */}
          {voiceMode && (
            <div className="flex items-center gap-2 mb-2 px-3 py-1.5 rounded-lg bg-amber-950/40 border border-amber-900/50 text-xs text-amber-300">
              {voicePhase === "listening" && (
                <span className="animate-pulse">
                  🎙️ 在听…说完再点一下语音按钮发送（300 秒后自动结束）
                </span>
              )}
              {voicePhase === "thinking" && <span>🤔 {aiName} 在想…</span>}
              {voicePhase === "speaking" && (
                <span>🔊 {aiName} 在说…说完自动继续听</span>
              )}
            </div>
          )}
          {/* v0.10.0：图片附件预览（原图仅本地预览，发送即转为文字描述） */}
          {imagePreview && (
            <div className="flex items-center gap-2 mb-2 px-1">
              <img
                src={imagePreview}
                alt="图片预览"
                className="h-12 w-12 rounded-lg object-cover border border-slate-700"
              />
              <span className="text-[11px] text-slate-500">
                发送时图片将转成文字描述进入对话（原图不保存）
              </span>
              <button
                onClick={clearImage}
                className="text-[11px] text-slate-500 hover:text-rose-400 cursor-pointer"
              >
                ✕ 移除
              </button>
            </div>
          )}
          <div className="flex items-end gap-2">
            <input
              ref={fileInputRef}
              type="file"
              accept="image/jpeg,image/png,image/gif,image/webp"
              className="hidden"
              onChange={pickImage}
            />
            <button
              onClick={() => fileInputRef.current?.click()}
              disabled={streaming || !visionEnabled}
              title={
                visionEnabled
                  ? "发送图片（转成文字描述后进入对话，原图不保存）"
                  : "图片理解已关闭（可在「隐私与设置」开启）"
              }
              className="h-[38px] px-3 rounded-lg border border-slate-800 bg-slate-900 text-slate-400 hover:text-amber-300 hover:border-amber-800/60 cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
            >
              🖼️
            </button>
            <button
              onClick={toggleMic}
              disabled={streaming || transcribing || !asrReady || voiceMode}
              title={
                transcribing
                  ? "正在识别…"
                  : recording
                    ? "停止录音并识别（文字将填入输入框）"
                    : asrStatus === null
                      ? "检测语音组件中…"
                      : asrStatus.available
                        ? "语音输入（本机识别，录音不出这台电脑）"
                        : "语音组件不可用：请确认已安装语音识别模型"
              }
              className={`h-[38px] px-3 rounded-lg border cursor-pointer transition-colors disabled:opacity-40 disabled:cursor-not-allowed ${
                recording
                  ? "border-rose-700 bg-rose-950/40 text-rose-300 animate-pulse"
                  : "border-slate-800 bg-slate-900 text-slate-400 hover:text-emerald-300 hover:border-emerald-800/60"
              }`}
            >
              {transcribing ? "⏳" : recording ? "⏹" : "🎤"}
            </button>
            {/* v0.17.0：语音陪伴模式开关（🗣️；聆听中呼吸灯） */}
            <button
              onClick={toggleVoiceMode}
              disabled={
                !voiceMode
                && (!asrReady || streaming || transcribing || recording)
              }
              title={
                voiceMode
                  ? "退出语音陪伴模式"
                  : asrStatus === null
                    ? "检测语音组件中…"
                    : asrStatus.available
                      ? "语音陪伴模式：说完自动发送、回复自动朗读、读完继续听（识别与朗读均在本机；朗读期间麦克风关闭）"
                      : "语音组件不可用：请确认已安装语音识别模型"
              }
              className={`h-[38px] px-3 rounded-lg border cursor-pointer transition-colors disabled:opacity-40 disabled:cursor-not-allowed ${
                voiceMode
                  ? "border-amber-600 bg-amber-950/50 text-amber-300 animate-pulse"
                  : "border-slate-800 bg-slate-900 text-slate-400 hover:text-amber-300 hover:border-amber-800/60"
              }`}
            >
              🗣️
            </button>
            <textarea
              ref={textareaRef}
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={handleKey}
              rows={Math.min(4, Math.max(1, input.split("\n").length))}
              placeholder={`想聊什么都可以，${aiName}在听。（Enter 发送，Shift+Enter 换行）`}
              className="input resize-none flex-1"
              disabled={streaming || voiceMode}
            />
            <button
              onClick={send}
              disabled={streaming || voiceMode || (!input.trim() && !imageData)}
              className="btn-primary h-[38px] px-5"
            >
              {streaming ? "回复中…" : "发送"}
            </button>
          </div>
          <div className="flex justify-between mt-1.5 px-1">
            <button
              onClick={() => setShowOnboarding(true)}
              className="text-[11px] text-slate-600 hover:text-slate-400 cursor-pointer"
            >
              重新设置称呼与语气
            </button>
            <span className="text-[11px] text-slate-700">
              聊天内容加密存储在本机
            </span>
          </div>
        </div>
      </div>

      {/* ── 首次引导弹窗 ── */}
      {showOnboarding && (
        <div className="fixed inset-0 z-40 bg-black/60 flex items-center justify-center p-4">
          <div className="card w-full max-w-md space-y-4">
            <div>
              <h2 className="text-base font-semibold text-slate-100">
                欢迎使用 Memora 👋
              </h2>
              <p className="text-xs text-slate-500 mt-1">
                花 30 秒设置一下，让我更好地陪着你。所有设置随时可以改。
              </p>
            </div>
            <div>
              <label className="label">我该怎么称呼你？</label>
              <input
                className="input"
                value={onbName}
                onChange={(e) => setOnbName(e.target.value)}
                placeholder="例如：阿蓝（可留空）"
              />
            </div>
            <div>
              <label className="label">希望我叫什么名字？</label>
              <input
                className="input"
                value={onbAiName}
                onChange={(e) => setOnbAiName(e.target.value)}
                placeholder="小忆"
              />
            </div>
            <div>
              <label className="label">喜欢的语气</label>
              <div className="grid grid-cols-2 gap-2">
                {TONE_OPTIONS.map((t) => (
                  <button
                    key={t.value}
                    onClick={() => setOnbTone(t.value)}
                    className={`px-3 py-2 rounded-lg text-sm border cursor-pointer transition-colors ${
                      onbTone === t.value
                        ? "border-amber-600 bg-amber-900/30 text-amber-300"
                        : "border-slate-700 bg-slate-900 text-slate-400 hover:border-slate-600"
                    }`}
                  >
                    {t.label}
                  </button>
                ))}
              </div>
            </div>
            <div className="text-[11px] text-slate-500 leading-relaxed bg-slate-950/60 rounded-lg p-3 border border-slate-800">
              Memora 是聊天陪伴工具，不是心理治疗或医疗服务。开启长期记忆后，
              抽取的记忆会加密保存在本机，你可以随时在「记忆」页查看、修改或删除；
              涉及心理危机时，我会建议并帮助你联系现实中的专业资源。
            </div>
            <div className="flex justify-end gap-2">
              <button
                className="btn-ghost"
                onClick={() => {
                  // 即使用户跳过，也标记完成，不再打扰
                  api.patchSettings({ onboarding_done: true }).then(onSettingsChange).catch(() => {});
                  setShowOnboarding(false);
                }}
              >
                跳过
              </button>
              <button className="btn-primary" onClick={submitOnboarding}>
                开始使用
              </button>
            </div>
          </div>
        </div>
      )}

      {/* ── 全局消息搜索弹窗（v0.9.0：跨全部会话检索，仅本机数据）── */}
      {showSearch && (
        <div
          className="fixed inset-0 z-40 bg-black/60 flex items-start justify-center p-4 pt-20"
          onClick={() => setShowSearch(false)}
        >
          <div
            className="card w-full max-w-xl max-h-[70vh] flex flex-col"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center gap-2 pb-3 border-b border-slate-800">
              <input
                autoFocus
                className="input flex-1"
                value={searchQ}
                onChange={(e) => setSearchQ(e.target.value)}
                onKeyDown={(e) => {
                  // v0.17.1：IME 守卫——中文输入法按 Enter 上屏候选词
                  // 不算「确认搜索」（与主输入框/耳语窗一致）
                  if (e.key === "Enter" && !e.nativeEvent.isComposing) doSearch();
                  if (e.key === "Escape") setShowSearch(false);
                }}
                placeholder="搜索全部聊天内容…（Enter 搜索，Esc 关闭）"
              />
              <button
                className="btn-primary px-4"
                disabled={searchLoading}
                onClick={doSearch}
              >
                {searchLoading ? "搜索中…" : "搜索"}
              </button>
              <button
                className="text-slate-500 hover:text-slate-300 px-2 cursor-pointer"
                onClick={() => setShowSearch(false)}
              >
                ✕
              </button>
            </div>
            <div className="flex-1 overflow-y-auto mt-3 space-y-2">
              {searched && searchResults.length === 0 && !searchLoading && (
                <div className="text-center text-xs text-slate-600 py-8">
                  没有找到包含「{searchQ.trim()}」的聊天记录
                </div>
              )}
              {searchResults.map((r) => (
                <button
                  key={r.message_id}
                  // v0.17.1：流式期间禁止经搜索切换会话——否则 sessionId
                  // 已切走而原会话的流仍在跑，onDone 又用旧会话消息覆盖
                  // 列表，造成「高亮 S2、显示 S1 消息、下一条发错会话」
                  onClick={streaming ? undefined : () => {
                    setShowSearch(false);
                    loadSession(r.session_id);
                  }}
                  className="w-full text-left rounded-lg border border-slate-800 bg-slate-900/60 hover:border-amber-800/60 px-3 py-2.5 cursor-pointer transition-colors"
                >
                  <div className="flex items-center justify-between gap-2 text-[10px] text-slate-600">
                    <span className="truncate">
                      💬 {r.session_title || "未命名会话"} ·{" "}
                      {r.role === "user" ? "我" : "AI"}
                    </span>
                    <span className="shrink-0">{formatTime(r.created_at)}</span>
                  </div>
                  <div className="text-xs text-slate-300 mt-1 line-clamp-3 whitespace-pre-wrap break-words">
                    {r.content}
                  </div>
                </button>
              ))}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
