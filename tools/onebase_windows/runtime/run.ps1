param(
    [Parameter(Mandatory=$true)][ValidateSet('server','worker')][string]$Mode,
    [switch]$FullAccess,
    [string]$PoolConfig
)
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$source = Join-Path $root 'source'
# Existing installations may run this script directly from a second checkout.
if ((Split-Path -Leaf $PSScriptRoot) -eq 'runtime' -and
    (Test-Path -LiteralPath (Join-Path $PSScriptRoot '../pool-node.ps1'))) {
    $source = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../../..')).Path
    $root = Split-Path -Parent $source
}
$env:PP_DATA_DIR = Join-Path $root 'data'
$env:PP_PIPELINE_PROFILES = Join-Path $env:PP_DATA_DIR 'pipeline_profiles.json'
$env:PP_PIPELINE_LEASE_KEY_FILE = Join-Path $env:PP_DATA_DIR 'pipeline-lease.key'
$env:PYTHONPATH = $source
$env:PYTHONUTF8 = '1'
$env:PYTHONUNBUFFERED = '1'
$env:PP_CONCURRENCY = '1'
if ($PSBoundParameters.ContainsKey('PoolConfig')) {
    if ($Mode -ne 'worker' -or -not $PoolConfig) { throw 'PoolConfig requires worker mode and a node file' }
    if (-not (Test-Path -LiteralPath (Join-Path $source 'promptpilot/pool_worker.py'))) { throw 'Update the worker code first' }
    if (-not (Test-Path -LiteralPath (Join-Path $env:PP_DATA_DIR 'promptpilot.db'))) { throw 'Missing local database' }
    $env:PP_POOL_CONFIG = (Resolve-Path -LiteralPath $PoolConfig -ErrorAction Stop).Path
} else {
    Remove-Item Env:PP_POOL_CONFIG -ErrorAction SilentlyContinue
}
$env:PP_ONEBASE_FULL_ACCESS = if ($FullAccess -and $Mode -eq 'worker') { '1' } else { '0' }
$python = Join-Path $root 'native-runtime/Scripts/python.exe'
$cliArgs = @($Mode)
if ($Mode -eq 'server') { $cliArgs += @('--host','127.0.0.1','--port','8420') }
Push-Location -LiteralPath $root
try {
    $poolWorker = $Mode -eq 'worker' -and $PSBoundParameters.ContainsKey('PoolConfig')
    if ($poolWorker) { $env:PP_RELOAD_VIA_LAUNCHER = '1' }
    do {
        & $python -m promptpilot.cli @cliArgs
        $code = $LASTEXITCODE
    } while ($poolWorker -and $code -eq 75)
} finally {
    Pop-Location
}
exit $code
