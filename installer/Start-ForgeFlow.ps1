param([switch]$Configure, [switch]$NoOpen)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
function Invoke-Docker([string[]]$Arguments) {
    $output = & docker @Arguments
    if ($LASTEXITCODE -ne 0) { throw 'Docker command failed. No local data was deleted.' }
    return $output
}
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw 'Install Docker Desktop with Linux containers: https://docs.docker.com/desktop/setup/install/windows-install/'
}
& docker compose version *> $null
$script:ComposePlugin = ($LASTEXITCODE -eq 0)
if (-not $script:ComposePlugin -and -not (Get-Command docker-compose -ErrorAction SilentlyContinue)) {
    throw 'Docker Compose v2 is required: https://docs.docker.com/compose/install/'
}
$endpoint = $env:DOCKER_HOST
if ($env:DOCKER_CONTEXT) { $endpoint = & docker context inspect $env:DOCKER_CONTEXT --format '{{.Endpoints.docker.Host}}'; if ($LASTEXITCODE -ne 0) { throw 'Docker context unavailable.' } }
if (-not $endpoint) { $endpoint = Invoke-Docker @('context','inspect','--format','{{.Endpoints.docker.Host}}') }
if ($endpoint -notmatch '^(unix|npipe)://') { throw 'Select a local Docker context first. Remote endpoints are not supported.' }
$osType = Invoke-Docker @('info','--format','{{.OSType}}')
if ($osType -ne 'linux') { throw 'Start Docker Desktop and select Linux containers.' }
$script:ComposeBase = 'compose.yaml'
$script:ComposeExtra = @()
$sourceBuild = -not (Test-Path 'compose.yaml') -and (Test-Path '../deploy/workbench/compose.yaml')
if ($sourceBuild) {
    $script:ComposeBase = '../deploy/workbench/compose.yaml'
    $script:ComposeExtra = @('-f','../deploy/workbench/compose.source.yaml')
} elseif ((Test-Path 'source' -PathType Container) -and (Test-Path 'release.json')) {
    $sourceBuild = -not (Get-Content -Raw -LiteralPath 'release.json' | ConvertFrom-Json).app_image
    if ($sourceBuild) { $script:ComposeExtra = @('-f','compose.source.yaml') }
}
function Invoke-Compose([string[]]$Arguments, [switch]$AllowFailure, [string]$InputFile) {
    $common = @('-p','forgeflow-local','-f',$script:ComposeBase) + $script:ComposeExtra
    $engine = 'docker-compose'
    if ($script:ComposePlugin) { $engine = 'docker'; $common = @('compose') + $common }
    if ($InputFile) { (Get-Content -Raw -LiteralPath $InputFile) | & $engine @common @Arguments }
    else { & $engine @common @Arguments }
    if ($LASTEXITCODE -ne 0 -and -not $AllowFailure) { throw 'Compose command failed. Configuration and local data are preserved.' }
}
function Open-LocalUrl([string]$Url) {
    if ($NoOpen) { Write-Host $Url } else { Start-Process $Url }
}
$running = Invoke-Compose @('ps','--status','running','--services')
$currentImages = $true
if ($sourceBuild) {
    Invoke-Compose @('build','setup','odoo-init') | Out-Host
    foreach ($service in @('api','odoo')) {
        $image = if ($service -eq 'odoo') { 'forgeflow-workbench-odoo:source' } else { 'forgeflow-workbench:source' }
        $container = Invoke-Compose @('ps','-q',$service)
        if (-not $container -or (Invoke-Docker @('inspect','--format','{{.Image}}',$container)) -ne (Invoke-Docker @('image','inspect','--format','{{.Id}}',$image))) { $currentImages = $false }
    }
}
if (-not $Configure -and $currentImages -and $running -contains 'api') {
    Invoke-Compose @('exec','-T','api','python','-m','forgeflow.local_workbench.runtime','doctor') | Out-Host
    Write-Host 'ForgeFlow is already running. To install a new version, safely stop it first.'
    Open-LocalUrl 'http://127.0.0.1:17800/app/'
    exit 0
}
if ($Configure -or ($sourceBuild -and -not $currentImages -and $running)) {
    $running = Invoke-Compose @('ps','--status','running','--services')
    if ($running -contains 'api') { Invoke-Compose @('stop','-t','-1','api') | Out-Host }
    if ($running -contains 'supervisor') {
        # Only the drain helper may report success. Empty or truncated stdin must fail closed.
        # Let Python decode source bytes, including Windows PowerShell's UTF-8 BOM.
        Invoke-Compose -Arguments @('exec','-T','supervisor','python','-c','import sys; exec(sys.stdin.buffer.read()); sys.exit(1)') -InputFile 'drain.py' | Out-Host
    }
    Invoke-Compose @('stop','-t','-1','supervisor','docmind') | Out-Host
}
if (-not $sourceBuild) { Invoke-Compose -Arguments @('pull','setup','odoo-init') -AllowFailure | Out-Host }
if (-not $sourceBuild -and $LASTEXITCODE -ne 0) {
    if (-not (Test-Path 'compose.source.yaml') -or -not (Test-Path 'source' -PathType Container)) { throw 'Image download failed. Download the complete release bundle to use its source fallback.' }
    Write-Host 'Prebuilt images are unavailable. Building the bundled source locally; base images still require internet access.'
    $script:ComposeExtra = @('-f','compose.source.yaml')
    Invoke-Compose @('build','setup','odoo-init') | Out-Host
}
Invoke-Compose @('up','-d','--force-recreate','setup') | Out-Host
$setupUrl = $null
for ($attempt = 0; $attempt -lt 60; $attempt++) {
    $candidate = Invoke-Compose -Arguments @('exec','-T','setup','python','-m','forgeflow.local_workbench.setup','url') -AllowFailure
    if ($LASTEXITCODE -eq 0) { $setupUrl = [string]$candidate; break }
    Start-Sleep -Seconds 2
}
if (-not $setupUrl) { throw 'Local setup did not become ready. Check Docker service status.' }
Invoke-Compose -Arguments @('exec','-T','setup','python','-m','forgeflow.local_workbench.setup','status') -AllowFailure | Out-Null
if ($Configure -or $LASTEXITCODE -ne 0) {
    Write-Host 'Complete the local setup page. The private one-time link expires after 30 minutes.'
    Open-LocalUrl $setupUrl
    $saved = $false
    for ($attempt = 0; $attempt -lt 900; $attempt++) {
        Invoke-Compose -Arguments @('exec','-T','setup','python','-m','forgeflow.local_workbench.setup','status','--saved') -AllowFailure | Out-Null
        if ($LASTEXITCODE -eq 0) { $saved = $true; break }
        Start-Sleep -Seconds 2
    }
    if (-not $saved) { Invoke-Compose @('stop','setup') | Out-Null; throw 'Setup was not completed. Run the launcher again. Existing data is preserved.' }
}
$setupUrl = $null
Write-Host 'Starting ForgeFlow. Initial download and initialization can take several minutes.'
if ($Configure) { Invoke-Compose @('up','-d','--wait','--wait-timeout','900','--force-recreate','api','supervisor','docmind') | Out-Host }
else { Invoke-Compose @('up','-d','--wait','--wait-timeout','900') | Out-Host }
Invoke-Compose @('exec','-T','supervisor','python','-m','forgeflow.local_workbench.runtime','resume-admission') | Out-Host
Invoke-Compose @('stop','setup') | Out-Host
Write-Host 'ForgeFlow is ready. Open the workbench directly in your browser. Stop scripts preserve your data.'
Open-LocalUrl 'http://127.0.0.1:17800/app/'
