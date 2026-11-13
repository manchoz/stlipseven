# StlipSeven — Developer & Agent Context (`AGENTS.md`)

**StlipSeven** is a Python CLI and library converting Teenage Engineering TP-7 multitrack WAV recordings (12-channel 48 kHz = 6 stereo pairs, or 6-channel 96 kHz = 3 stereo pairs) into **Ableton Live (`.als`)** and **Apple Logic Pro (`.logicx`, `.fcpxml`, `.tl`)** projects containing only active stereo tracks.

## Hard Constraints

1. **Zero external runtime dependencies**: `pyproject.toml` `dependencies = []`. Use only the Python standard library (>= 3.10) plus optional macOS system frameworks (`Accelerate.framework` for SIMD audio stats, `libSystem.dylib` `clonefile` for APFS copy-on-write cloning, and `CoreMIDI`/`CoreFoundation` via `ctypes` for TP-7 SysEx mode switching) and `libmtp` (`libmtp.dylib` via `ctypes` for single-session MTP, with `mtp-files`/`mtp-getfile` CLI fallback).
2. **Lint & test before finishing**: Always run Ruff and the full test suite:
   ```bash
   uv run ruff check .
   python3 -m unittest discover -s tests -v
   ```
3. **Never commit audio recordings or generated DAW projects**: Keep `.wav`, `.als`, `.logicx/`, `* Project/`, and `* Logic Project/` untracked (enforced by `.gitignore`).
4. **Search before reading**: Use `rg -n` for fast text/symbol lookup, and `ast-grep -l python -p '<pattern>'` (use `ast-grep` rather than `sg`) for structural Python AST queries before reading large files.

## Codebase Map

- `stlipseven/models.py` — Dataclasses (`WavAnalysis`, `StereoPairInfo`, `ProjectConfig`, `ProjectResult`, `CueMarker`, `BwfMetadata`, `TP7UsbDevice`, `TP7DeviceFile`), key signature lookup tables (`LOGIC_SIGNATURE_KEYS_MAJOR`, `LOGIC_SIGNATURE_KEYS_MINOR`, `ROOT_TO_MIDI_PITCH`), and `parse_key_signature`.
- `stlipseven/audio.py` — Streaming/`mmap` WAV header & chunk parser (PCM/IEEE float/Extensible/RF64/BW64, `bext`, `cue `, `acid`), SIMD-accelerated stereo stats (`_analyze_chunk_vdsp`), multi-window onset tempo detection (`detect_audio_tempo`), beat-phase offset detection (`detect_beat_offset`, `estimate_wav_beat_offset`), Krumhansl-Schmuckler chromagram key detection (`detect_audio_key`), stereo stem extraction (`extract_stereo_stems`), and synthetic test generator (`generate_demo_tp7_wav`).
- `stlipseven/core.py` — Orchestration API (`analyze_tp7_wav`, `extract_active_stereo_pairs`, `create_projects_from_wav`, `create_projects_from_tp7`) designed cleanly for CLI and GUI callers.
- `stlipseven/ableton.py` — Ableton Live `.als` (gzipped XML) generator (`generate_ableton_project`), cloning `DefaultLiveSet.als` when installed or falling back to `_build_fallback_liveset_root`.
- `stlipseven/logic.py` — Apple Logic Pro `.logicx` bundle (`generate_logic_project`), `ProjectData` binary patcher (`_patch_logic_project_data`), `.fcpxml` (`generate_logic_fcpxml`), and OpenTL (`generate_logic_opentl`) generator.
- `stlipseven/midi.py` — macOS CoreMIDI SysEx helpers (`_run_te_midi_handshake`, `query_tp7_midi_greet`, TE 7-bit packing & greet parser) used to query TP-7 metadata and switch Audio/MIDI → MTP mode.
- `stlipseven/mtp.py` — TP-7 USB detection & single-session uncached `libmtp.dylib` integration (`detect_te_usb_devices`, `switch_tp7_to_mtp_via_midi`, `list_tp7_wav_files`, `inspect_tp7_wav_remote`, `download_tp7_wav`, with `mtp-files`/`mtp-getfile` CLI fallback).
- `stlipseven/cli.py` — `argparse` CLI (`convert` + shorthand, `inspect`, `tp7` [`list` with `--sort`/`--desc`/`-l --details`, `inspect` with `--peak`, `pull`, `status`], `demo-wav`, `completions`, `help`, `examples`) with `--profile`, `--bpm`, `--tempo-track`, `--align-grid`, `-k/--key`, `--warp`, `--json`, and `--open`.
- `stlipseven/completions.py` — Zero-dependency `bash`, `zsh`, and `fish` shell completion generators introspecting `build_parser()`.
- `tests/test_stlipseven.py` — Unit and end-to-end tests covering 12ch/6ch WAV analysis, tempo/key/grid alignment, Ableton `.als` uniqueness/tempo/key/colors, Logic `.logicx` binary invariants, MTP parsing, and CLI commands (including `completions`, `help`, and `examples`).
- Documentation: `README.md` (user quick start), `ARCHITECTURE.md` (inner workings), `CONTRIBUTING.md` (developer setup, `uv`, macOS-specific implementations, release checklist).

