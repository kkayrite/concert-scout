@echo off
REM Simple user entry point: restart Concert Scout (stop then start).
setlocal
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0stop.ps1"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1"
if errorlevel 1 (
  echo Restart failed - see logs\startup.log
)
echo.
pause
endlocal
