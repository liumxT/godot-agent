; Godot AI Agent Platform — Windows 安装器（Inno Setup）
;
; 构建（仓库根目录）：
;   .tools/innosetup/ISCC.exe scripts/release/installer-windows.iss
;
; 产物：release/installers/windows/GodotAIAgent-Setup-1.0.0.exe
;
; 设计约束（E12）：
;   - 安装目录与数据目录分离；数据目录由后端首启创建于 %LOCALAPPDATA%\GodotAIAgent
;   - 默认安装到用户目录，无需管理员权限
;   - 卸载仅移除安装目录，保留用户数据、项目与日志

#define AppName "Godot AI Agent Platform"
#define AppVersion "1.0.0"
#define AppPublisher "Godot AI Agent"
#define BackendExe "godot-ai-backend.exe"

; 相对路径基于本脚本所在目录（scripts/release）
#define RepoRoot "..\.."
; 后端为 onefile 布局（godot_ai_backend.spec 强制 onefile），扁平 exe 与组装脚本一致
#define BackendDist RepoRoot + "\artifacts\dist-e12"
#define PluginSrc RepoRoot + "\apps\godot-plugin\addons\godot_ai_agent"
#define DocsSrc RepoRoot + "\docs"

[Setup]
AppId={{7F3A9C2E-5B1D-4E8A-9C6F-2D8B1A4E7C50}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
VersionInfoVersion={#AppVersion}.0
DefaultDirName={localappdata}\Programs\GodotAIAgent
DefaultGroupName=Godot AI Agent
DisableProgramGroupPage=yes
OutputDir={#RepoRoot}\release\installers\windows
OutputBaseFilename=GodotAIAgent-Setup-{#AppVersion}
Compression=lzma2/ultra64
SolidCompression=yes
PrivilegesRequired=lowest
WizardStyle=modern
UninstallDisplayName={#AppName}
UninstallDisplayIcon={app}\backend\{#BackendExe}
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
DisableWelcomePage=no

[Languages]
; 中文为默认语言（首个语言），英文保留供切换。
; 部分 Inno Setup 发行包（如 CI 的 6.7.1）不再自带中文语言文件，缺失时回退为英文安装界面。
#define ChineseMessagesFile CompilerPath + "Languages\ChineseSimplified.isl"
#if FileExists(ChineseMessagesFile)
Name: "chinesesimplified"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"
#endif
Name: "english"; MessagesFile: "compiler:Default.isl"

[CustomMessages]
#if FileExists(ChineseMessagesFile)
chinesesimplified.DesktopIcon=创建桌面快捷方式(&D)
chinesesimplified.AdditionalShortcuts=附加快捷方式：
chinesesimplified.BackendShortcut=启动 Godot AI Agent 后端
chinesesimplified.UserGuideShortcut=使用说明
chinesesimplified.UninstallShortcut=卸载 {#AppName}
chinesesimplified.LaunchBackend=立即启动后端
chinesesimplified.ImportPluginShortcut=导入插件到 Godot 项目
#endif
english.DesktopIcon=Create a &desktop shortcut
english.AdditionalShortcuts=Additional shortcuts:
english.BackendShortcut=Godot AI Agent Backend
english.UserGuideShortcut=User Guide
english.UninstallShortcut=Uninstall {#AppName}
english.LaunchBackend=Launch backend now
english.ImportPluginShortcut=Import plugin into a Godot project

[Tasks]
Name: "desktopicon"; Description: "{cm:DesktopIcon}"; GroupDescription: "{cm:AdditionalShortcuts}"; Flags: unchecked

[Code]
// 安装/卸载前先结束正在运行的后端，避免 exe 被占用导致旧文件无法替换。
procedure StopBackendProcess();
var
  ResultCode: Integer;
begin
  Exec(ExpandConstant('{cmd}'), '/c taskkill /F /IM godot-ai-backend.exe >NUL 2>&1', '',
       SW_HIDE, ewWaitUntilTerminated, ResultCode);
end;

function InitializeSetup(): Boolean;
begin
  StopBackendProcess();
  Result := True;
end;

function InitializeUninstall(): Boolean;
begin
  StopBackendProcess();
  Result := True;
end;

[Files]
; 后端可执行文件（含 E12 产品化模块）
Source: "{#BackendDist}\{#BackendExe}"; DestDir: "{app}\backend"; Flags: ignoreversion
; 启动脚本：自动设置数据目录与数据库连接，开箱即用
Source: "packaging\Start-Backend.cmd"; DestDir: "{app}"; Flags: ignoreversion
; 导入插件到 Godot 项目：安装时自动调用，也作为开始菜单入口供以后新项目使用
Source: "packaging\Import-Plugin.cmd"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#RepoRoot}\scripts\import-plugin.ps1"; DestDir: "{app}\tools"; Flags: ignoreversion
; Godot 插件（addons/godot_ai_agent）
Source: "{#PluginSrc}\*"; DestDir: "{app}\godot_plugin\addons\godot_ai_agent"; Flags: ignoreversion recursesubdirs createallsubdirs
; 文档：按 docs/ 原目录层级安装，保证文档内相对链接（如 ../07-operations/runbooks.md）可用
Source: "{#DocsSrc}\*"; DestDir: "{app}\documentation"; Flags: ignoreversion recursesubdirs createallsubdirs
; 开发过程文档：另提供平铺入口，便于从安装目录直接检索
Source: "{#DocsSrc}\00-project\plans\*.md"; DestDir: "{app}\documentation\dev-reports"; Flags: ignoreversion

[Icons]
Name: "{group}\{cm:BackendShortcut}"; Filename: "{app}\Start-Backend.cmd"; WorkingDir: "{app}"
Name: "{group}\{cm:ImportPluginShortcut}"; Filename: "{app}\Import-Plugin.cmd"; WorkingDir: "{app}"
Name: "{group}\{cm:UserGuideShortcut}"; Filename: "{app}\documentation\05-product\user-guide.md"
Name: "{group}\{cm:UninstallShortcut}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{cm:BackendShortcut}"; Filename: "{app}\Start-Backend.cmd"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\Start-Backend.cmd"; Description: "{cm:LaunchBackend}"; Flags: nowait postinstall skipifsilent unchecked

[UninstallDelete]
; 仅清理安装目录内的缓存；用户数据目录（%LOCALAPPDATA%\GodotAIAgent）一律保留
Type: filesandordirs; Name: "{app}\backend\__pycache__"

[Code]
var
  ProjectPage: TInputDirWizardPage;
  ImportResultText: String;

procedure InitializeWizard;
begin
  ProjectPage := nil;
  { 静默安装不创建可选的路径输入页，避免空路径触发 Inno 的目录校验而中止 }
  if WizardSilent then
    Exit;
  { 在“选择附加任务”之后插入可选的项目导入页；留空即跳过 }
  ProjectPage := CreateInputDirPage(wpSelectTasks,
    '导入到 Godot 项目（可选）',
    '选择要导入插件的 Godot 项目',
    '安装器会把插件复制到项目的 addons 目录，并在 project.godot 中启用。' +
    '留空则跳过；安装后可从开始菜单「导入插件到 Godot 项目」随时导入。',
    True, '');
  ProjectPage.Add('Godot 项目文件夹（包含 project.godot）：');
  ProjectPage.Values[0] := '';
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var
  ProjectDir: String;
begin
  Result := True;
  if (ProjectPage <> nil) and (CurPageID = ProjectPage.ID) then
  begin
    ProjectDir := Trim(ProjectPage.Values[0]);
    if ProjectDir <> '' then
    begin
      if not FileExists(AddBackslash(ProjectDir) + 'project.godot') then
      begin
        MsgBox('所选文件夹不是 Godot 项目（缺少 project.godot）：' + Chr(13) + Chr(10) + ProjectDir,
          mbError, MB_OK);
        Result := False;
      end;
    end;
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  ProjectDir, ScriptPath, SourceDir, Params: String;
  ResultCode: Integer;
begin
  if CurStep <> ssPostInstall then
    Exit;
  if (ProjectPage = nil) or (Trim(ProjectPage.Values[0]) = '') then
    Exit;

  ProjectDir := Trim(ProjectPage.Values[0]);
  ScriptPath := ExpandConstant('{app}\tools\import-plugin.ps1');
  SourceDir := ExpandConstant('{app}\godot_plugin\addons\godot_ai_agent');
  Params := '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' +
    ScriptPath + '" -ProjectPath "' + ProjectDir + '" -Source "' + SourceDir + '" -Quiet';

  { 导入失败只提示，不影响产品安装结果 }
  if Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'), Params, '',
    SW_HIDE, ewWaitUntilTerminated, ResultCode) and (ResultCode = 0) then
    ImportResultText := '已导入并启用插件：' + ProjectDir
  else
    ImportResultText := '插件导入失败（退出码 ' + IntToStr(ResultCode) +
      '），不影响产品安装。可稍后从开始菜单「导入插件到 Godot 项目」重试；' +
      '详情见 %LOCALAPPDATA%\GodotAIAgent\logs\import.log';
end;

procedure CurPageChanged(CurPageID: Integer);
begin
  if (CurPageID = wpFinished) and (ImportResultText <> '') then
    WizardForm.FinishedLabel.Caption := WizardForm.FinishedLabel.Caption +
      Chr(13) + Chr(10) + Chr(13) + Chr(10) + ImportResultText;
end;