## Key Engineering Invariants

### Audio & Multitrack Conventions
- Active track channels remain sample-aligned when stems are extracted or grid-aligned.
- `--profile opxy` maps Pair 1 (`Ch 1-2`) to `OP-XY Submix (Drums/Bass/Keys)`.
- Tempo and beat-phase detection default to Track 1 (`stereo_pairs[0]`) when active, or `--tempo-track N` (`1..6`). Key detection uses Goertzel chroma across all active channels.
- `--align-grid` applies the detected shared beat offset (`beat_offset_seconds`) non-destructively to all active clips (via XML markers in `.als` and `AuRg` start frames in `.logicx`), without trimming the extracted `.wav` files on disk.

### Ableton Live (`.als`) Invariants (`stlipseven/ableton.py`)
- **Unique List & Pointee IDs**: Every sibling XML child element with an `Id` attribute must be unique within its parent container, and all `AutomationTarget` / `ModulationTarget` / `Pointee` IDs across cloned `<AudioTrack>` elements must be remapped (`_remap_track_pointee_ids`) below `NextPointeeId` (prevents Live's `(Non-unique list ids)` load error).
- **Tempo Updates**: Updating `<Tempo/Manual>` alone is not enough when Live's `DefaultLiveSet.als` template is cloned; you must also update `<FloatEvent>` values inside `<MainTrack>` / `<MasterTrack>`'s Tempo `<AutomationEnvelope>` (matched by `AutomationTarget[@Id]` -> `EnvelopeTarget/PointeeId`) and `<Scenes/Scene/Tempo>`.
- **Key & Colors**: `<ScaleInformation>` (`Root` `0..11`, `Name` `0=major`/`1=minor`) and `<InKey Value="true" />` are set globally and on each `<AudioClip>`. Active tracks receive distinct randomized palette indices (`0..69`) applied symmetrically to `<AudioTrack>/<Color>` and `<AudioClip>/<Color>`.

### Logic Pro (`.logicx`) Binary `ProjectData` Invariants (`stlipseven/logic.py`)
Refer to `.agents/skills/logicx-binary-editing/SKILL.md` for byte-level chunk layouts before editing `stlipseven/logic.py`. Critical rules:
- `ProjectData` starts with a 24-byte header whose bytes `16..24` (`<Q`) must equal `len(body)` (`len(data) - 24`).
- Chunk tags are stored reversed (`gnoS` -> `Song`, `OCuA` -> `AuCO`, `UCuA` -> `AuCU`, `ivnE` -> `Envi`, `qeSM` -> `MSeq`, `karT` -> `Trak`, `qSvE` -> `EvSq`, `lFuA` -> `AuFl`, `gRuA` -> `AuRg`).
- Never erase the trailing 16-byte instance UUID in `Envi` (`payload[-16:]`) or the UUID trailer (`[-48:]`) in `AuCO` — `AuCO[-48:-32]` binds to `Envi[-16:]` and `AuCO[-32:-16]` routes to `Output 1-2`.
- Keep `AuCO` length consistent with `flag_words` at `+26` (`201 + 4 * flag_words` bytes), sync the flag words (`+132 + 4 * k`) with surviving `AuCU` keys, set `No Input` (`0xFFFF` at `+94`), stereo width `(215, 0, 2)` at `+78/+86/+123`, and preserve unity fixed-point fader (`90 << 24` at `+116..119`).
- Place `AuRg` UUID at `tail[86:102]`, `-1` sentinel at `tail[102:106]`, start frame at `head[6]` (`<Q`), frame length at `head[22]` (`<Q`), and keep `0x24` `CEvLaunchAudio` flags clean (`ev[12:16] = 0`, `ev[56:60] = 0`).

### TP-7 CoreMIDI SysEx & MTP Invariants (`stlipseven/mtp.py`)
Refer to `.agents/skills/tp7-mtp-protocol/SKILL.md` before editing `stlipseven/mtp.py`. Critical rules:
- TP-7 exits MTP mode as soon as an MTP session closes; perform discovery + storage/header/partial-read/download in **one open `libmtp` session**.
- Load macOS `CoreMIDI`/`CoreFoundation` directly via `ctypes.CDLL` (never check `os.path.exists` — frameworks live in the dyld shared cache).
- Open `libmtp` uncached (`LIBMTP_Open_Raw_Device_Uncached`) and walk via `LIBMTP_Get_Children` + `LIBMTP_Get_Filemetadata` so all files (not just object #1) are visible and `LIBMTP_GetPartialObject` / `LIBMTP_Get_File_To_File` have object info.
