@echo off
rem Godot AI Agent Platform - Import plugin into a Godot project
rem Deployed by the installer to {app}\Import-Plugin.cmd
rem Pops up a folder picker; imports and enables the plugin in the chosen project.

setlocal
powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%~dp0tools\import-plugin.ps1" -Source "%~dp0godot_plugin\addons\godot_ai_agent"
if errorlevel 1 pause
endlocal
