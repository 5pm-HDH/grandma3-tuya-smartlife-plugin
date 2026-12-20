"""ANSI E1.31 (sACN) UDP receiver with unicast and optional multicast support."""

from __future__ import annotations

import logging
import socket
import struct
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable

log = logging.getLogger(__name__)

ACN_PACKET_IDENTIFIER = b"ASC-E1.17\x00\x00\x00"
VECTOR_ROOT_E131_DATA = 0x00000004
VECTOR_E131_DATA_PACKET = 0x00000002
VECTOR_DMP_SET_PROPERTY = 0x02

OPTION_PREVIEW_DATA = 0x80
OPTION_STREAM_TERMINATED = 0x40
SOURCE_TIMEOUT_SECONDS = 2.5


@dataclass(frozen=True)
class SacnPacket:
    """Parsed ANSI E1.31 DMX data packet."""

    cid: bytes
    source_name: str
    priority: int
    sequence: int
    options: int
    universe: int
    start_code: int
    dmx_data: bytes  # Always padded to 512 bytes when start_code == 0

    @property
    def is_preview(self) -> bool:
        return bool(self.options & OPTION_PREVIEW_DATA)

    @property
    def is_stream_terminated(self) -> bool:
        return bool(self.options & OPTION_STREAM_TERMINATED)


def parse_sacn_packet(packet: bytes) -> SacnPacket | None:
    """Parse an ANSI E1.31 (sACN) data packet, returning None if not a valid DMX data packet."""
    if len(packet) < 126:
        return None
    if packet[4:16] != ACN_PACKET_IDENTIFIER:
        return None

    root_vector = struct.unpack_from(">I", packet, 18)[0]
    if root_vector != VECTOR_ROOT_E131_DATA:
        return None

    framing_vector = struct.unpack_from(">I", packet, 40)[0]
    if framing_vector != VECTOR_E131_DATA_PACKET:
        return None

    dmp_vector = packet[117]
    if dmp_vector != VECTOR_DMP_SET_PROPERTY:
        return None

    prop_count = struct.unpack_from(">H", packet, 123)[0]
    if prop_count < 1 or prop_count > 513:
        return None

    needed_len = 125 + prop_count
    if len(packet) < needed_len:
        return None

    cid = packet[22:38]
    raw_name = packet[44:108].split(b"\x00", 1)[0]
    source_name = raw_name.decode("utf-8", errors="replace").strip()
    priority = packet[108]
    sequence = packet[111]
    options = packet[112]
    universe = struct.unpack_from(">H", packet, 113)[0]
    if universe < 1 or universe > 63999:
        return None

    start_code = packet[125]
    raw_slots = packet[126:needed_len]
    if len(raw_slots) < 512:
        dmx_data = raw_slots + bytes(512 - len(raw_slots))
    else:
        dmx_data = raw_slots[:512]

    return SacnPacket(
        cid=cid,
        source_name=source_name,
        priority=priority,
        sequence=sequence,
        options=options,
        universe=universe,
        start_code=start_code,
        dmx_data=dmx_data,
    )


def build_sacn_packet(
    universe: int,
    dmx_data: bytes | bytearray,
    *,
    source_name: str = "smartlife-sacn-test",
    priority: int = 100,
    sequence: int = 0,
    options: int = 0,
    start_code: int = 0,
    cid: bytes = b"\x01" * 16,
) -> bytes:
    """Build a valid ANSI E1.31 DMX packet (useful for tests and diagnostics)."""
    if not (1 <= universe <= 63999):
        raise ValueError("universe must be between 1 and 63999")
    slots = bytes(dmx_data[:512])
    prop_count = 1 + len(slots)

    dmp_len = 10 + prop_count
    framing_len = 77 + dmp_len
    root_len = 22 + framing_len

    name_bytes = source_name.encode("utf-8")[:63].ljust(64, b"\x00")
    out = bytearray()
    # Root layer
    out += struct.pack(">HH", 0x0010, 0x0000)
    out += ACN_PACKET_IDENTIFIER
    out += struct.pack(">H", 0x7000 | (root_len & 0x0FFF))
    out += struct.pack(">I", VECTOR_ROOT_E131_DATA)
    out += cid[:16].ljust(16, b"\x00")
    # Framing layer
    out += struct.pack(">H", 0x7000 | (framing_len & 0x0FFF))
    out += struct.pack(">I", VECTOR_E131_DATA_PACKET)
    out += name_bytes
    out += struct.pack(">BHBBH", priority & 0xFF, 0, sequence & 0xFF, options & 0xFF, universe)
    # DMP layer
    out += struct.pack(">H", 0x7000 | (dmp_len & 0x0FFF))
    out += struct.pack(">BBHHH", VECTOR_DMP_SET_PROPERTY, 0xA1, 0x0000, 0x0001, prop_count)
    out += bytes([start_code & 0xFF])
    out += slots
    return bytes(out)


