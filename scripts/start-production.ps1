# Start the backend with .env.production only (.env.local is ignored).
# WARNING: this enables LIVE Prommt payments, OPERA/BRS writes and guest email.
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
$env:BOOKING_ENV_FILE = ".env.production"
# The live-payment guard needs this as a real process variable, set deliberately here.
$env:PROMMT_ALLOW_LIVE_CALLS = "true"
& .\.venv\Scripts\python.exe -m uvicorn app:app --host 127.0.0.1 --port 4040
