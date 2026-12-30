@echo off
setlocal
rem ============================================================
rem  Check for updates (and install it if you say yes).
rem  All Chinese output comes from the app itself, so this .bat
rem  stays pure ASCII to avoid codepage problems.
rem ============================================================

set "HERE=%~dp0"
set "EXE=%HERE%DouyinAuto.exe"
if not exist "%EXE%" set "EXE=%HERE%抖音自动化助手.exe"

if not exist "%EXE%" (
    echo [ERROR] App exe not found in this folder.
    echo         Unzip the whole package first, then run this .bat inside it.
    echo.
    pause
    exit /b 1
)

"%EXE%" --check-update
exit /b %errorlevel%
