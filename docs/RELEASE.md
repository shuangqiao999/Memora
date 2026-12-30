# Memora 发布流程与代码签名集成

> 面向维护者的发版手册。普通用户只需下载安装包，无需阅读本文件。

## 一、常规发布流程

### 1. 版本号升级（6 处文件一次改齐）

```powershell
python scripts/bump_version.py 0.8.0
```

`bump_version.py` 会同步修改：`pyproject.toml`、`src/memora/__init__.py`、
`apps/memora/package.json`、`src-tauri/Cargo.toml`、`tauri.conf.json`、
`Cargo.lock`。任一文件匹配异常会中止且不写任何文件（防半升级）。

### 2. 更新 CHANGELOG.md

把「未发布」小节的内容移到新版本号小节（格式遵循 Keep a Changelog）。
历史版本摘要可从 GitHub Releases API 拉取参考：
`GET https://api.github.com/repos/shuangqiao999/Memora/releases`。

### 3. 版本号一致性检查

```powershell
python scripts/check_version_sync.py   # 验证 6 处一致 + CHANGELOG 小节
```

> **v0.17.6 顺序修正**：本步必须在「更新 CHANGELOG」之后执行——
> check_version_sync 自 v0.17.5 起同时校验 CHANGELOG 含当前版本小节，
> 而旧文档顺序是「步骤 1 bump 后立即 check、步骤 2 才更新 CHANGELOG」，
> 按旧顺序执行 check 必然 FAIL（门禁与文档自相矛盾）。

### 4. 全量验证

```powershell
# 后端：锁文件环境 + 测试 + lint + 类型检查
uv sync --extra dev --frozen
.\.venv\Scripts\python.exe -m pytest tests -q
.\.venv\Scripts\python.exe -m ruff check src tests scripts packaging
.\.venv\Scripts\python.exe -m mypy

# 前端：类型检查 + 构建
Set-Location apps\memora; npm.cmd run build; Set-Location ..\..
```

### 5. 打包（Windows）

> **v0.17.2 起打包统一使用项目 `.venv`**：此前文档让打包走全局 python，
> 与测试/类型检查所用环境（`.venv`）可能不是同一个——版本漂移时会出现
> 「测试全过、打出的包起不来」。以下命令全部显式用 `.venv` 解释器。

```powershell
# 0) 项目环境（含语音 extra 依赖）+ 打包工具 + 图标 + 语音模型
uv sync --extra dev --extra voice --frozen
#    （PyInstaller 不入 dev extra——避免 CI 也安装它；装进 .venv 即可）
.\.venv\Scripts\python.exe -m pip install pyinstaller
.\.venv\Scripts\python.exe -m pip install pillow   # 仅图标生成需要（见下）
.\.venv\Scripts\python.exe packaging\make_icon.py  # 生成 packaging\memora.ico（幂等）
.\.venv\Scripts\python.exe packaging\fetch_asr_model.py   # ~78MB，幂等，含 SHA-256 校验
#    缺 sherpa-onnx 或模型时打出的包无语音功能但其余照常，spec 会打印警告
#    v0.17.6：memora.ico 已入库（此前被 gitignore，全新 clone 无此文件而
#    spec 的 icon 指向它 → 打包必败）。仅当需要重新生成图标时才跑
#    make_icon.py；其依赖 Pillow 不在任何依赖组，需单独安装（上一行）。

# 1) 前端构建（产物 apps/memora/dist 由 Memora.spec 自动打进后端包）
Set-Location apps\memora; npm.cmd run build; Set-Location ..\..

# 2) PyInstaller 打后端（onedir，产物 dist-package\Memora\）
.\.venv\Scripts\python.exe -m PyInstaller packaging\Memora.spec --noconfirm --distpath dist-package

# 3) 清空 Tauri 资源目录并复制后端产物（exe 改名 memora-backend.exe）
Remove-Item apps\memora\src-tauri\resources\memora-backend\* -Recurse -Force
Copy-Item dist-package\Memora\* -Destination apps\memora\src-tauri\resources\memora-backend\ -Recurse
Rename-Item apps\memora\src-tauri\resources\memora-backend\Memora.exe memora-backend.exe
# 核对文件数一致（复制前 dist-package\Memora 与复制后资源目录）
# v0.11.0 起产物应包含 _internal\sherpa_onnx\lib\*.dll|pyd 与
# _internal\models\asr\{model.int8.onnx,tokens.txt}（缺 = 第 0 步没做）

# 4) Tauri 打 NSIS 安装包
Set-Location apps\memora; npm.cmd run tauri -- build; Set-Location ..\..
```

