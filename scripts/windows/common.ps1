# Shared Windows-only helpers. Run as the same standard Windows account.
Set-StrictMode -Version Latest

function Get-JobSecretDirectory {
    if ($env:OS -ne 'Windows_NT' -or -not $env:LOCALAPPDATA) {
        throw 'Windows and LOCALAPPDATA are required.'
    }
    Join-Path $env:LOCALAPPDATA 'JobSearchAutomation'
}

function Initialize-JobSecretDirectory {
    $directory = Get-JobSecretDirectory
    if (-not (Test-Path -LiteralPath $directory)) {
        New-Item -ItemType Directory -Path $directory -ErrorAction Stop | Out-Null
    }
    $item = Get-Item -LiteralPath $directory
    if (-not $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'The credential directory must be an ordinary local directory.'
    }
    $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User
    $acl = New-Object Security.AccessControl.DirectorySecurity
    $acl.SetOwner($sid)
    $acl.SetAccessRuleProtection($true, $false)
    $inheritance = [Security.AccessControl.InheritanceFlags]::ContainerInherit -bor [Security.AccessControl.InheritanceFlags]::ObjectInherit
    $rule = [Security.AccessControl.FileSystemAccessRule]::new(
        $sid, [Security.AccessControl.FileSystemRights]::FullControl,
        $inheritance, [Security.AccessControl.PropagationFlags]::None,
        [Security.AccessControl.AccessControlType]::Allow
    )
    $acl.AddAccessRule($rule)
    Set-Acl -LiteralPath $directory -AclObject $acl -ErrorAction Stop
    return $directory
}

function Get-SearchKeyName([string]$Provider) {
    switch ($Provider.ToLowerInvariant()) {
        'tavily' { return 'TAVILY_API_KEY' }
        'exa' { return 'EXA_API_KEY' }
        'brave' { return 'BRAVE_SEARCH_API_KEY' }
        default { throw 'Unsupported search provider.' }
    }
}

function Escape-PgPass([string]$Value) {
    if ($Value.Contains([string][char]0) -or $Value.Contains("`r") -or $Value.Contains("`n")) {
        throw 'Credential contains an unsupported line break or NUL.'
    }
    return $Value.Replace('\', '\\').Replace(':', '\:')
}
