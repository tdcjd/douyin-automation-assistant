@echo off
rem ============================================================
rem  Launch the desktop GUI **without a console** (v1.0.25).
rem  This is the normal "just use the app" launcher: no black
rem  console window, only the login window / main window.
rem  All console output goes to logs\run-*.log and logs\startup-*.log
rem  (the app writes those itself; pythonw has no console).
rem  NOTE: keep this file ASCII-only (Chinese breaks cmd on GBK).
rem ============================================================
chcp 65001 >nul
cd /d "%~dp0"
if not exist "logs" mkdir "logs"
if not exist ".venv\Scripts\pythonw.exe" (
  echo [error] .venv not found. Please run setup.ps1 first.
  pause
  exit /b 1
)
start "" ".venv\Scripts\pythonw.exe" app.py %*
exit /b 0
