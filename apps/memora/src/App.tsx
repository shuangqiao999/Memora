import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api";
import type { PrivacySettings, PersonaProfile } from "./types";
import ChatPage from "./pages/ChatPage";
import MemoryPage from "./pages/MemoryPage";
import PersonaPage from "./pages/PersonaPage";
import PrivacyPage from "./pages/PrivacyPage";
import SettingsPage from "./pages/SettingsPage";

type PageKey = "chat" | "memory" | "persona" | "privacy" | "settings";

const NAV: Array<{ key: PageKey; label: string; icon: string }> = [
  { key: "chat", label: "聊天", icon: "💬" },
  { key: "memory", label: "记忆", icon: "🧠" },
  { key: "persona", label: "人格", icon: "🎭" },
  { key: "privacy", label: "隐私", icon: "🔒" },
  { key: "settings", label: "设置", icon: "⚙️" },
];

interface Toast {
  kind: "ok" | "err";
  text: string;
}

export default function App() {
  const [page, setPage] = useState<PageKey>("chat");
  const [settings, setSettings] = useState<PrivacySettings | null>(null);
  const [personaProfile, setPersonaProfile] = useState<PersonaProfile | null>(null);
  const [pendingCount, setPendingCount] = useState(0);
  const [toast, setToast] = useState<Toast | null>(null);
  const toastTimer = useRef<number | null>(null);

  const showToast = useCallback((kind: "ok" | "err", text: string) => {
    setToast({ kind, text });
    if (toastTimer.current) window.clearTimeout(toastTimer.current);
    toastTimer.current = window.setTimeout(() => setToast(null), 3200);
  }, []);

  const refreshSettings = useCallback(async () => {
    try {
      setSettings(await api.getSettings());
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

  useEffect(() => {
    refreshSettings();
    refreshPersona();
    refreshPendingCount();
  }, [refreshSettings, refreshPersona, refreshPendingCount]);

  // 桌面版：本地后端需要几秒启动，未就绪时每 2 秒自动重试直至加载成功
  useEffect(() => {
    if (settings) return;
    const timer = window.setInterval(() => {
      refreshSettings();
      refreshPersona();
      refreshPendingCount();
    }, 2000);
    return () => window.clearInterval(timer);
  }, [settings, refreshSettings, refreshPersona, refreshPendingCount]);

  const badgeFor = (key: PageKey): number => {
    if (key === "memory") return pendingCount;
    return 0;
  };

  return (
    <div className="h-full flex">
      {/* ── 侧边导航 ── */}
      <aside className="w-16 md:w-44 shrink-0 border-r border-slate-800 bg-slate-950/80 flex flex-col">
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
        <nav className="flex-1 py-2 space-y-1 px-2">
          {NAV.map((item) => {
            const active = page === item.key;
            const badge = badgeFor(item.key);
            return (
              <button
                key={item.key}
                onClick={() => setPage(item.key)}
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
        <div className="p-3 text-[10px] leading-relaxed text-slate-600 hidden md:block">
          数据仅存储在本机
          <br />
          AI 提议 · 用户确认
          <br />
          不替代专业心理帮助
        </div>
      </aside>

      {/* ── 主区域 ── */}
      <main className="flex-1 min-w-0 flex flex-col overflow-hidden">
        {page === "chat" && (
          <ChatPage
            settings={settings}
            persona={personaProfile}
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
        {page === "persona" && (
          <PersonaPage
            profile={personaProfile}
            onChange={refreshPersona}
            showToast={showToast}
          />
        )}
        {page === "privacy" && (
          <PrivacyPage
            settings={settings}
            onSettingsChange={refreshSettings}
            showToast={showToast}
          />
        )}
        {page === "settings" && <SettingsPage showToast={showToast} />}
      </main>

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
