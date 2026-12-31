<#
Windows counterpart of install_service.sh: run the Thought Band server from startup, before anyone signs
in, and start it again within a minute if it dies.

  powershell -ExecutionPolicy Bypass -File tools\install_service.ps1 [-DataDir DIR] [-WhatIf]
  powershell -ExecutionPolicy Bypass -File tools\install_service.ps1 -Uninstall

Needs an administrator PowerShell window, because the task starts with Windows. The server itself runs as
the current user without administrator rights. No password is stored, and no firewall or network setting
is touched. Run it from the folder where the project will stay: the task points to it.

Uses the Python in %USERPROFILE%\.thoughtband\venv (made here if missing, or by setup_local_transcriber.ps1).
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$DataDir = $(if ($env:TB_DATA_DIR) { $env:TB_DATA_DIR } else { Join-Path $env:USERPROFILE 'ThoughtBand' }),
    [switch]$Uninstall
)
$ErrorActionPreference = 'Stop'
$task = 'ThoughtBand Server'
$root = Split-Path $PSScriptRoot
$tb = Join-Path $root 'server\tb.py'
$venv = Join-Path $env:USERPROFILE '.thoughtband\venv'
$python = Join-Path $venv 'Scripts\python.exe'
$DataDir = [IO.Path]::GetFullPath($DataDir)

$me = [Security.Principal.WindowsIdentity]::GetCurrent()
$admin = ([Security.Principal.WindowsPrincipal]$me).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin -and -not $WhatIfPreference) { throw 'Open PowerShell as administrator and run this again.' }
$old = Get-ScheduledTask | Where-Object { $_.TaskName -eq $task }

if ($Uninstall) {
    if ($old -and $PSCmdlet.ShouldProcess($task, 'Stop and remove the scheduled task')) {
        Stop-ScheduledTask -TaskName $task
        Unregister-ScheduledTask -TaskName $task -Confirm:$false
        Write-Host "Removed. The recordings in $DataDir were not touched."
    }
    return
}
if ($root -like '*\worktrees\*') { throw "This is a temporary working copy ($root). Run it from the permanent one." }

if (-not (Test-Path $python) -and $PSCmdlet.ShouldProcess($venv, 'Create a Python environment with uv')) {
    # Not the Microsoft Store Python: it redirects files under AppData and may not start before sign-in.
    & uv venv --managed-python --python 3.12 $venv
    if ($LASTEXITCODE -ne 0) { throw 'uv could not create the Python environment' }
}
if (-not (Test-Path (Join-Path $DataDir 'config.json')) -and $PSCmdlet.ShouldProcess($DataDir, 'Create the data folder')) {
    & $python $tb --data-dir $DataDir init
    if ($LASTEXITCODE -ne 0) { throw 'tb.py init failed' }
}

$action = New-ScheduledTaskAction -Execute $python -Argument "`"$tb`" --data-dir `"$DataDir`" serve" -WorkingDirectory $root
# The second trigger tries every minute; IgnoreNew makes that a no-op while the server is running. The task's
# own "restart on failure" is not enough: it does not react to a program that started and later exited.
$triggers = @(
    (New-ScheduledTaskTrigger -AtStartup),
    (New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 1))
)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
$principal = New-ScheduledTaskPrincipal -UserId $me.Name -LogonType S4U -RunLevel Limited

if ($PSCmdlet.ShouldProcess($task, "Install the scheduled task: $python $tb")) {
    if ($old) { Stop-ScheduledTask -TaskName $task }
    Register-ScheduledTask -TaskName $task -Action $action -Trigger $triggers -Settings $settings `
        -Principal $principal -Force | Out-Null
    Start-ScheduledTask -TaskName $task
    $port = (Get-Content (Join-Path $DataDir 'config.json') -Raw | ConvertFrom-Json).port
    if (-not $port) { $port = 8787 }
    foreach ($i in 1..15) {
        Start-Sleep -Seconds 1
        try { $ok = (Invoke-RestMethod "http://127.0.0.1:$port/health" -TimeoutSec 3).ok } catch { $ok = $false }
        if ($ok) { Write-Host "Running on port $port. Data and logs: $DataDir"; return }
    }
    throw "The server did not answer on port $port. See $DataDir\logs\server.log"
}
