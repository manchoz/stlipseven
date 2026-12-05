# StlipSeven Architecture & Inner Workings

Technical overview of how StlipSeven parses TP-7 multitrack recordings, analyzes audio, talks to TP-7 hardware over USB, and generates Ableton Live and Apple Logic Pro projects using only the Python 3.10+ standard library (plus optional OS/C libraries via `ctypes`).

For user quick start, see [`README.md`](README.md). For developer setup, see [`CONTRIBUTING.md`](CONTRIBUTING.md). For byte-level format invariants, see [`AGENTS.md`](AGENTS.md).

---

## 1. Module Overview

- [`stlipseven/core.py`](stlipseven/core.py) — High-level orchestration API (`analyze_tp7_wav`, `extract_active_stereo_pairs`, `create_projects_from_wav`, `create_projects_from_tp7`) shared by the CLI and the Field Desktop UI; also converts `.mka`, `.tp7/`, and `.wv` backups directly and cleans stale `.wav` stems in existing Ableton `Samples/Imported` folders before re-extracting.
- [`stlipseven/config.py`](stlipseven/config.py) — Persistent stdlib JSON preferences (`StlipSevenConfig`, `get_config_path`, `load_config`, `save_config`, `reset_config`) shared by CLI and Field UI with `Path.home()` defaults and atomic `os.replace` writes.
- [`stlipseven/audio.py`](stlipseven/audio.py) — WAV/RF64/BW64 parser, `mmap` + `vDSP` level analysis, tempo/beat-offset/key detection, and APFS-aware stereo stem extraction.
- [`stlipseven/backup.py`](stlipseven/backup.py) — Lossless multitrack archiving & restoration (`.tp7/` per-pair FLAC bundles + `manifest.json`, single-file `.mka` Matroska archives, and `.wv` WavPack archives) with direct archive analysis (`load_analysis_from_tp7_backup`) and stem extraction (`extract_stems_from_tp7_backup`).
- [`stlipseven/ableton.py`](stlipseven/ableton.py) — Ableton Live `.als` (gzipped XML) generator.
- [`stlipseven/logic.py`](stlipseven/logic.py) — Apple Logic Pro `.logicx` bundle (`ProjectData` binary patcher + `MetaData.plist`), `.fcpxml`, and `.tl` generator.
- [`stlipseven/midi.py`](stlipseven/midi.py) & [`stlipseven/mtp.py`](stlipseven/mtp.py) — TP-7 USB detection, CoreMIDI SysEx Audio/MIDI → MTP switching, and single-session uncached `libmtp.dylib` access (list, inspect, pull, and backup).
- [`stlipseven/cli.py`](stlipseven/cli.py) & [`stlipseven/completions.py`](stlipseven/completions.py) — CLI subcommands and `bash`/`zsh`/`fish` completion generator.
- [`stlipseven/macos_app.py`](stlipseven/macos_app.py) — macOS `.app` bundle generator & installer (`stlipseven install-app`) writing `Info.plist`, `stlipseven.icns`, document-type associations (`.wav`, `.tp7`, `.wv`, `.mka`), and a compiled Mach-O launcher (`dlopen` + `Py_BytesMain` with `execv` fallback) + ad-hoc `codesign`.
- [`stlipseven/ui/`](stlipseven/ui/) — Optional PyQt6 Teenage Engineering Field desktop UI (`__init__.py`, `__main__.py`, `contract.py`, `controller.py`, `theme.py`, `icons.py`, `widgets.py`, `app.py`, bundled SIL OFL 1.1 `fonts/`, and SVG/`.icns` `assets/`).

---

## 2. Audio Parsing, Analysis & Stem Extraction (`stlipseven/audio.py`)

### Supported Formats & Chunks
- Supports **12-channel (48 kHz = 6 stereo pairs)** and **6-channel (96 kHz = 3 stereo pairs)** interleaved recordings.
- Parses **16/24/32-bit PCM**, **32-bit IEEE Float**, `WAVE_FORMAT_EXTENSIBLE`, and **RF64 / BW64** (`ds64` 64-bit sizes for files > 4 GiB).
- Extracts BWF `bext` metadata, `acid` tempo/root tags, and RIFF `cue ` markers.

