# Daily tee-sheet sync for Windows Task Scheduler. Reads BRS, writes the production database.
# Log: logs\tee_sheet_sync.log
# cmd /c does the redirection: Windows PowerShell 5.1 treats a native program's stderr lines
# (Python logging, tracebacks) as fatal errors when piped with 2>&1.
Set-Location (Split-Path $PSScriptRoot -Parent)
New-Item -ItemType Directory -Force logs | Out-Null
$env:BOOKING_ENV_FILE = ".env.production"
$env:PYTHONIOENCODING = "utf-8"
# Longer MongoDB timeout for this script only: the Atlas link from this PC can be slow.
$env:MONGODB_TIMEOUT_MS = "30000"
Add-Content -Encoding utf8 logs\tee_sheet_sync.log "=== $(Get-Date -Format s) ==="
cmd /c ".venv\Scripts\python.exe scripts\sync_tee_sheets.py >> logs\tee_sheet_sync.log 2>&1"
$code = $LASTEXITCODE
Add-Content -Encoding utf8 logs\tee_sheet_sync.log "=== exit code $code ==="
exit $code
