param(
  [ValidateSet("auto", "all", "broker", "sidecar")]
  [string] $Mode = "auto"
)

$ErrorActionPreference = "Stop"
. "$PSScriptRoot\common.ps1"

$config = Get-SharedContextLocalConfig -FallbackToProjectDefault
$centralUrl = Get-SharedContextCentralUrl -Config $config
$centralIsLocal = Test-CentralUrlTargetsLocalMachine -Url $centralUrl
$stopBroker = $Mode -eq "all" -or $Mode -eq "broker" -or ($Mode -eq "auto" -and $centralIsLocal)
$stopSidecar = $Mode -eq "all" -or $Mode -eq "sidecar" -or $Mode -eq "auto"

if ($stopSidecar) {
  Invoke-SharedContext service stop sidecar
}
if ($stopBroker) {
  Invoke-SharedContext service stop broker
} else {
  Write-Host "Skip Broker stop: central.url is not this machine ($centralUrl)."
}
Invoke-SharedContext service status all
