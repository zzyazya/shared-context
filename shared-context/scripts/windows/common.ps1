param()

$ErrorActionPreference = "Stop"
$Script:ProjectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..\..")).Path

function Resolve-SharedContextPythonExecutable {
  $configured = [string] $env:SHARED_CONTEXT_PYTHON
  if (-not [string]::IsNullOrWhiteSpace($configured)) {
    $candidate = [Environment]::ExpandEnvironmentVariables($configured.Trim().Trim('"'))
    if (Test-Path -LiteralPath $candidate -PathType Leaf) {
      return (Resolve-Path -LiteralPath $candidate).Path
    }
    $configuredCommand = Get-Command $candidate -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($configuredCommand) {
      return [string] $configuredCommand.Source
    }
    throw "SHARED_CONTEXT_PYTHON does not resolve to an executable: $configured"
  }
  $command = Get-Command python -ErrorAction SilentlyContinue | Select-Object -First 1
  if (-not $command) {
    throw "Python 3.11 or newer is required. Install Python and ensure python.exe is available on PATH, or set SHARED_CONTEXT_PYTHON."
  }
  return [string] $command.Source
}

$Script:PythonExecutable = Resolve-SharedContextPythonExecutable

function Invoke-SharedContextPython {
  param(
    [Parameter(Mandatory = $true)]
    [string[]] $Arguments,
    [string] $FailureMessage = "Python command failed"
  )
  & $Script:PythonExecutable @Arguments
  $exitCode = $LASTEXITCODE
  if ($null -eq $exitCode) {
    $exitCode = 0
  }
  if ($exitCode -ne 0) {
    throw "$FailureMessage (python=$Script:PythonExecutable, exit_code=$exitCode)"
  }
}

function Initialize-SharedContextPythonEnvironment {
  Invoke-SharedContextPython -Arguments @(
    "-c",
    "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 'shared-context requires Python 3.11 or newer')"
  ) -FailureMessage "Unsupported Python runtime"

  & $Script:PythonExecutable -m pip --version
  $pipExitCode = $LASTEXITCODE
  if ($null -eq $pipExitCode) {
    $pipExitCode = 0
  }
  if ($pipExitCode -ne 0) {
    Write-Host "pip is missing; bootstrapping it with ensurepip..."
    Invoke-SharedContextPython -Arguments @(
      "-m", "ensurepip", "--upgrade"
    ) -FailureMessage "Unable to bootstrap pip for shared-context"
  }

  Invoke-SharedContextPython -Arguments @(
    "-m", "pip", "install", "--disable-pip-version-check", "-e", "."
  ) -FailureMessage "Unable to install shared-context and its Python dependencies"

  Invoke-SharedContextPython -Arguments @(
    "-c",
    "import importlib.util; required=('jsonschema','mcp','orjson','shared_context'); missing=[name for name in required if importlib.util.find_spec(name) is None]; raise SystemExit('missing runtime dependencies: ' + ', '.join(missing) if missing else 0)"
  ) -FailureMessage "shared-context runtime dependency verification failed"
}

