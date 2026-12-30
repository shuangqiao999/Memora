import { lazy, Suspense, useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api";
import type { PrivacySettings, PersonaProfile } from "./types";
import ChatPage from "./pages/ChatPage";
import MemoryPage from "./pages/MemoryPage";
import PersonaPage from "./pages/PersonaPage";
import CompanionPage from "./pages/CompanionPage";
import PrivacyPage from "./pages/PrivacyPage";
import SettingsPage from "./pages/SettingsPage";
import TokensPage from "./pages/TokensPage";

// 图谱页懒加载（v0.8.0）：three.js + react-force-graph-3d 约 1.9MB，
// 仅用户打开「图谱」页时才下载解析，主包体积大幅下降、启动更快
const GraphPage = lazy(() => import("./pages/GraphPage"));

type PageKey = "chat" | "memory" | "graph" | "persona" | "companion" | "privacy" | "settings" | "tokens";

const NAV: Array<{ key: PageKey; label: string; icon: string }> = [
  { key: "chat", label: "聊天", icon: "💬" },
  { key: "memory", label: "记忆", icon: "🧠" },
  { key: "graph", label: "图谱", icon: "🕸️" },
  { key: "persona", label: "人格", icon: "🎭" },
  { key: "companion", label: "陪伴", icon: "🫂" },
  { key: "privacy", label: "隐私", icon: "🔒" },
  { key: "settings", label: "设置", icon: "⚙️" },
  { key: "tokens", label: "用量", icon: "📊" },
];

interface Toast {
  kind: "ok" | "err";
  text: string;
}

export default function App() {
  const [page, setPage] = useState<PageKey>("chat");
  const [navOpen, setNavOpen] = useState(false);
  const [settings, setSettings] = useState<PrivacySettings | null>(null);
  const [personaProfile, setPersonaProfile] = useState<PersonaProfile | null>(null);
  const [pendingCount, setPendingCount] = useState(0);
  const [toast, setToast] = useState<Toast | null>(null);
  const [encWarning, setEncWarning] = useState<string | null>(null);
  // v0.17.5（F-1）：就绪后失联可见提示（后端重启/崩溃时用户能看见并在恢复后消失）
  const [backendLost, setBackendLost] = useState(false);
  const toastTimer = useRef<number | null>(null);
  // 轮询调度用的状态镜像（避免 effect 依赖对象引用导致定时器反复重建）
  const settingsRef = useRef<PrivacySettings | null>(null);
  const healthOkRef = useRef(false);

  const showToast = useCallback((kind: "ok" | "err", text: string) => {
    setToast({ kind, text });
    if (toastTimer.current) window.clearTimeout(toastTimer.current);
    toastTimer.current = window.setTimeout(() => setToast(null), 3200);
  }, []);

  const refreshSettings = useCallback(async () => {
    try {
      const s = await api.getSettings();
      setSettings(s);
      settingsRef.current = s;
    } catch {
      /* 后端未就绪时静默 */
    }
  }, []);

  const refreshPersona = useCallback(async () => {
    try {
      const profile = await api.getPersona();
      setPersonaProfile(profile);
      setPendingCount((profile.pending || []).length);
    } catch {
      /* ignore */
    }
  }, []);

  const refreshPendingCount = useCallback(async () => {
    try {
      const { stats } = await api.listMemories({ status: "candidate" });
      setPendingCount(stats.by_status?.candidate ?? 0);
    } catch {
      /* ignore */
    }
  }, []);

  // v0.8.0：存储加密状态检查——加密不可用（明文降级）时全局警示，
  // 不再只写后端日志（成熟度审查 P1：静默降级 → 用户可见）
  const refreshHealth = useCallback(async () => {
    try {
      const h = await api.getHealth();
      healthOkRef.current = true;
      setBackendLost(false);
      setEncWarning(
        h.encrypted ? null : (h.encryption_note || "存储加密不可用"),
      );
    } catch {
      // v0.17.5（F-1）：失败翻回未就绪——心跳轮询据此自动恢复快重试；
      // 已就绪过才失联时给出可见提示（启动期失败则保持静默）
      healthOkRef.current = false;
      if (settingsRef.current) setBackendLost(true);
    }
  }, []);

  useEffect(() => {
    refreshSettings();
    refreshPersona();
    refreshPendingCount();
    refreshHealth();
  }, [refreshSettings, refreshPersona, refreshPendingCount, refreshHealth]);

  // 桌面版：本地后端需要几秒启动，未就绪时自动重试直至加载成功。
  // v0.17.5（F-1）：定时器只建一次、自调度——此前 effect 依赖 settings/
  // healthOk 对象引用，每次刷新成功都重建 interval 并重置计时；单次刷新
  // 耗时逼近周期时计时器总在触发前被重置，轮询实质停摆（后端迟迟不
  // 就绪）。改为：未就绪 2s 快重试；就绪后降为 15s 心跳继续探活——
  // 后端重启/崩溃时 healthOk 翻回 false，自动回到快重试直至恢复。
  useEffect(() => {
    let alive = true;
    let timer: number | null = null;
    const tick = async () => {
      if (!alive) return;
      await Promise.allSettled([
        refreshSettings(),
        refreshPersona(),
        refreshPendingCount(),
        refreshHealth(),
      ]);
      if (!alive) return;
      const ready = settingsRef.current !== null && healthOkRef.current;
      timer = window.setTimeout(tick, ready ? 15000 : 2000);
    };
    timer = window.setTimeout(tick, 2000);
    return () => {
      alive = false;
      if (timer !== null) window.clearTimeout(timer);
    };
  }, [refreshSettings, refreshPersona, refreshPendingCount, refreshHealth]);

  const badgeFor = (key: PageKey): number => {
    if (key === "memory") return pendingCount;
    return 0;
  };

  return (
    <div className="h-full flex">
      {/* ── 侧边导航（可收缩：点右侧区域任意处自动收起）── */}
      <aside
        className={`shrink-0 bg-slate-950/80 flex flex-col overflow-hidden transition-all duration-200 ${
          navOpen ? "w-16 md:w-44 border-r border-slate-800" : "w-0"
        }`}
      >
        {/* 内层固定宽度：收缩动画期间内容不被压扁 */}
        <div className="w-16 md:w-44 h-full shrink-0 flex flex-col">
          <div className="px-3 md:px-4 py-4 border-b border-slate-800">
            <div className="hidden md:block">
              <div className="text-amber-500 font-bold text-lg leading-tight">
                Memora
              </div>
              <div className="text-[11px] text-slate-500 mt-0.5">
                记忆伴侣 · 本地隐私优先
              </div>
            </div>
            <div className="md:hidden text-amber-500 font-bold text-xl text-center">
              M
            </div>
          </div>
          <nav className="flex-1 py-2 space-y-1 px-2 overflow-y-auto">
            {NAV.map((item) => {
              const active = page === item.key;
              const badge = badgeFor(item.key);
              return (
                <button
                  key={item.key}
                  onClick={() => {
                    setPage(item.key);
                    setNavOpen(false); // 选择页面后自动收起，平时保持两栏
                  }}
                  className={`w-full flex items-center gap-2.5 px-2.5 py-2 rounded-lg text-sm transition-colors cursor-pointer ${
                    active
                      ? "bg-amber-900/30 text-amber-300"
                      : "text-slate-400 hover:bg-slate-800/60 hover:text-slate-200"
                  }`}
                >
                  <span className="text-base leading-none">{item.icon}</span>
                  <span className="hidden md:inline flex-1 text-left">{item.label}</span>
                  {badge > 0 && (
                    <span className="hidden md:inline-flex items-center justify-center min-w-[18px] h-[18px] px-1 rounded-full bg-amber-600 text-white text-[10px]">
                      {badge > 99 ? "99+" : badge}
                    </span>
                  )}
                </button>
              );
            })}
          </nav>
          <div className="px-2 pb-1">
            <button
              onClick={() => setNavOpen(false)}
              title="收起导航"
              className="w-full flex items-center gap-2.5 px-2.5 py-2 rounded-lg text-sm text-slate-500 hover:bg-slate-800/60 hover:text-slate-300 cursor-pointer transition-colors"
            >
              <span className="text-base leading-none">«</span>
              <span className="hidden md:inline">收起导航</span>
            </button>
          </div>
          <div className="p-3 text-[10px] leading-relaxed text-slate-600 hidden md:block">
            数据仅存储在本机
            <br />
            AI 提议 · 用户确认
            <br />
            不替代专业心理帮助
          </div>
        </div>
      </aside>

      {/* ── 主区域（点击任意处收起导航）── */}
      <main
        className="flex-1 min-w-0 flex flex-col overflow-hidden"
        onClick={navOpen ? () => setNavOpen(false) : undefined}
      >
        {/* ── 加密降级全局警示（v0.8.0；数据可能明文落库时置顶提示）── */}
        {encWarning && (
          <div className="shrink-0 bg-rose-950/95 border-b border-rose-800 text-rose-200 text-xs px-4 py-2 leading-relaxed">
            ⚠️ {encWarning}——请检查数据目录
            （%LOCALAPPDATA%\Memora）磁盘与权限，或重启应用；
            修复前产生的数据可能未加密保存。
          </div>
        )}
        {/* ── 后端失联提示（v0.17.5 F-1：心跳探活失败时可见，恢复后自动消失）── */}
        {backendLost && (
          <div className="shrink-0 bg-amber-950/95 border-b border-amber-800 text-amber-200 text-xs px-4 py-2 leading-relaxed">
            ⚠️ 与本地服务的连接中断（可能在重启或已崩溃），正在自动重试；
            若长时间未恢复，请重启 Memora。
          </div>
        )}
        {page === "chat" && (
          <ChatPage
            settings={settings}
            persona={personaProfile}
            navCollapsed={!navOpen}
            onPersonaChange={refreshPersona}
            onSettingsChange={refreshSettings}
            onMemoryChange={refreshPendingCount}
            showToast={showToast}
          />
        )}
        {page === "memory" && (
          <MemoryPage
            settings={settings}
            onSettingsChange={refreshSettings}
            onMemoryChange={refreshPendingCount}
            showToast={showToast}
          />
        )}
        {page === "graph" && (
          <Suspense
            fallback={
              <div className="flex-1 flex items-center justify-center text-slate-500 text-sm">
                图谱加载中…
              </div>
            }
          >
            <GraphPage
              settings={settings}
              onSettingsChange={refreshSettings}
              showToast={showToast}
            />
          </Suspense>
        )}
        {page === "persona" && (
          <PersonaPage
            profile={personaProfile}
            onChange={refreshPersona}
            showToast={showToast}
          />
        )}
        {page === "companion" && (
          <CompanionPage showToast={showToast} />
        )}
        {page === "privacy" && (
          <PrivacyPage
            settings={settings}
            onSettingsChange={refreshSettings}
            showToast={showToast}
          />
        )}
        {page === "settings" && (
          <SettingsPage showToast={showToast} onSettingsChange={refreshSettings} />
        )}
        {page === "tokens" && <TokensPage showToast={showToast} />}
      </main>

      {/* ── 唤出导航按钮（导航收起时显示；左下角为各页空白区，不遮挡操作）── */}
      {!navOpen && (
        <button
          onClick={() => setNavOpen(true)}
          title="展开导航"
          className="fixed bottom-4 left-4 z-30 w-10 h-10 rounded-full bg-slate-800/95 border border-slate-700 text-slate-300 hover:text-amber-300 hover:border-amber-700 shadow-lg flex items-center justify-center text-lg cursor-pointer transition-colors"
        >
          ☰
        </button>
      )}

      {/* ── 全局提示 ── */}
      {toast && (
        <div
          className={`fixed bottom-6 right-6 z-50 px-4 py-2.5 rounded-xl text-sm shadow-xl border max-w-sm ${
            toast.kind === "ok"
              ? "bg-emerald-950/95 border-emerald-800 text-emerald-200"
              : "bg-rose-950/95 border-rose-800 text-rose-200"
          }`}
        >
          {toast.text}
        </div>
      )}
    </div>
  );
}
