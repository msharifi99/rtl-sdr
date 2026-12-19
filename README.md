# AETHER — signals observatory

See and hear the invisible radio world around you with an RTL-SDR Blog V4 (Lite).

- **Radio**: live spectrum + waterfall, click a signal to listen (WFM/NFM/AM), seek between stations, RDS station names and song titles, EU band presets, software AGC.
- **ATC**: scans many airband channels at once, removes hiss, live on-device transcript, log with replay.
- **Sky**: live ADS-B radar of aircraft overhead (1090 MHz), trails coloured by altitude, route + aircraft photo lookup (adsbdb.com), emergency squawk alerts.
- **Satellites**: predicts passes of the Meteor-M weather satellites, records them by itself with SatDump and shows the decoded images.

## Prerequisites
- **Windows** or **macOS** with **Python 3.11+** on `PATH`
- **RTL-SDR Blog V4 (Lite)** dongle (optional — demo mode works without hardware)
- **Windows driver:** WinUSB installed on `"Bulk-In, Interface (Interface 0)"` via [Zadig](https://zadig.akeo.ie/). Only one program can use the dongle at a time, so close SDR# (or any other SDR app) first.
- **macOS driver:** install `librtlsdr` via Homebrew (`brew install librtlsdr`). Note that the bundled `bin/*.exe` tools (used for `rtl_adsb.exe` and Windows SatDump) are Windows binaries; Radio and demo mode work on macOS.

## Run

### Quick start (recommended)
The run script creates `.venv`, installs `requirements.txt` on first run, starts the server, and opens your browser:

**Windows (PowerShell):**
```powershell
.\run.ps1              # real dongle (falls back to simulator if unavailable)
.\run.ps1 -Demo        # simulator only (no hardware needed)
.\run.ps1 -Port 8080   # custom port (default: 8073)
```

**macOS:**
```bash
chmod +x run.sh        # first time only
./run.sh               # real dongle (falls back to simulator if unavailable)
./run.sh --demo        # simulator only (no hardware needed)
./run.sh --port 8080   # custom port (default: 8073)
```
(`run.sh` automatically skips `nvidia-cublas-cu12` on macOS since CUDA isn't available there.)

### Manual setup
```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m server          # real dongle (falls back to simulator)
.venv\Scripts\python -m server --demo   # simulator only
```

Available flags for `python -m server`:
- `--demo` — force the simulator
- `--port <port>` — HTTP port (default: `8073`)
- `--host <host>` — bind address (default: `127.0.0.1`)

Then open http://127.0.0.1:8073. Press `?` for keyboard shortcuts.

> The first ATC scan downloads a 3 GB speech model from Hugging Face; after that, transcription works offline.

## Satellite images
Needs [SatDump](https://github.com/SatDump/SatDump/releases) 1.2.2: unzip `SatDump-Windows_x64_Portable.zip` into `bin\satdump`, then copy `bin\rtlsdr.dll` over the one in there (it is the driver that knows the V4 Lite).

Set your location, leave AETHER running on the Satellites tab, and keep the PC awake: passes above the minimum height are recorded automatically. The dongle is free for other programs between passes.

Antenna: 137 MHz needs two arms of about 53 cm each (not the 6.9 cm used for planes), spread 120° apart, lying flat, pointing north-south, outdoors with open sky. Judge it on a Meteor-M N2-4 pass above 40°: N2-3's own antenna did not unfold properly, so it is often weak. The SNR reads exactly 0 when nothing is received; images start at about 3 dB.

Everything is kept in `captures\<date>_<satellite>\` (images in `MSU-MR`) until you delete it. An interrupted recording is decoded the next time you open the tab.

## Tests
```powershell
.venv\Scripts\python -m tests
```

Layout: `server/` (Python backend), `web/` (UI, no build step), `bin/` (RTL-SDR Blog x64 driver tools), `PROTOCOL.md` (backend ↔ UI contract).

Tip: planes are much easier to hear with the antenna near a window, and the stock dipole works better shortened to about 6.9 cm per element for 1090 MHz.
