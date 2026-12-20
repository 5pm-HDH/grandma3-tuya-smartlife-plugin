import threading
import time
from pathlib import Path

from smartlife_sacn.dmx import FixtureState
from smartlife_sacn.sacn import build_sacn_packet
from smartlife_sacn.tuya_worker import BridgeEngine, DeviceWorker


class FakeBulb:
    def __init__(self, device, version, *, fail_versions=(), send_delay=0.0):
        self.device = device
        self.version = version
        self.fail_versions = set(fail_versions)
        self.send_delay = send_delay
        self.status_calls = 0
        self.calls = []
        self.closed = False

    def status(self):
        self.status_calls += 1
        if self.version in self.fail_versions:
            return {"Error": f"Unsupported version {self.version}"}
        return {"dps": {"20": True, "21": "colour"}}

    def set_colour(self, r, g, b, nowait=False):
        if self.send_delay:
            time.sleep(self.send_delay)
        self.calls.append(("colour", r, g, b))
        return {"dps": {"20": True, "21": "colour"}}

    def set_white_percentage(self, brightness=100, colourtemp=0, nowait=False):
        self.calls.append(("white", brightness, colourtemp))
        return {"dps": {"20": True, "21": "white"}}

    def turn_off(self, nowait=False):
        self.calls.append(("off",))
        return {"dps": {"20": False}}

    def heartbeat(self, nowait=False):
        self.calls.append(("heartbeat",))
        return None

    def close(self):
        self.closed = True


def _wait_until(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_worker_reuses_persistent_socket_and_falls_back_to_v34():
    created = []

    def factory(device, version):
        bulb = FakeBulb(device, version, fail_versions={"3.3"})
        created.append(bulb)
        return bulb

    worker = DeviceWorker(
        {"id": "dev1", "name": "Strip 1", "ip": "192.168.1.64", "key": "k1", "version": "3.3"},
        min_interval_fn=lambda: 0.01,
        bulb_factory=factory,
    )
    try:
        worker.set_target_state(FixtureState(power=True, mode="colour", r=255, g=0, b=0))
        assert _wait_until(lambda: worker.runtime_status()["updates_sent"] == 1)

        worker.set_target_state(FixtureState(power=True, mode="colour", r=0, g=255, b=0))
        assert _wait_until(lambda: worker.runtime_status()["updates_sent"] == 2)

        worker.set_target_state(FixtureState(power=False))
        assert _wait_until(lambda: worker.runtime_status()["updates_sent"] == 3)

        # First bulb tried 3.3 and failed; second succeeded on 3.4 and was reused for all 3 sends.
        assert [b.version for b in created] == ["3.3", "3.4"]
        active = created[1]
        assert active.status_calls == 1
        assert active.calls == [("colour", 255, 0, 0), ("colour", 0, 255, 0), ("off",)]
        assert worker.runtime_status()["active_version"] == "3.4"
        assert worker.runtime_status()["status"] == "connected"
    finally:
        worker.stop()


def test_worker_coalesces_rapid_fade_frames():
    created = []

    def factory(device, version):
        bulb = FakeBulb(device, version, send_delay=0.04)
        created.append(bulb)
        return bulb

    worker = DeviceWorker(
        {"id": "dev1", "name": "Strip 1", "ip": "192.168.1.64", "key": "k1", "version": "3.4"},
        min_interval_fn=lambda: 0.05,
        bulb_factory=factory,
    )
    try:
        for val in range(1, 51):
            worker.set_target_state(FixtureState(power=True, mode="colour", r=val, g=0, b=0))
        assert _wait_until(
            lambda: worker.runtime_status()["last_sent_state"]
            == FixtureState(power=True, mode="colour", r=50, g=0, b=0).to_dict(),
            timeout=2.0,
        )
        # Coalesced: far fewer than 50 sends, and the final value (50) is guaranteed to arrive.
        assert len(created[0].calls) < 10
        assert created[0].calls[-1] == ("colour", 50, 0, 0)
    finally:
        worker.stop()


def test_engine_dispatches_sacn_to_isolated_workers(tmp_path: Path):
    bulbs: dict[str, FakeBulb] = {}
    lock = threading.Lock()

    def factory(device, version):
        delay = 0.5 if device["id"] == "slow" else 0.0
        fail = {"3.4", "3.3", "3.5", "3.1"} if device["id"] == "slow" else ()
        bulb = FakeBulb(device, version, fail_versions=fail, send_delay=delay)
        with lock:
            bulbs[device["id"]] = bulb
        return bulb

    engine = BridgeEngine(tmp_path / "config.json", bulb_factory=factory, start_sacn=False)
    engine.start()
    try:
        engine.upsert_device({"id": "slow", "name": "Offline Strip", "ip": "192.168.1.99", "key": "k1", "ver": "3.4"})
        engine.upsert_device({"id": "fast", "name": "Healthy Strip", "ip": "192.168.1.64", "key": "k2", "ver": "3.4"})
        engine.upsert_patch({"id": "slow", "device_id": "slow", "name": "Offline", "universe": 1, "address": 1, "mode": "rgb"})
        engine.upsert_patch({"id": "fast", "device_id": "fast", "name": "Healthy", "universe": 1, "address": 4, "mode": "rgb"})

        pkt = build_sacn_packet(1, bytes([255, 0, 0, 0, 128, 255]), sequence=1)
        assert engine.sacn.process_datagram(pkt, "127.0.0.1") is True

        assert _wait_until(
            lambda: "fast" in bulbs and ("colour", 0, 128, 255) in bulbs["fast"].calls,
            timeout=1.5,
        )
    finally:
        engine.stop()
