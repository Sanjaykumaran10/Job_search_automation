[CmdletBinding(SupportsShouldProcess=$true)]
param(
    [Parameter(Mandatory=$true)][ValidatePattern('^[A-Za-z0-9_.-]+$')][string]$Database,
    [Parameter(Mandatory=$true)][string]$PsqlPath,
    [string]$PythonPath = 'py.exe',
    [ValidatePattern('^([01][0-9]|2[0-3]):[0-5][0-9]$')][string]$At = '09:00',
    [ValidateRange(1,65535)][int]$Port = 5432,
    [ValidateRange(1,100)][int]$MaxQueries = 3,
    [ValidateRange(1,100)][int]$MaxRequests = 30,
    [switch]$AllowBattery,
    [switch]$Replace
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'common.ps1')
$taskName = 'JobSearchAutomation-Daily'
$directory = Get-JobSecretDirectory
if (-not (Test-Path -LiteralPath (Join-Path $directory 'search.credential.xml')) -or
    -not (Test-Path -LiteralPath (Join-Path $directory 'database.credential.xml'))) {
    throw 'Initialize and manually test protected credentials before registering a task.'
}
if ((Get-ScheduledTask -TaskName $taskName -TaskPath '\' -ErrorAction SilentlyContinue) -and -not $Replace) {
    throw 'Task already exists. Use -Replace only to intentionally update it.'
}
$psql = (Get-Command -Name $PsqlPath -CommandType Application -ErrorAction Stop).Source
$python = (Get-Command -Name $PythonPath -CommandType Application -ErrorAction Stop).Source
$powerShell = (Get-Command powershell.exe -CommandType Application -ErrorAction Stop).Source
$script = (Resolve-Path (Join-Path $PSScriptRoot 'run-job-search.ps1')).Path
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
if ($psql.Contains('"') -or $python.Contains('"') -or $script.Contains('"')) {
    throw 'Invalid executable or script path.'
}
$arguments = "-NoProfile -NonInteractive -File `"$script`" -Database $Database -PsqlPath `"$psql`" -PythonPath `"$python`" -Port $Port -MaxQueries $MaxQueries -MaxRequests $MaxRequests"
$action = New-ScheduledTaskAction -Execute $powerShell -Argument $arguments -WorkingDirectory $repo
# Start at the next future occurrence, not an already-missed time today.
# StartWhenAvailable should catch future missed runs, not immediately consume
# credits for the day on which the task was first registered.
$clock = [datetime]::ParseExact($At, 'HH:mm', [Globalization.CultureInfo]::InvariantCulture)
$now = Get-Date
$time = $now.Date.Add($clock.TimeOfDay)
if ($time -le $now) { $time = $time.AddDays(1) }
$trigger = New-ScheduledTaskTrigger -Daily -At $time
$current = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $current -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 2) -AllowStartIfOnBatteries:$AllowBattery -DontStopIfGoingOnBatteries:$AllowBattery
if ($PSCmdlet.ShouldProcess($taskName, "Register daily task at $At local time for $current (first run $($time.ToString('yyyy-MM-dd HH:mm')))")) {
    Register-ScheduledTask -TaskName $taskName -TaskPath '\' -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Description 'Local job discovery, ATS verification and PostgreSQL storage.' -Force:$Replace | Out-Null
    Write-Output "Registered $taskName at $At local time. First run: $($time.ToString('yyyy-MM-dd HH:mm')). Only runs while this Windows user is signed in. No wake timer configured."
}
