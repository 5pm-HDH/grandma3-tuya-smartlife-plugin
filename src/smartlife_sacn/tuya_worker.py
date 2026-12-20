"""Per-device persistent Tuya worker threads and central BridgeEngine."""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .config import (
    extract_tinytuya_devices,
    load_config,
    merge_devices,
    next_free_address,
    normalize_device,
    normalize_patch,
    save_config,
    validate_patch_conflicts,
)
from .dmx import FixtureState, extract_channels, render_fixture_state
from .sacn import SacnReceiver

log = logging.getLogger(__name__)

VERSION_FALLBACK_ORDER = ("3.4", "3.3", "3.5", "3.1")
HEARTBEAT_INTERVAL_SECONDS = 9.0
SOCKET_TIMEOUT_SECONDS = 2.0


def _is_tuya_error(result: Any) -> bool:
    return isinstance(result, dict) and ("Error" in result or "Err" in result)


def default_bulb_factory(device: dict[str, Any], version: str):
    """Create a persistent TinyTuya BulbDevice instance."""
    import tinytuya  # type: ignore

    bulb = tinytuya.BulbDevice(device["id"], device["ip"], device["key"])
    bulb.set_version(float(version))
    bulb.set_socketPersistent(True)
    bulb.set_socketNODELAY(True)
    bulb.set_socketTimeout(SOCKET_TIMEOUT_SECONDS)
    bulb.set_socketRetryLimit(1)
    bulb.set_socketRetryDelay(0)
    return bulb


