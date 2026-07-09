param(
  [switch] $Yes,
  [string] $WorkspacePath = ""
)

$ErrorActionPreference = "Stop"
. "$PSScriptRoot\common.ps1"
$WorkspacePath = Resolve-SharedContextWorkspacePath -WorkspacePath $WorkspacePath -DefaultPath "." -Prompt "Paste workspace folder path whose MCP entry should be cleaned, or press Enter for shared-context itself"

if (-not $Yes) {
  $confirm = Read-Host "Reset ALL shared-context state, including central resources and MCP registration? Type YES"
  if ($confirm -ne "YES") {
    Write-Host "Cancelled."
    exit 1
  }
}

Invoke-SharedContext dev reset --yes --all --remove-mcp --workspace-path $WorkspacePath
