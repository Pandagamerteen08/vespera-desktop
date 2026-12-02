# Vespera installer

Builds `Vespera_Setup.exe`, provisions the local model set, applies the Windows
11 power policy and installs the watchdog service plus four scheduled tasks.

## Payload contract

`build_setup.ps1` assembles this tree (paths are relative to `installer/`):

```
installer/payload/
  VERSION                       plain-text version stamp
  core/                         PyInstaller one-folder VesperaCore.exe
  overlay/                      Godot export: VesperaOverlay.exe + .pck
  watchdog/                     PyInstaller one-folder VesperaWatchdog.exe
  watchdog/tasks/*.xml          four Task Scheduler definitions
  watchdog/install_guard.ps1    fallback copy for repo-local runs
  config/                       hardware_profiles.json + runtime config
  installer/                    bootstrap.ps1, install_guard.ps1, power.ps1,
                                fetch_models.ps1, models.json
  models/                       optional pre-staged weights (never public)
```

At install time the files land at `C:\Vespera\` with the same names, so the
service binary is `C:\Vespera\watchdog\VesperaWatchdog.exe` and the core is
`C:\Vespera\core\VesperaCore.exe`.

## Build

Prerequisites on a Windows 11 build host:

| Tool | Install |
| --- | --- |
| Python 3.11+ | `winget install --id Python.Python.3.11 --exact` |
| PyInstaller | `python -m pip install pyinstaller` |
| Inno Setup 6 | `choco install innosetup -y` |
| Godot 4.3 + templates | `godot --headless --export-release` needs the Windows export template |
| huggingface Hub CLI | `python -m pip install huggingface_hub` (install-time model fetch) |

```powershell
# 1. Export the transparent overlay from the Godot host project
godot --headless --path avatar_3d/host --export-release "Windows Desktop" build/VesperaOverlay.exe

# 2. Build the installer (runs tests, freezes binaries, compiles Inno Setup)
pwsh -File installer/build_setup.ps1 -Version 0.1.0
```

Outputs:

* `installer/output/Vespera_Setup.exe`
* `installer/output/SHA256SUMS.txt`

`-AllowMissingOverlay` produces a core-only build for smoke tests. `-IncludeModels`
embeds a local `models/` folder and must never be used for a public release.

## Model integrity gate

`models.json` deliberately contains **no invented digests**. Every required
entry must pin either a SHA-256 digest (`kind: file`) or an immutable Hugging
Face commit revision (`kind: hf_snapshot`). `bootstrap.ps1` (through
`fetch_models.ps1`) refuses to install unpinned models unless
`-AllowUnverified` is passed, and records the result in
`C:\Vespera\models\.install-record.json` and `C:\Vespera\install-manifest.json`.

Release engineering fills `revision`/`sha256` before publishing a signed build.

The generated `Vespera.iss` currently passes `-AllowUnverified` on its `[Run]`
line so that a fresh checkout installs end-to-end while the manifest is still
unpinned. **Before a public release, pin every required entry and remove that
switch**; the setup then fails closed instead of installing unverified weights.

## Runtime flow

1. `Vespera_Setup.exe` checks Windows build 22000 and 25 GB free on `C:`.
2. Files copy to `C:\Vespera\`.
3. `bootstrap.ps1` re-runs preflight, picks the hardware tier, fetches and
   verifies models, applies `power.ps1`, then calls `install_guard.ps1`.
4. `install_guard.ps1` creates `VesperaWatchdogService` (LOCAL SYSTEM, Automatic,
   restart on failure at 1 s / 2 s / 5 s) and registers
   `\Vespera\VesperaStartup`, `VesperaLogOn`, `VesperaUnlock`, `VesperaResume`.
5. The service watches the 500 ms `\\.\pipe\VesperaCoreHeartbeat` heartbeat and
   relaunches the core with exponential backoff.

Uninstall stops and deletes the service, removes the tasks, restores the
recorded power settings and drops the files.

## Local development without the installer

Running bootstrap against the repository root copies *source* folders into
`C:\Vespera`, so it is only useful for validating the preflight, layout, power
and manifest logic. A runnable install needs the PyInstaller payload:

```powershell
pwsh -File installer/build_setup.ps1 -Version 0.1.0 -AllowMissingOverlay
powershell -ExecutionPolicy Bypass -File installer/bootstrap.ps1 `
    -PayloadRoot installer/payload -InstallDir C:\Vespera -SkipModelDownload -SkipGuard -Force
```

`-SkipGuard` skips the service and scheduled tasks so development runs do not
change system persistence.

## What cannot be verified on Linux

Inno Setup compilation, PyInstaller Windows binaries, service creation,
`powercfg`, Task Scheduler registration and Godot's Windows export all require
Windows. Only the Python-level policy helpers and XML builders are covered by
cross-platform tests (`tests/test_watchdog.py`); the scripts must be executed on
Windows 11 before a release.
