param(
  [string] $HostAddress = "127.0.0.1",
  [int] $BrokerPort = 8766,
  [int] $SidecarPort = 8765,
  [string] $Token = ""
)

$ErrorActionPreference = "Stop"
. "$PSScriptRoot\common.ps1"

$serviceArgs = @(
  "service", "start", "all",
  "--host", $HostAddress,
  "--broker-port", [string] $BrokerPort,
  "--sidecar-port", [string] $SidecarPort
)
if ($Token) {
  $serviceArgs += @("--token", $Token)
}

Invoke-SharedContext @serviceArgs
Invoke-SharedContext service status all
