param(
  [string] $WorkspacePath = "",
  [Alias("HomePath")]
  [string] $StateHome = "",
  [Alias("TeamHomePath")]
  [string] $TeamHome = ""
)

$ErrorActionPreference = "Stop"
. "$PSScriptRoot\common.ps1"
Set-SharedContextStateOverrides -StateHome $StateHome -TeamHome $TeamHome
$WorkspacePath = Resolve-SharedContextWorkspacePath -WorkspacePath $WorkspacePath -DefaultPath "." -Prompt "Paste workspace folder path to check, or press Enter for shared-context itself"
Invoke-SharedContext service status all
Invoke-SharedContext doctor --workspace-path $WorkspacePath
