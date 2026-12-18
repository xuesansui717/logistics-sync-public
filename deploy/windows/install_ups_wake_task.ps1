$ErrorActionPreference = "Stop"

$taskName = "Logistics UPS Nightly Wake"
$workdir = "C:\logistics-tail"
$keepAwakeScript = Join-Path $workdir "keep_ups_awake.ps1"

if (-not (Test-Path $keepAwakeScript)) {
    throw "Missing keep-awake script: $keepAwakeScript"
}

$action = New-ScheduledTaskAction `
    -Execute "powershell.exe" `
    -Argument "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$keepAwakeScript`" -Hours 8"
$trigger = New-ScheduledTaskTrigger -Daily -At "00:00"
$settings = New-ScheduledTaskSettingsSet `
    -WakeToRun `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 9)
$principal = New-ScheduledTaskPrincipal `
    -UserId "SYSTEM" `
    -LogonType ServiceAccount `
    -RunLevel Highest

Register-ScheduledTask `
    -TaskName $taskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Principal $principal `
    -Description "Wake Windows before the 00:05 UPS full refresh; stop on server success, with an 8-hour fallback." `
    -Force | Out-Null

Get-ScheduledTask -TaskName $taskName | Select-Object TaskName, State
