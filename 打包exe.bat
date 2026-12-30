@echo off
rem ============================================================
rem  Double-click this file to build the desktop app (exe).
rem  It creates:  dist\DouyinAuto\DouyinAuto.exe
rem          and: dist\<Chinese name>\<Chinese name>.exe  + .zip
rem
rem  NOTE: keep this file ASCII-only (Chinese text breaks cmd parsing).
rem ============================================================
chcp 65001 >nul
title Build Douyin Auto (exe)

set "PROJECT=%~dp0"
if exist "%PROJECT%.venv\Scripts\python.exe" goto found
if exist "%~dp0\.venv\Scripts\python.exe" (
    set "PROJECT=%~dp0\"
    goto found
)
echo [ERROR] .venv not found. Run setup.ps1 in the project folder first.
pause
exit /b 1

:found
cd /d "%PROJECT%"
echo Project : %CD%
echo.
echo Building the desktop app. This takes a few minutes...
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File ".\build_exe.ps1"
echo.
echo Done. Press any key to close.
pause
