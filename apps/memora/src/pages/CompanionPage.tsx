// ── 陪伴页（v0.16.0）：心情日历 ──
// 用户本人每日打卡心情（纯本机、备注加密存储），系统只附本地活动
// 标注（聊天条数 / 深夜 🌙 / 重要日子 🎂）。AI 不推断心情、不代记、
// 不评判——这里是你自己的记录本。
import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api";
import type {
  MoodCalendar, MoodDay, MoodKey, MonthlyReport,
} from "../types";
import { SectionTitle } from "../components";

const MOOD_ORDER: MoodKey[] = ["great", "good", "ok", "low", "hard"];
const MOOD_META: Record<MoodKey, { emoji: string; label: string }> = {
  great: { emoji: "😄", label: "很好" },
  good: { emoji: "🙂", label: "不错" },
  ok: { emoji: "😐", label: "一般" },
  low: { emoji: "😔", label: "低落" },
  hard: { emoji: "😢", label: "很难" },
};

const WEEKDAYS = ["一", "二", "三", "四", "五", "六", "日"];

function curMonthKey(): string {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
}

function monthLabel(month: string): string {
  const [y, m] = month.split("-");
  return `${y}年${Number(m)}月`;
}

function StatTile({ label, value, sub }: {
  label: string; value: string; sub?: string;
}) {
  return (
    <div className="bg-slate-900/80 border border-slate-800 rounded-lg p-3">
      <div className="text-[11px] text-slate-500">{label}</div>
      <div className="text-lg font-bold text-slate-200 mt-0.5">{value}</div>
      {sub && <div className="text-[11px] text-slate-500 mt-0.5">{sub}</div>}
    </div>
  );
}

// 周一起始的首日空位数（JS getDay：0=周日）
function leadBlanks(month: string): number {
  const [y, m] = month.split("-").map(Number);
  return (new Date(y, m - 1, 1).getDay() + 6) % 7;
}

