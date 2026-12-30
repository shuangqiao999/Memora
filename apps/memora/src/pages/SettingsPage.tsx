import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api";
import type { EmbeddingConfig, FallbackModel, ImportantDate, LLMConfig, PrivacySettings, ProviderDef, QQConfig, SessionItem, TTSVoice } from "../types";
import { Badge, SectionTitle } from "../components";

const RELEASES_URL =
  "https://github.com/shuangqiao999/Memora/releases/latest";

// v0.17.6（F-L6）：给 fetch 加超时——检查更新直连 GitHub，此前网络挂起
// （DNS/代理黑洞）时按钮长期停在「检查中…」无出路
async function fetchWithTimeout(
  url: string, ms: number, init?: RequestInit,
): Promise<Response> {
  const ctrl = new AbortController();
  const timer = window.setTimeout(() => ctrl.abort(), ms);
  try {
    return await fetch(url, { ...init, signal: ctrl.signal });
  } catch (e) {
    if (ctrl.signal.aborted) {
      throw new Error(`请求超时（超过 ${Math.round(ms / 1000)}s），请确认网络后重试`);
    }
    throw e;
  } finally {
    window.clearTimeout(timer);
  }
}

// v0.15.0：静默时段时间选项（每 30 分钟一档）
const TIME_OPTIONS = Array.from({ length: 48 }, (_, i) =>
  `${String(Math.floor(i / 2)).padStart(2, "0")}:${i % 2 ? "30" : "00"}`);

/** 语义化版本比较：a > b 返回正数（忽略 v 前缀，缺位按 0）。 */
function cmpVersion(a: string, b: string): number {
  const pa = a.replace(/^v/, "").split(".").map((x) => parseInt(x, 10) || 0);
  const pb = b.replace(/^v/, "").split(".").map((x) => parseInt(x, 10) || 0);
  for (let i = 0; i < 3; i++) {
    const d = (pa[i] || 0) - (pb[i] || 0);
    if (d !== 0) return d;
  }
  return 0;
}

interface Props {
  showToast: (kind: "ok" | "err", text: string) => void;
  // v0.9.0：陪伴与语音设置改动后同步刷新全局设置（聊天页朗读音色等依赖它）
  onSettingsChange: () => void;
}

