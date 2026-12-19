# Creates .venv + installs deps on first run, starts AETHER and opens the browser.
param([switch]$Demo, [int]$Port = 8073)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
if (-not (Test-Path .venv\Scripts\python.exe)) {
    python -m venv .venv
    .venv\Scripts\python -m pip install -r requirements.txt
}
Start-Job { Start-Sleep 2; Start-Process "http://127.0.0.1:$using:Port" } | Out-Null
$a = @("-m", "server", "--port", $Port); if ($Demo) { $a += "--demo" }
.venv\Scripts\python @a
