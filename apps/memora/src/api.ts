// ── Memora API 客户端（开发走 Vite 代理，生产直连本地后端）──
import type {
  ActiveIdentity, AuditEvent, BalanceReport, BackupItem, ChatDoneEvent,
  ChatMemoryRef, ChatMetaEvent, DeadJob, EmbeddingConfig, ImportReport,
  ImportantDate, IntimacyState, LLMConfig, MemoryItem, MemoryGraph,
  MemoryStats, MessageSearchResult, MoodCalendar, MoodKey, MonthlyReport,
  PersonaIdentity, PersonaProfile, PersonaSuggestion, PersonaVersion,
  PrivacySettings, TTSVoice, TokenUsage, UserProfileRow, UserProfileView,
  ProviderDef, QQConfig, SafetyResources, SessionItem, MessageItem, Stats,
} from "./types";

const API_BASE = import.meta.env.DEV
  ? "/api/v1"
  : "http://127.0.0.1:8700/api/v1";

// 本地 API token（v0.8.0）：桌面模式下由后端注入 index.html
// （window.__MEMORA_TOKEN__）；开发模式无注入 → 不带该头（后端豁免）。
declare global {
  interface Window { __MEMORA_TOKEN__?: string }
}

function authHeaders(): Record<string, string> {
  const t = window.__MEMORA_TOKEN__;
  return t ? { "X-Memora-Token": t } : {};
}

async function req<T>(path: string, options?: RequestInit): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    ...options,
    headers: {
      "Content-Type": "application/json",
      ...authHeaders(),
      ...(options?.headers as Record<string, string> | undefined),
    },
  });
  if (!res.ok) {
    let msg = `请求失败（HTTP ${res.status}）`;
    try {
      const data = await res.json();
      if (data?.detail) msg = String(data.detail);
    } catch {
      /* 忽略解析失败 */
    }
    throw new Error(msg);
  }
  return res.json() as Promise<T>;
}

