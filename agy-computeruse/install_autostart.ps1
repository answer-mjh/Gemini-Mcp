<#
.SYNOPSIS
    Register the silent Windows logon scheduled task for agy-computeruse Remote HTTPS MCP.

.DESCRIPTION
    Creates an interactive, non-elevated Windows Scheduled Task named
    "AgyComputerUse-GeminiRemote" that launches remote_https.py via pythonw.exe
    5 seconds after the current user logs on (no console window, no Session 0 service).
#>

[CmdletBinding()]
param(
    [string]$TaskName = "AgyComputerUse-GeminiRemote",
    [string]$PythonwPath = "",
    [string]$ConfigPath = "",
    [switch]$StartNow
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RemoteScript = Join-Path $ScriptDir "remote_https.py"

if (-not (Test-Path -LiteralPath $RemoteScript)) {
    throw "Cannot find remote_https.py at: $RemoteScript"
}

function Resolve-PythonwPath {
    param([string]$ExplicitPath)

    if ($ExplicitPath -and $ExplicitPath.Trim()) {
        $resolved = (Resolve-Path -LiteralPath $ExplicitPath).Path
        if (-not (Test-Path -LiteralPath $resolved)) {
            throw "Specified pythonw.exe not found: $ExplicitPath"
        }
        return $resolved
    }

    $candidates = @(
        (Join-Path $ScriptDir ".venv\Scripts\pythonw.exe"),
        (Join-Path (Split-Path -Parent $ScriptDir) ".venv\Scripts\pythonw.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python313\pythonw.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\pythonw.exe")
    )

    foreach ($cand in $candidates) {
        if (Test-Path -LiteralPath $cand) {
            return (Resolve-Path -LiteralPath $cand).Path
        }
    }

    $cmdPythonw = Get-Command "pythonw.exe" -ErrorAction SilentlyContinue
    if ($cmdPythonw -and (Test-Path -LiteralPath $cmdPythonw.Source)) {
        return $cmdPythonw.Source
    }

    $cmdPython = Get-Command "python.exe" -ErrorAction SilentlyContinue
    if ($cmdPython -and (Test-Path -LiteralPath $cmdPython.Source)) {
        $sibling = Join-Path (Split-Path -Parent $cmdPython.Source) "pythonw.exe"
        if (Test-Path -LiteralPath $sibling) {
            return $sibling
        }
    }

    throw "Unable to auto-detect pythonw.exe. Please pass -PythonwPath 'C:\path\to\pythonw.exe'."
}

$ResolvedPythonw = Resolve-PythonwPath -ExplicitPath $PythonwPath
$ArgList = "`"$RemoteScript`""

if ($ConfigPath -and $ConfigPath.Trim()) {
    $ResolvedConfig = (Resolve-Path -LiteralPath $ConfigPath).Path
    $ArgList = "$ArgList --config `"$ResolvedConfig`""
}

$CurrentUser = if ($env:USERDOMAIN) {
    "$env:USERDOMAIN\$env:USERNAME"
} else {
    $env:USERNAME
}

$Action = New-ScheduledTaskAction `
    -Execute $ResolvedPythonw `
    -Argument $ArgList `
    -WorkingDirectory $ScriptDir

$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $CurrentUser
$Trigger.Delay = "PT5S"

$Principal = New-ScheduledTaskPrincipal `
    -UserId $CurrentUser `
    -LogonType Interactive `
    -RunLevel Limited

$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Days 0) `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Principal $Principal `
    -Settings $Settings `
    -Description "Silent logon autostart for agy-computeruse Remote HTTPS MCP (24 tools)." `
    -Force | Out-Null

Write-Host "[OK] Registered scheduled task: $TaskName"
Write-Host "     User       : $CurrentUser (Interactive, Limited)"
Write-Host "     Executable : $ResolvedPythonw"
Write-Host "     Arguments  : $ArgList"
Write-Host "     Trigger    : AtLogOn (Delay PT5S)"

if ($StartNow) {
    Start-ScheduledTask -TaskName $TaskName
    Write-Host "[OK] Started scheduled task immediately: $TaskName"
}
