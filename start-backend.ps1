$env:GODOT_AI_HOST = '127.0.0.1'
$env:GODOT_AI_PORT = '8877'
$env:GODOT_AI_DATA_DIR = "$env:LOCALAPPDATA\GodotAIAgent\data"
$env:GODOT_AI_LOG_DIR = "$env:LOCALAPPDATA\GodotAIAgent\logs"
$env:GODOT_AI_DATABASE_URL = "sqlite+aiosqlite:///" + ($env:LOCALAPPDATA -replace '\\', '/') + "/GodotAIAgent/data/godot_ai_agent.db"
$env:GODOT_AI_AGENT_APPROVAL_MODE = 'balanced'

Set-Location $PSScriptRoot
& "$PSScriptRoot\release\backend\godot-ai-backend.exe"
