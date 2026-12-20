"""Configuration storage, validation, and TinyTuya JSON import."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from .dmx import FIXTURE_MODES, mode_channel_count

DEFAULT_SACN_HOST = "127.0.0.1"
DEFAULT_SACN_PORT = 5568
DEFAULT_WEB_HOST = "127.0.0.1"
DEFAULT_WEB_PORT = 8080
DEFAULT_MIN_UPDATE_INTERVAL_MS = 80


def default_config_dir() -> Path:
    """Return a user-writable config directory (no Windows admin rights required)."""
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata) / "SmartLifeSACN"
        return Path.home() / "AppData" / "Roaming" / "SmartLifeSACN"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "SmartLifeSACN"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "smartlife-sacn"
    return Path.home() / ".config" / "smartlife-sacn"


def default_config_path() -> Path:
    return default_config_dir() / "config.json"


def default_settings() -> dict[str, Any]:
    return {
        "sacn_host": DEFAULT_SACN_HOST,
        "sacn_port": DEFAULT_SACN_PORT,
        "sacn_multicast": False,
        "web_host": DEFAULT_WEB_HOST,
        "web_port": DEFAULT_WEB_PORT,
        "min_update_interval_ms": DEFAULT_MIN_UPDATE_INTERVAL_MS,
        "blackout_turns_off": True,
    }


def default_config() -> dict[str, Any]:
    return {
        "settings": default_settings(),
        "devices": [],
        "patches": [],
    }


def _first_non_empty(data: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = data.get(key)
        if value not in (None, ""):
            return value
    return None


def parse_bool(value: Any, field_name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value or "").strip().lower()
    if text in {"1", "true", "yes", "y", "on"}:
        return True
    if text in {"0", "false", "no", "n", "off"}:
        return False
    raise ValueError(f"{field_name} must be a boolean")


def parse_int(value: Any, field_name: str, minimum: int, maximum: int) -> int:
    try:
        parsed = int(str(value).strip())
    except Exception as exc:
        raise ValueError(f"{field_name} must be an integer") from exc
    if parsed < minimum or parsed > maximum:
        raise ValueError(f"{field_name} must be between {minimum} and {maximum}")
    return parsed


def normalize_version(value: Any, default: str = "3.4") -> str:
    if value in (None, ""):
        return default
    if isinstance(value, (int, float)):
        return f"{float(value):.1f}"
    text = str(value).strip()
    if not text:
        return default
    try:
        return f"{float(text):.1f}"
    except ValueError:
        return text


def _detect_supports_white(raw: dict[str, Any]) -> bool:
    if "supports_white" in raw:
        try:
            return parse_bool(raw["supports_white"], "supports_white")
        except ValueError:
            pass
    mapping = raw.get("mapping")
    if isinstance(mapping, dict):
        if "22" in mapping or "23" in mapping:
            return True
    dps = raw.get("dps")
    if isinstance(dps, dict):
        inner = dps.get("dps") if isinstance(dps.get("dps"), dict) else dps
        if isinstance(inner, dict) and ("22" in inner or "23" in inner):
            return True
    return False


def normalize_device(raw: dict[str, Any], *, require_ip: bool = False) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    device_id = _first_non_empty(raw, "id", "gwId", "dev_id", "device_id", "devId")
    key = _first_non_empty(raw, "key", "local_key", "localKey")
    ip = str(_first_non_empty(raw, "ip", "address") or "").strip()
    if not device_id or not key:
        return None
    if require_ip and not ip:
        return None

    name = str(_first_non_empty(raw, "name", "label", "device_name") or device_id).strip()
    # TinyTuya snapshot.json stores protocol version under "ver", while devices.json uses "version".
    raw_version = _first_non_empty(raw, "ver", "version")
    version = normalize_version(raw_version, default="3.4")
    model = str(_first_non_empty(raw, "model") or "").strip()
    product_name = str(_first_non_empty(raw, "product_name", "productName") or "").strip()
    mac = str(_first_non_empty(raw, "mac") or "").strip().lower()

    return {
        "id": str(device_id).strip(),
        "name": name or str(device_id).strip(),
        "ip": ip,
        "key": str(key).strip(),
        "version": version,
        "model": model,
        "product_name": product_name,
        "mac": mac,
        "supports_white": _detect_supports_white(raw),
    }


def extract_tinytuya_devices(node: Any) -> list[dict[str, Any]]:
    """Walk an arbitrary TinyTuya snapshot.json or devices.json payload and extract devices."""
    found: list[dict[str, Any]] = []
    if isinstance(node, dict):
        candidate = normalize_device(node, require_ip=False)
        if candidate:
            found.append(candidate)
        else:
            for value in node.values():
                found.extend(extract_tinytuya_devices(value))
    elif isinstance(node, list):
        for item in node:
            found.extend(extract_tinytuya_devices(item))
    return found


def merge_devices(existing: list[dict[str, Any]], incoming: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge device lists by ID while preserving non-empty IP/metadata from either side."""
    merged: dict[str, dict[str, Any]] = {d["id"]: dict(d) for d in existing}
    for inc in incoming:
        dev_id = inc["id"]
        if dev_id not in merged:
            merged[dev_id] = dict(inc)
            continue
        cur = merged[dev_id]
        merged[dev_id] = {
            "id": dev_id,
            "name": inc.get("name") or cur.get("name") or dev_id,
            "ip": inc.get("ip") or cur.get("ip") or "",
            "key": inc.get("key") or cur.get("key") or "",
            "version": inc.get("version") or cur.get("version") or "3.4",
            "model": inc.get("model") or cur.get("model") or "",
            "product_name": inc.get("product_name") or cur.get("product_name") or "",
            "mac": inc.get("mac") or cur.get("mac") or "",
            "supports_white": bool(cur.get("supports_white") or inc.get("supports_white")),
        }
    return sorted(merged.values(), key=lambda item: item["name"].lower())