class DeviceWorker:
    """Dedicated background worker managing one persistent Tuya TCP connection.

    Features:
    - Latest-state-wins coalescing (never builds up a stale fade queue)
    - Per-device rate limiting while guaranteeing the final settled state is sent
    - Automatic reconnect with capped exponential backoff
    - Periodic keep-alive heartbeat when idle so Tuya v3.4 sessions stay warm
    """

    def __init__(
        self,
        device: dict[str, Any],
        *,
        min_interval_fn: Callable[[], float],
        bulb_factory: Callable[[dict[str, Any], str], Any] = default_bulb_factory,
    ) -> None:
        self._lock = threading.Lock()
        self._wakeup = threading.Event()
        self._stop_event = threading.Event()

        self._device = dict(device)
        self._min_interval_fn = min_interval_fn
        self._bulb_factory = bulb_factory

        self._bulb: Any = None
        self._active_version: str = str(device.get("version") or "3.4")

        self._target_state: FixtureState | None = None
        self._last_sent_state: FixtureState | None = None
        self._next_send_at: float = 0.0
        self._force_send: bool = False

        self._status: str = "idle"  # idle | connecting | connected | reconnecting | offline_no_ip
        self._last_error: str | None = None
        self._last_sent_at: float | None = None
        self._last_io_mono: float = 0.0
        self._backoff_seconds: float = 1.0
        self._next_reconnect_at: float = 0.0
        self._updates_sent: int = 0

        self._thread = threading.Thread(
            target=self._run_loop,
            daemon=True,
            name=f"tuya-worker-{device['id'][:8]}",
        )
        self._thread.start()

    def update_device_config(self, device: dict[str, Any]) -> None:
        reconnect_needed = False
        with self._lock:
            for field in ("ip", "key", "version"):
                if device.get(field) != self._device.get(field):
                    reconnect_needed = True
            self._device = dict(device)
            if reconnect_needed:
                self._active_version = str(device.get("version") or "3.4")
                self._next_reconnect_at = 0.0
                self._backoff_seconds = 1.0
                self._last_sent_state = None
                self._close_bulb_locked()
        self._wakeup.set()

    def set_target_state(self, state: FixtureState, *, force: bool = False) -> None:
        with self._lock:
            if not force and self._target_state == state:
                return
            self._target_state = state
            if force:
                self._force_send = True
                self._next_reconnect_at = 0.0
        self._wakeup.set()

    def stop(self) -> None:
        self._stop_event.set()
        self._wakeup.set()
        if self._thread.is_alive():
            self._thread.join(timeout=2.0)
        with self._lock:
            self._close_bulb_locked()

    def runtime_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "device_id": self._device["id"],
                "status": self._status,
                "active_version": self._active_version,
                "last_error": self._last_error,
                "last_sent_at": self._last_sent_at,
                "updates_sent": self._updates_sent,
                "target_state": self._target_state.to_dict() if self._target_state else None,
                "target_hex": self._target_state.hex_color if self._target_state else "#000000",
                "last_sent_state": self._last_sent_state.to_dict() if self._last_sent_state else None,
            }

    def _close_bulb_locked(self) -> None:
        bulb = self._bulb
        self._bulb = None
        if bulb is not None:
            try:
                bulb.close()
            except Exception:
                pass

    def _ordered_versions(self, preferred: str) -> list[str]:
        ordered = [preferred] if preferred else []
        for candidate in VERSION_FALLBACK_ORDER:
            if candidate not in ordered:
                ordered.append(candidate)
        return ordered

    def _ensure_connected(self) -> bool:
        with self._lock:
            if self._bulb is not None:
                return True
            device = dict(self._device)
            if not device.get("ip"):
                self._status = "offline_no_ip"
                self._last_error = "No IP address configured"
                return False
            now = time.monotonic()
            if now < self._next_reconnect_at:
                return False
            self._status = "connecting"

        last_err: str | None = None
        for version in self._ordered_versions(str(device.get("version") or "3.4")):
            if self._stop_event.is_set():
                return False
            bulb = None
            try:
                bulb = self._bulb_factory(device, version)
                res = bulb.status()
                if not _is_tuya_error(res):
                    with self._lock:
                        self._bulb = bulb
                        self._active_version = version
                        self._status = "connected"
                        self._last_error = None
                        self._backoff_seconds = 1.0
                        self._last_io_mono = time.monotonic()
                    log.info("Connected to Tuya device %s (%s, v%s)", device["name"], device["ip"], version)
                    return True
                last_err = str(res)
            except Exception as exc:
                last_err = str(exc)
            if bulb is not None:
                try:
                    bulb.close()
                except Exception:
                    pass

        with self._lock:
            self._status = "reconnecting"
            self._last_error = last_err or "Connection failed"
            self._next_reconnect_at = time.monotonic() + self._backoff_seconds
            self._backoff_seconds = min(10.0, self._backoff_seconds * 2.0)
        log.warning("Failed to connect to %s (%s): %s", device["name"], device["ip"], last_err)
        return False

    def _apply_state(self, bulb: Any, state: FixtureState) -> Any:
        if not state.power:
            return bulb.turn_off(nowait=False)
        if state.mode == "white":
            return bulb.set_white_percentage(
                brightness=state.white_brightness,
                colourtemp=state.white_temp,
                nowait=False,
            )
        return bulb.set_colour(state.r, state.g, state.b, nowait=False)

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            now = time.monotonic()
            with self._lock:
                target = self._target_state
                last_sent = self._last_sent_state
                force = self._force_send
                connected = self._bulb is not None
                next_send_at = self._next_send_at
                next_reconnect_at = self._next_reconnect_at
                last_io = self._last_io_mono

            needs_send = target is not None and (force or target != last_sent)

            if needs_send:
                if not connected:
                    if now < next_reconnect_at:
                        wait_time = min(0.5, max(0.02, next_reconnect_at - now))
                        self._wakeup.wait(timeout=wait_time)
                        self._wakeup.clear()
                        continue
                    if not self._ensure_connected():
                        continue

                now = time.monotonic()
                if not force and now < next_send_at:
                    wait_time = max(0.005, next_send_at - now)
                    self._wakeup.wait(timeout=wait_time)
                    self._wakeup.clear()
                    continue

                # Grab the absolute latest state right before I/O (coalescing).
                with self._lock:
                    state_to_send = self._target_state
                    self._force_send = False
                    bulb = self._bulb
                if state_to_send is None or bulb is None:
                    continue

                try:
                    res = self._apply_state(bulb, state_to_send)
                    if _is_tuya_error(res):
                        raise RuntimeError(str(res))
                    min_interval = max(0.01, float(self._min_interval_fn()))
                    with self._lock:
                        self._last_sent_state = state_to_send
                        self._last_sent_at = time.time()
                        self._last_io_mono = time.monotonic()
                        self._next_send_at = self._last_io_mono + min_interval
                        self._status = "connected"
                        self._last_error = None
                        self._updates_sent += 1
                except Exception as exc:
                    log.warning("Send failed for %s: %s", self._device["name"], exc)
                    with self._lock:
                        self._close_bulb_locked()
                        self._status = "reconnecting"
                        self._last_error = str(exc)
                        self._next_reconnect_at = time.monotonic() + self._backoff_seconds
                        self._backoff_seconds = min(10.0, self._backoff_seconds * 2.0)
                continue

            # Idle keep-alive heartbeat if already connected.
            if connected and (now - last_io) >= HEARTBEAT_INTERVAL_SECONDS:
                with self._lock:
                    bulb = self._bulb
                if bulb is not None:
                    try:
                        res = bulb.heartbeat(nowait=False)
                        if _is_tuya_error(res):
                            raise RuntimeError(str(res))
                        with self._lock:
                            self._last_io_mono = time.monotonic()
                    except Exception as exc:
                        log.debug("Heartbeat failed for %s: %s", self._device["name"], exc)
                        with self._lock:
                            self._close_bulb_locked()
                            self._status = "reconnecting"
                            self._last_error = f"Heartbeat lost: {exc}"
                            self._next_reconnect_at = time.monotonic() + 1.0
                continue

            wait_timeout = 1.0 if connected else 0.5
            self._wakeup.wait(timeout=wait_timeout)
            self._wakeup.clear()


