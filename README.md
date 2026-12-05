# StlipSeven

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="stlipseven/ui/assets/logo-black.svg">
    <source media="(prefers-color-scheme: light)" srcset="stlipseven/ui/assets/logo-white.svg">
    <img alt="StlipSeven // Field" src="stlipseven/ui/assets/logo-white.svg" width="840">
  </picture>
</p>

**StlipSeven** converts **Teenage Engineering TP-7** multitrack WAV recordings (local files, lossless archives, or directly over USB) into **Ableton Live (`.als`)** and **Apple Logic Pro (`.logicx` / `.fcpxml` / `.tl`)** projects—keeping only tracks with audio—and provides lossless multitrack archiving and restoration.

## Key Features

- **12-Channel (48 kHz) & 6-Channel (96 kHz) Support**: Maps interleaved channels into 6 or 3 stereo pairs and filters out digital silence and faint analog input noise (configurable threshold, default `-70.0 dBFS`).
- **Automatic Tempo, Beat-Grid & Key Detection**: Detects BPM (`--bpm` to override), aligns all active tracks non-destructively to **Bar 1 Beat 1** (`--align-grid`), and detects musical key/scale (`-k` / `--key` to override).
- **Direct TP-7 USB Access**: Lists recordings, inspects remote WAV headers and peak levels without downloading (`tp7 inspect --peak`), pulls recordings, or backs them up directly via USB MTP—automatically switching a TP-7 from USB Audio/MIDI mode to MTP on macOS.
- **Lossless Multitrack Backup, Restore & Repack (`.mka` Matroska, `.tp7/` FLAC & `.wv` WavPack)**: Archives local WAVs or TP-7 USB recordings (`stlipseven backup`, `stlipseven tp7 backup`), restores bit-exact interleaved multitrack `.wav` files (`stlipseven restore`), translates losslessly between `.mka`, `.tp7/`, `.wv`, and `.wav` (`stlipseven repack`, with a zero-reencode fast path for `.tp7/` ↔ `.mka`), and inspects or converts directly from `.mka`, `.tp7/` and `.wv` archives without manual decompression.
- **Native DAW Projects**: Generates ready-to-open **Ableton Live** and **Apple Logic Pro** projects with stereo stems, BPM, key, track/clip colors, and cue markers.
- **Teenage Engineering Field Desktop UI (`stlipseven-ui` / `stlipseven ui`)**: Optional `PyQt6` desktop app styled after the TP-7 and TX-6 in **Field White** and **Field Black** themes, featuring Two-Deck Console and Compact Strip layouts, three source views (`CONVERT` with `BROWSE TRACK` for `.wav`/`.mka`/`.tp7/`/`.wv`, `TP-7 USB`, and `BACKUP`), 6-channel TX-6 LED Peak/RMS meters with draggable threshold, motorized TP-7 reels and blinking USB activity LED, Standard 4-column and `EXT` 7-column Extended List View with typed column sorting and multi-selection (`BACKUP SELECTED` / `BACKUP ALL TP-7`), recessed OLED status bar with live `MB / MB` scan/transfer progress, and a header font selector (`Aa`) with bundled SIL OFL 1.1 `Source Code Pro` and macOS `SF Mono` support.
- **Persistent Preferences & Home Defaults**: Output folders (`convert`, `backup`, `tp7 pull`, `tp7 backup`) and Field UI file dialogs default to your home directory (`~`) and persist chosen directories, theme, layout, and workflow options across CLI and UI sessions (`stlipseven config show | path | reset`, `--no-config` to bypass).
- **Zero Core Python Dependencies**: Core CLI and library run on Python 3.10+ standard library (`GPL-3.0-or-later`); the desktop UI is an optional extra (`stlipseven[ui]`).

---

## Installation

### Using `uv` (recommended) or `pipx`
```bash
# CLI & library only (zero external Python dependencies)
uv tool install -e .
# or: pipx install -e .

# CLI + Field Desktop UI (installs PyQt6 >= 6.6 + bundled Field fonts)
uv tool install -e ".[ui]"
# or: pipx install -e ".[ui]"
```

### Optional: TP-7 USB MTP Support (macOS)
```bash
brew install libmtp
```
*(Only needed when using `stlipseven tp7 ...` or `--from-tp7`.)*

### Optional: Matroska Single-File Backups (`.mka`, default when installed)

```bash
brew install mkvtoolnix
```

*(Provides `mkvmerge` and `mkvextract`. When installed, `stlipseven backup` writes one `<name>.mka` file per recording (FLAC tracks plus the metadata manifest), which syncs cleanly through iCloud Drive. Without it the default falls back to the `.tp7/` FLAC folder bundle; existing `.tp7/` and `.wv` backups remain readable. See [`docs/mka-format-spec.md`](docs/mka-format-spec.md) for the container specification.)*

### Optional: WavPack Lossless Archive Support (`.wv`)
```bash
brew install wavpack
```
*(Provides `wavpack` and `wvunpack`, needed only when archiving, inspecting, converting, or restoring single-file `.wv` backups (`--format wv`). Zero-dependency `.tp7/` FLAC bundles work out of the box on macOS via built-in `afconvert`.)*

