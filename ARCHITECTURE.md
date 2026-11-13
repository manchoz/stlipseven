# StlipSeven Architecture & Inner Workings

Technical overview of how StlipSeven parses TP-7 multitrack recordings, analyzes audio, talks to TP-7 hardware over USB, and generates Ableton Live and Apple Logic Pro projects using only the Python 3.10+ standard library (plus optional OS/C libraries via `ctypes`).

For user quick start, see [`README.md`](README.md). For developer setup, see [`CONTRIBUTING.md`](CONTRIBUTING.md). For byte-level format invariants, see [`AGENTS.md`](AGENTS.md).

---

## 1. Module Overview

- [`stlipseven/core.py`](stlipseven/core.py) — High-level orchestration API (`analyze_tp7_wav`, `extract_active_stereo_pairs`, `create_projects_from_wav`, `create_projects_from_tp7`) shared by the CLI and future frontends.
- [`stlipseven/audio.py`](stlipseven/audio.py) — WAV/RF64/BW64 parser, `mmap` + `vDSP` level analysis, tempo/beat-offset/key detection, and APFS-aware stereo stem extraction.
- [`stlipseven/ableton.py`](stlipseven/ableton.py) — Ableton Live `.als` (gzipped XML) generator.
- [`stlipseven/logic.py`](stlipseven/logic.py) — Apple Logic Pro `.logicx` bundle (`ProjectData` binary patcher + `MetaData.plist`), `.fcpxml`, and `.tl` generator.
- [`stlipseven/midi.py`](stlipseven/midi.py) & [`stlipseven/mtp.py`](stlipseven/mtp.py) — TP-7 USB detection, CoreMIDI SysEx Audio/MIDI → MTP switching, and single-session uncached `libmtp.dylib` access.
- [`stlipseven/cli.py`](stlipseven/cli.py) & [`stlipseven/completions.py`](stlipseven/completions.py) — CLI subcommands and `bash`/`zsh`/`fish` completion generator.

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

## 4. TP-7 USB & MTP Integration (`stlipseven/mtp.py`)

- **USB & CoreMIDI SysEx**: On macOS, detects Teenage Engineering USB devices via `ioreg`, queries TE SysEx `greet` metadata (`tp7 status`) over `CoreMIDI.framework` / `CoreFoundation.framework` (`ctypes.CDLL`), and automatically switches a TP-7 from **USB Audio/MIDI mode** into **MTP mode** without requiring a manual **Power + Stop** reboot.
- **Single-Session Uncached `libmtp`**: Because the TP-7 exits MTP mode as soon as an MTP session closes, discovery, storage stats (`TP7StorageInfo`), header inspection, partial audio peak reads (`tp7 inspect --peak`), and file downloads all execute within **one open `libmtp.dylib` session** (`LIBMTP_Open_Raw_Device_Uncached` + `LIBMTP_Get_Children` + `LIBMTP_Get_Filemetadata`), with `mtp-files` / `mtp-getfile` CLI fallback.
- On macOS, warns/stops `ptpcamerad` if it is holding the USB MTP lock.
