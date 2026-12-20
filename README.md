# SmartLife sACN Bridge (for grandMA3)

A standalone **sACN (ANSI E1.31) → Tuya/SmartLife** bridge designed for **grandMA3** on Windows and macOS.

Instead of running a fragile Lua plugin that spawns Python from inside grandMA3, you simply patch normal RGB fixtures in grandMA3, send **sACN Unicast** to `127.0.0.1:5568`, and let this lightweight tray app drive your Tuya/SmartLife controllers over persistent LAN connections.

## Key Features

- **Zero grandMA3 plugin required**: Patch standard `Generic RGB` (3 ch), `Dimmer + RGB` (4 ch), or `Dimmer + RGB + White/CCT` (6 ch) fixtures and use MA3’s real color picker, dimmer faders, cues, fade times, and phasers.
- **sACN Unicast (`127.0.0.1:5568`)**: Runs cleanly alongside grandMA3 onPC on the same Windows PC with no Art-Net port 6454 collisions and no WiFi broadcast/multicast spam (optional multicast is also supported).
- **Single-file Windows `.exe` + System Tray**: No Python, `.venv`, or `C:\ProgramData` admin permissions required on the lighting PC. Includes a **Start with Windows** toggle (`HKCU\...\Run`).
- **Built-in Web UI (`http://127.0.0.1:8080`)**:
  - Drag-and-drop TinyTuya `snapshot.json` and/or `devices.json` (merges cleanly by Device ID and properly reads both `"ver"` and `"version"`).
  - One-click **Auto-Patch** or per-fixture Universe/Address/Mode patching with overlap protection.
  - Live DMX slot monitor, output color swatches, quick test buttons, and per-device Tuya connection badges.
- **Per-device persistent Tuya workers**: Each controller gets its own persistent TCP connection (`socketPersistent=True` + keep-alive heartbeats + auto-reconnect) and "latest frame wins" rate limiting, so one offline bulb never slows down the others.

---

## Requirements

- **grandMA3** with unlocked parameters (e.g., 2Port/4Port/8Port Node, Command Wing, or console) so sACN output is active.
- Tuya/SmartLife LAN credentials (`id`, `key`, `ip`, `ver`) exported once via [TinyTuya](https://github.com/jasonacox/tinytuya) (`snapshot.json` and/or `devices.json`).

---

## Quick Start (Windows)

1. Download `SmartLifeSACN.exe` from the **GitHub Actions** build artifacts (or build it locally — see below).
2. Double-click `SmartLifeSACN.exe`.
   - On first run, it opens the Web UI at `http://127.0.0.1:8080` and sits in the Windows system tray.
   - Config and logs are stored in `%APPDATA%\SmartLifeSACN\` (no admin rights needed).
3. In the **Devices & Import** tab, drop your TinyTuya `snapshot.json` (and optionally `devices.json`).
4. In the **DMX Patch & Monitor** tab, click **Auto-Patch All Devices** (or assign universes/addresses manually).
5. In **Settings**, enable **Start automatically when Windows starts** if you want it running on every boot.

### grandMA3 sACN Unicast Setup

1. Patch matching fixtures in grandMA3 (`Dimmer + RGB` = 4 ch, `RGB` = 3 ch, `Dimmer + RGB + White/CCT` = 6 ch).
2. Open **Menu → Connector Configuration → DMX Protocols → sACN**.
3. Enable **sACN Output** and add a row:
   - **Mode**: `OutputUnicast`
   - **Destination IP**: `127.0.0.1` (if running on the same Windows PC as onPC) or the bridge PC’s LAN IP (set sACN Bind IP to `0.0.0.0` in Settings if remote).
   - **Local Universe / sACN Universe**: match the universe in the bridge’s DMX Patch tab.
4. Check the top-right badge in the Web UI — it will show active packets/sec from grandMA3.

---

## Running from Source / Development

```bash
# Using uv (recommended)
uv venv
uv pip install -e ".[dev]"
uv run smartlife-sacn --open

# Headless mode (no system tray)
uv run smartlife-sacn --no-tray --open
```

### Run Tests

```bash
uv run pytest -v
```

### Build Windows `.exe` Locally

On Windows:

```powershell
python -m pip install -e ".[dev]"
pyinstaller --clean --noconfirm packaging\SmartLifeSACN.spec
# Output: dist\SmartLifeSACN.exe
```

Or push to `main` / trigger the **Build & Test** workflow in GitHub Actions to download a freshly built `SmartLifeSACN.exe`.

---

## Fixture Modes

| Mode | Channels | Channel Layout |
|---|---|---|
| `dimmer_rgb` | 4 | `1: Dimmer`, `2: Red`, `3: Green`, `4: Blue` |
| `rgb` | 3 | `1: Red`, `2: Green`, `3: Blue` |
| `dimmer_rgb_cct` | 6 | `1: Dimmer`, `2: Red`, `3: Green`, `4: Blue`, `5: White`, `6: CCT (Warm→Cool)` |
