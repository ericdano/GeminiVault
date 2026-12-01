# Run by Windows Task Scheduler every morning (register_task.ps1).
# Creates yesterday's Vault exports, loads any exports that have finished, and
# emails a report (see [email] in config.ini).
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
. "$PSScriptRoot\find_python.ps1"

& (Find-Python) "$PSScriptRoot\gemini_vault.py" daily --wait
exit $LASTEXITCODE
