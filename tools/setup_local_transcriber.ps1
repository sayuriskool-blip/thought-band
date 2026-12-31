<#
Set up transcription on this PC's own NVIDIA GPU (optional; "transcriber": "local" in config.json).

  powershell -ExecutionPolicy Bypass -File tools\setup_local_transcriber.ps1

Creates %USERPROFILE%\.thoughtband with its own Python (from uv), faster-whisper, the CUDA libraries it
needs as ordinary packages, and the large-v3 model: about 6 GB. Nothing outside that folder and uv's own
cache changes: not the system Python, not the graphics driver, no system-wide CUDA. To remove it, delete
the folder. Run it from a normal PowerShell window.
#>
$ErrorActionPreference = 'Stop'
$base = Join-Path $env:USERPROFILE '.thoughtband'
$python = Join-Path $base 'venv\Scripts\python.exe'
$model = Join-Path $base 'models\large-v3'
$child = Join-Path (Split-Path $PSScriptRoot) 'server\thoughtband\whisper_child.py'

function Invoke-Checked([string]$exe, [string[]]$arguments) {
    & $exe @arguments
    if ($LASTEXITCODE -ne 0) { throw "$exe failed with code $LASTEXITCODE" }
}

if (-not (Test-Path $python)) {
    # --managed-python: never the Microsoft Store Python, which redirects files it writes under AppData
    Invoke-Checked 'uv' @('venv', '--managed-python', '--python', '3.12', (Join-Path $base 'venv'))
}
Invoke-Checked 'uv' @('pip', 'install', '--python', $python, 'faster-whisper==1.2.1', 'ctranslate2==4.9.5', 'av==18.1.1',
    'nvidia-cublas-cu12==12.9.2.10', 'nvidia-cudnn-cu12==9.29.0.40')
Invoke-Checked $python @($child, '--download', $model, '--model', 'large-v3')
Write-Host "Ready. Set `"transcriber`": `"local`" in config.json and restart the server."
