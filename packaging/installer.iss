; ─────────────────────────────────────────────────────────────
; Memora Windows 安装脚本（Inno Setup 6）
; 构建：ISCC packaging\installer.iss
; 产物：installer-output\Memora-Setup-0.1.0.exe
; ─────────────────────────────────────────────────────────────
#define MyAppName "Memora"
#define MyAppNameCN "Memora 记忆伴侣"
#define MyAppVersion "0.1.0"
#define MyAppPublisher "Memora"
#define MyAppExeName "Memora.exe"
#define MySrcDir "..\dist-package\Memora"

[Setup]
AppId={{8F4C2A61-7D3E-4B9A-9C5D-2E1F0A6B3D88}
AppName={#MyAppNameCN}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppNameCN}
DisableProgramGroupPage=yes
OutputDir=..\installer-output
OutputBaseFilename=Memora-Setup-{#MyAppVersion}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\{#MyAppExeName}
; 数据存于 %LOCALAPPDATA%\Memora，卸载时询问是否一并删除
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=admin

[Languages]
Name: "chinesesimplified"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式(&D)"; GroupDescription: "附加任务："

[Files]
; PyInstaller onedir 产物整体复制（_internal 目录 + 主程序）
Source: "{#MySrcDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\packaging\使用说明.txt"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\{#MyAppNameCN}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\使用说明"; Filename: "{app}\使用说明.txt"
Name: "{group}\卸载 {#MyAppNameCN}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppNameCN}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "立即启动 {#MyAppNameCN}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
; 停止正在运行的 Memora 进程
Filename: "taskkill"; Parameters: "/f /im {#MyAppExeName}"; Flags: runhidden; RunOnceId: "KillMemora"

[Code]
// 卸载时的用户数据处理策略：
// - 交互式卸载：弹窗询问是否删除 %LOCALAPPDATA%\Memora
// - 静默卸载：默认保留数据，仅当显式传入 /DELETEUSERDATA 参数时删除
function HasDeleteUserDataParam: Boolean;
var
  I: Integer;
begin
  Result := False;
  for I := 1 to ParamCount do
    if CompareText(ParamStr(I), '/DELETEUSERDATA') = 0 then
      Result := True;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DataDir: string;
  DeleteData: Boolean;
begin
  if CurUninstallStep = usPostUninstall then
  begin
    DataDir := ExpandConstant('{localappdata}\Memora');
    if not DirExists(DataDir) then
      Exit;
    if UninstallSilent then
      DeleteData := HasDeleteUserDataParam
    else
      DeleteData := MsgBox(
        '是否同时删除 Memora 的本地数据？' #13#10 #13#10 +
        '（' + DataDir + '）' #13#10 #13#10 +
        '包含聊天记录、记忆与人格文件，删除后不可恢复。',
        mbConfirmation, MB_YESNO) = IDYES;
    if DeleteData then
      DelTree(DataDir, True, True, True);
  end;
end;
