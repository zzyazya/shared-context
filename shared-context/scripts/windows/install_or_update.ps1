param(
  [string] $Target = "all",
  [string] $WorkspacePath = "",
  [bool] $StartSidecar = $true
)

$ErrorActionPreference = "Stop"
. "$PSScriptRoot\common.ps1"
$WorkspacePath = Resolve-SharedContextWorkspacePath -WorkspacePath $WorkspacePath -DefaultPath $Script:ProjectRoot -Prompt "Paste project workspace path for MCP registration, or press Enter for shared-context itself"
Push-Location $Script:ProjectRoot
try {
  # Clean cutover: never leave an already-running process on the previous
  # package/schema contract.  Stopping services does not reset or remove any
  # local or central data.
  & "$PSScriptRoot\stop_services.ps1" -Mode all
  Initialize-SharedContextPythonEnvironment
  $statePaths = Get-SharedContextStatePaths
  Invoke-SharedContext --home $statePaths.Home --team-home $statePaths.TeamHome config init --project-root $Script:ProjectRoot --overwrite
  if ($Target -eq "codex-snippet") {
    Invoke-SharedContext --home $statePaths.Home --team-home $statePaths.TeamHome mcp install --target codex-snippet --path "$Script:ProjectRoot\shared-context-codex-mcp.toml"
  } else {
    Invoke-SharedContext --home $statePaths.Home --team-home $statePaths.TeamHome mcp install --target $Target --workspace-path $WorkspacePath
  }
  $config = Get-SharedContextLocalConfig -FallbackToProjectDefault
  $centralUrl = Get-SharedContextCentralUrl -Config $config
  $cleanCutoverArgs = @(
    "--home", $statePaths.Home,
    "--team-home", $statePaths.TeamHome,
    "dev", "clean-cutover", "--yes"
  )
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
      throw "Refuse central clean cutover: configured local Broker port $($centralUri.Port) does not match the install target 8766."
    }
    Write-Host "Clean cutover proof: local Broker $centralUrl, home $($statePaths.Home), team home $($statePaths.TeamHome)."
    $cleanCutoverArgs += @("--include-central", "--allow-central-reset")
  } else {
    Write-Host "Clean cutover scope: local derived state only; configured Broker is remote ($centralUrl)."
  }
  Invoke-SharedContext @cleanCutoverArgs
  if ($StartSidecar) {
    # Auto mode: central machine starts Broker + Sidecar; member machines start Sidecar only.
    & "$PSScriptRoot\start_services.ps1" -Mode auto -BrokerPort 8766 -SidecarPort 8765
  }
  Invoke-SharedContext --home $statePaths.Home --team-home $statePaths.TeamHome health
} finally {
  Pop-Location
}
