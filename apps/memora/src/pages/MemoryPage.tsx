import { useCallback, useEffect, useState } from "react";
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
];

export default function MemoryPage({
  settings, onSettingsChange, onMemoryChange, showToast,
}: Props) {
  const [memories, setMemories] = useState<MemoryItem[]>([]);
  const [stats, setStats] = useState<MemoryStats>({ total: 0, by_status: {} });
  const [filter, setFilter] = useState("all");
  const [typeFilter, setTypeFilter] = useState<string>("");
  const [editingId, setEditingId] = useState<string>("");
  const [editText, setEditText] = useState("");
  const [loading, setLoading] = useState(true);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const params: { status?: string; type?: string } = {};
      if (filter !== "all") params.status = filter;
      if (typeFilter) params.type = typeFilter;
      const data = await api.listMemories(params);
      setMemories(data.memories);
      setStats(data.stats);
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setLoading(false);
    }
  }, [filter, typeFilter, showToast]);

  useEffect(() => {
    load();
  }, [load]);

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

  const act = async (fn: () => Promise<unknown>, okMsg: string) => {
    try {
      await fn();
      showToast("ok", okMsg);
      load();
      onMemoryChange();
    } catch (e) {
      showToast("err", (e as Error).message);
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
          {!memoryEnabled && (
            <div className="mt-3 text-xs text-amber-400/80 bg-amber-950/30 border border-amber-900/50 rounded-lg px-3 py-2">
              不记忆模式已开启：新对话不会抽取记忆，已有记忆也不会参与对话。
            </div>
          )}
        </div>

        {/* 过滤器 */}
        <div className="flex flex-wrap items-center gap-2">
          <div className="flex gap-1 bg-slate-900 border border-slate-800 rounded-lg p-1">
            {FILTERS.map((f) => (
              <button
                key={f.key}
                onClick={() => setFilter(f.key)}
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
            onChange={(e) => setTypeFilter(e.target.value)}
            className="input !w-auto !py-1 text-xs"
          >
            <option value="">全部类型</option>
            {Object.entries(TYPE_LABEL).map(([k, v]) => (
              <option key={k} value={k}>{v}</option>
            ))}
          </select>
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
            title={filter === "candidate" ? "暂无待确认的记忆" : "还没有记忆"}
            desc="聊聊天，AI 会在不打扰你的情况下抽取值得记住的信息；低置信度和敏感内容会先放在「待确认」里等你决定。"
          />
        ) : (
          <div className="space-y-2.5">
            {memories.map((m) => (
              <div key={m.id} className="card !p-3.5">
                <div className="flex items-start gap-2">
                  <Badge color={TYPE_COLOR[m.type] || "slate"}>
                    {TYPE_LABEL[m.type] || m.type}
                  </Badge>
                  {m.sensitivity === "sensitive" && (
                    <Badge color="rose">敏感</Badge>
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
                    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 mt-1.5 text-[11px] text-slate-500">
                      <span>置信度 {(m.confidence * 100).toFixed(0)}%</span>
                      <span>{formatTime(m.created_at)}</span>
                      {m.expires_at && <span>有效期至 {m.expires_at.slice(0, 10)}</span>}
                      {m.session_id && <span>来自会话 {m.session_id.slice(0, 6)}…</span>}
                    </div>
                  </div>
                </div>
                {/* 操作区 */}
                <div className="flex gap-2 mt-2.5 pl-1">
                  {(m.status === "candidate" || m.status === "disabled") && (
                    <button
                      className="btn-primary !py-1 text-xs"
                      onClick={() => act(() => api.confirmMemory(m.id), "记忆已确认")}
                    >
                      {m.status === "disabled" ? "恢复使用" : "确认采纳"}
                    </button>
                  )}
                  {m.status === "confirmed" && (
                    <>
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
                    className="btn-danger !py-1 text-xs ml-auto"
                    onClick={() => {
                      if (window.confirm("删除这条记忆？此操作不可恢复。")) {
                        act(() => api.deleteMemory(m.id), "记忆已删除");
                      }
                    }}
                  >
                    删除
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}

        <div className="text-[11px] text-slate-600 leading-relaxed px-1 pb-4">
          说明：「待确认」的记忆不会参与对话；只有你确认采纳后，AI 才会在聊天中参考它们。
          敏感内容（健康、财务、身份等）默认需要你逐条确认。
        </div>
      </div>
    </div>
  );
}