### Silence Filtering & Hardware Acceleration
- Streams via `mmap` and measures Peak and RMS in `dBFS` per stereo pair.
- On macOS (`darwin` little-endian), loads `/System/Library/Frameworks/Accelerate.framework/Accelerate` (`vDSP`) via `ctypes` for SIMD Peak/RMS computation, falling back to pure-Python `array` math on other platforms.
- Distinguishes digital zero (`0`) and faint analog input noise from active tracks (configurable threshold, default `-70.0 dBFS`). Only active stereo pairs are extracted as 2-channel `.wav` stems.
- On APFS volumes, `fast_copy_or_clone` uses `libSystem` `clonefile(2)` for zero-copy stem cloning when applicable.

### Tempo, Beat-Grid Alignment & Key Detection
- **Tempo (`--tempo-track`, `--bpm`, `--profile`)**: Defaults to **Track 1 (`Ch 1–2`)** when active (matching `--profile opxy` where Track 1 is `OP-XY Submix (Drums/Bass/Keys)`), or any chosen stereo pair (`1..6`). Uses multi-window onset novelty + comb autocorrelation, falling back to the first active pair or embedded `acid` BPM.
- **Beat-Grid Alignment (`--align-grid`)**: Analyzes the anchor track with a 128-sample hop RMS onset envelope, folds onsets modulo `60.0 / BPM` to lock beat phase, and computes a shared beat start offset `t0`. This offset is applied **non-destructively** to every active track so multi-track phase stays sample-locked without trimming the extracted `.wav` stems on disk.
- **Key Detection (`-k` / `--key`)**: Computes multi-window downsampled (~6 kHz) Goertzel chromagrams (`A1`–`C6`) across all active channels and correlates against Krumhansl-Schmuckler major/minor profiles, reporting key and confidence (e.g. `C# minor (85%)`).

---

## 3. DAW Project Generation

### Ableton Live (`stlipseven/ableton.py`)
- Clones `DefaultLiveSet.als` from an installed Ableton Live app on macOS when present, or falls back to `_build_fallback_liveset_root`.
- Remaps all `AutomationTarget` / `ModulationTarget` / `Pointee` IDs across cloned `<AudioTrack>` elements below `<NextPointeeId>` to guarantee unique IDs.
- Writes `<Tempo/Manual>`, Tempo `<AutomationEnvelope>` `<FloatEvent>` values, and `<Scenes/Scene/Tempo>`.
- Writes `<ScaleInformation>` (`Root` `0..11`, `Name` `0=major`/`1=minor`) and `<InKey Value="true" />` globally and per `<AudioClip>`.
- Applies distinct randomized palette colors (`0..69`) symmetrically to `<AudioTrack>` and `<AudioClip>`, maps stereo inputs (`1/2`..`11/12`), places clips in Arrangement View and Session View Scene 1, writes `<Locator>` markers from TP-7 cue points, and applies `--align-grid` via `<WarpMarker Id="0" SecTime="<t0>" BeatTime="0" />` and `<LoopStart>` / `<HiddenLoopStart>`.

### Apple Logic Pro (`stlipseven/logic.py`)
- Clones `05 Multi-Track Stereo Production.logicx` from an installed Logic Pro app on macOS (or uses a built-in template) and patches `Alternatives/000/ProjectData` and `MetaData.plist`.
- Preserves the 24-byte `ProjectData` header, reversed 4-byte chunk tags (`gnoS`/`Song`, `OCuA`/`AuCO`, `UCuA`/`AuCU`, `ivnE`/`Envi`, `qeSM`/`MSeq`, `karT`/`Trak`, `qSvE`/`EvSq`, `lFuA`/`AuFl`, `gRuA`/`AuRg`), and `AuCO[-48:]` ↔ `Envi[-16:]` UUID bindings.
- Writes BPM (`Song` + Tempo `EvSq`), musical key (`SongKey`/`SongGenderKey`/`SignatureKey` in `MetaData.plist`, `Song` `+179/+879`, Signature `EvSq`), distinct track/region colors (`Envi +155`, `AuRg +3`), and non-destructive `--align-grid` frame offsets (`AuRg head[6]` start frame and `head[22]` frame length).
- Also exports `<Name>.fcpxml` (Final Cut Pro XML v1.8) and `<Name>.tl` (OpenTL) multi-lane timelines.

