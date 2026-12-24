[CmdletBinding()]
param(
    [string]$PythonPath = 'py.exe',
    [switch]$Replace
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'common.ps1')
$directory = Initialize-JobSecretDirectory
$credentialFile = Join-Path $directory 'telegram.credential.xml'
if ((Test-Path -LiteralPath $credentialFile) -and -not $Replace) {
    throw 'Telegram is already configured. Use -Replace only when intentionally re-pairing.'
}
$python = (Get-Command -Name $PythonPath -CommandType Application -ErrorAction Stop).Source
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$oldToken = [Environment]::GetEnvironmentVariable('TELEGRAM_BOT_TOKEN', 'Process')
$oldChat = [Environment]::GetEnvironmentVariable('TELEGRAM_CHAT_ID', 'Process')
$secret = Read-Host 'Enter your dedicated Telegram bot token (hidden)' -AsSecureString
Push-Location -LiteralPath $repo
try {
    if ($secret.Length -eq 0) { throw 'Bot token must be nonempty.' }
    $temp = [PSCredential]::new('bot', $secret)
    $env:TELEGRAM_BOT_TOKEN = $temp.GetNetworkCredential().Password
    $code = [guid]::NewGuid().ToString('N').Substring(0,12)
    Write-Host "In your bot's PRIVATE chat, send this exact command:"
    Write-Host "/start $code"
    Read-Host 'After sending the command on Telegram, press Enter' | Out-Null
    $chat = & $python -m notifications.telegram --pair-code $code
    if ($LASTEXITCODE -ne 0 -or (($chat -join '').Trim() -notmatch '^[1-9][0-9]{0,18}$')) {
        throw 'Private pairing failed. No Telegram credential was saved; retry with your own bot.'
    }
    $chat = ($chat -join '').Trim()
    $env:TELEGRAM_CHAT_ID = $chat
    & $python -m notifications.telegram --test-message
    if ($LASTEXITCODE -ne 0) { throw 'Test message was not confirmed; no Telegram credential was saved.' }
    $paired = [PSCredential]::new($chat, $secret)
    $paired | Export-Clixml -LiteralPath $credentialFile -Force
    Write-Output 'Private Telegram notifications configured. The next scheduled run will use this pairing.'
} finally {
    [Environment]::SetEnvironmentVariable('TELEGRAM_BOT_TOKEN', $oldToken, 'Process')
    [Environment]::SetEnvironmentVariable('TELEGRAM_CHAT_ID', $oldChat, 'Process')
    $secret.Dispose()
    Pop-Location
}
