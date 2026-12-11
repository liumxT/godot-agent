param(
    [string]$ProjectPath = "",
    [string]$Source = "",
    [switch]$Force,
    [switch]$Quiet
)

$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Windows.Forms

function Show-Result([string]$message, [string]$icon = "Information") {
    if ($Quiet) {
        Write-Host $message
        return
    }
    [System.Windows.Forms.MessageBox]::Show($message, "Godot AI Agent", "OK", $icon) | Out-Null
}

function Get-PluginSource {
    if (-not [string]::IsNullOrWhiteSpace($Source)) {
        $explicit = (Resolve-Path $Source -ErrorAction Stop).Path
        if (Test-Path (Join-Path $explicit "plugin.cfg")) {
            return $explicit
        }
        throw "指定的插件源目录里没有 plugin.cfg：`n$explicit"
    }
    $installed = Join-Path $env:LOCALAPPDATA "Programs\GodotAIAgent\godot_plugin\addons\godot_ai_agent"
    if (Test-Path (Join-Path $installed "plugin.cfg")) {
        return (Resolve-Path $installed).Path
    }
    $repo = Join-Path $PSScriptRoot "..\apps\godot-plugin\addons\godot_ai_agent"
    if (Test-Path (Join-Path $repo "plugin.cfg")) {
        return (Resolve-Path $repo).Path
    }
    throw "找不到插件源目录（安装目录和仓库里都没有 godot_ai_agent）。"
}

function Get-PluginVersion([string]$pluginDir) {
    $cfg = Join-Path $pluginDir "plugin.cfg"
    if (-not (Test-Path $cfg)) {
        return ""
    }
    $text = [System.IO.File]::ReadAllText($cfg)
    $match = [regex]::Match($text, '(?m)^\s*version\s*=\s*"([^"]*)"')
    if ($match.Success) {
        return $match.Groups[1].Value
    }
    return ""
}

function Test-PluginEnabled([string]$projectFile) {
    $entry = "res://addons/godot_ai_agent/plugin.cfg"
    $text = [System.IO.File]::ReadAllText($projectFile)
    return $text.Contains($entry)
}

# 按文件内容（相对路径 + SHA256）判断插件是否需要更新。
# 不能只看 plugin.cfg 的 version：开发期版本号不递增，会导致内容不同却跳过复制。
function Test-PluginContentEqual([string]$sourceDir, [string]$targetDir) {
    if (-not (Test-Path $targetDir)) {
        return $false
    }
    $sourceFiles = @(Get-ChildItem $sourceDir -Recurse -File)
    $targetFiles = @(Get-ChildItem $targetDir -Recurse -File)
    if ($sourceFiles.Count -ne $targetFiles.Count) {
        return $false
    }
    foreach ($file in $sourceFiles) {
        $relative = $file.FullName.Substring($sourceDir.Length + 1)
        $targetFile = Join-Path $targetDir $relative
        if (-not (Test-Path $targetFile)) {
            return $false
        }
        if ((Get-FileHash $file.FullName -Algorithm SHA256).Hash -ne
            (Get-FileHash $targetFile -Algorithm SHA256).Hash) {
            return $false
        }
    }
    return $true
}

function Write-ImportLog([string]$message) {
    try {
        $logDir = Join-Path $env:LOCALAPPDATA "GodotAIAgent\logs"
        if (-not (Test-Path $logDir)) {
            New-Item -ItemType Directory -Path $logDir -Force | Out-Null
        }
        $line = (Get-Date -Format "yyyy-MM-dd HH:mm:ss") + " " +
            $message.Replace("`r", " ").Replace("`n", " | ")
        Add-Content -Path (Join-Path $logDir "import.log") -Value $line -Encoding UTF8
    } catch {
        # 日志写入失败不影响导入结果
    }
}

