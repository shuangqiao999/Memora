// ── 记忆图谱页（参照 openakita：3D 力导向 + 相似度/LLM 关系双轨边）──
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import ForceGraph3D from "react-force-graph-3d";
import { api } from "../api";
import type { GraphLink, GraphNode, MemoryGraph, PrivacySettings } from "../types";
import { Badge, EmptyState, SectionTitle, Toggle, formatTime } from "../components";

interface Props {
  settings: PrivacySettings | null;
  onSettingsChange: () => void;
  showToast: (kind: "ok" | "err", text: string) => void;
}

// 记忆类型 → 节点颜色（与记忆中心配色一致）
const TYPE_COLOR: Record<string, string> = {
  fact: "#38bdf8", preference: "#a78bfa", event: "#fbbf24",
  emotion: "#fb7185", relationship: "#34d399", boundary: "#94a3b8",
};
const TYPE_LABEL: Record<string, string> = {
  fact: "事实", preference: "偏好", event: "事件",
  emotion: "情绪", relationship: "关系", boundary: "边界",
};
const SIM_COLOR = "#64748b"; // 相似度边：青灰
const REL_COLOR = "#f59e0b"; // LLM 关系边：琥珀
const DIM_NODE = "#1e293b";  // 选中时非邻居节点：暗灰
const DIM_LINK = "#1e293b";

