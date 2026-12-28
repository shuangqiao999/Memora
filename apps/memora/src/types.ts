// ── Memora 前端类型定义（与后端 /api/v1 对齐）──

export interface SessionItem {
  id: string;
  title: string;
  created_at: string;
  updated_at: string;
  emotion?: string;
  message_count?: number;
  // 无痕会话：本会话不读不写长期记忆
  memory_disabled?: boolean;
  // 「仅本会话」记忆条数（删除会话确认框提示用）
  scoped_memory_count?: number;
}

export interface MessageItem {
  id: number;
  message_id: string;
  session_id: string;
  role: "user" | "assistant" | "system";
  content: string;
  sensitivity?: string;
  status?: string;
  created_at: string;
}

export type MemoryType =
  | "fact" | "preference" | "event" | "emotion" | "relationship" | "boundary";
export type MemoryStatus = "candidate" | "confirmed" | "disabled" | "deleted" | "expired";
// 记忆作用域：global = 所有会话可用；session = 仅来源会话可用
export type MemoryScope = "global" | "session";

export interface MemoryItem {
  id: string;
  session_id?: string;
  type: MemoryType;
  content: string;
  detail?: string;
  source_message_ids?: string[];
  confidence: number;
  sensitivity: "normal" | "sensitive";
  status: MemoryStatus;
  requires_confirmation: boolean;
  locked: boolean;
  scope?: MemoryScope;
  // 仅本会话记忆：来源会话标题（列表接口附带；会话已删除时为空）
  source_title?: string;
  created_at: string;
  updated_at: string;
  expires_at?: string;
  // 抽取来源（v0.5.0）：rule = 规则路 / llm = 模型路 / 空 = 历史数据
  source?: string;
  // 冲突记忆 ID 列表（v0.5.0）：非空时待用户裁决 合并/覆盖/并存
  conflict_with?: string[];
  // 冲突记忆详情（列表接口附带，裁决对话框并排展示用）
  conflicts?: { id: string; content: string; type: MemoryType; status: string }[];
}

export interface Persona {
  persona_id?: string;
  user_id?: string;
  version: number;
  status?: string;
  updated_at?: string;
  stable_traits: {
    ai_name: string;
    address_style?: string;
    tone: string;
    humor_level: number;
    directness: number;
    empathy_style: string;
  };
  user_preferences: {
    preferred_name: string;
    disliked_topics: string[];
    preferred_response_length: string;
    advice_preference: string;
  };
  memory_summary: {
    key_facts: string[];
    recent_events: string[];
    active_concerns: string[];
  };
  boundaries: {
    forbidden_topics: string[];
    no_memory_topics: string[];
    crisis_policy: string;
  };
  safety: {
    minor_flag: boolean;
    vulnerability_flag: boolean;
    dependency_risk: string;
  };
  style_rules: {
    do: string[];
    dont: string[];
    fallback_phrases?: string[];
  };
}

export interface PersonaProfile {
  user_id?: string;
  persona: Persona;
  version: number;
  locked_fields: string[];
  pending: PersonaSuggestion[];
  // v0.9.0 多人格：当前激活人格的目录信息（/persona 附带）
  identity?: ActiveIdentity;
}

// ── 多人格（v0.9.0）：目录条目 / 激活信息 ──
export interface PersonaIdentity {
  persona_id: string;
  name: string;
  is_active: boolean;
  pending_count: number;
}

export interface ActiveIdentity {
  id: string;
  name: string;
  pending_count: number;
}

export interface PersonaSuggestion {
  id: string;
  field: string;
  value: unknown;
  reason: string;
  impact: "low" | "medium" | "high";
  created_at: string;
  status?: string;
}

export interface PersonaVersion {
  id: string;
  version: number;
  reason: string;
  operator: string;
  created_at: string;
  diff: Array<{ path: string; old: unknown; new: unknown }>;
  source_refs?: string[];
}

