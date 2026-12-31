import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api } from "../api";
import type { MemoryItem, MemoryStats, MemoryType, PrivacySettings } from "../types";
import { Badge, EmptyState, SectionTitle, Toggle, formatTime } from "../components";

interface Props {
  settings: PrivacySettings | null;
  onSettingsChange: () => void;
  onMemoryChange: () => void;
  showToast: (kind: "ok" | "err", text: string) => void;
}

const TYPE_LABEL: Record<MemoryType, string> = {
  fact: "事实", preference: "偏好", event: "事件",
  emotion: "情绪", relationship: "关系", boundary: "边界",
};
const TYPE_COLOR: Record<MemoryType, "slate" | "amber" | "rose" | "emerald" | "sky" | "violet"> = {
  fact: "sky", preference: "violet", event: "amber",
  emotion: "rose", relationship: "emerald", boundary: "slate",
};
const STATUS_LABEL: Record<string, string> = {
  candidate: "待确认", confirmed: "已确认", disabled: "已禁用", expired: "已过期",
};

const FILTERS = [
  { key: "all", label: "全部" },
  { key: "candidate", label: "待确认" },
  { key: "confirmed", label: "已确认" },
  { key: "disabled", label: "已禁用" },
  { key: "expired", label: "已过期" },
];

// v0.17.7（⑦ 虚拟列表·增量渲染）：首屏渲染窗口（条）。完整定义见组件内
// listLimit 状态注释。
const LIST_WINDOW = 100;

// 候选有效期倒计时（天）：≤3 天时前端提示「即将过期」（v0.4.1）
function daysUntil(expiresAt?: string): number | null {
  if (!expiresAt) return null;
  const t = new Date(expiresAt).getTime();
  if (Number.isNaN(t)) return null;
  return Math.ceil((t - Date.now()) / 86400000);
}

// 临期优先排序（v0.6.0 候选分层运营）：带有效期的候选按到期时间升序
// （越临近过期越靠前），其余按创建时间倒序沉底
function byExpiring(a: MemoryItem, b: MemoryItem): number {
  const ac = a.status === "candidate" && !!a.expires_at;
  const bc = b.status === "candidate" && !!b.expires_at;
  if (ac && bc) {
    return a.expires_at! < b.expires_at! ? -1
      : a.expires_at! > b.expires_at! ? 1 : 0;
  }
  if (ac) return -1;
  if (bc) return 1;
  return (b.created_at || "").localeCompare(a.created_at || "");
}

// 时间线视图的日期分组头（v0.16.0）：按天分组，标注星期与条数
function DateHeader({ date, count }: { date: string; count: number }) {
  const d = new Date(`${date}T00:00:00`);
  const valid = !Number.isNaN(d.getTime());
  const label = valid
    ? `${d.getFullYear()}年${d.getMonth() + 1}月${d.getDate()}日`
    : date;
  const week = ["日", "一", "二", "三", "四", "五", "六"][d.getDay()];
  return (
    <div className="flex items-center gap-2 pt-2 text-[11px] text-slate-500">
      <span>📅 {label}{valid ? ` · 周${week}` : ""}</span>
      <span className="text-slate-600">{count} 条</span>
      <div className="flex-1 border-t border-slate-800/60" />
    </div>
  );
}

