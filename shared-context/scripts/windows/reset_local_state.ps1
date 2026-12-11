param(
  [switch] $Yes,
  [Alias("HomePath")]
  [string] $StateHome = "",
  [Alias("TeamHomePath")]
  [string] $TeamHome = ""
)

$ErrorActionPreference = "Stop"
. "$PSScriptRoot\common.ps1"
Set-SharedContextStateOverrides -StateHome $StateHome -TeamHome $TeamHome
if (-not $Yes) {
  $confirm = Read-Host "Reset local shared-context state? Type YES"
  if ($confirm -ne "YES") {
    Write-Host "Cancelled."
    exit 1
  }
}
Invoke-SharedContext dev reset --yes
