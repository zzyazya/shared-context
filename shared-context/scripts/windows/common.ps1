param()

$ErrorActionPreference = "Stop"
$Script:ProjectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..\..")).Path

function Invoke-SharedContext {
  param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]] $Args
  )
  $previousPythonPath = $env:PYTHONPATH
  $srcPath = Join-Path $Script:ProjectRoot "src"
  Push-Location $Script:ProjectRoot
  try {
    if ($previousPythonPath) {
      $env:PYTHONPATH = "$srcPath;$previousPythonPath"
    } else {
      $env:PYTHONPATH = $srcPath
    }
    python -m shared_context.cli @Args
  } finally {
    $env:PYTHONPATH = $previousPythonPath
    Pop-Location
  }
}

function Resolve-SharedContextWorkspacePath {
  param(
    [string] $WorkspacePath,
    [string] $DefaultPath = ".",
    [string] $Prompt = "Paste workspace folder path, or press Enter to use default"
  )
  if ([string]::IsNullOrWhiteSpace($WorkspacePath)) {
    $value = Read-Host $Prompt
    if (-not [string]::IsNullOrWhiteSpace($value)) {
      return $value.Trim().Trim('"')
    }
    return $DefaultPath
  }
  return $WorkspacePath.Trim().Trim('"')
}
