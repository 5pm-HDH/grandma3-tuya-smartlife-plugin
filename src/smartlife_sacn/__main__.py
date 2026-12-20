"""Entry point for SmartLife sACN Bridge."""

from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import threading
import urllib.request
import webbrowser
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import __version__
from .config import default_config_path, load_config
from .tray import run_with_tray
from .tuya_worker import BridgeEngine
from .web import WebController

log = logging.getLogger("smartlife_sacn")


def _configure_logging(log_path: Path, verbose: bool = False) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    level = logging.DEBUG if verbose else logging.INFO
    handlers: list[logging.Handler] = [
        RotatingFileHandler(log_path, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
    ]
    if sys.stderr is not None and not getattr(sys, "frozen", False):
        handlers.append(logging.StreamHandler(sys.stderr))
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        handlers=handlers,
    )


def _existing_instance_running(url: str) -> bool:
    try:
        with urllib.request.urlopen(f"{url}/api/health", timeout=0.35) as resp:
            if resp.status == 200:
                payload = json.loads(resp.read().decode("utf-8"))
                return bool(payload.get("ok"))
    except Exception:
        return False
    return False


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="smartlife-sacn",
        description="Standalone sACN (E1.31) to SmartLife/Tuya RGB bridge for grandMA3",
    )
    parser.add_argument("--config", type=Path, default=None, help="Path to config.json")
    parser.add_argument("--web-host", default=None, help="Override Web UI bind host (default: 127.0.0.1)")
    parser.add_argument("--web-port", type=int, default=None, help="Override Web UI port (default: 8080)")
    parser.add_argument("--no-tray", action="store_true", help="Run headless without a system tray icon")
    parser.add_argument("--open", action="store_true", help="Open the Web UI in your browser on startup")
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    config_path = (args.config or default_config_path()).expanduser()
    log_path = config_path.with_name("smartlife_sacn.log")
    _configure_logging(log_path, verbose=args.verbose)

    cfg = load_config(config_path)
    web_host = args.web_host or cfg["settings"]["web_host"]
    web_port = args.web_port or int(cfg["settings"]["web_port"])
    display_host = "127.0.0.1" if web_host in ("0.0.0.0", "") else web_host
    web_url = f"http://{display_host}:{web_port}"

    # Single-instance convenience: if already running, just open the Web UI and exit cleanly.
    if _existing_instance_running(web_url):
        log.info("SmartLife sACN Bridge is already running at %s; opening browser", web_url)
        webbrowser.open(web_url)
        return 0

    engine = BridgeEngine(config_path)
    web = WebController(engine, web_host, web_port)

    shutdown_once = threading.Event()

    def shutdown() -> None:
        if shutdown_once.is_set():
            return
        shutdown_once.set()
        log.info("Shutting down SmartLife sACN Bridge")
        web.stop()
        engine.stop()

    engine.start()
    try:
        web.start()
    except OSError as exc:
        log.error("Failed to start Web UI on %s:%s: %s", web_host, web_port, exc)
        engine.stop()
        return 1

    # Auto-open browser on first run (no devices yet) or when explicitly requested.
    first_run = len(cfg.get("devices") or []) == 0
    should_open = bool(args.open or first_run)

    if not args.no_tray:
        started_tray = run_with_tray(engine, web, on_quit=shutdown, open_browser_on_start=should_open)
        if started_tray:
            shutdown()
            return 0

    # Headless mode
    if should_open:
        webbrowser.open(web.url)

    stop_event = threading.Event()

    def handle_signal(_signum, _frame) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, handle_signal)

    log.info("Running in headless mode. Web UI: %s (Press Ctrl+C to quit)", web.url)
    try:
        while not stop_event.is_set():
            stop_event.wait(timeout=0.5)
    finally:
        shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