export default function GraphPage({ settings, onSettingsChange, showToast }: Props) {
  const [data, setData] = useState<MemoryGraph | null>(null);
  const [loading, setLoading] = useState(true);
  const [selected, setSelected] = useState<GraphNode | null>(null);
  const [showSim, setShowSim] = useState(true);
  const [showRel, setShowRel] = useState(true);
  const [dims, setDims] = useState({ width: 0, height: 0 });

  const fgRef = useRef<any>(null);
  const containerRef = useRef<HTMLDivElement>(null);
  const selectedRef = useRef<string>("");
  const neighborRef = useRef<Set<string>>(new Set());

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const g = await api.getGraph();
      setData(g);
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setLoading(false);
    }
  }, [showToast]);

  useEffect(() => {
    load();
  }, [load]);

  // 容器尺寸自适应（ResizeObserver → 传给 ForceGraph 显式宽高）
  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;
    const update = () =>
      setDims({ width: Math.floor(el.clientWidth), height: Math.floor(el.clientHeight) });
    update();
    const ro = new ResizeObserver(update);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  // 选中变化 → 计算邻居集合 → refresh() 重套颜色（高亮邻居、淡化其余）
  useEffect(() => {
    const set = new Set<string>();
    if (selected) {
      set.add(selected.id);
      for (const lk of data?.links ?? []) {
        const s = String(lk.source);
        const t = String(lk.target);
        if (s === selected.id) set.add(t);
        if (t === selected.id) set.add(s);
      }
    }
    selectedRef.current = selected?.id ?? "";
    neighborRef.current = set;
    fgRef.current?.refresh?.();
  }, [selected, data]);

  // 图谱数据：按边类型开关过滤；每次生成副本（避免库就地改写 state）
  const graphData = useMemo(() => {
    if (!data) return { nodes: [], links: [] };
    const nodes = data.nodes.map((n) => ({ ...n }));
    const links = data.links
      .filter((l) => (l.kind === "relation" ? showRel : showSim))
      .map((l) => ({ ...l }));
    return { nodes, links };
  }, [data, showSim, showRel]);

  const colorForNode = useCallback((n: any): string => {
    const base = TYPE_COLOR[String(n.type)] || "#94a3b8";
    const sel = selectedRef.current;
    if (!sel) return base;
    return neighborRef.current.has(String(n.id)) ? base : DIM_NODE;
  }, []);

  const colorForLink = useCallback((l: any): string => {
    const base = String(l.kind) === "relation" ? REL_COLOR : SIM_COLOR;
    const sel = selectedRef.current;
    if (!sel) return base;
    const s = String(l.source?.id ?? l.source);
    const t = String(l.target?.id ?? l.target);
    return s === sel || t === sel ? base : DIM_LINK;
  }, []);

  const onNodeClick = useCallback((node: any) => {
    const id = String(node?.id ?? "");
    const full = data?.nodes.find((n) => n.id === id) || null;
    setSelected(full);
    const fg = fgRef.current;
    if (fg && node) {
      const x = node.x || 0;
      const y = node.y || 0;
      const z = node.z || 0;
      try {
        fg.cameraPosition({ x: x + 22, y: y + 22, z: z + 50 }, { x, y, z }, 600);
      } catch {
        /* 相机聚焦失败不影响选择 */
      }
    }
  }, [data]);

  const resetView = useCallback(() => {
    try {
      fgRef.current?.zoomToFit?.(600, 90);
    } catch {
      /* ignore */
    }
  }, []);

  const toggleLlmEdges = async (v: boolean) => {
    try {
      await api.patchSettings({ graph_llm_edges: v });
      onSettingsChange();
      showToast("ok", v ? "已开启 LLM 关系边（消耗 token）" : "已关闭 LLM 关系边");
    } catch (e) {
      showToast("err", (e as Error).message);
    }
  };

  const rebuildRelations = async () => {
    try {
      const r = await api.rebuildGraphRelations();
      showToast("ok", `已入队 ${r.queued} 条记忆的关系抽取，稍后点「刷新」查看`);
    } catch (e) {
      showToast("err", (e as Error).message);
    }
  };

  // 选中节点的邻居列表（详情面板用）
  const neighbors = useMemo(() => {
    if (!selected || !data) return [];
    const byId = new Map(data.nodes.map((n) => [n.id, n]));
    const out: Array<{ node: GraphNode; kind: GraphLink["kind"]; label?: string }> = [];
    for (const lk of data.links) {
      let otherId = "";
      if (lk.source === selected.id) otherId = lk.target;
      else if (lk.target === selected.id) otherId = lk.source;
      else continue;
      const other = byId.get(otherId);
      if (other) out.push({ node: other, kind: lk.kind, label: lk.label });
    }
    return out;
  }, [selected, data]);

  const meta = data?.meta;
  const llmEdgesOn = settings?.graph_llm_edges ?? false;
  const hasNodes = !!data && data.nodes.length > 0;
  // 有节点但无任何连线 → 显示诊断提示（解释原因，而非静默空白）
  const noLinks = hasNodes && !!data && data.links.length === 0;

  return (
    <div className="flex-1 overflow-hidden flex flex-col p-4 gap-3">
      {/* 头部 */}
      <div className="card shrink-0">
        <SectionTitle
          title="记忆图谱"
          desc="节点为记忆卡片（按类型着色、按连接数定大小），连线为语义相似度或 LLM 关系。拖动旋转、滚轮缩放、点击节点看详情。"
          right={
            <div className="flex items-center gap-2">
              <button className="btn-ghost" onClick={resetView} title="重置视角">
                重置视角
              </button>
              <button className="btn-primary" onClick={load} disabled={loading}>
                {loading ? "加载中…" : "刷新"}
              </button>
            </div>
          }
        />
        {/* 统计 */}
        <div className="flex flex-wrap gap-2 text-xs mb-3">
          <Badge color="sky">节点 {meta?.node_count ?? 0}</Badge>
          <Badge color="slate">相似度边 {meta?.similarity_links ?? 0}</Badge>
          <Badge color="amber">关系边 {meta?.relation_links ?? 0}</Badge>
          <Badge color="emerald">已向量化 {meta?.embedded ?? 0}</Badge>
        </div>
        {/* 图例 + 开关 */}
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2 text-xs">
          <div className="flex flex-wrap items-center gap-2">
            {Object.keys(TYPE_LABEL).map((t) => (
              <span key={t} className="inline-flex items-center gap-1 text-slate-400">
                <span
                  className="w-2.5 h-2.5 rounded-full inline-block"
                  style={{ background: TYPE_COLOR[t] }}
                />
                {TYPE_LABEL[t]}
              </span>
            ))}
          </div>
          <span className="w-px h-4 bg-slate-700" />
          <label className="inline-flex items-center gap-1.5 text-slate-400 cursor-pointer">
            <input
              type="checkbox"
              checked={showSim}
              onChange={(e) => setShowSim(e.target.checked)}
              className="accent-slate-500"
            />
            <span className="w-2.5 h-0.5 inline-block" style={{ background: SIM_COLOR }} />
            相似度边
          </label>
          <label className="inline-flex items-center gap-1.5 text-slate-400 cursor-pointer">
            <input
              type="checkbox"
              checked={showRel}
              onChange={(e) => setShowRel(e.target.checked)}
              className="accent-amber-500"
            />
            <span className="w-2.5 h-0.5 inline-block" style={{ background: REL_COLOR }} />
            关系边
          </label>
          <span className="w-px h-4 bg-slate-700" />
          <span className="inline-flex items-center gap-2 text-slate-400">
            LLM 关系边
            <Toggle checked={llmEdgesOn} onChange={toggleLlmEdges} />
          </span>
          {llmEdgesOn && (
            <button className="btn-ghost text-xs" onClick={rebuildRelations}>
              补抽关系
            </button>
          )}
        </div>
        {llmEdgesOn && (
          <p className="mt-2 text-[11px] text-amber-400/70">
            LLM 关系边会调用模型分析记忆关联（消耗 token），记忆确认时自动抽取，也可点「补抽关系」回填存量。
          </p>
        )}
      </div>

      {/* 主体：图谱 + 详情面板 */}
      <div className="flex-1 flex gap-3 min-h-0">
        <div
          ref={containerRef}
          className="card flex-1 min-w-0 p-0 overflow-hidden relative rounded-xl"
          style={{ background: "#0b1120" }}
        >
          {loading && !data && (
            <div className="absolute inset-0 flex items-center justify-center text-sm text-slate-500">
              图谱加载中…
            </div>
          )}
          {!loading && !hasNodes && (
            <div className="absolute inset-0 flex items-center justify-center">
              <EmptyState
                icon="🕸️"
                title="还没有可展示的记忆"
                desc="到「记忆」页确认几条记忆；如需相似度连线，请在「设置」配置 Embedding 模型并重建索引。"
              />
            </div>
          )}
          {noLinks && (
            <div className="absolute left-1/2 -translate-x-1/2 bottom-4 max-w-md w-[calc(100%-2rem)] pointer-events-none">
              <div className="rounded-lg border border-slate-700/70 bg-slate-900/85 backdrop-blur px-3.5 py-2.5 text-xs leading-relaxed text-slate-400">
                {meta && meta.embedded === 0 ? (
                  meta.note ? (
                    <>
                      <span className="text-amber-400/90">正在补齐向量索引</span>
                      ——{meta.note}。
                    </>
                  ) : (
                    <>
                      <span className="text-amber-400/90">向量索引为空</span>
                      ——相似度连线需要记忆向量。请在「设置」配置 Embedding
                      模型，再到「记忆」页重建索引，连线会自动出现。
                    </>
                  )
                ) : (
                  <>
                    <span className="text-amber-400/90">暂无连线</span>
                    {meta && meta.min_distance != null
                      ? `：记忆间最近的语义距离为 ${meta.min_distance}，超过连边阈值 ${meta.threshold}（内容差异较大或记忆较少）。`
                      : "：记忆较少或彼此差异较大。"}
                    多确认一些相互关联的记忆后，相似度连线会自动出现；也可在上方开启「LLM
                    关系边」，由模型判断语义关联。
                  </>
                )}
              </div>
            </div>
          )}
          {hasNodes && dims.width > 0 && dims.height > 0 && (
            <ForceGraph3D
              ref={fgRef}
              width={dims.width}
              height={dims.height}
              graphData={graphData as any}
              backgroundColor="#0b1120"
              showNavInfo={false}
              nodeRelSize={1}
              nodeVal={(n: any) => n.size || 6}
              nodeColor={colorForNode}
              nodeOpacity={0.95}
              nodeResolution={12}
              nodeLabel={(n: any) =>
                `${TYPE_LABEL[String(n.type)] || n.type} · ${n.label}`
              }
              linkColor={colorForLink}
              linkWidth={(l: any) => (String(l.kind) === "relation" ? 1.6 : 0.8)}
              linkOpacity={0.5}
              linkResolution={6}
              onNodeClick={onNodeClick}
              onBackgroundClick={() => setSelected(null)}
              warmupTicks={60}
              cooldownTicks={120}
            />
          )}
        </div>

        {/* 详情面板 */}
        {selected && (
          <div className="card w-80 shrink-0 overflow-y-auto">
            <div className="flex items-start justify-between gap-2 mb-2">
              <h3 className="text-sm font-semibold text-slate-100">记忆详情</h3>
              <button
                className="text-slate-500 hover:text-slate-300 text-lg leading-none cursor-pointer"
                onClick={() => setSelected(null)}
                title="关闭"
              >
                ×
              </button>
            </div>
            <div className="flex flex-wrap gap-1.5 mb-3">
              <Badge color="sky">{TYPE_LABEL[selected.type] || selected.type}</Badge>
              {selected.sensitive && <Badge color="rose">敏感</Badge>}
              <Badge color="slate">置信度 {selected.confidence}</Badge>
              <Badge color="emerald">连接 {selected.degree}</Badge>
            </div>
            <p className="text-sm text-slate-200 leading-relaxed mb-1">
              {selected.content || selected.label}
            </p>
            <p className="text-[11px] text-slate-500 mb-4">
              记于 {formatTime(selected.created_at)}
            </p>

            <div className="text-xs text-slate-400 mb-2">
              相连记忆（{neighbors.length}）
            </div>
            <div className="space-y-2">
              {neighbors.length === 0 && (
                <p className="text-xs text-slate-600">暂无相连记忆。</p>
              )}
              {neighbors.map(({ node, kind, label }) => (
                <button
                  key={node.id + kind}
                  onClick={() => setSelected(node)}
                  className="w-full text-left rounded-lg border border-slate-800 bg-slate-900/60 hover:border-amber-800 px-2.5 py-2 cursor-pointer transition-colors"
                >
                  <div className="flex items-center gap-1.5 mb-1">
                    <span
                      className="w-2 h-2 rounded-full inline-block shrink-0"
                      style={{ background: TYPE_COLOR[node.type] || "#94a3b8" }}
                    />
                    <span className="text-[11px] text-slate-400">
                      {TYPE_LABEL[node.type] || node.type}
                    </span>
                    <span
                      className="tag ml-auto"
                      style={{
                        background: kind === "relation" ? "rgba(245,158,11,.15)" : "rgba(100,116,139,.15)",
                        color: kind === "relation" ? "#fbbf24" : "#94a3b8",
                      }}
                    >
                      {kind === "relation" ? label || "相关" : `相似 ${(node.degree && "") || ""}${""}`}
                    </span>
                  </div>
                  <div className="text-xs text-slate-300 leading-snug line-clamp-2">
                    {node.content || node.label}
                  </div>
                </button>
              ))}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
