; Pass Bundle and Version from the same build as the update archive.
#ifndef Bundle
  #error Missing Bundle
#endif
#ifndef Version
  #error Missing Version
#endif
[Setup]
AppId={#Bundle}
AppName={#Bundle}
AppVersion={#Version}
DefaultDirName={localappdata}\Programs\{#Bundle}
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
MinVersion=10.0
WizardStyle=modern
DisableWelcomePage=no
DisableDirPage=yes
DisableProgramGroupPage=yes
SetupIconFile=..\assets\icons\light\windows\Count-In.ico
UninstallDisplayIcon={app}\app\Count-In.exe
OutputDir=..
OutputBaseFilename=Count-In-windows-x64
Compression=zip/fast
SolidCompression=no
CloseApplications=yes
RestartApplications=no
AppPublisher=Count-In
AppPublisherURL=https://count-in.app/

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
; The ZIP updater replaces only app, leaving the uninstaller and shortcuts intact.
Source: "..\dist\{#Bundle}\*"; DestDir: "{app}\app"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{userprograms}\{#Bundle}"; Filename: "{app}\app\Count-In.exe"
Name: "{userdesktop}\{#Bundle}"; Filename: "{app}\app\Count-In.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\app\Count-In.exe"; Description: "{cm:LaunchProgram,{#Bundle}}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; Remove runtime files added by later automatic updates. User data is outside this directory.
Type: filesandordirs; Name: "{app}\app\_internal"
