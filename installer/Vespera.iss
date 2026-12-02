; ---------------------------------------------------------------------------
; Vespera - Inno Setup 6 installer definition
;
; Build:  installer\build_setup.ps1 -Version 0.1.0
;   or:   ISCC.exe /DAppVersion=0.1.0 installer\Vespera.iss
;
; Payload contract (produced by build_setup.ps1):
;   installer\payload\core\       VesperaCore.exe + runtime files
;   installer\payload\overlay\    Godot Windows export (VesperaOverlay.exe)
;   installer\payload\watchdog\   VesperaWatchdog.exe + tasks\*.xml
;   installer\payload\config\     hardware_profiles.json + runtime config
;   installer\payload\installer\  bootstrap, guard, power and model scripts
;   installer\payload\models\     optional pre-staged models
; ---------------------------------------------------------------------------

#define MyAppName "Vespera"
#define MyAppPublisher "Vespera Project"
#define MyAppUrl "https://github.com/Pandagamerteen08/vespera-desktop"
#define MyAppExeName "VesperaCore.exe"
#define MyGuardExeName "VesperaWatchdog.exe"
#ifndef AppVersion
  #define AppVersion "0.1.0"
#endif

[Setup]
AppId={{7C4E2B1A-9F3D-4E6B-8A2C-5D1F0B7E9C43}
AppName={#MyAppName}
AppVersion={#AppVersion}
AppVerName={#MyAppName} {#AppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppUrl}
AppSupportURL={#MyAppUrl}
AppUpdatesURL={#MyAppUrl}
DefaultDirName=C:\Vespera
DisableDirPage=yes
DisableProgramGroupPage=yes
DefaultGroupName=Vespera
MinVersion=10.0.22000
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=admin
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=output
OutputBaseFilename=Vespera_Setup
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
SetupLogging=yes
CloseApplications=no
RestartApplications=no
UninstallDisplayName={#MyAppName}
UninstallDisplayIcon={app}\{#MyAppExeName}
; ---------------------------------------------------------------------------
; Code signing (disabled until a certificate is provisioned on the runner):
; SignTool=signtool
; SignedUninstaller=yes
; ---------------------------------------------------------------------------

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut to Vespera"; GroupDescription: "Shortcuts:"; Flags: checkedonce
Name: "autostart"; Description: "Start Vespera automatically (watchdog service + scheduled tasks)"; GroupDescription: "Startup:"; Flags: checkedonce

[Files]
Source: "payload\core\*"; DestDir: "{app}\core"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "payload\overlay\*"; DestDir: "{app}\overlay"; Flags: ignoreversion recursesubdirs createallsubdirs skipifsourcedoesntexist
Source: "payload\watchdog\*"; DestDir: "{app}\watchdog"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "payload\config\*"; DestDir: "{app}\config"; Flags: ignoreversion recursesubdirs createallsubdirs skipifsourcedoesntexist
Source: "payload\installer\*"; DestDir: "{app}\installer"; Flags: ignoreversion recursesubdirs createallsubdirs skipifsourcedoesntexist
Source: "payload\models\*"; DestDir: "{app}\models"; Flags: ignoreversion recursesubdirs createallsubdirs skipifsourcedoesntexist
Source: "payload\VERSION"; DestDir: "{app}"; Flags: ignoreversion skipifsourcedoesntexist
Source: "payload\README.md"; DestDir: "{app}"; Flags: ignoreversion isreadme skipifsourcedoesntexist

[Dirs]
Name: "{app}\data"; Permissions: users-modify
Name: "{app}\logs"; Permissions: users-modify
Name: "{app}\models"; Permissions: users-modify
Name: "{app}\runtime"; Permissions: users-modify

[Icons]
Name: "{group}\Vespera"; Filename: "{app}\core\{#MyAppExeName}"; WorkingDir: "{app}"
Name: "{group}\Vespera Data Folder"; Filename: "{app}\data"
Name: "{group}\Uninstall Vespera"; Filename: "{uninstallexe}"
Name: "{autodesktop}\Vespera"; Filename: "{app}\core\{#MyAppExeName}"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
; Models: a fresh checkout has no pinned digests yet, so setup explicitly allows
; unverified downloads and records that in install-manifest.json. Release builds
; must pin sha256/revision in models.json and drop -AllowUnverified from this line.
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\installer\bootstrap.ps1"" -PayloadRoot ""{app}"" -InstallDir ""{app}"" -Force -AllowUnverified"; StatusMsg: "Applying hardware configuration and downloading local AI models (this can take a while)..."; Flags: runhidden waituntilterminated; Tasks: autostart
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\installer\bootstrap.ps1"" -PayloadRoot ""{app}"" -InstallDir ""{app}"" -Force -AllowUnverified -SkipGuard"; StatusMsg: "Applying hardware configuration and downloading local AI models (this can take a while)..."; Flags: runhidden waituntilterminated; Tasks: not autostart
Filename: "{app}\core\{#MyAppExeName}"; Description: "Launch Vespera"; WorkingDir: "{app}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{sys}\sc.exe"; Parameters: "stop VesperaWatchdogService"; Flags: runhidden waituntilterminated skipifdoesntexist
Filename: "{sys}\sc.exe"; Parameters: "delete VesperaWatchdogService"; Flags: runhidden waituntilterminated skipifdoesntexist
Filename: "{sys}\schtasks.exe"; Parameters: "/Delete /TN ""\Vespera\VesperaStartup"" /F"; Flags: runhidden waituntilterminated skipifdoesntexist
Filename: "{sys}\schtasks.exe"; Parameters: "/Delete /TN ""\Vespera\VesperaLogOn"" /F"; Flags: runhidden waituntilterminated skipifdoesntexist
Filename: "{sys}\schtasks.exe"; Parameters: "/Delete /TN ""\Vespera\VesperaUnlock"" /F"; Flags: runhidden waituntilterminated skipifdoesntexist
Filename: "{sys}\schtasks.exe"; Parameters: "/Delete /TN ""\Vespera\VesperaResume"" /F"; Flags: runhidden waituntilterminated skipifdoesntexist
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\installer\power.ps1"" -InstallDir ""{app}"" -Revert"; Flags: runhidden waituntilterminated skipifdoesntexist

[Code]
const
  MinimumFreeMegabytes = 25600;

function InitializeSetup(): Boolean;
var
  FreeMB, TotalMB: Cardinal;
  Version: TWindowsVersion;
begin
  Result := False;
  GetWindowsVersionEx(Version);
  if Version.Major < 10 then
  begin
    MsgBox('Vespera requires Windows 11 (build 22000 or newer).', mbError, MB_OK);
    Exit;
  end;
  if (Version.Major = 10) and (Version.Build < 22000) then
  begin
    MsgBox('Vespera requires Windows 11 (build 22000 or newer). Detected build ' + IntToStr(Version.Build) + '.', mbError, MB_OK);
    Exit;
  end;
  if not GetSpaceOnDisk('C:\', True, FreeMB, TotalMB) then
  begin
    MsgBox('Could not read free space on drive C:.', mbError, MB_OK);
    Exit;
  end;
  if FreeMB < MinimumFreeMegabytes then
  begin
    MsgBox('Vespera needs at least 25 GB free on C: for models, caches and the Windows pagefile.' + #13#10 +
           'Free space detected: ' + IntToStr(FreeMB div 1024) + ' GB.', mbError, MB_OK);
    Exit;
  end;
  Result := True;
end;

function NextButtonClick(CurPageID: Integer): Boolean;
begin
  Result := True;
  if CurPageID = wpSelectTasks then
  begin
    { The service is installed by bootstrap.ps1; this is only an acknowledgement. }
    Result := True;
  end;
end;
