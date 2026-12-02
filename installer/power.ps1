#Requires -Version 5.1
<#
.SYNOPSIS
    Applies the Vespera Windows 11 power policy.

.DESCRIPTION
    Configures AC power so the 1440p desktop session survives lid close and
    sleep is disabled while Vespera is running:
      * lid close action            -> Do nothing (AC, laptops only)
      * standby / hibernate idle    -> Never (AC)
      * USB selective suspend       -> Disabled (AC)
      * PCIe link state power mgmt  -> Off (AC)
      * wake timers                 -> Enabled (AC)

    Idempotent: values are read first and written only when they differ.
    Unsupported settings on desktops are reported as warnings, never fatal.
    Original values are recorded under <install>\data\power-originals.json so
    -Revert can restore them.

.PARAMETER InstallDir
    Vespera install root (defaults to this script's parent folder).

.PARAMETER Revert
    Restore the values captured by the last apply.

.PARAMETER DryRun
    Print current values and the planned changes without applying anything.
#>
[CmdletBinding()]
param(
    [string]$InstallDir = '',
    [switch]$Revert,
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

if ([string]::IsNullOrWhiteSpace($InstallDir)) {
    $InstallDir = Split-Path -Parent $PSScriptRoot
}
$InstallDir = [System.IO.Path]::GetFullPath($InstallDir)
$DataDir = Join-Path $InstallDir 'data'
$StatePath = Join-Path $DataDir 'power-originals.json'

$SUB_BUTTONS = '4f971e89-eebd-4455-a8de-9e59040e7347'
$LID_ACTION = '5ca83367-6e45-459f-a27b-476b1d01c936'
$SUB_SLEEP = '238c9fa8-0aad-41ed-83f4-97be242c8f20'
$STANDBY_IDLE = '29f6c1db-86da-48c5-9fdb-f2b67b1f44da'
$HIBERNATE_IDLE = '9d7815a6-7ee4-497e-8888-515a05f02364'
$RTC_WAKE = 'bd3b718a-0680-4d9d-8ab2-e1d2b4ac806d'
$SUB_PCIE = '501a4d13-42af-4429-9fd1-a8218c268e20'
$PCIE_ASPM = 'ee12f906-d277-404b-b6da-e5fa1a576df5'
$SUB_USB = '2a737441-1930-4402-8d77-b2bebba308a3'
$USB_SELECTIVE = '48e6b7a6-50f5-4782-a5d4-53bb8f07e226'

$script:Applied = New-Object System.Collections.Generic.List[string]
$script:Skipped = New-Object System.Collections.Generic.List[string]
$script:Warnings = New-Object System.Collections.Generic.List[string]

function Test-IsLaptop {
    try {
        $battery = Get-CimInstance -ClassName Win32_Battery -ErrorAction SilentlyContinue
        if ($null -ne $battery) { return $true }
        $enclosure = Get-CimInstance -ClassName Win32_SystemEnclosure -ErrorAction SilentlyContinue
        $portable = @(8, 9, 10, 14, 30, 31, 32)
        foreach ($item in $enclosure) {
            foreach ($code in $item.ChassisTypes) {
                if ($portable -contains [int]$code) { return $true }
            }
        }
    }
    catch {
        return $false
    }
    return $false
}

function Get-PowerSetting {
    param(
        [Parameter(Mandatory = $true)][string]$SubGroup,
        [Parameter(Mandatory = $true)][string]$Setting,
        [ValidateSet('AC', 'DC')][string]$Mode = 'AC'
    )
    $output = & powercfg.exe /query SCHEME_CURRENT $SubGroup $Setting 2>$null
    if ($LASTEXITCODE -ne 0) { return $null }
    $needle = "Current $Mode Power Setting Index:"
    foreach ($line in $output) {
        if ($line -match [regex]::Escape($needle)) {
            $hex = ($line -split ':')[-1].Trim()
            try { return [Convert]::ToInt32($hex, 16) } catch { return $null }
        }
    }
    return $null
}

function Set-PowerSetting {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][string]$SubGroup,
        [Parameter(Mandatory = $true)][string]$Setting,
        [Parameter(Mandatory = $true)][int]$Value,
        [switch]$AcOnly
    )
    $current = Get-PowerSetting -SubGroup $SubGroup -Setting $Setting -Mode 'AC'
    if ($null -eq $current) {
        $script:Skipped.Add("$Name (not supported on this hardware)") | Out-Null
        Write-Host ("  [skip] " + $Name + " (unsupported)") -ForegroundColor DarkGray
        return
    }
    if ($current -eq $Value) {
        $script:Skipped.Add("$Name (already $Value)") | Out-Null
        Write-Host ("  [same] " + $Name + " = " + $Value) -ForegroundColor DarkGray
        return
    }
    if ($DryRun) {
        Write-Host ("  [plan] " + $Name + ": " + $current + " -> " + $Value) -ForegroundColor Cyan
        return
    }
    try {
        & powercfg.exe /setacvalueindex SCHEME_CURRENT $SubGroup $Setting $Value | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "powercfg returned $LASTEXITCODE" }
        if (-not $AcOnly) {
            & powercfg.exe /setdcvalueindex SCHEME_CURRENT $SubGroup $Setting $Value | Out-Null
        }
        $script:Applied.Add("$Name -> $Value (was $current)") | Out-Null
        Write-Host ("  [set]  " + $Name + ": " + $current + " -> " + $Value) -ForegroundColor Green
    }
    catch {
        $script:Warnings.Add("$Name could not be applied: $($_.Exception.Message)") | Out-Null
        Write-Host ("  [warn] " + $Name + " failed: " + $_.Exception.Message) -ForegroundColor Yellow
    }
}

