param()

$ErrorActionPreference = "Stop"
. "$PSScriptRoot\common.ps1"
Invoke-SharedContext service stop all
