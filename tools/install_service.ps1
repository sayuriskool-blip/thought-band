<#
Windows counterpart of install_service.sh: keep the Thought Band server running while you are signed in.

  powershell -ExecutionPolicy Bypass -File tools\install_service.ps1 install [-DataDir DIR]
  powershell -ExecutionPolicy Bypass -File tools\install_service.ps1 status
  powershell -ExecutionPolicy Bypass -File tools\install_service.ps1 uninstall

Run it in a normal PowerShell window, not as administrator. It makes a scheduled task for the current user
that starts the server without a window, within a minute of signing in, and again within a minute if it
ever stops. Nothing runs while nobody is signed in. No password is stored, and no firewall or network
setting is touched. Run it from the folder where the project will stay: the task points to it.

Uses the Python in %USERPROFILE%\.thoughtband\venv (made here if missing, or by setup_local_transcriber.ps1).
Installing again is safe and restarts the server, e.g. after an update or a change in config.json.
#>
param(
    [Parameter(Mandatory = $true, Position = 0)][ValidateSet('install', 'status', 'uninstall')][string]$Command,
    [string]$DataDir = $(if ($env:TB_DATA_DIR) { $env:TB_DATA_DIR } else { Join-Path $env:USERPROFILE 'ThoughtBand' }),
    [string]$TaskName = 'ThoughtBand Server'  # another name only for testing
)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot
$tb = Join-Path $root 'server\tb.py'
$venv = Join-Path $env:USERPROFILE '.thoughtband\venv'
$DataDir = [IO.Path]::GetFullPath($DataDir)
$old = Get-ScheduledTask | Where-Object { $_.TaskName -eq $TaskName -and $_.TaskPath -eq '\' }

function Get-Health([string]$dir) {
    $port = (Get-Content (Join-Path $dir 'config.json') -Raw -Encoding UTF8 | ConvertFrom-Json).port
    if (-not $port) { $port = 8787 }
    try { $ok = [bool](Invoke-RestMethod "http://127.0.0.1:$port/health" -TimeoutSec 3).ok } catch { $ok = $false }
    [pscustomobject]@{ Port = $port; Ok = $ok }
}

function Stop-Server {
    # Ending it at any moment is safe: nothing is confirmed to the watch before it is on disk.
    Disable-ScheduledTask -TaskName $TaskName | Out-Null
    Stop-ScheduledTask -TaskName $TaskName
    # The task counts as stopped a moment before its program is really gone.
    if ($old.Actions[0].Arguments -match '--data-dir "([^"]+)"' -and (Test-Path (Join-Path $Matches[1] 'config.json'))) {
        $dir = $Matches[1]
        foreach ($i in 1..30) {
            if (-not (Get-Health $dir).Ok) { break }
            Start-Sleep -Milliseconds 500
        }
    }
}

if ($Command -eq 'status') {
    if (-not $old) { Write-Host 'Not installed.'; exit 1 }
    $info = Get-ScheduledTaskInfo -TaskName $TaskName
    if ($old.Actions[0].Arguments -match '--data-dir "([^"]+)"') { $DataDir = $Matches[1] }
    $h = Get-Health $DataDir
    Write-Host "Task:    $($old.State), last started $($info.LastRunTime)"
    Write-Host "Server:  $(if ($h.Ok) { 'answering' } else { 'NOT answering' }) on port $($h.Port)"
    Write-Host "Data:    $DataDir"
    Write-Host "Log:     $DataDir\logs\server.log"
    if (-not $h.Ok) { exit 1 }
    return
}

if ($Command -eq 'uninstall') {
    if (-not $old) { Write-Host 'Not installed.'; return }
    Stop-Server
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host 'Removed. The recordings were not touched.'
    return
}

$isDefault = $TaskName -eq 'ThoughtBand Server'
if ($isDefault -and $root -like '*\worktrees\*') { throw "This is a temporary working copy ($root). Run it from the permanent one." }
if (-not (Test-Path (Join-Path $venv 'Scripts\pythonw.exe'))) {
    # Not the Microsoft Store Python, which redirects files it writes under AppData.
    & uv venv --managed-python --python 3.12 $venv
    if ($LASTEXITCODE -ne 0) { throw 'uv could not create the Python environment' }
}
if (-not (Test-Path (Join-Path $DataDir 'config.json'))) {
    & (Join-Path $venv 'Scripts\python.exe') $tb --data-dir $DataDir init
    if ($LASTEXITCODE -ne 0) { throw 'tb.py init failed' }
}
if ($old) { Stop-Server }
if ((Get-Health $DataDir).Ok) {
    if ($old) { Enable-ScheduledTask -TaskName $TaskName | Out-Null }
    throw 'Another copy of the server is already using this port. Close it first.'
}

$action = New-ScheduledTaskAction -Execute (Join-Path $venv 'Scripts\pythonw.exe') `
    -Argument "`"$tb`" --data-dir `"$DataDir`" serve" -WorkingDirectory $root
# Tries every minute, forever; IgnoreNew makes that a no-op while the server runs. This also covers signing in:
# a separate sign-in trigger would need administrator rights.
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 1)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -Priority 6
$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName
foreach ($i in 1..20) {
    Start-Sleep -Seconds 1
    $h = Get-Health $DataDir
    if ($h.Ok) { Write-Host "Running on port $($h.Port). Data and logs: $DataDir"; return }
}
throw "The server did not answer on port $($h.Port). See $DataDir\logs\server.log"
