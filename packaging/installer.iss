; Установщик Нарезчика (Inno Setup 6). Собирается из build.bat.
; Версия передаётся из build.bat: ISCC /DAppVersion=1.2.0 installer.iss

#ifndef AppVersion
  #define AppVersion "1.2.0"
#endif
#define AppName "Нарезчик"
#define AppExe  "Narezchik.exe"

[Setup]
AppId={{A0388673-746E-4E00-9A14-861F5586C30E}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppName}
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
; ставится без прав администратора (в папку пользователя); можно выбрать «для всех»
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=..\build\installer
OutputBaseFilename=Narezchik-Setup-{#AppVersion}
SetupIconFile=icon.ico
UninstallDisplayIcon={app}\{#AppExe}
UninstallDisplayName={#AppName}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes
ChangesAssociations=yes

[Languages]
Name: "ru"; MessagesFile: "compiler:Languages\Russian.isl"

[Tasks]
Name: "desktopicon"; Description: "Ярлык на рабочем столе"; GroupDescription: "Дополнительно:"
Name: "openwith"; Description: "Пункт «Открыть в Нарезчике» в меню видеофайлов (правая кнопка)"; GroupDescription: "Дополнительно:"

[Files]
Source: "..\build\dist\Narezchik\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Registry]
; «Открыть с помощью» → Нарезчик
Root: HKA; Subkey: "Software\Classes\Applications\{#AppExe}"; ValueType: string; ValueName: "FriendlyAppName"; ValueData: "{#AppName}"; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\Applications\{#AppExe}\shell\open\command"; ValueType: string; ValueData: """{app}\{#AppExe}"" ""%1"""
#define VideoExt(ext) \
  'Root: HKA; Subkey: "Software\Classes\Applications\' + AppExe + '\SupportedTypes"; ValueType: string; ValueName: "' + ext + '"; ValueData: ""' + NewLine + \
  'Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\' + ext + '\shell\Narezchik"; ValueType: string; ValueData: "Открыть в Нарезчике"; Tasks: openwith; Flags: uninsdeletekey' + NewLine + \
  'Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\' + ext + '\shell\Narezchik"; ValueType: string; ValueName: "Icon"; ValueData: """{app}\' + AppExe + '"""; Tasks: openwith' + NewLine + \
  'Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\' + ext + '\shell\Narezchik\command"; ValueType: string; ValueData: """{app}\' + AppExe + '"" ""%1"""; Tasks: openwith' + NewLine
#emit VideoExt(".mp4")
#emit VideoExt(".mkv")
#emit VideoExt(".mov")
#emit VideoExt(".m4v")
#emit VideoExt(".avi")
#emit VideoExt(".ts")
#emit VideoExt(".m2ts")
#emit VideoExt(".webm")
#emit VideoExt(".wmv")
#emit VideoExt(".mpg")

[Run]
Filename: "{app}\{#AppExe}"; Description: "Запустить Нарезчик"; Flags: nowait postinstall skipifsilent
; обновление из программы: установщик запущен с /SILENT /relaunch=1 — открыть программу снова
Filename: "{app}\{#AppExe}"; Flags: nowait; Check: IsRelaunch

[Code]
function IsRelaunch: Boolean;
begin
  Result := ExpandConstant('{param:relaunch|0}') = '1';
end;