def universe_multicast_ip(universe: int) -> str:
    return f"239.255.{(universe >> 8) & 0xFF}.{universe & 0xFF}"


def _is_out_of_order(prev_seq: int, new_seq: int) -> bool:
    """Per ANSI E1.31 Section 6.7.2, drop packets whose sequence diff is in [-20, 0]."""
    diff = (new_seq - prev_seq) & 0xFF
    return diff == 0 or diff >= 236


class SacnReceiver:
    """Thread-safe sACN UDP listener supporting unicast and optional multicast."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 5568,
        multicast: bool = False,
        on_frame: Callable[[int, bytes], None] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._host = host
        self._port = port
        self._multicast = multicast
        self._multicast_universes: set[int] = set()
        self._on_frame = on_frame

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._sock: socket.socket | None = None

        self._listening = False
        self._last_error: str | None = None
        self._packets_received = 0
        self._recent_packet_times: deque[float] = deque(maxlen=400)
        self._last_packet_at: float | None = None
        self._last_packet_from: str | None = None

        # Per-universe source tracking and latest accepted DMX buffer
        self._sources: dict[int, dict[tuple[bytes, str], dict[str, Any]]] = {}
        self._universes: dict[int, bytes] = {}
        self._universe_meta: dict[int, dict[str, Any]] = {}

    def start(self, universes: set[int] | None = None) -> None:
        with self._lock:
            if universes is not None:
                self._multicast_universes = set(universes)
            if self._thread and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                daemon=True,
                name="smartlife-sacn-receiver",
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        sock = None
        with self._lock:
            sock = self._sock
            thread = self._thread
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        with self._lock:
            self._thread = None
            self._sock = None
            self._listening = False

    def reconfigure(self, *, host: str, port: int, multicast: bool, universes: set[int] | None = None) -> None:
        needs_restart = False
        with self._lock:
            if host != self._host or port != self._port or multicast != self._multicast:
                self._host = host
                self._port = port
                self._multicast = multicast
                needs_restart = True
            if universes is not None and set(universes) != self._multicast_universes:
                self._multicast_universes = set(universes)
                if self._multicast:
                    needs_restart = True
        if needs_restart:
            self.stop()
            self.start()

    def latest_dmx(self, universe: int) -> bytes | None:
        with self._lock:
            return self._universes.get(universe)

    def status(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            while self._recent_packet_times and (now - self._recent_packet_times[0]) > 2.0:
                self._recent_packet_times.popleft()
            pps = round(len(self._recent_packet_times) / 2.0, 1)

            active_universes = []
            for uni, meta in sorted(self._universe_meta.items()):
                age = now - meta["last_monotonic"]
                active_universes.append(
                    {
                        "universe": uni,
                        "source_name": meta["source_name"],
                        "source_ip": meta["source_ip"],
                        "priority": meta["priority"],
                        "active": age <= SOURCE_TIMEOUT_SECONDS,
                        "age_ms": int(age * 1000),
                    }
                )

            return {
                "listening": self._listening,
                "host": self._host,
                "port": self._port,
                "multicast": self._multicast,
                "packets_received": self._packets_received,
                "packets_per_sec": pps,
                "last_packet_at": self._last_packet_at,
                "last_packet_from": self._last_packet_from,
                "last_error": self._last_error,
                "universes": active_universes,
            }

    def process_datagram(self, data: bytes, source_ip: str, *, now_mono: float | None = None) -> bool:
        """Process one UDP datagram. Returns True if accepted as active DMX frame."""
        parsed = parse_sacn_packet(data)
        if parsed is None:
            return False
        if parsed.start_code != 0 or parsed.is_preview:
            return False

        now = time.monotonic() if now_mono is None else now_mono
        wall_now = time.time()
        source_key = (parsed.cid, source_ip)
        accepted = False

        with self._lock:
            self._packets_received += 1
            self._recent_packet_times.append(now)
            self._last_packet_at = wall_now
            self._last_packet_from = source_ip

            uni_sources = self._sources.setdefault(parsed.universe, {})
            # Drop expired sources
            expired = [k for k, v in uni_sources.items() if (now - v["last_seen"]) > SOURCE_TIMEOUT_SECONDS]
            for k in expired:
                uni_sources.pop(k, None)

            if parsed.is_stream_terminated:
                uni_sources.pop(source_key, None)
                return False

            prev = uni_sources.get(source_key)
            if prev is not None and (now - prev["last_seen"]) < 0.5:
                if _is_out_of_order(prev["sequence"], parsed.sequence):
                    return False

            uni_sources[source_key] = {
                "name": parsed.source_name,
                "priority": parsed.priority,
                "sequence": parsed.sequence,
                "last_seen": now,
            }

            # Winner is highest priority (tie-break: keep existing or latest packet).
            best_priority = max(item["priority"] for item in uni_sources.values())
            if parsed.priority >= best_priority:
                self._universes[parsed.universe] = parsed.dmx_data
                self._universe_meta[parsed.universe] = {
                    "source_name": parsed.source_name or source_ip,
                    "source_ip": source_ip,
                    "priority": parsed.priority,
                    "last_monotonic": now,
                }
                accepted = True

        if accepted and self._on_frame is not None:
            try:
                self._on_frame(parsed.universe, parsed.dmx_data)
            except Exception:
                log.exception("Error in sACN frame callback for universe %s", parsed.universe)
        return accepted

    def _run_loop(self) -> None:
        with self._lock:
            host = self._host
            port = self._port
            multicast = self._multicast
            multicast_universes = set(self._multicast_universes)

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass

        bind_host = "0.0.0.0" if multicast and host in ("", "127.0.0.1") else host
        try:
            sock.bind((bind_host, port))
        except OSError as exc:
            with self._lock:
                self._listening = False
                self._last_error = f"Failed to bind UDP {bind_host}:{port}: {exc}"
            log.error("sACN bind failed on %s:%s: %s", bind_host, port, exc)
            sock.close()
            return

        if multicast:
            for uni in sorted(multicast_universes):
                group = universe_multicast_ip(uni)
                try:
                    mreq = struct.pack("4s4s", socket.inet_aton(group), socket.inet_aton("0.0.0.0"))
                    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
                except OSError as exc:
                    log.warning("Failed to join sACN multicast group %s for U%s: %s", group, uni, exc)

        sock.settimeout(0.5)
        with self._lock:
            self._sock = sock
            self._listening = True
            self._last_error = None

        log.info("sACN listening on UDP %s:%s (multicast=%s)", bind_host, port, multicast)
        try:
            while not self._stop_event.is_set():
                try:
                    data, addr = sock.recvfrom(2048)
                except socket.timeout:
                    continue
                except OSError as exc:
                    if self._stop_event.is_set():
                        break
                    with self._lock:
                        self._last_error = str(exc)
                    time.sleep(0.25)
                    continue
                self.process_datagram(data, addr[0])
        finally:
            with self._lock:
                self._listening = False
                self._sock = None
            try:
                sock.close()
            except OSError:
                pass
            log.info("sACN receiver stopped")
