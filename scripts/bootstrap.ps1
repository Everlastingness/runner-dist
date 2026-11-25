# Creates .venv and installs requirements. ASCII-only for Windows PowerShell 5.1.
$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$python = Get-Command python -ErrorAction SilentlyContinue
if (-not $python) {
    Write-Host "python not found. Install Python 3.10+ first (winget install Python.Python.3.12)"
    exit 1
}

& $python.Source -c "import sys; assert sys.version_info >= (3,10), sys.version"
if ($LASTEXITCODE -ne 0) { exit 1 }

if (-not (Test-Path ".venv")) {
    & $python.Source -m venv .venv
}

& ".\.venv\Scripts\python.exe" -m pip install --upgrade pip
& ".\.venv\Scripts\python.exe" -m pip install -r requirements.txt
Write-Host "ready: .\.venv\Scripts\python.exe run.py --probe"
