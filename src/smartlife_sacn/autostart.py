"""Windows per-user login autostart via HKCU Run registry key (no admin required)."""

from __future__ import annotations

import sys
from typing import Any

RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_VALUE_NAME = "SmartLifeSACN"


def is_supported() -> bool:
    return sys.platform == "win32"


def launch_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    return f'"{sys.executable}" -m smartlife_sacn'


def get_autostart() -> dict[str, Any]:
    if not is_supported():
        return {"supported": False, "enabled": False}
    try:
        import winreg  # type: ignore

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_READ) as key:
            value, _ = winreg.QueryValueEx(key, APP_VALUE_NAME)
            return {"supported": True, "enabled": bool(value), "command": str(value)}
    except FileNotFoundError:
        return {"supported": True, "enabled": False}
    except OSError as exc:
        return {"supported": True, "enabled": False, "error": str(exc)}


def set_autostart(enabled: bool) -> dict[str, Any]:
    if not is_supported():
        return {"supported": False, "enabled": False}
    import winreg  # type: ignore

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            cmd = launch_command()
            winreg.SetValueEx(key, APP_VALUE_NAME, 0, winreg.REG_SZ, cmd)
            return {"supported": True, "enabled": True, "command": cmd}
        try:
            winreg.DeleteValue(key, APP_VALUE_NAME)
        except FileNotFoundError:
            pass
        return {"supported": True, "enabled": False}