export const api = {
  // 健康与统计
  stats: () => req<Stats>("/stats"),
  // Token 用量统计（v0.14.0）：总计/按场景/按天/最近明细
  tokenUsage: () => req<TokenUsage>("/tokens/usage"),
  // v0.8.0：健康检查携带存储加密状态（encrypted=false 时全局警示明文降级）
  getHealth: () =>
    req<{ status: string; app: string; version: string; time: string;
          encrypted: boolean; encryption_note: string }>("/health"),

  // 会话
  listSessions: () =>
    req<{ sessions: SessionItem[] }>("/sessions").then((r) => r.sessions),
  // v0.17.0：耳语发送完成打点（通知桌面壳隐藏耳语小窗；需 token，
  // 由 req 自动携带）
  whisperDone: () =>
    req<{ ok: boolean }>("/whisper/done", { method: "POST" }),
  createSession: (title = "") =>
    req<{ session: SessionItem }>("/sessions", {
      method: "POST",
      body: JSON.stringify({ title }),
    }).then((r) => r.session),
  getSession: (id: string) =>
    req<{ session: SessionItem; messages: MessageItem[]; summary: string }>(
      `/sessions/${id}`,
    ),
  // 删除会话；deleteMemories=true 时一并清理其名下「仅本会话」记忆
  //（全局记忆保留；返回实际清理条数）
  deleteSession: (id: string, deleteMemories = false) =>
    req<{ ok: boolean; deleted_memories: number }>(
      `/sessions/${id}${deleteMemories ? "?delete_memories=true" : ""}`,
      { method: "DELETE" },
    ),
  deleteMessage: (sessionId: string, messageId: string) =>
    req<{ ok: boolean }>(
      `/sessions/${sessionId}/messages/${messageId}`,
      { method: "DELETE" },
    ),
  // 无痕会话开关：开启后本会话不读不写长期记忆
  setSessionMemory: (id: string, memory_disabled: boolean) =>
    req<{ ok: boolean; session: SessionItem }>(`/sessions/${id}/memory`, {
      method: "PATCH",
      body: JSON.stringify({ memory_disabled }),
    }),
  // v0.9.0：会话导出为 Markdown（blob 下载；文件名按 RFC 5987 解析）
  exportSessionMarkdown: async (sessionId: string) => {
    const res = await fetch(
      `${API_BASE}/sessions/${encodeURIComponent(sessionId)}/export`,
      { headers: { ...authHeaders() } });
    if (!res.ok) {
      let msg = `导出失败（HTTP ${res.status}）`;
      try {
        const data = await res.json();
        if (data?.detail) msg = String(data.detail);
      } catch { /* ignore */ }
      throw new Error(msg);
    }
    const blob = await res.blob();
    const disposition = res.headers.get("Content-Disposition") || "";
    let filename = "memora-session.md";
    const star = disposition.match(/filename\*=UTF-8''([^;]+)/);
    if (star) {
      try { filename = decodeURIComponent(star[1]); } catch { /* 保持默认 */ }
    } else {
      const m = disposition.match(/filename="?([^"]+)"?/);
      if (m) filename = m[1];
    }
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    a.click();
    URL.revokeObjectURL(url);
  },

  // v0.9.0：全局消息搜索（跨全部会话原文关键词，最新在前）
  searchMessages: (q: string, limit = 50) =>
    req<{ results: MessageSearchResult[]; count: number }>(
      `/messages/search?q=${encodeURIComponent(q)}&limit=${limit}`,
    ),

  // 记忆
  listMemories: (params: { status?: string; type?: string; q?: string } = {}) => {
    const q = new URLSearchParams();
    if (params.status) q.set("status", params.status);
    if (params.type) q.set("type", params.type);
    if (params.q) q.set("q", params.q);
    const qs = q.toString();
    return req<{ memories: MemoryItem[]; stats: MemoryStats }>(
      `/memories${qs ? `?${qs}` : ""}`,
    );
  },
  confirmMemory: (id: string) =>
    req<{ memory: MemoryItem }>(`/memories/${id}/confirm`, { method: "POST" }),
  patchMemory: (id: string, content: string) =>
    req<{ memory: MemoryItem }>(`/memories/${id}`, {
      method: "PATCH",
      body: JSON.stringify({ content }),
    }),
  // 记忆作用域：global = 所有会话可用；session = 仅来源会话可用
  patchMemoryScope: (id: string, scope: "global" | "session") =>
    req<{ memory: MemoryItem }>(`/memories/${id}`, {
      method: "PATCH",
      body: JSON.stringify({ scope }),
    }),
  disableMemory: (id: string) =>
    req<{ memory: MemoryItem }>(`/memories/${id}/disable`, { method: "POST" }),
  deleteMemory: (id: string) =>
    req<{ ok: boolean }>(`/memories/${id}`, { method: "DELETE" }),
  restoreMemory: (id: string) =>
    req<{ memory: MemoryItem }>(`/memories/${id}/restore`, { method: "POST" }),
  purgeMemory: (id: string) =>
    req<{ ok: boolean }>(`/memories/${id}/purge`, { method: "POST" }),
  resolveConflict: (
    id: string,
    action: "merge" | "overwrite" | "coexist",
    mergedContent = "",
  ) =>
    req<{ memory: MemoryItem }>(`/memories/${id}/resolve-conflict`, {
      method: "POST",
      body: JSON.stringify({ action, merged_content: mergedContent }),
    }),

  // 后台任务死信（v0.6.0）：重试超限的 outbox 任务人工处置
  listDeadJobs: () =>
    req<{ dead_letters: DeadJob[]; count: number }>("/jobs/dead"),
  retryDeadJob: (id: string) =>
    req<{ ok: boolean }>(`/jobs/${id}/retry`, { method: "POST" }),
  discardDeadJob: (id: string) =>
    req<{ ok: boolean }>(`/jobs/${id}`, { method: "DELETE" }),

  // 人格
  getPersona: () => req<PersonaProfile>("/persona"),
  patchPersona: (patch: Record<string, unknown>) =>
    req<{ persona: PersonaProfile["persona"]; version: number; diff: unknown[] }>(
      "/persona",
      { method: "PATCH", body: JSON.stringify({ patch }) },
    ),
  listPersonaVersions: () =>
    req<{ versions: PersonaVersion[] }>("/persona/versions").then(
      (r) => r.versions,
    ),
  rollbackPersona: (versionId: string) =>
    req<{ persona: PersonaProfile["persona"] }>("/persona/rollback", {
      method: "POST",
      body: JSON.stringify({ version_id: versionId }),
    }),
  setPersonaLocks: (fields: string[]) =>
    req<{ locked_fields: string[] }>("/persona/locks", {
      method: "POST",
      body: JSON.stringify({ fields }),
    }),
  approveSuggestion: (id: string) =>
    req<unknown>(`/persona/suggestions/${id}/approve`, { method: "POST" }),
  rejectSuggestion: (id: string) =>
    req<{ ok: boolean }>(`/persona/suggestions/${id}/reject`, {
      method: "POST",
    }),

  // ── 多人格管理（v0.9.0）：目录 / 新建 / 重命名 / 切换 / 删除 ──
  listIdentities: () =>
    req<{ identities: PersonaIdentity[]; active_id: string }>(
      "/persona/identities",
    ),
  createIdentity: (name: string) =>
    req<{ profile: PersonaProfile; identity: ActiveIdentity }>(
      "/persona/identities",
      { method: "POST", body: JSON.stringify({ name }) },
    ),
  renameIdentity: (id: string, name: string) =>
    req<{ ok: boolean }>(`/persona/identities/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify({ name }),
    }),
  activateIdentity: (id: string) =>
    req<{ profile: PersonaProfile; identity: ActiveIdentity }>(
      `/persona/identities/${encodeURIComponent(id)}/activate`,
      { method: "POST" },
    ),
  deleteIdentity: (id: string) =>
    req<{ ok: boolean; active_id: string }>(
      `/persona/identities/${encodeURIComponent(id)}`,
      { method: "DELETE" },
    ),
  // 人格卡导出/导入（v0.15.0）：.memora 文件（JSON 内容），换机/分享用
  exportPersonaCard: async (personaId: string) => {
    const res = await fetch(
      `${API_BASE}/persona/identities/${encodeURIComponent(personaId)}/card`,
      { headers: { ...authHeaders() } });
    if (!res.ok) {
      let msg = `导出失败（HTTP ${res.status}）`;
      try {
        const data = await res.json();
        if (data?.detail) msg = String(data.detail);
      } catch { /* ignore */ }
      throw new Error(msg);
    }
    const blob = await res.blob();
    const disposition = res.headers.get("Content-Disposition") || "";
    let filename = "memora-persona.memora";
    const star = disposition.match(/filename\*=UTF-8''([^;]+)/);
    if (star) {
      try { filename = decodeURIComponent(star[1]); } catch { /* 保持默认 */ }
    } else {
      const m = disposition.match(/filename="?([^"]+)"?/);
      if (m) filename = m[1];
    }
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    a.click();
    URL.revokeObjectURL(url);
  },
  importPersonaCard: (card: unknown) =>
    req<{ identity: PersonaIdentity; active_id: string }>(
      "/persona/identities/import-card",
      { method: "POST", body: JSON.stringify(card) },
    ),

  // 亲密度（只读：LLM 按最近聊天内容自动评估，不可手动修改）
  getIntimacy: () => req<IntimacyState>("/intimacy"),

  // 用户画像（v0.7.0：聚合已确认记忆生成候选 → 用户确认 → 注入）
  getProfile: () => req<UserProfileView>("/profile"),
  generateProfile: () =>
    req<{ ok: boolean; job_id?: string; dedup?: boolean; message?: string }>(
      "/profile/generate",
      { method: "POST" },
    ),
  confirmProfile: () => req<UserProfileView>("/profile/confirm", {
    method: "POST",
  }),
  patchProfile: (p: {
    summary?: string;
    item_edits?: { id: string; text: string }[];
    remove_ids?: string[];
  }) =>
    req<UserProfileView>("/profile", {
      method: "PATCH",
      body: JSON.stringify(p),
    }),
  disableProfile: () =>
    req<{ profile: UserProfileRow }>("/profile/disable", { method: "POST" }),
  deleteProfile: () =>
    req<{ ok: boolean }>("/profile", { method: "DELETE" }),

  // 隐私
  getSettings: () =>
    req<{ settings: PrivacySettings }>("/settings").then((r) => r.settings),
  patchSettings: (settings: Partial<PrivacySettings>) =>
    req<{ settings: PrivacySettings; changed: string[] }>("/settings", {
      method: "PATCH",
      body: JSON.stringify({ settings }),
    }),
  exportData: async () => {
    const res = await fetch(`${API_BASE}/data/export`, {
      method: "POST",
      headers: { ...authHeaders() },
    });
    if (!res.ok) throw new Error("导出失败");
    const blob = await res.blob();
    const disposition = res.headers.get("Content-Disposition") || "";
    const match = disposition.match(/filename="?([^"]+)"?/);
    const filename = match ? match[1] : "memora-export.json";
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    a.click();
    URL.revokeObjectURL(url);
  },
  deleteAllData: (confirm: string) =>
    req<{ ok: boolean; wiped: Record<string, number> }>("/data/delete", {
      method: "POST",
      body: JSON.stringify({ confirm }),
    }),
  // v0.9.0：从备份文件恢复（导出 JSON 原文；按 ID 合并，不覆盖本地）
  importData: (data: unknown) =>
    req<{ ok: boolean; report: ImportReport }>("/data/import", {
      method: "POST",
      body: JSON.stringify(data),
    }),
  // v0.16.0：定时自动备份（本机 backups 目录；手动触发/清单/删除/恢复）
  createBackup: () =>
    req<{ ok: boolean; file: string; size: number; removed: number }>(
      "/data/backup", { method: "POST" }),
  listBackups: () =>
    req<{ backups: BackupItem[] }>("/data/backups"),
  deleteBackup: (name: string) =>
    req<{ ok: boolean }>(`/data/backups/${encodeURIComponent(name)}`, {
      method: "DELETE",
    }),
  restoreBackup: (name: string) =>
    req<{ ok: boolean; report: ImportReport }>(
      `/data/backups/${encodeURIComponent(name)}/restore`, {
        method: "POST",
      }),
  listAudit: (limit = 50) =>
    req<{ events: AuditEvent[]; total: number }>(`/audit?limit=${limit}`),

  // 安全
  getSafetyResources: () => req<SafetyResources>("/safety/resources"),

  // 重要日子（v0.15.0）
  listDates: () =>
    req<{ dates: ImportantDate[] }>("/dates").then((r) => r.dates),
  upcomingDates: (days = 7) =>
    req<{ dates: ImportantDate[] }>(`/dates/upcoming?days=${days}`)
      .then((r) => r.dates),
  createDate: (p: {
    label: string; date: string; recurring?: boolean; note?: string;
  }) =>
    req<{ date: ImportantDate }>("/dates", {
      method: "POST",
      body: JSON.stringify(p),
    }).then((r) => r.date),
  patchDate: (
    id: string,
    p: Partial<{ label: string; date: string; recurring: boolean; note: string }>,
  ) =>
    req<{ date: ImportantDate }>(`/dates/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify(p),
    }).then((r) => r.date),
  deleteDate: (id: string) =>
    req<{ ok: boolean }>(`/dates/${encodeURIComponent(id)}`, {
      method: "DELETE",
    }),

  // 依赖平衡提醒（v0.15.0）：近 7 天统计 + 温和提醒
  getBalanceReport: () => req<BalanceReport>("/companion/balance"),

  // 心情日历（v0.16.0）：用户本人打卡 + 本地活动标注
  getMoodCalendar: (month?: string) =>
    req<MoodCalendar>(`/mood/calendar${month ? `?month=${encodeURIComponent(month)}` : ""}`),
  getMonthlyReport: (month?: string) =>
    req<MonthlyReport>(`/companion/monthly${month ? `?month=${encodeURIComponent(month)}` : ""}`),

  // 那年今日（v0.16.0）：往年今天的同月日记忆（纯本地召回）
  getOnThisDay: () =>
    req<{ month_day: string; memories: MemoryItem[] }>(
      "/memories/on-this-day"),
  setMood: (day: string, mood: MoodKey, note: string) =>
    req<{ entry: { day: string; mood: string; note: string } }>(
      `/mood/${encodeURIComponent(day)}`,
      { method: "PUT", body: JSON.stringify({ mood, note }) },
    ),
  deleteMood: (day: string) =>
    req<{ ok: boolean }>(`/mood/${encodeURIComponent(day)}`, {
      method: "DELETE",
    }),

  // 模型配置
  listProviders: () =>
    req<{ providers: ProviderDef[] }>("/config/providers").then(
      (r) => r.providers,
    ),
  getLLMConfig: () => req<LLMConfig>("/config/llm"),
  saveLLMConfig: (cfg: Omit<LLMConfig, "configured">) =>
    req<{ ok: boolean; configured: boolean }>("/config/llm", {
      method: "POST",
      body: JSON.stringify(cfg),
    }),
  testLLMConfig: (cfg: Omit<LLMConfig, "configured">) =>
    req<{ ok: boolean; message: string }>("/config/llm/test", {
      method: "POST",
      body: JSON.stringify(cfg),
    }),

  // 语义检索（混合检索：Embedding + 本地向量索引）
  getEmbeddingConfig: () => req<EmbeddingConfig>("/config/embedding"),
  saveEmbeddingConfig: (cfg: Omit<EmbeddingConfig, "configured" | "available" |
    "load_error" | "indexed" | "index_model" | "index_dim" | "last_error" |
    "effective_base_url" | "effective_model">) =>
    req<{ ok: boolean; configured: boolean }>("/config/embedding", {
      method: "POST",
      body: JSON.stringify(cfg),
    }),
  testEmbeddingConfig: (cfg: { base_url: string; api_key: string; model: string }) =>
    req<{ ok: boolean; message: string; dim: number }>("/config/embedding/test", {
      method: "POST",
      body: JSON.stringify(cfg),
    }),
  reindexMemories: () =>
    req<{ ok: boolean; job_id: string }>("/memory/reindex", { method: "POST" }),

  // QQ 机器人（QQ 开放平台官方机器人）
  getQQConfig: () => req<QQConfig>("/config/qq"),
  saveQQConfig: (cfg: { app_id: string; app_secret: string; enabled: boolean }) =>
    req<Omit<QQConfig, "app_id" | "app_secret" | "enabled">>("/config/qq", {
      method: "POST",
      body: JSON.stringify(cfg),
    }),
  testQQConfig: (cfg: { app_id: string; app_secret: string }) =>
    req<{ ok: boolean; message: string }>("/config/qq/test", {
      method: "POST",
      body: JSON.stringify(cfg),
    }),

  // 记忆图谱（相似度边 + LLM 关系边）
  getGraph: (limit = 0) =>
    req<MemoryGraph>(`/graph${limit ? `?limit=${limit}` : ""}`),
  rebuildGraphRelations: () =>
    req<{ ok: boolean; job_id: string; queued: number }>(
      "/graph/rebuild-relations",
      { method: "POST" },
    ),

  // 从模型服务拉取可用模型列表（免手输模型名）
  listModels: (p: {
    provider?: string; base_url?: string; api_key?: string;
    kind?: "llm" | "embedding";
  }) =>
    req<{ ok: boolean; models: string[] }>("/config/models", {
      method: "POST",
      body: JSON.stringify(p),
    }),

  // ── 语音朗读（v0.9.0：Windows 系统本地合成，完全离线）──
  listTTSVoices: () =>
    req<{ voices: TTSVoice[]; available: boolean; supported: boolean }>(
      "/tts/voices",
    ),
  speakTTS: (text: string, voice = "") =>
    req<{ ok: boolean; message: string }>("/tts/speak", {
      method: "POST",
      body: JSON.stringify({ text, voice }),
    }),

  // ── 本地语音识别（v0.11.0：sherpa-onnx 全离线；音频只发本机后端）──
  getAsrStatus: () =>
    req<{ available: boolean; enabled: boolean }>("/asr/status"),
  // 原始 WAV 字节上传（非 JSON，不能走 req 助手）
  transcribeAudio: (wav: Blob) =>
    fetch(`${API_BASE}/asr`, {
      method: "POST",
      headers: { "Content-Type": "audio/wav", ...authHeaders() },
      body: wav,
    }).then(async (res) => {
      if (!res.ok) {
        let msg = `语音识别失败（HTTP ${res.status}）`;
        try {
          const d = await res.json();
          if (d?.detail) msg = String(d.detail);
        } catch {
          /* 忽略解析失败 */
        }
        throw new Error(msg);
      }
      return res.json() as Promise<
        { ok: boolean; text?: string; message?: string }>;
    }),
};