function Resolve-SharedContextAbsolutePath {
  param(
    [Parameter(Mandatory = $true)]
    [string] $Path
  )
  $value = [Environment]::ExpandEnvironmentVariables($Path.Trim().Trim('"'))
  if ($value -eq "~") {
    $value = $HOME
  } elseif ($value.StartsWith("~\") -or $value.StartsWith("~/")) {
    $value = Join-Path $HOME $value.Substring(2)
  }
  return [System.IO.Path]::GetFullPath($value)
}

function Get-SharedContextStatePaths {
  $homePath = $env:SHARED_CONTEXT_HOME
  if ([string]::IsNullOrWhiteSpace($homePath)) {
    $homePath = Join-Path $HOME ".shared-context"
  }
  $homePath = Resolve-SharedContextAbsolutePath -Path $homePath

  $teamHomePath = $env:SHARED_CONTEXT_TEAM_HOME
  if ([string]::IsNullOrWhiteSpace($teamHomePath)) {
    $teamHomePath = Join-Path $homePath "team-broker"
  }
  $teamHomePath = Resolve-SharedContextAbsolutePath -Path $teamHomePath

  return [PSCustomObject]@{
    Home = $homePath
    TeamHome = $teamHomePath
  }
}

function Set-SharedContextStateOverrides {
  param(
    [string] $StateHome = "",
    [string] $TeamHome = ""
  )
  if (-not [string]::IsNullOrWhiteSpace($StateHome)) {
    $env:SHARED_CONTEXT_HOME = Resolve-SharedContextAbsolutePath -Path $StateHome
  }
  if (-not [string]::IsNullOrWhiteSpace($TeamHome)) {
    $env:SHARED_CONTEXT_TEAM_HOME = Resolve-SharedContextAbsolutePath -Path $TeamHome
  }
}

function Get-SharedContextResetWorkspacePlan {
  param(
    [Parameter(Mandatory = $true)]
    [string] $ExplicitWorkspacePath,
    [Parameter(Mandatory = $true)]
    [string] $HomePath
  )
  $explicit = Resolve-SharedContextAbsolutePath -Path $ExplicitWorkspacePath
  $registryPath = Join-Path $HomePath "workspaces.json"
  $fallback = [ordered]@{
    Status = "workspace_registry_missing"
    Reason = "workspaces_json_not_found"
    RegistryPath = $registryPath
    FallbackToExplicitOnly = $false
    WorkspaceRoots = @($explicit)
  }
  if (-not (Test-Path -LiteralPath $registryPath -PathType Leaf)) {
    return [PSCustomObject] $fallback
  }

  try {
    $payload = Get-Content -LiteralPath $registryPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($null -eq $payload) {
      throw "workspaces_registry_shape_invalid"
    }
    $workspacesProperty = $payload.PSObject.Properties["workspaces"]
    if ($null -eq $workspacesProperty -or $workspacesProperty.Value -isnot [System.Array]) {
      throw "workspaces_registry_shape_invalid"
    }
    $registered = New-Object System.Collections.Generic.List[string]
    foreach ($item in $workspacesProperty.Value) {
      if ($null -eq $item) {
        throw "workspace_record_not_object"
      }
      $rootProperty = $item.PSObject.Properties["root_path"]
      if ($null -eq $rootProperty -or [string]::IsNullOrWhiteSpace([string] $rootProperty.Value)) {
        throw "workspace_root_path_missing"
      }
      $rawRoot = ([string] $rootProperty.Value).Trim()
      if (-not [System.IO.Path]::IsPathRooted($rawRoot)) {
        throw "workspace_root_path_not_absolute"
      }
      $registered.Add((Resolve-SharedContextAbsolutePath -Path $rawRoot))
    }
  } catch {
    $fallback.Status = "fallback_explicit_only"
    $fallback.Reason = [string] $_.Exception.Message
    $fallback.FallbackToExplicitOnly = $true
    return [PSCustomObject] $fallback
  }

  $seen = New-Object System.Collections.Generic.HashSet[string] ([StringComparer]::OrdinalIgnoreCase)
  $roots = New-Object System.Collections.Generic.List[string]
  foreach ($candidate in @($explicit) + @($registered)) {
    if ($seen.Add([string] $candidate)) {
      $roots.Add([string] $candidate)
    }
  }
  return [PSCustomObject]@{
    Status = "registered_workspaces_loaded"
    Reason = ""
    RegistryPath = $registryPath
    FallbackToExplicitOnly = $false
    WorkspaceRoots = @($roots)
  }
}

function Invoke-SharedContextModule {
  param(
    [Parameter(Mandatory = $true)]
    [string] $Module,
    [string[]] $Arguments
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
    Invoke-SharedContextPython -Arguments (@("-m", $Module) + $Arguments) -FailureMessage "shared-context command failed"
  } finally {
    $env:PYTHONPATH = $previousPythonPath
    Pop-Location
  }
}

function Invoke-SharedContext {
  param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]] $Args
  )
  Invoke-SharedContextModule -Module "shared_context.cli" -Arguments $Args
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
  $statePaths = Get-SharedContextStatePaths
  $configPaths = @((Join-Path $statePaths.Home "config.json"))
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