---

## 4. Lossless Multitrack Archiving & Restoration (`stlipseven/backup.py`)

- **`.tp7/` Bundle Format (`--format flac`)**: Encodes each active stereo pair to lossless `.flac` via macOS built-in `/usr/bin/afconvert` (16/24-bit PCM), `flac` CLI (32-bit PCM), or stdlib `lzma` (`.wav.xz`) fallback (32-bit IEEE float or systems without `afconvert`/`flac`), omitting silent tracks by default (override with `--include-silent`). Writes `manifest.json` (`BACKUP_FORMAT_VERSION = 1`) capturing channel count, bit depth, sample rate, pair activity/levels, `bext`/`acid`/`cue ` metadata, and original RIFF header/trailer chunks so `restore_backup()` reconstructs a bit-identical interleaved multitrack `.wav` (zero-filling omitted silent channels).
- **`.mka` Matroska Format (`--format mka`, default when MKVToolNix is installed)**: One file per recording (full specification in [`docs/mka-format-spec.md`](docs/mka-format-spec.md)). `mkvmerge` muxes the per-pair stems (FLAC, or native PCM tracks when FLAC cannot hold the data) in ascending `pair_index` order, with the unchanged `manifest.json` attached (`--attach-file`); track names are the pair names. Reads use a stdlib EBML scan (`_read_mka_attachment`) for the manifest (so `inspect`/analysis need no tools), and `mkvextract` (`_unpack_mka_stems`) maps the Nth audio track to the Nth manifest pair that has a stem, writing temp stems under their `flac_filename` names so the existing folder-bundle restore/extract code runs unchanged. All-silent recordings fall back to a stem-less `.tp7/` bundle because Matroska needs a track.
- **`.wv` WavPack Format (`--format wv`) & Direct DAW Integration**: Archives multitrack recordings into a single lossless `.wv` file via `wavpack -y -q -h -x1` / `wvunpack`. `load_analysis_from_tp7_backup()` and `extract_stems_from_tp7_backup()` allow `inspect`, `convert`, and the Field UI `CONVERT` view to analyze and extract stems directly from `.mka`, `.tp7/`, and `.wv` archives without writing an intermediate interleaved `.wav`.

---

## 5. TP-7 USB & MTP Integration (`stlipseven/midi.py`, `stlipseven/mtp.py`)

- **USB & CoreMIDI SysEx with Subprocess Hot-Plug Isolation**: On macOS, detects Teenage Engineering USB devices via `ioreg`, queries TE SysEx `greet` metadata (`tp7 status`) over `CoreMIDI.framework` / `CoreFoundation.framework` (`ctypes.CDLL`), and automatically switches a TP-7 from **USB Audio/MIDI mode** into **MTP mode** without requiring a manual **Power + Stop** reboot. Because `CoreMIDI` caches MIDI endpoints per process when no `CFRunLoop` is running, endpoint probing (`_has_tp7_midi_endpoint_subprocess`) and SysEx greet/mode-switch (`_run_te_midi_handshake_subprocess`) run inside a fresh short-lived subprocess via `_run_coremidi_subprocess` (`_STLIPSEVEN_COREMIDI_SUBPROC=1`) so hot-plugged or newly powered-on TP-7 hardware is detected immediately.
- **Powered-Off / Standby USB State**: When a TP-7 is plugged into USB while powered off or charging, it can enumerate with a non-MTP USB descriptor (e.g. `0x2367:0x0019` product `"TP-7"`) without exposing any CoreMIDI endpoints or MTP interface. Both `tp7_status` (`powered_off=True`) and `_raise_no_mtp_device_error()` surface this state clearly instead of failing with a generic MTP error.
- **Single-Session Uncached `libmtp`, Chunked Cancellation & Granular Progress**: Because the TP-7 exits MTP mode as soon as an MTP session closes, discovery, storage stats (`TP7StorageInfo`), header inspection, partial audio peak reads (`tp7 inspect --peak`), file downloads, and incremental multi-file USB backups (`backup_tp7_recordings`, supporting single or comma-separated multi-select targets in `select_tp7_files`) all execute within **one open `libmtp.dylib` session** (`LIBMTP_Open_Raw_Device_Uncached` + `LIBMTP_Get_Children` + `LIBMTP_Get_Filemetadata`), with `mtp-files` / `mtp-getfile` CLI fallback. Downloads stream in 1 MiB `LIBMTP_GetPartialObject` chunks (`_read_mtp_partial_bytes`) so `Ctrl-C` interrupts cleanly between MTP transactions, removes partial files, and lets `LIBMTP_Release_Device` send `CloseSession` (whereas returning non-zero from `LIBMTP_progressfunc_t` in `LIBMTP_Get_File_To_File` triggers a `libmtp` `ptp_usb_event` `0x8` segfault — see [`docs/libmtp-cancel-segfault-issue.md`](docs/libmtp-cancel-segfault-issue.md); if a fallback `LIBMTP_Get_File_To_File` daemon thread is active on `KeyboardInterrupt`, `_ACTIVE_CANCELLED_WORKER` causes `cli.py` to exit via `os._exit(130)`). On macOS, `_open_libmtp_device` retries up to `6` times (`0.3s` backoff) while invoking `_release_macos_ptpcamerad()` (`killall -9 ptpcamerad`) to settle USB interface re-enumeration and `ptpcamerad` locks, and `list_tp7_wav_files_with_storage`, `inspect_tp7_wav_remote`, and `backup_tp7_recordings` emit `on_stage` / `on_progress` / `on_file_progress` callbacks for live UI scan and `MB / MB` transfer feedback.