// ── 聊天 SSE 流 ──

export interface ChatStreamHandlers {
  onMeta?: (e: ChatMetaEvent) => void;
  onDelta?: (text: string) => void;
  onMemories?: (e: { count: number; items?: ChatMemoryRef[] }) => void;
  onSafety?: (e: { level: string; stage?: string; resources?: SafetyResources }) => void;
  onNotice?: (e: { code?: string; message: string }) => void;
  onReplace?: (e: { text: string }) => void;
  // v0.10.0：图片理解结果（成功带 description；失败带 message）
  onImage?: (e: { description?: string; message?: string }) => void;
  onDone?: (e: ChatDoneEvent) => void;
  onError?: (e: { message: string; trace_id?: string }) => void;
}

export async function streamChat(
  body: {
    session_id?: string; message: string;
    client_context?: Record<string, unknown>;
    // v0.9.0 重新生成：传入要替换的最后一条 AI 消息 ID（message 可为空）
    regenerate?: string;
    // v0.10.0 图片理解：base64 data URL（可选；message 可为空）
    image?: string;
  },
  handlers: ChatStreamHandlers,
  // v0.17.2：可选中止信号。组件卸载 / 切换会话 / 退出语音模式时中止，避免
  // 客户端已离开而后端仍继续消耗 LLM 生成。中止属主动行为：静默退出。
  signal?: AbortSignal,
): Promise<void> {
  let res: Response;
  try {
    res = await fetch(`${API_BASE}/chat/stream`, {
      method: "POST",
      headers: { "Content-Type": "application/json", ...authHeaders() },
      body: JSON.stringify(body),
      signal,
    });
  } catch (e) {
    if (signal?.aborted) return; // 主动中止：静默退出，不上报错误
    throw e;
  }
  if (!res.ok || !res.body) {
    let msg = `请求失败（HTTP ${res.status}）`;
    try {
      const data = await res.json();
      if (data?.detail) msg = String(data.detail);
    } catch {
      /* ignore */
    }
    throw new Error(msg);
  }
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  const dispatch = (event: string, data: Record<string, unknown>) => {
    switch (event) {
      case "meta":
        handlers.onMeta?.(data as unknown as ChatMetaEvent);
        break;
      case "delta":
        handlers.onDelta?.(String(data.text ?? ""));
        break;
      case "memories":
        handlers.onMemories?.(
          data as unknown as { count: number; items?: ChatMemoryRef[] });
        break;
      case "safety":
        handlers.onSafety?.(data as unknown as { level: string; resources?: SafetyResources });
        break;
      case "notice":
        handlers.onNotice?.(data as unknown as { code?: string; message: string });
        break;
      case "replace":
        handlers.onReplace?.(data as unknown as { text: string });
        break;
      case "image":
        handlers.onImage?.(
          data as unknown as { description?: string; message?: string });
        break;
      case "done":
        handlers.onDone?.(data as unknown as ChatDoneEvent);
        break;
      case "error":
        handlers.onError?.(data as unknown as { message: string; trace_id?: string });
        break;
      default:
        break;
    }
  };

  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let idx: number;
      while ((idx = buffer.indexOf("\n\n")) >= 0) {
        const raw = buffer.slice(0, idx);
        buffer = buffer.slice(idx + 2);
        let event = "message";
        let data = "";
        for (const line of raw.split("\n")) {
          if (line.startsWith("event:")) event = line.slice(6).trim();
          else if (line.startsWith("data:")) data += line.slice(5).trim();
        }
        if (!data) continue;
        try {
          dispatch(event, JSON.parse(data));
        } catch {
          /* 忽略半包/坏包 */
        }
      }
    }
  } catch (e) {
    // 连接被主动中止（组件卸载 / 切换会话 / 退出语音模式）：静默退出，
    // 不作为错误上报；其它异常照常抛出。
    if (signal?.aborted) return;
    throw e;
  }
}

export type { PersonaSuggestion };
