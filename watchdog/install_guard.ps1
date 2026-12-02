#Requires -Version 5.1
<#
.SYNOPSIS
    Installs and repairs the Vespera persistence layer.

.DESCRIPTION
    Idempotent, must be run elevated. Creates the LOCAL SYSTEM watchdog service
    with a 1 s restart-on-failure policy, registers the four Task Scheduler
    triggers (Startup, LogOn, Unlock, Power Resume), applies the Windows 11
    power policy and verifies the core heartbeat pipe.

    Safe to re-run: the service is stopped and recreated, tasks are overwritten
    with -Force, and power settings only change when they differ.

.PARAMETER InstallDir
    Vespera install root. Defaults to the parent of this script's folder.

.PARAMETER SkipTasks
    Do not register the four scheduled tasks.

.PARAMETER SkipPower
    Do not apply powercfg settings.

.PARAMETER SkipServiceStart
    Create the service but leave it stopped.
#>
[CmdletBinding()]
param(
    [string]$InstallDir = '',
    [switch]$SkipTasks,
    [switch]$SkipPower,
    [switch]$SkipServiceStart
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$ServiceName = 'VesperaWatchdogService'
$ServiceDisplayName = 'Vespera Watchdog (Core Heartbeat Guard)'
$ServiceDescription = 'Keeps Vespera alive. Watches the 500 ms core heartbeat and relaunches the core process if it stops responding.'
$PipeName = '\\.\pipe\VesperaCoreHeartbeat'

if ([string]::IsNullOrWhiteSpace($InstallDir)) {
    $InstallDir = Split-Path -Parent $PSScriptRoot
}
$InstallDir = [System.IO.Path]::GetFullPath($InstallDir)

$GuardExe = Join-Path $InstallDir 'watchdog\VesperaWatchdog.exe'
$TasksDir = Join-Path $InstallDir 'watchdog\tasks'
$PowerScript = Join-Path $InstallDir 'installer\power.ps1'

$script:Summary = New-Object System.Collections.Generic.List[string]
$script:Warnings = New-Object System.Collections.Generic.List[string]

function Assert-Administrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'install_guard.ps1 must run elevated. Right-click PowerShell and choose "Run as administrator".'
    }
}

function Add-Summary {
    param([string]$Message)
    $script:Summary.Add($Message) | Out-Null
    Write-Host ("  [ok]   " + $Message) -ForegroundColor Green
}

function Add-Warning {
    param([string]$Message)
    $script:Warnings.Add($Message) | Out-Null
    Write-Host ("  [warn] " + $Message) -ForegroundColor Yellow
}

function Wait-ServiceAbsent {
    param([string]$Name, [int]$Attempts = 20)
    for ($i = 0; $i -lt $Attempts; $i++) {
        & sc.exe query $Name *> $null
        if ($LASTEXITCODE -ne 0) { return $true }
        Start-Sleep -Milliseconds 500
    }
    return $false
}

function Install-WatchdogService {
    if (-not (Test-Path -LiteralPath $GuardExe)) {
        throw "Watchdog executable not found: $GuardExe. Run installer\build_setup.ps1 or copy the payload first."
    }

    & sc.exe query $ServiceName *> $null
    if ($LASTEXITCODE -eq 0) {
        Write-Host "  [info] Existing service found, stopping and replacing it." -ForegroundColor Cyan
        & sc.exe stop $ServiceName *> $null
        Start-Sleep -Milliseconds 700
        & sc.exe delete $ServiceName *> $null
        if (-not (Wait-ServiceAbsent -Name $ServiceName)) {
            throw "Could not remove existing service $ServiceName (still marked for deletion). Reboot and re-run."
        }
    }

    $binaryPath = '"' + $GuardExe + '" --service'
    $createArgs = @('create', $ServiceName, 'binPath=', $binaryPath, 'start=', 'auto', 'obj=', 'LocalSystem', 'DisplayName=', $ServiceDisplayName)
    $created = $false
    for ($attempt = 1; $attempt -le 6; $attempt++) {
        & sc.exe @createArgs | Out-Null
        if ($LASTEXITCODE -eq 0) { $created = $true; break }
        Start-Sleep -Seconds 1
    }
    if (-not $created) {
        throw "sc.exe create failed for $ServiceName after 6 attempts (last exit $LASTEXITCODE). The service may still be marked for deletion; reboot and re-run."
    }
    & sc.exe description $ServiceName $ServiceDescription | Out-Null
    & sc.exe failure $ServiceName reset= 86400 actions= restart/1000/restart/2000/restart/5000 | Out-Null
    & sc.exe config $ServiceName start= auto obj= LocalSystem | Out-Null
    Add-Summary "Service $ServiceName installed (LOCAL SYSTEM, Auto, restart on failure 1s/2s/5s)."

    if (-not $SkipServiceStart) {
        try {
            Start-Service -Name $ServiceName -ErrorAction Stop
            $service = Get-Service -Name $ServiceName
            Add-Summary "Service started (status: $($service.Status))."
        }
        catch {
            Add-Warning "Service created but failed to start: $($_.Exception.Message)"
        }
    }
}

