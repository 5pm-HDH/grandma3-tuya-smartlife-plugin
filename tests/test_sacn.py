import socket
import time

from smartlife_sacn.sacn import (
    OPTION_PREVIEW_DATA,
    OPTION_STREAM_TERMINATED,
    SacnReceiver,
    build_sacn_packet,
    parse_sacn_packet,
)


def test_build_and_parse_sacn_packet():
    raw = build_sacn_packet(
        universe=5,
        dmx_data=bytes([255, 10, 20, 30]),
        source_name="grandMA3",
        priority=120,
        sequence=42,
    )
    parsed = parse_sacn_packet(raw)
    assert parsed is not None
    assert parsed.universe == 5
    assert parsed.source_name == "grandMA3"
    assert parsed.priority == 120
    assert parsed.sequence == 42
    assert parsed.start_code == 0
    assert len(parsed.dmx_data) == 512
    assert list(parsed.dmx_data[:4]) == [255, 10, 20, 30]


def test_receiver_ignores_preview_and_nonzero_start_code():
    received = []
    rx = SacnReceiver(on_frame=lambda u, d: received.append((u, d[:4])))

    preview_pkt = build_sacn_packet(1, bytes([255, 0, 0, 0]), options=OPTION_PREVIEW_DATA, sequence=1)
    assert rx.process_datagram(preview_pkt, "127.0.0.1") is False

    dd_pkt = build_sacn_packet(1, bytes([255, 0, 0, 0]), start_code=0xDD, sequence=2)
    assert rx.process_datagram(dd_pkt, "127.0.0.1") is False
    assert received == []


def test_receiver_priority_and_sequence_arbitration():
    received = []
    rx = SacnReceiver(on_frame=lambda u, d: received.append(d[0]))

    hi_cid = b"\xAA" * 16
    lo_cid = b"\xBB" * 16

    # High priority source (150) accepted
    assert rx.process_datagram(build_sacn_packet(1, bytes([200]), priority=150, sequence=10, cid=hi_cid), "10.0.0.1", now_mono=10.0) is True
    # Lower priority source (100) rejected while high priority is active
    assert rx.process_datagram(build_sacn_packet(1, bytes([50]), priority=100, sequence=1, cid=lo_cid), "10.0.0.2", now_mono=10.1) is False
    # Out-of-order stale sequence from high priority dropped
    assert rx.process_datagram(build_sacn_packet(1, bytes([199]), priority=150, sequence=9, cid=hi_cid), "10.0.0.1", now_mono=10.2) is False
    # High priority stream terminates -> lower priority takes over
    assert rx.process_datagram(
        build_sacn_packet(1, bytes([0]), priority=150, sequence=11, options=OPTION_STREAM_TERMINATED, cid=hi_cid),
        "10.0.0.1",
        now_mono=10.3,
    ) is False
    assert rx.process_datagram(build_sacn_packet(1, bytes([77]), priority=100, sequence=2, cid=lo_cid), "10.0.0.2", now_mono=10.4) is True

    assert received == [200, 77]


def test_receiver_udp_loopback():
    frames = []
    rx = SacnReceiver(host="127.0.0.1", port=0, on_frame=lambda u, d: frames.append((u, list(d[:4]))))
    # Bind via OS ephemeral port by grabbing a free port first
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    probe.bind(("127.0.0.1", 0))
    free_port = probe.getsockname()[1]
    probe.close()

    rx.reconfigure(host="127.0.0.1", port=free_port, multicast=False)
    try:
        # Wait briefly for listener socket to bind
        deadline = time.monotonic() + 2.0
        while not rx.status()["listening"] and time.monotonic() < deadline:
            time.sleep(0.02)
        assert rx.status()["listening"] is True

        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            pkt = build_sacn_packet(3, bytes([255, 100, 50, 25]), source_name="MA3-onPC", sequence=1)
            sender.sendto(pkt, ("127.0.0.1", free_port))
        finally:
            sender.close()

        deadline = time.monotonic() + 2.0
        while not frames and time.monotonic() < deadline:
            time.sleep(0.02)

        assert frames == [(3, [255, 100, 50, 25])]
        st = rx.status()
        assert st["packets_received"] == 1
        assert st["universes"][0]["source_name"] == "MA3-onPC"
    finally:
        rx.stop()
