// ── 用户画像块（v0.7.0：人格页；聚合已确认记忆 → 候选 → 用户确认 → 注入）──
import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api";
import type { ProfileItem, UserProfileView } from "../types";
import { Badge, SectionTitle, formatTime } from "../components";

const CATEGORY_ORDER: { key: string; name: string }[] = [
  { key: "communication_preference", name: "沟通偏好" },
  { key: "frequent_topic", name: "常聊话题" },
  { key: "relationship_pace", name: "关系节奏" },
  { key: "boundary", name: "明确边界" },
  { key: "dislike", name: "不喜欢的方式" },
];

const STATUS_META: Record<string, { label: string; color: "slate" | "amber" | "emerald" | "rose" | "sky" }> = {
  off: { label: "未开启", color: "slate" },
  insufficient: { label: "记忆不足", color: "slate" },
  pending: { label: "待确认", color: "amber" },
  active: { label: "生效中", color: "emerald" },
  stale: { label: "已失效", color: "rose" },
};

const SOURCE_STATUS: Record<string, { label: string; color: "slate" | "amber" | "rose" | "emerald" }> = {
  confirmed: { label: "生效中", color: "emerald" },
  candidate: { label: "待确认", color: "amber" },
  disabled: { label: "已禁用", color: "amber" },
  expired: { label: "已过期", color: "slate" },
  deleted: { label: "已删除", color: "rose" },
};

const BLOCK_REASON: Record<string, string> = {
  memory_off: "当前处于不记忆模式，不能生成用户画像。",
  minor: "检测到可能未成年，不支持生成用户画像。",
  insufficient: "记忆不足：需要至少一定数量的已确认非敏感全局记忆。",
};

