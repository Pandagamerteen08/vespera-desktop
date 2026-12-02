"""Vespera core — typed event bus, interrupt engine, VRAM scheduler and state machines.

The core is intentionally dependency-free (standard library only) so it can be
exercised on any machine, including CI runners without a GPU. Subsystems
(``brain``, ``voice``, ``vision_desktop``, ``avatar_3d``, ``watchdog``) depend on
``core``; ``core`` never imports them at module import time.
"""

from __future__ import annotations

__version__ = "0.2.0"

__all__ = ["__version__"]
