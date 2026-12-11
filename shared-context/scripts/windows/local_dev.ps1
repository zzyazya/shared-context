param(
  [ValidateSet("start", "status", "stop")]
  [string] $Action = "start",
  [string] $StateHome = "",
  [string] $WorkspacePath = "",
  [ValidatePattern("^(|gz[0-9]{4})$")]
  [string] $UserId = "",
  [ValidateRange(1024, 65535)]
  [int] $BrokerPort = 8766,
  [ValidateRange(1024, 65535)]
  [int] $SidecarPort = 18765,
  [switch] $SkipInstall,
  [switch] $SkipCodex
)

$ErrorActionPreference = "Stop"
$localProjectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..\..")).Path
$localPython = Join-Path $localProjectRoot ".venv\Scripts\python.exe"
if ([string]::IsNullOrWhiteSpace($StateHome)) {
  $StateHome = Join-Path $env:USERPROFILE ".shared-context-dev"
}
if ([string]::IsNullOrWhiteSpace($WorkspacePath)) {
  $WorkspacePath = Split-Path -Parent $localProjectRoot
}
if ($BrokerPort -eq $SidecarPort) {
  throw "Broker and Sidecar must use different ports."
}

if (-not (Test-Path -LiteralPath $localPython -PathType Leaf)) {
  if ($Action -ne "start") {
    throw "The project environment is missing. Run local_dev.bat first."
  }
  $uvCommand = Get-Command uv -ErrorAction SilentlyContinue
  if (-not $uvCommand) {
    throw "Install uv before running local_dev.bat."
  }
  & $uvCommand.Source venv --python 3.12 --seed (Join-Path $localProjectRoot ".venv")
  if ($LASTEXITCODE -ne 0) {
    throw "Unable to create the Python 3.12 environment."
  }
}

$env:SHARED_CONTEXT_PYTHON = $localPython
. "$PSScriptRoot\common.ps1"
$StateHome = Resolve-SharedContextAbsolutePath -Path $StateHome
$WorkspacePath = Resolve-SharedContextAbsolutePath -Path $WorkspacePath
$env:SHARED_CONTEXT_HOME = $StateHome
$env:SHARED_CONTEXT_TEAM_HOME = Join-Path $StateHome "team-broker"
foreach ($override in @(
  "SHARED_CONTEXT_BROKER_URL",
  "SHARED_CONTEXT_BROKER_TOKEN",
  "SHARED_CONTEXT_OWNER_URL",
  "SHARED_CONTEXT_OWNER_TOKEN"
)) {
  Remove-Item -LiteralPath "Env:$override" -ErrorAction SilentlyContinue
}

if ($Action -eq "stop") {
  Invoke-SharedContext service stop all | ConvertFrom-Json |
    Select-Object -ExpandProperty services |
    Select-Object mode, status, reason
  return
}
if ($Action -eq "status") {
  Invoke-SharedContext service status all | ConvertFrom-Json |
    Select-Object -ExpandProperty services |
    Select-Object mode, status, pid
  return
}

if (-not (Test-Path -LiteralPath $WorkspacePath -PathType Container)) {
  throw "Workspace directory does not exist: $WorkspacePath"
}
if (-not $SkipInstall) {
  $uvCommand = Get-Command uv -ErrorAction Stop
  Push-Location $localProjectRoot
  try {
    & $uvCommand.Source pip install --python $localPython -e ".[dev]"
    if ($LASTEXITCODE -ne 0) {
      throw "Unable to install shared-context and its dependencies."
    }
  } finally {
    Pop-Location
  }
}

$initializeLocalConfig = @'
import json
import sys
from pathlib import Path
from mcp.server.mcpserver import MCPServer
from shared_context.contracts.auth import AuthManager
from shared_context.contracts.config import load_local_config
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.storage import JsonStore

state_root = Path(sys.argv[1])
broker_port = int(sys.argv[2])
sidecar_port = int(sys.argv[3])
paths = ContextPaths(state_root, state_root / 'team-broker')
config = load_local_config(paths)
broker_url = f'http://127.0.0.1:{broker_port}'
owner_url = f'http://127.0.0.1:{sidecar_port}'
current_broker_url = config['central']['url'].rstrip('/')
current_owner_url = config['owner_endpoint']['url'].rstrip('/')
if current_broker_url and current_broker_url != broker_url:
    raise SystemExit('Existing central URL differs; use a separate -StateHome.')
if current_owner_url and current_owner_url != owner_url:
    raise SystemExit('Existing owner URL differs; use a separate -StateHome.')
token = AuthManager(paths).get_or_create_token()
if config['central']['token'] and config['central']['token'] != token:
    raise SystemExit('Existing service credentials differ; use a separate -StateHome.')
config['central'].update(enabled=True, url=broker_url, token=token)
config['owner_endpoint'].update(
    auto_register=True,
    url=owner_url,
    host='127.0.0.1',
    port=sidecar_port,
    advertise_host='127.0.0.1',
)
store = JsonStore(paths)
with store.lock():
    store.write_json(paths.config, config)
print(json.dumps({'home': str(paths.root), 'broker': broker_url, 'sidecar': owner_url}))
'@

Invoke-SharedContextPython -Arguments @(
  "-c", $initializeLocalConfig, $StateHome, [string] $BrokerPort, [string] $SidecarPort
) -FailureMessage "Unable to initialize local configuration"

Invoke-SharedContext service start broker --host 127.0.0.1 --broker-port ([string] $BrokerPort) |
  ConvertFrom-Json | Select-Object mode, status, pid, reason
try {
  Invoke-SharedContextModule -Module "shared_context.broker_host" -Arguments @(
    "register", "--home", $StateHome, "--team-home", $env:SHARED_CONTEXT_TEAM_HOME,
    "--bind-host", "127.0.0.1"
  )
} catch {
  Write-Host "Unity host registration was not updated: $($_.Exception.Message)"
}
Invoke-SharedContext service start sidecar --host 127.0.0.1 --sidecar-port ([string] $SidecarPort) --no-auto-port |
  ConvertFrom-Json | Select-Object mode, status, pid, reason

if (-not $SkipCodex) {
  Invoke-SharedContext mcp install --target codex --workspace-path $WorkspacePath |
    ConvertFrom-Json | Select-Object status, config_path, backup_path
}
if ($UserId) {
  Invoke-SharedContext setup --workspace-path $WorkspacePath --user-id $UserId --confirmed-by-user
}

Invoke-SharedContext service status all | ConvertFrom-Json |
  Select-Object -ExpandProperty services |
  Select-Object mode, status, pid
Write-Host "Local services are ready. State: $StateHome"
if (-not $UserId) {
  Write-Host "Identity and workspace setup remain pending. Use your real gz#### user ID in the Agent."
}
if (-not $SkipCodex) {
  Write-Host "Restart Codex and open a new session to load the registered MCP server and Hook."
}
