# Run from a fresh installation with PromptPilot in <root>/source.
param(
    [Parameter(Mandatory=$true)][string]$Coordinator,
    [Parameter(Mandatory=$true)][ValidatePattern('^[a-zA-Z0-9_-]{1,40}$')][string]$Node,
    [string]$CodexExe,
    [switch]$CheckOnly
)
$ErrorActionPreference = 'Stop'
if ($Coordinator -notmatch '^[a-zA-Z0-9_][a-zA-Z0-9_.@-]*$') { throw 'Invalid SSH destination' }
$source = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
if ((Split-Path -Leaf $source) -ne 'source') { throw 'Clone or extract PromptPilot into a folder named source' }
$root = Split-Path -Parent $source
$python = Join-Path $root 'native-runtime/Scripts/python.exe'
$env:PYTHONUTF8 = '1'
$env:PYTHONPATH = $source
function Assert-ProgramSucceeded([string]$Step) {
    if ($LASTEXITCODE -ne 0) { throw "$Step failed. No worker started." }
}
Push-Location -LiteralPath $root
try {
    if (Test-Path -LiteralPath 'data') { throw 'Use a fresh folder. Existing data will not be replaced.' }
    foreach ($tool in 'git', 'gh', 'go', 'ssh') { Get-Command -Name $tool -CommandType Application -ErrorAction Stop | Out-Null }
    if (-not $CodexExe) {
        $cmd = Get-Command codex.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($cmd) { $CodexExe = $cmd.Source }
        elseif (Get-Command npm.cmd -ErrorAction SilentlyContinue) {
            $packages = Join-Path (& npm.cmd root -g) '@openai'
            $candidates = @(Get-ChildItem -LiteralPath $packages -File -Filter 'codex.exe' -Recurse -ErrorAction SilentlyContinue)
            if ($candidates.Count -eq 1) { $CodexExe = $candidates[0].FullName }
        }
    }
    if (-not $CodexExe -or (Split-Path -Leaf $CodexExe) -ne 'codex.exe') { throw 'Specify the trusted Codex CLI with -CodexExe' }
    $CodexExe = (Resolve-Path -LiteralPath $CodexExe).Path
    & $CodexExe login status
    Assert-ProgramSucceeded 'Codex login'
    $login = & gh api user --jq .login
    Assert-ProgramSucceeded 'GitHub login'
    if ($login -ne 'ivanarama') { throw 'Expected the trusted GitHub account ivanarama' }
    & ssh -o ConnectTimeout=6 -o BatchMode=yes -o StrictHostKeyChecking=yes $Coordinator 'systemctl --user is-active promptpilot-coordinator.service'
    Assert-ProgramSucceeded 'SSH or coordinator check'
    $useUv = [bool](Get-Command uv -CommandType Application -ErrorAction SilentlyContinue)
    if (-not $useUv) {
        & py -3.12 --version
        Assert-ProgramSucceeded 'Install Python 3.12 or uv'
    }
    if ($CheckOnly) { Write-Output 'Prerequisites OK. Nothing installed.'; return }
    if (-not (Test-Path -LiteralPath 'onebase')) {
        & git clone https://github.com/ivanarama/onebase.git onebase
        Assert-ProgramSucceeded 'OneBase checkout'
    } else {
        $remote = & git -C onebase remote get-url origin
        Assert-ProgramSucceeded 'OneBase remote'
        if ($remote -ne 'https://github.com/ivanarama/onebase.git') { throw 'Unexpected OneBase remote' }
        $dirty = & git -C onebase status --porcelain
        Assert-ProgramSucceeded 'OneBase status'
        if ($dirty) { throw 'OneBase checkout is not clean' }
    }
    if (-not (Test-Path -LiteralPath $python)) {
        if ($useUv) { & uv venv --python 3.12 native-runtime }
        else { & py -3.12 -m venv native-runtime }
        Assert-ProgramSucceeded 'Python environment'
    }
    if ($useUv) { & uv pip install --python $python -e .\source }
    else { & $python -m pip install -e .\source }
    Assert-ProgramSucceeded 'PromptPilot installation'
    & go -C onebase build -o (Join-Path $root 'pipelinehealth.exe') ./tools/pipelinehealth
    Assert-ProgramSucceeded 'Health checker build'
    & $python .\source\tools\onebase_windows\install.py --codex-exe $CodexExe
    Assert-ProgramSucceeded 'Paused queue initialization'
    & .\source\tools\onebase_windows\pool-node.ps1 -Coordinator $Coordinator -Node $Node -ExactFix
    & $python -m promptpilot.pool_worker .\data\pool-node.json
    Assert-ProgramSucceeded 'Node connectivity'
    Write-Output 'Ready. Worker and local series remain paused. See source/docs/pool.md.'
} finally {
    Pop-Location
}
