# One-click E1-E4 runner for FormaCut experiments (Windows PowerShell).
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Push-Location $root
try {
    $env:PYTHONUTF8 = '1'
    $py = if (Get-Command python -ErrorAction SilentlyContinue) { 'python' } else { 'python3' }
    & $py -B experiments\run_experiments.py @args
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
