; Inno Setup script for InvestPro Windows Installer
#define MyAppName "InvestPro 智能投资系统"
#define MyAppVersion "1.0.0"
#define MyAppExeName "InvestPro.exe"

[Setup]
AppId={{7D9E8A52-41C3-4F8B-A3D0-52E9A74B1F09}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
DefaultDirName={localappdata}\Programs\InvestPro
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\dist\installer
OutputBaseFilename=InvestPro-Setup-Windows-x64
SetupIconFile=icon.ico
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes
CloseApplicationsFilter=*.exe,*.dll,*.pyd
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务:"; Flags: checkedonce

[InstallDelete]
; Clean stale bundled runtime files/chunks on upgrade without touching user data/, config/, or logs/
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "..\dist\InvestPro\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "立即启动 {#MyAppName}"; Flags: nowait postinstall skipifsilent

[Code]
function IsInvestProRunning(): Boolean;
var
  ResultCode: Integer;
  CmdLine: String;
begin
  Result := False;
  CmdLine := '/C ""' + ExpandConstant('{sys}\tasklist.exe') + '" /FI "IMAGENAME eq {#MyAppExeName}" /NH | "' + ExpandConstant('{sys}\find.exe') + '" /I "{#MyAppExeName}""';
  if Exec(ExpandConstant('{cmd}'), CmdLine, '', SW_HIDE, ewWaitUntilTerminated, ResultCode) then
    Result := (ResultCode = 0);
end;

procedure KillInvestProProcessTree();
var
  ResultCode: Integer;
  Retries: Integer;
begin
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /T /IM {#MyAppExeName}', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Retries := 0;
  while IsInvestProRunning() and (Retries < 10) do
  begin
    Sleep(500);
    Retries := Retries + 1;
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  if IsInvestProRunning() then
  begin
    KillInvestProProcessTree();
    if IsInvestProRunning() then
      Result := '无法自动结束正在运行的 {#MyAppExeName}，请先手动退出后再继续安装。';
  end;
end;

function InitializeUninstall(): Boolean;
begin
  Result := True;
  if IsInvestProRunning() then
  begin
    if UninstallSilent() then
    begin
      KillInvestProProcessTree();
    end
    else
    begin
      if MsgBox('检测到 {#MyAppName} 正在运行。' + #13#10 + '卸载前将自动结束运行中的程序以避免文件残留，是否继续？', mbConfirmation, MB_YESNO) = IDYES then
      begin
        KillInvestProProcessTree();
        if IsInvestProRunning() then
        begin
          MsgBox('未能结束运行中的 {#MyAppExeName}，请手动退出后重试卸载。', mbError, MB_OK);
          Result := False;
        end;
      end
      else
        Result := False;
    end;
  end;
end;
