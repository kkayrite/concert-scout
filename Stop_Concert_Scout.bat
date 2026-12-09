@echo off
REM Simple user entry point: graceful stop of Concert Scout.
setlocal
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0stop.ps1"
echo.
pause
endlocal
