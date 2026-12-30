@echo off
rem ============================================================
rem  Launch the desktop GUI **with a console** (v1.0.25).
rem  The console shows the phased startup timing and any error,
rem  so a "double click does nothing" case stays visible.
rem  NOTE: keep this file ASCII-only (Chinese breaks cmd on GBK).
rem ============================================================
chcp 65001 >nul
cd /d "%~dp0"
if not exist "logs" mkdir "logs"
if not exist ".venv\Scripts\python.exe" (
  echo [error] .venv not found. Please run setup.ps1 first.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" app.py %*
set RC=%ERRORLEVEL%
echo.
echo [exit] code=%RC%
pause
