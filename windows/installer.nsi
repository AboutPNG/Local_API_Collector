Unicode true
!include "x64.nsh"
!include "LogicLib.nsh"
!define NAME "Local API Collector"
!define VERSION "1.1.0"
!define UNINSTALL "Software\Microsoft\Windows\CurrentVersion\Uninstall\LocalAPICollector"
Name "${NAME} ${VERSION}"
OutFile "..\dist\Local_API_Collector-${VERSION}-Windows-x64.exe"
InstallDir "$LOCALAPPDATA\Local API Collector"
RequestExecutionLevel user
SetCompressor /SOLID lzma
ShowInstDetails show
AutoCloseWindow true
VIProductVersion "1.1.0.0"
VIAddVersionKey "ProductName" "${NAME}"
VIAddVersionKey "FileDescription" "Local API Collector for Grafana"
VIAddVersionKey "FileVersion" "${VERSION}"
VIAddVersionKey "LegalCopyright" "Wireless Collector Contributors"
Page instfiles
UninstPage uninstConfirm
UninstPage instfiles

!macro StopExisting
  IfFileExists "$INSTDIR\runtime\pythonw.exe" 0 doneStop
  IfFileExists "$INSTDIR\windows_app.py" 0 doneStop
  DetailPrint "Waiting for the current collection to finish..."
  ExecWait '"$INSTDIR\runtime\pythonw.exe" "$INSTDIR\windows_app.py" stop' $0
  ${If} $0 != 0
    MessageBox MB_OK|MB_ICONSTOP "A collection is still finishing. Please try again in a few minutes." /SD IDOK
    SetErrorLevel 1
    Abort
  ${EndIf}
  doneStop:
!macroend

Section "Install"
  ${IfNot} ${RunningX64}
    MessageBox MB_OK|MB_ICONSTOP "This installer requires 64-bit Windows." /SD IDOK
    SetErrorLevel 1
    Abort
  ${EndIf}
  SetShellVarContext current
  !insertmacro StopExisting
  SetOutPath "$INSTDIR\runtime"
  File /r "${RUNTIME}\*.*"
  SetOutPath "$INSTDIR\grafana_local"
  File "..\grafana_local\*.py"
  SetOutPath "$INSTDIR\temp_devices"
  File "..\temp_devices\Main.txt.example"
  SetOutPath "$INSTDIR"
  File "..\C_LOGS_*.py"
  File "..\Timer.py"
  File "..\build_db.py"
  File "..\start_grafana.py"
  File "..\retention.py"
  File "..\windows_app.py"
  File "..\LICENSE"
  File "..\README.md"
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  WriteRegStr HKCU "${UNINSTALL}" "DisplayName" "${NAME}"
  WriteRegStr HKCU "${UNINSTALL}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "${UNINSTALL}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegStr HKCU "${UNINSTALL}" "InstallLocation" "$INSTDIR"
  WriteRegDWORD HKCU "${UNINSTALL}" "NoModify" 1
  WriteRegDWORD HKCU "${UNINSTALL}" "NoRepair" 1
  DetailPrint "Downloading and verifying Grafana and the SQLite plugin. Please wait..."
  nsExec::ExecToLog '"$INSTDIR\runtime\python.exe" -u "$INSTDIR\windows_app.py" prepare'
  Pop $0
  ${If} $0 != 0
    MessageBox MB_OK|MB_ICONSTOP "Setup failed. Check the installation details, internet connection and available disk space, then rerun setup." /SD IDOK
    SetErrorLevel 1
    Abort
  ${EndIf}
  CreateDirectory "$SMPROGRAMS\${NAME}"
  CreateShortCut "$SMPROGRAMS\${NAME}\Open Grafana.lnk" "$INSTDIR\runtime\pythonw.exe" '"$INSTDIR\windows_app.py" start'
  CreateShortCut "$SMPROGRAMS\${NAME}\Configure collectors.lnk" "$INSTDIR\runtime\python.exe" '"$INSTDIR\windows_app.py" configure'
  CreateShortCut "$SMPROGRAMS\${NAME}\Initial Grafana password.lnk" "$WINDIR\notepad.exe" '"$INSTDIR\.grafana\live\initial-password.txt"'
  CreateShortCut "$SMPROGRAMS\${NAME}\Stop Grafana and collectors.lnk" "$INSTDIR\runtime\pythonw.exe" '"$INSTDIR\windows_app.py" stop'
  CreateShortCut "$SMPROGRAMS\${NAME}\Open collector folder.lnk" "$INSTDIR"
  CreateShortCut "$DESKTOP\${NAME}.lnk" "$INSTDIR\runtime\pythonw.exe" '"$INSTDIR\windows_app.py" start'
  CreateShortCut "$SMSTARTUP\${NAME}.lnk" "$INSTDIR\runtime\pythonw.exe" '"$INSTDIR\windows_app.py" login'
  IfSilent unattended
  Exec '"$INSTDIR\runtime\pythonw.exe" "$INSTDIR\windows_app.py" first'
  Goto done
  unattended:
  Exec '"$INSTDIR\runtime\pythonw.exe" "$INSTDIR\windows_app.py" login'
  done:
SectionEnd

Section "Uninstall"
  SetShellVarContext current
  !insertmacro StopExisting
  Delete "$SMSTARTUP\${NAME}.lnk"
  Delete "$DESKTOP\${NAME}.lnk"
  Delete "$SMPROGRAMS\${NAME}\Open Grafana.lnk"
  Delete "$SMPROGRAMS\${NAME}\Configure collectors.lnk"
  Delete "$SMPROGRAMS\${NAME}\Initial Grafana password.lnk"
  Delete "$SMPROGRAMS\${NAME}\Stop Grafana and collectors.lnk"
  Delete "$SMPROGRAMS\${NAME}\Open collector folder.lnk"
  RMDir "$SMPROGRAMS\${NAME}"
  DeleteRegKey HKCU "${UNINSTALL}"
  ; Preserve the collector databases, site settings, raw files and Grafana's user data.
  RMDir /r "$INSTDIR\runtime"
  RMDir /r "$INSTDIR\grafana_local"
  RMDir /r "$INSTDIR\.grafana\grafana-13.4.1"
  RMDir /r "$INSTDIR\.grafana\plugins-4.1.3"
  Delete "$INSTDIR\C_LOGS_v1.py"
  Delete "$INSTDIR\C_LOGS_central.py"
  Delete "$INSTDIR\C_LOGS_librenms.py"
  Delete "$INSTDIR\C_LOGS_temps.py"
  Delete "$INSTDIR\Timer.py"
  Delete "$INSTDIR\build_db.py"
  Delete "$INSTDIR\start_grafana.py"
  Delete "$INSTDIR\windows_app.py"
  Delete "$INSTDIR\retention.py"
  Delete "$INSTDIR\LICENSE"
  Delete "$INSTDIR\README.md"
  Delete "$INSTDIR\temp_devices\Main.txt.example"
  Delete "$INSTDIR\Uninstall.exe"
SectionEnd
