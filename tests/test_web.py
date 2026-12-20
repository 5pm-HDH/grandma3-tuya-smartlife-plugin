import json
import urllib.error
import urllib.request
from pathlib import Path

from smartlife_sacn.tuya_worker import BridgeEngine
from smartlife_sacn.web import WebController


class DummyBulb:
    def __init__(self, device, version):
        self.calls = []

    def status(self):
        return {"dps": {"20": True}}

    def set_colour(self, r, g, b, nowait=False):
        self.calls.append((r, g, b))
        return {"dps": {"20": True}}

    def turn_off(self, nowait=False):
        self.calls.append(("off",))
        return {"dps": {"20": False}}

    def heartbeat(self, nowait=False):
        return None

    def close(self):
        pass


def _http_json(method: str, url: str, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=3) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def test_web_api_end_to_end(tmp_path: Path):
    engine = BridgeEngine(tmp_path / "config.json", bulb_factory=DummyBulb, start_sacn=False)
    engine.start()
    web = WebController(engine, "127.0.0.1", 0)
    web.start()
    try:
        base = web.url

        # Index HTML serves cleanly
        with urllib.request.urlopen(base + "/", timeout=3) as resp:
            assert resp.status == 200
            html = resp.read().decode("utf-8")
            assert "SmartLife sACN Bridge" in html

        # Health endpoint
        code, health = _http_json("GET", base + "/api/health")
        assert code == 200 and health["ok"] is True

        # Import TinyTuya snapshot
        code, imp = _http_json(
            "POST",
            base + "/api/import",
            {
                "data": {
                    "devices": [
                        {"id": "d1", "name": "Strip 1", "ip": "192.168.1.64", "key": "topsecretkey1234", "ver": "3.4"},
                        {
                            "id": "d2",
                            "name": "WB5 Strip",
                            "ip": "192.168.1.40",
                            "key": "wb5secretkey5678",
                            "ver": "3.4",
                            "dps": {"dps": {"20": True, "22": 1000, "23": 500}},
                        },
                    ]
                }
            },
        )
        assert code == 200
        assert imp["added"] == 2
        # Local keys must be masked in API responses
        assert all("key" not in d and d["has_key"] is True for d in imp["devices"])

        # Edit IP of existing device without sending key -> key is preserved
        code, edited = _http_json(
            "POST",
            base + "/api/devices",
            {"id": "d1", "name": "Strip 1 Renamed", "ip": "192.168.1.70", "key": "", "version": "3.4"},
        )
        assert code == 200
        assert edited["device"]["ip"] == "192.168.1.70"
        assert edited["device"]["has_key"] is True

        # Auto-patch all devices
        code, auto = _http_json("POST", base + "/api/patches/auto", {"universe": 2, "mode": "auto"})
        assert code == 200
        assert auto["count"] == 2
        by_id = {p["device_id"]: p for p in auto["created"]}
        assert by_id["d1"]["mode"] == "dimmer_rgb"
        assert by_id["d2"]["mode"] == "dimmer_rgb_cct"

        # Quick test endpoint
        code, tst = _http_json("POST", base + "/api/devices/d1/test", {"action": "rgb", "r": 255, "g": 0, "b": 0})
        assert code == 200 and tst["queued_state"]["r"] == 255

        # Update settings
        code, st = _http_json("POST", base + "/api/settings", {"min_update_interval_ms": 100})
        assert code == 200 and st["settings"]["min_update_interval_ms"] == 100

        # Delete patch and device
        code, _ = _http_json("DELETE", base + "/api/patches/d1")
        assert code == 200
        code, _ = _http_json("DELETE", base + "/api/devices/d1")
        assert code == 200

        code, final_status = _http_json("GET", base + "/api/status")
        assert code == 200
        assert len(final_status["devices"]) == 1
        assert len(final_status["patches"]) == 1
    finally:
        web.stop()
        engine.stop()
