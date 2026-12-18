param(
    [Parameter(Mandatory=$true)][ValidateSet('server','worker')][string]$Mode,
    [switch]$FullAccess
)
$ErrorActionPreference = 'Stop'
$env:PP_DATA_DIR = Join-Path $PSScriptRoot 'data'
$env:PP_PIPELINE_PROFILES = Join-Path $env:PP_DATA_DIR 'pipeline_profiles.json'
$env:PP_PIPELINE_LEASE_KEY_FILE = Join-Path $env:PP_DATA_DIR 'pipeline-lease.key'
$env:PYTHONPATH = Join-Path $PSScriptRoot 'source'
$env:PYTHONUTF8 = '1'
$env:PYTHONUNBUFFERED = '1'
$env:PP_CONCURRENCY = '1'
$env:PP_ONEBASE_FULL_ACCESS = if ($FullAccess -and $Mode -eq 'worker') { '1' } else { '0' }
$python = Join-Path $PSScriptRoot 'native-runtime/Scripts/python.exe'
$cliArgs = @($Mode)
if ($Mode -eq 'server') { $cliArgs += @('--host','127.0.0.1','--port','8420') }
Push-Location -LiteralPath $PSScriptRoot
try {
    & $python -m promptpilot.cli @cliArgs
    $code = $LASTEXITCODE
} finally {
    Pop-Location
}
exit $code
