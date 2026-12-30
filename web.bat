@echo off
rem ============================================================
rem  Launch the local web console (like / collect / comment, multi-account).
rem  This file works from ANY location (e.g. copied to the Desktop):
rem  it looks in its own folder first, then falls back to the project folder.
rem  Closing this black window stops the web server.
rem  NOTE: keep this file ASCII-only! Chinese text here breaks cmd parsing
rem        on GBK codepages (cmd reads .bat byte-wise).
rem ============================================================
chcp 65001 >nul
title Douyin Automation Console (web)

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
echo.
echo   Tried:
echo     %~dp0
echo     %~dp0\
echo     %USERPROFILE%\Desktop\2\
echo.
echo   Make sure the project folder (with .venv and main.py) still exists,
echo   or run setup.ps1 inside the project folder once.
echo.
pause
exit /b 1

:found
cd /d "%PROJECT%"
echo Project : %CD%
echo Starting web console, the browser will open in a few seconds...
echo.
".venv\Scripts\python.exe" main.py --web %*
set EXITCODE=%ERRORLEVEL%
echo.
echo [exited] code = %EXITCODE%
pause
exit /b %EXITCODE%