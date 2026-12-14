@echo off
rem Don't let a program named python.exe in this folder be run in place of the real Python
set "NoDefaultCurrentDirectoryInExePath=1"
rem Run from the folder this file is in, wherever that is and whoever is signed in
cd /d "%~dp0"

rem HTTPS when a certificate exists (make one with: python make_dashboard_cert.py)
set "CERT=.streamlit\dashboard_cert.pem"
set "KEY=.streamlit\dashboard_key.pem"
set "TLS="
if exist "%CERT%" if exist "%KEY%" set "TLS=--server.sslCertFile=%CERT% --server.sslKeyFile=%KEY%"
if defined TLS goto start
echo ==========================================================================
echo  WARNING: no HTTPS certificate, so the login password and data are sent
echo  unencrypted. Run  python make_dashboard_cert.py  and then start this again.
echo ==========================================================================
echo.

:start
rem viewer: hides Deploy, Rerun and Clear cache from people using the dashboard
rem gatherUsageStats: don't send usage statistics to Streamlit
python -m streamlit run dashboard.py --client.toolbarMode=viewer --browser.gatherUsageStats=false %TLS%
pause
