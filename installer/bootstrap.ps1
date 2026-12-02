#Requires -Version 5.1
<#
.SYNOPSIS
    Vespera Windows 11 bootstrapper and hardware preflight auditor.

.DESCRIPTION
    Validates the host, chooses a hardware tier, lays out C:\Vespera, verifies
    or fetches the local model set, applies the power policy and installs the
    watchdog persistence layer.

    This is the script invoked by Vespera_Setup.exe (through its [Run] entry)
    and can also be run directly from a repository checkout for development.

.PARAMETER PayloadRoot
    Folder containing core\, overlay\, watchdog\, config\ and installer\.
    Defaults to this script's parent folder.

.PARAMETER InstallDir
    Destination root. Defaults to C:\Vespera (required by the service paths).

.PARAMETER Tier
    auto (detect), tier_1_16gb_8vram, tier_2_32gb_8vram or tier_3_64gb_desktop.

.PARAMETER AllowUnverified
    Install models even though models.json has no pinned digest/revision.

.PARAMETER SkipModelDownload
    Assume models are already staged under <InstallDir>\models.

.PARAMETER SkipGuard
    Do not install the service or scheduled tasks (development only).

.PARAMETER Force
    Skip the single interactive confirmation.
#>
[CmdletBinding()]
param(
    [string]$PayloadRoot = $PSScriptRoot,
    [string]$InstallDir = 'C:\Vespera',
    [ValidateSet('auto', 'tier_1_16gb_8vram', 'tier_2_32gb_8vram', 'tier_3_64gb_desktop')]
    [string]$Tier = 'auto',
    [switch]$AllowUnverified,
    [switch]$SkipModelDownload,
    [switch]$SkipGuard,
    [switch]$Force
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$MinimumFreeGb = 25
$MinimumBuild = 22000
$script:Warnings = New-Object System.Collections.Generic.List[string]

function Write-Step {
    param([string]$Message)
    Write-Host ''
    Write-Host ('== ' + $Message) -ForegroundColor Cyan
}

function Write-Ok {
    param([string]$Message)
    Write-Host ('  [ok]   ' + $Message) -ForegroundColor Green
}

function Write-Note {
    param([string]$Message)
    Write-Host ('  [note] ' + $Message) -ForegroundColor DarkGray
}

function Write-Warn {
    param([string]$Message)
    $script:Warnings.Add($Message) | Out-Null
    Write-Host ('  [warn] ' + $Message) -ForegroundColor Yellow
}

function Assert-Administrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Vespera setup must run elevated. Right-click and choose "Run as administrator".'
    }
}

function Assert-Windows11 {
    $build = [Environment]::OSVersion.Version.Build
    if ($build -lt $MinimumBuild) {
        throw "Windows 11 (build $MinimumBuild or newer) is required. Detected build $build."
    }
    Write-Ok "Windows 11 build $build"
}

function Get-GpuVramMb {
    param([UInt32]$AdapterRamMb, [string]$Name)
    $smi = Get-Command nvidia-smi -ErrorAction SilentlyContinue
    if ($null -ne $smi) {
        try {
            $output = & $smi.Source --query-gpu=memory.total --format=csv,noheader,nounits 2>$null
            if ($LASTEXITCODE -eq 0 -and $null -ne $output) {
                $values = @($output | ForEach-Object { [int](($_ -split '\s+')[0].Trim()) })
                $max = ($values | Measure-Object -Maximum).Maximum
                if ($max -gt 0) { return [int]$max }
            }
        }
        catch {
            Write-Note "nvidia-smi probe failed for $Name"
        }
    }
    $maxRegistryMb = 0
    $keys = Get-ItemProperty -Path 'HKLM:\SYSTEM\CurrentControlSet\Control\Video\*\0000' -ErrorAction SilentlyContinue
    foreach ($key in @($keys)) {
        if ($null -eq $key) { continue }
        $property = $key.PSObject.Properties['HardwareInformation.qwMemorySize']
        if ($null -ne $property -and $null -ne $property.Value) {
            $mb = [int]([math]::Round([double]$property.Value / 1MB, 0))
            if ($mb -gt $maxRegistryMb) { $maxRegistryMb = $mb }
        }
    }
    if ($maxRegistryMb -gt 0) { return $maxRegistryMb }
    if ($AdapterRamMb -gt 0) { return [int]$AdapterRamMb }
    return 0
}

