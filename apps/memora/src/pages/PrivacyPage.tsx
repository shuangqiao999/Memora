import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api";
import type { AuditEvent, BackupItem, DeadJob, ImportReport, PrivacySettings } from "../types";
import { Badge, SectionTitle, Toggle, formatTime } from "../components";

interface Props {
  settings: PrivacySettings | null;
  onSettingsChange: () => void;
  showToast: (kind: "ok" | "err", text: string) => void;
}

// 后台任务类型 → 中文标签（死信区展示用，v0.6.0）
const JOB_LABEL: Record<string, string> = {
  extract: "记忆抽取", summarize: "会话摘要", persona_eval: "人格评估",
  embed_memory: "记忆向量化", embed_backfill: "向量回填",
  graph_extract: "图谱关系抽取", intimacy_eval: "亲密度评估",
  profile_generate: "用户画像生成", proactive: "主动关心",
};

// 从对象中挑出指定键组成补丁（v0.17.6 F-L5 失败回滚用：只回滚本次改动
// 涉及的键，不触碰其它字段——含用户正在编辑的未提交输入）
function pickPartial<K extends keyof PrivacySettings>(
  obj: PrivacySettings,
  keys: K[],
): Partial<PrivacySettings> {
  const out: Partial<PrivacySettings> = {};
  for (const k of keys) out[k] = obj[k];
  return out;
}

