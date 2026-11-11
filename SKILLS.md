# StlipSeven Skills & Engineering Workflows (`SKILLS.md`)

Index of specialized workflows and binary/DAW format skills for contributing to **StlipSeven**.

> Note: Agent-discoverable skill definitions live under the hidden `.agents/skills/` directory (see [`.agents/skills/logicx-binary-editing/SKILL.md`](.agents/skills/logicx-binary-editing/SKILL.md)). This root `SKILLS.md` summarizes every core workflow in one visible place.

## Available Workspace Skills

### 1. Logic Pro `.logicx` Binary Editing (`logicx-binary-editing`)
- **Skill definition**: [`.agents/skills/logicx-binary-editing/SKILL.md`](.agents/skills/logicx-binary-editing/SKILL.md)
- **Implementation**: [`stlipseven/logic.py`](stlipseven/logic.py)
- **Scope & Key Rules**:
  - Clones `05 Multi-Track Stereo Production.logicx` and patches `Alternatives/000/ProjectData` and `MetaData.plist` using only the Python standard library.
  - Preserves the 24-byte `ProjectData` header (`bytes[16:24]` `<Q` = body size) and reversed 4-byte record tags (`gnoS`=`Song`, `OCuA`=`AuCO`, `UCuA`=`AuCU`, `ivnE`=`Envi`, `qeSM`=`MSeq`, `karT`=`Trak`, `qSvE`=`EvSq`, `lFuA`=`AuFl`, `gRuA`=`AuRg`).
  - Updates BPM (`Song` `+110, +114, +198` and Tempo `EvSq` `pg == 0x03`) and musical key (`Song` `+179, +879` and Signature `EvSq` `0x32` event `+12`).
  - Keeps active audio `AuCO` strips clean (`in_use=0101`, stereo `215/0/2`, `No Input = 0xFFFF`, unity `90 << 24` fader, pan `64`, synced `flag_words` at `+132 + 4*k`), drops reverb aux buses `(0x5C, 0x60)` / `(288, 289)`, and preserves `AuCO[-48:]` ↔ `Envi[-16:]` UUID bindings.
  - Applies track & region colors (`Envi +155` and `AuRg +3`) and non-destructive `--align-grid` frame offsets (`AuRg head[6]` start frame & `head[22]` remaining length).

### 2. Ableton Live `.als` Generation & Template Patching
- **Implementation**: [`stlipseven/ableton.py`](stlipseven/ableton.py)
- **Scope & Key Rules**:
  - Clones Live's `DefaultLiveSet.als` when installed on macOS (falling back to `_build_fallback_liveset_root`), serializes UTF-8 XML, and writes gzipped `.als`.
  - Remaps all `AutomationTarget` / `ModulationTarget` / `Pointee` IDs across cloned `<AudioTrack>` elements below `<NextPointeeId>` to guarantee unique list and pointee IDs.
  - Updates BPM across `<Tempo/Manual>`, `<MainTrack>` / `<MasterTrack>` Tempo `<AutomationEnvelope>` `<FloatEvent>` elements, and `<Scenes/Scene/Tempo>`.
  - Applies `<ScaleInformation>`, `<InKey Value="true" />`, distinct randomized `<Color>` indices (`0..69`), and shared `--align-grid` clip offsets (`<LoopStart>` / `<WarpMarker Id="0" SecTime="..." />`).

### 3. Multitrack TP-7 Audio Analysis, Tempo/Key Detection & Stem Extraction
- **Implementation**: [`stlipseven/audio.py`](stlipseven/audio.py)
- **Scope & Key Rules**:
  - Zero-dependency WAV/RF64/BW64 parser (`_read_wav_headers`) with `mmap` + Apple `Accelerate.framework` (`vDSP`) SIMD peak/RMS measurement and APFS copy-on-write stem cloning (`fast_copy_or_clone`).
  - Uses Track 1 (`Ch 1-2`, or `--tempo-track N`) for onset autocorrelation tempo detection (`detect_audio_tempo`) and 128-sample beat-phase folding (`detect_beat_offset`).
  - Uses multi-window downsampled Goertzel chromagram + Krumhansl-Schmuckler correlation across all active channels for musical key & scale detection (`detect_audio_key`).

### 4. TP-7 USB MTP Transfer & High-Level API
- **Implementation**: [`stlipseven/mtp.py`](stlipseven/mtp.py), [`stlipseven/core.py`](stlipseven/core.py), [`stlipseven/cli.py`](stlipseven/cli.py)
- **Scope & Key Rules**:
  - Wraps external `libmtp` CLI tools (`mtp-files`, `mtp-getfile`) without adding Python runtime dependencies.
  - Exposes `analyze_tp7_wav`, `extract_active_stereo_pairs`, `create_projects_from_wav`, and `create_projects_from_tp7` in `stlipseven/core.py` for CLI and future GUI frontends.

## Verification Command
```bash
python3 -m unittest discover -s tests -v
```