function Get-HardwareSnapshot {
    $cpu = Get-CimInstance -ClassName Win32_Processor | Select-Object -First 1
    $computer = Get-CimInstance -ClassName Win32_ComputerSystem
    $gpu = Get-CimInstance -ClassName Win32_VideoController |
        Sort-Object -Property AdapterRAM -Descending | Select-Object -First 1
    $systemDrive = Get-CimInstance -ClassName Win32_LogicalDisk -Filter "DeviceID='C:'"
    $external = @(Get-CimInstance -ClassName Win32_LogicalDisk -Filter 'DriveType=3' |
        Where-Object { $_.DeviceID -ne 'C:' })

    $ramGb = [int][math]::Round($computer.TotalPhysicalMemory / 1GB, 0)
    $adapterMb = 0
    if ($null -ne $gpu -and $null -ne $gpu.AdapterRAM) {
        $adapterMb = [int]([math]::Round([double]$gpu.AdapterRAM / 1MB, 0))
    }
    $vramMb = Get-GpuVramMb -AdapterRamMb $adapterMb -Name $(if ($gpu) { $gpu.Name } else { 'unknown' })

    return [pscustomobject]@{
        cpu_name = $(if ($cpu) { $cpu.Name.Trim() } else { 'unknown' })
        cpu_cores = $(if ($cpu) { [int]$cpu.NumberOfCores } else { 0 })
        cpu_threads = $(if ($cpu) { [int]$cpu.NumberOfLogicalProcessors } else { 0 })
        ram_gb = $ramGb
        gpu_name = $(if ($gpu) { $gpu.Name.Trim() } else { 'unknown' })
        vram_mb = $vramMb
        free_c_gb = [double][math]::Round($systemDrive.FreeSpace / 1GB, 1)
        c_total_gb = [double][math]::Round($systemDrive.Size / 1GB, 1)
        external_drives = @($external | ForEach-Object { $_.DeviceID })
    }
}

function Assert-DiskHeadroom {
    param($Hardware)
    if ($Hardware.free_c_gb -lt $MinimumFreeGb) {
        $message = "C: has only $($Hardware.free_c_gb) GB free; Vespera requires at least $MinimumFreeGb GB " +
            'for Windows pagefile, temp files and model caches. Free space (Disk Cleanup or Storage Sense) and re-run.'
        throw $message
    }
    Write-Ok "C: free space $($Hardware.free_c_gb) GB (buffer $MinimumFreeGb GB)"
    if ($Hardware.external_drives.Count -eq 0) {
        Write-Warn 'No secondary/fixed data drive detected. Cold storage and model archives stay on C:; the installer will not use an external HDD for active I/O.'
    }
    else {
        Write-Note ('Secondary drives available for cold storage: ' + ($Hardware.external_drives -join ', '))
    }
}

function Resolve-Tier {
    param($Hardware, [string]$Requested)
    if ($Requested -ne 'auto') {
        if ($Requested -eq 'tier_3_64gb_desktop' -and ($Hardware.ram_gb -lt 64 -or $Hardware.vram_mb -lt 12000)) {
            Write-Warn "Forcing $Requested on $($Hardware.ram_gb) GB RAM / $($Hardware.vram_mb) MB VRAM may fail to load its models."
        }
        if ($Requested -eq 'tier_2_32gb_8vram' -and $Hardware.ram_gb -lt 24) {
            Write-Warn "Forcing $Requested on $($Hardware.ram_gb) GB RAM leaves little room for the warm model pool."
        }
        return $Requested
    }
    if ($Hardware.ram_gb -ge 64 -and $Hardware.vram_mb -ge 16384) { return 'tier_3_64gb_desktop' }
    if ($Hardware.ram_gb -ge 32) { return 'tier_2_32gb_8vram' }
    if ($Hardware.ram_gb -ge 16 -and $Hardware.vram_mb -ge 6144) { return 'tier_1_16gb_8vram' }
    throw "Unsupported hardware: $($Hardware.ram_gb) GB RAM and $($Hardware.vram_mb) MB VRAM. Vespera needs at least 16 GB RAM and a 6 GB+ GPU (RTX 4060 class)."
}

