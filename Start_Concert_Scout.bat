@echo off
REM Simple user entry point: launch Concert Scout with a double-click.
REM The path is resolved relative to this file - no machine-specific absolute paths.
setlocal
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1"
if errorlevel 1 (
  echo Start failed - see logs\startup.log
  pause
)
endlocal
