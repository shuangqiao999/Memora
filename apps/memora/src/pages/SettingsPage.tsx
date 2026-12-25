import { useEffect, useState } from "react";
import { api } from "../api";
import type { LLMConfig, ProviderDef } from "../types";
import { Badge, SectionTitle } from "../components";

interface Props {
  showToast: (kind: "ok" | "err", text: string) => void;
}

export default function SettingsPage({ showToast }: Props) {
  const [providers, setProviders] = useState<ProviderDef[]>([]);
  const [cfg, setCfg] = useState<Omit<LLMConfig, "configured">>({
    provider: "", base_url: "", api_key: "", model: "",
  });
  const [configured, setConfigured] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<{ ok: boolean; message: string } | null>(null);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    (async () => {
      try {
        const [plist, cur] = await Promise.all([
          api.listProviders(),
          api.getLLMConfig(),
        ]);
        setProviders(plist);
        setCfg({
          provider: cur.provider, base_url: cur.base_url,
          api_key: cur.api_key, model: cur.model,
        });
        setConfigured(cur.configured);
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
              <label className="label">模型名称</label>
              <input
                className="input"
                value={cfg.model}
                onChange={(e) => setCfg({ ...cfg, model: e.target.value })}
                placeholder="例如：deepseek-chat / glm-4 / qwen-plus"
              />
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
