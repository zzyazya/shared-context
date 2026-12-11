param(
  [switch] $Yes,
  [string] $WorkspacePath = "",
  [switch] $Preview,
  [Alias("HomePath")]
  [string] $StateHome = "",
  [Alias("TeamHomePath")]
  [string] $TeamHome = ""
)

$ErrorActionPreference = "Stop"
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom
. "$PSScriptRoot\common.ps1"
Set-SharedContextStateOverrides -StateHome $StateHome -TeamHome $TeamHome
$WorkspacePath = Resolve-SharedContextWorkspacePath -WorkspacePath $WorkspacePath -DefaultPath $Script:ProjectRoot -Prompt "Paste workspace folder path whose MCP entry should be cleaned, or press Enter for shared-context itself"
$WorkspacePath = Resolve-SharedContextAbsolutePath -Path $WorkspacePath
$statePaths = Get-SharedContextStatePaths
$workspacePlan = Get-SharedContextResetWorkspacePlan -ExplicitWorkspacePath $WorkspacePath -HomePath $statePaths.Home

$config = Get-SharedContextLocalConfig -FallbackToProjectDefault
$centralUrl = Get-SharedContextCentralUrl -Config $config
$centralProof = Get-SharedContextLocalBrokerResetProof -CentralUrl $centralUrl -HomePath $statePaths.Home -TeamHomePath $statePaths.TeamHome
$centralIsLocal = [bool] $centralProof.Eligible
$brokerRecordPath = [string] $centralProof.RecordPath
$localDerivedTargets = @(
  (Join-Path $statePaths.Home "resources.local.json"),
  (Join-Path $statePaths.Home "runtime"),
  (Join-Path $statePaths.Home "queue"),
  (Join-Path $statePaths.Home "logs"),
  (Join-Path $statePaths.Home "cache"),
  (Join-Path $statePaths.Home "resources"),
  (Join-Path $statePaths.Home "registry"),
  (Join-Path $statePaths.Home "workspaces.json")
)
$agentConfigTargets = @(
  (Join-Path $HOME ".cursor\mcp.json"),
  (Join-Path $HOME ".cursor\hooks.json"),
  (Join-Path $HOME ".codex\config.toml"),
  (Join-Path $HOME ".codex\hooks.json"),
  (Join-Path $HOME ".claude\settings.json")
)
foreach ($workspaceRoot in $workspacePlan.WorkspaceRoots) {
  $agentConfigTargets += (Join-Path $workspaceRoot ".mcp.json")
}
$expectedConfirmation = "RESET LOCAL"
if ($centralIsLocal) {
  $expectedConfirmation = "RESET CENTRAL"
}

if ($centralIsLocal) {
  Write-Host "Reset mode: LOCAL-CENTRAL"
} else {
  Write-Host "Reset mode: LOCAL-ONLY"
}
Write-Host "Central URL: $centralUrl"
Write-Host "Central reset proof: $($centralProof.Reason)"
Write-Host "Local home: $($statePaths.Home)"
Write-Host "Team home: $($statePaths.TeamHome)"
Write-Host "Broker record checked: $brokerRecordPath"
Write-Host "Workspace MCP config root: $WorkspacePath"
Write-Host "Workspace registry: $($workspacePlan.Status) ($($workspacePlan.RegistryPath))"
if ($workspacePlan.FallbackToExplicitOnly) {
  Write-Host "Workspace registry parsing failed; MCP cleanup is limited to the explicit workspace and no other root is guessed. Reason: $($workspacePlan.Reason)"
}
Write-Host "Workspace roots whose .mcp.json shared-context entry will be removed:"
foreach ($workspaceRoot in $workspacePlan.WorkspaceRoots) {
  Write-Host "      $workspaceRoot"
}
Write-Host "Planned actions:"
Write-Host "  - Stop the Sidecar recorded under $($statePaths.Home)."
if ($centralIsLocal) {
  Write-Host "  - Stop the Broker proven by $brokerRecordPath on port $($centralProof.CentralPort)."
  Write-Host "  - Delete the proven central team home exactly: $($statePaths.TeamHome)"
} else {
  Write-Host "  - Do NOT stop any central Broker."
  Write-Host "  - Do NOT delete the team home: $($statePaths.TeamHome)"
}
Write-Host "  - Remove only these rebuildable local derived targets when present:"
foreach ($target in $localDerivedTargets) {
  Write-Host "      $target"
}
Write-Host "  - Remove only shared-context MCP and Hook entries from these configs; preserve all other entries:"
foreach ($target in $agentConfigTargets) {
  Write-Host "      $target"
}
Write-Host "Preserved: identity, device, policies, runtime config, credentials, business workspace files, and $($Script:ProjectRoot)\shared-context.team.env"
Write-Host "Cleared: every enabled workspace registration, so restarting the Sidecar cannot rebuild an old project."
Write-Host "Open Agent apps are not killed. Restart every currently open Agent app after reset so its existing shared-context MCP session is released."
Write-Host "Execution confirmation without -Yes: type $expectedConfirmation after reviewing every target above."

if ($Preview) {
  Write-Host "Preview only: no service, state, MCP, or Hook change was performed."
  exit 0
}

if (-not $Yes) {
  $confirm = Read-Host "Type $expectedConfirmation to continue"
  if ($confirm -ne $expectedConfirmation) {
    Write-Host "Cancelled."
    exit 1
  }
} else {
  Write-Host "Confirmation: accepted by -Yes for the exact plan above."
}

$resetArgs = @(
  "--home", $statePaths.Home,
  "--team-home", $statePaths.TeamHome,
  "dev", "reset", "--yes", "--remove-mcp", "--clear-workspaces",
  "--workspace-path", $WorkspacePath
)
if ($centralIsLocal) {
  $resetArgs += @("--all", "--allow-central-reset")
}
Invoke-SharedContext @resetArgs