export default function UserProfileCard({
  showToast,
}: {
  showToast: (kind: "ok" | "err", text: string) => void;
}) {
  const [view, setView] = useState<UserProfileView | null>(null);
  const [busy, setBusy] = useState(false);
  const [expanded, setExpanded] = useState("");
  const [editing, setEditing] = useState(false);
  const [draftSummary, setDraftSummary] = useState("");
  const [draftItems, setDraftItems] = useState<Record<string, string>>({});
  const [removeIds, setRemoveIds] = useState<string[]>([]);
  const pollRef = useRef<number | null>(null);

  const load = useCallback(async () => {
    try {
      setView(await api.getProfile());
    } catch {
      /* 画像块加载失败不打扰人格页主体 */
    }
  }, []);

  useEffect(() => {
    load();
    return () => {
      if (pollRef.current) window.clearInterval(pollRef.current);
    };
  }, [load]);

  const profile = view?.profile || null;
  const candidates = (view?.items || []).filter((i) => i.status === "candidate");
  const activeItems = (view?.items || []).filter((i) => i.status === "active");
  const hasCandidates = candidates.length > 0 || profile?.status === "pending";
  // 候选区摘要：active 在场时新摘要在 pending_summary；纯 pending 时在 summary
  const candidateSummary = profile
    ? profile.pending_summary || (profile.status === "pending" ? profile.summary : "")
    : "";
  const status = profile?.status || "off";

  // 生成后轮询结果（worker 异步执行；最长约 20 秒）
  const pollGenerate = (prevGeneratedAt: string) => {
    let tries = 0;
    pollRef.current = window.setInterval(async () => {
      tries += 1;
      try {
        const v = await api.getProfile();
        setView(v);
        const gotCandidates = (v.items || []).some((i) => i.status === "candidate");
        const regenerated =
          v.profile?.generated_at && v.profile.generated_at !== prevGeneratedAt;
        if (gotCandidates || (regenerated && tries >= 2) || tries >= 10) {
          if (pollRef.current) {
            window.clearInterval(pollRef.current);
            pollRef.current = null;
          }
          setBusy(false);
          if (!gotCandidates) {
            showToast("err", "生成未产出有效候选：请检查记忆数量与模型配置后重试。");
          }
        }
      } catch {
        /* 轮询失败静默重试 */
      }
    }, 2000);
  };

  const doGenerate = async () => {
    setBusy(true);
    const prev = profile?.generated_at || "";
    try {
      const r = await api.generateProfile();
      showToast("ok", r.message || "画像生成任务已入队");
      if (r.dedup) {
        setBusy(false);
        return;
      }
      pollGenerate(prev);
    } catch (e) {
      setBusy(false);
      showToast("err", (e as Error).message);
    }
  };

  const doConfirm = async () => {
    setBusy(true);
    try {
      await api.confirmProfile();
      showToast("ok", "画像已确认生效，将注入后续回复");
      setEditing(false);
      await load();
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const doDisable = async () => {
    if (!window.confirm("关闭后将停止把画像注入回复（数据保留，可重新生成）。确定关闭吗？")) {
      return;
    }
    setBusy(true);
    try {
      await api.disableProfile();
      showToast("ok", "用户画像已关闭");
      await load();
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const doDelete = async () => {
    if (!window.confirm("将永久删除画像、分项与版本历史，不可恢复。确定删除吗？")) {
      return;
    }
    setBusy(true);
    try {
      await api.deleteProfile();
      showToast("ok", "用户画像已删除");
      setEditing(false);
      await load();
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const startEdit = () => {
    setDraftSummary(hasCandidates ? candidateSummary : profile?.summary || "");
    const items = hasCandidates ? candidates : activeItems;
    setDraftItems(Object.fromEntries(items.map((i) => [i.id, i.text])));
    setRemoveIds([]);
    setEditing(true);
  };

  const saveEdit = async () => {
    // v0.17.6（F-L7）：保存编辑防重入——双击会重复提交 patchProfile
    // （同卡其余操作均有 busy 守卫，唯编辑保存遗漏）
    if (busy) return;
    setBusy(true);
    const item_edits = Object.entries(draftItems)
      .filter(([, text]) => (text || "").trim())
      .map(([id, text]) => ({ id, text: text.trim() }));
    try {
      await api.patchProfile({
        summary: draftSummary.trim(),
        item_edits,
        remove_ids: removeIds,
      });
      showToast("ok", "画像已编辑");
      setEditing(false);
      await load();
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const toggleRemove = (id: string) => {
    setRemoveIds((prev) =>
      prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id],
    );
  };

  const meta = STATUS_META[status] || STATUS_META.off;
  const editItems = hasCandidates ? candidates : activeItems;

  return (
    <div className="card !border-violet-900/40 bg-gradient-to-br from-violet-950/20 to-slate-950/40">
      <SectionTitle
        title="用户画像"
        desc="从你已确认的记忆中聚合生成，经你确认后才会注入回复，只用于校准沟通方式。"
        right={
          <div className="flex items-center gap-2 shrink-0">
            <Badge color={meta.color}>{meta.label}</Badge>
            {profile && profile.status === "active" && (
              <span className="text-[11px] text-slate-500">
                v{profile.version}
                {profile.edited_by_user ? " · 你编辑过" : ""}
              </span>
            )}
          </div>
        }
      />

      {/* 失效横幅：来源记忆变化 */}
      {status === "stale" && (
        <div className="mb-3 px-3 py-2 rounded-lg bg-rose-950/30 border border-rose-900/40 text-xs text-rose-300">
          来源记忆已发生变化（删除/禁用/改作用域/过期），画像已失效并停止注入。
          建议重新生成并确认。
        </div>
      )}

      {/* 未生成 / 记忆不足 / 关闭 */}
      {!hasCandidates && (activeItems.length === 0) && (
        <div className="space-y-2">
          <div className="text-xs text-slate-500">
            {status === "off" && profile
              ? "画像已关闭。可重新生成，或彻底删除画像数据。"
              : status === "insufficient"
                ? BLOCK_REASON.insufficient
                : "还没有生成过用户画像。"}
            {view && (
              <span className="text-slate-600">
                {" "}当前可聚合记忆：{view.source_count}/{view.min_sources} 条
              </span>
            )}
          </div>
          {view && view.block_reason && view.block_reason !== "insufficient" && (
            <div className="text-xs text-amber-400/80">
              {BLOCK_REASON[view.block_reason] || view.block_reason}
            </div>
          )}
          <div className="flex gap-2">
            <button
              className="btn-primary !py-1.5 text-xs"
              disabled={busy || !view?.can_generate}
              onClick={doGenerate}
              title={view && !view.can_generate ? BLOCK_REASON[view.block_reason] || "" : ""}
            >
              {busy ? "生成中…" : "生成画像"}
            </button>
            {profile && (
              <button className="btn-danger !py-1.5 text-xs"
                disabled={busy} onClick={doDelete}>
                删除画像
              </button>
            )}
          </div>
        </div>
      )}

      {/* 候选区（待确认，不注入） */}
      {hasCandidates && (
        <div className="mb-3 p-3 rounded-lg bg-amber-950/20 border border-amber-900/40 space-y-2">
          <div className="flex items-center justify-between gap-2">
            <div className="text-xs text-amber-400 font-medium">
              候选画像（待确认，不会注入回复）
            </div>
            <div className="flex gap-1.5">
              <button className="btn-ghost !py-1 text-xs" onClick={() => (editing ? setEditing(false) : startEdit())}>
                {editing ? "取消编辑" : "编辑"}
              </button>
              <button className="btn-ghost !py-1 text-xs" disabled={busy} onClick={doGenerate}>
                重新生成
              </button>
              <button className="btn-primary !py-1 text-xs" disabled={busy} onClick={doConfirm}>
                确认生效
              </button>
            </div>
          </div>
          {editing ? (
            <EditForm
              summary={draftSummary}
              onSummary={setDraftSummary}
              items={editItems}
              draftItems={draftItems}
              onItemText={(id, t) => setDraftItems({ ...draftItems, [id]: t })}
              removeIds={removeIds}
              onToggleRemove={toggleRemove}
              onSave={saveEdit}
            />
          ) : (
            <>
              {candidateSummary && (
                <div className="text-xs text-slate-300">{candidateSummary}</div>
              )}
              <ItemGroups
                items={candidates}
                expanded={expanded}
                onToggle={(id) => setExpanded(expanded === id ? "" : id)}
              />
            </>
          )}
        </div>
      )}

      {/* 生效区 */}
      {activeItems.length > 0 && (
        <div className="space-y-2">
          <div className="flex items-center justify-between gap-2">
            <div className="text-xs text-slate-400">
              生效画像
              {profile?.confirmed_at && (
                <span className="text-slate-600">
                  {" "}· 确认于 {formatTime(profile.confirmed_at)}
                </span>
              )}
            </div>
            <div className="flex gap-1.5">
              {!hasCandidates && (
                <button className="btn-ghost !py-1 text-xs" onClick={() => (editing ? setEditing(false) : startEdit())}>
                  {editing ? "取消编辑" : "编辑"}
                </button>
              )}
              <button className="btn-ghost !py-1 text-xs" disabled={busy} onClick={doGenerate}>
                重新生成
              </button>
              <button className="btn-ghost !py-1 text-xs"
                disabled={busy} onClick={doDisable}>
                关闭
              </button>
              <button className="btn-danger !py-1 text-xs"
                disabled={busy} onClick={doDelete}>
                删除
              </button>
            </div>
          </div>
          {editing && !hasCandidates ? (
            <EditForm
              summary={draftSummary}
              onSummary={setDraftSummary}
              items={editItems}
              draftItems={draftItems}
              onItemText={(id, t) => setDraftItems({ ...draftItems, [id]: t })}
              removeIds={removeIds}
              onToggleRemove={toggleRemove}
              onSave={saveEdit}
            />
          ) : (
            <>
              {profile?.summary && !hasCandidates && (
                <div className="text-xs text-slate-400">{profile.summary}</div>
              )}
              <ItemGroups
                items={activeItems}
                expanded={expanded}
                onToggle={(id) => setExpanded(expanded === id ? "" : id)}
              />
            </>
          )}
        </div>
      )}

      {/* 底部说明 */}
      <div className="mt-3 text-[11px] text-slate-600 leading-relaxed">
        画像只聚合「全局 + 已确认 + 非敏感」记忆，不做心理诊断与人格标签推断；
        每条都可在下方展开追溯来源记忆。来源记忆被删除或禁用后画像自动失效。
        无痕会话与不记忆模式下不读取画像；危机场景模板优先；你的当前消息永远优先于画像。
      </div>
    </div>
  );
}

function ItemGroups({
  items,
  expanded,
  onToggle,
}: {
  items: ProfileItem[];
  expanded: string;
  onToggle: (id: string) => void;
}) {
  return (
    <div className="space-y-2">
      {CATEGORY_ORDER.map(({ key, name }) => {
        const group = items.filter((i) => i.category === key);
        if (group.length === 0) return null;
        return (
          <div key={key}>
            <div className="text-[11px] text-slate-500 mb-1">{name}</div>
            <div className="space-y-1">
              {group.map((item) => (
                <div
                  key={item.id}
                  className="rounded-lg border border-slate-800 bg-slate-950/50 px-2.5 py-1.5"
                >
                  <div className="flex items-start gap-2">
                    <span className="text-xs text-slate-200 flex-1 break-all">
                      {item.text}
                    </span>
                    {item.source_memory_ids.length > 0 && (
                      <button
                        className="text-[10px] text-violet-400/80 hover:text-violet-300 cursor-pointer shrink-0 px-1"
                        onClick={() => onToggle(item.id)}
                      >
                        {expanded === item.id ? "收起来源" : `来源(${item.source_memory_ids.length})`}
                      </button>
                    )}
                  </div>
                  {expanded === item.id && (
                    <div className="mt-1.5 space-y-1 pl-2 border-l border-slate-800">
                      {(item.sources || []).map((s) => {
                        const sm = SOURCE_STATUS[s.status] || SOURCE_STATUS.deleted;
                        return (
                          <div key={s.id} className="flex items-start gap-1.5 text-[11px]">
                            <Badge color={sm.color}>{sm.label}</Badge>
                            <span className="text-slate-500 break-all">
                              {s.content || "（记忆已不存在）"}
                            </span>
                          </div>
                        );
                      })}
                      {(item.sources || []).length === 0 && (
                        <div className="text-[11px] text-slate-600">来源记忆已不存在</div>
                      )}
                    </div>
                  )}
                </div>
              ))}
            </div>
          </div>
        );
      })}
    </div>
  );
}

function EditForm({
  summary,
  onSummary,
  items,
  draftItems,
  onItemText,
  removeIds,
  onToggleRemove,
  onSave,
}: {
  summary: string;
  onSummary: (v: string) => void;
  items: ProfileItem[];
  draftItems: Record<string, string>;
  onItemText: (id: string, text: string) => void;
  removeIds: string[];
  onToggleRemove: (id: string) => void;
  onSave: () => void;
}) {
  return (
    <div className="space-y-2">
      <div>
        <label className="label">画像摘要（≤120 字）</label>
        <input
          className="input"
          value={summary}
          maxLength={120}
          onChange={(e) => onSummary(e.target.value)}
        />
      </div>
      {items.map((item) => {
        const removed = removeIds.includes(item.id);
        return (
          <div key={item.id} className={`flex items-center gap-2 ${removed ? "opacity-40" : ""}`}>
            <input
              className="input flex-1"
              value={draftItems[item.id] ?? item.text}
              maxLength={60}
              disabled={removed}
              onChange={(e) => onItemText(item.id, e.target.value)}
            />
            <button
              className={`text-xs cursor-pointer px-2 ${removed ? "text-emerald-400" : "text-rose-400"}`}
              onClick={() => onToggleRemove(item.id)}
              title={removed ? "恢复该条" : "删除该条"}
            >
              {removed ? "恢复" : "删除"}
            </button>
          </div>
        );
      })}
      <div className="flex justify-end">
        <button className="btn-primary !py-1 text-xs" onClick={onSave}>
          保存编辑
        </button>
      </div>
    </div>
  );
}