---

## 6. Field Desktop UI Architecture (`stlipseven/ui/`)

- **JSON Contract & Qt-Free Controller ([`contract.py`](stlipseven/ui/contract.py), [`controller.py`](stlipseven/ui/controller.py))**: Defines typed dataclasses and a structured event stream (`stage`, `progress`, `result`, `error`) completely decoupled from Qt. `UIController` supports cached `reapply_analysis` for zero-I/O live threshold, BPM, key, profile, and track-name tuning, and uses `_StageProgressTracker` plus `on_file_progress` handlers to forward granular stage and byte-transfer telemetry during MTP scans, inspection, pulls, and backups.
- **Pure-Python Theme & Safe Font Loading ([`theme.py`](stlipseven/ui/theme.py), [`widgets.py`](stlipseven/ui/widgets.py), [`fonts/`](stlipseven/ui/fonts/))**: `theme.py` stays free of `PyQt6` imports and defines `FIELD_WHITE`, `FIELD_BLACK`, `CONSOLE_WINDOW_SIZE` (`1120x650`), `COMPACT_WINDOW_SIZE` (`500x780`), `db_to_meter_fraction`, `build_font_stack`, and `build_stylesheet`, with `MONO_FONT_STACK` limited to universally installed fallback fonts. `ensure_field_fonts_loaded()` registers bundled SIL OFL 1.1 `Source Code Pro` (`SourceCodePro-Regular.ttf`, `SourceCodePro-Bold.ttf`) plus macOS `Terminal.app` `SF-Mono-*.otf` and Supplemental monospace fonts via `QFontDatabase.addApplicationFont`, then filters `FIELD_FONT_CANDIDATES` strictly against `set(QFontDatabase.families())` to avoid Qt's missing-font alias lookup overhead.
- **Hardware Widgets, Branding Icons, Responsive Layouts & Lifecycle Safety ([`icons.py`](stlipseven/ui/icons.py), [`widgets.py`](stlipseven/ui/widgets.py), [`app.py`](stlipseven/ui/app.py), [`assets/`](stlipseven/ui/assets/))**: Implements pure-Python SVG and lazy `QPainter` Field branding icons across four TP-7 motorized reel + side rocker concepts (`tp7_chassis`, `reel_rocker_split`, `reel_s7_hybrid`, `tp7_blueprint`) powering window/dock icons, the adaptive header badge, and static `.svg`/`.icns` assets; custom-painted `OLEDStatusWidget` (48-segment bar with a `60 ms` indeterminate `"SCAN"` pulse), `TP7ReelWidget`, `MiniTP7ReelWidget` (paired with blinking `usb_led` activity indicators), and `TX6StereoMeterStrip` inside `StlipSevenFieldWindow` (switching across `CONVERT` with `BROWSE TRACK` for `.wav`/`.mka`/`.tp7/`/`.wv`, `TP-7 USB`, and `BACKUP` views, Console `1120x650` / `1400x650` `EXT` and Compact `500x780` / `740x780` `EXT` layouts, White/Black palettes, and header `Aa` font cycling). `ControllerWorker(QThread)` runs controller commands asynchronously while a 3s `tp7_status` timer polls USB silently (`_quiet_status_poll`) and drains queued user commands via `_queued_command`; `_shutdown_worker()` detaches active threads into `_LINGERING_WORKERS` until `finished` on worker replacement/quit, and `_on_sigint` + a periodic `QTimer` handle `Ctrl-C` cleanly (exit code `130`). Both `TP-7 USB` (`440 px` standard / `720 px` `EXT` deck) and `BACKUP` tables support `_SortableTableItem` typed sorting, Standard (`4`-column) / `EXT` (`7`-column) views with `QHeaderView.ResizeMode.Stretch` on `RECORDING` (`col 1` / `col 2`) and `QTableCornerButton::section` header fill, and fullscreen/maximized mode switching via `QLayout.SizeConstraint.SetNoConstraint` + `_activate_body_layouts()`.
- **macOS `.app` Bundle & Native Lifecycle ([`macos_app.py`](stlipseven/macos_app.py), [`ui/__main__.py`](stlipseven/ui/__main__.py), [`ui/app.py`](stlipseven/ui/app.py))**: `stlipseven install-app` generates `StlipSeven.app` with `Info.plist` (`com.stlipseven.field`, `CFBundleDocumentTypes` for `.wav`/`.mka`/`.tp7`/`.wv`), `stlipseven.icns`, and a compiled Mach-O launcher (`dlopen` + `Py_BytesMain` invoking `python -m stlipseven.ui` with `execv`/shell fallbacks) + ad-hoc `codesign`, keeping `StlipSeven.app` as `NSBundle.mainBundle()` for Dock persistence. In `app.py`, `_MacOSAppEventFilter` handles `FileOpen` (Dock drag-and-drop) and `ApplicationActivate`, while `_setup_macos_menubar()` installs native **File**, **View**, and **Window** menus when `QApplication.platformName() == "cocoa"`.

