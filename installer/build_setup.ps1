#Requires -Version 5.1
<#
.SYNOPSIS
    Builds Vespera_Setup.exe.

.DESCRIPTION
    1. Runs the Python test suite unless -SkipTests.
    2. Freezes the core and watchdog with PyInstaller (one-folder).
    3. Copies the Godot overlay export.
    4. Assembles installer\payload\.
    5. Compiles installer\Vespera.iss with Inno Setup 6.
    6. Writes SHA256SUMS.txt next to the installer.

.PARAMETER Version
    Version stamped into the installer (default 0.1.0).

.PARAMETER SkipTests
    Skip pytest (CI runs it separately, local builds may want speed).

.PARAMETER AllowMissingOverlay
    Build without the 3D overlay export (core-only smoke builds).

.PARAMETER IncludeModels
    Copy a locally staged models\ folder into the payload. Never do this for a
    public release; models are downloaded and verified at install time.
#>
[CmdletBinding()]
param(
    [string]$Version = '0.1.0',
    [switch]$SkipTests,
    [switch]$AllowMissingOverlay,
    [switch]$IncludeModels
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$InstallerDir = $PSScriptRoot
$RepoRoot = Split-Path -Parent $InstallerDir
$PayloadDir = Join-Path $InstallerDir 'payload'
$BuildDir = Join-Path $RepoRoot 'build'
$OutputDir = Join-Path $InstallerDir 'output'
$ChecksumPath = Join-Path $OutputDir 'SHA256SUMS.txt'

function Write-Step {
    param([string]$Message)
    Write-Host ''
    Write-Host ('== ' + $Message) -ForegroundColor Cyan
}

function Fail {
    param([string]$Message)
    Write-Host ('ERROR: ' + $Message) -ForegroundColor Red
    exit 1
}

function Resolve-Python {
    $python = Get-Command python -ErrorAction SilentlyContinue
    if ($null -eq $python) {
        Fail 'Python 3.11+ is required on PATH to build the installer.'
    }
    $version = & $python.Source -c "import sys; print('%d.%d' % sys.version_info[:2])"
    if ($LASTEXITCODE -ne 0) { Fail 'Could not query Python.' }
    Write-Host ("  Python " + $version + " at " + $python.Source)
    return $python.Source
}

function Resolve-Iscc {
    $candidates = @(
        (Join-Path ${env:ProgramFiles(x86)} 'Inno Setup 6\ISCC.exe'),
        (Join-Path $env:ProgramFiles 'Inno Setup 6\ISCC.exe')
    )
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path -LiteralPath $candidate)) { return $candidate }
    }
    $command = Get-Command ISCC.exe -ErrorAction SilentlyContinue
    if ($null -ne $command) { return $command.Source }
    Fail 'Inno Setup 6 (ISCC.exe) not found. Install it with: choco install innosetup -y'
}

$python = Resolve-Python
$iscc = Resolve-Iscc
Write-Host ("  ISCC: " + $iscc)

if (-not $SkipTests) {
    Write-Step 'Tests'
    Push-Location $RepoRoot
    try {
        & $python -m pytest -q
        if ($LASTEXITCODE -ne 0) { Fail "pytest failed with exit code $LASTEXITCODE" }
    }
    finally {
        Pop-Location
    }
}

Write-Step 'PyInstaller'
& $python -m PyInstaller --version *> $null
if ($LASTEXITCODE -ne 0) {
    Fail 'PyInstaller is missing. Install it with: python -m pip install pyinstaller'
}

if (-not (Test-Path -LiteralPath (Join-Path $RepoRoot 'core\orchestrator.py'))) {
    Fail 'core\orchestrator.py not found; cannot freeze VesperaCore.'
}
if (-not (Test-Path -LiteralPath (Join-Path $RepoRoot 'watchdog\service.py'))) {
    Fail 'watchdog\service.py not found; cannot freeze VesperaWatchdog.'
}