def normalize_patch(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("Patch entry must be an object")

    device_id = str(_first_non_empty(raw, "device_id", "device") or "").strip()
    if not device_id:
        raise ValueError("Patch must reference a device_id")

    mode = str(_first_non_empty(raw, "mode") or "dimmer_rgb").strip().lower()
    if mode not in FIXTURE_MODES:
        supported = ", ".join(sorted(FIXTURE_MODES))
        raise ValueError(f"Unsupported mode '{mode}'. Supported: {supported}")

    universe = parse_int(_first_non_empty(raw, "universe"), "universe", 1, 63999)
    address = parse_int(_first_non_empty(raw, "address", "start_address"), "address", 1, 512)
    channel_count = mode_channel_count(mode)
    if address + channel_count - 1 > 512:
        raise ValueError(f"{mode} ({channel_count} ch) at address {address} exceeds DMX channel 512")

    name = str(_first_non_empty(raw, "name") or device_id).strip()
    enabled = parse_bool(raw.get("enabled", True), "enabled")
    patch_id = str(_first_non_empty(raw, "id") or device_id).strip()

    return {
        "id": patch_id,
        "name": name or device_id,
        "device_id": device_id,
        "universe": universe,
        "address": address,
        "mode": mode,
        "enabled": enabled,
    }


def validate_patch_conflicts(
    patches: list[dict[str, Any]],
    candidate: dict[str, Any],
    *,
    ignore_id: str | None = None,
) -> None:
    cand_start = candidate["address"]
    cand_end = cand_start + mode_channel_count(candidate["mode"]) - 1

    for entry in patches:
        if ignore_id and entry["id"] == ignore_id:
            continue
        if entry["device_id"] == candidate["device_id"]:
            raise ValueError(f"Device '{candidate['device_id']}' is already patched")
        if entry["universe"] == candidate["universe"]:
            other_start = entry["address"]
            other_end = other_start + mode_channel_count(entry["mode"]) - 1
            if not (cand_end < other_start or cand_start > other_end):
                raise ValueError(
                    f"DMX address overlap on Universe {candidate['universe']}: "
                    f"{cand_start}-{cand_end} overlaps '{entry['name']}' ({other_start}-{other_end})"
                )


def normalize_config(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("Config must be a JSON object")

    settings = default_settings()
    settings.update(raw.get("settings") or {})
    settings["sacn_host"] = str(settings.get("sacn_host") or DEFAULT_SACN_HOST).strip()
    settings["sacn_port"] = parse_int(settings.get("sacn_port", DEFAULT_SACN_PORT), "sacn_port", 1, 65535)
    settings["sacn_multicast"] = parse_bool(settings.get("sacn_multicast", False), "sacn_multicast")
    settings["web_host"] = str(settings.get("web_host") or DEFAULT_WEB_HOST).strip()
    settings["web_port"] = parse_int(settings.get("web_port", DEFAULT_WEB_PORT), "web_port", 1, 65535)
    settings["min_update_interval_ms"] = parse_int(
        settings.get("min_update_interval_ms", DEFAULT_MIN_UPDATE_INTERVAL_MS),
        "min_update_interval_ms",
        10,
        5000,
    )
    settings["blackout_turns_off"] = parse_bool(settings.get("blackout_turns_off", True), "blackout_turns_off")

    devices: list[dict[str, Any]] = []
    for item in raw.get("devices") or []:
        norm = normalize_device(item, require_ip=False)
        if norm:
            devices.append(norm)
    devices = merge_devices([], devices)

    patches: list[dict[str, Any]] = []
    for item in raw.get("patches") or []:
        try:
            patches.append(normalize_patch(item))
        except ValueError:
            continue
    patches.sort(key=lambda p: (p["universe"], p["address"], p["name"].lower()))

    return {
        "settings": settings,
        "devices": devices,
        "patches": patches,
    }


def load_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        return default_config()
    raw_text = path.read_text(encoding="utf-8")
    if not raw_text.strip():
        return default_config()
    return normalize_config(json.loads(raw_text))


def save_config(path: Path, config: dict[str, Any]) -> dict[str, Any]:
    normalized = normalize_config(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(normalized, indent=2, sort_keys=True) + "\n"
    # Atomic write so config.json cannot be left truncated on sudden shutdown.
    fd, tmp_name = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return normalized


def next_free_address(patches: list[dict[str, Any]], universe: int = 1, mode: str = "dimmer_rgb") -> tuple[int, int]:
    """Suggest the next non-overlapping (universe, address) pair."""
    needed = mode_channel_count(mode)
    highest_end = 0
    for entry in patches:
        if entry["universe"] == universe:
            end = entry["address"] + mode_channel_count(entry["mode"]) - 1
            if end > highest_end:
                highest_end = end
    candidate = highest_end + 1
    if candidate + needed - 1 <= 512:
        return universe, candidate
    return min(63999, universe + 1), 1