class BridgeEngine:
    """Coordinates configuration, sACN receiver, DMX patching, and Tuya workers."""

    def __init__(
        self,
        config_path: Path,
        *,
        bulb_factory: Callable[[dict[str, Any], str], Any] = default_bulb_factory,
        start_sacn: bool = True,
    ) -> None:
        self.config_path = config_path
        self._bulb_factory = bulb_factory
        self._start_sacn = start_sacn
        self._lock = threading.RLock()
        self._started_at = time.time()

        self._config = load_config(config_path)
        self._workers: dict[str, DeviceWorker] = {}
        self._live_channels: dict[str, list[int]] = {}
        self._live_states: dict[str, FixtureState] = {}

        settings = self._config["settings"]
        self.sacn = SacnReceiver(
            host=settings["sacn_host"],
            port=int(settings["sacn_port"]),
            multicast=bool(settings["sacn_multicast"]),
            on_frame=self._on_dmx_frame,
        )

    def start(self) -> None:
        with self._lock:
            self._sync_workers_locked()
            universes = {p["universe"] for p in self._config["patches"] if p.get("enabled", True)}
        if self._start_sacn:
            self.sacn.start(universes=universes)

    def stop(self) -> None:
        self.sacn.stop()
        with self._lock:
            workers = list(self._workers.values())
            self._workers.clear()
        for worker in workers:
            worker.stop()

    def _min_update_interval_seconds(self) -> float:
        with self._lock:
            return int(self._config["settings"].get("min_update_interval_ms", 80)) / 1000.0

    def _get_or_create_worker_locked(self, device: dict[str, Any]) -> DeviceWorker:
        dev_id = device["id"]
        worker = self._workers.get(dev_id)
        if worker is None:
            worker = DeviceWorker(
                device,
                min_interval_fn=self._min_update_interval_seconds,
                bulb_factory=self._bulb_factory,
            )
            self._workers[dev_id] = worker
        else:
            worker.update_device_config(device)
        return worker

    def _sync_workers_locked(self) -> None:
        devices_by_id = {d["id"]: d for d in self._config["devices"]}
        active_device_ids = {
            p["device_id"]
            for p in self._config["patches"]
            if p.get("enabled", True) and p["device_id"] in devices_by_id
        }

        # Update or create workers for all active patched devices
        for dev_id in active_device_ids:
            self._get_or_create_worker_locked(devices_by_id[dev_id])

        # Stop workers for deleted devices (keep idle manual-tested ones only if device still exists)
        for dev_id in list(self._workers):
            if dev_id not in devices_by_id:
                worker = self._workers.pop(dev_id)
                worker.stop()
            else:
                self._workers[dev_id].update_device_config(devices_by_id[dev_id])

    def _on_dmx_frame(self, universe: int, dmx_data: bytes) -> None:
        with self._lock:
            blackout_turns_off = bool(self._config["settings"].get("blackout_turns_off", True))
            devices_by_id = {d["id"]: d for d in self._config["devices"]}
            matching_patches = [
                p for p in self._config["patches"] if p.get("enabled", True) and p["universe"] == universe
            ]
            dispatches: list[tuple[DeviceWorker, FixtureState]] = []
            for patch in matching_patches:
                device = devices_by_id.get(patch["device_id"])
                if not device:
                    continue
                channels = extract_channels(patch["mode"], patch["address"], dmx_data)
                state = render_fixture_state(
                    patch["mode"],
                    patch["address"],
                    dmx_data,
                    blackout_turns_off=blackout_turns_off,
                )
                if channels is not None:
                    self._live_channels[patch["id"]] = channels
                if state is not None:
                    self._live_states[patch["id"]] = state
                    worker = self._get_or_create_worker_locked(device)
                    dispatches.append((worker, state))

        for worker, state in dispatches:
            worker.set_target_state(state)

    # --- State & Config API ---

    def get_config(self) -> dict[str, Any]:
        with self._lock:
            return {
                "settings": dict(self._config["settings"]),
                "devices": [dict(d) for d in self._config["devices"]],
                "patches": [dict(p) for p in self._config["patches"]],
            }

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            cfg = self.get_config()
            worker_statuses = {dev_id: w.runtime_status() for dev_id, w in self._workers.items()}
            live_patches = {}
            for patch in cfg["patches"]:
                pid = patch["id"]
                st = self._live_states.get(pid)
                live_patches[pid] = {
                    "channels": self._live_channels.get(pid),
                    "state": st.to_dict() if st else None,
                    "hex": st.hex_color if st else "#000000",
                }
        return {
            "uptime_seconds": int(time.time() - self._started_at),
            "config_path": str(self.config_path),
            "sacn": self.sacn.status(),
            "settings": cfg["settings"],
            "devices": cfg["devices"],
            "patches": cfg["patches"],
            "workers": worker_statuses,
            "live_patches": live_patches,
        }

    def update_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            merged = dict(self._config["settings"])
            merged.update(updates)
            self._config["settings"] = merged
            self._config = save_config(self.config_path, self._config)
            settings = dict(self._config["settings"])
            universes = {p["universe"] for p in self._config["patches"] if p.get("enabled", True)}
        if self._start_sacn:
            self.sacn.reconfigure(
                host=settings["sacn_host"],
                port=int(settings["sacn_port"]),
                multicast=bool(settings["sacn_multicast"]),
                universes=universes,
            )
        return settings

    def import_tinytuya_json(self, raw_payload: Any) -> dict[str, Any]:
        extracted = extract_tinytuya_devices(raw_payload)
        if not extracted:
            raise ValueError("No Tuya devices with id and local key were found in the JSON file")
        with self._lock:
            before_ids = {d["id"] for d in self._config["devices"]}
            self._config["devices"] = merge_devices(self._config["devices"], extracted)
            self._config = save_config(self.config_path, self._config)
            self._sync_workers_locked()
            added = sum(1 for d in extracted if d["id"] not in before_ids)
            updated = len(extracted) - added
            return {
                "imported": len(extracted),
                "added": added,
                "updated": updated,
                "devices": [dict(d) for d in self._config["devices"]],
            }

    def upsert_device(self, raw_device: dict[str, Any]) -> dict[str, Any]:
        device = normalize_device(raw_device, require_ip=False)
        if not device:
            raise ValueError("Device requires at least 'id' and 'key'")
        with self._lock:
            self._config["devices"] = merge_devices(self._config["devices"], [device])
            # Explicit edit should overwrite IP/name/version even if emptied
            for idx, existing in enumerate(self._config["devices"]):
                if existing["id"] == device["id"]:
                    self._config["devices"][idx] = device
                    break
            self._config = save_config(self.config_path, self._config)
            self._sync_workers_locked()
            return device

    def delete_device(self, device_id: str) -> None:
        with self._lock:
            before = len(self._config["devices"])
            self._config["devices"] = [d for d in self._config["devices"] if d["id"] != device_id]
            if len(self._config["devices"]) == before:
                raise ValueError(f"Device not found: {device_id}")
            self._config["patches"] = [p for p in self._config["patches"] if p["device_id"] != device_id]
            self._config = save_config(self.config_path, self._config)
            self._sync_workers_locked()

    def upsert_patch(self, raw_patch: dict[str, Any]) -> dict[str, Any]:
        candidate = normalize_patch(raw_patch)
        with self._lock:
            if not any(d["id"] == candidate["device_id"] for d in self._config["devices"]):
                raise ValueError(f"Unknown device_id: {candidate['device_id']}")
            ignore_id = candidate["id"] if any(p["id"] == candidate["id"] for p in self._config["patches"]) else None
            validate_patch_conflicts(self._config["patches"], candidate, ignore_id=ignore_id)

            remaining = [p for p in self._config["patches"] if p["id"] != candidate["id"]]
            remaining.append(candidate)
            self._config["patches"] = remaining
            self._config = save_config(self.config_path, self._config)
            self._sync_workers_locked()
            universes = {p["universe"] for p in self._config["patches"] if p.get("enabled", True)}
            settings = dict(self._config["settings"])
        if self._start_sacn and settings["sacn_multicast"]:
            self.sacn.reconfigure(
                host=settings["sacn_host"],
                port=int(settings["sacn_port"]),
                multicast=True,
                universes=universes,
            )
        return candidate

    def delete_patch(self, patch_id: str) -> None:
        with self._lock:
            before = len(self._config["patches"])
            self._config["patches"] = [p for p in self._config["patches"] if p["id"] != patch_id]
            if len(self._config["patches"]) == before:
                raise ValueError(f"Patch not found: {patch_id}")
            self._live_channels.pop(patch_id, None)
            self._live_states.pop(patch_id, None)
            self._config = save_config(self.config_path, self._config)
            self._sync_workers_locked()

    def auto_patch_all(self, universe: int = 1, mode: str = "dimmer_rgb") -> list[dict[str, Any]]:
        """Automatically patch all unpatched devices sequentially starting at next free address."""
        created: list[dict[str, Any]] = []
        with self._lock:
            patched_ids = {p["device_id"] for p in self._config["patches"]}
            for device in self._config["devices"]:
                if device["id"] in patched_ids:
                    continue
                chosen_mode = "dimmer_rgb_cct" if (mode == "auto" and device.get("supports_white")) else (
                    "dimmer_rgb" if mode == "auto" else mode
                )
                uni, addr = next_free_address(self._config["patches"], universe=universe, mode=chosen_mode)
                patch = normalize_patch(
                    {
                        "id": device["id"],
                        "name": device["name"],
                        "device_id": device["id"],
                        "universe": uni,
                        "address": addr,
                        "mode": chosen_mode,
                        "enabled": True,
                    }
                )
                validate_patch_conflicts(self._config["patches"], patch)
                self._config["patches"].append(patch)
                created.append(patch)
            if created:
                self._config = save_config(self.config_path, self._config)
                self._sync_workers_locked()
        return created

    def test_device(self, device_id: str, state: FixtureState) -> dict[str, Any]:
        with self._lock:
            device = next((d for d in self._config["devices"] if d["id"] == device_id), None)
            if not device:
                raise ValueError(f"Device not found: {device_id}")
            worker = self._get_or_create_worker_locked(device)
        worker.set_target_state(state, force=True)
        return {"device_id": device_id, "queued_state": state.to_dict()}
