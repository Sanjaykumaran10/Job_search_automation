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
    $sections = [Security.AccessControl.AccessControlSections]::Access
    $inheritance = [Security.AccessControl.InheritanceFlags]::ContainerInherit -bor [Security.AccessControl.InheritanceFlags]::ObjectInherit

    # Read only the discretionary ACL (DACL). The generic Set-Acl cmdlet
    # can attempt to persist owner/audit sections and require SeSecurityPrivilege.
    # Neither ownership nor the system audit ACL needs changing here.
    if ($PSVersionTable.PSEdition -eq 'Core') {
        $acl = [IO.FileSystemAclExtensions]::GetAccessControl($item, $sections)
    } else {
        $acl = $item.GetAccessControl($sections)
    }
    $rules = @($acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]))
    $alreadyPrivate = $false
    if ($acl.AreAccessRulesProtected -and $rules.Count -eq 1) {
        $existing = $rules[0]
        $alreadyPrivate = (
            $existing.IdentityReference.Value -eq $sid.Value -and
            $existing.AccessControlType -eq [Security.AccessControl.AccessControlType]::Allow -and
            ($existing.FileSystemRights -band [Security.AccessControl.FileSystemRights]::FullControl) -eq [Security.AccessControl.FileSystemRights]::FullControl -and
            $existing.InheritanceFlags -eq $inheritance -and
            $existing.PropagationFlags -eq [Security.AccessControl.PropagationFlags]::None -and
            -not $existing.IsInherited
        )
    }
    if (-not $alreadyPrivate) {
        # Modify the DACL in memory and apply it once; never assign owner or
        # auditing permissions. Remove inherited and explicit grants before
        # adding the current user's inheritable full-control rule.
        $acl.SetAccessRuleProtection($true, $false)
        foreach ($existing in @($acl.GetAccessRules($true, $false, [Security.Principal.SecurityIdentifier]))) {
            $acl.RemoveAccessRuleSpecific($existing)
        }
        $rule = [Security.AccessControl.FileSystemAccessRule]::new(
            $sid, [Security.AccessControl.FileSystemRights]::FullControl,
            $inheritance, [Security.AccessControl.PropagationFlags]::None,
            [Security.AccessControl.AccessControlType]::Allow
        )
        $acl.AddAccessRule($rule)
        if ($PSVersionTable.PSEdition -eq 'Core') {
            [IO.FileSystemAclExtensions]::SetAccessControl($item, $acl)
            $acl = [IO.FileSystemAclExtensions]::GetAccessControl($item, $sections)
        } else {
            $item.SetAccessControl($acl)
            $acl = $item.GetAccessControl($sections)
        }
        $rules = @($acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]))
        if (-not $acl.AreAccessRulesProtected -or $rules.Count -ne 1 -or
            $rules[0].IdentityReference.Value -ne $sid.Value -or
            $rules[0].AccessControlType -ne [Security.AccessControl.AccessControlType]::Allow -or
            ($rules[0].FileSystemRights -band [Security.AccessControl.FileSystemRights]::FullControl) -ne [Security.AccessControl.FileSystemRights]::FullControl -or
            $rules[0].InheritanceFlags -ne $inheritance -or
            $rules[0].PropagationFlags -ne [Security.AccessControl.PropagationFlags]::None -or
            $rules[0].IsInherited) {
            throw 'Credential directory access permissions could not be verified. No credentials were opened.'
        }
    }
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
