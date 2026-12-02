#Requires -Version 5.1
<#
.SYNOPSIS
    Downloads and verifies the Vespera model set.

.DESCRIPTION
    Reads installer\models.json and materialises every entry under the install
    root's models folder.

    Supported kinds:
      file         direct HTTPS download, SHA-256 verified when sha256 is set
      hf_snapshot  Hugging Face snapshot via huggingface-cli, pinned to the
                   entry's commit revision when one is set

    Integrity policy: each required entry must pin a sha256 digest or an
    immutable revision. If any digest/revision is null, the script refuses to
    run unless -AllowUnverified is passed, in which case the install record is
    marked unverified. Existing files are re-verified, never re-downloaded.

.PARAMETER Manifest
    Path to models.json (defaults to this script's folder).

.PARAMETER Destination
    Models directory (defaults to <install root>\models).

.PARAMETER AllowUnverified
    Proceed even though one or more entries have no pinned digest/revision.

.PARAMETER SkipHuggingFaceInstall
    Do not auto-install the huggingface_hub CLI when it is missing.

.PARAMETER DryRun
    Report planned actions only.
#>
[CmdletBinding()]
param(
    [string]$Manifest = '',
    [string]$Destination = '',
    [switch]$AllowUnverified,
    [switch]$SkipHuggingFaceInstall,
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$InstallerDir = $PSScriptRoot
$InstallDir = Split-Path -Parent $InstallerDir

if ([string]::IsNullOrWhiteSpace($Manifest)) {
    $Manifest = Join-Path $InstallerDir 'models.json'
}
if ([string]::IsNullOrWhiteSpace($Destination)) {
    $Destination = Join-Path $InstallDir 'models'
}
$Manifest = [System.IO.Path]::GetFullPath($Manifest)
$Destination = [System.IO.Path]::GetFullPath($Destination)

if (-not (Test-Path -LiteralPath $Manifest)) {
    throw "Model manifest not found: $Manifest"
}

$plan = Get-Content -LiteralPath $Manifest -Raw | ConvertFrom-Json
$records = New-Object System.Collections.Generic.List[object]
$failures = New-Object System.Collections.Generic.List[string]

Write-Host ''
Write-Host 'Vespera model provisioning' -ForegroundColor Cyan
Write-Host ("Manifest:    " + $Manifest)
Write-Host ("Destination: " + $Destination)
Write-Host ''

$unpinned = New-Object System.Collections.Generic.List[string]
foreach ($model in $plan.models) {
    $hasDigest = (-not [string]::IsNullOrWhiteSpace([string]$model.sha256))
    $hasRevision = (-not [string]::IsNullOrWhiteSpace([string]$model.revision))
    if ($model.required -and -not ($hasDigest -or $hasRevision)) {
        $unpinned.Add([string]$model.id) | Out-Null
    }
}

if ($unpinned.Count -gt 0 -and -not $AllowUnverified -and -not $DryRun) {
    $list = ($unpinned -join ', ')
    throw "Unpinned model entries: $list. Release engineering must set sha256 (kind=file) or revision (kind=hf_snapshot) in models.json before a verified install. Re-run with -AllowUnverified to install anyway."
}

function Get-HuggingFaceCli {
    $command = Get-Command huggingface-cli -ErrorAction SilentlyContinue
    if ($null -ne $command) { return $command.Source }
    $venvCli = Join-Path $InstallDir 'runtime\Scripts\huggingface-cli.exe'
    if (Test-Path -LiteralPath $venvCli) { return $venvCli }
    return $null
}

function Install-HuggingFaceCli {
    if ($SkipHuggingFaceInstall) { return $null }
    Write-Host '  [info] huggingface-cli not found; installing huggingface_hub for the current user.' -ForegroundColor Cyan
    $python = Get-Command python -ErrorAction SilentlyContinue
    if ($null -eq $python) { return $null }
    & $python.Source -m pip install --user --quiet huggingface_hub
    if ($LASTEXITCODE -ne 0) { return $null }
    $command = Get-Command huggingface-cli -ErrorAction SilentlyContinue
    if ($null -ne $command) { return $command.Source }
    return $null
}

function Test-EntryPresent {
    param($Model)
    $target = Join-Path $Destination ([string]$Model.dest)
    if ($Model.kind -eq 'file') {
        $file = Join-Path $Destination ([string]$Model.dest)
        return (Test-Path -LiteralPath $file -PathType Leaf)
    }
    if (-not (Test-Path -LiteralPath $target -PathType Container)) { return $false }
    $probe = Get-ChildItem -LiteralPath $target -Recurse -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Length -gt 1MB } | Select-Object -First 1
    return ($null -ne $probe)
}

function Get-Sha256 {
    param([string]$Path)
    return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToUpperInvariant()
}

function Save-RemoteFile {
    param([string]$Url, [string]$Target)
    $parent = Split-Path -Parent $Target
    if (-not (Test-Path -LiteralPath $parent)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    $partial = $Target + '.part'
    if (Test-Path -LiteralPath $partial) { Remove-Item -LiteralPath $partial -Force }
    Write-Host ("  [get]  " + $Url) -ForegroundColor Cyan
    Invoke-WebRequest -Uri $Url -OutFile $partial -UseBasicParsing -MaximumRedirection 5
    Move-Item -LiteralPath $partial -Destination $Target -Force
}

function Invoke-HuggingFaceSnapshot {
    param($Model, [string]$Cli)
    $target = Join-Path $Destination ([string]$Model.dest)
    if (-not (Test-Path -LiteralPath $target)) {
        New-Item -ItemType Directory -Path $target -Force | Out-Null
    }
    $cliArgs = @('download', [string]$Model.repo, '--local-dir', $target)
    if (-not [string]::IsNullOrWhiteSpace([string]$Model.revision)) {
        $cliArgs += @('--revision', [string]$Model.revision)
    }
    $includes = @($Model.include)
    if ($includes.Count -gt 0) {
        $cliArgs += '--include'
        foreach ($pattern in $includes) { $cliArgs += [string]$pattern }
    }
    Write-Host ("  [hf]   " + $Model.repo) -ForegroundColor Cyan
    & $Cli @cliArgs
    if ($LASTEXITCODE -ne 0) {
        throw "huggingface-cli failed for $($Model.repo) (exit $LASTEXITCODE)"
    }
}

if (-not (Test-Path -LiteralPath $Destination)) {
    if ($DryRun) {
        Write-Host ("  [plan] create " + $Destination)
    }
    else {
        New-Item -ItemType Directory -Path $Destination -Force | Out-Null
    }
}

foreach ($model in $plan.models) {
    $label = [string]$model.id
    try {
        $present = Test-EntryPresent -Model $model
        if ($present) {
            if ($model.kind -eq 'file' -and -not [string]::IsNullOrWhiteSpace([string]$model.sha256)) {
                $actual = Get-Sha256 -Path (Join-Path $Destination ([string]$model.dest))
                if ($actual -ne ([string]$model.sha256).ToUpperInvariant()) {
                    throw "digest mismatch for $label (expected $($model.sha256), got $actual). Delete the file and re-run."
                }
            }
            Write-Host ("  [have] " + $label) -ForegroundColor DarkGray
            $records.Add([pscustomobject]@{
                id = $label; role = $model.role; dest = $model.dest; status = 'present'
                verified = (-not [string]::IsNullOrWhiteSpace([string]$model.sha256) -or -not [string]::IsNullOrWhiteSpace([string]$model.revision))
            }) | Out-Null
            continue
        }

        if ($DryRun) {
            Write-Host ("  [plan] fetch " + $label + " (" + $model.kind + ")") -ForegroundColor Cyan
            $records.Add([pscustomobject]@{ id = $label; role = $model.role; dest = $model.dest; status = 'planned'; verified = $false }) | Out-Null
            continue
        }

        if ($model.kind -eq 'file') {
            if ([string]::IsNullOrWhiteSpace([string]$model.url)) {
                throw "$label has kind=file but no url pinned in models.json"
            }
            $target = Join-Path $Destination ([string]$model.dest)
            Save-RemoteFile -Url ([string]$model.url) -Target $target
            if (-not [string]::IsNullOrWhiteSpace([string]$model.sha256)) {
                $actual = Get-Sha256 -Path $target
                if ($actual -ne ([string]$model.sha256).ToUpperInvariant()) {
                    Remove-Item -LiteralPath $target -Force
                    throw "digest mismatch for $label (expected $($model.sha256), got $actual)"
                }
            }
            $records.Add([pscustomobject]@{
                id = $label; role = $model.role; dest = $model.dest; status = 'downloaded'
                verified = (-not [string]::IsNullOrWhiteSpace([string]$model.sha256))
            }) | Out-Null
            Write-Host ("  [ok]   " + $label) -ForegroundColor Green
        }
        elseif ($model.kind -eq 'hf_snapshot') {
            $cli = Get-HuggingFaceCli
            if ($null -eq $cli) { $cli = Install-HuggingFaceCli }
            if ($null -eq $cli) {
                throw "$label needs huggingface-cli. Install it with: python -m pip install huggingface_hub"
            }
            Invoke-HuggingFaceSnapshot -Model $model -Cli $cli
            $records.Add([pscustomobject]@{
                id = $label; role = $model.role; dest = $model.dest; status = 'downloaded'
                verified = (-not [string]::IsNullOrWhiteSpace([string]$model.revision))
            }) | Out-Null
            Write-Host ("  [ok]   " + $label) -ForegroundColor Green
        }
        else {
            throw "$label has unsupported kind '$($model.kind)'"
        }
    }
    catch {
        $failures.Add("$label: $($_.Exception.Message)") | Out-Null
        Write-Host ("  [fail] " + $label + ": " + $_.Exception.Message) -ForegroundColor Red
    }
}

if (-not $DryRun) {
    $record = [pscustomobject]@{
        schema_version = 1
        manifest = $Manifest
        generated_for = $plan.generated_for
        installed_at = (Get-Date).ToString('o')
        allow_unverified = [bool]$AllowUnverified
        unpinned_entries = @($unpinned)
        models = @($records)
    }
    $recordPath = Join-Path $Destination '.install-record.json'
    $record | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $recordPath -Encoding UTF8
    Write-Host ''
    Write-Host ("Record written: " + $recordPath) -ForegroundColor Cyan
}

Write-Host ''
if ($failures.Count -gt 0) {
    Write-Host 'Model provisioning failed:' -ForegroundColor Red
    foreach ($line in $failures) { Write-Host ("  - " + $line) -ForegroundColor Red }
    exit 1
}
Write-Host 'Model provisioning complete.' -ForegroundColor Green
