<#
.SYNOPSIS
    Install SkyGravity on Windows
#>
$ErrorActionPreference = "Stop"

$RepoRoot = Join-Path $PSScriptRoot "..\.."
if (!(Test-Path -LiteralPath (Join-Path $RepoRoot "pyproject.toml") -PathType Leaf)) {
    throw "SkyGravity source checkout not found: $RepoRoot"
}
$RepoRoot = (Resolve-Path -LiteralPath $RepoRoot).Path

Write-Host "Installing SkyGravity on Windows..."
$InstallDir = "$HOME\.skygravity"
if (!(Test-Path $InstallDir)) {
    New-Item -ItemType Directory -Path $InstallDir | Out-Null
}

$VenvPath = "$InstallDir\venv"
if (!(Test-Path $VenvPath)) {
    python -m venv $VenvPath
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

& "$VenvPath\Scripts\python.exe" -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
Push-Location -LiteralPath $RepoRoot
try {
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    & "$VenvPath\Scripts\python.exe" -m pip install -e ".[live]"
    $pipExit = $LASTEXITCODE
    $ErrorActionPreference = $prevPref
    if ($pipExit -ne 0) {
        Write-Warning "Optional live extras failed; falling back to base package..."
        & "$VenvPath\Scripts\python.exe" -m pip install -e .
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
} finally {
    Pop-Location
}

Write-Host "Running skygravity doctor..."
& "$VenvPath\Scripts\python.exe" -m skygravity.cli doctor --json
Write-Host "SkyGravity Windows installation complete."
