"""System tray integration using pystray + Pillow, with graceful headless fallback."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path
from typing import Callable

from . import autostart
from .tuya_worker import BridgeEngine
from .web import WebController

log = logging.getLogger(__name__)


def _create_tray_image(ok: bool = True):
    from PIL import Image, ImageDraw  # type: ignore

    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Dark rounded badge with RGB triad dots + live status indicator
    draw.rounded_rectangle((4, 4, 60, 60), radius=14, fill=(23, 26, 35, 255), outline=(60, 68, 90, 255), width=2)
    draw.ellipse((14, 15, 28, 29), fill=(239, 68, 68, 255))
    draw.ellipse((25, 31, 39, 45), fill=(34, 197, 94, 255))
    draw.ellipse((36, 15, 50, 29), fill=(59, 130, 246, 255))
    dot_color = (34, 197, 94, 255) if ok else (239, 68, 68, 255)
    draw.ellipse((44, 44, 58, 58), fill=dot_color, outline=(15, 17, 23, 255), width=2)
    return img


def _open_folder(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        os.startfile(str(path))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def run_with_tray(
    engine: BridgeEngine,
    web: WebController,
    *,
    on_quit: Callable[[], None],
    open_browser_on_start: bool = False,
) -> bool:
    """Run the system tray loop on the main thread. Returns False if tray is unavailable."""
    try:
        import pystray  # type: ignore
    except Exception as exc:
        log.warning("System tray unavailable (%s); falling back to headless mode", exc)
        return False

    def open_ui(_icon=None, _item=None) -> None:
        webbrowser.open(web.url)

    def open_cfg(_icon=None, _item=None) -> None:
        _open_folder(engine.config_path.parent)

    def toggle_autostart(icon, _item) -> None:
        current = autostart.get_autostart().get("enabled", False)
        try:
            autostart.set_autostart(not current)
        except Exception:
            log.exception("Failed to toggle Windows autostart")
        icon.update_menu()

    def status_label(_item) -> str:
        st = engine.sacn.status()
        if st["listening"]:
            return f"sACN: {st['host']}:{st['port']} ({st['packets_per_sec']} pkt/s)"
        return f"sACN Error: {st.get('last_error') or 'stopped'}"

    def quit_app(icon, _item=None) -> None:
        on_quit()
        icon.stop()

    menu_items = [
        pystray.MenuItem(f"Open Web UI ({web.url})", open_ui, default=True),
        pystray.MenuItem(status_label, None, enabled=False),
        pystray.Menu.SEPARATOR,
    ]
    if autostart.is_supported():
        menu_items.append(
            pystray.MenuItem(
                "Start with Windows",
                toggle_autostart,
                checked=lambda _item: bool(autostart.get_autostart().get("enabled")),
            )
        )
    menu_items.extend(
        [
            pystray.MenuItem("Open Config Folder", open_cfg),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", quit_app),
        ]
    )

    icon = pystray.Icon(
        "SmartLifeSACN",
        _create_tray_image(ok=True),
        "SmartLife sACN Bridge",
        menu=pystray.Menu(*menu_items),
    )

    def setup(tray_icon) -> None:
        tray_icon.visible = True
        if open_browser_on_start:
            threading.Timer(0.3, lambda: webbrowser.open(web.url)).start()

    icon.run(setup=setup)
    return True
