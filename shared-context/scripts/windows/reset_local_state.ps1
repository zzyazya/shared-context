param(
  [switch] $Yes
)

$ErrorActionPreference = "Stop"
. "$PSScriptRoot\common.ps1"
if (-not $Yes) {
  $confirm = Read-Host "Reset local shared-context state? Type YES"
  if ($confirm -ne "YES") {
    Write-Host "Cancelled."
    exit 1
  }
}
Invoke-SharedContext dev reset --yes