function Enable-Plugin([string]$projectFile) {
    $entry = "res://addons/godot_ai_agent/plugin.cfg"
    $text = [System.IO.File]::ReadAllText($projectFile)
    $sectionRegex = [regex]'(?m)^\[editor_plugins\]\s*$'
    $enabledRegex = [regex]'(?m)^enabled=PackedStringArray\((.*)\)\s*$'
    $changed = $false

    if ($sectionRegex.IsMatch($text)) {
        $match = $enabledRegex.Match($text)
        if ($match.Success) {
            $inner = $match.Groups[1].Value
            if ($inner -notlike "*$entry*") {
                if ($inner.Trim().Length -eq 0) {
                    $newInner = "`"$entry`""
                } else {
                    $newInner = $inner.TrimEnd() + ", `"$entry`""
                }
                $text = $text.Substring(0, $match.Index) +
                    "enabled=PackedStringArray($newInner)" +
                    $text.Substring($match.Index + $match.Length)
                $changed = $true
            }
        } elseif ($text -like "*$entry*") {
            # 已包含该插件但数组跨行书写，保持不变
        } else {
            $header = $sectionRegex.Match($text)
            $newline = if ($text.Contains("`r`n")) { "`r`n" } else { "`n" }
            $insertAt = $header.Index + $header.Length
            $text = $text.Insert($insertAt, $newline + "enabled=PackedStringArray(`"$entry`")")
            $changed = $true
        }
    } else {
        $newline = if ($text.Contains("`r`n")) { "`r`n" } else { "`n" }
        if (-not $text.EndsWith($newline)) { $text += $newline }
        $text += $newline + "[editor_plugins]" + $newline + "enabled=PackedStringArray(`"$entry`")" + $newline
        $changed = $true
    }

    if ($changed) {
        [System.IO.File]::WriteAllText($projectFile, $text, (New-Object System.Text.UTF8Encoding($false)))
    }
    return $changed
}

try {
    $source = Get-PluginSource

    if ([string]::IsNullOrWhiteSpace($ProjectPath)) {
        $dialog = New-Object System.Windows.Forms.FolderBrowserDialog
        $dialog.Description = "请选择 Godot 项目文件夹（里面要有 project.godot）"
        $dialog.ShowNewFolderButton = $false
        if ($dialog.ShowDialog() -ne [System.Windows.Forms.DialogResult]::OK) {
            exit 0
        }
        $ProjectPath = $dialog.SelectedPath
    }

    $ProjectPath = (Resolve-Path $ProjectPath).Path
    $projectFile = Join-Path $ProjectPath "project.godot"
    if (-not (Test-Path $projectFile)) {
        throw "所选文件夹不是 Godot 项目（没有找到 project.godot）：`n$ProjectPath"
    }

    $addonsDir = Join-Path $ProjectPath "addons"
    if (-not (Test-Path $addonsDir)) {
        New-Item -ItemType Directory -Path $addonsDir | Out-Null
    }
    $target = Join-Path $addonsDir "godot_ai_agent"

    $sourceVersion = Get-PluginVersion $source

    if (-not $Force -and (Test-PluginContentEqual $source $target)) {
        if (Test-PluginEnabled $projectFile) {
            Write-ImportLog ("已是最新（内容一致）：" + $ProjectPath)
            Show-Result ("插件已是最新版本，无需重复导入。`n`n项目：" + $ProjectPath)
        } else {
            Enable-Plugin $projectFile | Out-Null
            Write-ImportLog ("内容一致，已重新启用：" + $ProjectPath)
            Show-Result ("插件文件已是最新版本，已重新启用。`n`n项目：" + $ProjectPath)
        }
        exit 0
    }

    if (Test-Path $target) {
        Remove-Item $target -Recurse -Force
    }
    Copy-Item $source $target -Recurse -Force

    Enable-Plugin $projectFile | Out-Null

    $versionLabel = if ($sourceVersion -ne "") { "v" + $sourceVersion } else { "未知版本" }
    Write-ImportLog ("已导入（" + $versionLabel + "）：" + $ProjectPath)
    Show-Result ("已导入并启用插件（" + $versionLabel + "）。`n`n项目：" + $ProjectPath + "`n来源：" + $source + "`n`n下一步：用 Godot 4.5+ 打开项目，右侧点「Godot AI Agent 连接」→「连接」。`n如果提示缺少客户端凭证，请让助手完成一次客户端登记。")
} catch {
    Write-ImportLog ("导入失败：" + $_.Exception.Message + " 项目：" + $ProjectPath)
    Show-Result ("导入失败：`n" + $_.Exception.Message) "Error"
    exit 1
}