if ($Revert) {
    if (-not (Test-Path -LiteralPath $StatePath)) {
        Write-Host "No recorded power state at $StatePath; nothing to revert." -ForegroundColor Yellow
        exit 0
    }
    $state = Get-Content -LiteralPath $StatePath -Raw | ConvertFrom-Json
    Write-Host 'Reverting Vespera power policy' -ForegroundColor Cyan
    foreach ($item in $state.settings) {
        try {
            & powercfg.exe /setacvalueindex SCHEME_CURRENT $item.subgroup $item.setting ([int]$item.original) | Out-Null
            Write-Host ("  [revert] " + $item.name + " -> " + $item.original) -ForegroundColor Green
        }
        catch {
            Write-Host ("  [warn]   " + $item.name + " revert failed") -ForegroundColor Yellow
        }
    }
    & powercfg.exe /setactive SCHEME_CURRENT | Out-Null
    exit 0
}

$scheme = (& powercfg.exe /getactivescheme) -join ' '
Write-Host ''
Write-Host 'Vespera power policy' -ForegroundColor Cyan
Write-Host ("Active scheme: " + $scheme)
Write-Host ("Laptop detected: " + (Test-IsLaptop))
Write-Host ''

$isLaptop = Test-IsLaptop

if ($isLaptop) {
    Set-PowerSetting -Name 'Lid close (plugged in)' -SubGroup $SUB_BUTTONS -Setting $LID_ACTION -Value 0 -AcOnly
}
else {
    Write-Host '  [skip] Lid close (desktop chassis)' -ForegroundColor DarkGray
}

Set-PowerSetting -Name 'Sleep after (plugged in)' -SubGroup $SUB_SLEEP -Setting $STANDBY_IDLE -Value 0 -AcOnly
Set-PowerSetting -Name 'Hibernate after (plugged in)' -SubGroup $SUB_SLEEP -Setting $HIBERNATE_IDLE -Value 0 -AcOnly
Set-PowerSetting -Name 'Wake timers (plugged in)' -SubGroup $SUB_SLEEP -Setting $RTC_WAKE -Value 1 -AcOnly
Set-PowerSetting -Name 'USB selective suspend (plugged in)' -SubGroup $SUB_USB -Setting $USB_SELECTIVE -Value 0 -AcOnly
Set-PowerSetting -Name 'PCIe link state power management (plugged in)' -SubGroup $SUB_PCIE -Setting $PCIE_ASPM -Value 0 -AcOnly

if (-not $DryRun) {
    if (-not (Test-Path -LiteralPath $DataDir)) {
        New-Item -ItemType Directory -Path $DataDir -Force | Out-Null
    }
    if (-not (Test-Path -LiteralPath $StatePath)) {
        $originals = @()
        $map = @(
            @{ name = 'Lid close (plugged in)'; subgroup = $SUB_BUTTONS; setting = $LID_ACTION },
            @{ name = 'Sleep after (plugged in)'; subgroup = $SUB_SLEEP; setting = $STANDBY_IDLE },
            @{ name = 'Hibernate after (plugged in)'; subgroup = $SUB_SLEEP; setting = $HIBERNATE_IDLE },
            @{ name = 'Wake timers (plugged in)'; subgroup = $SUB_SLEEP; setting = $RTC_WAKE },
            @{ name = 'USB selective suspend (plugged in)'; subgroup = $SUB_USB; setting = $USB_SELECTIVE },
            @{ name = 'PCIe link state power management (plugged in)'; subgroup = $SUB_PCIE; setting = $PCIE_ASPM }
        )
        foreach ($entry in $map) {
            $value = Get-PowerSetting -SubGroup $entry.subgroup -Setting $entry.setting -Mode 'AC'
            if ($null -ne $value) {
                $originals += [pscustomobject]@{ name = $entry.name; subgroup = $entry.subgroup; setting = $entry.setting; original = $value }
            }
        }
        $record = [pscustomobject]@{
            captured_at = (Get-Date).ToString('o')
            scheme      = $scheme.Trim()
            settings    = $originals
        }
        $record | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $StatePath -Encoding UTF8
    }
    & powercfg.exe /setactive SCHEME_CURRENT | Out-Null
}

Write-Host ''
Write-Host ("Applied: " + $script:Applied.Count + "  Unchanged/unsupported: " + $script:Skipped.Count) -ForegroundColor Cyan
foreach ($line in $script:Warnings) { Write-Host ("  [warn] " + $line) -ForegroundColor Yellow }
Write-Host 'Power policy complete.' -ForegroundColor Green
