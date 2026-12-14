<#
.SYNOPSIS
    Stop and unregister the Windows logon scheduled task for agy-computeruse Remote HTTPS MCP.

.DESCRIPTION
    Stops the "AgyComputerUse-GeminiRemote" scheduled task if running, unregisters it,
    and optionally terminates any running remote_https.py background process from this folder.
#>

[CmdletBinding()]
param(
    [string]$TaskName = "AgyComputerUse-GeminiRemote",
    [switch]$KeepRunningProcess
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RemoteScript = Join-Path $ScriptDir "remote_https.py"

$ExistingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($null -ne $ExistingTask) {
    try {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    } catch {
        # Task may already be stopped.
    }
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "[OK] Stopped and unregistered scheduled task: $TaskName"
} else {
    Write-Host "[INFO] Scheduled task not found (already removed): $TaskName"
}

if (-not $KeepRunningProcess) {
    $TargetPattern = [Regex]::Escape($RemoteScript)
    $Procs = Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe' OR Name = 'python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and ($_.CommandLine -match $TargetPattern) }

    foreach ($Proc in $Procs) {
        try {
            Stop-Process -Id $Proc.ProcessId -Force -ErrorAction Stop
            Write-Host "[OK] Stopped background process PID=$($Proc.ProcessId)"
        } catch {
            Write-Warning "Failed to stop PID=$($Proc.ProcessId): $_"
        }
    }
}
