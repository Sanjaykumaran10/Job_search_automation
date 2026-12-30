[CmdletBinding()]
param(
    [ValidateSet('tavily', 'exa', 'brave')][string]$Provider = 'tavily',
    [ValidateSet('job_intel_runner')][string]$DatabaseUser = 'job_intel_runner',
    [switch]$Replace
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'common.ps1')
$directory = Initialize-JobSecretDirectory
$searchFile = Join-Path $directory 'search.credential.xml'
$dbFile = Join-Path $directory 'database.credential.xml'
if (-not $Replace -and ((Test-Path -LiteralPath $searchFile) -or (Test-Path -LiteralPath $dbFile))) {
    throw 'Credentials already exist. Use -Replace only when intentionally rotating them.'
}
$keyName = Get-SearchKeyName $Provider
$searchSecret = Read-Host "Enter $Provider API key (hidden)" -AsSecureString
$dbSecret = Read-Host "Enter the PostgreSQL password for $DatabaseUser (hidden)" -AsSecureString
try {
    if ($searchSecret.Length -eq 0 -or $dbSecret.Length -eq 0) {
        throw 'Both credentials must be nonempty.'
    }
    $search = [PSCredential]::new($keyName, $searchSecret)
    $database = [PSCredential]::new($DatabaseUser, $dbSecret)
    # On Windows PSCredential exported via CLIXML is encrypted for this user/machine.
    $search | Export-Clixml -LiteralPath $searchFile -Force
    $database | Export-Clixml -LiteralPath $dbFile -Force
    Write-Output 'Encrypted credentials saved outside the repository for this Windows user.'
} finally {
    $searchSecret.Dispose()
    $dbSecret.Dispose()
}
