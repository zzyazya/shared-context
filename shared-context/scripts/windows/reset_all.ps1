param(
  [switch] $Yes,
  [string] $WorkspacePath = "",
  [switch] $ForceCentral
)

$ErrorActionPreference = "Stop"
. "$PSScriptRoot\common.ps1"
$WorkspacePath = Resolve-SharedContextWorkspacePath -WorkspacePath $WorkspacePath -DefaultPath "." -Prompt "Paste workspace folder path whose MCP entry should be cleaned, or press Enter for shared-context itself"

$config = Get-SharedContextLocalConfig -FallbackToProjectDefault
$centralUrl = Get-SharedContextCentralUrl -Config $config
$centralIsLocal = $ForceCentral -or (Test-CentralUrlTargetsLocalMachine -Url $centralUrl)

if ($centralIsLocal) {
  Write-Host "Central reset mode: central.url points to this machine ($centralUrl)."
  Write-Host "This will stop local shared-context services, remove local state, remove local team-broker files, and remove MCP registration."
} else {
  Write-Host "Local reset mode: central.url is not this machine ($centralUrl)."
  Write-Host "This will stop this computer's Sidecar, remove this computer's local shared-context state, and remove MCP registration."
  Write-Host "It will NOT stop or clear the central Broker/team resources."
}

if (-not $Yes) {
  $expected = "RESET LOCAL"
  if ($centralIsLocal) {
    $expected = "RESET CENTRAL"
  }
  $confirm = Read-Host "Type $expected to continue"
  if ($confirm -ne $expected) {
    Write-Host "Cancelled."
    exit 1
  }
}

if ($centralIsLocal) {
  Invoke-SharedContext dev reset --yes --all --allow-central-reset --remove-mcp --workspace-path $WorkspacePath
} else {
  Invoke-SharedContext dev reset --yes --remove-mcp --workspace-path $WorkspacePath
}
