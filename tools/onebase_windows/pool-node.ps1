param(
    [Parameter(Mandatory=$true)][string]$Coordinator,
    [Parameter(Mandatory=$true)][ValidatePattern('^[a-zA-Z0-9_-]{1,40}$')][string]$Node,
    [switch]$ExactFix
)
$ErrorActionPreference = 'Stop'
if ($Coordinator -notmatch '^[a-zA-Z0-9_][a-zA-Z0-9_.@-]*$') { throw 'Invalid SSH destination' }
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../../..')).Path
$data = Join-Path $root 'data'
$nodeFile = Join-Path $data 'pool-node.json'
$fixFile = Join-Path $data 'pool-fix.json'
if ((Test-Path -LiteralPath $nodeFile) -or (Test-Path -LiteralPath $fixFile)) { throw 'Node already configured' }
$cfg = Get-Content -LiteralPath (Join-Path $data 'onebase-merge-pipelinectl.json') -Raw -Encoding UTF8 | ConvertFrom-Json
if ($cfg.repository -ne 'ivanarama/onebase') { throw 'Wrong project' }
$raw = & ssh -o BatchMode=yes -o StrictHostKeyChecking=yes $Coordinator "python3 ~/.local/share/promptpilot-coordinator/pool.py add $Node ivanarama/onebase"
if ($LASTEXITCODE -ne 0) { throw 'Node registration failed' }
$entry = $raw | ConvertFrom-Json
$entry | Add-Member -NotePropertyName ssh -NotePropertyValue $Coordinator
if ($entry.node -ne $Node -or $entry.repository -ne $cfg.repository -or -not $entry.token) { throw 'Incorrect reply' }
$utf8 = [System.Text.UTF8Encoding]::new($false)
if ($ExactFix) {
    $cfg | Add-Member -Force -NotePropertyName parallel_fix_enabled -NotePropertyValue $true
    [IO.File]::WriteAllText($fixFile, ($cfg | ConvertTo-Json -Depth 50), $utf8)
    $entry | Add-Member -NotePropertyName fix_config -NotePropertyValue $fixFile
}
[IO.File]::WriteAllText($nodeFile, ($entry | ConvertTo-Json), $utf8)
Write-Output 'Registered. Keep data/pool-node.json private. The server and worker still require separate startup.'
