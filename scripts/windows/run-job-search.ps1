[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)][ValidatePattern('^[A-Za-z0-9_.-]+$')][string]$Database,
    [Parameter(Mandatory=$true)][string]$PsqlPath,
    [string]$PythonPath = 'py.exe',
    [ValidateRange(1,65535)][int]$Port = 5432,
    [ValidateRange(1,100)][int]$MaxQueries = 3,
    [ValidateRange(1,100)][int]$MaxRequests = 30
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'common.ps1')
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$passfile = $null
$exitCode = 1
$oldKey = $null
$keyName = $null
$oldPassfile = [Environment]::GetEnvironmentVariable('PGPASSFILE', 'Process')
$oldPassword = [Environment]::GetEnvironmentVariable('PGPASSWORD', 'Process')
$keyChanged = $false
$oldTelegramToken = [Environment]::GetEnvironmentVariable('TELEGRAM_BOT_TOKEN', 'Process')
$oldTelegramChat = [Environment]::GetEnvironmentVariable('TELEGRAM_CHAT_ID', 'Process')
$telegramChanged = $false

try {
    $directory = Initialize-JobSecretDirectory
    $search = Import-Clixml -LiteralPath (Join-Path $directory 'search.credential.xml')
    $databaseCredential = Import-Clixml -LiteralPath (Join-Path $directory 'database.credential.xml')
    if (-not ($search -is [PSCredential]) -or -not ($databaseCredential -is [PSCredential])) {
        throw 'Stored credentials are invalid; initialize them again.'
    }
    $profile = Get-Content -LiteralPath (Join-Path $repo 'discovery\profile.local.json') -Raw | ConvertFrom-Json
    $keyName = Get-SearchKeyName $profile.search_provider
    if ($search.UserName -ne $keyName) { throw 'Stored search credential does not match the selected provider.' }
    $dbUser = $databaseCredential.UserName
    if ($dbUser -ne 'job_intel_runner') { throw 'Scheduled execution requires the restricted job_intel_runner database role.' }
    $psql = (Get-Command -Name $PsqlPath -CommandType Application -ErrorAction Stop).Source
    $python = (Get-Command -Name $PythonPath -CommandType Application -ErrorAction Stop).Source
    $logDir = Join-Path $repo 'reports\automation\task-logs'
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
    $stamp = (Get-Date -Format 'yyyyMMdd-HHmmss') + '-' + [guid]::NewGuid().ToString('N').Substring(0,8)
    $stdout = Join-Path $logDir "$stamp.stdout.log"
    $stderr = Join-Path $logDir "$stamp.stderr.log"
    $preflightErr = Join-Path $logDir "$stamp.preflight.log"

    # A libpq password file must be plaintext while in use. Create it in the
    # ACL-protected directory, use exact database/user/host, remove in finally.
    $passfile = Join-Path $directory ('pgpass-' + [guid]::NewGuid().ToString('N') + '.tmp')
    $escaped = Escape-PgPass ($databaseCredential.GetNetworkCredential().Password)
    $line = "localhost:${Port}:${Database}:${dbUser}:$escaped"
    [IO.File]::WriteAllText($passfile, $line + "`n", [Text.UTF8Encoding]::new($false))
    $escaped = $null
    $line = $null
    $env:PGPASSFILE = $passfile
    Remove-Item Env:PGPASSWORD -ErrorAction SilentlyContinue

    # Fail before spending a search credit when database authentication or
    # necessary schema rights are missing. No persistent database writes here.
    $check = "SELECT has_schema_privilege('job_intel','USAGE') AND has_database_privilege(current_database(),'TEMP') AND has_table_privilege('job_intel.ats_jobs','SELECT') AND has_table_privilege('job_intel.ats_jobs','INSERT') AND has_column_privilege('job_intel.ats_jobs','first_seen_at','UPDATE') AND has_table_privilege('job_intel.posting_checks','SELECT') AND has_table_privilege('job_intel.posting_checks','INSERT') AND has_table_privilege('job_intel.job_assessments','SELECT') AND has_table_privilege('job_intel.job_assessments','INSERT') AND has_table_privilege('job_intel.import_batches','SELECT') AND has_table_privilege('job_intel.import_batches','INSERT');"
    $dbOk = & $psql -X -q -A -t -w -h localhost -p $Port -U $dbUser -d $Database -v ON_ERROR_STOP=1 -c $check 2> $preflightErr
    if ($LASTEXITCODE -ne 0 -or (($dbOk -join '').Trim() -ne 't')) {
        throw 'Database preflight failed. Check the restricted role, password and local preflight log. No search was started.'
    }

    $oldKey = [Environment]::GetEnvironmentVariable($keyName, 'Process')
    [Environment]::SetEnvironmentVariable($keyName, $search.GetNetworkCredential().Password, 'Process')
    $keyChanged = $true
    # Start-Process receives only nonsecret, validated arguments. Quoting is
    # needed for the psql executable path on Windows.
    if ($psql.Contains('"')) { throw 'Invalid psql executable path.' }
    $argumentLine = "-m automation.runner --database $Database --user $dbUser --port $Port --psql `"$psql`" --max-queries $MaxQueries --max-requests $MaxRequests --non-interactive"
    # Telegram is opt-in: only a successfully paired encrypted credential
    # file enables delivery. Existing scheduled task arguments stay unchanged.
    $telegramFile = Join-Path $directory 'telegram.credential.xml'
    if (Test-Path -LiteralPath $telegramFile) {
        $telegram = Import-Clixml -LiteralPath $telegramFile
        if (-not ($telegram -is [PSCredential]) -or $telegram.UserName -notmatch '^[1-9][0-9]{0,18}$') {
            throw 'Invalid Telegram pairing; initialize it again before scheduled delivery.'
        }
        $telegramChanged = $true
        [Environment]::SetEnvironmentVariable('TELEGRAM_BOT_TOKEN', $telegram.GetNetworkCredential().Password, 'Process')
        [Environment]::SetEnvironmentVariable('TELEGRAM_CHAT_ID', $telegram.UserName, 'Process')
        $argumentLine += ' --telegram'
    }
    $process = Start-Process -FilePath $python -ArgumentList $argumentLine -WorkingDirectory $repo -Wait -PassThru -WindowStyle Hidden -RedirectStandardOutput $stdout -RedirectStandardError $stderr
    $exitCode = $process.ExitCode
    Write-Output "Runner exit code: $exitCode"
    Write-Output "Output log: $stdout"
    Write-Output "Error log: $stderr"
} catch {
    Write-Error -Message $_.Exception.Message -ErrorAction Continue
} finally {
    if ($keyChanged) { [Environment]::SetEnvironmentVariable($keyName, $oldKey, 'Process') }
    if ($telegramChanged) {
        [Environment]::SetEnvironmentVariable('TELEGRAM_BOT_TOKEN', $oldTelegramToken, 'Process')
        [Environment]::SetEnvironmentVariable('TELEGRAM_CHAT_ID', $oldTelegramChat, 'Process')
    }
    [Environment]::SetEnvironmentVariable('PGPASSFILE', $oldPassfile, 'Process')
    [Environment]::SetEnvironmentVariable('PGPASSWORD', $oldPassword, 'Process')
    if ($passfile -and (Test-Path -LiteralPath $passfile)) {
        Remove-Item -LiteralPath $passfile -Force -ErrorAction Stop
    }
}
exit $exitCode
