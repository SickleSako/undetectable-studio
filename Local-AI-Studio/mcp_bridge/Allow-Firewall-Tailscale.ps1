param(
    [int]$Port = 8765
)

$isAdmin = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)

if (-not $isAdmin) {
    Write-Host "Requesting Administrator prompt to add Tailscale-only Windows Firewall rule for TCP port $Port..."
    Start-Process -WindowStyle Hidden -FilePath powershell -Verb RunAs -ArgumentList @(
        "-NoProfile",
        "-ExecutionPolicy", "Bypass",
        "-File", "`"$($MyInvocation.MyCommand.Path)`"",
        "-Port", "$Port"
    )
    exit 0
}

$RuleName = "LocalAIStudio-MCP-Bridge-Tailscale"
$DisplayName = "Local AI Studio MCP Bridge (Tailscale TCP $Port)"
$existing = Get-NetFirewallRule -Name $RuleName -ErrorAction SilentlyContinue
if ($existing) { $existing | Remove-NetFirewallRule }
Get-NetFirewallRule -DisplayName $DisplayName -ErrorAction SilentlyContinue | Remove-NetFirewallRule

# Allow inbound TCP ONLY from Tailscale's CGNAT range (100.64.0.0/10) — never from LAN/Wi-Fi/Internet
New-NetFirewallRule `
    -Name $RuleName -DisplayName $DisplayName `
    -Direction Inbound `
    -Action Allow `
    -Protocol TCP `
    -LocalPort $Port `
    -RemoteAddress "100.64.0.0/10" `
    -Profile Any | Out-Null

Write-Host "Added Windows Firewall rule: $RuleName (RemoteAddress: 100.64.0.0/10 -> TCP $Port)"
Start-Sleep -Seconds 2
