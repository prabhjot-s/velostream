; Inno Setup script for VeloStream Windows x64 Installer

[Setup]
AppId={{8D4F62C3-9E2A-4D17-A6B4-5D4A1F9C8321}
AppName=VeloStream
AppVersion=0.1.0
AppPublisher=VeloStream
AppPublisherURL=https://github.com/prabhjot-s/velostream
DefaultDirName={autopf}\VeloStream
DefaultGroupName=VeloStream
AllowNoIcons=yes
OutputDir=..\dist
OutputBaseFilename=VeloStream-Setup-x64
SetupIconFile=..\assets\icon.ico
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "..\dist\VeloStream\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\VeloStream"; Filename: "{app}\VeloStream.exe"; IconFilename: "{app}\VeloStream.exe"
Name: "{autodesktop}\VeloStream"; Filename: "{app}\VeloStream.exe"; Tasks: desktopicon; IconFilename: "{app}\VeloStream.exe"

[Run]
Filename: "{app}\VeloStream.exe"; Description: "{cm:LaunchProgram,VeloStream}"; Flags: nowait postinstall skipifsilent