export default function CompanionPage({ showToast }: {
  showToast: (kind: "ok" | "err", text: string) => void;
}) {
  const [month, setMonth] = useState(curMonthKey);
  const [cal, setCal] = useState<MoodCalendar | null>(null);
  const [monthly, setMonthly] = useState<MonthlyReport | null>(null);
  const [selected, setSelected] = useState("");
  const [moodDraft, setMoodDraft] = useState<MoodKey | "">("");
  const [noteDraft, setNoteDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [confirmDel, setConfirmDel] = useState(false);

  const selectDay = (d: MoodDay) => {
    if (d.future) return;
    setSelected(d.day);
    setMoodDraft((d.mood as MoodKey) || "");
    setNoteDraft(d.note || "");
    setConfirmDel(false);
  };

  // v0.17.5：月份切换请求守卫——快速连切月份时两个请求的响应可能乱序
  // 到达，迟到的旧响应会覆盖新月份日历（头部显示 1 月、日历却是 12 月，
  // 打卡还会写进错误月份）。序号守卫：只允许最新一次请求写状态
  // （与 ChatPage.loadSession 同一机制）。
  const loadSeqRef = useRef(0);
  // 异步回调（保存/删除后的重载）里读最新月份——避免用渲染闭包里的
  // 陈旧月份回写，盖掉用户刚切换到的新月份
  const monthRef = useRef(month);
  monthRef.current = month;

  const load = useCallback(async (m: string, keepDay?: string) => {
    const seq = ++loadSeqRef.current;
    try {
      const [r, rep] = await Promise.all([
        api.getMoodCalendar(m),
        api.getMonthlyReport(m),
      ]);
      if (seq !== loadSeqRef.current) return; // 已有更新的月份切换：丢弃过期响应
      setCal(r);
      setMonthly(rep);
      // v0.17.2：保存/删除后若指定 keepDay，优先保留当前选中的日子（用新
      // 日历数据回填），避免选择被重置回今天、草稿被今日数据覆盖导致误改。
      const keep = keepDay
        ? r.days.find((d) => d.day === keepDay && !d.future)
        : undefined;
      if (keep) {
        selectDay(keep);
      } else {
        // 自动选中今天（仅当查看的月份包含今天）
        const today = r.days.find((d) => d.day === r.today);
        if (today) selectDay(today);
        else { setSelected(""); setMoodDraft(""); setNoteDraft(""); }
      }
    } catch (e) {
      if (seq !== loadSeqRef.current) return;
      showToast("err", (e as Error).message);
    }
  }, [showToast]);

  useEffect(() => { load(month); }, [month, load]);

  const shiftMonth = (delta: number) => {
    const [y, m] = month.split("-").map(Number);
    const d = new Date(y, m - 1 + delta, 1);
    setMonth(`${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`);
  };

  const save = async () => {
    if (!selected || !moodDraft || busy) return;
    setBusy(true);
    try {
      await api.setMood(selected, moodDraft, noteDraft.trim());
      showToast("ok", `已记录 ${Number(selected.slice(5, 7))}月${Number(selected.slice(8, 10))}日 的心情：${MOOD_META[moodDraft].label}`);
      // v0.17.2：保存后保留当前选中的日子（而非跳回今天），避免草稿被今日
      // 数据覆盖、连锁误改今日打卡。
      // v0.17.5：读最新月份——保存期间用户可能已切月，陈旧月份会盖掉新视图
      await load(monthRef.current, selected);
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const removeEntry = async () => {
    if (!selected || busy) return;
    if (!confirmDel) { setConfirmDel(true); return; }  // 两步确认防误删
    setBusy(true);
    try {
      await api.deleteMood(selected);
      showToast("ok", "已删除该日的心情打卡");
      setSelected(""); setMoodDraft(""); setNoteDraft("");
      // v0.17.5：读最新月份（同 save 的理由）
      await load(monthRef.current);
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const selectedDay = cal?.days.find((d) => d.day === selected) || null;
  const canNext = month < curMonthKey();  // 不能翻到未来月份

  return (
    <div className="flex-1 overflow-y-auto">
      <div className="max-w-3xl mx-auto p-5 space-y-4">
        {/* ── 心情日历 ── */}
        <div className="card">
          <SectionTitle
            title="心情日历"
            desc="点选任意一天，记录当天心情（可选写几句话）。数据仅存本机，备注加密保存。"
          />
          {!cal ? (
            <div className="py-10 text-center text-sm text-slate-500">
              加载心情日历…
            </div>
          ) : (
            <>
              {/* 月份导航 + 本月小结 */}
              <div className="flex items-center justify-between mb-3">
                <button className="btn-ghost !py-1 text-sm"
                  onClick={() => shiftMonth(-1)}>‹ 上月</button>
                <div className="text-center">
                  <div className="text-sm font-medium text-slate-200">
                    {monthLabel(cal.month)}
                  </div>
                  <div className="text-[11px] text-slate-500 mt-0.5">
                    已打卡 {cal.summary.checked} 天 · 聊天{" "}
                    {cal.summary.messages} 条
                    {cal.summary.top_mood && (
                      <> · 最常见「{MOOD_META[cal.summary.top_mood as MoodKey]?.label || cal.summary.top_mood}」</>
                    )}
                  </div>
                </div>
                <button className="btn-ghost !py-1 text-sm"
                  disabled={!canNext}
                  onClick={() => shiftMonth(1)}>下月 ›</button>
              </div>

              {/* 星期表头 + 日格 */}
              <div className="grid grid-cols-7 gap-1">
                {WEEKDAYS.map((w) => (
                  <div key={w}
                    className="text-center text-[11px] text-slate-500 py-1">
                    {w}
                  </div>
                ))}
                {Array.from({ length: leadBlanks(cal.month) }, (_, i) => (
                  <div key={`lead-${i}`} />
                ))}
                {cal.days.map((d) => {
                  const meta = d.mood
                    ? MOOD_META[d.mood as MoodKey] : undefined;
                  const isToday = d.day === cal.today;
                  const isSel = d.day === selected;
                  return (
                    <button
                      key={d.day}
                      disabled={d.future}
                      onClick={() => selectDay(d)}
                      title={d.future ? undefined
                        : (d.important_days.length
                          ? `重要日子：${d.important_days.join("、")}`
                          : undefined)}
                      className={`h-16 rounded-lg border flex flex-col items-center justify-center gap-0.5 transition-colors ${
                        isSel
                          ? "border-amber-500 bg-amber-950/30"
                          : isToday
                            ? "border-amber-700/60 bg-slate-900/60"
                            : d.future
                              ? "border-slate-800/50 bg-slate-950/30 opacity-40 cursor-default"
                              : "border-slate-800 bg-slate-950/50 hover:border-slate-600"
                      }`}
                    >
                      <span className={`text-[10px] leading-none ${
                        isToday ? "text-amber-400" : "text-slate-500"}`}>
                        {Number(d.day.slice(8, 10))}
                      </span>
                      {meta && (
                        <span className="text-base leading-none">
                          {meta.emoji}
                        </span>
                      )}
                      <span className="flex items-center gap-0.5 text-[9px] leading-none text-slate-500">
                        {d.messages > 0 && <span>{d.messages}条</span>}
                        {d.late_night > 0 && <span title="深夜聊过">🌙</span>}
                        {d.important_days.length > 0 && <span>🎂</span>}
                      </span>
                    </button>
                  );
                })}
              </div>

              {/* 图例 */}
              <div className="flex flex-wrap items-center gap-x-4 gap-y-1 mt-3 text-[11px] text-slate-500">
                <span>😄 很好 · 🙂 不错 · 😐 一般 · 😔 低落 · 😢 很难</span>
                <span>数字 = 当天聊天条数</span>
                <span>🌙 = 深夜聊过</span>
                <span>🎂 = 重要日子</span>
              </div>
            </>
          )}
        </div>

        {/* ── 打卡编辑（选中某日后出现）── */}
        {selectedDay && !selectedDay.future && (
          <div className="card">
            <SectionTitle
              title={`${Number(selectedDay.day.slice(5, 7))}月${Number(selectedDay.day.slice(8, 10))}日 的心情${selectedDay.day === cal?.today ? "（今天）" : ""}`}
              desc="心情由你自己选择，Memora 不推断、不评判。"
            />
            <div className="flex flex-wrap gap-2">
              {MOOD_ORDER.map((k) => (
                <button
                  key={k}
                  onClick={() => setMoodDraft(k)}
                  className={`px-3 py-2 rounded-lg border text-sm transition-colors ${
                    moodDraft === k
                      ? "border-amber-500 bg-amber-950/30 text-amber-200"
                      : "border-slate-800 bg-slate-950/50 text-slate-300 hover:border-slate-600"
                  }`}
                >
                  {MOOD_META[k].emoji} {MOOD_META[k].label}
                </button>
              ))}
            </div>
            <textarea
              className="input mt-3 w-full"
              rows={2}
              maxLength={500}
              placeholder="可选：写几句话记下这一天（仅存本机，加密保存）"
              value={noteDraft}
              onChange={(e) => setNoteDraft(e.target.value)}
            />
            <div className="flex items-center gap-2 mt-3">
              <button className="btn-primary !py-1.5 text-sm"
                disabled={!moodDraft || busy} onClick={save}>
                {busy ? "保存中…" : "保存打卡"}
              </button>
              {selectedDay.mood && (
                <button
                  className={`btn-ghost !py-1.5 text-sm ${
                    confirmDel ? "!text-rose-300 !border-rose-800" : ""}`}
                  disabled={busy}
                  onClick={removeEntry}
                >
                  {confirmDel ? "确认删除？" : "删除打卡"}
                </button>
              )}
              {selectedDay.messages > 0 && (
                <span className="text-[11px] text-slate-500 ml-auto">
                  当天聊天 {selectedDay.messages} 条
                  {selectedDay.late_night > 0
                    && `（深夜 ${selectedDay.late_night} 条）`}
                </span>
              )}
            </div>
          </div>
        )}

        {/* ── 陪伴月报（v0.16.0）：本地聚合小结，与日历共用月份 ── */}
        {monthly && (
          <div className="card">
            <SectionTitle
              title={`${monthLabel(monthly.month)} 陪伴小结`}
              desc="纯本地聚合统计，零模型消耗，不含聊天内容。"
            />
            <div className="grid grid-cols-2 md:grid-cols-4 gap-2">
              <StatTile
                label="聊天消息"
                value={String(monthly.chats.messages)}
                sub={monthly.chats.late_night > 0
                  ? `其中深夜 ${monthly.chats.late_night}` : undefined}
              />
              <StatTile label="活跃天数"
                value={`${monthly.chats.active_days} 天`} />
              <StatTile label="新建会话"
                value={String(monthly.chats.new_sessions)} />
              <StatTile label="新增记忆"
                value={String(monthly.memories.total)}
                sub={`已确认 ${monthly.memories.confirmed}`} />
            </div>
            <div className="mt-3 space-y-1.5 text-sm text-slate-300">
              <div>
                📝 心情打卡 {monthly.mood.checked} 天
                {monthly.mood.checked > 0 && (
                  <span className="ml-2 text-slate-400">
                    {MOOD_ORDER
                      .filter((k) => (monthly.mood.distribution[k] || 0) > 0)
                      .map((k) =>
                        `${MOOD_META[k].emoji}×${monthly.mood.distribution[k]}`)
                      .join(" ")}
                  </span>
                )}
              </div>
              <div>
                💗 亲密度{" "}
                {monthly.intimacy.evaluations > 0
                  && monthly.intimacy.first_score !== null
                  ? `${monthly.intimacy.first_score} → ${monthly.intimacy.last_score}（${(monthly.intimacy.delta ?? 0) >= 0 ? "+" : ""}${monthly.intimacy.delta ?? 0}）`
                  : "本月无评估"}
              </div>
              {monthly.important_days.length > 0 && (
                <div>
                  🎂 重要日子{" "}
                  {monthly.important_days.map((d) =>
                    `${Number(d.day.slice(5, 7))}月${Number(d.day.slice(8, 10))}日 ${d.labels.join("、")}`,
                  ).join(" · ")}
                </div>
              )}
              {monthly.tokens.calls > 0 && (
                <div className="text-[12px] text-slate-500">
                  ⚡ 模型消耗 {monthly.tokens.calls} 次 ·{" "}
                  {monthly.tokens.total_tokens.toLocaleString("zh-CN")}{" "}
                  tokens（本地计量）
                </div>
              )}
            </div>
          </div>
        )}

        <div className="text-[11px] text-slate-600 leading-relaxed px-1">
          心情数据仅存储在本机（打卡备注加密保存），随「删除全部数据」
          一并清空；活动标注为本地统计，不含聊天内容。
        </div>
      </div>
    </div>
  );
}