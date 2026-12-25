# Memora — 聊天陪伴式 AI 工具

**记得住，但守边界；懂你，但不操控你。**

Memora 是一款以**长期记忆**与**动态人格**为核心的情感陪伴型聊天工具，面向中文用户，本地优先、隐私可控。依据《聊天陪伴式 AI 工具设计架构书》v0.1 实现 MVP（审查与落地决策见 [`设计书审查报告.md`](设计书审查报告.md)）。

---

## 核心特性

| 特性 | 说明 |
|------|------|
| 🧠 长期记忆 | 规则 + 模型双路抽取记忆卡片（事实/偏好/事件/情绪/关系/边界六类），带来源、置信度、敏感级别；**AI 提议、用户确认**后才参与对话 |
| 🎭 人格文件 | 结构化关系配置（非模型参数）：稳定特质、用户偏好、关系状态、边界、风格规则；**可编辑、可锁定、可版本化、可一键回滚** |
| 🔒 用户可控 | 不记忆模式、留存期限、不记忆话题、逐条查看/编辑/禁用/删除记忆、整体导出、一键彻底删除 |
| 🛡 安全兜底 | 中文危机关键词识别（高/中两档）、模板优先回复、心理援助热线转介（12356 等）、未成年人保护、依赖风险标记 |
| 🔐 本地加密 | 消息内容 AES-256-GCM 字段级加密存储于本机 SQLite（WAL），密钥本地生成 |
| 🔌 模型可替换 | OpenAI 兼容适配层：DeepSeek / Kimi / 智谱 / 通义 / 硅基流动 / 火山 / 千帆 / 混元 / OpenAI / Ollama / LM Studio / 自定义 |

**非目标**（设计书 §1.3）：不做心理治疗或医疗诊断；不鼓励以 AI 替代真实人际关系；不将数据用于广告或售卖。

---

## 架构

```
React + TypeScript + Tailwind（全中文界面）
        │  HTTP / SSE（开发走 Vite 代理，生产同源挂载）
Python FastAPI 后端（模块化单体，绑定 127.0.0.1）
        │
        ├── api/          路由层（/api/v1/*，SSE 流式聊天）
        ├── services/     业务层
        │     ├── orchestrator     回复编排（设计书 §9 全流程）
        │     ├── memory_service   记忆抽取/混合检索（字面+向量 RRF）/确认流/衰减
        │     ├── persona_service  人格编译/版本/回滚/锁定/AI 提议
        │     ├── session_service  会话/上下文/滚动摘要/留存清理
        │     ├── safety           危机识别/模板回复/转介资源
        │     ├── worker           后台任务（outbox + asyncio）
        │     └── container        服务容器（单一装配点）
        ├── storage/      SQLite 存储层（字段级加密透明化）+ sqlite-vec 向量索引
        └── core/         providers（模型适配）/ llm_client / embeddings / crypto / rules / prompts
```

聊天主流程（设计书 §9）：

```
用户消息 → 安全前置检查 → 会话上下文加载 → 记忆检索 → 人格编译
→ Prompt 组装 → 模型流式调用 → 后置安全检查 → 消息落库（加密）
→ 异步：记忆抽取 / 会话摘要 / 人格候选更新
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
python run.py          # API 服务：http://127.0.0.1:8700（接口文档 /api/docs）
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
2. 回到「聊天」页完成首次引导（称呼、AI 名字、语气）；
3. 开始聊天。抽取的记忆会出现在「记忆」页等待你确认。

---

## 打包 Windows 桌面版

桌面版 = Tauri 2 壳（WebView2 原生窗口 + 系统托盘 + 单实例）+ PyInstaller 打包的本地服务（sidecar，静默拉起、无黑窗口）：

```powershell
# 1. 构建前端 → apps\memora\dist（打进桌面壳）
cd apps\memora; npm install; npm run build; cd ..\..

# 2. 生成桌面图标（首次）
python packaging\make_app_icons.py

