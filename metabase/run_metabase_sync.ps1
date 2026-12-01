# Run by Windows Task Scheduler (register_task.ps1 -Job MetabaseSync).
# Does nothing until [metabase_sync] enabled = true in config.ini.
$ErrorActionPreference = "Stop"
$repo = Split-Path $PSScriptRoot -Parent
Set-Location $repo
. "$repo\find_python.ps1"

& (Find-Python) "$PSScriptRoot\metabase_sync.py"
exit $LASTEXITCODE
