# Registers a scheduled task that runs whether or not the user is logged on.
# Run this yourself in PowerShell, from the repo folder:
#
#   powershell -ExecutionPolicy Bypass -File .\register_task.ps1
#       -> "Gemini Vault Daily" at 6:00 AM
#   powershell -ExecutionPolicy Bypass -File .\register_task.ps1 -Job MetabaseSync
#       -> "Metabase Account Sync" at 5:30 AM (optional; does nothing until enabled in config.ini)
#
# The task runs as the current Windows account unless you pass -User DOMAIN\name.
# It prompts for that account's Windows password; Windows stores it so the task
# can run while you are logged off. Re-run it after a password change (or the
# task will fail with "logon failure").
param(
    [ValidateSet("GeminiVault", "MetabaseSync")]
    [string]$Job = "GeminiVault",
    [string]$User = "$env:USERDOMAIN\$env:USERNAME",
    [string]$At
)
$ErrorActionPreference = "Stop"
$repo = $PSScriptRoot
if ($Job -eq "MetabaseSync") {
    $taskName = "Metabase Account Sync"
    $script = "metabase\run_metabase_sync.ps1"
    $desc = "Creates and deactivates Metabase accounts from Google OUs (GAM). Repo: $repo"
    $limit = New-TimeSpan -Minutes 30
    if (-not $At) { $At = "5:30AM" }
} else {
    $taskName = "Gemini Vault Daily"
    $script = "run_daily.ps1"
    $desc = "Loads the prior day's Gemini prompts from Google Vault into PostgreSQL and emails a report. Repo: $repo"
    $limit = New-TimeSpan -Hours 5
    if (-not $At) { $At = "6:00AM" }
}

$cred = Get-Credential -UserName $User -Message "Windows password for $User (used only by Task Scheduler)"

$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$repo\$script`"" `
    -WorkingDirectory $repo
$trigger = New-ScheduledTaskTrigger -Daily -At $At
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit $limit `
    -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 30)

Register-ScheduledTask -TaskName $taskName -Force `
    -Description $desc `
    -Action $action -Trigger $trigger -Settings $settings `
    -User $cred.UserName -Password $cred.GetNetworkCredential().Password -RunLevel Limited |
    Select-Object TaskName, State

Write-Host "`nRegistered '$taskName' to run daily at $At as $User."
Write-Host "Test it now with:  Start-ScheduledTask -TaskName '$taskName'"
