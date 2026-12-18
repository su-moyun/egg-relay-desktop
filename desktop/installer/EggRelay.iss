; Egg Relay Windows installer script (Inno Setup 6)
;
; Open-source friendly, no admin prompt by default:
;   * Default install: current user ({localappdata}\Programs\EggRelay) with
;     PrivilegesRequired=lowest and `{autopf}` resolving to `{localappdata}\Programs`.
;   * `/ALLUSERS` (or `/CURRENTUSER`) can be passed on the command line and
;     overrides the install mode (all-users installs to Program Files).
;
; Compile examples:
;   ISCC.exe EggRelay.iss
;   ISCC.exe /DAppVersion=0.1.0 /DSourceDir=..\dist\EggRelay EggRelay.iss
;   ISCC.exe /DAppVersion=0.1.0 /DSourceDir=..\dist\EggRelay /O..\Output EggRelay.iss
;
; /DSourceDir must point to the PyInstaller onedir output (contains EggRelay.exe
; and _internal\). The default output is desktop\Output\EggRelay-Setup-win-x64.exe.

#ifndef AppVersion
  #define AppVersion "0.1.0"
#endif

#ifndef SourceDir
  ; Relative to this script (desktop\installer) -> desktop\dist\EggRelay.
  #define SourceDir AddBackslash(SourcePath) + "..\dist\EggRelay"
#endif

#define AppName "Egg Relay"
#define AppPublisher "Egg Relay contributors"
#define AppExeName "EggRelay.exe"
#define AppURL "https://github.com/sumoyunran/egg-relay-desktop"
#define AppIconFile AddBackslash(SourcePath) + "..\resources\icon.ico"

; Inno Setup's default language set does not always ship ChineseSimplified.isl
; (6.7.3 does not). Only register the Chinese language when the compiler
; actually has it, otherwise fall back to the built-in English messages so
; ISCC never fails on a missing third-party .isl.
#if FileExists(AddBackslash(CompilerPath) + "Languages\ChineseSimplified.isl")
  #define HAVE_CHINESE_ISL
#endif

[Setup]
AppId={{6F3C2A1B-9D4E-4B7A-8C5F-2E1D0A9B8C7D}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
AppPublisherURL={#AppURL}
AppSupportURL={#AppURL}/issues
AppUpdatesURL={#AppURL}/releases
VersionInfoDescription={#AppName} Setup
VersionInfoProductName={#AppName}
VersionInfoProductVersion={#AppVersion}
DefaultDirName={autopf}\EggRelay
DefaultGroupName={#AppName}
AllowNoIcons=yes
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=commandline
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\Output
OutputBaseFilename=EggRelay-Setup-win-x64
SetupIconFile={#AppIconFile}
UninstallDisplayIcon={app}\{#AppExeName}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
; Keep installed files under the selected app folder only; all user data
; lives in %LOCALAPPDATA%\EggRelay (or EggRelayData for portable mode).

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"
#ifdef HAVE_CHINESE_ISL
Name: "chinesesimplified"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"
#endif

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: checkedonce

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExeName}"; Comment: "{#AppName} desktop client"
Name: "{group}\Uninstall {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; Tasks: desktopicon; Comment: "{#AppName} desktop client"

[Run]
Filename: "{app}\{#AppExeName}"; Description: "{cm:LaunchProgram,{#AppName}}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; Remove any runtime helper files written next to the executable (e.g. a
; user-created portable.flag / portable data folder) and the install folder
; itself once the uninstaller has removed its own files.
Type: filesandordirs; Name: "{app}\EggRelayData"
Type: filesandordirs; Name: "{app}\_internal"
Type: dirifempty; Name: "{app}"