function Test-SharedContextSamePath {
  param(
    [string] $Left,
    [string] $Right
  )
  if ([string]::IsNullOrWhiteSpace($Left) -or [string]::IsNullOrWhiteSpace($Right)) {
    return $false
  }
  try {
    $leftPath = Resolve-SharedContextAbsolutePath -Path $Left
    $rightPath = Resolve-SharedContextAbsolutePath -Path $Right
  } catch {
    return $false
  }
  return [StringComparer]::OrdinalIgnoreCase.Equals($leftPath.TrimEnd('\', '/'), $rightPath.TrimEnd('\', '/'))
}

function Get-SharedContextCentralUrl {
  param(
    [object] $Config
  )
  if (-not [string]::IsNullOrWhiteSpace($env:SHARED_CONTEXT_BROKER_URL)) {
    return $env:SHARED_CONTEXT_BROKER_URL.Trim()
  }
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

function Get-SharedContextLocalBrokerResetProof {
  param(
    [string] $CentralUrl,
    [Parameter(Mandatory = $true)]
    [string] $HomePath,
    [Parameter(Mandatory = $true)]
    [string] $TeamHomePath
  )
  $recordPath = Join-Path $HomePath "runtime\services\broker.json"
  $proof = [ordered]@{
    Eligible = $false
    Reason = "central_url_not_local_interface"
    CentralUrl = $CentralUrl
    CentralPort = $null
    RecordPath = $recordPath
    RecordPort = $null
    RecordHome = ""
    RecordTeamHome = ""
  }

  if (-not (Test-CentralUrlTargetsLocalMachine -Url $CentralUrl)) {
    return [PSCustomObject] $proof
  }
  try {
    $uri = [System.Uri] $CentralUrl
    if (@("http", "https") -notcontains $uri.Scheme.ToLowerInvariant()) {
      $proof.Reason = "central_url_scheme_not_http"
      return [PSCustomObject] $proof
    }
    $proof.CentralPort = [int] $uri.Port
    if ($proof.CentralPort -lt 1 -or $proof.CentralPort -gt 65535) {
      $proof.Reason = "central_url_port_invalid"
      return [PSCustomObject] $proof
    }
  } catch {
    $proof.Reason = "central_url_invalid"
    return [PSCustomObject] $proof
  }
  if (-not (Test-Path -LiteralPath $recordPath -PathType Leaf)) {
    $proof.Reason = "local_broker_record_missing"
    return [PSCustomObject] $proof
  }
  try {
    $record = Get-Content -LiteralPath $recordPath -Raw | ConvertFrom-Json
  } catch {
    $proof.Reason = "local_broker_record_unreadable"
    return [PSCustomObject] $proof
  }

  $proof.RecordPort = $record.port
  $proof.RecordHome = [string] $record.home
  $proof.RecordTeamHome = [string] $record.team_home
  if ([string] $record.mode -ne "broker") {
    $proof.Reason = "local_broker_record_mode_mismatch"
    return [PSCustomObject] $proof
  }
  try {
    $recordPort = [int] $record.port
  } catch {
    $proof.Reason = "local_broker_record_port_invalid"
    return [PSCustomObject] $proof
  }
  if ($recordPort -lt 1 -or $recordPort -gt 65535) {
    $proof.Reason = "local_broker_record_port_invalid"
    return [PSCustomObject] $proof
  }
  if ($recordPort -ne $proof.CentralPort) {
    $proof.Reason = "local_broker_record_port_mismatch"
    return [PSCustomObject] $proof
  }
  if (-not (Test-SharedContextSamePath -Left $proof.RecordHome -Right $HomePath)) {
    $proof.Reason = "local_broker_record_home_mismatch"
    return [PSCustomObject] $proof
  }
  if (-not (Test-SharedContextSamePath -Left $proof.RecordTeamHome -Right $TeamHomePath)) {
    $proof.Reason = "local_broker_record_team_home_mismatch"
    return [PSCustomObject] $proof
  }

  $proof.Eligible = $true
  $proof.Reason = "local_broker_record_exact_match"
  return [PSCustomObject] $proof
}
