"""Driver registry.

Linux is DeskDora's home platform and the only one verified on
hardware. The registry also carries Windows, macOS and Android
drivers behind the same interface; each one reports its own
hardware status honestly and raises CapabilityError when its
platform or tools are not present.

Auto-detection picks the host platform:

* Windows -> ``windows``
* macOS -> ``macos``
* Linux with a Wayland session -> ``linux-wayland``
* Linux otherwise (Xorg/X11) -> ``linux-x11``

Android is never auto-detected, because the host machine is not
the phone. Pick it explicitly with ``DESKDORA_DRIVER=android``
(or the server's ``driver`` config), which also overrides every
other choice by id. Driver modules are imported lazily so
importing the registry never pulls a platform backend in early.
"""
from __future__ import annotations

import os
import sys

from .base import (ACTION_REQUIREMENTS, CapabilityError, DesktopDriver,
                   DriverError)

__all__ = [
    "ACTION_REQUIREMENTS", "CapabilityError", "DesktopDriver",
    "DriverError", "available_drivers", "detect_driver_id", "get_driver",
]

_LOADERS = {
    "linux-x11": ("linux_x11", "LinuxX11Driver"),
    "linux-wayland": ("linux_wayland", "LinuxWaylandDriver"),
    "windows": ("windows", "WindowsDriver"),
    "macos": ("macos", "MacOSDriver"),
    "android": ("android", "AndroidDriver"),
}


def available_drivers():
    """id -> driver class, for every driver shipped in this build."""
    import importlib
    out = {}
    for driver_id, (module, cls_name) in _LOADERS.items():
        mod = importlib.import_module(f".{module}", __name__)
        out[driver_id] = getattr(mod, cls_name)
    return out


def detect_driver_id(platform_name=None):
    override = os.environ.get("DESKDORA_DRIVER", "").strip()
    if override:
        return override
    platform_name = platform_name or sys.platform
    if platform_name == "win32":
        return "windows"
    if platform_name == "darwin":
        return "macos"
    if (os.environ.get("XDG_SESSION_TYPE") == "wayland"
            or (os.environ.get("WAYLAND_DISPLAY")
                and not os.environ.get("DISPLAY"))):
        return "linux-wayland"
    return "linux-x11"


def get_driver(driver_id=None):
    """Instantiate a driver by id (default: auto-detect)."""
    import importlib
    driver_id = driver_id or detect_driver_id()
    if driver_id not in _LOADERS:
        raise DriverError(
            f"unknown driver {driver_id!r}; available: "
            f"{sorted(_LOADERS)}")
    module, cls_name = _LOADERS[driver_id]
    mod = importlib.import_module(f".{module}", __name__)
    return getattr(mod, cls_name)()