if (Test-Path -LiteralPath $PayloadDir) { Remove-Item -LiteralPath $PayloadDir -Recurse -Force }
New-Item -ItemType Directory -Path $PayloadDir -Force | Out-Null
New-Item -ItemType Directory -Path $BuildDir -Force | Out-Null

Push-Location $RepoRoot
try {
    $coreOut = Join-Path $BuildDir 'pyinstaller-core'
    $coreWork = Join-Path $BuildDir 'pyinstaller-core-work'
    & $python -m PyInstaller --noconfirm --clean --onedir --name VesperaCore `
        --distpath $coreOut --workpath $coreWork --specpath $BuildDir --paths $RepoRoot `
        (Join-Path $RepoRoot 'core\orchestrator.py')
    if ($LASTEXITCODE -ne 0) { Fail "PyInstaller failed for VesperaCore (exit $LASTEXITCODE)" }
    if (-not (Test-Path -LiteralPath (Join-Path $coreOut 'VesperaCore\VesperaCore.exe'))) {
        Fail "PyInstaller did not produce $coreOut\VesperaCore\VesperaCore.exe"
    }
    Copy-Item -LiteralPath (Join-Path $coreOut 'VesperaCore') -Destination (Join-Path $PayloadDir 'core') -Recurse -Force

    $watchdogOut = Join-Path $BuildDir 'pyinstaller-watchdog'
    $watchdogWork = Join-Path $BuildDir 'pyinstaller-watchdog-work'
    & $python -m PyInstaller --noconfirm --clean --onedir --name VesperaWatchdog `
        --distpath $watchdogOut --workpath $watchdogWork --specpath $BuildDir --paths $RepoRoot `
        (Join-Path $RepoRoot 'watchdog\service.py')
    if ($LASTEXITCODE -ne 0) { Fail "PyInstaller failed for VesperaWatchdog (exit $LASTEXITCODE)" }
    if (-not (Test-Path -LiteralPath (Join-Path $watchdogOut 'VesperaWatchdog\VesperaWatchdog.exe'))) {
        Fail "PyInstaller did not produce $watchdogOut\VesperaWatchdog\VesperaWatchdog.exe"
    }
    Copy-Item -LiteralPath (Join-Path $watchdogOut 'VesperaWatchdog') -Destination (Join-Path $PayloadDir 'watchdog') -Recurse -Force
}
finally {
    Pop-Location
}

Write-Step 'Overlay'
$overlaySource = Join-Path $RepoRoot 'avatar_3d\host\build\VesperaOverlay.exe'
if (Test-Path -LiteralPath $overlaySource) {
    $overlayTarget = Join-Path $PayloadDir 'overlay'
    New-Item -ItemType Directory -Path $overlayTarget -Force | Out-Null
    Copy-Item -Path (Join-Path (Split-Path -Parent $overlaySource) '*') -Destination $overlayTarget -Recurse -Force
    Write-Host '  Godot overlay export copied.'
}
elseif ($AllowMissingOverlay) {
    Write-Host '  [warn] Overlay export missing; continuing because -AllowMissingOverlay was passed.' -ForegroundColor Yellow
}
else {
    Fail 'avatar_3d\host\build\VesperaOverlay.exe is missing. Export it first: godot --headless --path avatar_3d/host --export-release "Windows Desktop" build/VesperaOverlay.exe (or pass -AllowMissingOverlay for a core-only build).'
}

Write-Step 'Config and scripts'
$configTarget = Join-Path $PayloadDir 'config'
New-Item -ItemType Directory -Path $configTarget -Force | Out-Null
Copy-Item -Path (Join-Path $RepoRoot 'config\*') -Destination $configTarget -Recurse -Force

