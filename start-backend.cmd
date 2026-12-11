@echo off
chcp 65001 >nul
setlocal

set "GODOT_AI_HOST=127.0.0.1"
set "GODOT_AI_PORT=8877"
set "GODOT_AI_DATA_DIR=%LOCALAPPDATA%\GodotAIAgent\data"
set "GODOT_AI_LOG_DIR=%LOCALAPPDATA%\GodotAIAgent\logs"
set "GODOT_AI_DATABASE_URL=sqlite+aiosqlite:///%LOCALAPPDATA:\=/%/GodotAIAgent/data/godot_ai_agent.db"

echo.
echo   Godot AI Agent Backend
echo   http://127.0.0.1:%GODOT_AI_PORT%
echo   Data dir: %LOCALAPPDATA%\GodotAIAgent
echo   Keep this window open. Press Ctrl+C to stop.
echo.

"%~dp0release\backend\godot-ai-backend.exe"

echo.
echo Backend exited. Press any key to close.
pause >nul
