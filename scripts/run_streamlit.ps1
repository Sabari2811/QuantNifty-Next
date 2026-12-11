$ErrorActionPreference = "Stop"

# Starts the local, read-only QuantNifty Streamlit app.
# Live data needs INDSTOCKS_API_TOKEN in .env.local (never commit it); without it
# the app still opens and Backtest & Replay works offline.
$repoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $repoRoot

if (-not (Test-Path ".venv\Scripts\python.exe")) {
    Write-Host "Creating local Python virtual environment..."
    py -3.11 -m venv .venv
}

& ".venv\Scripts\python.exe" -m pip install -e "./apps/api[ui]"
if ($LASTEXITCODE -ne 0) { throw "Dependency installation failed." }

Write-Host "Starting QuantNifty on http://localhost:8501 (READ-ONLY: no order execution)."
& ".venv\Scripts\python.exe" -m streamlit run apps/streamlit/streamlit_app.py
