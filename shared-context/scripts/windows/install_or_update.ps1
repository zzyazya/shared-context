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
  python -m pip install -e .
  Invoke-SharedContext config init --project-root $Script:ProjectRoot --overwrite
  if ($Target -eq "codex-snippet") {
    Invoke-SharedContext mcp install --target codex-snippet --path "$Script:ProjectRoot\shared-context-codex-mcp.toml"
  } else {
    Invoke-SharedContext mcp install --target $Target --workspace-path $WorkspacePath
  }
  if ($StartSidecar) {
    Invoke-SharedContext service start all --host 127.0.0.1 --broker-port 8766 --sidecar-port 8765
  }
  Invoke-SharedContext health
} finally {
  Pop-Location
}
