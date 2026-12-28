// ── Token 用量统计页（v0.14.0）──
// 记录每次模型调用的真实消耗（输入/输出/思考），覆盖全部场景：
// 聊天、记忆抽取、画像、图谱、图片理解、向量化等。
// 图表为手写 div 堆叠条/柱状图，零图表库依赖（与 StrategyForge 同轻量路线）。
import { useCallback, useEffect, useState } from "react";
import { api } from "../api";
import type { TokenUsage } from "../types";
import { EmptyState, SectionTitle, formatTime } from "../components";

const SCENE_LABELS: Record<string, string> = {
  chat: "聊天对话",
  memory: "记忆抽取",
  profile: "画像生成",
  graph: "图谱关系",
  vision: "图片理解",
  summary: "会话摘要",
  safety: "内容安检",
  persona: "人格提议",
  intimacy: "亲密度评估",
  proactive: "主动关心",
  test: "连通性测试",
  embed_search: "检索向量化",
  embed_index: "记忆索引",
  embed_backfill: "批量回填",
  unknown: "其他",
};

const sceneLabel = (key: string): string => SCENE_LABELS[key] ?? key;

// 数字简写：<1万 原样，≥1万 显 K，≥100万 显 M
function fmt(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 10_000) return `${(n / 1_000).toFixed(1)}K`;
  return n.toLocaleString("zh-CN");
}

function SummaryCard({ label, value, accent, border }: {
  label: string; value: string; accent: string; border: string;
}) {
  return (
    <div className={`bg-slate-900/80 border border-slate-800 rounded-lg p-3 border-l-[3px] ${border}`}>
      <div className="text-[11px] text-slate-500">{label}</div>
      <div className={`text-lg font-bold mt-0.5 ${accent}`}>{value}</div>
    </div>
  );
}

function Legend() {
  return (
    <div className="flex items-center gap-4 mt-3 text-[11px] text-slate-500">
      <span className="flex items-center gap-1.5">
        <span className="w-2.5 h-2.5 rounded-sm bg-sky-500 inline-block" />输入
      </span>
      <span className="flex items-center gap-1.5">
        <span className="w-2.5 h-2.5 rounded-sm bg-emerald-500 inline-block" />输出
      </span>
      <span className="flex items-center gap-1.5">
        <span className="w-2.5 h-2.5 rounded-sm bg-violet-500 inline-block" />思考（输出的子集）
      </span>
    </div>
  );
}

