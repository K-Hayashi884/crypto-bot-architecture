# Start Authenticated Mobile HTTPS Dashboard Server (https://127.0.0.1:8787)
param(
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 8787
)
$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot
$env:PYTHONPATH = "src"
& (Join-Path $RepoRoot ".venv\Scripts\python.exe") -c "from pathlib import Path; from crypto_bot.reporting.dashboard_server import start_dashboard_server; start_dashboard_server(Path.cwd(), host='$BindHost', port=$Port, use_https=True)"
