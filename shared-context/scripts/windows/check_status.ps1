param(
  [string] $WorkspacePath = ""
)

$ErrorActionPreference = "Stop"
. "$PSScriptRoot\common.ps1"
$WorkspacePath = Resolve-SharedContextWorkspacePath -WorkspacePath $WorkspacePath -DefaultPath "." -Prompt "Paste workspace folder path to check, or press Enter for shared-context itself"
Invoke-SharedContext service status all
Invoke-SharedContext doctor --workspace-path $WorkspacePath
