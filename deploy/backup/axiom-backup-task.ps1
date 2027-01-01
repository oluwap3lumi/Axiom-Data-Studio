# Nightly Axiom backup on Windows (local mode), ADR-028. Registers a scheduled task that runs
# as the current user at 02:15, writes a dated encrypted archive, then prunes old ones.
# Run once in PowerShell from the Axiom folder; review the paths first.
#
# Before: create the backup key pair OFF this computer's data disk and keep the private key
# offline (`uv run axiom-admin backup-keygen E:\offline\backup-identity.key`), then store the
# PUBLIC key it prints for your user: [Environment]::SetEnvironmentVariable(
#   "AXIOM_BACKUP_RECIPIENT", "<public key>", "User")
$ErrorActionPreference = "Stop"
$axiom = (Get-Location).Path
$backups = "D:\axiom-backups"          # ideally another disk, copied off-site
$admin = Join-Path $axiom ".venv\Scripts\axiom-admin.exe"
if (-not (Test-Path $admin)) { throw "Run this from the Axiom folder after setup ($admin)." }
New-Item -ItemType Directory -Force $backups | Out-Null
$runner = Join-Path $env:LOCALAPPDATA "Axiom\run-backup.ps1"
New-Item -ItemType Directory -Force (Split-Path $runner) | Out-Null
@"
`$ErrorActionPreference = 'Stop'
`$env:AXIOM_BACKUP_ENCRYPTION = 'required'
& '$admin' backup '$backups'
if (`$LASTEXITCODE -ne 0) { exit `$LASTEXITCODE }
& '$admin' backup-prune '$backups' --keep-last 3 --keep-daily 7 --keep-weekly 5 --keep-monthly 12 --confirm
exit `$LASTEXITCODE
"@ | Out-File -Encoding utf8 $runner
$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$runner`"" `
    -WorkingDirectory $axiom
$trigger = New-ScheduledTaskTrigger -Daily -At "02:15"
$options = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 6)
Register-ScheduledTask -TaskName "Axiom backup" -Action $action -Trigger $trigger -Settings $options
Write-Output "Registered 'Axiom backup' (daily 02:15). Test it: Start-ScheduledTask 'Axiom backup'"
