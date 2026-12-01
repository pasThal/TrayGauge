#ifndef BuildArch
  #define BuildArch "x64"
#endif
#ifndef AppVersion
  #define AppVersion "0.1.0"
#endif

[Setup]
AppId=TrayGauge.Desktop
AppName=TrayGauge
AppVersion={#AppVersion}
DefaultDirName={localappdata}\Programs\TrayGauge
DefaultGroupName=TrayGauge
PrivilegesRequired=lowest
MinVersion=10.0.19041
#if BuildArch == "x64"
ArchitecturesAllowed=x64compatible
#else
ArchitecturesAllowed=x86compatible
#endif
OutputDir=..\release
OutputBaseFilename=TrayGauge-Setup-{#BuildArch}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
SetupIconFile=..\assets\traygauge.ico
UninstallDisplayIcon={app}\TrayGauge.exe
DisableProgramGroupPage=yes

[Files]
Source: "..\dist\TrayGauge\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "MicrosoftEdgeWebview2Setup.exe"; Flags: dontcopy

[Icons]
Name: "{autoprograms}\TrayGauge"; Filename: "{app}\TrayGauge.exe"

[Run]
Filename: "{app}\TrayGauge.exe"; Description: "Open TrayGauge"; Flags: nowait postinstall skipifsilent

[Code]
const
  WebView2Client = 'SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}';

function HasRuntimeAt(Root: Integer): Boolean;
var
  Version: String;
begin
  Result := RegQueryStringValue(Root, WebView2Client, 'pv', Version) and
    (Version <> '') and (Version <> '0.0.0.0');
end;

function HasRuntime: Boolean;
begin
  Result := HasRuntimeAt(HKLM32) or HasRuntimeAt(HKCU32);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ExitCode: Integer;
begin
  Result := '';
  if HasRuntime then
    Exit;

  ExtractTemporaryFile('MicrosoftEdgeWebview2Setup.exe');
  if not Exec(ExpandConstant('{tmp}\MicrosoftEdgeWebview2Setup.exe'),
    '/silent /install', '', SW_HIDE, ewWaitUntilTerminated, ExitCode) then
  begin
    Result := 'Could not launch the Microsoft Edge WebView2 installer.';
    Exit;
  end;

  if not HasRuntime then
    Result := Format('WebView2 Runtime setup did not complete (exit code %d). Check your internet connection and try again.', [ExitCode]);
end;
