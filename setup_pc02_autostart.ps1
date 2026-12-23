<#
.SYNOPSIS
    Register Windows Scheduled Tasks for TY-JARVIS-HUB PC-02 background node.
.DESCRIPTION
    Creates/updates two scheduled tasks using C:\TY_JARVIS\.venv\Scripts\pythonw.exe:
      1. TY-JARVIS-Worker    : Runs remote_worker.py --live at user logon (windowless, battery-safe, auto-restart 3x every 1 min).
      2. TY-JARVIS-Heartbeat : Runs status_reporter.py ping every 5 minutes as a backup heartbeat.
#>

$ErrorActionPreference = "Stop"

$ProjectDir  = "E:\TY_JARVIS"
$PythonwExe  = Join-Path $ProjectDir ".venv\Scripts\pythonw.exe"
$WorkerPy    = Join-Path $ProjectDir "remote_worker.py"
$ReporterPy  = Join-Path $ProjectDir "status_reporter.py"
$CurrentUser = "$env:USERDOMAIN\$env:USERNAME"

if (-not (Test-Path $PythonwExe)) {
    throw "pythonw.exe not found at $PythonwExe. Please create the .venv first."
}
if (-not (Test-Path $WorkerPy)) {
    throw "remote_worker.py not found at $WorkerPy."
}
if (-not (Test-Path $ReporterPy)) {
    throw "status_reporter.py not found at $ReporterPy."
}

$Principal = New-ScheduledTaskPrincipal `
    -UserId $CurrentUser `
    -LogonType Interactive `
    -RunLevel Limited

# --- (a) TY-JARVIS-Worker ---
$WorkerTaskName = "TY-JARVIS-Worker"
$WorkerAction = New-ScheduledTaskAction `
    -Execute $PythonwExe `
    -Argument "`"$WorkerPy`" --live" `
    -WorkingDirectory $ProjectDir

$WorkerTrigger = New-ScheduledTaskTrigger -AtLogOn -User $CurrentUser

$WorkerSettings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Seconds 0) `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -RestartCount 3

Register-ScheduledTask `
    -TaskName $WorkerTaskName `
    -Action $WorkerAction `
    -Trigger $WorkerTrigger `
    -Settings $WorkerSettings `
    -Principal $Principal `
    -Description "TY-JARVIS-HUB PC-02 background worker (remote_worker.py --live)" `
    -Force | Out-Null

Write-Host "[OK] Registered scheduled task: $WorkerTaskName"

# --- (b) TY-JARVIS-Heartbeat ---
$HeartbeatTaskName = "TY-JARVIS-Heartbeat"
$HeartbeatAction = New-ScheduledTaskAction `
    -Execute $PythonwExe `
    -Argument "`"$ReporterPy`" ping" `
    -WorkingDirectory $ProjectDir

$HeartbeatTrigger = New-ScheduledTaskTrigger `
    -Once `
    -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes 5)
# Ensure indefinite repetition across Windows Task Scheduler versions
$HeartbeatTrigger.Repetition.Duration = ""

$HeartbeatSettings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 4)

Register-ScheduledTask `
    -TaskName $HeartbeatTaskName `
    -Action $HeartbeatAction `
    -Trigger $HeartbeatTrigger `
    -Settings $HeartbeatSettings `
    -Principal $Principal `
    -Description "TY-JARVIS-HUB PC-02 backup heartbeat every 5 minutes (status_reporter.py ping)" `
    -Force | Out-Null

Write-Host "[OK] Registered scheduled task: $HeartbeatTaskName"

# Display registered tasks summary
Get-ScheduledTask -TaskName $WorkerTaskName, $HeartbeatTaskName |
    Select-Object TaskName, State, @{Name="Execute"; Expression={$_.Actions.Execute}}, @{Name="Arguments"; Expression={$_.Actions.Arguments}} |
    Format-Table -AutoSize
