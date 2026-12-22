@echo off
setlocal
set "NoDefaultCurrentDirectoryInExePath=1"
cd /d "%~dp0"
title Local API Collector - Grafana
python start_grafana.py %*
if errorlevel 1 pause
