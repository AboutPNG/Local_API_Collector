@echo off
setlocal EnableExtensions
rem Don't let a program named python.exe in this folder be run in place of the real Python
set "NoDefaultCurrentDirectoryInExePath=1"
title Wireless Collector - dependency check
cd /d "%~dp0"

set "FAILED=0"
set "MIN_MAJOR=3"
set "MIN_MINOR=9"

echo ============================================================
echo  Wireless Collector - checking and installing dependencies
echo ============================================================
echo.

rem --- Python -----------------------------------------------------------------
rem Timer.py and Start_Dashboard.bat both run "python", so that exact command must work.
rem This runs Python rather than looking for the file, because Windows includes a "python"
rem shortcut that only opens the Microsoft Store.
echo [1/4] Python
python -c "import sys; sys.exit(0 if sys.version_info >= (%MIN_MAJOR%, %MIN_MINOR%) else 1)" >nul 2>&1
if not errorlevel 1 goto python_ok

python --version >nul 2>&1
if not errorlevel 1 (
    echo       Your Python is older than %MIN_MAJOR%.%MIN_MINOR%.
) else (
    echo       Python was not found.
)

where winget >nul 2>&1
if errorlevel 1 goto python_manual

echo       Installing Python 3.12 with winget...
winget install --id Python.Python.3.12 --exact --silent --accept-source-agreements --accept-package-agreements
if errorlevel 1 goto python_manual
echo.
echo       Python was installed. Windows only updates PATH for new windows,
echo       so close this window and run Install_Dependencies.bat again.
goto finish_pause

:python_manual
echo.
echo       Could not install Python automatically. Install it from
echo       https://www.python.org/downloads/windows/ and tick
echo       "Add python.exe to PATH" in the installer, then run this again.
set "FAILED=1"
goto finish

:python_ok
for /f "delims=" %%V in ('python --version 2^>^&1') do echo       OK - %%V
echo.

rem --- pip --------------------------------------------------------------------
echo [2/4] pip
python -m pip --version >nul 2>&1
if not errorlevel 1 goto pip_ok
echo       pip was not found. Installing it...
python -m ensurepip --upgrade
python -m pip --version >nul 2>&1
if not errorlevel 1 goto pip_ok
echo       Could not install pip.
set "FAILED=1"
goto finish

:pip_ok
echo       OK
echo.

rem --- Packages ---------------------------------------------------------------
rem Name and minimum version. pip only downloads a package if it is missing or too old.
rem The minimums for requests, urllib3 and cryptography include their published security fixes.
echo [3/4] Python packages
call :ensure requests 2.32.4
call :ensure urllib3 2.5.0
call :ensure cryptography 44.0.1
call :ensure keyring 24.0
call :ensure pandas 2.0
call :ensure plotly 5.0
call :ensure streamlit 1.37
call :ensure openpyxl 3.1
echo.

rem --- Final check ------------------------------------------------------------
echo [4/4] Checking that everything loads
python -c "import requests, urllib3, cryptography, keyring, pandas, numpy, plotly, streamlit, openpyxl, sqlite3; print('      OK - all packages load')"
if errorlevel 1 (
    echo       A package failed to load. See the error above.
    set "FAILED=1"
)
python -c "import keyring; b = keyring.get_keyring(); ok = 'fail' not in type(b).__module__ and 'null' not in type(b).__module__; print('      OK - credential store: ' + type(b).__name__ if ok else '      WARNING - no credential store found'); import sys; sys.exit(0 if ok else 1)"
if errorlevel 1 (
    echo       Set collector credentials via environment variables instead - see each script's header.
)

:finish
echo.
echo ============================================================
if "%FAILED%"=="0" (
    echo  All dependencies are ready.
    echo.
    echo  Next steps - see README.md for full details:
    echo    1. Set up each collector you use, once:
    echo         python C_LOGS_v1.py --setup
    echo         python C_LOGS_central.py --setup
    echo         python C_LOGS_librenms.py --setup
    echo         python C_LOGS_temps.py --setup
    echo    2. Run  python Timer.py  to poll every 15 minutes.
    echo    3. Run  Start_Dashboard.bat  for Grafana. First launch downloads Grafana and SQLite support.
    echo       Sign in as admin with the password in .grafana\live\initial-password.txt
    echo       For a separate preview with sample data, run  Start_Dashboard.bat --demo
    echo       The optional Streamlit reports use Start_Streamlit.bat - see README.md.
) else (
    echo  Some dependencies are NOT ready. See the messages above.
    echo  If this machine uses a web proxy, set HTTPS_PROXY first:
    echo      set HTTPS_PROXY=http://your-proxy:port
)
echo ============================================================

:finish_pause
echo.
pause
endlocal & exit /b %FAILED%

rem --- Subroutine: check one package and install or upgrade it if needed ------
:ensure
python -m pip show %~1 >nul 2>&1
if errorlevel 1 (
    echo       %~1 - missing, installing...
) else (
    echo       %~1 - installed, checking it is at least version %~2
)
python -m pip install --quiet --disable-pip-version-check "%~1>=%~2"
if errorlevel 1 (
    echo       %~1 - FAILED to install
    set "FAILED=1"
)
exit /b 0