产物在 `apps\memora\src-tauri\target\release\bundle\` 下：
- `Memora_X.Y.Z_x64-setup.exe`（NSIS 安装程序）
- 便携版 zip 需自行压缩 `Memora.exe` + `memora_web/` + 后端

> **v0.17.2 起产物归集惯例**：打包完成后将安装包**剪切（移动）**到仓库根
> `installer-output\`，与便携版 zip 同目录（节省硬盘空间，避免 bundle 与
> installer-output 双份留存）。便携 zip 亦直接生成于 `installer-output\`。

### 6. 发布

```powershell
# v0.17.5：-u 只暂存已跟踪文件的改动——此前 git add -A 会把本地未
# 预期的临时产物（诊断日志、临时脚本输出等）一并卷进发版提交。
git add -u; git commit -m "chore: 发布 v0.8.0"
git tag v0.8.0
git push origin main --tags
```

> **⚠️ tag 纪律（v0.17.6 R-L9）**：CI 只在 main 分支 push 时触发，推
> tag 本身不触发 CI。打 tag 前必须确认 tag 指向的 main 提交已通过 CI
> （对应 commit 全绿）——否则发布产物对应的是未经验证的代码。不把
> tags 加进 CI 触发：tag 复验会重复跑全套（含 10 分钟级 Rust 编译），
> 成本高而收益低，文档纪律即可。

然后在 GitHub Releases 创建 `v0.8.0`，上传两个产物，
Release 摘要从 CHANGELOG 对应小节复制。

> **⚠️ 资产上传必须用 `uploads.github.com`（2026-12 平台变更）**：
> 创建 release 的响应里有 `upload_url`（形如
> `https://uploads.github.com/repos/{owner}/{repo}/releases/{id}/assets{?name,label}`），
> 把 `{?name,label}` 替换为 `?name=<文件名>` 后 POST 原始二进制
> （`Content-Type: application/octet-stream` + Bearer token）。
> 直接 POST `api.github.com/repos/.../releases/{id}/assets` 现在会返回
> 404（GitHub 已将该端点路由到 uploads 主机；删除/列表仍走 api 主机）。

## 二、代码签名（当前未签名 → 未来集成）

### 现状与原因

**当前发布产物未做 Authenticode 代码签名。** 原因：

- 代码签名证书需付费购买（OV 约 ¥2000+/年，EV 更贵），个人项目暂无法承担；
- EV 证书必须存放在硬件安全模块（USB Key / 云 HSM）中，无法简单放在 CI 变量里；
- 未签名的后果：首次运行时 Windows SmartScreen 可能弹「未知发布者」蓝色提示
  （点「仍要运行」即可），部分杀毒软件可能误报。

### 集成路径（拿到证书后）

推荐顺序（性价比从高到低）：

1. **Azure Trusted Signing**（微软，约 ¥700/年，个人/小团队可买）：
   签名在微软云 HSM 内完成，CI 只需 client id/tenant id + 账户名，
   证书私钥永不离开微软。Tauri 官方文档有现成集成指引。
2. **SSL.com / Certum EV 证书**（约 $300-500/年）：证书在 USB Key，
   CI 需用 `signpath` 或远程签名服务（如 Azure 签名 REST API 中转）。
3. **OV 代码签名证书**：可直接 `signtool sign`，但 SmartScreen 信誉
   积累慢（需一定下载量后才不再弹窗）。

### CI 集成占位

`.github/workflows/ci.yml` 中已预留 `sign` 占位段落（默认跳过）。
拿到证书后：

1. 在仓库 Settings → Secrets 添加对应凭据（如 `AZURE_SIGNING_ENDPOINT`、
   `AZURE_SIGNING_ACCOUNT` 等）；
2. 把占位段落里的 `if: false` 改为真实条件，填入 signtool / Azure 签名命令；
3. 在打包脚本（NSIS 之后）对 NSIS 安装包（`Memora_X.Y.Z_x64-setup.exe`，
   见 `target\release\bundle\nsis\`）与便携版 `Memora.exe` 签名；
4. 可选：对便携 zip 内的 exe 也签名，并对 zip 本身做 `signtool sign /fd sha256`。

验证签名：`signtool verify /pa /v Memora_0.8.0_x64-setup.exe`。

## 三、回滚策略

- 发布后发现严重问题：在 GitHub Release 标记为 draft 或删除 tag
  （`git tag -d v0.8.0 && git push origin :refs/tags/v0.8.0`），
  代码回滚用 `git revert`（不改历史）；
- 数据库无自动迁移回滚——SCHEMA 为幂等 CREATE IF NOT EXISTS，
  旧版本可在新库上正常运行（新增索引/表不影响旧代码读取）。