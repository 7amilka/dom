$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Host 'ERROR: Run fix_firewall.cmd as Administrator (Right-click -> Run as administrator).' -ForegroundColor Red
    exit 1
}

Write-Host 'Checking broad inbound Python rules...'
Get-NetFirewallApplicationFilter | Where-Object { $_.Program -match 'pythonw?\.exe$' } | ForEach-Object {
    $rule = $_ | Get-NetFirewallRule -ErrorAction SilentlyContinue
    if ($rule -and $rule.Direction -eq 'Inbound' -and $rule.Action -eq 'Allow' -and ($rule.Profile.ToString() -match 'Public|Any')) {
        Write-Host ('Removing broad rule: ' + $rule.DisplayName + ' (' + $rule.Profile + ')')
        Remove-NetFirewallRule -Name $rule.Name -ErrorAction SilentlyContinue
    }
}

Remove-NetFirewallRule -DisplayName 'Home Network Admin (TCP 8090)' -ErrorAction SilentlyContinue
New-NetFirewallRule -DisplayName 'Home Network Admin (TCP 8090)' -Direction Inbound -Protocol TCP -LocalPort 8090 -RemoteAddress 192.168.1.0/24 -Profile Private -Action Allow | Out-Null
Write-Host 'OK: TCP 8090 allowed ONLY on Private profile from 192.168.1.0/24.' -ForegroundColor Green