export default function PrivacyPage({
  settings, onSettingsChange, showToast,
}: Props) {
  const [form, setForm] = useState<PrivacySettings | null>(null);
  const [topicInput, setTopicInput] = useState("");
  const [events, setEvents] = useState<AuditEvent[]>([]);
  const [auditTotal, setAuditTotal] = useState(0);
  const [showDeleteModal, setShowDeleteModal] = useState(false);
  // v0.9.0：从备份文件导入（合并不覆盖）+ 导入报告展示
  const [importReport, setImportReport] = useState<ImportReport | null>(null);
  const [importing, setImporting] = useState(false);
  const fileRef = useRef<HTMLInputElement>(null);
  const [deleteText, setDeleteText] = useState("");
  const [deleting, setDeleting] = useState(false);
  // v0.16.0：定时自动备份（本机 backups 目录）——清单与手动触发
  const [backups, setBackups] = useState<BackupItem[]>([]);
  const [backingUp, setBackingUp] = useState(false);

  const loadBackups = useCallback(async () => {
    try {
      const data = await api.listBackups();
      setBackups(data.backups);
    } catch {
      /* ignore：备份清单为辅助信息，失败静默 */
    }
  }, []);

  // 服务端内容的基准快照（区分「心跳轮询送来引用变但内容未变的对象」
  // 与「服务端真变了」；v0.17.6 F-L5）
  const serverSnapRef = useRef("");

  useEffect(() => {
    if (!settings) return;
    const snap = JSON.stringify(settings);
    // v0.17.6（F-L5）：App 有 15s 心跳轮询 refreshSettings，每次送来新的
    // settings 对象；内容未变（仅引用变）时不重置 form——此前无条件重置
    // 会把用户编辑中的未提交输入（如正在输入的留存天数）每 15s 抹掉一次。
    // 内容真变了才跟随重置；且用户编辑中（form 与服务端基准不一致）时
    // 即使内容变了也保留本地表单，等待其提交/还原（不打断输入）
    if (snap === serverSnapRef.current) return;
    const userEditing = form !== null && JSON.stringify(form) !== serverSnapRef.current;
    serverSnapRef.current = snap; // 基准始终跟踪服务端内容
    if (userEditing) return;
    setForm({ ...settings });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [settings]);

  const loadAudit = useCallback(async () => {
    try {
      const data = await api.listAudit(50);
      setEvents(data.events);
      setAuditTotal(data.total);
    } catch {
      /* ignore */
    }
  }, []);

  // 死信任务（v0.6.0）：重试超限挂起的后台任务，人工重试或丢弃
  const [deadJobs, setDeadJobs] = useState<DeadJob[]>([]);
  const loadDead = useCallback(async () => {
    try {
      const data = await api.listDeadJobs();
      setDeadJobs(data.dead_letters);
    } catch {
      /* ignore */
    }
  }, []);

  useEffect(() => {
    loadAudit();
    loadDead();
    loadBackups();
  }, [loadAudit, loadDead, loadBackups]);

  const retryDead = async (id: string) => {
    try {
      await api.retryDeadJob(id);
      showToast("ok", "死信任务已重新排队执行");
      loadDead();
    } catch (e) {
      showToast("err", (e as Error).message);
    }
  };

  const discardDead = async (id: string) => {
    try {
      await api.discardDeadJob(id);
      showToast("ok", "死信任务已丢弃");
      loadDead();
    } catch (e) {
      showToast("err", (e as Error).message);
    }
  };

  const patch = async (partial: Partial<PrivacySettings>, okMsg: string) => {
    if (!form) return;
    // v0.17.6（F-L5）：记录调用时的表单快照，失败时只回滚本次 partial
    // 涉及的键——闭包整体回滚（setForm(form)）在连续快速修改两个开关时，
    // 首个失败的回滚会把第二个的乐观更新一并抹掉
    const before = form;
    const next = { ...form, ...partial };
    setForm(next);
    try {
      await api.patchSettings(partial);
      onSettingsChange();
      showToast("ok", okMsg);
      loadAudit();
    } catch (e) {
      const rollback = pickPartial(
        before, Object.keys(partial) as (keyof PrivacySettings)[],
      );
      setForm((cur) => (cur ? { ...cur, ...rollback } : cur));
      showToast("err", (e as Error).message);
    }
  };

  const addTopic = () => {
    const t = topicInput.trim();
    if (!t || !form) return;
    if (form.no_memory_topics.includes(t)) {
      setTopicInput("");
      return;
    }
    patch({ no_memory_topics: [...form.no_memory_topics, t] }, "已加入不记忆话题");
    setTopicInput("");
  };

  const removeTopic = (t: string) => {
    if (!form) return;
    patch(
      { no_memory_topics: form.no_memory_topics.filter((x) => x !== t) },
      "已移除",
    );
  };

  const doExport = async () => {
    // 明文导出明示（v0.5.0）：导出前弹窗提醒文件未加密
    if (!window.confirm(
      "导出文件为明文 JSON（含聊天记录、记忆内容、人格档案与用户画像，未加密），"
      + "请妥善保管。确定继续导出吗？",
    )) {
      return;
    }
    try {
      await api.exportData();
      showToast("ok", "数据已导出为 JSON 文件");
      loadAudit();
    } catch (e) {
      showToast("err", (e as Error).message);
    }
  };

  // v0.9.0：从备份 JSON 导入（按 ID 合并，本地已有的不覆盖）
  const pickImportFile = () => fileRef.current?.click();

  const doImportFile = async (file: File) => {
    setImporting(true);
    try {
      const text = await file.text();
      let data: unknown;
      try {
        data = JSON.parse(text);
      } catch {
        showToast("err", "文件不是有效的 JSON，无法导入");
        return;
      }
      if (!window.confirm(
        "即将从备份文件导入数据（合并不覆盖）：本机已存在的会话/消息/记忆会跳过，"
        + "人格将作为新的分人格导入。确定继续吗？",
      )) {
        return;
      }
      const res = await api.importData(data);
      setImportReport(res.report);
      showToast("ok", "备份导入完成，详见下方报告");
      loadAudit();
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setImporting(false);
      if (fileRef.current) fileRef.current.value = "";
    }
  };

  // v0.16.0：手动触发本机备份（与定时自动备份同一实现）
  const doBackupNow = async () => {
    setBackingUp(true);
    try {
      const res = await api.createBackup();
      showToast("ok", `已生成本机备份（${formatSize(res.size)}）`);
      loadBackups();
      loadAudit();
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setBackingUp(false);
    }
  };

  // v0.16.0：从本机备份恢复（合并语义，与「从备份导入」一致）
  const doRestoreBackup = async (b: BackupItem) => {
    if (!window.confirm(
      `即将从备份「${formatTime(b.created_at)}」恢复数据（合并不覆盖）：`
      + "本机已存在的会话/消息/记忆会跳过，人格将作为新的分人格导入。确定继续吗？",
    )) {
      return;
    }
    try {
      const res = await api.restoreBackup(b.name);
      setImportReport(res.report);
      showToast("ok", "备份恢复完成，详见上方报告");
      loadAudit();
    } catch (e) {
      showToast("err", (e as Error).message);
    }
  };

  const doDeleteBackup = async (b: BackupItem) => {
    if (!window.confirm(`确定删除备份「${formatTime(b.created_at)}」？此操作不可恢复。`)) {
      return;
    }
    try {
      await api.deleteBackup(b.name);
      showToast("ok", "备份已删除");
      loadBackups();
      loadAudit();
    } catch (e) {
      showToast("err", (e as Error).message);
    }
  };

  const doDelete = async () => {
    setDeleting(true);
    try {
      const res = await api.deleteAllData(deleteText);
      showToast("ok", `已删除：会话 ${res.wiped.sessions ?? 0} 个、记忆 ${res.wiped.memories ?? 0} 条`);
      setShowDeleteModal(false);
      setDeleteText("");
      onSettingsChange();
      loadAudit();
      loadBackups();
    } catch (e) {
      showToast("err", (e as Error).message);
    } finally {
      setDeleting(false);
    }
  };

  if (!form) {
    return <div className="flex-1 flex items-center justify-center text-sm text-slate-500">加载中…</div>;
  }

  return (
    <div className="flex-1 overflow-y-auto">
      <div className="max-w-3xl mx-auto p-5 space-y-4">
        {/* 记忆控制 */}
        <div className="card space-y-3">
          <SectionTitle
            title="记忆控制"
            desc="决定 AI 能记住什么。关闭后进入「不记忆模式」，聊天内容不留存长期记忆。"
          />
          <SettingRow
            label="长期记忆"
            desc="从对话中抽取记忆卡片，经你确认后参与对话"
          >
            <Toggle
              checked={form.memory_enabled}
              onChange={(v) => patch({ memory_enabled: v }, v ? "长期记忆已开启" : "已进入不记忆模式")}
            />
          </SettingRow>
          <SettingRow
            label="模型辅助抽取"
            desc="允许调用所选模型抽取记忆（规则抽取不受此开关影响）"
          >
            <Toggle
              checked={form.extraction_llm}
              onChange={(v) => patch({ extraction_llm: v }, "设置已保存")}
            />
          </SettingRow>
          <SettingRow
            label="图片理解"
            desc={
              "开启后，你发送的图片会先由聊天模型转成文字描述，再进入对话——" +
              "图片会发送给你配置的聊天模型服务商（与聊天文字同一家，不是新增服务商），" +
              "原图不会保存在本机。QQ 机器人收到的图片同样按此开关处理；" +
              "关闭后图片将被忽略。选本地模型（如 Ollama 视觉模型）即可全本地理解。"
            }
          >
            <Toggle
              checked={form.vision_enabled}
              onChange={(v) =>
                patch(
                  { vision_enabled: v },
                  v ? "图片理解已开启" : "图片理解已关闭：图片将被忽略",
                )
              }
            />
          </SettingRow>
          <SettingRow
            label="本地语音识别"
            desc={
              "开启后：聊天框的麦克风按钮可语音听写（识别完全在本机完成，" +
              "录音不出这台电脑）；QQ 机器人收到没有文字转写的语音时，" +
              "也会尝试下载后在本机识别。关闭后麦克风按钮停用、QQ 语音将被忽略。"
            }
          >
            <Toggle
              checked={form.asr_enabled}
              onChange={(v) =>
                patch(
                  { asr_enabled: v },
                  v ? "本地语音识别已开启" : "本地语音识别已关闭",
                )
              }
            />
          </SettingRow>
          <SettingRow
            label="自动确认新记忆"
            desc={
              "开启后，新抽取的非敏感记忆直接生效、不再逐条手动确认（省去点击）。" +
              "敏感内容（健康、财务、身份等）与边界规则（你要求不再提及的话题）" +
              "始终需要人工确认，此开关不能豁免。" +
              "抽错的内容仍可随时到「记忆」页禁用或删除。"
            }
          >
            <Toggle
              checked={form.memory_auto_confirm}
              onChange={(v) =>
                patch({ memory_auto_confirm: v },
                  v ? "新记忆将自动确认生效" : "新记忆恢复逐条确认")
              }
            />
          </SettingRow>
          <SettingRow
            label="AI 人格提议"
            desc="允许 AI 根据新记忆提出人格卡更新建议（仍需你逐条确认）"
          >
            <Toggle
              checked={form.persona_llm_suggest}
              onChange={(v) => patch({ persona_llm_suggest: v }, "设置已保存")}
            />
          </SettingRow>
        </div>

        {/* 安全护栏 */}
        <div className="card space-y-3">
          <SectionTitle
            title="安全护栏"
            desc="危机关键词安检始终在本地生效；以下增强项为可选。"
          />
          <SettingRow
            label="LLM 语义安检"
            desc={
              "调用所选模型对每条消息做语义级安全判断，识别换说法表达的危机信号" +
              "（隐喻、委婉表达等关键词漏检的情况）。只升级不降级，判断失败自动回退关键词安检。" +
              "会消耗 token，并让每条回复多等几秒。"
            }
          >
            <Toggle
              checked={form.safety_llm_check}
              onChange={(v) =>
                patch({ safety_llm_check: v }, v ? "LLM 语义安检已开启" : "LLM 语义安检已关闭")
              }
            />
          </SettingRow>
        </div>

        {/* 数据留存 */}
        <div className="card space-y-3">
          <SectionTitle
            title="数据留存"
            desc="原始聊天消息的本地留存期限；会话摘要长期保留（脱敏）。"
          />
          <SettingRow label="原始消息留存天数" desc="0 表示聊天后立即清除原始消息，仅保留摘要">
            <input
              type="number"
              min={0}
              max={365}
              className="input !w-28 text-center"
              value={form.retention_days}
              onChange={(e) =>
                setForm({ ...form, retention_days: Number(e.target.value) })
              }
              onBlur={() => {
                const days = Math.max(0, Math.min(365, Number(form.retention_days) || 0));
                if (days !== settings?.retention_days) {
                  patch({ retention_days: days }, `留存期已设为 ${days} 天`);
                }
              }}
            />
          </SettingRow>
          <div>
            <label className="label">不记忆的话题（含这些话题的记忆卡片不会入库）</label>
            <div className="flex flex-wrap gap-1.5 mb-2">
              {form.no_memory_topics.map((t) => (
                <span
                  key={t}
                  className="tag bg-slate-800 text-slate-300 gap-1.5"
                >
                  {t}
                  <button
                    onClick={() => removeTopic(t)}
                    className="text-slate-500 hover:text-rose-400 cursor-pointer"
                  >
                    ✕
                  </button>
                </span>
              ))}
              {form.no_memory_topics.length === 0 && (
                <span className="text-xs text-slate-600">暂未设置</span>
              )}
            </div>
            <div className="flex gap-2">
              <input
                className="input flex-1"
                value={topicInput}
                onChange={(e) => setTopicInput(e.target.value)}
                onKeyDown={(e) => e.key === "Enter" && !e.nativeEvent.isComposing && addTopic()}
                placeholder="输入话题后回车添加"
              />
              <button className="btn-ghost" onClick={addTopic}>
                添加
              </button>
            </div>
            <p className="text-[11px] text-slate-600 mt-1.5">
              说明：过滤发生在抽取结果入库前——「不落库」不等于「不发送」。
              开启「模型辅助抽取」时，对话原文仍会发送给所选模型用于抽取，
              只是命中话题的记忆不会保存。
            </p>
          </div>
        </div>

        {/* 导出与删除 */}
        <div className="card space-y-3">
          <SectionTitle
            title="数据导出与删除"
            desc="你的数据完全属于你：可整体导出为 JSON，也可一键彻底删除。"
          />
          <div className="flex gap-2 flex-wrap">
            <button className="btn-ghost" onClick={doExport}>
              ⬇ 导出全部数据
            </button>
            <button
              className="btn-ghost"
              disabled={importing}
              onClick={pickImportFile}
              title="选择之前导出的 JSON 备份文件，按 ID 合并导入（不覆盖本机数据）"
            >
              {importing ? "导入中…" : "⬆ 从备份导入"}
            </button>
            <input
              ref={fileRef}
              type="file"
              accept="application/json,.json"
              className="hidden"
              onChange={(e) => {
                const f = e.target.files?.[0];
                if (f) doImportFile(f);
              }}
            />
            <button
              className="btn-danger"
              onClick={() => {
                setShowDeleteModal(true);
                setDeleteText("");
              }}
            >
              🗑 删除全部数据
            </button>
          </div>
          <div className="text-[11px] text-slate-600">
            导出内容：会话、消息（解密后明文，请妥善保管）、记忆、人格文件、用户画像、审计日志；
            文件开头附带明文警示声明（privacy_notice）。
            导入为「合并不覆盖」：本机已存在的条目跳过，消息/记忆用本机密钥重新加密；
            删除操作不可恢复，仅保留一条删除审计记录。
          </div>
          {/* 导入报告（v0.9.0） */}
          {importReport && (
            <div className="rounded-lg border border-slate-800 bg-slate-950/60 p-3 space-y-1.5">
              <div className="text-xs font-medium text-slate-300">
                最近一次导入报告
                <button
                  className="ml-2 text-slate-600 hover:text-slate-400 cursor-pointer"
                  onClick={() => setImportReport(null)}
                >
                  收起 ✕
                </button>
              </div>
              <div className="grid grid-cols-2 gap-x-4 gap-y-1 text-[11px] text-slate-400">
                <div>会话：新增 {importReport.sessions.imported}，跳过 {importReport.sessions.skipped}</div>
                <div>消息：新增 {importReport.messages.imported}，跳过 {importReport.messages.skipped}</div>
                <div>记忆：新增 {importReport.memories.imported}，跳过 {importReport.memories.skipped}</div>
                <div>亲密度记录：{importReport.intimacy_evals} 条</div>
                <div>设置项：覆盖 {importReport.settings} 项</div>
                <div>人格：{importReport.persona}</div>
                <div>用户画像：{importReport.user_profile}（不导入）</div>
                <div>审计日志：{importReport.audit_events}（不导入）</div>
              </div>
            </div>
          )}
        </div>

        {/* 定时自动备份（v0.16.0；由 v0.8.0 手动引导升级） */}
        <div className="card space-y-3">
          <SectionTitle
            title="数据备份"
            desc="Memora 不做静默云备份——所有数据只在你手里。可开启定时自动备份（存本机 backups 目录），或手动导出 JSON 异地保存。"
          />
          <SettingRow
            label="定时自动备份"
            desc="按选定间隔把全部数据导出为 JSON，存入本机 backups 目录（明文，与手动导出一致）；超出保留份数自动清理最旧。"
          >
            <Toggle
              checked={!!form?.auto_backup_enabled}
              onChange={(v) => patch(
                { auto_backup_enabled: v },
                v ? "已开启定时自动备份" : "已关闭定时自动备份",
              )}
            />
          </SettingRow>
          {form?.auto_backup_enabled && (
            <div className="grid grid-cols-2 gap-3">
              <div>
                <label className="label">备份间隔</label>
                <select
                  className="input"
                  value={form.auto_backup_interval_hours}
                  onChange={(e) => patch(
                    { auto_backup_interval_hours: Number(e.target.value) },
                    "备份间隔已更新",
                  )}
                >
                  <option value={6}>每 6 小时</option>
                  <option value={12}>每 12 小时</option>
                  <option value={24}>每天</option>
                  <option value={72}>每 3 天</option>
                  <option value={168}>每周</option>
                </select>
              </div>
              <div>
                <label className="label">保留份数</label>
                <select
                  className="input"
                  value={form.auto_backup_keep}
                  onChange={(e) => patch(
                    { auto_backup_keep: Number(e.target.value) },
                    "保留份数已更新",
                  )}
                >
                  <option value={3}>保留最近 3 份</option>
                  <option value={7}>保留最近 7 份</option>
                  <option value={14}>保留最近 14 份</option>
                  <option value={30}>保留最近 30 份</option>
                </select>
              </div>
            </div>
          )}
          <div className="flex gap-2 flex-wrap">
            <button className="btn-ghost" disabled={backingUp} onClick={doBackupNow}>
              {backingUp ? "备份中…" : "💾 立即备份"}
            </button>
            <button className="btn-ghost" onClick={loadBackups}>
              刷新清单
            </button>
          </div>
          {backups.length > 0 ? (
            <div className="space-y-1">
              <div className="text-[11px] text-slate-500">
                本机备份（{backups.length} 份，新→旧）：
              </div>
              {backups.map((b) => (
                <div
                  key={b.name}
                  className="flex items-center gap-2 px-2 py-1.5 rounded-lg bg-slate-950/60 text-xs"
                >
                  <span className="text-slate-400 flex-1">
                    {formatTime(b.created_at)} · {formatSize(b.size)}
                  </span>
                  <button
                    className="text-amber-400 hover:text-amber-300 cursor-pointer shrink-0"
                    onClick={() => doRestoreBackup(b)}
                    title="合并恢复（不覆盖本机新数据）"
                  >
                    恢复
                  </button>
                  <button
                    className="text-rose-400 hover:text-rose-300 cursor-pointer shrink-0"
                    onClick={() => doDeleteBackup(b)}
                  >
                    删除
                  </button>
                </div>
              ))}
            </div>
          ) : (
            <div className="text-[11px] text-slate-600">
              暂无本机备份；点「立即备份」或开启定时自动备份。
            </div>
          )}
          <ul className="text-xs text-slate-400 space-y-1.5 leading-relaxed list-disc pl-4">
            <li>
              数据目录：<code className="text-slate-300">%LOCALAPPDATA%\Memora</code>
              （数据库 + 加密密钥 + 配置 + 备份）；卸载默认保留，勾选「删除应用数据」才会清除。
            </li>
            <li>
              异地副本：自动备份只存本机；想防硬盘故障，请用上方「导出全部数据」
              存到网盘或移动硬盘，换机或误删后用「从备份导入」合并恢复。
            </li>
            <li>「删除全部数据」会同时清除本机备份文件（隐私一致性）。</li>
          </ul>
        </div>

        {/* 审计日志 */}
        <div className="card">
          <SectionTitle
            title="审计日志"
            desc={`记录所有关键操作（共 ${auditTotal} 条），可追溯、不可悄悄更改。`}
            right={
              <button className="btn-ghost text-xs" onClick={loadAudit}>
                刷新
              </button>
            }
          />
          <div className="space-y-1 max-h-80 overflow-y-auto">
            {events.length === 0 && (
              <div className="text-xs text-slate-600 py-4 text-center">暂无记录</div>
            )}
            {events.map((ev) => (
              <div
                key={ev.id}
                className="flex items-start gap-2.5 px-2 py-1.5 rounded-lg hover:bg-slate-800/40 text-xs"
              >
                <span className="text-slate-600 font-mono shrink-0 mt-px">
                  {formatTime(ev.created_at)}
                </span>
                <Badge
                  color={
                    ev.event_type.startsWith("safety") ? "rose"
                      : ev.event_type.startsWith("data") ? "violet"
                      : ev.event_type.startsWith("memory") ? "amber"
                      : "slate"
                  }
                >
                  {ev.label}
                </Badge>
                <span className="text-slate-500 truncate flex-1">
                  {summarizeDetail(ev.detail)}
                </span>
              </div>
            ))}
          </div>
        </div>

        {/* 后台任务死信（v0.6.0）：重试超限挂起，人工处置 */}
        {deadJobs.length > 0 && (
          <div className="card">
            <SectionTitle
              title="后台任务异常（死信）"
              desc={`有 ${deadJobs.length} 个后台任务多次失败、超过重试上限已挂起（不影响聊天）；可重试或丢弃。`}
              right={
                <button className="btn-ghost text-xs" onClick={loadDead}>
                  刷新
                </button>
              }
            />
            <div className="space-y-1.5">
              {deadJobs.map((j) => (
                <div
                  key={j.id}
                  className="flex items-start gap-2.5 px-2 py-1.5 rounded-lg hover:bg-slate-800/40 text-xs"
                >
                  <span className="text-slate-600 font-mono shrink-0 mt-px">
                    {formatTime(j.updated_at)}
                  </span>
                  <Badge color="rose">
                    {JOB_LABEL[j.kind] || j.kind}
                  </Badge>
                  <span className="text-slate-500 flex-1 break-all">
                    {j.error || "无错误详情"}（已重试 {j.attempts} 次）
                  </span>
                  <button
                    className="btn-ghost !py-0.5 text-xs shrink-0"
                    onClick={() => retryDead(j.id)}
                  >
                    重试
                  </button>
                  <button
                    className="btn-danger !py-0.5 text-xs shrink-0"
                    onClick={() => discardDead(j.id)}
                  >
                    丢弃
                  </button>
                </div>
              ))}
            </div>
          </div>
        )}
      </div>

      {/* 删除确认弹窗 */}
      {showDeleteModal && (
        <div className="fixed inset-0 z-40 bg-black/70 flex items-center justify-center p-4">
          <div className="card w-full max-w-md space-y-4 border-rose-900/60">
            <div>
              <h2 className="text-base font-semibold text-rose-300">
                删除全部数据？
              </h2>
              <p className="text-xs text-slate-400 mt-2 leading-relaxed">
                这将永久删除本机保存的所有会话、消息、记忆、人格文件、用户画像
                与本机备份文件，
                且<span className="text-rose-400 font-medium">不可恢复</span>。
                模型供应商侧的数据不受本操作影响。
              </p>
            </div>
            <div>
              <label className="label">
                请输入「删除」以确认
              </label>
              <input
                className="input"
                value={deleteText}
                onChange={(e) => setDeleteText(e.target.value)}
                placeholder="删除"
              />
            </div>
            <div className="flex justify-end gap-2">
              <button className="btn-ghost" onClick={() => setShowDeleteModal(false)}>
                取消
              </button>
              <button
                className="btn-danger"
                disabled={deleteText.trim() !== "删除" || deleting}
                onClick={doDelete}
              >
                {deleting ? "删除中…" : "确认删除"}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

function SettingRow({
  label, desc, children,
}: {
  label: string;
  desc?: string;
  children: React.ReactNode;
}) {
  return (
    <div className="flex items-center justify-between gap-4">
      <div className="min-w-0">
        <div className="text-sm text-slate-200">{label}</div>
        {desc && <div className="text-[11px] text-slate-500 mt-0.5">{desc}</div>}
      </div>
      {children}
    </div>
  );
}

function summarizeDetail(detail: Record<string, unknown>): string {
  if (!detail || Object.keys(detail).length === 0) return "";
  const parts: string[] = [];
  for (const [k, v] of Object.entries(detail)) {
    if (typeof v === "string" && v) parts.push(`${k}: ${v.slice(0, 40)}`);
    else if (typeof v === "number" || typeof v === "boolean") parts.push(`${k}: ${v}`);
    else if (Array.isArray(v) && v.length) parts.push(`${k}: ${v.length} 项`);
  }
  return parts.join(" · ");
}

// 备份文件大小 humanize（v0.16.0）
function formatSize(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}
