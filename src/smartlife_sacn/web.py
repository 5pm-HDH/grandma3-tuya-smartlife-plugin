"""Built-in local HTTP server for the Web UI and JSON REST API."""

from __future__ import annotations

import json
import logging
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from . import __version__
from . import autostart
from .config import parse_bool
from .dmx import FIXTURE_MODES, FixtureState
from .tuya_worker import BridgeEngine

log = logging.getLogger(__name__)


def _static_dir() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidate = Path(sys._MEIPASS) / "smartlife_sacn" / "static"  # type: ignore[attr-defined]
        if candidate.exists():
            return candidate
    return Path(__file__).resolve().parent / "static"


def _mask_device(device: dict[str, Any]) -> dict[str, Any]:
    masked = dict(device)
    key = str(masked.pop("key", "") or "")
    masked["has_key"] = bool(key)
    masked["key_preview"] = (key[:3] + "..." + key[-3:]) if len(key) >= 8 else ("***" if key else "")
    return masked


class BridgeWebServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], engine: BridgeEngine) -> None:
        super().__init__(server_address, BridgeWebHandler)
        self.engine = engine
        self.index_html = (_static_dir() / "index.html").read_bytes()


class BridgeWebHandler(BaseHTTPRequestHandler):
    server: BridgeWebServer

    def log_message(self, format: str, *args: Any) -> None:
        log.debug("HTTP %s - " + format, self.address_string(), *args)

    def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def _read_json_body(self) -> Any:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        if length > 5 * 1024 * 1024:
            raise ValueError("Request payload too large (limit 5 MB)")
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._send_bytes(200, self.server.index_html, "text/html; charset=utf-8")
            return
        if path == "/api/health":
            self._send_json(200, {"ok": True, "version": __version__})
            return
        if path == "/api/status":
            status = self.server.engine.get_status()
            status["version"] = __version__
            status["fixture_modes"] = FIXTURE_MODES
            status["autostart"] = autostart.get_autostart()
            status["devices"] = [_mask_device(d) for d in status["devices"]]
            self._send_json(200, {"ok": True, **status})
            return
        self._send_json(404, {"ok": False, "error": "Not found"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            body = self._read_json_body()
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": f"Invalid JSON: {exc}"})
            return

        try:
            if path == "/api/import":
                payload = body.get("data", body) if isinstance(body, dict) and "data" in body else body
                result = self.server.engine.import_tinytuya_json(payload)
                result["devices"] = [_mask_device(d) for d in result["devices"]]
                self._send_json(200, {"ok": True, **result})
                return

            if path == "/api/devices":
                if not isinstance(body, dict):
                    raise ValueError("Expected JSON object")
                # Preserve existing local key if editing an existing device without changing the key.
                dev_id = str(body.get("id") or "").strip()
                if dev_id and not str(body.get("key") or "").strip():
                    existing = next(
                        (d for d in self.server.engine.get_config()["devices"] if d["id"] == dev_id),
                        None,
                    )
                    if existing:
                        body = dict(body)
                        body["key"] = existing["key"]
                device = self.server.engine.upsert_device(body)
                self._send_json(200, {"ok": True, "device": _mask_device(device)})
                return

            if path.startswith("/api/devices/") and path.endswith("/test"):
                device_id = unquote(path[len("/api/devices/") : -len("/test")])
                if not isinstance(body, dict):
                    raise ValueError("Expected JSON object")
                action = str(body.get("action") or "rgb").lower()
                if action == "off":
                    state = FixtureState(power=False)
                elif action == "on":
                    state = FixtureState(power=True, mode="colour", r=255, g=255, b=255)
                elif action == "white":
                    brightness = max(1, min(100, int(body.get("brightness", 100))))
                    temp = max(0, min(100, int(body.get("temp", 50))))
                    state = FixtureState(power=True, mode="white", white_brightness=brightness, white_temp=temp)
                else:
                    r = max(0, min(255, int(body.get("r", 255))))
                    g = max(0, min(255, int(body.get("g", 255))))
                    b = max(0, min(255, int(body.get("b", 255))))
                    state = FixtureState(power=True, mode="colour", r=r, g=g, b=b)
                result = self.server.engine.test_device(device_id, state)
                self._send_json(200, {"ok": True, **result})
                return

            if path == "/api/patches":
                if not isinstance(body, dict):
                    raise ValueError("Expected JSON object")
                patch = self.server.engine.upsert_patch(body)
                self._send_json(200, {"ok": True, "patch": patch})
                return

            if path == "/api/patches/auto":
                if not isinstance(body, dict):
                    body = {}
                universe = int(body.get("universe", 1))
                mode = str(body.get("mode", "auto"))
                created = self.server.engine.auto_patch_all(universe=universe, mode=mode)
                self._send_json(200, {"ok": True, "created": created, "count": len(created)})
                return

            if path == "/api/settings":
                if not isinstance(body, dict):
                    raise ValueError("Expected JSON object")
                settings = self.server.engine.update_settings(body)
                self._send_json(200, {"ok": True, "settings": settings})
                return

            if path == "/api/autostart":
                if not isinstance(body, dict):
                    raise ValueError("Expected JSON object")
                enabled = parse_bool(body.get("enabled", False), "enabled")
                result = autostart.set_autostart(enabled)
                self._send_json(200, {"ok": True, "autostart": result})
                return

            self._send_json(404, {"ok": False, "error": "Not found"})
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
        except Exception as exc:
            log.exception("Unhandled error handling POST %s", path)
            self._send_json(500, {"ok": False, "error": str(exc)})

    def do_DELETE(self) -> None:
        path = urlparse(self.path).path
        try:
            if path.startswith("/api/devices/"):
                device_id = unquote(path[len("/api/devices/") :])
                self.server.engine.delete_device(device_id)
                self._send_json(200, {"ok": True})
                return
            if path.startswith("/api/patches/"):
                patch_id = unquote(path[len("/api/patches/") :])
                self.server.engine.delete_patch(patch_id)
                self._send_json(200, {"ok": True})
                return
            self._send_json(404, {"ok": False, "error": "Not found"})
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
        except Exception as exc:
            log.exception("Unhandled error handling DELETE %s", path)
            self._send_json(500, {"ok": False, "error": str(exc)})


class WebController:
    """Lifecycle wrapper running BridgeWebServer on a background daemon thread."""

    def __init__(self, engine: BridgeEngine, host: str, port: int) -> None:
        self.engine = engine
        self.host = host
        self.port = port
        self._server: BridgeWebServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        display_host = "127.0.0.1" if self.host in ("0.0.0.0", "") else self.host
        return f"http://{display_host}:{self.port}"

    def start(self) -> None:
        self._server = BridgeWebServer((self.host, self.port), self.engine)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.25},
            daemon=True,
            name="smartlife-web-server",
        )
        self._thread.start()
        log.info("Web UI listening at %s", self.url)

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
            self._thread = None
