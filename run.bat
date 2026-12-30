@echo off
rem ============================================================
rem  Run the project from the command line (no web console).
rem  Usage:  run.bat --dry-run     detect only, no actions
rem          run.bat --target 89463861507
rem          run.bat --yes         real run
rem  Works from any location: looks in its own folder first, then the project.
rem  NOTE: keep this file ASCII-only (Chinese text breaks cmd parsing on GBK).
rem ============================================================
chcp 65001 >nul
title Douyin Automation (cli)

set "PROJECT=%~dp0"
if exist "%PROJECT%.venv\Scripts\python.exe" goto found
if exist "%~dp0\.venv\Scripts\python.exe" (
    set "PROJECT=%~dp0\"
    goto found
)
if exist "%USERPROFILE%\Desktop\2\.venv\Scripts\python.exe" (
    set "PROJECT=%USERPROFILE%\Desktop\2\"
    goto found
)
if exist "%~dp0..\.venv\Scripts\python.exe" (
    set "PROJECT=%~dp0..\"
    goto found
)

echo [ERROR] Project environment (.venv) not found.
echo   Tried: %~dp0 and %~dp0\
echo   Run setup.ps1 inside the project folder first.
pause
exit /b 1

:found
cd /d "%PROJECT%"
echo Project : %CD%

set "ARGS=%*"
if "%ARGS%"=="" (
    set "ARGS=--dry-run"
    echo [info] No arguments - running in SAFE mode: --dry-run
    echo.
)

".venv\Scripts\python.exe" main.py %ARGS%
set EXITCODE=%ERRORLEVEL%

echo.
echo [done] exit code = %EXITCODE%
pause
exit /b %EXITCODE%