---

## Quick Start

### 1. Field Desktop UI & macOS App (`StlipSeven.app`)
*(Requires `stlipseven[ui]` — installed via `uv tool install -e ".[ui]"` or `uv sync --extra ui`.)*

On macOS, install **StlipSeven.app** into `~/Applications` so it has its own Field icon, native menu bar (`Cmd+O` / `Cmd+W` / `Cmd+Q`), `.wav`/`.mka`/`.tp7/`/`.wv` Dock drag-and-drop, and **Keep in Dock** support:
```bash
# Build, sign, and launch ~/Applications/StlipSeven.app
stlipseven install-app --launch

# Optional: install into /Applications instead, or remove later
stlipseven install-app --system
stlipseven install-app --uninstall
```
Once open, right-click the **StlipSeven** icon in the macOS Dock → **Options → Keep in Dock** to pin it permanently.

You can also launch the UI directly from the terminal:
```bash
# Open the Field White console UI (or run via subcommand)
stlipseven-ui
stlipseven ui

# Open in Field Black Compact Strip mode connected directly to TP-7 USB with OP-XY names
stlipseven ui --theme black --compact --from-tp7 --profile opxy

# Pre-load a local WAV with custom threshold, DAW target, and output directory
stlipseven-ui recording.wav -t -65 --daw ableton -o ./Projects
```

<table>
  <tr>
    <td align="center">
      <img src="docs/screenshots/console-white.png" alt="StlipSeven Field White Console (CONVERT)" width="520"><br>
      <sub><b>Field White — Console (<code>CONVERT</code>)</b></sub>
    </td>
    <td align="center">
      <img src="docs/screenshots/tp7-usb-white.png" alt="StlipSeven Field White TP-7 USB" width="520"><br>
      <sub><b>Field White — <code>TP-7 USB</code></b></sub>
    </td>
  </tr>
  <tr>
    <td align="center">
      <img src="docs/screenshots/backup-black.png" alt="StlipSeven Field Black Backup & Restore" width="520"><br>
      <sub><b>Field Black — <code>BACKUP</code> &amp; Restore</b></sub>
    </td>
    <td align="center">
      <img src="docs/screenshots/compact-black.png" alt="StlipSeven Field Black Compact Strip" width="230"><br>
      <sub><b>Field Black — Compact Strip</b></sub>
    </td>
  </tr>
</table>

### 2. Convert a Local TP-7 WAV
```bash
# Generate both Ableton Live & Logic Pro projects (shorthand)
stlipseven recording.wav -o ./Projects

# OP-XY profile, detect tempo from Track 1, align to Bar 1 Beat 1, and open
stlipseven recording.wav --profile opxy --align-grid --open

# Ableton-only project with custom track names and manual BPM/key
stlipseven convert recording.wav --daw ableton --bpm 124 -k "F minor" \
  --track-name "1=OP-XY" --track-name "2=TX-6 Synth"
```

### 3. Work Directly with a Connected TP-7 (USB MTP)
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

# Losslessly back up TP-7 recordings (.mka by default with MKVToolNix, --format flac for .tp7/, or --format wv)
stlipseven tp7 backup -o ./Backups
stlipseven tp7 backup latest -o ./Backups
```

### 4. Inspect, Back Up, Restore, or Generate a Demo File
```bash
# Inspect channel activity & metadata on a WAV, .mka, .tp7/ backup, or .wv archive
stlipseven inspect recording.wav
stlipseven inspect ./Backups/recording.mka

# Losslessly archive a local WAV (single .mka by default with MKVToolNix; --format flac for a .tp7/ bundle, --format wv for WavPack)
stlipseven backup recording.wav -o ./Backups
stlipseven backup recording.wav --format wv -o ./Backups
stlipseven restore ./Backups/recording.mka -o restored.wav
stlipseven repack ./Backups --from flac --to mka --delete-source

# Convert directly from a .mka, .tp7/ backup or .wv archive into DAW projects
stlipseven convert ./Backups/recording.mka -o ./Projects

# Generate a synthetic TP-7 multitrack demo WAV
stlipseven demo-wav TP7_Demo.wav --duration 4.0 --active-pairs 1,3,5
```

---

## Persistent Configuration, Help & Shell Completions

```bash
stlipseven config show         # Show active configuration (or: config path, config reset)
stlipseven examples            # Curated usage recipes (or filter: convert, tp7, backup, daw, inspect, ui, config, completions)
stlipseven help                # Extended recursive help for all commands (or: stlipseven help tp7, stlipseven help ui)
stlipseven completions zsh     # Generate completions for bash, zsh, or fish
```

---

## Documentation & License

- **Architecture & Inner Workings**: [`ARCHITECTURE.md`](ARCHITECTURE.md)
- **Contributing & Development**: [`CONTRIBUTING.md`](CONTRIBUTING.md)
- **Agent / Binary Format Context**: [`AGENTS.md`](AGENTS.md)
- **License**: GNU General Public License v3.0 or later (`GPL-3.0-or-later`). See [`LICENSE`](LICENSE).