export default function TokensPage({
  showToast,
}: {
  showToast: (kind: "ok" | "err", text: string) => void;
}) {
  const [data, setData] = useState<TokenUsage | null>(null);
  const [loading, setLoading] = useState(true);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      setData(await api.tokenUsage());
    } catch (e) {
      showToast("err", `用量统计加载失败：${(e as Error).message}`);
    } finally {
      setLoading(false);
    }
  }, [showToast]);

  useEffect(() => {
    load();
  }, [load]);

  const t = data?.totals;
  const scenes = data?.scenes ?? [];
  const daily = data?.daily ?? [];
  const recent = data?.recent ?? [];
  const maxScene = Math.max(1, ...scenes.map((s) => s.total_tokens));
  const maxDay = Math.max(1, ...daily.map((d) => d.total_tokens));
  const hasData = !!t && t.calls > 0;
  const dayStep = daily.length <= 10 ? 1 : daily.length <= 20 ? 2 : 5;

  return (
    <div className="flex-1 overflow-y-auto">
      <div className="max-w-3xl mx-auto p-5 space-y-4">
        {/* ── 总览 ── */}
        <div className="card">
          <SectionTitle
            title="Token 用量"
            desc="记录每次模型调用的真实消耗（输入 / 输出 / 思考），覆盖全部场景。调用次数必记；tokens 以模型服务上报为准，未上报的场景（如部分本地嵌入服务）记 0。"
            right={
              <button className="btn-ghost" onClick={load} disabled={loading}>
                {loading ? "加载中…" : "刷新"}
              </button>
            }
          />
          {!hasData ? (
            <EmptyState
              icon="📊"
              title="暂无用量统计"
              desc="发起一次对话或触发记忆抽取后，消耗会实时出现在这里。"
            />
          ) : (
            <div className="grid grid-cols-2 md:grid-cols-5 gap-3">
              <SummaryCard label="总 Tokens" value={fmt(t.total_tokens)}
                accent="text-amber-300" border="border-l-amber-500" />
              <SummaryCard label="输入" value={fmt(t.prompt_tokens)}
                accent="text-sky-300" border="border-l-sky-500" />
              <SummaryCard label="输出" value={fmt(t.completion_tokens)}
                accent="text-emerald-300" border="border-l-emerald-500" />
              <SummaryCard label="其中思考" value={fmt(t.reasoning_tokens)}
                accent="text-violet-300" border="border-l-violet-500" />
              <SummaryCard label="调用次数" value={t.calls.toLocaleString("zh-CN")}
                accent="text-slate-200" border="border-l-slate-500" />
            </div>
          )}
        </div>

        {/* ── 按场景分布 ── */}
        {hasData && (
          <div className="card">
            <SectionTitle
              title="按场景"
              desc="条长按消耗比例；色段展示输入/输出构成。"
            />
            <div className="space-y-2.5">
              {scenes.map((s) => {
                const out = Math.max(0, s.completion_tokens - s.reasoning_tokens);
                const width = Math.max(1.5, (s.total_tokens / maxScene) * 100);
                const pct = (v: number) =>
                  s.total_tokens > 0 ? (v / s.total_tokens) * 100 : 0;
                return (
                  <div key={s.scene} className="flex items-center gap-3">
                    <div
                      className="w-24 shrink-0 text-xs text-slate-400 truncate"
                      title={sceneLabel(s.scene)}
                    >
                      {sceneLabel(s.scene)}
                    </div>
                    <div className="flex-1 min-w-0">
                      <div
                        className="h-3 rounded-sm bg-slate-800/40 overflow-hidden"
                        title={`输入 ${s.prompt_tokens} · 输出 ${s.completion_tokens}（思考 ${s.reasoning_tokens}）· 合计 ${s.total_tokens} · ${s.calls} 次`}
                      >
                        <div className="h-full flex" style={{ width: `${width}%` }}>
                          <div className="bg-sky-500" style={{ width: `${pct(s.prompt_tokens)}%` }} />
                          <div className="bg-emerald-500" style={{ width: `${pct(out)}%` }} />
                          <div className="bg-violet-500" style={{ width: `${pct(s.reasoning_tokens)}%` }} />
                        </div>
                      </div>
                    </div>
                    <div className="w-28 shrink-0 text-right whitespace-nowrap">
                      <span className="text-xs font-medium text-slate-200">
                        {fmt(s.total_tokens)}
                      </span>
                      <span className="text-[10px] text-slate-500 ml-1">
                        {s.calls} 次
                      </span>
                    </div>
                  </div>
                );
              })}
            </div>
            <Legend />
          </div>
        )}

        {/* ── 按天趋势 ── */}
        {hasData && (
          <div className="card">
            <SectionTitle
              title="按天趋势"
              desc="近 30 天（无调用日不显示）；悬停柱条看当日明细。"
            />
            <div className="flex items-end gap-[3px] h-36">
              {daily.map((d) => {
                const h = (v: number) => `${(v / maxDay) * 100}%`;
                return (
                  <div
                    key={d.date}
                    className="flex-1 min-w-0 h-full flex flex-col justify-end bg-slate-800/20 rounded-t-sm"
                    title={`${d.date}：输入 ${d.prompt_tokens} · 输出 ${d.completion_tokens}（思考 ${d.reasoning_tokens}）· 合计 ${d.total_tokens} · ${d.calls} 次`}
                  >
                    <div className="w-full bg-violet-500" style={{ height: h(d.reasoning_tokens) }} />
                    <div className="w-full bg-emerald-500" style={{ height: h(Math.max(0, d.completion_tokens - d.reasoning_tokens)) }} />
                    <div className="w-full bg-sky-500" style={{ height: h(d.prompt_tokens) }} />
                  </div>
                );
              })}
            </div>
            <div className="flex gap-[3px] mt-1.5">
              {daily.map((d, i) => (
                <div
                  key={d.date}
                  className="flex-1 min-w-0 text-center text-[9px] text-slate-600 overflow-hidden whitespace-nowrap"
                >
                  {(i % dayStep === 0 || i === daily.length - 1)
                    ? d.date.slice(5) : ""}
                </div>
              ))}
            </div>
          </div>
        )}

        {/* ── 最近调用明细 ── */}
        {hasData && (
          <div className="card">
            <SectionTitle title="最近调用" desc="最新 50 条记录（新→旧）。" />
            <div className="overflow-x-auto">
              <table className="w-full text-xs">
                <thead>
                  <tr className="text-slate-500 text-left">
                    <th className="py-1.5 pr-3 font-medium whitespace-nowrap">时间</th>
                    <th className="py-1.5 pr-3 font-medium whitespace-nowrap">场景</th>
                    <th className="py-1.5 pr-3 font-medium whitespace-nowrap">模型</th>
                    <th className="py-1.5 pr-3 font-medium text-right whitespace-nowrap">输入</th>
                    <th className="py-1.5 pr-3 font-medium text-right whitespace-nowrap">输出</th>
                    <th className="py-1.5 pr-3 font-medium text-right whitespace-nowrap">思考</th>
                    <th className="py-1.5 font-medium text-right whitespace-nowrap">合计</th>
                  </tr>
                </thead>
                <tbody>
                  {recent.map((r) => (
                    <tr key={r.id} className="border-t border-slate-800/70 text-slate-300">
                      <td className="py-1.5 pr-3 whitespace-nowrap text-slate-500">
                        {formatTime(r.created_at)}
                      </td>
                      <td className="py-1.5 pr-3 whitespace-nowrap">
                        {sceneLabel(r.scene)}
                      </td>
                      <td className="py-1.5 pr-3 max-w-[140px] truncate text-slate-500" title={r.model}>
                        {r.model || "—"}
                      </td>
                      <td className="py-1.5 pr-3 text-right tabular-nums">{fmt(r.prompt_tokens)}</td>
                      <td className="py-1.5 pr-3 text-right tabular-nums">{fmt(r.completion_tokens)}</td>
                      <td className="py-1.5 pr-3 text-right tabular-nums text-violet-300">
                        {r.reasoning_tokens ? fmt(r.reasoning_tokens) : "—"}
                      </td>
                      <td className="py-1.5 text-right tabular-nums font-medium text-slate-100">
                        {fmt(r.total_tokens)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        )}

        <p className="text-[11px] text-slate-600 leading-relaxed px-1">
          用量统计仅保存在本机，不随备份导出；「思考」为模型服务返回的推理
          token 部分（输出 tokens 的子集），部分服务不返回该项。嵌入（向量
          化）调用即使服务未上报 tokens 也计入请求次数；用量统计随隐私中心
          「删除全部数据」一并清空。
        </p>
      </div>
    </div>
  );
}
