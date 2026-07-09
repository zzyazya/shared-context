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
    $exitCode = $LASTEXITCODE
    if ($exitCode -ne 0) {
      throw "shared-context command failed with exit code $exitCode"
    }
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

function Get-SharedContextLocalConfig {
  param(
    [switch] $FallbackToProjectDefault
  )
  $configPaths = @((Join-Path $HOME ".shared-context\config.json"))
  if ($FallbackToProjectDefault) {
    $configPaths += (Join-Path $Script:ProjectRoot "shared-context.config.json")
  }
  foreach ($configPath in $configPaths) {
    if (-not (Test-Path $configPath)) {
      continue
    }
    try {
      return Get-Content -Path $configPath -Raw | ConvertFrom-Json
    } catch {
      Write-Host "Ignore unreadable shared-context config: $configPath"
    }
  }
  return $null
}

function Get-SharedContextCentralUrl {
  param(
    [object] $Config
  )
  if ($Config -and $Config.central) {
    return [string] $Config.central.url
  }
  return ""
}

function Test-CentralUrlTargetsLocalMachine {
  param(
    [string] $Url
  )
  if ([string]::IsNullOrWhiteSpace($Url)) {
    return $false
  }
  try {
    $uri = [System.Uri] $Url
    $hostName = $uri.Host
  } catch {
    return $false
  }
  if ([string]::IsNullOrWhiteSpace($hostName)) {
    return $false
  }
  $normalized = $hostName.Trim().Trim('[', ']').ToLowerInvariant()
  # 0.0.0.0 is a bind address, not proof that this endpoint belongs to this machine.
  $localNames = @("localhost", "127.0.0.1", "::1")
  try {
    $localNames += [System.Net.Dns]::GetHostName().ToLowerInvariant()
  } catch {
  }
  try {
    $localNames += [System.Net.Dns]::GetHostEntry([System.Net.Dns]::GetHostName()).HostName.ToLowerInvariant()
  } catch {
  }
  if ($localNames -contains $normalized) {
    return $true
  }
  $localIps = New-Object System.Collections.Generic.HashSet[string]
  foreach ($ip in @("127.0.0.1", "::1")) {
    [void] $localIps.Add($ip)
  }
  try {
    foreach ($address in [System.Net.Dns]::GetHostAddresses([System.Net.Dns]::GetHostName())) {
      [void] $localIps.Add($address.IPAddressToString)
    }
  } catch {
  }
  if (Get-Command Get-NetIPAddress -ErrorAction SilentlyContinue) {
    try {
      foreach ($family in @("IPv4", "IPv6")) {
        foreach ($address in Get-NetIPAddress -AddressFamily $family -ErrorAction SilentlyContinue) {
          [void] $localIps.Add($address.IPAddress)
        }
      }
    } catch {
    }
  }
  return $localIps.Contains($normalized)
}
