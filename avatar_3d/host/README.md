# Vespera avatar host (Godot 4.3)

A minimal, transparent, always-on-top window that renders Vespera and speaks a
small JSON protocol with the Python core over loopback (`ws://127.0.0.1:8788`).

Python owns behaviour (expressions, wardrobe, visemes, FPS policy, permissions).
This host owns pixels and window flags only.

## Run it

```powershell
# 1. Start the core with the overlay enabled (prints the ws:// URL)
python -m core.orchestrator --overlay

# 2. Run the host (Godot on PATH, or open the project in the editor)
godot --path avatar_3d/host -- --ws-url=ws://127.0.0.1:8788
```

Without a VRM model the host builds a neutral capsule-and-sphere placeholder so
the window, protocol and click regions can be exercised before any art exists.

## Load a VRM / FBX model

* **VRM 0.x / 1.0** needs the [godot-vrm](https://github.com/V-Sekai/godot-vrm)
  addon enabled in `project.godot`. Export it as a `PackedScene` (`.res`/`.scn`)
  and point `avatar_3d.model_path` at it; the raw `.vrm` path only works with the
  addon's loader registered.
* **FBX** imports natively, but its blendshape names must be remapped to the 52
  ARKit names listed in `avatar_3d/expressions.py`, otherwise only the placeholder
  fallback shapes animate.

## Protocol (version 1)

Core → host:

| type | payload |
| --- | --- |
| `overlay.configure` | `settings: {fps, resolution, monitor, always_on_top, click_through, scale, adaptive}` |
| `overlay.menu` | `menu: {sections: [...]}` — the full right-click menu |
| `overlay.quit` | `reason` |
| `avatar.frame` | `frame: {blendshapes, gaze, blush, aura, tears, preset, speaking}` |
| `avatar.viseme` | `viseme`, `amplitude`, `t` |
| `avatar.hitmask` | `width`, `height`, `encoding`, `data` (base64 alpha), `hotspots` |

Host → core:

| type | payload |
| --- | --- |
| `host.hello` | `fps_cap`, `screen` |
| `menu.open` | — |
| `menu.select` | `item` (menu item id from `overlay.menu`), optional `value` for sliders/choices |

## Known Windows caveats

* **Per-pixel click-through.** Transparent-window input on Windows cannot be
  solved inside Godot alone. The host narrows the interactive region with
  `DisplayServer.window_set_mouse_passthrough` using the hotspot bounding box;
  the exact alpha mask is authoritative in Python (`avatar_3d/hit_test.py`) and
  should be pushed down to a small native `WM_NCHITTEST` shim for true
  pixel-accurate petting hit-testing. That shim is not implemented yet.
* **120 FPS** needs the monitor refresh rate and VSync configuration to allow
  it; the core requests the cap, the driver may still clamp.
* **DPI scaling** is not compensated for yet; run the monitor at 100% scaling
  or send the overlay physical-pixel coordinates.
* Rendering uses the GL Compatibility backend on purpose: it is the most
  predictable choice for a layered window on hybrid Intel/NVIDIA laptops.

## Status

The project files are scaffolding: they have **not** been opened in a Godot
editor or exported in this environment (Linux, no Godot binary). The export
preset name `Windows Desktop` and output `build/VesperaOverlay.exe` are consumed
by `.github/workflows/release.yml` and `installer/build_setup.ps1`.
