<#
.SYNOPSIS
    Install SkyGravity on Windows
#>
$ErrorActionPreference = "Stop"

Write-Host "Installing SkyGravity on Windows..."
$InstallDir = "$HOME\.skygravity"
if (!(Test-Path $InstallDir)) {
    New-Item -ItemType Directory -Path $InstallDir | Out-Null
}

$VenvPath = "$InstallDir\venv"
if (!(Test-Path $VenvPath)) {
    python -m venv $VenvPath
}

& "$VenvPath\Scripts\python.exe" -m pip install --upgrade pip
if (Test-Path "pyproject.toml") {
    & "$VenvPath\Scripts\python.exe" -m pip install -e .
}

Write-Host "Running skygravity doctor..."
& "$VenvPath\Scripts\python.exe" -m skygravity.cli doctor --json
Write-Host "SkyGravity Windows installation complete."
