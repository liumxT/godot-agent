@echo off
setlocal
powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%~dp0scripts\import-plugin.ps1"
if errorlevel 1 pause
endlocal