export default function MemoryPage({
  settings, onSettingsChange, onMemoryChange, showToast,
}: Props) {
  const [memories, setMemories] = useState<MemoryItem[]>([]);
  const [stats, setStats] = useState<MemoryStats>({ total: 0, by_status: {} });
  const [filter, setFilter] = useState("all");
  const [typeFilter, setTypeFilter] = useState<string>("");
  const [queryInput, setQueryInput] = useState("");
  const [query, setQuery] = useState("");
  const [editingId, setEditingId] = useState<string>("");
  const [editText, setEditText] = useState("");
  const [loading, setLoading] = useState(true);
  // 候选分层运营（v0.6.0）：临期优先排序 + 批量管理
  const [sortMode, setSortMode] = useState<"recent" | "expiring">("recent");
  // 时间线视图（v0.16.0）：按创建日期分组展示记忆
  const [timeline, setTimeline] = useState(false);
  // 那年今日（v0.16.0）：往年今天的同月日记忆（纯本地召回）
  const [onThisDay, setOnThisDay] = useState<MemoryItem[]>([]);
  const [bulkMode, setBulkMode] = useState(false);
  const [selected, setSelected] = useState<string[]>([]);
  // 冲突裁决对话框（v0.5.0）：当前裁决的记忆 + 合并文本
  const [conflictFor, setConflictFor] = useState<MemoryItem | null>(null);
  const [mergeText, setMergeText] = useState("");
  // v0.17.7（⑦ 虚拟列表·增量渲染）：后端 /memories 默认返回 200 条
  // （上限 1000，前端不主动请求更多）。长列表一次性渲染全部卡片在低配
  // 机器上首屏开销明显。增量渲染：首屏只渲染前 LIST_WINDOW 条，触底
  // 「显示更多」扩大窗口（纯前端 slice、不重拉数据）——初始 DOM 规模
  // 有界，完整访问保留。
  const [listLimit, setListLimit] = useState(LIST_WINDOW);

  // 搜索框防抖：停止输入 300ms 后再发请求
  useEffect(() => {
    const t = setTimeout(() => setQuery(queryInput.trim()), 300);
    return () => clearTimeout(t);
  }, [queryInput]);

  // v0.17.6（F-M3）：列表加载请求序号——快速切换过滤条件时响应乱序到达，
  // 迟到的旧响应会覆盖新结果（与 ChatPage loadSession 同一守卫范式；搜索
  // 有 300ms 防抖略收窄窗口，过滤标签/类型下拉无防抖）
  const loadSeqRef = useRef(0);

  const load = useCallback(async () => {
    const seq = ++loadSeqRef.current;
    setLoading(true);
    try {
      const params: { status?: string; type?: string; q?: string } = {};
      if (filter !== "all") params.status = filter;
      if (typeFilter) params.type = typeFilter;
      if (query) params.q = query;
      const data = await api.listMemories(params);
      if (seq !== loadSeqRef.current) return; // 已有更新的请求：丢弃过期响应
      setMemories(data.memories);
      setStats(data.stats);
    } catch (e) {
      if (seq !== loadSeqRef.current) return;
      showToast("err", (e as Error).message);
    } finally {
      if (seq === loadSeqRef.current) setLoading(false);
    }
  }, [filter, typeFilter, query, showToast]);

  useEffect(() => {
    load();
  }, [load]);

  // 那年今日：挂载时拉取一次；失败静默（装饰性召回，不打扰主列表）
  useEffect(() => {
    api.getOnThisDay()
      .then((r) => setOnThisDay(r.memories))
      .catch(() => {});
  }, []);

  const memoryEnabled = settings?.memory_enabled !== false;

  const toggleMemory = async (v: boolean) => {
    try {
      await api.patchSettings({ memory_enabled: v });
      onSettingsChange();
      showToast("ok", v ? "长期记忆已开启" : "已进入不记忆模式");
    } catch (e) {
      showToast("err", (e as Error).message);
    }
  };

  // v0.17.6（F-L3）：act 防重入——双击任意操作按钮（确认/禁用/删除/编辑
  // 保存等）会并发两次请求（同一条记忆被重复操作，出现误导提示）。进行中
  // 直接忽略；用 ref 而非 state，防同一帧内双击双双通过检查（仿 bulkBusy）
  const actBusyRef = useRef(false);

  const act = async (fn: () => Promise<unknown>, okMsg: string): Promise<boolean> => {
    if (actBusyRef.current) return false;
    actBusyRef.current = true;
    try {
      await fn();
      showToast("ok", okMsg);
      load();
      onMemoryChange();
      return true;
    } catch (e) {
      showToast("err", (e as Error).message);
      return false;
    } finally {
      actBusyRef.current = false;
    }
  };

  // ── 候选分层运营（v0.6.0）：临期排序视图 + 批量确认/删除 ──

  const visible = useMemo(() => {
    let list = memories;
    if (sortMode === "expiring") list = [...list].sort(byExpiring);
    // 时间线视图：按创建时间倒序（列表默认按更新时间，分组需创建序）
    if (timeline) {
      list = [...list].sort((a, b) =>
        (b.created_at || "").localeCompare(a.created_at || ""));
    }
    return list;
  }, [memories, sortMode, timeline]);

  // 时间线视图：每日条数（日期分组头标注用）
  const dayCounts = useMemo(() => {
    const map: Record<string, number> = {};
    for (const m of visible) {
      const d = (m.created_at || "").slice(0, 10);
      map[d] = (map[d] || 0) + 1;
    }
    return map;
  }, [visible]);

  const toggleSelect = (id: string) =>
    setSelected((prev) => prev.includes(id)
      ? prev.filter((x) => x !== id) : [...prev, id]);

  // v0.17.2：批量操作防重入——请求期间禁用按钮，避免同一批 id 重复提交
  // 造成「成功 N 失败 N」的误导提示。
  const [bulkBusy, setBulkBusy] = useState(false);

  const bulkAct = async (action: "confirm" | "delete") => {
    if (!selected.length || bulkBusy) return;
    setBulkBusy(true);
    try {
      const ids = [...selected];
      const results = await Promise.allSettled(ids.map((id) =>
        action === "confirm" ? api.confirmMemory(id) : api.deleteMemory(id)));
      const ok = results.filter((r) => r.status === "fulfilled").length;
      const fail = ids.length - ok;
      const label = action === "confirm" ? "确认" : "删除";
      showToast(fail ? "err" : "ok",
        fail ? `批量${label}：成功 ${ok} 条，失败 ${fail} 条`
          : `已${label} ${ok} 条记忆`);
      setSelected([]);
      setBulkMode(false);
      load();
      onMemoryChange();
    } finally {
      setBulkBusy(false);
    }
  };

  const startEdit = (m: MemoryItem) => {
    setEditingId(m.id);
    setEditText(m.content);
  };

  const saveEdit = (id: string) =>
    act(async () => {
      await api.patchMemory(id, editText.trim());
      setEditingId("");
    }, "记忆已更新");

  // ── 冲突裁决（v0.5.0）：合并 / 覆盖 / 并存 ──

  const openConflict = (m: MemoryItem) => {
    setConflictFor(m);
    setMergeText(m.content);
  };

  // v0.17.6（F-L3）：冲突裁决对话框防重入——双击「合并」曾并发两次请求
  // （同页 bulkBusy 范式；请求期间禁用三个裁决按钮）
  const [conflictBusy, setConflictBusy] = useState(false);

  const resolveConflict = async (
    action: "merge" | "overwrite" | "coexist",
  ) => {
    if (!conflictFor || conflictBusy) return;
    if (action === "merge" && !mergeText.trim()) {
      showToast("err", "请先填写合并后的文本");
      return;
    }
    const target = conflictFor;
    setConflictBusy(true);
    // v0.17.1：仅在裁决成功后才关闭对话框——此前 act 内部吞掉异常、永不
    // reject，导致失败时对话框也关闭、用户填写的合并文本丢失。
    const ok = await act(
      () => api.resolveConflict(target.id, action, mergeText.trim()),
      action === "merge" ? "已合并为一条记忆并生效"
        : action === "overwrite" ? "新记忆已生效，冲突旧记忆已删除"
          : "两条记忆都已保留",
    );
    setConflictBusy(false);
    if (ok) setConflictFor(null);
  };

  return (
    <div className="flex-1 overflow-y-auto">
      <div className="max-w-3xl mx-auto p-5 space-y-4">
        {/* 头部：开关与统计 */}
        <div className="card">
          <SectionTitle
            title="记忆中心"
            desc="AI 从对话中抽取的结构化记忆。每一条都带有来源、置信度和敏感标记，你拥有完全控制权。"
            right={
              <div className="flex items-center gap-2">
                <span className="text-xs text-slate-400">长期记忆</span>
                <Toggle checked={memoryEnabled} onChange={toggleMemory} />
              </div>
            }
          />
          <div className="flex flex-wrap gap-2 text-xs">
            <Badge color="emerald">已确认 {stats.by_status?.confirmed ?? 0}</Badge>
            <Badge color="amber">待确认 {stats.by_status?.candidate ?? 0}</Badge>
            <Badge color="slate">已禁用 {stats.by_status?.disabled ?? 0}</Badge>
            <Badge color="rose">已过期 {stats.by_status?.expired ?? 0}</Badge>
          </div>
          {/* 作用域/来源统计（v0.6.0）：治理视图——多少记忆跨会话生效、
              多少是规则路自动记住的（未删除记忆口径） */}
          <div className="flex flex-wrap items-center gap-2 text-xs mt-2">
            <span className="text-slate-500">作用域</span>
            <Badge color="slate">全局 {stats.by_scope?.global ?? 0}</Badge>
            <Badge color="violet">仅本会话 {stats.by_scope?.session ?? 0}</Badge>
            <span className="text-slate-700">·</span>
            <span className="text-slate-500">来源</span>
            <Badge color="sky">规则 {stats.by_source?.rule ?? 0}</Badge>
            <Badge color="emerald">模型 {stats.by_source?.llm ?? 0}</Badge>
          </div>
          {!memoryEnabled && (
            <div className="mt-3 text-xs text-amber-400/80 bg-amber-950/30 border border-amber-900/50 rounded-lg px-3 py-2">
              不记忆模式已开启：新对话不会抽取记忆，已有记忆也不会参与对话。
            </div>
          )}
        </div>

        {/* 那年今日（v0.16.0）：往年今天的同月日记忆，纯本地召回 */}
        {onThisDay.length > 0 && (
          <div className="card">
            <SectionTitle
              title="📅 那年今日"
              desc="往年今天的这个日子记下的记忆。纯本地召回，不涉及模型。"
            />
            <div className="space-y-1.5">
              {onThisDay.slice(0, 8).map((m) => (
                <div key={m.id} className="flex items-start gap-2 text-sm">
                  <Badge color="sky">
                    {(m.created_at || "").slice(0, 4)}年
                  </Badge>
                  <span className="text-slate-300 leading-relaxed">
                    {m.content}
                  </span>
                </div>
              ))}
              {onThisDay.length > 8 && (
                <div className="text-[11px] text-slate-500">
                  另有 {onThisDay.length - 8} 条…
                </div>
              )}
            </div>
          </div>
        )}

        {/* 过滤器 */}
        <div className="flex flex-wrap items-center gap-2">
          <div className="flex gap-1 bg-slate-900 border border-slate-800 rounded-lg p-1">
            {FILTERS.map((f) => (
              <button
                key={f.key}
                onClick={() => { setFilter(f.key); setSelected([]); }}
                className={`px-3 py-1 rounded-md text-xs cursor-pointer transition-colors ${
                  filter === f.key
                    ? "bg-amber-900/40 text-amber-300"
                    : "text-slate-400 hover:text-slate-200"
                }`}
              >
                {f.label}
              </button>
            ))}
          </div>
          <select
            value={typeFilter}
            onChange={(e) => { setTypeFilter(e.target.value); setSelected([]); }}
            className="input !w-auto !py-1 text-xs"
          >
            <option value="">全部类型</option>
            {Object.entries(TYPE_LABEL).map(([k, v]) => (
              <option key={k} value={k}>{v}</option>
            ))}
          </select>
          <input
            value={queryInput}
            onChange={(e) => { setQueryInput(e.target.value); setSelected([]); }}
            placeholder="🔍 搜索记忆内容或原话…"
            className="input !w-52 !py-1 text-xs"
          />
          <button
            onClick={() => setSortMode((s) => (s === "expiring" ? "recent" : "expiring"))}
            className={`btn-ghost !py-1 text-xs ${sortMode === "expiring" ? "!text-amber-300" : ""}`}
            title="按候选有效期排序：越临近过期越靠前（分层运营）"
          >
            {sortMode === "expiring" ? "⏰ 临期优先" : "临期优先"}
          </button>
          <button
            onClick={() => setTimeline((v) => !v)}
            className={`btn-ghost !py-1 text-xs ${timeline ? "!text-amber-300" : ""}`}
            title="按创建日期分组展示记忆（时间线视图）"
          >
            {timeline ? "🕰️ 时间线" : "时间线"}
          </button>
          <button
            onClick={() => { setBulkMode((v) => !v); setSelected([]); }}
            className={`btn-ghost !py-1 text-xs ${bulkMode ? "!text-amber-300" : ""}`}
            title="批量确认/删除候选记忆"
          >
            {bulkMode ? "退出批量" : "批量管理"}
          </button>
          <button onClick={load} className="btn-ghost !py-1 text-xs ml-auto">
            刷新
          </button>
        </div>

        {/* 记忆卡片列表 */}
        {loading ? (
          <div className="text-center text-sm text-slate-500 py-10">加载中…</div>
        ) : memories.length === 0 ? (
          <EmptyState
            icon="🧠"
            title={
              filter === "candidate" ? "暂无待确认的记忆"
                : filter === "expired" ? "没有已过期的记忆"
                  : "还没有记忆"
            }
            desc={
              filter === "expired"
                ? "14 天未确认的候选、超过有效期的情绪/事件记忆会出现在这里；可恢复候选（重新计 14 天）或彻底删除，不会静默消失。"
                : "聊聊天，AI 会在不打扰你的情况下抽取值得记住的信息；低置信度和敏感内容会先放在「待确认」里等你决定。"
            }
          />
        ) : (
          <div className="space-y-2.5">
            {visible.slice(0, listLimit).map((m, i) => (
              <Fragment key={m.id}>
                {timeline && (i === 0 ||
                  (m.created_at || "").slice(0, 10) !==
                    (visible[i - 1].created_at || "").slice(0, 10)) && (
                  <DateHeader
                    date={(m.created_at || "").slice(0, 10)}
                    count={dayCounts[(m.created_at || "").slice(0, 10)] || 0}
                  />
                )}
              <div className="card !p-3.5">
                <div className="flex items-start gap-2">
                  {bulkMode && (
                    <input
                      type="checkbox"
                      checked={selected.includes(m.id)}
                      onChange={() => toggleSelect(m.id)}
                      className="mt-0.5 accent-amber-500 cursor-pointer shrink-0"
                      aria-label="选择此条记忆"
                    />
                  )}
                  <Badge color={TYPE_COLOR[m.type] || "slate"}>
                    {TYPE_LABEL[m.type] || m.type}
                  </Badge>
                  {m.scope === "session" && (
                    <Badge color="violet">仅本会话</Badge>
                  )}
                  {m.sensitivity === "sensitive" && (
                    <Badge color="rose">敏感</Badge>
                  )}
                  {(m.conflict_with?.length ?? 0) > 0 && (
                    <Badge color="rose">冲突待裁决</Badge>
                  )}
                  {m.status === "confirmed" && m.source === "rule" && (
                    <span title="这条记忆由 AI 按规则自动记住，未经你逐条确认；不想要可直接点「删除」撤销">
                      <Badge color="sky">自动记住</Badge>
                    </span>
                  )}
                  {/* 候选分层（v0.6.0）：临期红标 + 高置信推荐标 */}
                  {m.status === "candidate" && (() => {
                    const d = daysUntil(m.expires_at);
                    return d !== null && d <= 3
                      ? <Badge color="rose">即将过期</Badge> : null;
                  })()}
                  {m.status === "candidate" && (m.confidence ?? 0) >= 0.85
                    && m.sensitivity !== "sensitive"
                    && !(m.conflict_with?.length) && (
                    <span title="高置信候选：AI 较有把握，建议采纳">
                      <Badge color="emerald">建议采纳</Badge>
                    </span>
                  )}
                  {m.status !== "confirmed" && (
                    <Badge color={m.status === "disabled" ? "slate" : "amber"}>
                      {STATUS_LABEL[m.status] || m.status}
                    </Badge>
                  )}
                  <div className="flex-1 min-w-0">
                    {editingId === m.id ? (
                      <div className="space-y-2">
                        <textarea
                          value={editText}
                          onChange={(e) => setEditText(e.target.value)}
                          rows={2}
                          className="input resize-none"
                        />
                        <div className="flex gap-2">
                          <button
                            className="btn-primary !py-1 text-xs"
                            onClick={() => saveEdit(m.id)}
                          >
                            保存
                          </button>
                          <button
                            className="btn-ghost !py-1 text-xs"
                            onClick={() => setEditingId("")}
                          >
                            取消
                          </button>
                        </div>
                      </div>
                    ) : (
                      <div className="text-sm text-slate-200 leading-relaxed">
                        {m.content}
                      </div>
                    )}
                    {m.detail && m.detail !== m.content && (
                      <div className="mt-1.5 text-xs text-slate-500 border-l-2 border-slate-700 pl-2 italic leading-relaxed">
                        原话：{m.detail}
                      </div>
                    )}
                    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 mt-1.5 text-[11px] text-slate-500">
                      <span>置信度 {(m.confidence * 100).toFixed(0)}%</span>
                      <span>{formatTime(m.created_at)}</span>
                      {m.expires_at && <span>有效期至 {m.expires_at.slice(0, 10)}</span>}
                      {m.status === "candidate" && (() => {
                        const d = daysUntil(m.expires_at);
                        if (d === null || d <= 0) return null;
                        return (
                          <span className={d <= 3 ? "text-amber-400" : ""}>
                            ⏰ {d <= 3 ? `${d} 天后过期，请尽快处理` : `${d} 天后过期`}
                          </span>
                        );
                      })()}
                      {m.session_id && (
                        <span>
                          来自{" "}
                          {m.scope === "session" && m.source_title
                            ? `「${m.source_title}」`
                            : `会话 ${m.session_id.slice(0, 6)}…`}
                        </span>
                      )}
                    </div>
                  </div>
                </div>
                {/* 操作区 */}
                <div className="flex gap-2 mt-2.5 pl-1">
                  {m.status === "expired" ? (
                    <>
                      {m.requires_confirmation && (
                        <button
                          className="btn-primary !py-1 text-xs"
                          onClick={() =>
                            act(() => api.restoreMemory(m.id),
                              "已恢复为待确认，有效期重新计 14 天")
                          }
                        >
                          恢复候选
                        </button>
                      )}
                      <button
                        className="btn-danger !py-1 text-xs"
                        onClick={() => {
                          if (window.confirm("彻底删除这条过期记忆？此操作不可恢复。")) {
                            act(() => api.purgeMemory(m.id), "过期记忆已彻底删除");
                          }
                        }}
                      >
                        彻底删除
                      </button>
                    </>
                  ) : (
                    <>
                      {(m.status === "candidate" || m.status === "disabled") && (
                        (m.conflict_with?.length ?? 0) > 0 ? (
                          <button
                            className="btn-primary !py-1 text-xs"
                            onClick={() => openConflict(m)}
                          >
                            裁决冲突
                          </button>
                        ) : (
                          <button
                            className="btn-primary !py-1 text-xs"
                            onClick={() => act(() => api.confirmMemory(m.id), "记忆已确认")}
                          >
                            {m.status === "disabled" ? "恢复使用" : "确认采纳"}
                          </button>
                        )
                      )}
                      {m.status === "confirmed" && (
                        <>
                          {(m.conflict_with?.length ?? 0) > 0 && (
                            <button
                              className="btn-primary !py-1 text-xs"
                              onClick={() => openConflict(m)}
                            >
                              裁决冲突
                            </button>
                          )}
                          <button
                            className="btn-ghost !py-1 text-xs"
                            onClick={() => startEdit(m)}
                          >
                            编辑
                          </button>
                          <button
                            className="btn-ghost !py-1 text-xs"
                            onClick={() =>
                              act(() => api.disableMemory(m.id), "记忆已禁用，不再参与对话")
                            }
                          >
                            禁用
                          </button>
                        </>
                      )}
                      <button
                        className="btn-ghost !py-1 text-xs"
                        title={
                          m.scope === "session"
                            ? "当前仅在来源会话可用，点击恢复为所有会话可用"
                            : "当前所有会话可用，点击改为仅在来源会话使用"
                        }
                        onClick={() =>
                          act(
                            () =>
                              api.patchMemoryScope(
                                m.id,
                                m.scope === "session" ? "global" : "session",
                              ),
                            m.scope === "session"
                              ? "已改为全局记忆：所有会话都可参考"
                              : "已改为仅本会话：只在来源会话使用，不跨会话",
                          )
                        }
                      >
                        {m.scope === "session" ? "改为全局" : "改为仅本会话"}
                      </button>
                      <button
                        className="btn-danger !py-1 text-xs ml-auto"
                        onClick={() => {
                          if (window.confirm("删除这条记忆？此操作不可恢复。")) {
                            act(() => api.deleteMemory(m.id), "记忆已删除");
                          }
                        }}
                      >
                        删除
                      </button>
                    </>
                  )}
                </div>
              </div>
              </Fragment>
            ))}
            {visible.length > listLimit && (
              <button
                className="btn-ghost w-full text-xs"
                onClick={() => setListLimit((n) => n + LIST_WINDOW)}
              >
                显示更多（已显示 {listLimit} / {visible.length} 条）
              </button>
            )}
          </div>
        )}

        <div className="text-[11px] text-slate-600 leading-relaxed px-1 pb-4">
          说明：「待确认」的记忆不会参与对话；只有你确认采纳后，AI 才会在聊天中参考它们。
          敏感内容（健康、财务、身份等）与边界规则始终需要你逐条确认。
          与已有记忆矛盾的新记忆会标为「冲突待裁决」，由你选择 合并/覆盖/并存。
          带「自动记住」标记的是 AI 按规则自动记下的，未经你逐条确认，可随时删除撤销。
          分层运营：「临期优先」排序把快到期的候选排在最前，「批量管理」可勾选后
          批量确认或删除；「建议采纳」表示 AI 较有把握的高置信候选。
          14 天未确认的候选会自动转入「已过期」——在「已过期」视图可恢复（重新计 14 天）
          或彻底删除，不会静默消失。
          作用域：「全局」记忆在所有会话中都可被参考；「仅本会话」记忆只在抽取它的会话里使用，
          不会出现在其他会话（含 QQ 群聊/私聊）中。
          时间线视图按创建日期分组回看记忆；「那年今日」展示往年今天的这个日子记下的
          记忆（纯本地召回，不涉及模型）。
        </div>
      </div>

      {/* 批量管理浮动栏（v0.6.0 候选分层运营） */}
      {bulkMode && selected.length > 0 && (
        <div className="fixed bottom-4 left-1/2 -translate-x-1/2 z-40 card !py-2 !px-4 flex items-center gap-2 shadow-2xl">
          <span className="text-xs text-slate-300">已选 {selected.length} 条</span>
          <button
            className="btn-primary !py-1 text-xs"
            disabled={bulkBusy}
            onClick={() => bulkAct("confirm")}
          >
            批量确认
          </button>
          <button
            className="btn-danger !py-1 text-xs"
            disabled={bulkBusy}
            onClick={() => bulkAct("delete")}
          >
            批量删除
          </button>
          <button
            className="btn-ghost !py-1 text-xs"
            onClick={() => { setBulkMode(false); setSelected([]); }}
          >
            取消
          </button>
        </div>
      )}

      {/* 冲突裁决对话框（v0.5.0） */}
      {conflictFor && (
        <div
          className="fixed inset-0 z-50 bg-black/60 flex items-center justify-center p-4"
          onClick={() => setConflictFor(null)}
        >
          <div
            className="card max-w-lg w-full !p-5 space-y-3 max-h-[85vh] overflow-y-auto"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="text-sm font-medium text-slate-200">
              ⚠️ 记忆冲突裁决
            </div>
            <div className="text-xs text-slate-400 leading-relaxed">
              AI 抽到的新记忆与已有记忆相互矛盾，请选择处理方式：
            </div>
            <div>
              <div className="text-xs text-slate-500 mb-1">新记忆（待裁决）</div>
              <div className="text-sm text-slate-200 bg-slate-900 border border-slate-800 rounded-lg px-3 py-2 leading-relaxed">
                {conflictFor.content}
              </div>
            </div>
            {(conflictFor.conflicts ?? []).map((c) => (
              <div key={c.id}>
                <div className="text-xs text-slate-500 mb-1">
                  冲突的已有记忆（{TYPE_LABEL[c.type] || c.type}）
                </div>
                <div className="text-sm text-slate-300 bg-slate-900/60 border border-slate-800 rounded-lg px-3 py-2 leading-relaxed">
                  {c.content}
                </div>
              </div>
            ))}
            <div>
              <div className="text-xs text-slate-500 mb-1">
                合并文本（选「合并」时生效，可手动编辑）
              </div>
              <textarea
                value={mergeText}
                onChange={(e) => setMergeText(e.target.value)}
                rows={2}
                className="input resize-none"
              />
            </div>
            <div className="flex flex-wrap gap-2 justify-end pt-1">
              <button
                className="btn-ghost !py-1 text-xs"
                onClick={() => setConflictFor(null)}
              >
                取消
              </button>
              <button
                className="btn-ghost !py-1 text-xs"
                title="两条记忆都保留，AI 自行斟酌"
                disabled={conflictBusy}
                onClick={() => resolveConflict("coexist")}
              >
                并存
              </button>
              <button
                className="btn-ghost !py-1 text-xs"
                title="新记忆生效，冲突的旧记忆删除"
                disabled={conflictBusy}
                onClick={() => resolveConflict("overwrite")}
              >
                覆盖
              </button>
              <button
                className="btn-primary !py-1 text-xs"
                title="按上面的合并文本生效一条新记忆，冲突的旧记忆删除"
                disabled={conflictBusy}
                onClick={() => resolveConflict("merge")}
              >
                合并
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
