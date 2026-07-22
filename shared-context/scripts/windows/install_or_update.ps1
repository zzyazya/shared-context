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
  Invoke-SharedContext config init --project-root $Script:ProjectRoot --overwrite
  if ($Target -eq "codex-snippet") {
    Invoke-SharedContext mcp install --target codex-snippet --path "$Script:ProjectRoot\shared-context-codex-mcp.toml"
  } else {
    Invoke-SharedContext mcp install --target $Target --workspace-path $WorkspacePath
  }
  if ($StartSidecar) {
    # Auto mode: central machine starts Broker + Sidecar; member machines start Sidecar only.
    & "$PSScriptRoot\start_services.ps1" -Mode auto -BrokerPort 8766 -SidecarPort 8765
  }
  Invoke-SharedContext health
} finally {
  Pop-Location
}