$installerTarget = Join-Path $PayloadDir 'installer'
New-Item -ItemType Directory -Path $installerTarget -Force | Out-Null
$scriptFiles = @(
    @{ source = (Join-Path $InstallerDir 'bootstrap.ps1'); name = 'bootstrap.ps1' },
    @{ source = (Join-Path $InstallerDir 'power.ps1'); name = 'power.ps1' },
    @{ source = (Join-Path $InstallerDir 'fetch_models.ps1'); name = 'fetch_models.ps1' },
    @{ source = (Join-Path $InstallerDir 'models.json'); name = 'models.json' },
    @{ source = (Join-Path $RepoRoot 'watchdog\install_guard.ps1'); name = 'install_guard.ps1' }
)
foreach ($entry in $scriptFiles) {
    if (-not (Test-Path -LiteralPath $entry.source)) {
        Fail ("Missing packaging input: " + $entry.source)
    }
    Copy-Item -LiteralPath $entry.source -Destination (Join-Path $installerTarget $entry.name) -Force
}

$tasksSource = Join-Path $RepoRoot 'watchdog\tasks'
if (Test-Path -LiteralPath $tasksSource) {
    $tasksTarget = Join-Path $PayloadDir 'watchdog\tasks'
    if (-not (Test-Path -LiteralPath $tasksTarget)) {
        New-Item -ItemType Directory -Path $tasksTarget -Force | Out-Null
    }
    Copy-Item -Path (Join-Path $tasksSource '*.xml') -Destination $tasksTarget -Force
    Copy-Item -LiteralPath (Join-Path $RepoRoot 'watchdog\install_guard.ps1') -Destination (Join-Path $PayloadDir 'watchdog\install_guard.ps1') -Force
}
else {
    Fail 'watchdog\tasks\*.xml not found.'
}

$version | Set-Content -LiteralPath (Join-Path $PayloadDir 'VERSION') -Encoding ASCII
if (Test-Path -LiteralPath (Join-Path $RepoRoot 'README.md')) {
    Copy-Item -LiteralPath (Join-Path $RepoRoot 'README.md') -Destination (Join-Path $PayloadDir 'README.md') -Force
}

if ($IncludeModels) {
    $modelsSource = Join-Path $RepoRoot 'models'
    if (Test-Path -LiteralPath $modelsSource) {
        Write-Host '  [warn] Embedding models\ in the installer; do not publish this build.' -ForegroundColor Yellow
        Copy-Item -Path (Join-Path $modelsSource '*') -Destination (Join-Path $PayloadDir 'models') -Recurse -Force
    }
}

Write-Step 'Inno Setup'
if (-not (Test-Path -LiteralPath $OutputDir)) {
    New-Item -ItemType Directory -Path $OutputDir -Force | Out-Null
}
Push-Location $InstallerDir
try {
    & $iscc "/DAppVersion=$Version" 'Vespera.iss'
    if ($LASTEXITCODE -ne 0) { Fail "ISCC failed with exit code $LASTEXITCODE" }
}
finally {
    Pop-Location
}

$setupExe = Join-Path $OutputDir 'Vespera_Setup.exe'
if (-not (Test-Path -LiteralPath $setupExe)) {
    Fail "Expected installer was not produced: $setupExe"
}

Write-Step 'Checksums'
$lines = New-Object System.Collections.Generic.List[string]
$hash = (Get-FileHash -LiteralPath $setupExe -Algorithm SHA256).Hash.ToLowerInvariant()
$lines.Add($hash + '  Vespera_Setup.exe') | Out-Null
$overlayExe = Join-Path $PayloadDir 'overlay\VesperaOverlay.exe'
if (Test-Path -LiteralPath $overlayExe) {
    $overlayHash = (Get-FileHash -LiteralPath $overlayExe -Algorithm SHA256).Hash.ToLowerInvariant()
    $lines.Add($overlayHash + '  VesperaOverlay.exe') | Out-Null
}
$lines | Set-Content -LiteralPath $ChecksumPath -Encoding ASCII

Write-Host ''
$sizeMb = [math]::Round((Get-Item -LiteralPath $setupExe).Length / 1MB, 1)
Write-Host ("Built " + $setupExe + " (" + $sizeMb + " MB)") -ForegroundColor Green
Write-Host ("Checksums: " + $ChecksumPath)
