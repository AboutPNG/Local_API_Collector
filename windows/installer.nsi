Unicode true
!include "LogicLib.nsh"
!include "x64.nsh"
!define PRODUCT "Wireless API Blood"
!define UNINSTALL "Software\Microsoft\Windows\CurrentVersion\Uninstall\WirelessAPIBlood"
Name "${PRODUCT} 2.0.0-blood.1"
OutFile "..\dist\Wireless-API-Blood-Setup-x64.exe"
RequestExecutionLevel user
InstallDir "$LOCALAPPDATA\Wireless API Blood"
SetCompressor /SOLID lzma
Page instfiles
UninstPage uninstConfirm
UninstPage instfiles

Section "Install"
  ${IfNot} ${RunningX64}
    Abort "Requires Windows x64"
  ${EndIf}
  SetOutPath "$INSTDIR"
  File "..\dist\wireless.exe"
  File "..\dist\sqlite3.exe"
  SetOutPath "$INSTDIR\examples"
  File "..\examples\*.json"
  SetOutPath "$INSTDIR"
  File "..\LICENSE"
  File /r "..\notices"
  File "..\README.md"
  SetOutPath "$INSTDIR\sql"
  File "..\sql\*.sql"
  SetOutPath "$INSTDIR\dashboards"
  File "..\dashboards\*.in"
  SetOutPath "$INSTDIR\temp_devices"
  File "..\temp_devices\Main.txt.example"
  SetOutPath "$INSTDIR"
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  WriteRegStr HKCU "${UNINSTALL}" "DisplayName" "${PRODUCT}"
  WriteRegStr HKCU "${UNINSTALL}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegStr HKCU "${UNINSTALL}" "DisplayVersion" "2.0.0-blood.1"
  CreateDirectory "$SMPROGRAMS\${PRODUCT}"
  CreateShortcut "$SMPROGRAMS\${PRODUCT}\Start dashboard and collectors.lnk" "$INSTDIR\wireless.exe" "start"
  CreateShortcut "$SMPROGRAMS\${PRODUCT}\Configure a source.lnk" "$INSTDIR\wireless.exe" "setup"
  CreateShortcut "$SMPROGRAMS\${PRODUCT}\Stop.lnk" "$INSTDIR\wireless.exe" "stop"
  CreateShortcut "$SMPROGRAMS\${PRODUCT}\Poll now.lnk" "$INSTDIR\wireless.exe" "wake"
  CreateShortcut "$SMPROGRAMS\${PRODUCT}\Try synthetic demo.lnk" "$INSTDIR\wireless.exe" "demo"
  CreateShortcut "$SMPROGRAMS\${PRODUCT}\Initial password.lnk" "$WINDIR\notepad.exe" '"$INSTDIR\.grafana\live\initial-password.txt"'
  CreateShortcut "$DESKTOP\${PRODUCT}.lnk" "$INSTDIR\wireless.exe" "start"
  IfSilent done
  MessageBox MB_YESNO "Start collectors and Grafana automatically at sign-in?" IDNO skip
  CreateShortcut "$SMSTARTUP\${PRODUCT}.lnk" "$INSTDIR\wireless.exe" "start --no-browser" "" 0 SW_SHOWMINIMIZED
  skip:
  ExecShell "open" "$INSTDIR\wireless.exe" "setup"
  ExecShell "open" "$INSTDIR\wireless.exe" "start"
  done:
SectionEnd

Section "Uninstall"
  SetOutPath "$INSTDIR"
  ExecWait '"$INSTDIR\wireless.exe" stop'
  Delete "$SMSTARTUP\${PRODUCT}.lnk"
  Delete "$DESKTOP\${PRODUCT}.lnk"
  Delete "$SMPROGRAMS\${PRODUCT}\*.lnk"
  RMDir "$SMPROGRAMS\${PRODUCT}"
  Delete "$INSTDIR\wireless.exe"
  Delete "$INSTDIR\sqlite3.exe"
  Delete "$INSTDIR\sql\*.sql"
  Delete "$INSTDIR\dashboards\*.in"
  Delete "$INSTDIR\temp_devices\Main.txt.example"
  Delete "$INSTDIR\examples\*.json"
  RMDir "$INSTDIR\examples"
  Delete "$INSTDIR\README.md"
  Delete "$INSTDIR\LICENSE"
  Delete "$INSTDIR\notices\blood\LICENSE"
  Delete "$INSTDIR\notices\blood\THIRD-PARTY-NOTICES.md"
  Delete "$INSTDIR\notices\blood\UNICODE-LICENSE.txt"
  Delete "$INSTDIR\notices\windows\COPYING*"
  Delete "$INSTDIR\notices\windows\LICENSE.TXT"
  RMDir "$INSTDIR\notices\windows"
  RMDir "$INSTDIR\notices\blood"
  RMDir "$INSTDIR\notices"
  Delete "$INSTDIR\Uninstall.exe"
  DeleteRegKey HKCU "${UNINSTALL}"
  RMDir "$INSTDIR\sql"
  RMDir "$INSTDIR\dashboards"
  RMDir "$INSTDIR\temp_devices"
  RMDir "$INSTDIR"
SectionEnd
