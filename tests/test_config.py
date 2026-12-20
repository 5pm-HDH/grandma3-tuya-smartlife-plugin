from pathlib import Path

import pytest

from smartlife_sacn.config import (
    extract_tinytuya_devices,
    load_config,
    merge_devices,
    next_free_address,
    normalize_patch,
    save_config,
    validate_patch_conflicts,
)


def test_import_snapshot_reads_ver_field_and_white_dps():
    snapshot = {
        "timestamp": 1774606658.0,
        "devices": [
            {
                "id": "bf2a1ff2e031d359e6mtjy",
                "ip": "192.168.1.64",
                "name": "Smart Wi-Fi RGB",
                "key": "secret-rgb",
                "mac": "50:8b:b9:f5:76:85",
                "ver": "3.4",
                "dps": {"dps": {"20": True, "21": "colour", "24": "00e603d403e8"}},
            },
            {
                "id": "bfea1efc18e4cb9feaohet",
                "ip": "192.168.1.40",
                "name": "Smart Wi-Fi Lighting",
                "key": "secret-wb5",
                "mac": "c4:82:e1:4e:02:aa",
                "ver": "3.4",
                "dps": {"dps": {"20": True, "21": "colour", "22": 1000, "23": 1000, "24": "00eb03e803e8"}},
            },
        ],
    }

    devices = extract_tinytuya_devices(snapshot)
    assert len(devices) == 2
    by_id = {d["id"]: d for d in devices}
    assert by_id["bf2a1ff2e031d359e6mtjy"]["version"] == "3.4"
    assert by_id["bf2a1ff2e031d359e6mtjy"]["supports_white"] is False
    assert by_id["bfea1efc18e4cb9feaohet"]["version"] == "3.4"
    assert by_id["bfea1efc18e4cb9feaohet"]["supports_white"] is True


def test_merge_devices_combines_devices_json_and_snapshot_json():
    devices_json = extract_tinytuya_devices(
        [
            {
                "id": "dev1",
                "name": "WB5 Ceiling",
                "key": "k1",
                "ip": "",
                "version": "",
                "model": "WB5",
                "product_name": "Smart Wi-Fi Lighting",
                "mapping": {"20": {"code": "switch_led"}, "22": {"code": "bright_value_v2"}},
            }
        ]
    )
    snapshot_json = extract_tinytuya_devices(
        {
            "devices": [
                {
                    "id": "dev1",
                    "name": "WB5 Ceiling",
                    "key": "k1",
                    "ip": "192.168.1.40",
                    "ver": "3.4",
                }
            ]
        }
    )

    merged = merge_devices(devices_json, snapshot_json)
    assert len(merged) == 1
    assert merged[0]["ip"] == "192.168.1.40"
    assert merged[0]["version"] == "3.4"
    assert merged[0]["model"] == "WB5"
    assert merged[0]["supports_white"] is True


def test_patch_overlap_validation_and_next_free_address():
    p1 = normalize_patch({"device_id": "d1", "name": "Strip 1", "universe": 1, "address": 1, "mode": "dimmer_rgb"})
    p2_overlap = normalize_patch({"device_id": "d2", "name": "Strip 2", "universe": 1, "address": 4, "mode": "rgb"})
    p2_ok = normalize_patch({"device_id": "d2", "name": "Strip 2", "universe": 1, "address": 5, "mode": "rgb"})

    with pytest.raises(ValueError, match="overlap"):
        validate_patch_conflicts([p1], p2_overlap)

    validate_patch_conflicts([p1], p2_ok)
    assert next_free_address([p1, p2_ok], universe=1, mode="dimmer_rgb") == (1, 8)


def test_config_roundtrip(tmp_path: Path):
    cfg_path = tmp_path / "config.json"
    saved = save_config(
        cfg_path,
        {
            "settings": {"sacn_host": "0.0.0.0", "sacn_port": 5568, "min_update_interval_ms": 60},
            "devices": [{"id": "d1", "name": "Strip 1", "ip": "192.168.1.50", "key": "abc", "ver": "3.4"}],
            "patches": [{"device_id": "d1", "name": "Strip 1", "universe": 2, "address": 10, "mode": "dimmer_rgb"}],
        },
    )
    loaded = load_config(cfg_path)
    assert loaded == saved
    assert loaded["settings"]["sacn_host"] == "0.0.0.0"
    assert loaded["devices"][0]["version"] == "3.4"
    assert loaded["patches"][0]["universe"] == 2
