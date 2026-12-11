param(
  [string] $WorkspacePath = "",
  [string] $UserId = "",
  [Alias("HomePath")]
  [string] $StateHome = "",
  [Alias("TeamHomePath")]
  [string] $TeamHome = ""
)

$ErrorActionPreference = "Stop"
. "$PSScriptRoot\common.ps1"
Set-SharedContextStateOverrides -StateHome $StateHome -TeamHome $TeamHome
$WorkspacePath = Resolve-SharedContextWorkspacePath -WorkspacePath $WorkspacePath -DefaultPath "." -Prompt "Paste workspace folder path to enable, or press Enter for shared-context itself"
if ($UserId) {
  Invoke-SharedContext setup --workspace-path $WorkspacePath --user-id $UserId --confirmed-by-user
} else {
  Invoke-SharedContext setup --workspace-path $WorkspacePath --prompt-user-id --confirmed-by-user
}
