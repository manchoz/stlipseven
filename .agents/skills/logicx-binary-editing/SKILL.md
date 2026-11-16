---
name: logicx-binary-editing
description: Byte-level format rules and verification checklist for modifying Logic Pro `.logicx` `Alternatives/000/ProjectData` and `MetaData.plist` in StlipSeven (`stlipseven/logic.py`).
---

# Editing `.logicx` `ProjectData` in StlipSeven

StlipSeven clones Apple's `05 Multi-Track Stereo Production.logicx` template when Logic Pro is installed and patches `Alternatives/000/ProjectData` and `MetaData.plist` in pure Python stdlib (`stlipseven/logic.py`). Use this reference whenever touching binary Logic Pro generation.

## 1. Stream & Record Framing
- **File header**: 24 bytes. Bytes `16..24` (`<Q`) hold `len(data) - 24` (`len(body)`).
- **Record header**: 36 bytes per chunk:
  - `+0..4`: 4-byte ASCII tag reversed (`b"gnoS"` = `Song`, `b"OCuA"` = `AuCO`, `b"UCuA"` = `AuCU`, `b"ivnE"` = `Envi`, `b"qeSM"` = `MSeq`, `b"karT"` = `Trak`, `b"qSvE"` = `EvSq`, `b"lFuA"` = `AuFl`, `b"gRuA"` = `AuRg`).
  - `+4..28` (`hdr24`): class version (`<H` at `+4`), page/section (`+2..6` in `hdr24`), owner/slot IDs (`+10..18` in `hdr24`).
  - `+28..36`: payload length (`<Q`, low `<I`).

## 2. Tempo & Key Signature Sync
- Update **both** `MetaData.plist` (`BeatsPerMinute`, `SongKey`, `SongGenderKey`, `SignatureKey`) **and** binary `ProjectData`:
  - `Song`: `int(round(bpm * 10000))` at payload offsets `110`, `114`, and `198` (`<I`). Key root semitone (`0..11`) at offsets `179` and mirror `879` (`179 + 700`).
  - Tempo `EvSq` (`pg == 0x03`): `0x60` event BPM at `+16` (`<I`).
  - Signature `EvSq` (contains `0x30` / `0x32` 16-byte events): update byte `+12` of the `0x32` key event to `SignatureKey` (`7 + sharps`, `| 0x10` for minor, matching `LOGIC_SIGNATURE_KEYS_*` in `stlipseven/models.py`).

## 3. Channel Strips (`AuCO`), Satellites (`AuCU`), and Environment Objects (`Envi`)
- Active audio strips use owners `0..num_active-1` and `Envi` IDs `_AUDIO_TRACK_CS_IDS = (0x58, 0x64, 0x68, 0x6C, 0x70, 0x74)`.
- Reverb Aux buses removed from template: `Envi` IDs `(0x5C, 0x60)` (`Aux 1`, `Aux 2`), `AuCO`/`AuCU` owners `(288, 289)`. Do **not** drop `(46, 47)` (`Audio 47`, `Audio 48` are unused audio stubs).
- **`AuCO` (`ver=7`) structural rules**:
  - Record length must equal `201 + 4 * flag_words`, where `flag_words` (`<H`) is at `+26`. Keep `+26..44` (`PROJECT_WORDS`) consistent across the project.
  - `+24..25`: `in_use` (`01 01` for active channels `0..num_active-1`, `00 00` for unused `num_active..23` and `288, 289`).
  - Width bytes (`+78`, `+86`, `+123`): `(215, 0, 2)` for active stereo strips; `(211, 0, 1)` for unused mono strips.
  - Clean controls: clear R/I arming at `+80..83 = 0`, unity fader `+85 = 90` & `+116..119 = 90 << 24`, solo `+88 = 0`, pan `+89 = 64`, mute `+90 = 0`, `output = 0` (`Output 1-2`) at `+92..93`, `input = 0xFFFF` (`No Input`) at `+94..95`, clear `+112..113 = 0`.
  - Key-flag table at `+132 + 4 * k` (`k in range(flag_words)`): set `1` iff a matching `AuCU` record (`key = k`) survives for that owner (`k == 9` for active tracks; all `0` for unused/dropped strips).
  - **Preserve the 69-byte trailer** (`+132 + 4 * flag_words :`): `20 zero bytes + 0xff + own_uuid[16] + dest_uuid[16] + in_uuid[16]`. Zeroing `own_uuid` (`[-48:-32]`) or `dest_uuid` (`[-32:-16]`) breaks mixer binding and Output routing.
- **`Envi` rules**:
  - Rename UTF-8 track name at `+158` (`<H` len + even-padded text), set `NAMED_BIT` (`payload[45] |= 0x01`), set track color palette index at `+155`.
  - **Preserve trailing `0x03` + 16-byte instance UUID (`payload[-16:]`)** so `AuCO[-48:-32]` resolves to the `Envi` object.

## 4. Audio Files (`AuFl`), Regions (`AuRg`), and Arrangement (`MSeq` / `Trak` / `EvSq`)
- Inject `AuFl` + `AuRg` pairs right before the first `Styl` chunk (`pg >= 0x0C`, never before `Song` or inside `MSeq`->`Trak`).
- **`AuFl` (`lFuA`)**:
  - Write UTF-16LE filename code-unit count `len(utf16_fname) // 2`.
  - Set `current` flag (`rest[7] = 1`) on the final `AuFl` (`file_index == total_files - 1`), `0` on earlier ones; link chain `next_id` at `rest[518]` (`4 * (k + 1)`, `-1` on last).
  - Write actual WAV `data` chunk offset (`_wav_data_offset`, `44` on extracted PCM stems) at `rest[464]` and frame overview at `rest[530]`.
- **`AuRg` (`gRuA`)**:
  - Color byte at `head[3]`, start frame at `head[6]` (`<Q`), frame length at `head[22]` (`<Q`), `head[38]` current flag (`1` on last region).
  - UUID at `tail[86:102]`, `-1` sentinel at `tail[102:106]` (`len(payload) - 47` from end).
- **`MSeq` (`pg=0x17, id=4`) & Arrangement `EvSq`**:
  - Keep ONLY active audio `Trak` chunks (exclude Master `0x50` / Stereo Out `0x54`), update `mseq_buf[0:3] = b"\x00\x04\x01"`, and update `len(kept_traks) * 60` at the marker offset.
  - For `0x24` `CEvLaunchAudio` events (80 bytes each + 16-byte `0xF1` terminator), leave `ev[12:16] = 0` and `ev[56:60] = 0` (flags requiring extended `0xAA` Flex/Smart Tempo blocks would break clip selection/movement).

## 5. Verification Checklist After Editing `stlipseven/logic.py`
1. Run `uv run --no-sync ruff check .` and `uv run --no-sync python3 -m unittest discover -s tests -v` (verifies chunk framing, `MSeq`/`Trak`, `EvSq`, `AuFl`/`AuRg`, `AuCO` key-flags & UUID bindings, `Envi` colors, and `Song`/`EvSq` key signature).
2. Guard binary `Alternatives/000/ProjectData` assertions on `pdata_path.is_file()` so CI / machines without Logic Pro installed exercise and verify the `.logicx` / `.fcpxml` / `.tl` fallback path cleanly.
3. Avoid relying on external third-party packages at runtime (reference projects or external scripts may only be inspected offline).
