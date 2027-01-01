# StlipSeven

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="stlipseven/ui/assets/logo-black.svg">
    <source media="(prefers-color-scheme: light)" srcset="stlipseven/ui/assets/logo-white.svg">
    <img alt="StlipSeven // Field — Archive Manager" src="stlipseven/ui/assets/logo-white.svg" width="840">
  </picture>
</p>

**StlipSeven** is a **field-recorder multitrack archive manager** for 12-channel (48 kHz = 6 stereo pairs) and 6-channel (96 kHz = 3 stereo pairs) multitrack sessions. It focuses on three core workflows:

1. **Analyze** multitrack recordings and archives (active stereo pairs, configurable silence gate, tempo/BPM anchor, musical key/scale, and cue markers).
2. **Archive, Repack & Restore Losslessly** across `.mka` (Matroska), `.tp7/` (FLAC/WAV.XZ bundle), `.wv` (WavPack), and `.wav` — including direct USB MTP access to TP-7 recorders.
3. **Extract Active Stereo Stems for `roughcut`** (`stlipseven extract`) producing sample-aligned 2-channel `.wav` stems alongside an atomic `stems.json` metadata sidecar.

Ableton Live (`.als`) and Apple Logic Pro (`.logicx` / `.fcpxml` / `.tl`) project generation remain available via the UI **`DAW Exporter`** dialog and `stlipseven legacy daw` (with `stlipseven convert` kept as a deprecated alias).

## Key Features

- **12-Channel (48 kHz) & 6-Channel (96 kHz) Analysis**: Maps interleaved channels into 6 or 3 stereo pairs, filters digital silence and analog noise floor via a configurable silence gate (default `-70.0 dBFS`), detects BPM from a selectable anchor track, and estimates musical key/scale (`-k` / `--key` to override).
- **Stem Extraction for `roughcut` (`stlipseven extract`)**: Extracts active 2-channel `.wav` stems plus a `stems.json` sidecar (BPM, key/confidence, cue markers, track names, and source archive metadata) directly from `.wav`, `.mka`, `.tp7/`, or `.wv` sources. Session archives (`.mka` carrying a `session.json` manifest) instead extract every logical track as a sample-exact stem with its real mono/stereo layout plus an explicitly versioned, session-aware `stems.json` — all tracks by default (silent tracks and an archived MIX included), `--active-only` to filter; that sidecar is not labeled as legacy-`roughcut` compatible.
- **Lossless Archiving, Repacking & Bit-Exact Restoration**: Archives local WAVs or TP-7 USB recordings (`stlipseven backup`, `stlipseven tp7 backup`), restores bit-identical interleaved multitrack `.wav` files (`stlipseven restore`; session archives restore as separate per-track WAVs), and translates losslessly between `.mka`, `.tp7/`, `.wv`, and `.wav` (`stlipseven repack`, with a zero-reencode fast path for `.tp7/` ↔ `.mka`). **Support boundary:** session archives (`.mka` carrying a `session.json` manifest) are not repackable in v1 — a session archive is already a single-file lossless `.mka`; use `stlipseven inspect`, `stlipseven restore`, or `stlipseven extract` on them instead.
- **Direct TP-7 USB / MTP Access**: Lists recordings, inspects remote WAV headers and peak levels without downloading (`tp7 inspect --peak`), pulls files, or backs up incrementally in a single MTP session—automatically switching a TP-7 from USB Audio/MIDI mode to MTP on macOS.
- **Field Desktop UI (`stlipseven-ui` / `stlipseven ui`)**: Optional `PyQt6` archive manager with System, **Field White**, and **Field Black** appearance, selectable fonts, **View → Appearance → Text Size** scaling (100/125/150/200%), and preserved window geometry. Its unified **2-mode workspace (`LIBRARY` | `TP-7 USB`)** supports a selected-row inspect icon and double-click preview, `DETAILS` columns, a repack-format dropdown immediately beside `REPACK`, a backup-format dropdown in Output settings, single-row Console actions, multi-select batch actions, dedicated confirmed `DELETE ORIGINALS`, per-file `REVIEW FAILURES` retry, and cooperative `STOP` for foreground work. Compact provides a resizable library-first split; Console keeps the analyzer beside the library.
- **Persistent Preferences & Home Defaults**: Library, stems, backup, and DAW output folders default to your home directory (`~`) and persist across CLI and UI sessions (`stlipseven config show | path | reset`, `--no-config` to bypass).
- **Zero Core Python Dependencies**: Core CLI and library run on the Python 3.10+ standard library (`GPL-3.0-or-later`); the desktop UI is an optional extra (`stlipseven[ui]`), and legacy DAW exporters are lazily imported only when invoked.