function Assert-PythonRuntime {
    $python = Get-Command python -ErrorAction SilentlyContinue
    if ($null -eq $python) {
        throw 'Python 3.11+ not found on PATH. Install it with: winget install --id Python.Python.3.11 --exact'
    }
    $version = & $python.Source -c "import sys; print('%d.%d' % sys.version_info[:2])"
    if ($LASTEXITCODE -ne 0) {
        throw "Unable to query the Python runtime at $($python.Source)."
    }
    $parts = ([string]$version).Split('.')
    $major = [int]$parts[0]
    $minor = [int]$parts[1]
    if ($major -lt 3 -or ($major -eq 3 -and $minor -lt 11)) {
        throw "Python $version is too old; Vespera requires 3.11 or newer."
    }
    Write-Ok "Python $version at $($python.Source)"
    return $python.Source
}

function Initialize-Layout {
    param([string]$Root)
    $folders = @('core', 'overlay', 'watchdog', 'watchdog\tasks', 'config', 'installer', 'models', 'data', 'logs', 'runtime')
    foreach ($folder in $folders) {
        $path = Join-Path $Root $folder
        if (-not (Test-Path -LiteralPath $path)) {
            New-Item -ItemType Directory -Path $path -Force | Out-Null
        }
    }
    Write-Ok "Layout ready at $Root"
}

function Copy-Payload {
    param([string]$Source, [string]$Target)
    $sourceFull = [System.IO.Path]::GetFullPath($Source).TrimEnd('\')
    $targetFull = [System.IO.Path]::GetFullPath($Target).TrimEnd('\')
    if ($sourceFull -ieq $targetFull) {
        Write-Note 'Payload root equals install root; skipping copy.'
        return
    }
    $parts = @('core', 'overlay', 'watchdog', 'config', 'installer')
    $copied = 0
    foreach ($part in $parts) {
        $from = Join-Path $sourceFull $part
        if (-not (Test-Path -LiteralPath $from)) {
            Write-Note "Payload has no $part folder (skipped)."
            continue
        }
        $to = Join-Path $targetFull $part
        if (-not (Test-Path -LiteralPath $to)) {
            New-Item -ItemType Directory -Path $to -Force | Out-Null
        }
        Copy-Item -Path (Join-Path $from '*') -Destination $to -Recurse -Force
        $copied++
    }
    $modelsFrom = Join-Path $sourceFull 'models'
    if (Test-Path -LiteralPath $modelsFrom) {
        $modelFiles = @(Get-ChildItem -LiteralPath $modelsFrom -Recurse -File -ErrorAction SilentlyContinue)
        if ($modelFiles.Count -gt 0) {
            $modelsTo = Join-Path $targetFull 'models'
            Copy-Item -Path (Join-Path $modelsFrom '*') -Destination $modelsTo -Recurse -Force
            $copied++
        }
    }
    if ($copied -eq 0) {
        throw "No payload components found under $sourceFull. Build the payload with installer\build_setup.ps1 first."
    }
    Write-Ok "Payload copied from $sourceFull"
}

function Get-ModelsManifestPath {
    param([string]$Root)
    foreach ($candidate in @(
        (Join-Path $Root 'installer\models.json'),
        (Join-Path $Root 'models.json')
    )) {
        if (Test-Path -LiteralPath $candidate) { return $candidate }
    }
    return $null
}

function Get-MissingModels {
    param([string]$ManifestPath, [string]$ModelsRoot)
    if ($null -eq $ManifestPath) { return @('manifest-missing') }
    $manifest = Get-Content -LiteralPath $ManifestPath -Raw | ConvertFrom-Json
    $missing = New-Object System.Collections.Generic.List[string]
    foreach ($model in $manifest.models) {
        if (-not $model.required) { continue }
        $target = Join-Path $ModelsRoot ([string]$model.dest)
        if ($model.kind -eq 'file') {
            if (-not (Test-Path -LiteralPath $target -PathType Leaf)) { $missing.Add([string]$model.id) | Out-Null }
            continue
        }
        if (-not (Test-Path -LiteralPath $target -PathType Container)) {
            $missing.Add([string]$model.id) | Out-Null
            continue
        }
        $probe = Get-ChildItem -LiteralPath $target -Recurse -File -ErrorAction SilentlyContinue |
            Where-Object { $_.Length -gt 1MB } | Select-Object -First 1
        if ($null -eq $probe) { $missing.Add([string]$model.id) | Out-Null }
    }
    return @($missing)
}

function Install-Models {
    param([string]$ManifestPath, [string]$ModelsRoot)
    $fetch = Join-Path $InstallDir 'installer\fetch_models.ps1'
    if (-not (Test-Path -LiteralPath $fetch)) {
        $fetch = Join-Path $PSScriptRoot 'fetch_models.ps1'
    }
    if (-not (Test-Path -LiteralPath $fetch)) {
        throw "Model downloader not found. Expected $fetch"
    }
    $arguments = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $fetch, '-Manifest', $ManifestPath, '-Destination', $ModelsRoot)
    if ($AllowUnverified) { $arguments += '-AllowUnverified' }
    & powershell.exe @arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Model provisioning failed (exit $LASTEXITCODE). Re-run with -SkipModelDownload after staging models manually."
    }
}

