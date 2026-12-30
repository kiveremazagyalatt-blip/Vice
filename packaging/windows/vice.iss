; Inno Setup script for the Vice installer. The workflow passes AppVersion.
#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

[Setup]
AppId={{6E3F7B2A-5C1D-4B8E-9A0F-3D2C1B4A5E6F}
AppName=Vice
AppVersion={#AppVersion}
AppVerName=Vice {#AppVersion}
AppPublisher=kiveremazagyalatt-blip
AppPublisherURL=https://github.com/kiveremazagyalatt-blip/Vice
; Per user, so it installs and updates without asking for admin rights.
PrivilegesRequired=lowest
DefaultDirName={localappdata}\Programs\Vice
DisableProgramGroupPage=yes
DisableDirPage=auto
OutputDir=..\..\dist
OutputBaseFilename=ViceSetup
SetupIconFile=vice.ico
UninstallDisplayIcon={app}\Vice.exe
UninstallDisplayName=Vice
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
; A running Vice is closed for the update and started again afterwards.
AppMutex=ViceClipperSingleInstance
CloseApplications=force
RestartApplications=no
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "hungarian"; MessagesFile: "compiler:Languages\Hungarian.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[CustomMessages]
hungarian.Autostart=Vice indítása a Windows-szal (a háttérben vesz fel)
english.Autostart=Start Vice with Windows (records in the background)

[Tasks]
Name: "autostart"; Description: "{cm:Autostart}"
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[InstallDelete]
; The previous version's files, so nothing stale is left next to the new ones.
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "..\..\dist\Vice\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{userprograms}\Vice"; Filename: "{app}\Vice.exe"
Name: "{userdesktop}\Vice"; Filename: "{app}\Vice.exe"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "Vice"; ValueData: """{app}\Vice.exe"" --background"; Flags: uninsdeletevalue; Tasks: autostart

[Run]
Filename: "{app}\Vice.exe"; Description: "{cm:LaunchProgram,Vice}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{sys}\taskkill.exe"; Parameters: "/IM Vice.exe /F"; Flags: runhidden; RunOnceId: "StopVice"