# 3. PyInstaller 构建后端 → dist-package\Memora\
pyinstaller packaging\Memora.spec --noconfirm --distpath dist-package --workpath build\pyinstaller

# 4. 后端复制进 Tauri 资源目录（改名 memora-backend.exe）
New-Item -ItemType Directory -Force apps\memora\src-tauri\resources\memora-backend
Copy-Item dist-package\Memora\* apps\memora\src-tauri\resources\memora-backend\ -Recurse -Force
Rename-Item apps\memora\src-tauri\resources\memora-backend\Memora.exe memora-backend.exe

# 5. 构建桌面安装程序（NSIS）
cd apps\memora; npm run tauri -- build
# 产物：src-tauri\target\release\bundle\nsis\Memora_0.1.0_x64-setup.exe
```

桌面版行为：
- 双击桌面图标「Memora 记忆伴侣」直接打开原生窗口，无需浏览器、无控制台黑窗；
- 点 × 最小化到系统托盘，托盘菜单可「显示窗口 / 退出」；
- 本地服务由壳以 sidecar 方式静默拉起；壳退出时经 Windows Job Object 自动回收后端（杜绝孤儿进程占用 8700）；
- 重复启动自动聚焦已有窗口（单实例）；启动诊断日志在 `%LOCALAPPDATA%\Memora\logs\launcher.log`；
- 用户数据保存在 `%LOCALAPPDATA%\Memora\`（可用 `MEMORA_DATA_DIR` 覆盖）；
- 卸载默认保留数据，卸载向导勾选「删除应用数据」才会一并删除；静默卸载（`/S`）默认保留。

## 测试

```bash
pip install -e ".[dev]"
pytest                  # 单元 + 集成测试（安全/规则/记忆/人格/编排/API）
```

---

## 数据与隐私

- 所有数据保存在本机 `data/` 目录：`memora.db`（SQLite WAL）、`secret.key`（加密密钥）、`memora_config.json`（模型配置，含 API Key，仅本机可读）。
- 消息内容以 AES-256-GCM 加密后入库；导出文件为明文 JSON（请妥善保管）。
- 「隐私」页提供：留存期限设置、不记忆话题、审计日志、整体导出、一键彻底删除。

## 目录结构

```
Memora/
├── 情感陪伴设计书.md        产品设计架构书（输入）
├── 设计书审查报告.md        审查意见与 MVP 落地决策
├── pyproject.toml / run.py  Python 工程（hatchling）
├── src/memora/              后端源码
│   ├── api/                 FastAPI 路由
│   ├── services/            业务服务
│   ├── storage/             SQLite 存储
│   ├── core/                模型适配/加密/规则/提示词
│   └── data/                危机关键词与转介资源（JSON，可更新）
├── apps/memora/             React 前端（Vite + Tailwind，全中文）
│   └── src-tauri/           Tauri 桌面壳（Rust：窗口/托盘/sidecar 生命周期管理）
├── packaging/               打包脚本（PyInstaller spec、图标生成、使用说明）
└── tests/                   pytest 测试
```

## 路线图（设计书 §15）

- **阶段 1（当前 MVP）**：聊天、记忆卡片、人格文件、隐私控制、危机识别 ✅
- **阶段 2 信任增强**：记忆冲突处理、人格版本 diff 可视化、导出删除自动化；混合检索（语义检索）已提前在本版本完成 ✅
- **阶段 3 体验增强**：关系节奏、情绪基线、主动关怀（可控）、多模型路由
- **阶段 4 规模化**：多租户与合规审计（Tauri 桌面壳已在当前版本完成 ✅；向量检索已并入阶段 2 完成 ✅）

## 免责声明

Memora 是聊天陪伴工具，不是医疗服务，不能替代专业心理援助。如遇心理危机，请拨打全国统一心理援助热线 **12356** 或前往就近医院精神科；紧急情况下拨打 **110 / 120**。