export interface PrivacySettings {
  memory_enabled: boolean;
  retention_days: number;
  no_memory_topics: string[];
  onboarding_done: boolean;
  extraction_llm: boolean;
  memory_auto_confirm: boolean;
  persona_llm_suggest: boolean;
  graph_llm_edges: boolean;
  safety_llm_check: boolean;
  // v0.9.0：主动关心（按间隔生成主动关怀消息）与语音朗读音色
  proactive_enabled: boolean;
  proactive_interval_hours: number;
  // v0.15.0：主动关心指定投递会话 ID（空 = 自动取最近聊天会话）
  proactive_target: string;
  // v0.15.0：静默时段（期间主动关心与托盘通知顺延到时段结束）
  quiet_hours_enabled: boolean;
  quiet_hours_start: string;
  quiet_hours_end: string;
  // v0.15.0：依赖平衡提醒（深夜/依赖信号达阈值时聊天页顶部温和提醒；可关）
  balance_reminder_enabled: boolean;
  tts_voice: string;
  // v0.10.0：图片理解（图片转文字描述后进入对话；桌面与 QQ 共用）
  vision_enabled: boolean;
  // v0.11.0：本地语音识别（sherpa-onnx 全离线；麦克风听写与 QQ 语音兜底）
  asr_enabled: boolean;
  // v0.16.0：定时自动备份（定期整体导出 JSON 到本机 backups 目录；默认关）
  auto_backup_enabled: boolean;
  auto_backup_interval_hours: number;
  auto_backup_keep: number;
  // v0.17.0：桌面宠物（桌面壳悬浮小动物窗口；默认关，仅桌面版生效）
  pet_enabled: boolean;
  // v0.17.0：全局快捷键耳语（Ctrl+Alt+M 速记小窗；默认开，仅桌面版生效）
  whisper_enabled: boolean;
}

// 本机备份文件（v0.16.0 定时自动备份）
export interface BackupItem {
  name: string;        // 备份文件名（memora-backup-YYYYMMDD-HHMMSS.json）
  size: number;        // 字节
  created_at: string;  // 生成时间（ISO）
}

// 依赖平衡提醒（v0.15.0）：近 7 天统计 + 温和提醒（纯本地规则，零模型消耗）
export interface BalanceReminder {
  key: string;   // late_night（深夜关怀）| dependency（依赖关怀）
  text: string;
}

export interface BalanceReport {
  enabled: boolean;
  stats: {
    user_messages: number;
    late_night_messages: number;
    days_with_messages: number;
    dependency_flags: number;
    window_days: number;
  };
  reminders: BalanceReminder[];
}

// 心情日历（v0.16.0）：用户本人打卡 + 本地活动标注；AI 不推断心情
export type MoodKey = "great" | "good" | "ok" | "low" | "hard";

export interface MoodDay {
  day: string;              // YYYY-MM-DD
  mood: string;             // 打卡心情键；"" = 未打卡
  note: string;             // 打卡备注（可空）
  messages: number;         // 当天用户消息数（本地统计）
  late_night: number;       // 当天深夜（0–6 点）用户消息数
  important_days: string[]; // 当天发生的重要日子名称
  future: boolean;          // 未来日期（禁用打卡）
}

export interface MoodCalendar {
  month: string;            // YYYY-MM
  today: string;            // YYYY-MM-DD
  days: MoodDay[];
  summary: {
    checked: number;        // 本月打卡天数
    messages: number;       // 本月用户消息总数
    top_mood: string;       // 本月最常见心情键；"" = 无打卡
  };
}

// 陪伴月报（v0.16.0）：某月本地聚合小结（纯本地统计，零模型消耗）
export interface MonthlyReport {
  month: string;            // YYYY-MM
  chats: {
    messages: number;       // 用户消息总数
    late_night: number;     // 深夜（0–6 点）消息数
    active_days: number;    // 有聊天的天数
    new_sessions: number;   // 新建会话数
  };
  mood: {
    checked: number;              // 打卡天数
    distribution: Record<string, number>;  // 五档键 → 次数
  };
  memories: { total: number; confirmed: number };  // 新增记忆（排除软删除）
  intimacy: {
    evaluations: number;
    first_score: number | null;
    last_score: number | null;
    delta: number | null;
  };
  important_days: Array<{ day: string; labels: string[] }>;
  tokens: { calls: number; total_tokens: number };  // 本地计量元数据
}

