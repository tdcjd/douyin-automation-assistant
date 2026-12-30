@echo off
setlocal
rem ============================================================
rem  Create a desktop shortcut for the app in this folder.
rem  The real work (and all Chinese messages) is in make-shortcut.ps1,
rem  because .bat files are read in the system codepage and would show
rem  garbled text if they contained non-ASCII characters.
rem ============================================================

set "HERE=%~dp0"
set "PS1=%HERE%make-shortcut.ps1"

if not exist "%PS1%" (
    echo [ERROR] make-shortcut.ps1 not found next to this .bat file.
    echo         Please unzip the whole package first, then run this .bat
    echo         inside the unzipped folder.
    echo.
    pause
    exit /b 1
)

powershell -NoProfile -ExecutionPolicy Bypass -File "%PS1%"
exit /b %errorlevel%
