; Compilar después de generar dist\qbt-elrocho con PyInstaller.
#ifndef MyAppVersion
  #error MyAppVersion debe recibirse desde el proceso de compilación
#endif
#define MyAppName "Gestión qBitTorrent"
#define MyAppExeName "qbt-elrocho.exe"

[Languages]
Name: "spanish"; MessagesFile: "compiler:Languages\Spanish.isl"

[Setup]
; Identificador permanente para detectar instalaciones anteriores.
AppId={{BF992782-CA1F-4F39-AE17-AC7B9345A8E3}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
SetupIconFile=qbt-elrocho.ico
AppPublisher=el-rocho
DefaultDirName={localappdata}\Programs\qbt-elrocho
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
DisableDirPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\dist-installer
OutputBaseFilename=qbt-elrocho-v{#MyAppVersion}-windows-x64
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\{#MyAppExeName}

[Files]
Source: "..\dist\qbt-elrocho\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "qbt-elrocho.ico"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\qbt-elrocho.ico"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\qbt-elrocho.ico"; Tasks: desktopicon

[Tasks]
Name: "desktopicon"; Description: "Crear un acceso directo en el escritorio"; Flags: unchecked

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Abrir {#MyAppName}"; Flags: nowait postinstall skipifsilent

[Code]
const
  InnoUninstallKey = 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{BF992782-CA1F-4F39-AE17-AC7B9345A8E3}_is1';

function InitializeSetup(): Boolean;
var
  UninstallCommand: String;
begin
  Result := not RegQueryStringValue(HKCU, InnoUninstallKey, 'UninstallString', UninstallCommand);
  if not Result then
    MsgBox('Ya existe una instalación de {#MyAppName}.' + #13#10 + #13#10 +
      'Desinstala la versión anterior antes de instalar otra. El catálogo y la configuración del usuario se conservan; se recomienda hacer una copia de seguridad antes.', mbError, MB_OK);
end;
// El catálogo y la configuración están fuera de {app}; no se eliminan.