export interface AuditEvent {
  id: number;
  event_type: string;
  label: string;
  actor: string;
  object_type: string;
  object_id: string;
  detail: Record<string, unknown>;
  trace_id: string;
  created_at: string;
}

export interface ProviderDef {
  slug: string;
  name: string;
  base_url: string;
  note: string;
  is_local: boolean;
  needs_key: boolean;
}

// 备用模型（v0.16.0 模型降级链）：主模型失败时按序切换
export interface FallbackModel {
  base_url: string;  // 留空 = 复用主模型服务地址
  api_key: string;   // 留空 = 复用主模型 Key
  model: string;     // 备用模型名称（必填）
}

export interface LLMConfig {
  provider: string;
  base_url: string;
  api_key: string;
  model: string;
  fallbacks: FallbackModel[];
  configured: boolean;
}

export interface EmbeddingConfig {
  base_url: string;
  api_key: string;
  model: string;
  dim: number;
  // 生效端点（base_url 留空时复用聊天模型端点）
  effective_base_url: string;
  effective_model: string;
  // 运行状态
  configured: boolean;
  available: boolean;
  load_error: string;
  indexed: number;
  index_model: string;
  index_dim: number;
  last_error: string;
}

export interface QQConfig {
  app_id: string;
  app_secret: string;
  enabled: boolean;
  configured: boolean;
  // 运行状态（后台线程）
  running: boolean;
  last_error: string;
  started_at: string;
}

export interface CrisisResource {
  name: string;
  number: string;
  note: string;
}

export interface SafetyResources {
  emergency: string[];
  hotlines: CrisisResource[];
  disclaimer?: string;
}

// 重要日子（v0.15.0）：生日/纪念日/一次性日子，主动关心临近时自然带上
export interface ImportantDate {
  id: string;
  label: string;
  date: string;          // YYYY-MM-DD（每年重复时年份仅作基准）
  recurring: number;     // 1 = 每年按月日提醒；0 = 一次性
  note: string;
  created_at: string;
  updated_at: string;
  // upcoming 端点附带的计算字段
  next_date?: string;    // 下次发生日 YYYY-MM-DD
  days_until?: number;   // 距今天数（0 = 今天）
}

export interface MemoryStats {
  total: number;
  by_status: Record<string, number>;
  // 作用域/来源分布（v0.6.0，未删除记忆口径）：global/session 与 rule/llm/legacy
  by_scope?: Record<string, number>;
  by_source?: Record<string, number>;
}

// 聊天轮引用的记忆（v0.6.0 检索解释面板）：reason 附召回路径说明
export interface ChatMemoryRef {
  id: string;
  type: string;
  content: string;
  reason?: {
    path?: "literal" | "semantic" | "both";
    literal_rank?: number | null;
    semantic_rank?: number | null;
    rrf?: number | null;
  };
}

// ── 记忆图谱（参照 openakita：节点=记忆卡片，边=相似度/LLM 关系双轨）──
export interface GraphNode {
  id: string;
  label: string;
  content: string;
  type: MemoryType;
  confidence: number;
  sensitive: boolean;
  created_at: string;
  degree: number;
  size: number;
}

export interface GraphLink {
  source: string;
  target: string;
  weight: number;
  kind: "similarity" | "relation";
  label?: string;
}

export interface GraphMeta {
  node_count: number;
  link_count: number;
  similarity_links: number;
  relation_links: number;
  embedded: number;
  threshold: number;
  max_nodes: number;
  min_distance: number | null;
  llm_edges_enabled: boolean;
  memory_enabled?: boolean;
  note?: string;
}

export interface MemoryGraph {
  nodes: GraphNode[];
  links: GraphLink[];
  meta: GraphMeta;
}

export interface Stats {
  sessions: number;
  memories: MemoryStats;
  audit_count: number;
  jobs_pending: number;
  jobs_dead: number;
  llm_configured: boolean;
  settings: PrivacySettings;
}

