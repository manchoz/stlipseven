# StlipSeven

**StlipSeven** converts **Teenage Engineering TP-7** multitrack WAV recordings (local files or directly over USB) into **Ableton Live (`.als`)** and **Apple Logic Pro (`.logicx` / `.fcpxml` / `.tl`)** projects—keeping only tracks with audio.

## Key Features

- **12-Channel (48 kHz) & 6-Channel (96 kHz) Support**: Maps interleaved channels into 6 or 3 stereo pairs and filters out digital silence and faint analog input noise (configurable threshold, default `-70.0 dBFS`).
- **Automatic Tempo, Beat-Grid & Key Detection**: Detects BPM (`--bpm` to override), aligns all active tracks non-destructively to **Bar 1 Beat 1** (`--align-grid`), and detects musical key/scale (`-k` / `--key` to override).
- **Direct TP-7 USB Access**: Lists recordings, inspects remote WAV headers and peak levels without downloading (`tp7 inspect --peak`), and pulls recordings directly via USB MTP—automatically switching a TP-7 from USB Audio/MIDI mode to MTP on macOS.
- **Native DAW Projects**: Generates ready-to-open **Ableton Live** and **Apple Logic Pro** projects with stereo stems, BPM, key, track/clip colors, and cue markers.
- **Zero Python Dependencies**: Runs on Python 3.10+ standard library (`GPL-3.0-or-later`).

---

## Installation

### Using `uv` (recommended) or `pipx`
```bash
uv tool install -e .
# or: pipx install -e .
```

### Optional: TP-7 USB MTP Support (macOS)
```bash
brew install libmtp
```
*(Only needed when using `stlipseven tp7 ...` or `--from-tp7`.)*

---

## Quick Start

### 1. Convert a Local TP-7 WAV
```bash
# Generate both Ableton Live & Logic Pro projects (shorthand)
stlipseven recording.wav -o ./Projects

# OP-XY profile, detect tempo from Track 1, align to Bar 1 Beat 1, and open
stlipseven recording.wav --profile opxy --align-grid --open

# Ableton-only project with custom track names and manual BPM/key
stlipseven convert recording.wav --daw ableton --bpm 124 -k "F minor" \
  --track-name "1=OP-XY" --track-name "2=TX-6 Synth"
```

### 2. Work Directly with a Connected TP-7 (USB MTP)
```bash
# Check USB/MTP status & SysEx device info
stlipseven tp7 status

# List WAV recordings on the TP-7 (add -l for Format & BPM columns)
stlipseven tp7 list
stlipseven tp7 list -l --sort date --desc

# Inspect a remote WAV header + 1s audio peak scan without downloading
stlipseven tp7 inspect latest --peak

# Pull the latest TP-7 recording and create DAW projects directly
stlipseven convert --from-tp7 -o ./Projects
```

### 3. Inspect a Local WAV or Generate a Demo File
```bash
stlipseven inspect recording.wav
stlipseven demo-wav TP7_Demo.wav --duration 4.0 --active-pairs 1,3,5
```

---

## Built-in Help, Examples & Shell Completions

```bash
stlipseven examples            # Curated usage recipes (or filter: convert, tp7, daw, inspect, completions)
stlipseven help                # Extended recursive help for all commands (or: stlipseven help tp7)
stlipseven completions zsh     # Generate completions for bash, zsh, or fish
```

---

## Documentation & License

- **Architecture & Inner Workings**: [`ARCHITECTURE.md`](ARCHITECTURE.md)
- **Contributing & Development**: [`CONTRIBUTING.md`](CONTRIBUTING.md)
- **Agent / Binary Format Context**: [`AGENTS.md`](AGENTS.md)
- **License**: GNU General Public License v3.0 or later (`GPL-3.0-or-later`). See [`LICENSE`](LICENSE).
