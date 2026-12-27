# Memora — 聊天陪伴式 AI 工具

[![CI](https://github.com/shuangqiao999/Memora/actions/workflows/ci.yml/badge.svg)](https://github.com/shuangqiao999/Memora/actions/workflows/ci.yml)

**记得住，但守边界；懂你，但不操控你。**

Memora 是一款以**长期记忆**与**动态人格**为核心的情感陪伴型聊天工具，面向中文用户，本地优先、隐私可控。提供 Windows 桌面版（Tauri 2 原生壳）与可选的 QQ 机器人接入。依据《聊天陪伴式 AI 工具设计架构书》v0.1 实现 MVP（审查与落地决策见 [`设计书审查报告.md`](设计书审查报告.md)）。

---

## 核心特性

| 特性 | 说明 |
|------|------|
| 🧠 长期记忆 | 规则 + 模型双路抽取记忆卡片（事实/偏好/事件/情绪/关系/边界六类），带来源、置信度、敏感级别与原话引用；**AI 提议、用户确认**后才参与对话（可选「自动确认」免逐条点击；**敏感、边界与冲突类永远需人工确认**，且入库前对候选文本做规则二次兜底重扫——模型误标类型也不豁免）；与已有记忆矛盾的新记忆标为「冲突待裁决」，由你选择 **合并/覆盖/并存**；规则路自动记下的记忆显示「自动记住」徽标、可随时删除撤销；候选 14 天未确认转入「已过期」视图，可恢复（重计 14 天）或彻底删除；边界记忆永不衰减、永不过期；记忆页支持关键词搜索记忆内容与原话，并提供「临期优先」排序、批量确认/删除与高置信候选「建议采纳」标记（分层运营） |
| 🌐 记忆作用域 | 每条记忆可标记「全局」（所有会话可参考）或「仅本会话」（只在来源会话生效，不跨会话串扰）；记忆页一键切换，并展示作用域/来源分布统计（多少跨会话生效、多少由规则自动记住） |
| 🕶️ 无痕会话 | 会话可标记无痕：**不读、也不写**长期记忆（聊天记录仍按留存策略保存）；切换无痕时锁定抽取位点——**无痕期间的消息切回后也不补抽**（全局「不记忆模式」关闭期间同理）；删除会话时可选级联清理其名下「仅本会话」记忆 |
| 🕸️ 记忆图谱 | 3D 力导向可视化（react-force-graph-3d）：节点 = 已确认记忆（按类型着色、连接数定大小）；边分双轨——相似度边（Embedding 余弦 KNN，零成本）+ LLM 关系边（可选、持久化） |
| 🔍 混合检索 | 字面打分 + sqlite-vec 向量索引，RRF 融合；KNN 自适应过采样（可见结果不足时倍增、10× 封顶）保证极端作用域占比下全局记忆仍被召回；向量化后台异步进行，未配置 Embedding 或服务不可用时**自动降级为纯字面检索**；聊天页可展开「检索解释面板」，逐条查看本轮记忆被召回的原因（字面命中/语义召回/双路融合） |
| 🎭 人格文件 | 结构化关系配置（非模型参数）：稳定特质、用户偏好、边界、风格规则；**可编辑、可锁定、可版本化、可一键回滚**；AI 提议变更、用户采纳 |
| 🎭 多人格 | 最多 **8 个分人格**，各自独立的人格设定、记忆、亲密度与 AI 提议；「人格」页新建 / 重命名 / 一键切换 / 删除（最后一个人格不可删，删除激活人格自动回落）；备份导入时的人格作为独立新人格导入、不覆盖现有设定 |
| 💞 自动亲密度 | 每轮聊天后由 LLM 审查最近聊天内容打分（-100 ~ +100，**只看内容、与消息条数无关**），数值与关系状态文字存入数据库并**编译进系统提示词**（AI 语气随关系自然调整）；单次评估相对当前值最多变动 ±10、显示值取最近 3 次评估移动平均——关系渐进呈现、不随单轮跳变；人格页顶部与聊天页顶部同步展示；**只读、不可手动修改**；无痕会话与不记忆模式不评估 |
| 👤 用户画像 | 「人格」页从「全局 + 已确认 + 非敏感」记忆中聚合生成画像（沟通偏好/常聊话题/关系节奏/明确边界/不喜欢的方式五类），**AI 只提议：候选不注入，你确认后才生效注入**；每条带来源记忆、可展开追溯，可编辑/关闭/删除；来源记忆被删除/禁用/改作用域/过期时自动失效（stale）停注入；生成结果经敏感词/诊断标签/绝对化推断二次过滤；**不做心理诊断与人格标签推断**、未成年人不生成、无痕会话与不记忆模式不读不写、危机模板优先、当前消息永远优先于画像；随整体导出一并导出、一键彻底删除一并清空 |
| 🔒 用户可控 | 不记忆模式、无痕会话、留存期限、不记忆话题、逐条查看/编辑/禁用/删除记忆、整体导出（导出前明示明文警示）、**从备份导入（按 ID 合并不覆盖，本机密钥重新加密）**、一键彻底删除、审计日志（不记录记忆正文）；后台任务失败自动有界重试，超限转「死信」挂起，可在隐私页人工重试或丢弃（错误详情脱敏落库） |
| 🛡 安全兜底 | 中文危机关键词识别（高/中两档）、模板优先回复、心理援助热线转介（12356 等）、未成年人保护、依赖风险标记；可选 **LLM 语义安检**（识别换说法表达的危机信号，只升级不降级，失败自动回退关键词安检） |
| 🔐 本地加密 | 消息内容与记忆正文/原话均 AES-256-GCM 字段级加密存储于本机 SQLite（WAL），密钥本地生成；运行日志统一对手机号/身份证号/银行卡号/邮箱等 PII 打码、QQ 消息正文不落日志；记忆页搜索为解密后内存过滤（1000 条 P95 < 300ms，实测基准测试覆盖）；密钥不可用时窗口顶部红色警示横幅提示（数据可能明文落库）并引导修复；「隐私」页提供「数据备份」引导卡片（定期导出 JSON，防硬盘故障/误删） |
| 💬 多入口共用 | 桌面原生窗口 + QQ 官方机器人（群聊 @ / 私聊），人格、记忆、作用域与安全策略两端完全共用 |
| 💌 主动关心 | 可选开启：距上次聊天超过设定时长（2~48 小时）且无待办任务时，AI 在你**最近聊天的会话**里主动问候一句（不新开会话；桌面弹托盘通知、QQ 经机器人推送）；无痕会话与不记忆模式不触发；LLM 故障自动有界重试、超限转死信，不丢消息 |
| 🔊 语音朗读 | AI 回复一键朗读：Windows 系统自带语音（System.Speech）**完全离线合成**；音色可选、可试听；文本经编码传递防注入 |
| 🎤 语音输入 | 聊天页麦克风按钮语音听写：sherpa-onnx **本地离线识别**（模型随安装包分发，录音不出这台电脑），转写文本填入输入框可编辑后发送；QQ 语音消息**默认本地识别**（自动下载平台已转好的 WAV 后本机转写，仍不新增外发路径），本地不可用时回退平台原生转写；「隐私与设置」有总开关 |
| 🖼️ 图片理解 | 桌面聊天页与 QQ 机器人都能发图片：图片先由**聊天模型转成文字描述**再进入对话（安检/记忆/人格照常生效），**原图不保存**；「隐私与设置」有总开关，关闭后图片被忽略并明示告知 |
| 🔎 聊天体验 | 全局消息搜索（跨全部会话检索原文、点击直达会话）· 最后一条回复可**重新生成**（旧回复软删除不重复落库）· 会话可导出 **Markdown** 文件纪念分享 |
| 🔌 模型可替换 | OpenAI 兼容适配层：DeepSeek / Kimi / 智谱 / 阿里云百炼 / 硅基流动 / 火山 / 千帆 / 混元 / OpenAI / Ollama / LM Studio / 自定义 |

**非目标**（设计书 §1.3）：不做心理治疗或医疗诊断；不鼓励以 AI 替代真实人际关系；不将数据用于广告或售卖。

---

## 架构

```
React 19 + TypeScript + Tailwind 4 / Vite 8（全中文界面：聊天/记忆/图谱/人格/隐私/设置；图谱页懒加载代码分割，首屏主包约 315KB。注：所有代码均在打包时写入本地安装包，懒加载仅指从本机后端延迟读取，**全程无需联网**）
        │  HTTP / SSE（开发走 Vite 代理，生产同源挂载；桌面版由 Tauri 窗口承载）
Python FastAPI 后端（模块化单体，绑定 127.0.0.1）
        │
        ├── api/          路由层（/api/v1/*，SSE 流式聊天）
        ├── bot/          QQ 机器人（qq-botpy WebSocket 长连接，独立线程 + 事件循环）
        ├── services/     业务层
        │     ├── orchestrator     回复编排（设计书 §9 全流程）
        │     ├── memory_service   记忆抽取/混合检索（字面+向量 RRF）/确认流/冲突裁决/衰减/作用域
        │     ├── graph_service    记忆图谱（相似度 + LLM 关系双轨边）
        │     ├── persona_service  人格编译/版本/回滚/锁定/AI 提议
        │     ├── profile_service  用户画像（聚合生成/二次过滤/确认生效/失效）
        │     ├── session_service  会话/上下文/滚动摘要/留存清理/无痕会话
        │     ├── safety           危机识别/模板回复/转介资源/LLM 语义安检（可选）
        │     ├── proactive_service 主动关心（按间隔巡检，写入最近会话+托盘通知/QQ 推送）
        │     ├── worker           后台任务（outbox + asyncio：抽取/摘要/人格/向量化/图谱/亲密度/画像/主动关心）
        │     └── container        服务容器（单一装配点；含备份导入/导出合并语义）
        ├── storage/      SQLite 存储层（字段级加密透明化）+ sqlite-vec 向量索引
        │                 （sessions/messages/memories/persona/分人格目录/用户画像/关系边/任务/审计/设置）
        └── core/         providers（模型适配）/ llm_client / embeddings / crypto / rules / prompts / tts（系统语音）/ asr（sherpa-onnx 本地语音识别）/ logmask（日志脱敏）
```

聊天主流程（设计书 §9）：

```
用户消息 → 安全前置检查（关键词；可选 LLM 语义安检补漏检，只升级不降级）
→ 会话上下文加载（无痕会话跳过记忆）
→ 记忆检索（按作用域过滤）→ 人格编译 → Prompt 组装
→ 模型流式调用 → 后置安全检查 → 消息落库（加密）
→ 异步：记忆增量抽取（无痕会话跳过）/ 会话摘要 / 人格候选更新
```

---

## 快速开始

### 前置依赖

- Python ≥ 3.11
- Node.js ≥ 20（前端开发/构建）
- 任一 OpenAI 兼容模型服务（云端 API 或本地 Ollama / LM Studio）

### 启动后端

```bash
pip install -e .
python run.py          # API 服务：http://127.0.0.1:8700（接口文档 /api/docs，热重载）
# 或安装后的命令行入口（无热重载）：memora
```

### 启动前端（开发模式）

```bash
cd apps/memora
npm install
npm run dev            # http://localhost:5173（/api 自动代理到后端）
```

### 生产构建（单端口）

```bash
cd apps/memora && npm run build
# 构建产物 apps/memora/dist 存在时，后端自动挂载静态前端：
python run.py          # 直接访问 http://127.0.0.1:8700
```

### 首次使用

1. 打开界面 →「设置」页选择供应商、填写地址/Key/模型 →「测试连接」→「保存配置」；
   可选：在「语义检索（混合检索）」卡片配置 Embedding 模型，开启语义召回；
2. 回到「聊天」页完成首次引导（称呼、AI 名字、语气）；
3. 开始聊天。抽取的记忆会出现在「记忆」页等待你确认。

内置供应商预设（填 Key 即用）：DeepSeek 深度求索、Kimi 月之暗面、智谱 AI GLM、阿里云百炼、硅基流动、火山引擎·豆包、百度千帆、腾讯混元、OpenAI、Ollama（本地，免 Key）、LM Studio（本地，免 Key）、自定义 OpenAI 兼容。

---

## 记忆图谱

「图谱」页，3D 力导向布局（拖拽旋转/缩放，悬浮查看记忆摘要）：

- **节点** = 已确认且未过期的记忆：按六类着色、按连接数定大小。
- **边双轨**：
  - *相似度边*（默认、零成本）：复用 Embedding 向量索引逐节点余弦 KNN，距离 ≤ 阈值即连边、权重 = 1 − 距离；查询时即时计算、不落库，记忆确认并回填向量后自动出现；
  - *LLM 关系边*（可选、消耗 token）：设置开启后，记忆确认时由模型判断与已有记忆的明确关联并持久化；图谱页可手动「重建关系边」。
- 未配置 Embedding 时相似度边自动为空，节点与 LLM 关系边仍正常展示，不影响聊天主流程。

## QQ 机器人（可选）

接入 QQ 开放平台官方机器人（qq-botpy，WebSocket 长连接）：

1. 到 QQ 开放平台（q.qq.com/bot）创建应用并开启机器人，在「开发设置」勾选「群聊并接收 @ 消息」与「C2C 并接收私信消息」两个意图；
2. 「设置」页「QQ 机器人」卡片填入 App ID / App Secret，「测试凭据」通过后勾选启用并保存；
3. 把机器人拉进 QQ 群后 @机器人 即可对话，也可直接私聊。

- 会话映射确定化：每个群 / 每个私聊用户对应一个独立会话（`qqg_`/`qqc_` + 哈希），记忆与上下文长期延续；
- 人格、记忆、作用域、安全策略与桌面端完全共用；长回复按 1500 字自动分片发送；
- **图片与语音消息（v0.10.0）**：用户发来的图片自动下载并由聊天模型转成文字描述后进入对话（原图不保存，受「图片理解」开关约束，单条消息最多理解 3 张、8MB 上限）；语音消息优先使用 QQ 平台原生转写文本（`asr_refer_text`，不下载音频）；视频/文件明示暂不支持——绝不静默忽略；
- **QQ 语音本地识别（v0.11.0，默认通道）**：语音消息默认下载平台已转好的 WAV（`voice_wav_url`，语音本就上传在 QQ 服务器，不新增外发路径）→ 本机 sherpa-onnx 离线识别 → 转写文本注入对话；本地不可用/失败自动回退平台原生转写（`asr_refer_text`）；受「本地语音识别」开关约束（关闭后直接走平台转写）；都没有才降级为请用户用文字补充；
- botpy 为延迟导入依赖：未安装只影响 QQ 功能，主程序照常运行；
- 机器人需能访问公网；Memora 没运行时机器人同步离线。

## 记忆作用域与无痕会话

- **记忆作用域**：每条记忆带作用域——「全局」（默认，所有会话可参考）/「仅本会话」（只在抽取它的会话生效，不出现在其他会话，含 QQ 群聊/私聊）。检索双路（字面 + 向量）均按会话过滤；记忆页一键「改为仅本会话 / 改为全局」（带审计记录）。
- **无痕会话**：聊天页会话列表悬停点 🔕 设为无痕——本会话不读取、也不写入长期记忆（聊天记录仍按留存策略正常保存）；点 🔔 恢复；无痕会话顶部有横幅提示，QQ 端同样生效。
- **删除会话**：会话消息随之删除；若该会话名下有「仅本会话」记忆，确认框会提示条数并可一并级联清理（**全局记忆始终保留**）。

---

## 打包 Windows 桌面版

桌面版 = Tauri 2 壳（WebView2 原生窗口 + 系统托盘 + 单实例）+ PyInstaller 打包的本地服务（sidecar，静默拉起、无黑窗口）：

```powershell
# 1. 构建前端 → apps\memora\dist（打进后端包与桌面壳）
cd apps\memora; npm install; npm run build; cd ..\..

# 2. 生成桌面图标（首次）
python packaging\make_app_icons.py

# 3. 下载语音识别模型（v0.11.0，~78MB；已下载则自动跳过）
python packaging\fetch_asr_model.py

# 4. PyInstaller 构建后端 → dist-package\Memora\
pyinstaller packaging\Memora.spec --noconfirm --distpath dist-package

# 5. 后端复制进 Tauri 资源目录（改名 memora-backend.exe）
New-Item -ItemType Directory -Force apps\memora\src-tauri\resources\memora-backend
Copy-Item dist-package\Memora\* apps\memora\src-tauri\resources\memora-backend\ -Recurse -Force
Rename-Item apps\memora\src-tauri\resources\memora-backend\Memora.exe memora-backend.exe

# 6. 构建桌面安装程序（NSIS）
cd apps\memora; npm run tauri -- build
# 产物：src-tauri\target\release\bundle\nsis\Memora_0.9.0_x64-setup.exe
```

便携版（免安装）：把 `src-tauri\target\release\memora.exe`、`packaging\使用说明.txt` 与 `memora-backend\` 目录（第 4 步产物）放在同一目录压缩为 zip 即可。

桌面版行为：
- 双击桌面图标「Memora 记忆伴侣」直接打开原生窗口，无需浏览器、无控制台黑窗；
- 点 × 最小化到系统托盘，托盘菜单可「显示窗口 / 退出」；
- 本地服务由壳以 sidecar 方式静默拉起；壳退出时经 Windows Job Object 自动回收后端（杜绝孤儿进程占用 8700）；
- 正式构建内置**后端健康看门狗**：每 15 秒探测本地服务，连续 3 次失败自动重启（最多连续 5 次防风暴），界面自动重新连接；诊断见 launcher.log；
- 重复启动自动聚焦已有窗口（单实例）；启动诊断日志在 `%LOCALAPPDATA%\Memora\logs\launcher.log`；
- 「设置」页「关于与更新」卡片可检查 GitHub Releases 上的新版本：已是最新则提示；发现新版本显示版本号与下载地址（一键复制）；升级不丢失数据（数据库与加密密钥保留在 `%LOCALAPPDATA%\Memora`）；
- 用户数据保存在 `%LOCALAPPDATA%\Memora\`（可用 `MEMORA_DATA_DIR` 覆盖）；
- 卸载默认保留数据，卸载向导勾选「删除应用数据」才会一并删除；静默卸载（`/S`）默认保留。

## 测试

```bash
pip install -e ".[dev]"
pytest                 # 455 项：安全/语义安检/规则/记忆（含冲突裁决）/作用域与无痕/人格（含多人格）/亲密度（含平滑限幅）/用户画像（含删除后重生成与预算余量回归）/编排/图谱/混合检索（含检索解释）/QQ 机器人（含图片语音附件、本地识别优先、SDK 字段补丁、媒体不落盘与表情标记解析）/日志脱敏/任务死信/记忆质量基线/API/token 鉴权/llm_client（含空输出扩预算重试）/备份导入/全局搜索/重新生成/主动关心（最近会话投递与 QQ 推送）/TTS/Markdown 导出/图片理解/本地语音识别（含内存释放回归）
ruff check src tests scripts   # lint 零容忍门禁（CI 同步执行）
mypy                        # 类型检查（storage / crypto / llm_client / vision / asr 严格模式，CI 同步执行）
```

## API 一览（/api/v1）

| 分组 | 端点 |
|------|------|
| 会话 | `GET/POST /sessions` · `GET/DELETE /sessions/{id}`（DELETE 支持 `?delete_memories=true` 级联）· `DELETE /sessions/{id}/messages/{mid}` · `PATCH /sessions/{id}/memory`（无痕开关）· `GET /sessions/{id}/export`（导出 Markdown） |
| 聊天 | `POST /chat/stream`（SSE：meta/image/memory/delta/notice/done 事件；支持 `regenerate` 重新生成最后一条回复、`image` 传 base64 data URL 图片理解） |
| 消息搜索 | `GET /messages/search?q=&limit=`（跨全部会话原文检索，附来源会话标题） |
| 记忆 | `GET /memories`（「仅本会话」记忆附来源会话标题）· `PATCH /memories/{id}`（内容/作用域）· `POST /memories/{id}/confirm` · `POST /memories/{id}/disable` · `DELETE /memories/{id}` · `POST /memories/{id}/restore` · `POST /memories/{id}/purge` · `POST /memories/{id}/resolve-conflict`（merge/overwrite/coexist）· `POST /memory/reindex` |
| 图谱 | `GET /graph` · `POST /graph/rebuild-relations` |
| 人格 | `GET/PATCH /persona`（附当前激活分人格信息）· `GET /persona/versions` · `POST /persona/rollback` · `POST /persona/locks` · `POST /persona/suggestions/{id}/approve\|reject` · `GET/POST /persona/identities`（分人格目录/新建）· `PATCH /persona/identities/{id}`（重命名）· `POST /persona/identities/{id}/activate`（切换）· `DELETE /persona/identities/{id}`（删除，最后一个人格拒删） |
| 亲密度 | `GET /intimacy`（当前值，只读）· `GET /intimacy/history`（评估历史）——LLM 按最近聊天内容自动评估，无写入接口 |
| 用户画像 | `GET /profile`（画像 + 分项 + 来源追溯）· `POST /profile/generate`（生成候选）· `POST /profile/confirm`（确认生效）· `PATCH /profile`（编辑摘要/分项/删除分项）· `POST /profile/disable`（关闭停注入）· `DELETE /profile`（物理删除） |
| 隐私 | `GET/PATCH /settings`（memory_enabled / retention_days / no_memory_topics / proactive_enabled / proactive_interval_hours / tts_voice / vision_enabled / asr_enabled 等）· `GET /audit` · `POST /data/export` · `POST /data/import`（备份合并不覆盖导入）· `POST /data/delete` |
| 模型配置 | `GET /config/providers` · `GET/POST /config/llm` · `POST /config/llm/test` · `GET/POST /config/embedding` · `POST /config/embedding/test` · `POST /config/models` |
| QQ 机器人 | `GET/POST /config/qq` · `POST /config/qq/test` |
| 语音朗读 | `GET /tts/voices`（系统语音包列表）· `POST /tts/speak`（System.Speech 本地合成，离线） |
| 语音识别 | `GET /asr/status`（组件与模型是否就绪）· `POST /asr`（WAV 原始字节 → 识别文本；sherpa-onnx 本机识别，录音不出本机） |
| 主动关心 | `GET /proactive/last`（最近一条主动关心时间戳；桌面壳轮询弹托盘通知，鉴权豁免） |
| 其他 | `GET /health` · `GET /stats`（附 `jobs_pending`/`jobs_dead` 计数）· `GET /safety/resources` · `POST /safety/report` |
| 后台任务 | `GET /jobs/dead`（死信列表）· `POST /jobs/{id}/retry`（人工重试）· `DELETE /jobs/{id}`（丢弃死信） |

> 桌面版安全：`/api/v1/*` 强制本地 token 鉴权——`X-Memora-Token` 请求头，token 启动时随机生成、不落盘（前端页面自动携带），防止本机其他程序越权读写；`/api/v1/health` 与接口文档豁免；开发模式（vite 代理）豁免。

---

## 数据与隐私

- 数据目录：源码运行在项目 `data/`；桌面版在 `%LOCALAPPDATA%\Memora\`（均可用 `MEMORA_DATA_DIR` 覆盖）。
- 内容：`memora.db`（SQLite WAL；消息与记忆内容/原话均 AES-256-GCM 字段级加密）、`secret.key`（加密密钥，本地生成）、`memora_config.json`（模型与 QQ 机器人配置，含 API Key，仅本机可读）。
- 数据流向披露（完整清单见下表）：每轮检索命中的记忆内容会注入系统提示词，发送给你配置的**聊天模型**；发送的图片会转成文字描述后发送给同一家聊天模型服务商（**原图不保存**，可用「图片理解」开关关闭）；开启语义检索时，记忆正文还会发送到 **Embedding 服务**做向量化（向量与原文仅存本机）。
- 「不记忆话题」指含相关话题的记忆卡片**不入库**；开启「模型辅助抽取」时对话原文仍会发送给模型做抽取，过滤发生在抽取结果入库前。
- 导出文件为明文 JSON（含聊天记录、记忆内容、人格档案、用户画像与亲密度历史）：文件开头附带 `privacy_notice` 明文警示声明，前端导出前弹确认框提醒（请妥善保管）；「一键彻底删除」会同时清空用户画像（含版本历史）。
- 「隐私」页提供：留存期限设置、不记忆话题、审计日志、整体导出、**从备份导入（按 ID 合并不覆盖，本机密钥重新加密）**、一键彻底删除，以及「数据备份」引导卡片（Memora 不做静默云备份——所有数据只在你手里，建议定期导出 JSON 防硬盘故障/误删）。
- 卸载默认不删除数据；仅卸载向导勾选「删除应用数据」或手动删除数据目录才会清除。

### 数据流向表（全部外发路径）

| # | 数据路径 | 触发条件 | 外发内容 | 去向 |
|---|---------|---------|---------|------|
| 1 | 聊天回复 | 每轮聊天 | 会话上下文（近期消息 + 滚动摘要）+ 命中记忆正文 + 人格档案 | 配置的**聊天模型**服务商 |
| 2 | 图片理解 | 发送图片（桌面/QQ）且开启「图片理解」 | 图片内容（转文字描述用；与聊天文字同一家服务商） | 配置的**聊天模型**服务商 |
| 3 | LLM 语义安检 | 开启「语义安检」 | 用户消息（截断 1200 字） | 配置的**聊天模型**服务商 |
| 4 | 记忆模型抽取 | 开启「模型辅助抽取」 | 对话 transcript（最近 4000 字截断） | 配置的**聊天模型**服务商 |
| 5 | 会话摘要 | 消息数达阈值 | 近期对话 transcript | 配置的**聊天模型**服务商 |
| 6 | 人格更新提议 | 开启「AI 人格提议」 | 新记忆（≤8 条：类型/正文/置信度）+ 人格摘录（特质/偏好/边界） | 配置的**聊天模型**服务商 |
| 7 | 亲密度评估 | 每轮聊天后（无痕/不记忆模式除外） | 最近聊天窗口 transcript | 配置的**聊天模型**服务商 |
| 8 | 主动关心 | 开启「主动关心」且到达间隔（无痕/不记忆模式除外） | 会话摘要上下文 | 配置的**聊天模型**服务商 |
| 9 | 用户画像生成 | 人格页手动点「生成画像」 | 过滤后的「全局 + 已确认 + 非敏感」记忆条目（≤40 条，不含原始聊天） | 配置的**聊天模型**服务商 |
| 10 | 图谱关系边 | 开启「LLM 关系边」 | 记忆卡片正文（新记忆 ≤64 条 + 候选池摘要） | 配置的**聊天模型**服务商 |
| 11 | 语义检索向量化 | 配置 Embedding 服务 | 检索查询（每轮）+ 记忆正文（回填/编辑/确认时） | **Embedding 服务**（向量仅存本机） |
| 12 | QQ 机器人 | 启用 QQ 接入 | 聊天消息与回复（含图片附件的下载链接请求） | **腾讯 QQ 开放平台**服务器（botpy 中转） |
| 13 | 更新检查 | 「设置」页手动点「检查更新」 | 仅请求 GitHub Releases 最新版本号（不含任何用户数据；GitHub 可见网络地址） | **GitHub** |

> 说明：未配置模型/Embedding 时，第 1~11 条外发路径全部静默跳过（纯本地运行，无数据出本机；QQ 接入除外）。语音朗读使用 Windows 系统本地语音，不外发任何数据。语音听写（🎤）与 QQ 语音本地识别兜底均由 sherpa-onnx 在**本机离线完成**——录音/音频文件不出这台电脑、不产生新的外发路径（QQ 兜底仅从 QQ 服务器下载平台已转好的语音 WAV，属既有数据路径）。Embedding「连接测试」仅发送固定文本，不含用户数据。
>
> **媒体不落盘**：录音、语音音频与图片文件**全程不落盘**——前端录音/选图在内存中编码，后端下载与识别/图片理解全部走内存字节流（流式读取、大小上限、即时转写），处理完成即随字节对象丢弃，任何环节都不写临时文件；入库的只有转写/描述**文字**（照常加密存储）。内存中的媒体字节在函数返回后即被释放（真模型 30 轮压测 RSS 零漂移，`scripts/asr_memory_stress.py` 可复验），无累积泄漏。有自动化回归测试保证（数据目录文件集合处理前后一致 + tracemalloc 回基线）。

## 目录结构

```
Memora/
├── 情感陪伴设计书.md        产品设计架构书（输入）
├── 设计书审查报告.md        审查意见与 MVP 落地决策
├── pyproject.toml / run.py  Python 工程（hatchling）
├── uv.lock                 依赖锁文件（uv sync --extra dev --frozen 可复现安装）
├── CHANGELOG.md            版本历史（v0.1.0 起）
├── docs/RELEASE.md         发布流程与代码签名集成文档
├── scripts/                版本号同步与一致性检查脚本
├── .github/workflows/      CI（后端 ruff+mypy+pytest / 前端 tsc+vite build）
├── src/memora/              后端源码
│   ├── api/                 FastAPI 路由
│   ├── bot/                 QQ 机器人（qq-botpy 长连接）
│   ├── services/            业务服务（编排/记忆/图谱/人格/会话/安全/任务）
│   ├── storage/             SQLite 存储 + sqlite-vec 向量索引
│   ├── core/                模型适配/加密/规则/提示词
│   └── data/                危机关键词与转介资源（JSON，可更新）
├── apps/memora/             React 前端（Vite + Tailwind，全中文）
│   └── src-tauri/           Tauri 桌面壳（Rust：窗口/托盘/sidecar 生命周期管理）
├── packaging/               打包脚本（PyInstaller spec、图标生成、使用说明）
└── tests/                   pytest 测试（385 项）
```

## 路线图（设计书 §15）

- **阶段 1（当前 MVP）**：聊天、记忆卡片、人格文件、隐私控制、危机识别 ✅
- **阶段 2 信任增强**：混合检索（语义检索）✅ · 记忆图谱 ✅ · 记忆作用域与无痕会话 ✅ · QQ 机器人 ✅ · 记忆冲突处理（合并/覆盖/并存裁决）✅ · 检索解释（召回原因可查）✅ · 候选分层运营（临期优先/批量管理）✅ · 任务死信人工处置 ✅ · 记忆质量离线基线 ✅ · 用户画像（聚合已确认记忆、确认后生效）✅；人格版本 diff 可视化、导出删除自动化（规划中）
- **阶段 3 体验增强**：关系节奏 ✅（自动亲密度）· 主动关怀（可控）✅ · 图片理解（桌面 + QQ，原图不保存）✅ · QQ 语音转写接入 ✅ · 桌面端语音输入（本地离线识别）✅ · QQ 语音本地识别兜底 ✅ · 多模型路由（规划中）
- **阶段 4 规模化**：多租户与合规审计（Tauri 桌面壳已完成 ✅；向量检索已并入阶段 2 完成 ✅）

## 免责声明

Memora 是聊天陪伴工具，不是医疗服务，不能替代专业心理援助。如遇心理危机，请拨打全国统一心理援助热线 **12356** 或前往就近医院精神科；紧急情况下拨打 **110 / 120**。