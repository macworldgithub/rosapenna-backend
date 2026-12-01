# Daily tee-sheet sync for Windows Task Scheduler. Reads BRS, writes the production database.
# Log: logs\tee_sheet_sync.log
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
New-Item -ItemType Directory -Force logs | Out-Null
$env:BOOKING_ENV_FILE = ".env.production"
"=== $(Get-Date -Format s) ===" | Out-File -Append -Encoding utf8 logs\tee_sheet_sync.log
& .\.venv\Scripts\python.exe scripts\sync_tee_sheets.py 2>&1 | Out-File -Append -Encoding utf8 logs\tee_sheet_sync.log
exit $LASTEXITCODE
