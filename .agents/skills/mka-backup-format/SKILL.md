---
name: mka-backup-format
description: Container layout, MKVToolNix (`mkvmerge`/`mkvextract`) gotchas, stdlib EBML manifest scan, and round-trip verification invariants for StlipSeven's single-file `.mka` Matroska backup format (`stlipseven/backup.py`).
---

# StlipSeven `.mka` Matroska Backup Invariants (`stlipseven/backup.py`)

Read this checklist before modifying `.mka` archiving, restoration, EBML scanning, or `.mka` tests in `stlipseven/backup.py`. For the full cross-tool wire specification, see [`docs/mka-format-spec.md`](../../../docs/mka-format-spec.md).

## 1. Tooling & Default Format
- **MKVToolNix only (no `ffmpeg`)**: Discover `mkvmerge` and `mkvextract` via `find_audio_binary()`; `is_mka_supported()` requires both.
- **Dynamic default**: `default_backup_format()` returns `"mka"` when MKVToolNix is installed, else `"flac"` (`.tp7/`). Tests expecting a specific format must pass `--format flac` / `backup_format="flac"`, or control tool lookup via `STLIPSEVEN_TOOL_PATH` (preferred for new tests over mocking `find_audio_binary` / `is_mka_supported`, which session-batch tests must not do per AGENTS.md).
- **Exit codes**: MKVToolNix returns `1` for warnings. Treat `returncode in (0, 1)` as success and `2` (or anything else) as failure (`_run_mkv_tool`).

## 2. Container & Track-to-Pair Mapping
- **Attachment**: Embed `manifest.json` unchanged (`--attachment-name manifest.json --attachment-mime-type application/json --attach-file ...`).
- **No chapters**: Cue markers live only in `manifest.json`; do not emit Matroska chapters.
- **Positional mapping**: Mux stems in ascending `pair_index` order (`--track-name 0:<pair.name>`). On read, `_unpack_mka_stems` lists audio tracks via `mkvmerge -J`, verifies `len(audio_ids) == len(present_pairs)`, and maps `audio_ids[i]` -> `present_pairs[i]["flac_filename"]`. Never match by track name or tags.
- **All-silent fallback**: Matroska requires at least one audio track. When zero pairs are stored, `backup_wav_file()` falls back to a stem-less `.tp7/` bundle (`backup_format = "flac"`).
- **Atomic writes**: Mux to `.<target>.tmp` beside the target, then `tmp.replace(target)`.

## 3. Codec & `mkvextract` Gotchas
- **Native PCM replaces `.wav.xz`**: Call `encode_stem_lossless(..., allow_xz=False)` for `.mka` so 32-bit float or unsupported 32-bit PCM stays raw `.wav` (muxed as `A_PCM/INT/LIT` or `A_PCM/FLOAT/IEEE`).
- **`A_PCM/FLOAT/IEEE` is not extractable by `mkvextract`**: `mkvextract` rejects `A_PCM/FLOAT/IEEE` tracks (`Extraction of track ID ... is not supported`). `_repack_tp7_to_mka()` must reject 32-bit float `.tp7/` bundles (`sample_format == "float"`) with `BackupError` before muxing.
- **`.tp7/` ↔ `.mka` fast-path repack**: Decompress `.wav.xz` → `.wav` when repacking `.tp7/` → `.mka`, and re-compress raw `.wav` → `.wav.xz` when repacking `.mka` → `.tp7/` so `.flac` stems are never re-encoded.
- **`JUNK` chunk in extracted WAVs**: `mkvextract` writes PCM tracks as WAV files with a `JUNK` chunk before `fmt `. Always parse chunks with `_read_wav_headers()` and copy the `data` payload — never assume a 44-byte header.
- **FLAC header rewriting**: `mkvextract` drops FLAC padding/seektables, so extracted `.flac` bytes differ from the original `.flac`. Verify bit-exactness by comparing decoded samples or restored multitrack WAV SHA-256 (with `include_silent=True`), never `.flac` file hashes.

## 4. Tool-Free Manifest Scan & Confinement
- **Stdlib EBML scan (`_read_mka_attachment`)**: Walks EBML header (`0x1A45DFA3`) -> Segment (`0x18538067`, handling unknown all-ones size) -> top-level children until Attachments (`0x1941A469`, capped at `16 MiB`) -> `AttachedFile` (`0x61A7`) with `FileName` (`0x466E`) == `"manifest.json"` -> `FileData` (`0x465C`). Keeps `inspect`, `load_analysis_from_tp7_backup`, and `check_existing_backup` working without MKVToolNix.
- **Path safety**: Always pass `flac_filename` through `_resolve_manifest_stem_path()` before extracting into a temp dir.
