// ── 共享 UI 组件 ──
import React from "react";

export function Toggle({
  checked,
  onChange,
  disabled = false,
}: {
  checked: boolean;
  onChange: (v: boolean) => void;
  disabled?: boolean;
}) {
  return (
    <button
      type="button"
      disabled={disabled}
      onClick={() => onChange(!checked)}
      aria-pressed={checked}
      className={`relative w-10 h-5.5 rounded-full transition-colors shrink-0 ${
        checked ? "bg-amber-600" : "bg-slate-700"
      } ${disabled ? "opacity-50 cursor-not-allowed" : "cursor-pointer"}`}
      style={{ height: 22 }}
    >
      <span
        className={`absolute top-[3px] w-4 h-4 rounded-full bg-white transition-all ${
          checked ? "left-[21px]" : "left-[3px]"
        }`}
      />
    </button>
  );
}

export function SectionTitle({
  title,
  desc,
  right,
}: {
  title: string;
  desc?: string;
  right?: React.ReactNode;
}) {
  return (
    <div className="flex items-start justify-between gap-3 mb-3">
      <div>
        <h3 className="text-sm font-semibold text-slate-100">{title}</h3>
        {desc && <p className="text-xs text-slate-500 mt-0.5">{desc}</p>}
      </div>
      {right}
    </div>
  );
}

export function Badge({
  children,
  color = "slate",
}: {
  children: React.ReactNode;
  color?: "slate" | "amber" | "rose" | "emerald" | "sky" | "violet";
}) {
  const colors: Record<string, string> = {
    slate: "bg-slate-800 text-slate-300",
    amber: "bg-amber-900/50 text-amber-300",
    rose: "bg-rose-900/50 text-rose-300",
    emerald: "bg-emerald-900/50 text-emerald-300",
    sky: "bg-sky-900/50 text-sky-300",
    violet: "bg-violet-900/50 text-violet-300",
  };
  return <span className={`tag ${colors[color]}`}>{children}</span>;
}

export function EmptyState({
  icon,
  title,
  desc,
}: {
  icon: string;
  title: string;
  desc?: string;
}) {
  return (
    <div className="flex flex-col items-center justify-center py-16 text-center">
      <div className="text-4xl mb-3 opacity-60">{icon}</div>
      <div className="text-sm text-slate-300 font-medium">{title}</div>
      {desc && <div className="text-xs text-slate-500 mt-1.5 max-w-xs">{desc}</div>}
    </div>
  );
}

export function formatTime(iso: string): string {
  if (!iso) return "";
  const d = new Date(iso);
  // v0.17.6（F-L8）：非法时间串不会让 new Date() 抛异常，而是返回 Invalid
  // Date——getHours() 等为 NaN，此前界面会显示「NaN:NaN」（try/catch 拦不住
  // 这种不抛错的失败）。显式检测，非法时原样返回原文兜底
  if (Number.isNaN(d.getTime())) return iso;
  const now = new Date();
  const sameDay = d.toDateString() === now.toDateString();
  const time = `${String(d.getHours()).padStart(2, "0")}:${String(
    d.getMinutes(),
  ).padStart(2, "0")}`;
  if (sameDay) return time;
  return `${d.getMonth() + 1}/${d.getDate()} ${time}`;
}