function Write-InstallManifest {
    param(
        $Hardware, [string]$TierName, [string]$PythonPath, $MissingModels, [bool]$ModelsVerified
    )
    $manifest = [ordered]@{
        schema_version = 1
        product = 'Vespera'
        version = $(if (Test-Path -LiteralPath (Join-Path $InstallDir 'VERSION')) { (Get-Content -LiteralPath (Join-Path $InstallDir 'VERSION') -Raw).Trim() } else { '0.1.0' })
        installed_at = (Get-Date).ToString('o')
        tier = $TierName
        install_dir = $InstallDir
        python = $PythonPath
        hardware = [ordered]@{
            cpu = $Hardware.cpu_name
            cpu_cores = $Hardware.cpu_cores
            cpu_threads = $Hardware.cpu_threads
            ram_gb = $Hardware.ram_gb
            gpu = $Hardware.gpu_name
            vram_mb = $Hardware.vram_mb
            free_c_gb = $Hardware.free_c_gb
            external_drives = @($Hardware.external_drives)
        }
        components = [ordered]@{
            core = (Test-Path -LiteralPath (Join-Path $InstallDir 'core\VesperaCore.exe'))
            overlay = (Test-Path -LiteralPath (Join-Path $InstallDir 'overlay\VesperaOverlay.exe'))
            watchdog = (Test-Path -LiteralPath (Join-Path $InstallDir 'watchdog\VesperaWatchdog.exe'))
            config = (Test-Path -LiteralPath (Join-Path $InstallDir 'config'))
        }
        models = [ordered]@{
            verified = $ModelsVerified
            unpinned_allowed = [bool]$AllowUnverified
            skipped_download = [bool]$SkipModelDownload
            missing = @($MissingModels)
        }
        guard = [ordered]@{
            installed = (-not $SkipGuard)
            service = 'VesperaWatchdogService'
        }
    }
    $path = Join-Path $InstallDir 'install-manifest.json'
    $manifest | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $path -Encoding UTF8
    Write-Ok "Install manifest written to $path"
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
Assert-Administrator
$InstallDir = [System.IO.Path]::GetFullPath($InstallDir)

Write-Host ''
Write-Host 'Vespera bootstrapper' -ForegroundColor Magenta
Write-Host "Payload:  $PayloadRoot"
Write-Host "Install:  $InstallDir"

Write-Step 'Preflight'
Assert-Windows11
$hardware = Get-HardwareSnapshot
Assert-DiskHeadroom -Hardware $hardware
Write-Ok "$($hardware.cpu_name) ($($hardware.cpu_cores)C/$($hardware.cpu_threads)T), $($hardware.ram_gb) GB RAM"
Write-Ok "$($hardware.gpu_name), $($hardware.vram_mb) MB VRAM"
$pythonPath = Assert-PythonRuntime

$resolvedTier = Resolve-Tier -Hardware $hardware -Requested $Tier
Write-Ok "Hardware tier: $resolvedTier"

if (-not $Force) {
    Write-Host ''
    $answer = Read-Host "Install Vespera to $InstallDir for $resolvedTier? [y/N]"
    if ($answer -notmatch '^(y|yes)$') {
        Write-Host 'Installation cancelled.' -ForegroundColor Yellow
        exit 1
    }
}

Write-Step 'Layout'
Initialize-Layout -Root $InstallDir

Write-Step 'Payload'
Copy-Payload -Source $PayloadRoot -Target $InstallDir

Write-Step 'Models'
$manifestPath = Get-ModelsManifestPath -Root $InstallDir
if ($null -eq $manifestPath) {
    $manifestPath = Get-ModelsManifestPath -Root $PayloadRoot
}
$modelsRoot = Join-Path $InstallDir 'models'
$missing = @(Get-MissingModels -ManifestPath $manifestPath -ModelsRoot $modelsRoot)
$modelsVerified = $true
if ($SkipModelDownload) {
    Write-Warn 'Model download skipped (-SkipModelDownload).'
    $modelsVerified = $false
}
elseif ($null -eq $manifestPath) {
    Write-Warn 'No models.json found; skipping model provisioning.'
    $modelsVerified = $false
}
elseif ($missing.Count -gt 0) {
    Write-Note ("Missing models: " + ($missing -join ', '))
    Install-Models -ManifestPath $manifestPath -ModelsRoot $modelsRoot
    $modelsVerified = (-not $AllowUnverified)
    $missing = @(Get-MissingModels -ManifestPath $manifestPath -ModelsRoot $modelsRoot)
    if ($missing.Count -gt 0) {
        throw ("Models still missing after download: " + ($missing -join ', '))
    }
    Write-Ok 'All required models present.'
}
else {
    Write-Ok 'All required models already present.'
    $modelsVerified = $false
}

if (-not (Test-Path -LiteralPath (Join-Path $InstallDir 'config\hardware_profiles.json'))) {
    Write-Warn 'config\hardware_profiles.json is missing from the install tree.'
}

Write-Step 'Power policy'
$powerScript = Join-Path $InstallDir 'installer\power.ps1'
if (Test-Path -LiteralPath $powerScript) {
    try {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $powerScript -InstallDir $InstallDir
        if ($LASTEXITCODE -ne 0) { Write-Warn "power.ps1 exited $LASTEXITCODE" }
        else { Write-Ok 'Power and lid-close policy applied.' }
    }
    catch {
        Write-Warn "Power policy failed: $($_.Exception.Message)"
    }
}
else {
    Write-Warn "power.ps1 not found at $powerScript"
}

Write-Step 'Watchdog'
if ($SkipGuard) {
    Write-Warn 'Watchdog service installation skipped (-SkipGuard).'
}
else {
    $guardScript = Join-Path $InstallDir 'installer\install_guard.ps1'
    if (-not (Test-Path -LiteralPath $guardScript)) {
        $guardScript = Join-Path $InstallDir 'watchdog\install_guard.ps1'
    }
    if (-not (Test-Path -LiteralPath $guardScript)) {
        Write-Warn "install_guard.ps1 not found under $InstallDir"
    }
    else {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $guardScript -InstallDir $InstallDir
        if ($LASTEXITCODE -ne 0) { Write-Warn "install_guard.ps1 exited $LASTEXITCODE" }
        else { Write-Ok 'Watchdog service and scheduled tasks installed.' }
    }
}

Write-Step 'Manifest'
Write-InstallManifest -Hardware $hardware -TierName $resolvedTier -PythonPath $pythonPath -MissingModels $missing -ModelsVerified $modelsVerified

Write-Host ''
Write-Host 'Vespera is installed.' -ForegroundColor Green
Write-Host "  Core:     $(Join-Path $InstallDir 'core\VesperaCore.exe')"
Write-Host "  Overlay:  $(Join-Path $InstallDir 'overlay\VesperaOverlay.exe')"
Write-Host "  Watchdog: $(Join-Path $InstallDir 'watchdog\VesperaWatchdog.exe')"
Write-Host "  Data:     $(Join-Path $InstallDir 'data')"
Write-Host ''
Write-Host 'Vespera will start with Windows. Emergency stop: Ctrl+Alt+Shift+Backspace.' -ForegroundColor Cyan
if ($script:Warnings.Count -gt 0) {
    Write-Host ''
    Write-Host 'Warnings' -ForegroundColor Yellow
    foreach ($warning in $script:Warnings) { Write-Host ('  - ' + $warning) -ForegroundColor Yellow }
}
