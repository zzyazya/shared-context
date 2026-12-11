param(
  [string] $HostAddress = "",
  [string] $BrokerHostAddress = "0.0.0.0",
  [string] $SidecarHostAddress = "127.0.0.1",
  [int] $BrokerPort = 8766,
  [int] $SidecarPort = 8765,
  [string] $Token = "",
  [string] $SidecarToken = "",
  [ValidateSet("auto", "all", "broker", "sidecar")]
  [string] $Mode = "auto",
  [switch] $NoAutoPort,
  [Alias("HomePath")]
  [string] $StateHome = "",
  [Alias("TeamHomePath")]
  [string] $TeamHome = ""
)

$ErrorActionPreference = "Stop"
. "$PSScriptRoot\common.ps1"
Set-SharedContextStateOverrides -StateHome $StateHome -TeamHome $TeamHome

if ($HostAddress) {
  $BrokerHostAddress = $HostAddress
  $SidecarHostAddress = $HostAddress
}

$config = Get-SharedContextLocalConfig -FallbackToProjectDefault

$BrokerToken = $Token
if (-not $BrokerToken) {
  if ($config -and $config.central) {
    $BrokerToken = [string] $config.central.token
  }
}

$centralUrl = Get-SharedContextCentralUrl -Config $config
$centralIsLocal = Test-CentralUrlTargetsLocalMachine -Url $centralUrl
$startBroker = $Mode -eq "all" -or $Mode -eq "broker" -or ($Mode -eq "auto" -and $centralIsLocal)
$startSidecar = $Mode -eq "all" -or $Mode -eq "sidecar" -or $Mode -eq "auto"

$brokerArgs = @(
  "service", "start", "broker",
  "--host", $BrokerHostAddress,
  "--broker-port", [string] $BrokerPort
)
if ($BrokerToken) {
  $brokerArgs += @("--token", $BrokerToken)
}

$sidecarArgs = @(
  "service", "start", "sidecar",
  "--host", $SidecarHostAddress,
  "--sidecar-port", [string] $SidecarPort
)
if ($SidecarToken) {
  $sidecarArgs += @("--token", $SidecarToken)
}
if ($NoAutoPort) {
  $sidecarArgs += @("--no-auto-port")
}

if ($startBroker) {
  Invoke-SharedContext @brokerArgs
  $statePaths = Get-SharedContextStatePaths
  try {
    Invoke-SharedContextModule -Module "shared_context.broker_host" -Arguments @(
      "register", "--home", $statePaths.Home, "--team-home", $statePaths.TeamHome,
      "--bind-host", $BrokerHostAddress
    )
  } catch {
    Write-Host "Unity host registration was not updated: $($_.Exception.Message)"
  }
} else {
  Write-Host "Skip Broker startup: central.url is not this machine ($centralUrl)."
}
if ($startSidecar) {
  Invoke-SharedContext @sidecarArgs
}
Invoke-SharedContext service status all
Write-Host "Services run in the background. You can close this window after Done."
Write-Host "Use stop_services.bat to stop shared-context services."
