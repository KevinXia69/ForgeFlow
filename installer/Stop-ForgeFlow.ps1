$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) { throw 'Docker is not installed.' }
$endpoint = $env:DOCKER_HOST
if ($env:DOCKER_CONTEXT) { $endpoint = & docker context inspect $env:DOCKER_CONTEXT --format '{{.Endpoints.docker.Host}}'; if ($LASTEXITCODE -ne 0) { throw 'Docker context unavailable.' } }
if (-not $endpoint) { $endpoint = & docker context inspect --format '{{.Endpoints.docker.Host}}'; if ($LASTEXITCODE -ne 0) { throw 'Docker context unavailable.' } }
if ($endpoint -notmatch '^(unix|npipe)://') { throw 'Refusing to stop containers on a remote Docker endpoint.' }
& docker compose version *> $null
$script:ComposePlugin = ($LASTEXITCODE -eq 0)
if (-not $script:ComposePlugin -and -not (Get-Command docker-compose -ErrorAction SilentlyContinue)) { throw 'Docker Compose v2 is required.' }
$script:ComposeBase = 'compose.yaml'
if (-not (Test-Path 'compose.yaml') -and (Test-Path '../deploy/workbench/compose.yaml')) { $script:ComposeBase = '../deploy/workbench/compose.yaml' }
function Invoke-Compose([string[]]$Arguments, [string]$InputFile) {
    $common = @('-p','forgeflow-local','-f',$script:ComposeBase)
    $engine = 'docker-compose'
    if ($script:ComposePlugin) { $engine = 'docker'; $common = @('compose') + $common }
    if ($InputFile) { (Get-Content -Raw -LiteralPath $InputFile) | & $engine @common @Arguments }
    else { & $engine @common @Arguments }
    if ($LASTEXITCODE -ne 0) { throw 'Safe stop failed. No data was deleted.' }
}
$running = Invoke-Compose @('ps','--status','running','--services')
if ($running -contains 'api') { Invoke-Compose @('stop','-t','-1','api') | Out-Host }
if ($running -contains 'supervisor') {
    # Only the drain helper may report success. Empty or truncated stdin must fail closed.
    # Let Python decode source bytes, including Windows PowerShell's UTF-8 BOM.
    Invoke-Compose -Arguments @('exec','-T','supervisor','python','-c','import sys; exec(sys.stdin.buffer.read()); sys.exit(1)') -InputFile 'drain.py' | Out-Host
}
Invoke-Compose @('stop','-t','-1') | Out-Host
Write-Host 'ForgeFlow stopped. Configuration, databases, documents and local volumes are preserved.'
