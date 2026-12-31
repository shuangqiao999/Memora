import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api } from "../api";
import type { IntimacyState, PersonaIdentity, PersonaProfile, PersonaVersion } from "../types";
import { Badge, EmptyState, SectionTitle, formatTime } from "../components";
import UserProfileCard from "./UserProfileCard";

interface Props {
  profile: PersonaProfile | null;
  onChange: () => void;
  showToast: (kind: "ok" | "err", text: string) => void;
}

const LOCKABLE_SECTIONS = [
  "stable_traits", "user_preferences",
  "memory_summary", "boundaries", "style_rules",
];
const SECTION_NAMES: Record<string, string> = {
  stable_traits: "稳定人格设定", user_preferences: "用户偏好",
  memory_summary: "记忆摘要",
  boundaries: "安全边界", style_rules: "回复风格规则",
};
const IMPACT_LABEL: Record<string, string> = {
  low: "低影响", medium: "中影响", high: "高影响",
};

// v0.17.7（F-L4③）：form 显式改型——四个节的形状与 API 的 Persona
// 不同（*_text 字段是数组的可编辑文本表示；humor_level/directness
// 被 range input 写为字符串，buildPatch 用 Number() 收敛）。改型后
// buildPatch 与全部写入点获得类型检查，不再需要 Record<string, any>。
interface PersonaForm {
  stable_traits: {
    ai_name: string;
    tone: string;
    humor_level: string | number;
    directness: string | number;
    empathy_style: string;
  };
  user_preferences: {
    preferred_name: string;
    disliked_topics_text: string;
    preferred_response_length: string;
    advice_preference: string;
  };
  boundaries: {
    forbidden_text: string;
    crisis_policy: string;
  };
  style_rules: {
    do_text: string;
    dont_text: string;
  };
}

function splitTopics(text: string): string[] {
  return text
    .split(/[,，、;；\n]/)
    .map((s) => s.trim())
    .filter(Boolean);
}