// Token 用量统计（v0.14.0）：每次模型调用一行的聚合视图
export interface TokenUsageTotals {
  calls: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  reasoning_tokens: number;
}

export interface TokenUsageScene extends TokenUsageTotals {
  scene: string;
}

export interface TokenUsageDay extends TokenUsageTotals {
  date: string;
}

export interface TokenUsageRow extends TokenUsageTotals {
  id: number;
  scene: string;
  model: string;
  created_at: string;
}

export interface TokenUsage {
  totals: TokenUsageTotals;
  scenes: TokenUsageScene[];
  daily: TokenUsageDay[];
  recent: TokenUsageRow[];
}

// 后台任务死信（v0.6.0）：重试超限挂起的 outbox 任务
export interface DeadJob {
  id: string;
  kind: string;
  status: string;
  error: string;
  attempts: number;
  created_at: string;
  updated_at: string;
  payload?: Record<string, unknown>;
}

// 自动亲密度（LLM 按最近聊天内容评估，-100~+100；只读，不可手动修改）
export interface IntimacyState {
  score: number | null;   // null = 尚未评估
  level: string;          // 关系状态文字（与分数一一对应）
  reason: string;         // 评估理由（一句话）
  updated_at: string | null;
  eval_count: number;     // 累计评估次数
}

// ── 用户画像（v0.7.0：聚合已确认记忆生成候选，用户确认后注入）──

export type ProfileCategory =
  | "communication_preference" | "frequent_topic" | "relationship_pace"
  | "boundary" | "dislike";
export type ProfileStatus =
  | "off" | "insufficient" | "pending" | "active" | "stale";

// 画像分项的来源记忆快照（GET /profile 附带，来源追溯用）
export interface ProfileSourceRef {
  id: string;
  content: string;
  status: string; // confirmed / disabled / deleted / expired …
}

export interface ProfileItem {
  id: string;
  profile_id: string;
  category: ProfileCategory;
  text: string;
  source_memory_ids: string[];
  confidence: number;
  status: "candidate" | "active" | "rejected";
  created_at: string;
  updated_at: string;
  sources?: ProfileSourceRef[];
}

export interface UserProfileRow {
  id: string;
  status: ProfileStatus;
  summary: string;          // 生效版摘要
  pending_summary: string;  // 候选区摘要（active 在场时重新生成只写这里）
  version: number;
  auto_enabled: boolean;
  edited_by_user: boolean;
  generated_at: string;
  confirmed_at: string;
  stale_at: string;
  disabled_at: string;
  updated_at: string;
}

export interface UserProfileView {
  profile: UserProfileRow | null;
  items: ProfileItem[];
  source_count: number;      // 当前可参与生成的全局已确认非敏感记忆数
  min_sources: number;
  can_generate: boolean;
  block_reason: string;      // memory_off / minor / insufficient / ""
}

// SSE 事件负载
export interface ChatMetaEvent {
  session_id: string;
  trace_id: string;
  new_session: boolean;
  memory_disabled?: boolean;
  // v0.9.0：本轮为「重新生成」（替换最后一条回复）
  regenerated?: boolean;
}

// ── v0.9.0 新功能负载 ──

// 全局消息搜索结果（跨会话原文检索）
export interface MessageSearchResult {
  message_id: string;
  session_id: string;
  session_title: string;
  role: string;
  content: string;
  created_at: string;
}

// 系统本地语音包（Windows System.Speech，离线）
export interface TTSVoice {
  name: string;
  culture: string;
  gender: string;
}

// 备份导入报告（/data/import）
export interface ImportReport {
  settings: number;
  sessions: { imported: number; skipped: number };
  messages: { imported: number; skipped: number };
  memories: { imported: number; skipped: number };
  intimacy_evals: number;
  important_dates: number;
  mood_entries: number;
  persona: string;
  user_profile: string;
  audit_events: string;
}
export interface ChatDoneEvent {
  session_id: string;
  trace_id: string;
  message_id?: string;
  safety_level?: string;
  memory_count?: number;
  llm_configured?: boolean;
  template_mode?: boolean;
  failed?: boolean;
  replaced?: boolean;
}