function Install-ScheduledTasks {
    if (-not (Test-Path -LiteralPath $TasksDir)) {
        Add-Warning "Task definitions folder missing: $TasksDir"
        return
    }
    $map = @{
        'vespera_startup.xml' = 'VesperaStartup'
        'vespera_logon.xml'   = 'VesperaLogOn'
        'vespera_unlock.xml'  = 'VesperaUnlock'
        'vespera_resume.xml'  = 'VesperaResume'
    }
    foreach ($entry in $map.GetEnumerator()) {
        $xmlPath = Join-Path $TasksDir $entry.Key
        if (-not (Test-Path -LiteralPath $xmlPath)) {
            Add-Warning "Missing task definition: $($entry.Key)"
            continue
        }
        try {
            $xml = Get-Content -LiteralPath $xmlPath -Raw
            Register-ScheduledTask -TaskName $entry.Value -TaskPath '\Vespera\' -Xml $xml -Force -ErrorAction Stop | Out-Null
            Add-Summary "Scheduled task registered: \Vespera\$($entry.Value)"
        }
        catch {
            Add-Warning "Could not register $($entry.Key): $($_.Exception.Message)"
        }
    }
}

function Invoke-PowerPolicy {
    if ($SkipPower) {
        Add-Summary 'Power policy skipped (-SkipPower).'
        return
    }
    if (-not (Test-Path -LiteralPath $PowerScript)) {
        Add-Warning "Power script not found: $PowerScript"
        return
    }
    try {
        & $PowerScript -InstallDir $InstallDir
        Add-Summary 'Power and lid-close policy applied.'
    }
    catch {
        Add-Warning "Power policy failed: $($_.Exception.Message)"
    }
}

function Wait-Heartbeat {
    param([int]$TimeoutSeconds = 20)
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        if (Test-Path -LiteralPath $PipeName) { return $true }
        Start-Sleep -Milliseconds 500
    }
    return $false
}

Assert-Administrator
Write-Host ''
Write-Host 'Vespera persistence guard' -ForegroundColor Cyan
Write-Host ("Install root: " + $InstallDir)
Write-Host ''

Install-WatchdogService
if (-not $SkipTasks) { Install-ScheduledTasks }
Invoke-PowerPolicy

Write-Host ''
if (Wait-Heartbeat -TimeoutSeconds 15) {
    Add-Summary 'Core heartbeat pipe is live.'
}
else {
    Add-Warning 'Heartbeat pipe not detected yet. Start Vespera Core, then re-run this script or wait 30 seconds.'
}

Write-Host ''
Write-Host 'Summary' -ForegroundColor Cyan
foreach ($line in $script:Summary) { Write-Host ("  - " + $line) }
if ($script:Warnings.Count -gt 0) {
    Write-Host ''
    Write-Host 'Warnings' -ForegroundColor Yellow
    foreach ($line in $script:Warnings) { Write-Host ("  - " + $line) }
}
Write-Host ''
Write-Host 'Done. Re-running this script is safe.' -ForegroundColor Green