export default function SettingsPage({ showToast, onSettingsChange }: Props) {
  const [providers, setProviders] = useState<ProviderDef[]>([]);
  const [cfg, setCfg] = useState<Omit<LLMConfig, "configured">>({
    provider: "", base_url: "", api_key: "", model: "", fallbacks: [],
  });
  const [configured, setConfigured] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<{ ok: boolean; message: string } | null>(null);
  const [saving, setSaving] = useState(false);

  // 语义检索（混合检索）
  const [emb, setEmb] = useState({ base_url: "", api_key: "", model: "", dim: 0 });
  const [embStatus, setEmbStatus] = useState<EmbeddingConfig | null>(null);
  const [embTesting, setEmbTesting] = useState(false);
  const [embTestResult, setEmbTestResult] = useState<{ ok: boolean; message: string } | null>(null);
  const [embSaving, setEmbSaving] = useState(false);
  const [reindexing, setReindexing] = useState(false);

  // 模型列表拉取（免手输模型名）
  const [llmModels, setLlmModels] = useState<string[]>([]);
  const [listingModels, setListingModels] = useState(false);
  const [embModels, setEmbModels] = useState<string[]>([]);
  const [listingEmbModels, setListingEmbModels] = useState(false);

  // QQ 机器人（QQ 开放平台官方机器人）
  const [qq, setQq] = useState({ app_id: "", app_secret: "", enabled: false });
  const [qqStatus, setQqStatus] = useState<QQConfig | null>(null);
  const [qqTesting, setQqTesting] = useState(false);
  const [qqTestResult, setQqTestResult] = useState<{ ok: boolean; message: string } | null>(null);
  const [qqSaving, setQqSaving] = useState(false);

  // 陪伴与语音（v0.9.0）：主动关心 + 系统本地语音朗读
  const [proactiveEnabled, setProactiveEnabled] = useState(false);
  const [proactiveHours, setProactiveHours] = useState(6);
  // v0.15.0：主动关心指定投递会话（空 = 自动取最近聊天会话）
  const [proactiveTarget, setProactiveTarget] = useState("");
  const [targetSessions, setTargetSessions] = useState<SessionItem[]>([]);
  // v0.15.0：静默时段（期间主动关心与通知顺延）
  const [quietEnabled, setQuietEnabled] = useState(false);
  const [quietStart, setQuietStart] = useState("23:00");
  const [quietEnd, setQuietEnd] = useState("07:00");
  // v0.15.0：重要日子（生日/纪念日/考试）——临近时主动关心问候自然带上
  const [importantDates, setImportantDates] = useState<ImportantDate[]>([]);
  const [datesUpcoming, setDatesUpcoming] = useState<Record<string, ImportantDate>>({});
  const [dateFormOpen, setDateFormOpen] = useState(false);
  const [editingDateId, setEditingDateId] = useState<string | null>(null);
  const [dLabel, setDLabel] = useState("");
  const [dDate, setDDate] = useState("");
  const [dRecurring, setDRecurring] = useState(true);
  const [dNote, setDNote] = useState("");
  const [datesBusy, setDatesBusy] = useState(false);
  // v0.15.0：依赖平衡提醒（默认开启；深夜/依赖信号达阈值时聊天页顶部
  // 显示可关闭卡片，纯本地统计零模型消耗）
  const [balanceEnabled, setBalanceEnabled] = useState(true);
  const [voices, setVoices] = useState<TTSVoice[]>([]);
  const [ttsSupported, setTtsSupported] = useState(false);
  const [ttsVoice, setTtsVoice] = useState("");
  const [ttsTesting, setTtsTesting] = useState(false);
  // v0.17.0：桌面宠物（默认关；开启后桌面壳显示悬浮小动物窗口）
  const [petEnabled, setPetEnabled] = useState(false);
  // v0.17.0：全局快捷键耳语（默认开；Ctrl+Alt+M 唤起速记小窗）
  const [whisperEnabled, setWhisperEnabled] = useState(true);

  // v0.17.6（F-L6）：延时任务统一登记——doQqSave 的 3s 状态刷新与
  // copyReleaseUrl 的 2s「已复制」复位此前裸用 setTimeout，离开设置页后
  // 回调仍会触发（对已卸载组件 setState）。统一登记、卸载时全部清除
  //（对照 ChatPage 的 later() 范式）
  const timersRef = useRef<number[]>([]);
  const later = useCallback((fn: () => void, ms: number) => {
    const id = window.setTimeout(() => {
      timersRef.current = timersRef.current.filter((t) => t !== id);
      fn();
    }, ms);
    timersRef.current.push(id);
  }, []);
  useEffect(() => () => {
    timersRef.current.forEach((id) => window.clearTimeout(id));
    timersRef.current = [];
  }, []);

  // 陪伴与语音设置应用到本地状态（挂载加载与失败回滚共用）
  const applyCompanionSettings = (s: PrivacySettings) => {
    setProactiveEnabled(!!s.proactive_enabled);
    setProactiveHours(Number(s.proactive_interval_hours) || 6);
    setProactiveTarget(s.proactive_target || "");
    setQuietEnabled(!!s.quiet_hours_enabled);
    setQuietStart(s.quiet_hours_start || "23:00");
    setQuietEnd(s.quiet_hours_end || "07:00");
    // 默认开启：旧库未播种该键时 undefined 也按开启处理
    setBalanceEnabled(s.balance_reminder_enabled !== false);
    setTtsVoice(s.tts_voice || "");
    setPetEnabled(!!s.pet_enabled);
    // 默认开启：旧库未播种该键时 undefined 也按开启处理
    setWhisperEnabled(s.whisper_enabled !== false);
  };

  // v0.15.0：重要日子加载——全量列表 + 未来一年临近度（下次发生日/距今天数
  // 由后端计算，前端不重复实现闰年回退等规则）；失败静默不阻塞其他设置
  const loadDates = async () => {
    try {
      const [all, up] = await Promise.all([
        api.listDates(),
        api.upcomingDates(365),
      ]);
      setImportantDates(all);
      setDatesUpcoming(Object.fromEntries(up.map((d) => [d.id, d])));
    } catch {
      /* ignore */
    }
  };

  // v0.15.0：重要日子增改删（登记 → 主动关心 7 天窗口内自然带入问候）
  const clearDateForm = () => {
    setEditingDateId(null);
    setDLabel("");
    setDDate("");
    setDRecurring(true);
    setDNote("");
  };

  const startEditDate = (d: ImportantDate) => {
    setEditingDateId(d.id);
    setDLabel(d.label);
    setDDate(d.date);
    setDRecurring(!!d.recurring);
    setDNote(d.note || "");
    setDateFormOpen(true);
  };

  const saveDate = async () => {
    if (!dLabel.trim() || !dDate) {
      showToast("err", "请填写名称和日期");
      return;
    }
    setDatesBusy(true);
    try {
      if (editingDateId) {
        await api.patchDate(editingDateId, {
          label: dLabel.trim(),
          date: dDate,
          recurring: dRecurring,
          note: dNote.trim(),
        });
        showToast("ok", "重要日子已更新");
      } else {
        await api.createDate({
          label: dLabel.trim(),
          date: dDate,
          recurring: dRecurring,
          note: dNote.trim(),
        });
        showToast("ok", "重要日子已登记");
      }
      clearDateForm();
      setDateFormOpen(false);
      await loadDates();
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setDatesBusy(false);
    }
  };

  const removeDate = async (d: ImportantDate) => {
    try {
      await api.deleteDate(d.id);
      showToast("ok", `已删除「${d.label}」`);
      if (editingDateId === d.id) {
        clearDateForm();
        setDateFormOpen(false);
      }
      await loadDates();
    } catch (e) {
      showToast("err", (e as Error).message);
    }
  };

  // 按「下次发生日」升序排列；过期的一次性日子（不在 upcoming 里）排最后
  const sortedDates = [...importantDates].sort((a, b) => {
    const na = datesUpcoming[a.id]?.next_date || "9999-99-99";
    const nb = datesUpcoming[b.id]?.next_date || "9999-99-99";
    return na.localeCompare(nb);
  });

  useEffect(() => {
    (async () => {
      // 陪伴与语音设置独立加载：失败不影响模型配置主流程
      try {
        applyCompanionSettings(await api.getSettings());
      } catch {
        /* ignore */
      }
      // v0.15.0：主动关心指定目标的候选会话清单；失败仅无候选
      try {
        setTargetSessions(await api.listSessions());
      } catch {
        /* ignore */
      }
      try {
        const v = await api.listTTSVoices();
        setVoices(v.voices || []);
        setTtsSupported(!!v.supported);
      } catch {
        /* ignore */
      }
      // v0.15.0：重要日子与临近度
      loadDates();
    })();
  }, []);

  // 主动关心开关 / 间隔：改动即保存（本机设置，立即生效）
  const patchProactive = async (patch: Partial<PrivacySettings>, okMsg: string) => {
    try {
      await api.patchSettings(patch);
      showToast("ok", okMsg);
      onSettingsChange();
    } catch (e) {
      showToast("err", (e as Error).message);
      // v0.17.6（F-L6）：失败回滚——调用方先乐观 setState 再请求，此前失败
      // 仅 toast，UI 与服务端分叉。重拉设置按服务端真实值复位（对照
      // PrivacyPage patch 的失败处理范式）
      try {
        applyCompanionSettings(await api.getSettings());
      } catch {
        /* 回滚重拉也失败：保持现状，用户可手动改回 */
      }
    }
  };

  const testSpeak = async () => {
    setTtsTesting(true);
    try {
      const r = await api.speakTTS(
        "你好，我是 Memora，这是系统本地的语音合成示例。", ttsVoice,
      );
      if (!r.ok) showToast("err", r.message);
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setTtsTesting(false);
    }
  };

  useEffect(() => {
    (async () => {
      try {
        const [plist, cur, embCur, qqCur] = await Promise.all([
          api.listProviders(),
          api.getLLMConfig(),
          api.getEmbeddingConfig(),
          api.getQQConfig(),
        ]);
        setProviders(plist);
        setCfg({
          provider: cur.provider, base_url: cur.base_url,
          api_key: cur.api_key, model: cur.model,
          fallbacks: cur.fallbacks || [],
        });
        setConfigured(cur.configured);
        setEmb({
          base_url: embCur.base_url, api_key: embCur.api_key,
          model: embCur.model, dim: embCur.dim,
        });
        setEmbStatus(embCur);
        setQq({
          app_id: qqCur.app_id, app_secret: qqCur.app_secret,
          enabled: qqCur.enabled,
        });
        setQqStatus(qqCur);
      } catch (e) {
        showToast("err", (e as Error).message);
      }
    })();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const onProviderChange = (slug: string) => {
    const p = providers.find((x) => x.slug === slug);
    setCfg((c) => ({
      ...c,
      provider: slug,
      // 选择供应商时自动填充目录地址（用户仍可改）
      base_url: p && !c.base_url.trim() ? p.base_url : c.base_url,
    }));
    setTestResult(null);
  };

  // 备用模型编辑（v0.16.0 模型降级链）：按行内补丁更新
  const updateFb = (i: number, patch: Partial<FallbackModel>) => {
    setCfg((c) => ({
      ...c,
      fallbacks: c.fallbacks.map((fb, j) => (j === i ? { ...fb, ...patch } : fb)),
    }));
  };

  const doTest = async () => {
    setTesting(true);
    setTestResult(null);
    try {
      const res = await api.testLLMConfig(cfg);
      setTestResult(res);
    } catch (e) {
      setTestResult({ ok: false, message: (e as Error).message });
    } finally {
      setTesting(false);
    }
  };

  const doSave = async () => {
    setSaving(true);
    try {
      const res = await api.saveLLMConfig(cfg);
      setConfigured(res.configured);
      showToast("ok", res.configured ? "模型配置已保存" : "已保存（信息不完整，暂不可用）");
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setSaving(false);
    }
  };

  const selected = providers.find((p) => p.slug === cfg.provider);

  // ── 语义检索操作 ──

  const doEmbTest = async () => {
    setEmbTesting(true);
    setEmbTestResult(null);
    try {
      const res = await api.testEmbeddingConfig(emb);
      setEmbTestResult({ ok: res.ok, message: res.message });
    } catch (e) {
      setEmbTestResult({ ok: false, message: (e as Error).message });
    } finally {
      setEmbTesting(false);
    }
  };

  const doEmbSave = async () => {
    setEmbSaving(true);
    try {
      const res = await api.saveEmbeddingConfig(emb);
      const status = await api.getEmbeddingConfig();
      setEmbStatus(status);
      showToast("ok", res.configured
        ? "语义检索已保存，正在后台建立向量索引…"
        : "已保存（未填模型名称，语义检索保持关闭）");
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setEmbSaving(false);
    }
  };

  const doReindex = async () => {
    setReindexing(true);
    try {
      await api.reindexMemories();
      showToast("ok", "已清空向量索引，后台正在重新建立…");
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setReindexing(false);
    }
  };

  const doListModels = async () => {
    setListingModels(true);
    try {
      const res = await api.listModels({
        provider: cfg.provider, base_url: cfg.base_url,
        api_key: cfg.api_key, kind: "llm",
      });
      setLlmModels(res.models);
      if (!res.models.length) showToast("err", "服务未返回任何模型");
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setListingModels(false);
    }
  };

  const doListEmbModels = async () => {
    setListingEmbModels(true);
    try {
      const res = await api.listModels({
        base_url: emb.base_url, api_key: emb.api_key, kind: "embedding",
      });
      setEmbModels(res.models);
      if (!res.models.length) showToast("err", "服务未返回任何模型");
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setListingEmbModels(false);
    }
  };

  // ── QQ 机器人操作 ──

  const doQqTest = async () => {
    setQqTesting(true);
    setQqTestResult(null);
    try {
      const res = await api.testQQConfig({
        app_id: qq.app_id, app_secret: qq.app_secret,
      });
      setQqTestResult(res);
    } catch (e) {
      setQqTestResult({ ok: false, message: (e as Error).message });
    } finally {
      setQqTesting(false);
    }
  };

  const doQqSave = async () => {
    setQqSaving(true);
    try {
      const res = await api.saveQQConfig({ ...qq });
      showToast("ok", res.configured
        ? (qq.enabled ? "已保存，QQ 机器人正在后台启动…" : "已保存（机器人处于关闭状态）")
        : "已保存（未填写 App ID / Secret，机器人保持关闭）");
      // 登录是异步的：稍后刷新一次状态，捕捉凭据错误（last_error）。
      // v0.17.6（F-L6）：经 later 登记——裸 setTimeout 在离开设置页后
      // 回调仍会触发（对已卸载组件 setState）
      later(() => {
        api.getQQConfig().then((cur) => {
          setQqStatus(cur);
          if (cur.last_error) showToast("err", cur.last_error);
        }).catch(() => { /* 忽略刷新失败 */ });
      }, 3000);
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setQqSaving(false);
    }
  };

  // ── 检查更新（v0.8.0，成熟度审查 P2.8）──
  // 直连 GitHub Releases API（允许 CORS）对比本地版本；不引入额外
  // Tauri 插件，发现新版本时展示下载地址文本 + 一键复制。
  const [appVersion, setAppVersion] = useState("");
  const [updateState, setUpdateState] = useState<
    "idle" | "checking" | "latest" | "update" | "error">("idle");
  const [latestTag, setLatestTag] = useState("");
  const [updateErr, setUpdateErr] = useState("");
  const [urlCopied, setUrlCopied] = useState(false);

  useEffect(() => {
    api.getHealth().then((h) => setAppVersion(h.version)).catch(() => {});
  }, []);

  const doCheckUpdate = async () => {
    setUpdateState("checking");
    setUpdateErr("");
    try {
      // v0.17.5：本地版本尚未取到（健康检查未就绪或失败）时当场补取——
      // 此前拿空串对比：cmpVersion(tag, "") 恒为正，任何时刻点「检查更新」
      // 都误报「有新版本」。补取仍失败则走 error 分支，绝不误报。
      let local = appVersion;
      if (!local) {
        const h = await api.getHealth();
        local = h.version;
        setAppVersion(local);
      }
      const res = await fetchWithTimeout(
        "https://api.github.com/repos/shuangqiao999/Memora/releases/latest",
        15_000,
        { headers: { Accept: "application/vnd.github+json" } },
      );
      if (!res.ok) throw new Error(`GitHub 返回 HTTP ${res.status}`);
      const data = await res.json() as { tag_name?: string };
      const tag = String(data.tag_name || "");
      if (!tag) throw new Error("未返回版本信息");
      setLatestTag(tag);
      setUpdateState(cmpVersion(tag, local) > 0 ? "update" : "latest");
    } catch (e) {
      setUpdateErr((e as Error).message);
      setUpdateState("error");
    }
  };

  const copyReleaseUrl = async () => {
    try {
      await navigator.clipboard.writeText(RELEASES_URL);
      setUrlCopied(true);
      // v0.17.6（F-L6）：经 later 登记，离开设置页后不再触发复位回调
      later(() => setUrlCopied(false), 2000);
    } catch {
      showToast("err", "复制失败，请手动选中下方链接复制");
    }
  };

  // v0.15.0：主动关心指定目标的候选会话——与后端 resolve_target 同规则，
  // 排除无痕会话、旧版「主动关心」专属会话与无消息的空会话
  const targetOptions = targetSessions.filter(
    (s) => !s.memory_disabled && s.title !== "主动关心"
      && (s.message_count ?? 0) > 0,
  );

  return (
    <div className="flex-1 overflow-y-auto">
      <div className="max-w-2xl mx-auto p-5 space-y-4">
        <div className="card">
          <SectionTitle
            title="模型服务配置"
            desc="Memora 通过 OpenAI 兼容接口接入大模型。聊天内容只发送给你选择的供应商；本地供应商（Ollama / LM Studio）可完全离线使用。"
            right={
              configured
                ? <Badge color="emerald">已配置</Badge>
                : <Badge color="amber">未配置</Badge>
            }
          />
          <div className="space-y-3">
            <div>
              <label className="label">供应商</label>
              <select
                className="input"
                value={cfg.provider}
                onChange={(e) => onProviderChange(e.target.value)}
              >
                <option value="">— 请选择 —</option>
                {providers.map((p) => (
                  <option key={p.slug} value={p.slug}>
                    {p.name}{p.is_local ? "（本地）" : ""}
                  </option>
                ))}
              </select>
              {selected?.note && (
                <div className="text-[11px] text-slate-500 mt-1">{selected.note}</div>
              )}
            </div>
            <div>
              <label className="label">API 地址（OpenAI 兼容，需含 /v1）</label>
              <input
                className="input"
                value={cfg.base_url}
                onChange={(e) => setCfg({ ...cfg, base_url: e.target.value })}
                placeholder={selected?.base_url || "https://api.example.com/v1"}
              />
            </div>
            <div>
              <label className="label">API Key{selected && !selected.needs_key ? "（本地供应商可留空）" : ""}</label>
              <input
                className="input"
                type="password"
                value={cfg.api_key}
                onChange={(e) => setCfg({ ...cfg, api_key: e.target.value })}
                placeholder={cfg.api_key ? "已保存（显示为掩码）" : "sk-..."}
              />
              <div className="text-[11px] text-slate-600 mt-1">
                密钥保存在本机 data/memora_config.json，仅用于直连所选供应商。
              </div>
            </div>
            <div>
              <div className="flex items-center justify-between mb-1">
                <span className="text-xs text-slate-400">模型名称</span>
                <button
                  className="text-xs text-amber-400 hover:text-amber-300 disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer"
                  onClick={doListModels}
                  disabled={listingModels || (!cfg.base_url.trim() && !cfg.provider)}
                >
                  {listingModels ? "拉取中…" : "⟳ 拉取模型列表"}
                </button>
              </div>
              <input
                className="input"
                value={cfg.model}
                onChange={(e) => setCfg({ ...cfg, model: e.target.value })}
                placeholder="例如：deepseek-chat / glm-4 / qwen-plus"
              />
              {llmModels.length > 0 && (
                <div className="flex flex-wrap gap-1.5 mt-2 max-h-32 overflow-y-auto">
                  {llmModels.map((m) => (
                    <button
                      key={m}
                      onClick={() => setCfg({ ...cfg, model: m })}
                      title={`填入 ${m}`}
                      className={`tag border cursor-pointer transition-colors ${
                        cfg.model === m
                          ? "bg-amber-900/50 border-amber-700 text-amber-200"
                          : "bg-slate-800 border-slate-700 text-slate-300 hover:border-amber-700 hover:text-amber-200"
                      }`}
                    >
                      {m}
                    </button>
                  ))}
                </div>
              )}
            </div>

            {/* 模型降级链（v0.16.0）：主模型失败时按序切换备用模型 */}
            <div>
              <div className="flex items-center justify-between mb-1">
                <span className="text-xs text-slate-400">
                  备用模型（降级链，最多 3 个）
                </span>
                <button
                  className="text-xs text-amber-400 hover:text-amber-300 disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer"
                  disabled={cfg.fallbacks.length >= 3}
                  onClick={() => setCfg({
                    ...cfg,
                    fallbacks: [...cfg.fallbacks,
                      { base_url: "", api_key: "", model: "" }],
                  })}
                >
                  ＋ 添加备用
                </button>
              </div>
              <div className="text-[11px] text-slate-600 mb-2">
                主模型调用失败（网络错误 / 限流 / 服务端错误）时，按顺序自动切换到
                备用模型；地址与 Key 留空则复用主模型配置（适合同一服务下的多个模型）。
              </div>
              {cfg.fallbacks.map((fb, i) => (
                <div
                  key={i}
                  className="space-y-1.5 mb-2 border border-slate-800 rounded-lg p-2"
                >
                  <input
                    className="input !py-1 text-xs"
                    value={fb.model}
                    placeholder="备用模型名称（必填）"
                    onChange={(e) => updateFb(i, { model: e.target.value })}
                  />
                  <input
                    className="input !py-1 text-xs"
                    value={fb.base_url}
                    placeholder="API 地址（留空 = 复用主模型）"
                    onChange={(e) => updateFb(i, { base_url: e.target.value })}
                  />
                  <div className="flex gap-1.5">
                    <input
                      className="input !py-1 text-xs flex-1"
                      type="password"
                      value={fb.api_key}
                      placeholder="API Key（留空 = 复用主模型）"
                      onChange={(e) => updateFb(i, { api_key: e.target.value })}
                    />
                    <button
                      className="btn-ghost !py-1 text-xs !text-rose-300"
                      onClick={() => setCfg({
                        ...cfg,
                        fallbacks: cfg.fallbacks.filter((_, j) => j !== i),
                      })}
                    >
                      移除
                    </button>
                  </div>
                </div>
              ))}
            </div>

            {testResult && (
              <div
                className={`text-xs rounded-lg px-3 py-2 border ${
                  testResult.ok
                    ? "bg-emerald-950/40 border-emerald-900 text-emerald-300"
                    : "bg-rose-950/40 border-rose-900 text-rose-300"
                }`}
              >
                {testResult.ok ? "✓ " : "✗ "}
                {testResult.message}
              </div>
            )}

            <div className="flex gap-2 pt-1">
              <button
                className="btn-ghost"
                onClick={doTest}
                disabled={testing || !cfg.base_url.trim() || !cfg.model.trim()}
              >
                {testing ? "测试中…" : "测试连接"}
              </button>
              <button
                className="btn-primary"
                onClick={doSave}
                disabled={saving}
              >
                {saving ? "保存中…" : "保存配置"}
              </button>
            </div>
          </div>
        </div>

        <div className="card">
          <SectionTitle
            title="语义检索（混合检索）"
            desc="开启后，记忆检索在字面匹配之外增加语义向量召回（sqlite-vec 本地索引 + RRF 融合），换种说法也能找到相关记忆。未配置时自动使用纯字面检索，功能不受影响。"
            right={
              embStatus?.configured
                ? <Badge color="emerald">已开启</Badge>
                : <Badge color="slate">未开启</Badge>
            }
          />
          <div className="space-y-3">
            <div>
              <div className="flex items-center justify-between mb-1">
                <span className="text-xs text-slate-400">
                  Embedding 模型名称（留空 = 关闭语义检索）
                </span>
                <button
                  className="text-xs text-amber-400 hover:text-amber-300 disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer"
                  onClick={doListEmbModels}
                  disabled={
                    listingEmbModels
                    || (!emb.base_url.trim() && !cfg.base_url.trim() && !cfg.provider)
                  }
                >
                  {listingEmbModels ? "拉取中…" : "⟳ 拉取模型列表"}
                </button>
              </div>
              <input
                className="input"
                value={emb.model}
                onChange={(e) => { setEmb({ ...emb, model: e.target.value }); setEmbTestResult(null); }}
                placeholder="例如：text-embedding-v3 / bge-m3 / nomic-embed-text"
              />
              {embModels.length > 0 && (
                <div className="flex flex-wrap gap-1.5 mt-2 max-h-32 overflow-y-auto">
                  {embModels.map((m) => (
                    <button
                      key={m}
                      onClick={() => { setEmb({ ...emb, model: m }); setEmbTestResult(null); }}
                      title={`填入 ${m}`}
                      className={`tag border cursor-pointer transition-colors ${
                        emb.model === m
                          ? "bg-amber-900/50 border-amber-700 text-amber-200"
                          : "bg-slate-800 border-slate-700 text-slate-300 hover:border-amber-700 hover:text-amber-200"
                      }`}
                    >
                      {m}
                    </button>
                  ))}
                </div>
              )}
            </div>
            <div>
              <label className="label">API 地址（可留空，复用上方聊天模型的端点）</label>
              <input
                className="input"
                value={emb.base_url}
                onChange={(e) => setEmb({ ...emb, base_url: e.target.value })}
                placeholder={embStatus?.effective_base_url || "留空则复用聊天模型服务地址"}
              />
            </div>
            <div>
              <label className="label">API Key（可留空，复用聊天模型的密钥）</label>
              <input
                className="input"
                type="password"
                value={emb.api_key}
                onChange={(e) => setEmb({ ...emb, api_key: e.target.value })}
                placeholder={emb.api_key ? "已保存（显示为掩码）" : "留空复用聊天模型密钥"}
              />
            </div>
            <div>
              <label className="label">向量维度（可选，0 = 自动探测；填写后会校验服务返回的维度）</label>
              <input
                className="input"
                type="number"
                min={0}
                value={emb.dim || ""}
                onChange={(e) => setEmb({ ...emb, dim: Number(e.target.value) || 0 })}
                placeholder="自动"
              />
            </div>

            {embTestResult && (
              <div
                className={`text-xs rounded-lg px-3 py-2 border ${
                  embTestResult.ok
                    ? "bg-emerald-950/40 border-emerald-900 text-emerald-300"
                    : "bg-rose-950/40 border-rose-900 text-rose-300"
                }`}
              >
                {embTestResult.ok ? "✓ " : "✗ "}
                {embTestResult.message}
              </div>
            )}

            {embStatus && !embStatus.available && (
              <div className="text-xs rounded-lg px-3 py-2 border bg-amber-950/40 border-amber-900 text-amber-300">
                本地向量索引不可用（{embStatus.load_error || "未知原因"}），当前使用纯字面检索。
              </div>
            )}
            {embStatus?.available && embStatus.last_error && (
              <div className="text-xs rounded-lg px-3 py-2 border bg-rose-950/40 border-rose-900 text-rose-300">
                索引更新出错：{embStatus.last_error}
              </div>
            )}

            <div className="flex items-center gap-2 pt-1 flex-wrap">
              <button
                className="btn-ghost"
                onClick={doEmbTest}
                disabled={embTesting || (!emb.model.trim() && !embStatus?.model)}
              >
                {embTesting ? "测试中…" : "测试连接"}
              </button>
              <button
                className="btn-primary"
                onClick={doEmbSave}
                disabled={embSaving}
              >
                {embSaving ? "保存中…" : "保存配置"}
              </button>
              <button
                className="btn-ghost"
                onClick={doReindex}
                disabled={reindexing || !embStatus?.configured}
              >
                {reindexing ? "重建中…" : "重建索引"}
              </button>
              {embStatus?.configured && (
                <span className="text-[11px] text-slate-500">
                  已索引 {embStatus.indexed} 条记忆
                  {embStatus.index_model ? `（${embStatus.index_model} · ${embStatus.index_dim} 维）` : ""}
                </span>
              )}
            </div>

            <div className="text-[11px] text-slate-500 leading-relaxed border-t border-slate-800 pt-2 space-y-1">
              <p>· 向量化在后台异步进行：新确认的记忆会自动进入索引，不影响聊天。</p>
              <p>· 隐私提示：开启后，已确认记忆卡片的内容会发送到你配置的 Embedding 服务用于生成向量；向量与原文均只保存在本机。重视数据不出本机，请选择本地 Embedding 服务（如 Ollama 的 bge-m3 / nomic-embed-text）。</p>
              <p>· 更换 Embedding 模型后索引会自动重建；也可点击「重建索引」手动触发。</p>
            </div>
          </div>
        </div>

        <div className="card">
          <SectionTitle
            title="QQ 机器人"
            desc="通过 QQ 开放平台官方机器人把 Memora 接到 QQ：群里 @机器人 即可聊天，也可私聊机器人。人格、长期记忆、安全策略与桌面端完全共用。"
            right={
              qqStatus?.running
                ? <Badge color="emerald">运行中</Badge>
                : qqStatus?.last_error
                  ? <Badge color="rose">启动失败</Badge>
                  : <Badge color="slate">未运行</Badge>
            }
          />
          <div className="space-y-3">
            <div>
              <label className="label">App ID</label>
              <input
                className="input"
                value={qq.app_id}
                onChange={(e) => { setQq({ ...qq, app_id: e.target.value }); setQqTestResult(null); }}
                placeholder="QQ 开放平台「应用配置」中获取"
              />
            </div>
            <div>
              <label className="label">App Secret</label>
              <input
                className="input"
                type="password"
                value={qq.app_secret}
                onChange={(e) => { setQq({ ...qq, app_secret: e.target.value }); setQqTestResult(null); }}
                placeholder={qq.app_secret ? "已保存（显示为掩码）" : "QQ 开放平台 App Secret"}
              />
              <div className="text-[11px] text-slate-600 mt-1">
                凭据仅保存在本机 data/memora_config.json，只用于登录 QQ 开放平台。
              </div>
            </div>
            <label className="flex items-center gap-2 text-sm text-slate-300 cursor-pointer">
              <input
                type="checkbox"
                className="accent-amber-500"
                checked={qq.enabled}
                onChange={(e) => setQq({ ...qq, enabled: e.target.checked })}
              />
              启用 QQ 机器人（应用启动时自动连接；保存后立即生效）
            </label>

            {qqStatus?.last_error && (
              <div className="text-xs rounded-lg px-3 py-2 border bg-rose-950/40 border-rose-900 text-rose-300">
                ✗ {qqStatus.last_error}
              </div>
            )}
            {qqTestResult && (
              <div
                className={`text-xs rounded-lg px-3 py-2 border ${
                  qqTestResult.ok
                    ? "bg-emerald-950/40 border-emerald-900 text-emerald-300"
                    : "bg-rose-950/40 border-rose-900 text-rose-300"
                }`}
              >
                {qqTestResult.ok ? "✓ " : "✗ "}
                {qqTestResult.message}
              </div>
            )}

            <div className="flex gap-2 pt-1">
              <button
                className="btn-ghost"
                onClick={doQqTest}
                disabled={qqTesting || !qq.app_id.trim() || !qq.app_secret.trim()}
              >
                {qqTesting ? "测试中…" : "测试凭据"}
              </button>
              <button
                className="btn-primary"
                onClick={doQqSave}
                disabled={qqSaving}
              >
                {qqSaving ? "保存中…" : "保存并应用"}
              </button>
            </div>

            <div className="text-[11px] text-slate-500 leading-relaxed border-t border-slate-800 pt-2 space-y-1">
              <p>· 获取凭据：<span className="text-slate-400">q.qq.com/bot</span> → 创建应用并开启机器人 → 「应用配置」里复制 App ID / App Secret；开发设置中需勾选「群聊并接收 @ 消息」「C2C 并接收私信消息」两个意图。</p>
              <p>· 使用方式：把机器人拉进 QQ 群后 <span className="text-slate-400">@机器人 + 内容</span>，或直接私聊机器人。每个群/每位用户对应一个独立会话，长期记忆照常积累。</p>
              <p>· 注意：机器人需能访问公网（WebSocket 长连接）；Memora 未运行时 QQ 机器人同步离线。群内回复为被动回复，受平台频控约束。</p>
            </div>
          </div>
        </div>

        {/* 陪伴与语音（v0.9.0）：主动关心 + 系统本地语音朗读 */}
        <div className="card">
          <SectionTitle
            title="陪伴与语音"
            desc="让 Memora 更主动一点，也更能「说」出来。两项都完全在本机运行，不依赖联网。"
          />
          <div className="space-y-4">
            {/* 主动关心 */}
            <div className="space-y-2">
              <label className="flex items-center gap-2 text-sm text-slate-300 cursor-pointer">
                <input
                  type="checkbox"
                  className="accent-amber-500"
                  checked={proactiveEnabled}
                  onChange={(e) => {
                    setProactiveEnabled(e.target.checked);
                    patchProactive(
                      { proactive_enabled: e.target.checked },
                      e.target.checked ? "已开启主动关心" : "已关闭主动关心",
                    );
                  }}
                />
                主动关心
              </label>
              <div className="text-[11px] text-slate-500 leading-relaxed pl-6">
                开启后，如果你很久没聊天，AI 会在目标会话里主动问候一句
                （默认发给最近聊天的会话，可在下方指定；桌面端弹托盘通知；
                QQ 端经机器人推送，受平台主动消息频控约束）。需要已配置模型服务；
                无痕会话与不记忆模式下不会触发。
              </div>
              {proactiveEnabled && (
                <div className="pl-6 flex items-center gap-2">
                  <span className="text-xs text-slate-400">间隔</span>
                  <select
                    className="input !w-auto !py-1 text-xs"
                    value={proactiveHours}
                    onChange={(e) => {
                      const h = Number(e.target.value);
                      setProactiveHours(h);
                      patchProactive(
                        { proactive_interval_hours: h },
                        `主动关心间隔已设为 ${h} 小时`,
                      );
                    }}
                  >
                    {/* 选项动态并入当前值：默认间隔 8 小时此前不在列表里，
                        下拉框无法显示真实值（v0.12.1 修复显示不一致） */}
                    {Array.from(new Set([2, 4, 6, 8, 12, 24, 48, proactiveHours]))
                      .sort((a, b) => a - b)
                      .map((h) => (
                        <option key={h} value={h}>每 {h} 小时</option>
                      ))}
                  </select>
                  <span className="text-[11px] text-slate-600">
                    距上次聊天超过该时长且没有待办时，才会主动问候
                  </span>
                </div>
              )}
              {proactiveEnabled && (
                <div className="pl-6 flex items-center gap-2 flex-wrap">
                  <span className="text-xs text-slate-400">目标</span>
                  <select
                    className="input !w-auto !py-1 text-xs max-w-72"
                    value={proactiveTarget}
                    onChange={(e) => {
                      const t = e.target.value;
                      setProactiveTarget(t);
                      patchProactive(
                        { proactive_target: t },
                        t === "" ? "主动关心目标已设为自动" : "主动关心目标已保存",
                      );
                    }}
                  >
                    <option value="">自动（最近聊天的会话）</option>
                    {targetOptions.map((s) => (
                      <option key={s.id} value={s.id}>
                        {s.id.startsWith("qqg_") ? "QQ 群"
                          : s.id.startsWith("qqc_") ? "QQ 私聊" : "桌面"}
                        {" · "}{s.title || "未命名会话"}
                      </option>
                    ))}
                    {/* 已保存的目标不在候选里（会话被删/切无痕/清空消息）：
                        显示提示项避免下拉框空白，后端会自动回退「最近聊天」 */}
                    {proactiveTarget
                      && !targetOptions.some((s) => s.id === proactiveTarget) && (
                      <option value={proactiveTarget}>
                        指定的会话已失效（暂用自动）
                      </option>
                    )}
                  </select>
                  <span className="text-[11px] text-slate-600">
                    每轮只投递一个会话；QQ 群主动发言需群主在开放平台开启
                    「机器人主动在群聊内发言」，且受平台频控（每周期一条），
                    发送失败不重发
                  </span>
                </div>
              )}
              {proactiveEnabled && (
                <div className="pl-6 flex items-center gap-2 flex-wrap">
                  <label className="flex items-center gap-1.5 text-xs text-slate-400 cursor-pointer">
                    <input
                      type="checkbox"
                      className="accent-amber-500"
                      checked={quietEnabled}
                      onChange={(e) => {
                        setQuietEnabled(e.target.checked);
                        patchProactive(
                          { quiet_hours_enabled: e.target.checked },
                          e.target.checked
                            ? "已开启静默时段" : "已关闭静默时段",
                        );
                      }}
                    />
                    静默时段
                  </label>
                  {quietEnabled && (
                    <>
                      <select
                        className="input !w-auto !py-1 text-xs"
                        value={quietStart}
                        onChange={(e) => {
                          setQuietStart(e.target.value);
                          patchProactive(
                            { quiet_hours_start: e.target.value },
                            `静默时段开始设为 ${e.target.value}`,
                          );
                        }}
                      >
                        {TIME_OPTIONS.map((t) => (
                          <option key={t} value={t}>{t}</option>
                        ))}
                      </select>
                      <span className="text-xs text-slate-500">至</span>
                      <select
                        className="input !w-auto !py-1 text-xs"
                        value={quietEnd}
                        onChange={(e) => {
                          setQuietEnd(e.target.value);
                          patchProactive(
                            { quiet_hours_end: e.target.value },
                            `静默时段结束设为 ${e.target.value}`,
                          );
                        }}
                      >
                        {TIME_OPTIONS.map((t) => (
                          <option key={t} value={t}>{t}</option>
                        ))}
                      </select>
                    </>
                  )}
                  <span className="text-[11px] text-slate-600">
                    期间主动关心与托盘通知顺延到时段结束（不丢失）；支持跨午夜
                  </span>
                </div>
              )}
            </div>

            {/* 重要日子（v0.15.0）：生日/纪念日/考试登记，临近时主动关心
                问候自然带上祝贺或加油；纯本机数据 */}
            <div className="space-y-2 border-t border-slate-800 pt-3">
              <div className="flex items-start justify-between gap-2">
                <div>
                  <span className="text-sm text-slate-300">重要日子</span>
                  <div className="text-[11px] text-slate-500 leading-relaxed mt-0.5">
                    登记的生日、纪念日、考试，会在临近时（7 天内）被主动关心
                    自然带上；「每年重复」按月日提醒（含 2 月 29 日平年回退），
                    一次性日子过期不再提醒。数据仅存本机。
                  </div>
                </div>
                {!dateFormOpen && (
                  <button
                    className="btn-ghost !py-1 text-xs shrink-0"
                    onClick={() => { clearDateForm(); setDateFormOpen(true); }}
                  >
                    ＋ 登记
                  </button>
                )}
              </div>
              {dateFormOpen && (
                <div className="rounded-lg border border-slate-800 bg-slate-900/40 p-3 space-y-2">
                  <div className="flex items-center gap-2 flex-wrap">
                    <input
                      className="input !w-auto flex-1 min-w-32 !py-1 text-xs"
                      placeholder="名称，如：小雨的生日"
                      value={dLabel}
                      maxLength={40}
                      onChange={(e) => setDLabel(e.target.value)}
                    />
                    <input
                      type="date"
                      className="input !w-auto !py-1 text-xs"
                      value={dDate}
                      onChange={(e) => setDDate(e.target.value)}
                    />
                    <label className="flex items-center gap-1 text-xs text-slate-400 cursor-pointer">
                      <input
                        type="checkbox"
                        className="accent-amber-500"
                        checked={dRecurring}
                        onChange={(e) => setDRecurring(e.target.checked)}
                      />
                      每年重复
                    </label>
                  </div>
                  <div className="flex items-center gap-2">
                    <input
                      className="input !w-auto flex-1 !py-1 text-xs"
                      placeholder="备注（可选，如：喜欢吃草莓蛋糕）"
                      value={dNote}
                      maxLength={200}
                      onChange={(e) => setDNote(e.target.value)}
                    />
                    <button
                      className="btn-primary !py-1 text-xs"
                      disabled={datesBusy}
                      onClick={saveDate}
                    >
                      {editingDateId ? "保存" : "登记"}
                    </button>
                    <button
                      className="btn-ghost !py-1 text-xs"
                      onClick={() => { clearDateForm(); setDateFormOpen(false); }}
                    >
                      取消
                    </button>
                  </div>
                </div>
              )}
              {sortedDates.length === 0 && !dateFormOpen && (
                <div className="text-[11px] text-slate-600">
                  还没有登记重要日子。
                </div>
              )}
              {sortedDates.length > 0 && (
                <div className="space-y-1">
                  {sortedDates.map((d) => {
                    const up = datesUpcoming[d.id];
                    const days = up?.days_until ?? -1;
                    return (
                      <div
                        key={d.id}
                        className="flex items-center gap-2 rounded-lg bg-slate-900/40 border border-slate-800/60 px-2.5 py-1.5"
                        title={up ? `下次：${up.next_date}` : "已过期"}
                      >
                        <span className="text-xs text-slate-300 flex-1 min-w-0 truncate">
                          {d.label}
                        </span>
                        {up ? (
                          <span
                            className={`text-[11px] shrink-0 ${
                              days <= 1 ? "text-amber-300" : "text-slate-500"
                            }`}
                          >
                            {days === 0 ? "今天" : days === 1 ? "明天" : `${days} 天后`}
                          </span>
                        ) : (
                          <span className="text-[11px] text-slate-600 shrink-0">
                            已过期
                          </span>
                        )}
                        <span className="text-[11px] text-slate-600 shrink-0">
                          {d.recurring ? "每年" : "一次性"}
                        </span>
                        <button
                          className="text-[11px] text-slate-500 hover:text-amber-300 cursor-pointer shrink-0"
                          onClick={() => startEditDate(d)}
                        >
                          编辑
                        </button>
                        <button
                          className="text-[11px] text-slate-500 hover:text-rose-300 cursor-pointer shrink-0"
                          onClick={() => removeDate(d)}
                        >
                          删除
                        </button>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>

            {/* 依赖平衡提醒（v0.15.0）：深夜/依赖信号达阈值时温和提醒 */}
            <div className="space-y-2 border-t border-slate-800 pt-3">
              <label className="flex items-center gap-2 text-sm text-slate-300 cursor-pointer">
                <input
                  type="checkbox"
                  className="accent-amber-500"
                  checked={balanceEnabled}
                  onChange={(e) => {
                    setBalanceEnabled(e.target.checked);
                    patchProactive(
                      { balance_reminder_enabled: e.target.checked },
                      e.target.checked
                        ? "已开启依赖平衡提醒" : "已关闭依赖平衡提醒",
                    );
                  }}
                />
                依赖平衡提醒
              </label>
              <div className="text-[11px] text-slate-500 leading-relaxed pl-6">
                最近 7 天深夜聊天较多、或出现依赖信号时，在聊天页顶部显示一张
                温和的提醒卡（可关闭，本周不再提示）。纯本地统计生成，零模型
                消耗；可在这里永久关闭。
              </div>
            </div>

            {/* 语音朗读音色 */}
            <div className="space-y-2 border-t border-slate-800 pt-3">
              <div className="flex items-center gap-2">
                <span className="text-sm text-slate-300">语音朗读音色</span>
                {ttsSupported ? (
                  <Badge color="emerald">系统语音可用</Badge>
                ) : (
                  <Badge color="slate">未检测到系统语音</Badge>
                )}
              </div>
              {ttsSupported ? (
                <div className="flex items-center gap-2 flex-wrap">
                  <select
                    className="input !w-auto !py-1 text-xs flex-1 min-w-40"
                    value={ttsVoice}
                    onChange={(e) => {
                      setTtsVoice(e.target.value);
                      patchProactive(
                        { tts_voice: e.target.value },
                        "音色已保存",
                      );
                    }}
                  >
                    <option value="">系统默认</option>
                    {voices.map((v) => (
                      <option key={v.name} value={v.name}>
                        {v.name}（{v.culture}{v.gender ? ` · ${v.gender}` : ""}）
                      </option>
                    ))}
                  </select>
                  <button
                    className="btn-ghost !py-1 text-xs"
                    disabled={ttsTesting}
                    onClick={testSpeak}
                  >
                    {ttsTesting ? "播放中…" : "🔊 试听"}
                  </button>
                </div>
              ) : (
                <div className="text-[11px] text-slate-500">
                  当前系统未安装语音包，聊天页的朗读按钮不可用。
                  Windows 可在「设置 → 时间和语言 → 语音」中添加语音包。
                </div>
              )}
              <div className="text-[11px] text-slate-600 leading-relaxed">
                朗读使用 Windows 系统自带语音（System.Speech），完全离线合成；
                聊天中把鼠标移到 AI 回复上即可点 🔊 收听。
              </div>
            </div>

            {/* 桌面宠物（v0.17.0）：桌面壳悬浮小动物窗口 */}
            <div className="space-y-2 border-t border-slate-800 pt-3">
              <label className="flex items-center gap-2 text-sm text-slate-300 cursor-pointer">
                <input
                  type="checkbox"
                  className="accent-amber-500"
                  checked={petEnabled}
                  onChange={(e) => {
                    setPetEnabled(e.target.checked);
                    patchProactive(
                      { pet_enabled: e.target.checked },
                      e.target.checked
                        ? "桌面宠物已开启（几秒内出现在屏幕角落）"
                        : "桌面宠物已关闭",
                    );
                  }}
                />
                🐣 桌面宠物
                <Badge color="slate">仅桌面版</Badge>
              </label>
              <div className="text-[11px] text-slate-500 leading-relaxed pl-6">
                开启后一只小鸡住在屏幕角落：可以拖着它到处走，点它会冒出一句
                暖心话；安静久了它会打瞌睡。纯前端动画与固定文案，
                <strong className="text-slate-400">零模型消耗、不联网、不读取任何聊天数据</strong>。
                关闭开关或退出 Memora 即消失；QQ 与命令行模式不受影响。
              </div>
            </div>

            {/* 全局快捷键耳语（v0.17.0）：Ctrl+Alt+M 速记小窗 */}
            <div className="space-y-2 border-t border-slate-800 pt-3">
              <label className="flex items-center gap-2 text-sm text-slate-300 cursor-pointer">
                <input
                  type="checkbox"
                  className="accent-amber-500"
                  checked={whisperEnabled}
                  onChange={(e) => {
                    setWhisperEnabled(e.target.checked);
                    patchProactive(
                      { whisper_enabled: e.target.checked },
                      e.target.checked
                        ? "已开启全局快捷键耳语（Ctrl+Alt+M）"
                        : "已关闭全局快捷键耳语",
                    );
                  }}
                />
                ⚡ 全局快捷键耳语
                <Badge color="slate">仅桌面版</Badge>
              </label>
              <div className="text-[11px] text-slate-500 leading-relaxed pl-6">
                在任何界面按 <strong className="text-slate-300">Ctrl+Alt+M</strong> 弹出一个
                速记小窗：写一句话回车，消息直接发给最近聊天的桌面会话，
                小忆的回复就在小窗里流式显示；再按一次快捷键或点 × 隐藏。
                走正常聊天管道（记忆、安检、留存策略全部生效，消耗与
                聊天页相同的 token）。快捷键被其他程序占用时可在上方
                开关关闭后重试；QQ 与命令行模式不受影响。
              </div>
            </div>
          </div>
        </div>

        {/* 关于与更新检查（v0.8.0） */}
        <div className="card">
          <SectionTitle
            title="关于与更新"
            desc="检查 GitHub Releases 上的最新版本并对比本地版本。"
            right={<Badge color="slate">v{appVersion || "…"}</Badge>}
          />
          <div className="space-y-3">
            <div className="flex items-center gap-2">
              <button
                className="btn-ghost"
                onClick={doCheckUpdate}
                disabled={updateState === "checking"}
              >
                {updateState === "checking" ? "检查中…" : "检查更新"}
              </button>
              <span className="text-[11px] text-slate-500">
                需要联网访问 github.com；不会上传任何本地数据。
              </span>
            </div>

            {updateState === "latest" && (
              <div className="text-xs rounded-lg px-3 py-2 border bg-emerald-950/40 border-emerald-900 text-emerald-300">
                ✓ 已是最新版本{latestTag ? `（${latestTag}）` : ""}。
              </div>
            )}

            {updateState === "update" && (
              <div className="text-xs rounded-lg px-3 py-2 border bg-amber-950/40 border-amber-900 text-amber-200 space-y-2">
                <div>
                  发现新版本 <span className="font-medium">{latestTag}</span>
                  （当前 v{appVersion}）。请前往发布页下载安装包覆盖安装：
                </div>
                <div className="flex items-center gap-2">
                  <code className="flex-1 text-[11px] text-amber-100/90 bg-slate-900/50 rounded px-2 py-1.5 break-all select-all">
                    {RELEASES_URL}
                  </code>
                  <button className="btn-ghost shrink-0" onClick={copyReleaseUrl}>
                    {urlCopied ? "已复制" : "复制链接"}
                  </button>
                </div>
                <div className="text-[11px] text-amber-200/70">
                  升级不会丢失数据（数据库与加密密钥保留在 %LOCALAPPDATA%\Memora）；
                  建议升级前在「隐私 → 数据备份」导出一次 JSON。
                </div>
              </div>
            )}

            {updateState === "error" && (
              <div className="text-xs rounded-lg px-3 py-2 border bg-rose-950/40 border-rose-900 text-rose-300">
                ✗ 检查失败：{updateErr}。请确认网络可访问 github.com 后重试。
              </div>
            )}
          </div>
        </div>

        <div className="card text-xs text-slate-500 leading-relaxed space-y-1.5">
          <div className="text-slate-300 font-medium text-sm mb-1">关于隐私与模型</div>
          <p>· 对话与记忆存储在本地 SQLite（消息内容 AES-GCM 加密）。</p>
          <p>· 每轮对话会把你选择的供应商所需的上下文（人格设定 + 相关记忆 + 近期消息）发送给模型，用于生成回复。</p>
          <p>· 使用云端供应商时，请确认其数据政策；重视隐私可切换 Ollama / LM Studio 本地模型。</p>
          <p>· Memora 不会将数据用于广告或转售，也不会在你之外共享。</p>
        </div>
      </div>
    </div>
  );
}