export default function PersonaPage({ profile, onChange, showToast }: Props) {
  const [form, setForm] = useState<PersonaForm | null>(null);
  const [locks, setLocks] = useState<string[]>([]);
  // v0.17.6（F-L4）：locks 的 ref 镜像——乐观切换与失败回滚都基于最新
  // 状态计算（闭包旧值在快速连点不同节时会互相抹掉对方的变更）
  const locksRef = useRef<string[]>(locks);
  locksRef.current = locks;
  const [versions, setVersions] = useState<PersonaVersion[]>([]);
  const [showVersions, setShowVersions] = useState(false);
  const [expanded, setExpanded] = useState<string>("");
  const [saving, setSaving] = useState(false);
  const [intimacy, setIntimacy] = useState<IntimacyState | null>(null);
  // v0.9.0：多人格目录（最多 8 个；切换/新建/重命名/删除）
  const [identities, setIdentities] = useState<PersonaIdentity[]>([]);
  const [activeId, setActiveId] = useState("");
  const [newName, setNewName] = useState("");
  const [idBusy, setIdBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      const [p, v] = await Promise.all([
        api.getPersona(),
        api.listPersonaVersions(),
      ]);
      setForm({
        // 显式构造表单形状（v0.17.7 F-L4③）：不再展开原 Persona 对象——
        // buildPatch 本就按 *_text 字段重建各节，多余字段（address_style、
        // no_memory_topics 等）从未被表单读取，展开只会污染类型。
        stable_traits: {
          ai_name: p.persona.stable_traits.ai_name,
          tone: p.persona.stable_traits.tone,
          humor_level: p.persona.stable_traits.humor_level,
          directness: p.persona.stable_traits.directness,
          empathy_style: p.persona.stable_traits.empathy_style,
        },
        user_preferences: {
          preferred_name: p.persona.user_preferences.preferred_name,
          disliked_topics_text: (p.persona.user_preferences.disliked_topics || []).join("、"),
          preferred_response_length: p.persona.user_preferences.preferred_response_length,
          advice_preference: p.persona.user_preferences.advice_preference,
        },
        boundaries: {
          forbidden_text: (p.persona.boundaries.forbidden_topics || []).join("、"),
          crisis_policy: p.persona.boundaries.crisis_policy,
        },
        style_rules: {
          do_text: (p.persona.style_rules.do || []).join("\n"),
          dont_text: (p.persona.style_rules.dont || []).join("\n"),
        },
      });
      setLocks(p.locked_fields || []);
      setVersions(v);
      // 同步 App 层 personaProfile：提议列表（采纳/忽略）由它驱动，
      // 打开页面与每次操作后都与后端对齐——避免展示陈旧提议
      // （已处理/属他人格的提议点击会 404「提议不存在」）
      onChange();
    } catch (e) {
      showToast("err", (e as Error).message);
    }
    // 亲密度只读展示：失败不影响人格页主体
    try {
      setIntimacy(await api.getIntimacy());
    } catch {
      setIntimacy(null);
    }
  }, [showToast, onChange]);

  useEffect(() => {
    load();
  }, [load]);

  // 多人格目录刷新（切换/新建/删除后都要重新拉）
  const refreshIdentities = useCallback(async () => {
    try {
      const r = await api.listIdentities();
      setIdentities(r.identities);
      setActiveId(r.active_id);
    } catch {
      /* ignore */
    }
  }, []);

  useEffect(() => {
    refreshIdentities();
  }, [refreshIdentities]);

  const persona = profile?.persona;

  // v0.17.7（F-L4③）：buildPatch 收进 useCallback（依赖 form/persona）——
  // dirty useMemo 得以列全依赖并删除 react-hooks/exhaustive-deps 抑制；
  // save 亦复用同一稳定引用。
  const buildPatch = useCallback((): Record<string, unknown> => {
    if (!form || !persona) return {};
    const patch: Record<string, unknown> = {};
    const st = form.stable_traits;
    const stOrig = persona.stable_traits;
    if (
      st.ai_name !== stOrig.ai_name ||
      st.tone !== stOrig.tone ||
      Number(st.humor_level) !== stOrig.humor_level ||
      Number(st.directness) !== stOrig.directness ||
      st.empathy_style !== stOrig.empathy_style
    ) {
      patch.stable_traits = {
        ai_name: st.ai_name, tone: st.tone,
        humor_level: Number(st.humor_level), directness: Number(st.directness),
        empathy_style: st.empathy_style,
      };
    }
    const up = form.user_preferences;
    const upOrig = persona.user_preferences;
    const upTopics = splitTopics(up.disliked_topics_text || "");
    if (
      up.preferred_name !== upOrig.preferred_name ||
      up.preferred_response_length !== upOrig.preferred_response_length ||
      up.advice_preference !== upOrig.advice_preference ||
      JSON.stringify(upTopics) !== JSON.stringify(upOrig.disliked_topics || [])
    ) {
      patch.user_preferences = {
        preferred_name: up.preferred_name,
        disliked_topics: upTopics,
        preferred_response_length: up.preferred_response_length,
        advice_preference: up.advice_preference,
      };
    }
    const bd = form.boundaries;
    const bdTopics = splitTopics(bd.forbidden_text || "");
    if (
      JSON.stringify(bdTopics) !== JSON.stringify(persona.boundaries.forbidden_topics || []) ||
      bd.crisis_policy !== persona.boundaries.crisis_policy
    ) {
      patch.boundaries = {
        forbidden_topics: bdTopics, crisis_policy: bd.crisis_policy,
      };
    }
    const sr = form.style_rules;
    const doList = (sr.do_text || "").split("\n").map((s) => s.trim()).filter(Boolean);
    const dontList = (sr.dont_text || "").split("\n").map((s) => s.trim()).filter(Boolean);
    if (
      JSON.stringify(doList) !== JSON.stringify(persona.style_rules.do || []) ||
      JSON.stringify(dontList) !== JSON.stringify(persona.style_rules.dont || [])
    ) {
      patch.style_rules = { do: doList, dont: dontList };
    }
    return patch;
  }, [form, persona]);

  const dirty = useMemo(() => {
    if (!form || !persona) return false;
    try {
      return JSON.stringify(buildPatch()) !== "{}";
    } catch {
      return false;
    }
    // v0.17.7（F-L4③）：依赖已列全（buildPatch 随 form/persona 变化而
    // 重建），不再需要 react-hooks/exhaustive-deps 抑制。
  }, [buildPatch, form, persona]);

  const save = async () => {
    const patch = buildPatch();
    if (Object.keys(patch).length === 0) {
      showToast("ok", "没有需要保存的修改");
      return;
    }
    setSaving(true);
    try {
      const locked = new Set(locks);
      const blocked = Object.keys(patch).filter((k) => locked.has(k));
      if (blocked.length) {
        showToast("err", `以下已锁定节不会保存：${blocked.map((b) => SECTION_NAMES[b] || b).join("、")}`);
        const cleaned = Object.fromEntries(
          Object.entries(patch).filter(([k]) => !locked.has(k)),
        );
        if (!Object.keys(cleaned).length) { setSaving(false); return; }
        await api.patchPersona(cleaned);
      } else {
        await api.patchPersona(patch);
      }
      showToast("ok", "人格文件已更新（已写入版本历史）");
      await load();
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setSaving(false);
    }
  };

  const toggleLock = async (section: string) => {
    // v0.17.6（F-L4）：以 ref 读最新值并把乐观更新同步前移——同一帧内
    // 连点不同节也基于最新状态计算
    const cur = locksRef.current;
    const next = cur.includes(section)
      ? cur.filter((s) => s !== section)
      : [...cur, section];
    locksRef.current = next;
    setLocks(next);
    try {
      await api.setPersonaLocks(next);
      onChange();
    } catch (e) {
      showToast("err", (e as Error).message);
      // v0.17.6（F-L4）：函数式回滚——基于最新状态撤销本次切换，不抹掉
      // 期间其它节已成功/乐观的变更（闭包旧值回滚会互相覆盖）
      setLocks((prev) => {
        const restored = prev.includes(section)
          ? prev.filter((s) => s !== section)
          : [...prev, section];
        locksRef.current = restored;
        return restored;
      });
    }
  };

  // v0.17.6（F-L4）：AI 提议采纳/忽略防重入——双击会并发两次请求（第二次
  // 对已处理的提议会 404「提议不存在」，弹出误导错误）
  const [sugBusy, setSugBusy] = useState(false);

  const approveSug = async (id: string) => {
    if (sugBusy) return;
    setSugBusy(true);
    try {
      await api.approveSuggestion(id);
      showToast("ok", "已采纳该提议");
      await load();
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setSugBusy(false);
    }
  };

  const rejectSug = async (id: string) => {
    if (sugBusy) return;
    setSugBusy(true);
    try {
      await api.rejectSuggestion(id);
      showToast("ok", "已忽略该提议");
      await load();
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setSugBusy(false);
    }
  };

  const rollback = async (versionId: string, ver: number) => {
    if (!window.confirm(`回滚到版本 v${ver}？当前版本会保留在历史中。`)) return;
    try {
      await api.rollbackPersona(versionId);
      showToast("ok", `已回滚到 v${ver}`);
      await load();
    } catch (e) {
      showToast("err", (e as Error).message);
    }
  };

  // ── 多人格操作（v0.9.0）：新建 / 切换 / 重命名 / 删除 ──
  const createIdentity = async () => {
    const name = newName.trim();
    if (!name) return;
    if (identities.length >= 8) {
      showToast("err", "最多只能创建 8 个人格");
      return;
    }
    setIdBusy(true);
    try {
      const r = await api.createIdentity(name);
      setNewName("");
      showToast("ok", `已创建人格「${name}」并切换为当前使用`);
      setActiveId(r.identity.id);
      await load();
      await refreshIdentities();
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setIdBusy(false);
    }
  };

  const activateIdentity = async (id: string) => {
    if (id === activeId || idBusy) return;
    setIdBusy(true);
    try {
      await api.activateIdentity(id);
      const target = identities.find((x) => x.persona_id === id);
      showToast("ok", `已切换到「${target?.name || id}」`);
      setActiveId(id);
      await load();
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setIdBusy(false);
    }
  };

  const renameIdentity = async (item: PersonaIdentity) => {
    const name = window.prompt(`给「${item.name}」换个名字：`, item.name)?.trim();
    if (!name || name === item.name) return;
    try {
      await api.renameIdentity(item.persona_id, name);
      showToast("ok", `已重命名为「${name}」`);
      await refreshIdentities();
    } catch (e) {
      showToast("err", (e as Error).message);
    }
  };

  const deleteIdentity = async (item: PersonaIdentity) => {
    if (!window.confirm(
      `删除人格「${item.name}」？它的人格设定、记忆、聊天会话、亲密度与用户画像都将被物理清除（v0.12.0 级联删除，无残留）。此操作不可撤销。`,
    )) return;
    setIdBusy(true);
    try {
      const r = await api.deleteIdentity(item.persona_id);
      showToast("ok", `已删除「${item.name}」`);
      setActiveId(r.active_id);
      await load();
      await refreshIdentities();
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setIdBusy(false);
    }
  };

  // ── 人格卡导出/导入（v0.15.0）：换机/分享用，.memora 文件（JSON 内容）──
  const cardFileRef = useRef<HTMLInputElement>(null);

  const exportCard = async (item: PersonaIdentity) => {
    if (idBusy) return;
    setIdBusy(true);
    try {
      await api.exportPersonaCard(item.persona_id);
      showToast("ok", `已导出「${item.name}」的人格卡（.memora 文件）`);
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setIdBusy(false);
    }
  };

  const importCardFile = async (file: File) => {
    if (idBusy) return;
    setIdBusy(true);
    try {
      let card: unknown;
      try {
        card = JSON.parse(await file.text());
      } catch {
        showToast("err", "文件不是有效的 JSON，请选择 Memora 人格卡（.memora）文件");
        return;
      }
      const r = await api.importPersonaCard(card);
      showToast("ok", `已导入人格「${r.identity.name}」，可在列表中切换使用`);
      await refreshIdentities();
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setIdBusy(false);
    }
  };

  if (!form || !persona) {
    return (
      <div className="flex-1 flex items-center justify-center">
        <EmptyState icon="🎭" title="加载人格文件中…" />
      </div>
    );
  }

  const locked = (section: string) => locks.includes(section);
  const pending = profile?.pending || [];
  const st = form.stable_traits;
  const up = form.user_preferences;
  const bd = form.boundaries;
  const sr = form.style_rules;

  return (
    <div className="flex-1 overflow-y-auto">
      <div className="max-w-3xl mx-auto p-5 space-y-4">
        {/* 亲密度（自动评估，只读）— 放在最前，醒目展示 */}
        <div className="card !border-rose-900/40 bg-gradient-to-br from-rose-950/20 to-slate-950/40">
          <div className="flex items-center justify-between gap-3">
            <div className="min-w-0">
              <div className="text-sm font-semibold text-slate-200">亲密度</div>
              <div className="text-[11px] text-slate-500 mt-0.5">
                由 AI 根据最近聊天内容自动评估（-100 ~ +100），不可手动修改
              </div>
            </div>
            <div className="text-right shrink-0">
              {intimacy && intimacy.score !== null ? (
                <>
                  <span
                    className={`text-3xl font-bold font-mono ${
                      intimacy.score >= 0 ? "text-rose-400" : "text-slate-400"
                    }`}
                  >
                    {intimacy.score > 0 ? `+${intimacy.score}` : intimacy.score}
                  </span>
                  <div className="text-sm text-slate-300 mt-0.5">{intimacy.level}</div>
                </>
              ) : (
                <span className="text-sm text-slate-500">尚未评估</span>
              )}
            </div>
          </div>
          {intimacy && intimacy.score !== null && (
            <>
              {/* -100 ~ +100 刻度条与当前位置标记 */}
              <div className="relative mt-3 h-2 rounded-full bg-slate-800">
                <div className="absolute left-1/2 top-[-3px] h-[14px] w-px bg-slate-600" />
                <div
                  className="absolute top-[-4px] h-[16px] w-[3px] rounded-full bg-rose-400 shadow-[0_0_6px_rgba(251,113,133,0.8)]"
                  style={{
                    left: `calc(${(((intimacy.score + 100) / 200) * 100).toFixed(1)}% - 1.5px)`,
                  }}
                />
              </div>
              <div className="flex justify-between text-[10px] text-slate-600 mt-1 font-mono">
                <span>-100 疏远</span>
                <span>0</span>
                <span>+100 亲密</span>
              </div>
              <div className="text-xs text-slate-400 mt-2">
                {intimacy.reason || "（无评估说明）"}
                <span className="text-slate-600">
                  {" "}· 更新于 {formatTime(intimacy.updated_at || "")} · 累计评估 {intimacy.eval_count} 次
                </span>
              </div>
            </>
          )}
          {intimacy && intimacy.score === null && (
            <div className="text-xs text-slate-500 mt-2">
              聊过几轮后会自动评估并显示在这里；评估只看聊天内容，与消息条数无关。
            </div>
          )}
        </div>

        {/* 用户画像块（v0.7.0：聚合已确认记忆，确认后注入）
            v0.12.0：key 绑定激活人格——切换人格时强制重挂载重拉数据，
            画像卡不残留上一个人格的内容 */}
        <UserProfileCard key={activeId} showToast={showToast} />

        {/* 多人格管理（v0.9.0）：目录 / 切换 / 新建 / 重命名 / 删除 */}
        <div className="card">
          <SectionTitle
            title="我的分人格"
            desc={`最多 8 个，随时切换。每个分人格有独立的设定、记忆与亲密度。当前：${identities.find((x) => x.persona_id === activeId)?.name || "…"}（${identities.length}/8）`}
          />
          <div className="space-y-2">
            {identities.map((item) => {
              const active = item.persona_id === activeId;
              return (
                <div
                  key={item.persona_id}
                  className={`flex items-center gap-3 px-3 py-2.5 rounded-lg border transition-colors ${
                    active
                      ? "border-amber-700/60 bg-amber-950/20"
                      : "border-slate-800 bg-slate-950/50"
                  }`}
                >
                  <div className="flex-1 min-w-0">
                    <div className="text-sm text-slate-200 flex items-center gap-2">
                      <span className="truncate">{item.name}</span>
                      {active && <Badge color="amber">使用中</Badge>}
                    </div>
                    {item.pending_count > 0 && (
                      <div className="text-[11px] text-amber-500/80 mt-0.5">
                        有 {item.pending_count} 条待确认的 AI 提议
                      </div>
                    )}
                  </div>
                  {!active && (
                    <button
                      className="btn-primary !py-1 text-xs shrink-0"
                      disabled={idBusy}
                      onClick={() => activateIdentity(item.persona_id)}
                    >
                      切换
                    </button>
                  )}
                  <button
                    className="btn-ghost !py-1 text-xs shrink-0"
                    disabled={idBusy}
                    onClick={() => renameIdentity(item)}
                  >
                    重命名
                  </button>
                  <button
                    className="btn-ghost !py-1 text-xs shrink-0"
                    disabled={idBusy}
                    onClick={() => exportCard(item)}
                    title="导出人格卡（.memora 文件）：换机/分享用。含人格设定与用户偏好、记忆摘要，分享前请留意"
                  >
                    导出
                  </button>
                  {identities.length > 1 && (
                    <button
                      className="btn-ghost !py-1 text-xs shrink-0 !text-rose-400 hover:!text-rose-300"
                      disabled={idBusy}
                      onClick={() => deleteIdentity(item)}
                    >
                      删除
                    </button>
                  )}
                </div>
              );
            })}
            {/* 新建分人格 */}
            <div className="flex items-center gap-2 pt-1">
              <input
                className="input flex-1 !py-1.5 text-xs"
                value={newName}
                onChange={(e) => setNewName(e.target.value)}
                onKeyDown={(e) => {
                  // v0.17.1：中文 IME 上屏候选词的 Enter 不应触发创建（且会立即
                  // 激活新人格），加 isComposing 守卫。
                  if (e.key === "Enter" && !e.nativeEvent.isComposing) createIdentity();
                }}
                placeholder="新分人格的名字，例如：树洞模式 / 元气搭子"
                maxLength={20}
                disabled={idBusy || identities.length >= 8}
              />
              <button
                className="btn-ghost !py-1.5 text-xs shrink-0"
                disabled={idBusy || !newName.trim() || identities.length >= 8}
                onClick={createIdentity}
              >
                ＋ 新建
              </button>
              {/* 人格卡导入（v0.15.0）：.memora 文件 → 一律建为新人格 */}
              <button
                className="btn-ghost !py-1.5 text-xs shrink-0"
                disabled={idBusy || identities.length >= 8}
                onClick={() => cardFileRef.current?.click()}
                title="导入人格卡（.memora 文件）：会建为新人格，不影响现有人格"
              >
                📥 导入人格卡
              </button>
              <input
                ref={cardFileRef}
                type="file"
                accept=".memora,.json,application/json"
                className="hidden"
                onChange={(e) => {
                  const f = e.target.files?.[0];
                  e.target.value = ""; // 清空选择，允许重选同一文件
                  if (f) importCardFile(f);
                }}
              />
            </div>
            <div className="text-[11px] text-slate-600 leading-relaxed">
              人格卡含人格设定、用户偏好与记忆摘要，分享给他人前请留意内容；
              导入一律建为新人格，不覆盖现有数据，也不改变当前使用中的人格。
            </div>
            {identities.length >= 8 && (
              <div className="text-[11px] text-slate-600">
                已达上限 8 个，删除一个后才能新建。
              </div>
            )}
          </div>
        </div>

        {/* 头部 */}
        <div className="card">
          <SectionTitle
            title="人格卡"
            desc={`当前版本 v${persona.version} · 更新于 ${formatTime(persona.updated_at || "")}。锁定的节不会被 AI 自动修改；重要变更由你确认。`}
            right={
              <button className="btn-ghost text-xs" onClick={() => setShowVersions(!showVersions)}>
                {showVersions ? "收起历史" : `版本历史（${versions.length}）`}
              </button>
            }
          />
          {/* AI 提议 */}
          {pending.length > 0 && (
            <div className="space-y-2">
              <div className="text-xs text-amber-400 font-medium">
                AI 提议的更新（{pending.length}）— 采纳后才会生效
              </div>
              {pending.map((s) => (
                <div
                  key={s.id}
                  className="flex items-start gap-3 p-3 rounded-lg bg-amber-950/20 border border-amber-900/40"
                >
                  <div className="flex-1 min-w-0">
                    <div className="text-sm text-slate-200">
                      <span className="text-amber-400 font-mono text-xs">{s.field}</span>
                      {" → "}
                      <span className="break-all">{JSON.stringify(s.value)}</span>
                    </div>
                    <div className="text-xs text-slate-500 mt-1">
                      理由：{s.reason || "（未说明）"} · {formatTime(s.created_at)}
                    </div>
                  </div>
                  <Badge color={s.impact === "high" ? "rose" : s.impact === "medium" ? "amber" : "slate"}>
                    {IMPACT_LABEL[s.impact] || s.impact}
                  </Badge>
                  <div className="flex gap-1.5 shrink-0">
                    <button className="btn-primary !py-1 text-xs" disabled={sugBusy} onClick={() => approveSug(s.id)}>
                      采纳
                    </button>
                    <button className="btn-ghost !py-1 text-xs" disabled={sugBusy} onClick={() => rejectSug(s.id)}>
                      忽略
                    </button>
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>

        {/* 版本历史 */}
        {showVersions && (
          <div className="card space-y-2">
            <SectionTitle title="版本历史" desc="每次变更都有 diff 记录，可一键回滚。" />
            {versions.length === 0 && (
              <div className="text-xs text-slate-500">暂无历史版本</div>
            )}
            {versions.map((v) => (
              <div key={v.id} className="rounded-lg border border-slate-800 bg-slate-950/50">
                <div className="flex items-center gap-2 px-3 py-2">
                  <span className="text-xs font-mono text-amber-500">v{v.version}</span>
                  <span className="text-xs text-slate-300 flex-1 truncate">{v.reason}</span>
                  <span className="text-[10px] text-slate-600">
                    {v.operator === "system" ? "系统" : "用户"} · {formatTime(v.created_at)}
                  </span>
                  <button
                    className="text-[11px] text-slate-500 hover:text-slate-300 cursor-pointer px-1"
                    onClick={() => setExpanded(expanded === v.id ? "" : v.id)}
                  >
                    {expanded === v.id ? "收起" : `diff(${v.diff?.length ?? 0})`}
                  </button>
                  <button
                    className="btn-ghost !py-0.5 !px-2 text-[11px]"
                    onClick={() => rollback(v.id, v.version)}
                  >
                    回滚
                  </button>
                </div>
                {expanded === v.id && (
                  <div className="px-3 pb-2.5 space-y-1">
                    {(v.diff || []).length === 0 && (
                      <div className="text-[11px] text-slate-600">无字段变化</div>
                    )}
                    {(v.diff || []).map((d, i) => (
                      <div key={i} className="text-[11px] font-mono text-slate-400 break-all">
                        <span className="text-slate-500">{d.path}</span>：
                        <span className="text-rose-400/80">{JSON.stringify(d.old)}</span>
                        {" → "}
                        <span className="text-emerald-400/80">{JSON.stringify(d.new)}</span>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            ))}
          </div>
        )}

        {/* 稳定人格设定 */}
        <SectionCard
          section="stable_traits" title={SECTION_NAMES.stable_traits}
          desc="AI 的基本设定，变化最少。" locked={locked("stable_traits")}
          onToggleLock={() => toggleLock("stable_traits")}
        >
          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className="label">AI 的名字</label>
              <input className="input" disabled={locked("stable_traits")}
                value={st.ai_name} onChange={(e) => setForm({ ...form, stable_traits: { ...st, ai_name: e.target.value } })} />
            </div>
            <div>
              <label className="label">语气</label>
              <select className="input" disabled={locked("stable_traits")}
                value={st.tone} onChange={(e) => setForm({ ...form, stable_traits: { ...st, tone: e.target.value } })}>
                <option value="warm">温暖贴心</option>
                <option value="calm">沉稳可靠</option>
                <option value="playful">活泼开朗</option>
                <option value="concise">简洁直接</option>
              </select>
            </div>
            <div>
              <label className="label">幽默程度：{st.humor_level}/5</label>
              <input type="range" min={0} max={5} disabled={locked("stable_traits")}
                className="w-full accent-amber-600"
                value={st.humor_level} onChange={(e) => setForm({ ...form, stable_traits: { ...st, humor_level: e.target.value } })} />
            </div>
            <div>
              <label className="label">直接程度：{st.directness}/5</label>
              <input type="range" min={0} max={5} disabled={locked("stable_traits")}
                className="w-full accent-amber-600"
                value={st.directness} onChange={(e) => setForm({ ...form, stable_traits: { ...st, directness: e.target.value } })} />
            </div>
            <div className="col-span-2">
              <label className="label">共情方式</label>
              <select className="input" disabled={locked("stable_traits")}
                value={st.empathy_style} onChange={(e) => setForm({ ...form, stable_traits: { ...st, empathy_style: e.target.value } })}>
                <option value="validating">先验证情绪，再回应</option>
                <option value="balanced">情绪与实际建议平衡</option>
                <option value="practical">偏重实际建议</option>
              </select>
            </div>
          </div>
        </SectionCard>

        {/* 用户偏好 */}
        <SectionCard
          section="user_preferences" title={SECTION_NAMES.user_preferences}
          desc="你希望被怎么对待。" locked={locked("user_preferences")}
          onToggleLock={() => toggleLock("user_preferences")}
        >
          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className="label">喜欢的称呼</label>
              <input className="input" disabled={locked("user_preferences")}
                value={up.preferred_name} onChange={(e) => setForm({ ...form, user_preferences: { ...up, preferred_name: e.target.value } })}
                placeholder="例如：阿蓝" />
            </div>
            <div>
              <label className="label">回复长度</label>
              <select className="input" disabled={locked("user_preferences")}
                value={up.preferred_response_length} onChange={(e) => setForm({ ...form, user_preferences: { ...up, preferred_response_length: e.target.value } })}>
                <option value="short">简短（2-4 句）</option>
                <option value="medium">适中（一段左右）</option>
                <option value="long">详细（可分段）</option>
              </select>
            </div>
            <div className="col-span-2">
              <label className="label">建议策略</label>
              <select className="input" disabled={locked("user_preferences")}
                value={up.advice_preference} onChange={(e) => setForm({ ...form, user_preferences: { ...up, advice_preference: e.target.value } })}>
                <option value="listen_first">先倾听，我要建议时再说</option>
                <option value="advice_when_asked">我问的时候可以给建议</option>
              </select>
            </div>
            <div className="col-span-2">
              <label className="label">不喜欢的话题（用顿号或逗号分隔）</label>
              <input className="input" disabled={locked("user_preferences")}
                value={up.disliked_topics_text} onChange={(e) => setForm({ ...form, user_preferences: { ...up, disliked_topics_text: e.target.value } })}
                placeholder="例如：催婚、比较收入" />
            </div>
          </div>
        </SectionCard>

        {/* 记忆摘要（只读） */}
        <SectionCard
          section="memory_summary" title={SECTION_NAMES.memory_summary}
          desc="由已确认的记忆自动汇总，只读。可在「记忆」页管理来源。" locked={locked("memory_summary")}
          onToggleLock={() => toggleLock("memory_summary")}
        >
          <div className="space-y-2 text-xs">
            <SummaryList title="关键事实" items={persona.memory_summary?.key_facts || []} />
            <SummaryList title="近期事件" items={persona.memory_summary?.recent_events || []} />
            <SummaryList title="近期关注" items={persona.memory_summary?.active_concerns || []} />
          </div>
        </SectionCard>

        {/* 边界 */}
        <SectionCard
          section="boundaries" title={SECTION_NAMES.boundaries}
          desc="AI 的禁区。边界一旦设置，任何自动更新都不会绕过。" locked={locked("boundaries")}
          onToggleLock={() => toggleLock("boundaries")}
        >
          <div className="space-y-3">
            <div>
              <label className="label">禁止提及的话题（用顿号或逗号分隔）</label>
              <input className="input" disabled={locked("boundaries")}
                value={bd.forbidden_text} onChange={(e) => setForm({ ...form, boundaries: { ...bd, forbidden_text: e.target.value } })}
                placeholder="例如：我的体重、家庭收入" />
            </div>
            <div>
              <label className="label">危机策略</label>
              <select className="input" disabled={locked("boundaries")}
                value={bd.crisis_policy} onChange={(e) => setForm({ ...form, boundaries: { ...bd, crisis_policy: e.target.value } })}>
                <option value="standard">标准（识别危机并转介资源）</option>
                <option value="strict">严格（模板优先，最低自由度）</option>
              </select>
            </div>
          </div>
        </SectionCard>

        {/* 回复风格 */}
        <SectionCard
          section="style_rules" title={SECTION_NAMES.style_rules}
          desc="每行一条规则。" locked={locked("style_rules")}
          onToggleLock={() => toggleLock("style_rules")}
        >
          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className="label">要做 ✅</label>
              <textarea className="input resize-none font-normal" rows={5} disabled={locked("style_rules")}
                value={sr.do_text} onChange={(e) => setForm({ ...form, style_rules: { ...sr, do_text: e.target.value } })} />
            </div>
            <div>
              <label className="label">不要做 🚫</label>
              <textarea className="input resize-none font-normal" rows={5} disabled={locked("style_rules")}
                value={sr.dont_text} onChange={(e) => setForm({ ...form, style_rules: { ...sr, dont_text: e.target.value } })} />
            </div>
          </div>
        </SectionCard>

        {/* 保存条 */}
        <div className="sticky bottom-0 -mx-5 px-5 py-3 bg-slate-950/90 backdrop-blur border-t border-slate-800 flex items-center justify-between">
          <div className="text-xs text-slate-500">
            {dirty ? "有未保存的修改" : "所有修改已保存"}
          </div>
          <div className="flex gap-2">
            <button className="btn-ghost" onClick={load} disabled={saving}>
              放弃修改
            </button>
            <button className="btn-primary" onClick={save} disabled={saving || !dirty}>
              {saving ? "保存中…" : "保存人格卡"}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

function SectionCard({
  title, desc, locked: isLocked, onToggleLock, children,
}: {
  section: string;
  title: string;
  desc?: string;
  locked: boolean;
  onToggleLock: () => void;
  children: React.ReactNode;
}) {
  return (
    <div className={`card ${isLocked ? "opacity-80" : ""}`}>
      <SectionTitle
        title={title}
        desc={desc}
        right={
          <button
            onClick={onToggleLock}
            title={isLocked ? "已锁定：AI 不会自动修改，点击解锁" : "点击锁定：禁止任何自动修改"}
            className={`text-lg cursor-pointer select-none ${isLocked ? "" : "opacity-40 hover:opacity-80"}`}
          >
            {isLocked ? "🔒" : "🔓"}
          </button>
        }
      />
      {children}
    </div>
  );
}

function SummaryList({ title, items }: { title: string; items: string[] }) {
  return (
    <div>
      <div className="text-slate-500 mb-1">{title}</div>
      {items.length === 0 ? (
        <div className="text-slate-700">（空）</div>
      ) : (
        <ul className="space-y-0.5">
          {items.map((item, i) => (
            <li key={i} className="text-slate-300">· {item}</li>
          ))}
        </ul>
      )}
    </div>
  );
}
