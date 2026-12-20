"""DMX fixture modes and channel-to-bulb state rendering."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

FIXTURE_MODES: dict[str, dict[str, Any]] = {
    "dimmer_rgb": {
        "label": "Dimmer + RGB (4 ch)",
        "channels": ["Dimmer", "Red", "Green", "Blue"],
        "channel_count": 4,
    },
    "rgb": {
        "label": "RGB (3 ch)",
        "channels": ["Red", "Green", "Blue"],
        "channel_count": 3,
    },
    "dimmer_rgb_cct": {
        "label": "Dimmer + RGB + White/CCT (6 ch)",
        "channels": ["Dimmer", "Red", "Green", "Blue", "White", "CCT"],
        "channel_count": 6,
    },
}


@dataclass(frozen=True)
class FixtureState:
    """Normalized target light state sent to a Tuya bulb/controller."""

    power: bool
    mode: str = "colour"  # "colour" | "white"
    r: int = 0
    g: int = 0
    b: int = 0
    white_brightness: int = 0  # 0..100
    white_temp: int = 0  # 0..100

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def hex_color(self) -> str:
        if not self.power:
            return "#000000"
        if self.mode == "white":
            # Visual preview approximation for warm-to-cool white in the Web UI.
            t = max(0, min(100, self.white_temp)) / 100.0
            level = max(0, min(100, self.white_brightness)) / 100.0
            r = int(round((255 - 25 * t) * level))
            g = int(round((215 + 35 * t) * level))
            b = int(round((165 + 90 * t) * level))
            return f"#{r:02x}{g:02x}{b:02x}"
        return f"#{self.r:02x}{self.g:02x}{self.b:02x}"


def mode_channel_count(mode: str) -> int:
    info = FIXTURE_MODES.get(mode)
    if not info:
        raise ValueError(f"Unsupported fixture mode: {mode}")
    return int(info["channel_count"])


def extract_channels(mode: str, address: int, dmx_data: bytes | bytearray) -> list[int] | None:
    """Return the raw 0-255 DMX slots for a patch, or None if the frame is too short."""
    count = mode_channel_count(mode)
    start = address - 1
    end = start + count
    if start < 0 or end > len(dmx_data):
        return None
    return [int(dmx_data[i]) for i in range(start, end)]


def render_fixture_state(
    mode: str,
    address: int,
    dmx_data: bytes | bytearray,
    *,
    blackout_turns_off: bool = True,
) -> FixtureState | None:
    """Convert DMX slots into a normalized Tuya FixtureState."""
    values = extract_channels(mode, address, dmx_data)
    if values is None:
        return None

    if mode == "rgb":
        r, g, b = values
        if r == 0 and g == 0 and b == 0:
            if blackout_turns_off:
                return FixtureState(power=False)
            return FixtureState(power=True, mode="colour", r=0, g=0, b=0)
        return FixtureState(power=True, mode="colour", r=r, g=g, b=b)

    if mode == "dimmer_rgb":
        dimmer, r, g, b = values
        if dimmer <= 0:
            return FixtureState(power=False) if blackout_turns_off else FixtureState(power=True, mode="colour", r=0, g=0, b=0)
        factor = dimmer / 255.0
        sr = max(0, min(255, int(round(r * factor))))
        sg = max(0, min(255, int(round(g * factor))))
        sb = max(0, min(255, int(round(b * factor))))
        if sr == 0 and sg == 0 and sb == 0:
            return FixtureState(power=False) if blackout_turns_off else FixtureState(power=True, mode="colour", r=0, g=0, b=0)
        return FixtureState(power=True, mode="colour", r=sr, g=sg, b=sb)

    if mode == "dimmer_rgb_cct":
        dimmer, r, g, b, white, cct = values
        if dimmer <= 0:
            return FixtureState(power=False) if blackout_turns_off else FixtureState(power=True, mode="colour", r=0, g=0, b=0)
        factor = dimmer / 255.0
        max_rgb = max(r, g, b)
        # Prefer dedicated white mode when White channel dominates or RGB is zero.
        if white > 0 and white >= max_rgb:
            brightness = max(1, min(100, int(round((white / 255.0) * factor * 100))))
            temp = max(0, min(100, int(round((cct / 255.0) * 100))))
            return FixtureState(power=True, mode="white", white_brightness=brightness, white_temp=temp)

        sr = max(0, min(255, int(round(r * factor))))
        sg = max(0, min(255, int(round(g * factor))))
        sb = max(0, min(255, int(round(b * factor))))
        if sr == 0 and sg == 0 and sb == 0:
            return FixtureState(power=False) if blackout_turns_off else FixtureState(power=True, mode="colour", r=0, g=0, b=0)
        return FixtureState(power=True, mode="colour", r=sr, g=sg, b=sb)

    raise ValueError(f"Unsupported fixture mode: {mode}")
