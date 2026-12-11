param(
  [string] $Target = "all",
  [string] $WorkspacePath = "",
  [bool] $StartSidecar = $true,
  [Alias("HomePath")]
  [string] $StateHome = "",
  [Alias("TeamHomePath")]
  [string] $TeamHome = ""
)

$ErrorActionPreference = "Stop"
. "$PSScriptRoot\common.ps1"
Set-SharedContextStateOverrides -StateHome $StateHome -TeamHome $TeamHome
$WorkspacePath = Resolve-SharedContextWorkspacePath -WorkspacePath $WorkspacePath -DefaultPath $Script:ProjectRoot -Prompt "Paste project workspace path for MCP registration, or press Enter for shared-context itself"
Push-Location $Script:ProjectRoot
try {
  Initialize-SharedContextPythonEnvironment
  $statePaths = Get-SharedContextStatePaths
  # Read the same team configuration that config init --overwrite will install.
  # The checked Broker is therefore the Broker that the restarted services use.
  $projectConfigPath = Join-Path $Script:ProjectRoot "shared-context.config.json"
  $config = $null
  if (Test-Path -LiteralPath $projectConfigPath -PathType Leaf) {
    $config = Get-Content -LiteralPath $projectConfigPath -Raw | ConvertFrom-Json
  }
  $centralUrl = Get-SharedContextCentralUrl -Config $config
  if (Test-CentralUrlTargetsLocalMachine -Url $centralUrl) {
    try {
      $centralUri = [System.Uri] $centralUrl
    } catch {
      throw "Configured local Broker URL is invalid: $centralUrl"
    }
    if ($centralUri.Scheme.ToLowerInvariant() -ne "http") {
      throw "Configured local Broker URL must match the installer's HTTP service: $centralUrl"
    }
    if ([int] $centralUri.Port -ne 8766) {
      throw "Refuse central schema check: configured local Broker port $($centralUri.Port) does not match the install target 8766."
    }
    Write-Host "Central schema check: local Broker $centralUrl, home $($statePaths.Home), team home $($statePaths.TeamHome). Central data will be preserved."
    # Installation may inspect the local Broker schema, but it must never grant
    # itself permission to delete central data. An incompatible central schema
    # therefore stops the install and requires an explicit operator decision.
    Invoke-SharedContext --home $statePaths.Home --team-home $statePaths.TeamHome dev check-central-schema
  } else {
    Write-Host "Central schema check skipped: configured Broker is remote ($centralUrl)."
  }
  # Never leave an already-running process on the previous package/schema
  # contract after validation succeeds.
  & "$PSScriptRoot\stop_services.ps1" -Mode all
  Invoke-SharedContext --home $statePaths.Home --team-home $statePaths.TeamHome dev clean-cutover --yes
  Invoke-SharedContext --home $statePaths.Home --team-home $statePaths.TeamHome config init --project-root $Script:ProjectRoot --overwrite
  if ($Target -eq "codex-snippet") {
    Invoke-SharedContext --home $statePaths.Home --team-home $statePaths.TeamHome mcp install --target codex-snippet --path "$Script:ProjectRoot\shared-context-codex-mcp.toml"
  } else {
    Invoke-SharedContext --home $statePaths.Home --team-home $statePaths.TeamHome mcp install --target $Target --workspace-path $WorkspacePath
  }
  if ($StartSidecar) {
    # Auto mode: central machine starts Broker + Sidecar; member machines start Sidecar only.
    & "$PSScriptRoot\start_services.ps1" -Mode auto -BrokerPort 8766 -SidecarPort 8765
  }
  Invoke-SharedContext --home $statePaths.Home --team-home $statePaths.TeamHome health
} finally {
  Pop-Location
}
