Set-Location $PSScriptRoot
if (!(Test-Path ".venv\Scripts\python.exe")) {
    Write-Error "Create the .venv and install requirements as described in README.md."
    exit 1
}
& ".venv\Scripts\python.exe" main.py