---

## Screenshots

| TP-7 USB Console Mode (Field White) | Library Compact Mode (Field Black) |
| :---: | :---: |
| ![StlipSeven Field Desktop UI — TP-7 USB Console mode in Field White](docs/screenshots/v2-tp7-white.png) | ![StlipSeven Field Desktop UI — Library Compact mode in Field Black](docs/screenshots/v2-archive-compact.png) |
| Remote USB/MTP recording list, backup format selector, remote inspection, and stereo LED meters. | Local archive browser with format badges, batch repack, and analyzer strips. |

*Screenshots illustrate the unified workspace; current builds use the `DETAILS`, adjacent repack and Output settings backup format selectors, dedicated-delete, and resizable Compact interactions described above.*

---

## Installation

### Native macOS App (`.dmg` / Homebrew Cask — no Python or Homebrew tools required)
Download `StlipSeven-<version>-macos-arm64.dmg` (Apple Silicon) from [GitHub Releases](https://github.com/manchoz/stlipseven/releases), drag **StlipSeven.app** into **Applications**, or install via Homebrew Cask:

```bash
brew tap manchoz/stlipseven https://github.com/manchoz/stlipseven
brew install --cask stlipseven
```

The standalone app bundles Python, PyQt6, `libmtp`, `mkvmerge`/`mkvextract`, `wavpack`/`wvunpack`, and `flac` inside `StlipSeven.app`, and shares one runtime for both the GUI and the `stlipseven` CLI (also installable from the app menu via **Install 'stlipseven' Command Line Tool…**). On macOS it stays alive when the window is closed (`Cmd+Q` to quit), prevents idle sleep during TP-7 transfers and batch repacks, sends native completion notifications, and includes **Check for Updates…** in the app menu.

> **Note:** Until Developer ID notarization is enabled, first-time DMG launches may require right-click → **Open** (or `xattr -dr com.apple.quarantine /Applications/StlipSeven.app`).

### Using `uv` (recommended) or `pipx`
```bash
# CLI & library only (zero external Python dependencies)
uv tool install -e .
# or: pipx install -e .

# CLI + Field Desktop UI (installs PyQt6 >= 6.6 + bundled Field fonts)
uv tool install -e ".[ui]"
# or: pipx install -e ".[ui]"
```

### Optional: TP-7 USB MTP Support (macOS, source/`uv` installs)
```bash
brew install libmtp
```
*(Already bundled in the `.dmg`/Cask. Only needed for source/`uv` installs when using `stlipseven tp7 ...` or `--from-tp7`.)*

### Optional: Matroska Single-File Backups (`.mka`, default when installed; source/`uv` installs)
```bash
brew install mkvtoolnix
```
*(Already bundled in the `.dmg`/Cask. Provides `mkvmerge` and `mkvextract`. When installed, `stlipseven backup` writes one `<name>.mka` file per recording—FLAC tracks plus `manifest.json`—which syncs cleanly through iCloud Drive. Without it the default falls back to `.tp7/` FLAC folder bundles. See [`docs/mka-format-spec.md`](docs/mka-format-spec.md) for the container specification.)*

### Optional: WavPack Lossless Archive Support (`.wv`, source/`uv` installs)
```bash
brew install wavpack
```
*(Already bundled in the `.dmg`/Cask. Provides `wavpack` and `wvunpack` for `.wv` archives (`--format wv`). Zero-dependency `.tp7/` FLAC bundles work out of the box on macOS via built-in `afconvert`.)*

*All external tools (`afconvert`, `flac`, `wavpack`, `mkvmerge`, …) are located via the bundled app, then `PATH`, then standard prefixes. Set `STLIPSEVEN_TOOL_PATH` to an `os.pathsep`-separated list of directories to restrict lookup to exactly those directories (a controlled tool search path, useful for packaging and CI).*

---

## Quick Start

### 1. Field Desktop UI & macOS App (`StlipSeven.app`)
*(Requires `stlipseven[ui]` — installed via `uv tool install -e ".[ui]"` or `uv sync --extra ui`.)*

On macOS, install **StlipSeven.app** into `~/Applications` for the split-T Field icon, native menu bar (`Cmd+O` / `Cmd+W` / `Cmd+Q`), `.wav`/`.mka`/`.tp7/`/`.wv` Dock drag-and-drop, and **Keep in Dock** support:
```bash
# Build, sign, and launch ~/Applications/StlipSeven.app
stlipseven install-app --launch

# Optional: install into /Applications instead, or remove later
stlipseven install-app --system
stlipseven install-app --uninstall
```

You can also launch the UI directly from the terminal:
```bash
# Quick launch from a local checkout (syncs PyQt6 once, then launches without re-syncing)
uv sync --extra ui
uv run --no-sync stlipseven ui

# Or in one command / via installed tool:
uv run --extra ui stlipseven ui
stlipseven-ui

# Open a recording directly in Field Black theme or start in TP-7 USB Compact mode
stlipseven ui recording.mka --theme black
stlipseven ui --compact --from-tp7 --profile opxy
```

Single-click selects recordings; the selected-row inspect icon, double-click, or `Ctrl+Space` previews a library recording or inspects the selected TP-7 recording. The icon sits at the end of RECORDING, appears only for one fully visible selected row, and is unavailable during foreground work. Starting a rescan or opening a recording clears the previous error message; if the new inspection fails, the last valid recording context remains available and the new error is shown. The `FORMAT` dropdown sits immediately beside `REPACK` in the library action bar; `BACKUP FORMAT` stays in TP-7 Output settings above the separate `STEMS OUTPUT` row. Console keeps the adjacent selector and commands on one row, while Compact wraps commands and scrolls the analyzer at its full content size. On macOS, the **Actions** menu exposes keyboard shortcuts for preview, stem extraction, repack, backup, and pull; **Help → Field Help & Shortcuts** lists them. On non-Cocoa platforms, the header provides font, theme, and text-size controls, with `Ctrl+Space` for preview, `Ctrl+T` for theme, and `Ctrl+1` for Compact/Console. While a scan, analysis, repack, or transfer is running, its active scan button becomes **STOP** and then **STOPPING…**. Cancellation is cooperative at a safe transfer boundary—normally between files or 1 MiB chunks; a fallback driver/process transaction may finish first. On cancellation, completed files and pre-existing destinations are kept, and only incomplete staging downloads are removed. Arming **DELETE ORIGINALS** never deletes immediately—**REPACK** asks for confirmation and deletes an original only after its replacement verifies. After a batch with errors, **REVIEW FAILURES (N)** lists every failed path and reason and retries only those files with the original settings.

### 2. Inspect & Extract Stems for `roughcut`
```bash
# Inspect any recording or archive directly (bare path defaults to `inspect`)
stlipseven recording.mka
stlipseven inspect recording.wav --profile opxy --json

# Extract active 2-ch WAV stems + stems.json sidecar for roughcut
stlipseven extract recording.mka -o ./Stems

# Extract with OP-XY track names, custom BPM/key, and a custom session folder name
stlipseven extract recording.wav --profile opxy --bpm 124 -k "F minor" \
  --track-name "1=OP-XY" --track-name "2=TX-6 Synth" -n "Live_Jam_01" -o ./Stems
```

### 3. Lossless Backup, Repack & Bit-Exact Restore
```bash
# Archive a local WAV (.mka by default with MKVToolNix; --format flac for .tp7/, --format wv for WavPack)
stlipseven backup recording.wav -o ./Backups
stlipseven backup recording.wav --format wv -o ./Backups

# Translate losslessly between .mka, .tp7/ (flac), .wv, and .wav (zero-reencode fast path for .tp7/ <-> .mka)
# (v1 boundary: session archives are refused by repack — use inspect/restore/extract on them)
stlipseven repack ./Backups --from flac --to mka --delete-source

# Restore any .mka, .tp7/, or .wv archive bit-identically back to multitrack .wav
# (session archives instead restore as one separate WAV per logical track)
stlipseven restore ./Backups/recording.mka -o restored.wav

# Generate a synthetic 12-channel 24-bit/48kHz demo WAV for testing
stlipseven demo-wav TP7_Demo.wav --duration 4.0 --active-pairs 1,3,5
```

Existing targets are never silently overwritten: `backup` and `repack` skip up-to-date targets and refuse foreign or non-matching files at the target path, and `restore` refuses to overwrite an existing output file. Pass `--force` to any of the three to explicitly override the refusal.

### 4. Direct TP-7 USB / MTP Workflow
```bash
# Check USB/MTP status & SysEx device info
stlipseven tp7 status

# List WAV recordings on the TP-7 (add -l for Format & BPM columns)
stlipseven tp7 list
stlipseven tp7 list -l --sort date --desc

# Inspect a remote WAV header + 1s audio peak scan without downloading
stlipseven tp7 inspect latest --peak

# Download a recording by File ID or back up all TP-7 recordings incrementally in one MTP session
stlipseven tp7 pull 2 -o ./Recordings
stlipseven tp7 backup -o ./Backups
stlipseven tp7 backup latest -o ./Backups
```
*(`pull` / **`PULL`** downloads raw multitrack `.wav` files as-is; `backup` / **`BACKUP SELECTED`** / **`BACKUP ALL`** encodes lossless archives in `.mka`, `.tp7/`, or `.wv` — selectable via the **`BACKUP FORMAT`** dropdown in Output settings or `--format` on the CLI — and skips recordings already backed up.)*

### 5. DAW Export (Ableton Live & Logic Pro — Legacy)
```bash
# Generate both Ableton Live (.als) & Logic Pro (.logicx / .fcpxml / .tl) projects
stlipseven legacy daw recording.mka -o ./Projects

# OP-XY profile, detect tempo from Track 1, align clips to Bar 1 Beat 1, and open
stlipseven legacy daw recording.wav --profile opxy --align-grid --open

# Deprecated alias (prints a deprecation notice on stderr)
stlipseven convert recording.wav --daw ableton -o ./Projects
```
*(In the Field UI, click **`DAW Exporter`** in the bottom-right footer or choose **File → DAW Exporter...**.)*

### 6. Session Archives from Independent Field-Recorder WAVs
Field recorders such as the Tascam Portacapture X8 write one WAV per track (`<prefix>_<N>.WAV` mono, `<prefix>_<N>-<M>.WAV` stereo-linked pairs, `<prefix>_MIX.WAV` mix). `session create` detects the layout **per folder**: a folder containing any X8-style file groups its files by prefix (X8 mode); any other folder ingests **every WAV** as **one session project named after the folder** — a leading `<number>_` token claims that track number (any positive integer, e.g. `01_Kick.wav` or `150_Room.wav`), and files without one append after the highest claimed number in sorted filename order. Each file is one logical track (mono/stereo taken from the file itself, named `Track N (Name)`); track numbers must be positive and unique per project, and signed or empty number claims fail closed with an error. It validates topology/formats/alignment and shows a reviewable JSON plan before anything is written. In X8-mode folders, files matching no known prefix are listed as unrecognized and are never archived silently.

```bash
# Discover projects and review the plan (writes nothing without approval)
stlipseven session create ./Recordings

# Review with an explicit output directory, then approve interactively ([y/N])
stlipseven session create ./Recordings -o ./Backups

# Automation: accept the displayed plan and create archives non-interactively
stlipseven session create ./Recordings --yes

# Reviewed edits: open the plan in $EDITOR, revalidate, then confirm;
# correct track selection/names, MIX inclusion, output paths, or set the
# explicit common-start override / originator reclassification when the
# recorder left BWF timing or originator metadata unset or conflicting
stlipseven session create ./Recordings --edit

# Audit: preserve the final approved plan (including all edits) as JSON
stlipseven session create ./Recordings --yes --plan-out ./Backups/260924_0038.plan.json

# Creation-time analysis settings: silence threshold for active-track
# classification, and an explicit tempo track (default: lowest-numbered active
# non-MIX track; an explicit missing, silent, or non-positive choice fails creation)
stlipseven session create ./Recordings --yes --threshold-db -60 --tempo-track 2

# Inspect a session archive (read-only; dispatched by its session.json manifest)
stlipseven inspect ./Backups/260924_0038.mka

# Inspect under a different silence threshold: active/inactive flags are
# re-derived from the cached measurements; the archive is never rewritten
stlipseven inspect ./Backups/260924_0038.mka --threshold-db -50

# Restore a session archive as one separate WAV per logical track
# (default: a new ./Backups/260924_0038_restored/ directory; -o honors an explicit directory)
stlipseven restore ./Backups/260924_0038.mka

# Extract every logical track as a sample-exact stem + versioned session-aware
# stems.json (all tracks by default: silent tracks and an archived MIX included)
stlipseven extract ./Backups/260924_0038.mka -o ./Stems

# Extract only the active tracks from a session archive
stlipseven extract ./Backups/260924_0038.mka -o ./Stems --active-only
```
Approval creates one lossless `.mka` session archive per project (requires MKVToolNix): each source WAV becomes one Matroska track with its real mono/stereo channel count, and a versioned `session.json` attachment preserves logical track identity, per-track payload hashes, BWF timing, and raw `bext`/cue/LIST/ACID metadata. Schema v3 archives also cache creation-time analysis: threshold-independent per-track peak/RMS/digital-zero measurements plus session BPM/key results labeled with their settings (creation threshold and tempo-track choice). Tempo analysis uses the lowest-numbered active non-MIX logical track by default (`--tempo-track N` selects explicitly; a missing, silent, or non-positive explicit choice fails creation), and key analysis aggregates all active non-MIX tracks (an archived MIX is excluded); all-silent sessions stay valid with null BPM/key. `inspect` derives each track's active/inactive state under the current `--threshold-db` from those cached measurements — read-only, no re-analysis, archive bytes untouched — and labels the cached BPM/key with their creation settings. Non-TTY runs without `--yes`, rejection, and validation failures write nothing; existing archives are never overwritten. After approval, every selected project is preflighted before the first archive write — an output collision, stale or invalid selected input, or an unavailable required tool in any project blocks all archive writes for that invocation — and each archive is then committed atomically and independently: a later failure keeps earlier completed archives present and valid, discards only the failed archive's temporary output, and is reported as an honest partial failure naming the affected project. `--edit` (interactive TTY only, mutually exclusive with `--yes`) opens the displayed plan in `$EDITOR` within the same invocation; the edited plan is revalidated against fresh source reads (fingerprints, topology, formats, alignment, output collisions) before confirmation, so stale or unsafe edits fail closed with no writes. The per-project `convention` field (`x8`/`numbered`) must match fresh per-folder discovery, so convention flips in edited plans are rejected. Missing BWF timing with equal frame counts is approvable only through the explicit `common_start_override`, and conflicting/missing BWF originators only through an explicit `originator_classification`; recorder-state exclusions remain enforced. `--plan-out PATH` writes the final approved plan (including all edits) as JSON for audit — only after approval, atomically, and never overwriting an existing file. `restore` recognizes a session archive by its `session.json` manifest and rebuilds each logical track as a separate source-like WAV (silent tracks and MIX included, mono/stereo preserved, metadata recreated, payloads verified sample-for-sample against the manifest); existing files are never overwritten and failures leave no partial outputs. `extract` recognizes a session archive the same way and writes one sample-exact stem per logical track (real mono/stereo layout, sanitized logical track names, all tracks by default, `--active-only` to filter) plus an explicitly versioned, session-aware `stems.json` (schema `stlipseven.stems` v2) recording track IDs, layouts, filenames, and active states — not labeled as legacy-`roughcut` compatible. **v1 support boundary:** `repack` refuses session archives (a session archive is already a single-file lossless `.mka`) and directory repack scans skip them — use `inspect`, `restore`, or `extract` on session archives instead.

---

## Persistent Configuration, Help & Shell Completions

```bash
stlipseven config show         # Show active configuration (or: config path, config reset)
stlipseven examples            # Curated usage recipes (topics: extract, backup, inspect, tp7, session, ui, config, completions, legacy)
stlipseven help                # Extended recursive help for all commands (or: stlipseven help extract, stlipseven help tp7)
stlipseven completions zsh     # Generate completions for bash, zsh, or fish
```

---

## Disclaimer & Trademarks

StlipSeven is an independent, unofficial open-source project and is **not** affiliated with, endorsed by, sponsored by, or connected to **Teenage Engineering AB**, **Ableton AG**, or **Apple Inc.**

- *Teenage Engineering*, *TP-7*, *TX-6*, *OP-XY*, and *Field Kit* are trademarks or registered trademarks of Teenage Engineering AB. References to these products are solely for compatibility and interoperability.
- *Ableton* and *Ableton Live* are trademarks or registered trademarks of Ableton AG.
- *Apple*, *Logic Pro*, *Final Cut Pro*, *macOS*, *Finder*, *iCloud Drive*, and *SF Mono* are trademarks or registered trademarks of Apple Inc.
- All other product names and trademarks remain the property of their respective owners.

## Documentation & License

- **Architecture & Inner Workings**: [`ARCHITECTURE.md`](ARCHITECTURE.md)
- **Contributing & Development**: [`CONTRIBUTING.md`](CONTRIBUTING.md)
- **Agent / Binary Format Context**: [`AGENTS.md`](AGENTS.md)
- **License**: GNU General Public License v3.0 or later (`GPL-3.0-or-later`). See [`LICENSE`](LICENSE).