---

## 7. Persistent Configuration & Home-Directory Defaults (`stlipseven/config.py`)

- **Platform Paths & Overrides**: Stores preferences as formatted JSON at `~/Library/Application Support/StlipSeven/config.json` on macOS, `$XDG_CONFIG_HOME/stlipseven/config.json` (`~/.config/stlipseven/config.json`) on Linux/BSD, `%APPDATA%/StlipSeven/config.json` on Windows, or `$STLIPSEVEN_CONFIG` when set (`STLIPSEVEN_NO_CONFIG=1` or `--no-config` disables loading/saving). Writes are atomic (`tempfile.NamedTemporaryFile` + `os.replace()`), and missing/corrupt JSON or invalid field values fall back cleanly to defaults.
- **Writable `Path.home()` Defaults**: Both Convert and Backup outputs (`convert`, `backup`, `tp7 pull`, `tp7 backup`, `UIStateSnapshot`, `UIController`, and Field UI `OUT DIR` / `ARCHIVE DIR`) plus UI file-picker dialogs default to `Path.home()` rather than `"."` or `source.parent`, guaranteeing writable paths even when `StlipSeven.app` is launched from Finder (`cwd == "/"`). CLI `restore` preserves its next-to-archive default.
- **Precedence & Session Boundary**: Effective options follow `Built-in Defaults < config.json < Explicit CLI Flags` (inspected/cleared via `stlipseven config show | path | reset`). Shared options (`output_dir`, `backup_output_dir`, `daw`, `profile`, `threshold_db`, `backup_format`) and UI settings (`last_browse_dir`, `restore_output_dir`, `theme`, `compact`, `source_mode`, `tp7_extended_view`, `align_grid`, `warp_clips`, `include_silent`, `open_after`, `bkp_include_silent`, `bkp_flat`) persist across launches, while transient session values (`wav_path`, `analysis`, `last_result`, `project_name`, `bpm_override`, `key_override`, `track_names`, `bkp_force`) are never written to disk; `last_browse_dir` automatically falls back to `Path.home()` if the previously browsed directory no longer exists.
