"""Cross-platform OS perception, actuation, safety detectors, and Overlay HUD."""

from __future__ import annotations

import sys
from typing import Any

from skygravity.core.contracts import OSDriver
from .browser import CDPBrowserDriver, find_chromium_executable
from .cdp_bridge import CDPBrowserBridge, CDPNodeHandle
from .linux_omarchy import LinuxOmarchyDriver
from .macos import MacOSDriver
from .mock import DoubleEscDetector, MockOSDriver, PhysicalTakeoverDetector
from .overlay import OverlayAnnotation, OverlayHUD, detect_overlay_backend
from .proxy import LocalAuthProxyForwarder, ProxyConfig, resolve_proxy_config
from .windows import WindowsDriver


def create_os_driver(platform: str | None = None, **kwargs: Any) -> OSDriver:
    """Instantiate an OSDriver for `platform` ('mock', 'browser', 'macos', 'windows', 'linux', or auto-detect)."""
    selected = (platform or "auto").strip().lower()
    if selected == "auto":
        if sys.platform == "darwin":
            selected = "macos"
        elif sys.platform == "win32":
            selected = "windows"
        elif sys.platform.startswith("linux"):
            selected = "linux"
        else:
            selected = "mock"

    if selected == "mock":
        return MockOSDriver(**kwargs)
    if selected in {"browser", "cdp", "headless", "chrome", "chromium"}:
        return CDPBrowserDriver(**kwargs)
    if selected in {"macos", "darwin"}:
        return MacOSDriver(**kwargs)
    if selected in {"windows", "win32"}:
        return WindowsDriver(**kwargs)
    if selected in {"linux", "omarchy", "hyprland", "wayland", "x11"}:
        return LinuxOmarchyDriver(**kwargs)
    raise ValueError(f"Unsupported OS driver platform: {platform!r}")


__all__ = [
    "CDPBrowserBridge",
    "CDPBrowserDriver",
    "CDPNodeHandle",
    "DoubleEscDetector",
    "LinuxOmarchyDriver",
    "LocalAuthProxyForwarder",
    "MacOSDriver",
    "MockOSDriver",
    "OverlayAnnotation",
    "OverlayHUD",
    "ProxyConfig",
    "detect_overlay_backend",
    "find_chromium_executable",
    "PhysicalTakeoverDetector",
    "WindowsDriver",
    "create_os_driver",
    "resolve_proxy_config",
]
