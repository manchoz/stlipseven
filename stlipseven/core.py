# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""High-level orchestration API for StlipSeven (CLI & Field desktop UI)."""

from __future__ import annotations

import json
import os
import struct
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .audio import (
    _read_wav_headers,
    analyze_wav_file,
    estimate_wav_beat_offset,
    extract_stereo_stems,
)
from .backup import (
    BackupError,
    _load_manifest,
    _path_size_bytes,
    backup_wav_file,
    collect_repack_sources,
    decode_wv_to_wav,
    estimate_backup_beat_offset,
    extract_stems_from_tp7_backup,
    load_analysis_from_tp7_backup,
    resolve_backup_path,
    restore_backup,
)
from .models import (
    BackupFormat,
    BackupResult,
    CancellationToken,
    ExtractResult,
    LibraryItem,
    ProjectConfig,
    ProjectResult,
    RepackFormat,
    RestoreResult,
    StereoPairInfo,
    TP7DeviceFile,
    WavAnalysis,
    cancellation_requested,
    parse_key_signature,
    sanitize_path_component,
)
from .mtp import backup_tp7_recordings, download_tp7_wav


class NoActiveAudioTracksError(RuntimeError):
    """Raised when none of the 6 stereo pairs in the TP-7 WAV contain audio above the threshold."""


def analyze_tp7_wav(
    wav_path: str | Path,
    threshold_db: float = -70.0,
    track_names: dict[int, str] | None = None,
    profile: str = "default",
    tempo_track: int | None = None,
    on_progress: Callable[[float], None] | None = None,
) -> WavAnalysis:
    """Analyze a TP-7 multitrack WAV, `.tp7/` FLAC backup, or `.wv` WavPack archive."""
    resolved_bkp = resolve_backup_path(wav_path)
    if resolved_bkp is not None:
        bkp_path, bkp_fmt = resolved_bkp
        if bkp_fmt in ("flac", "mka"):
            return load_analysis_from_tp7_backup(
                bkp_path,
                threshold_db=threshold_db,
                profile=profile,
                track_names=track_names,
                tempo_track=tempo_track,
                on_progress=on_progress,
            )
        with tempfile.TemporaryDirectory(prefix="stlipseven_wv_inspect_") as tmp_dir:
            tmp_wav = Path(tmp_dir) / f"{bkp_path.stem}.wav"
            decode_wv_to_wav(bkp_path, tmp_wav)
            analysis = analyze_wav_file(
                wav_path=tmp_wav,
                threshold_db=threshold_db,
                track_names=track_names,
                profile=profile,
                tempo_track=tempo_track,
                on_progress=on_progress,
            )
            analysis.source_path = bkp_path
            return analysis

    return analyze_wav_file(
        wav_path=wav_path,
        threshold_db=threshold_db,
        track_names=track_names,
        profile=profile,
        tempo_track=tempo_track,
        on_progress=on_progress,
    )


def extract_active_stereo_pairs(
    analysis: WavAnalysis,
    stems_dir: str | Path,
    include_silent: bool = False,
    on_progress: Callable[[float], None] | None = None,
) -> list[StereoPairInfo]:
    """Extract only stereo pairs containing audio (or all pairs if include_silent=True)."""
    resolved_bkp = resolve_backup_path(analysis.source_path)
    if resolved_bkp is not None and resolved_bkp[1] in ("flac", "mka"):
        return extract_stems_from_tp7_backup(
            resolved_bkp[0],
            analysis=analysis,
            output_dir=stems_dir,
            include_silent=include_silent,
            on_progress=on_progress,
        )
    if resolved_bkp is not None and resolved_bkp[1] == "wv":
        with tempfile.TemporaryDirectory(prefix="stlipseven_wv_extract_") as tmp_dir:
            tmp_wav = Path(tmp_dir) / f"{resolved_bkp[0].stem}.wav"
            decode_wv_to_wav(resolved_bkp[0], tmp_wav)
            analysis_copy = WavAnalysis(
                source_path=tmp_wav,
                sample_rate=analysis.sample_rate,
                bit_depth=analysis.bit_depth,
                sample_format=analysis.sample_format,
                num_channels=analysis.num_channels,
                num_frames=analysis.num_frames,
                duration_seconds=analysis.duration_seconds,
                file_size_bytes=analysis.file_size_bytes,
                threshold_db=analysis.threshold_db,
                stereo_pairs=analysis.stereo_pairs,
                cue_markers=analysis.cue_markers,
                bwf=analysis.bwf,
                metadata_bpm=analysis.metadata_bpm,
                detected_bpm=analysis.detected_bpm,
                tempo_pair_index=analysis.tempo_pair_index,
                beat_offset_seconds=analysis.beat_offset_seconds,
                metadata_root=analysis.metadata_root,
                detected_root=analysis.detected_root,
                detected_scale=analysis.detected_scale,
                key_confidence=analysis.key_confidence,
            )
            return extract_stereo_stems(
                analysis=analysis_copy,
                output_dir=stems_dir,
                include_silent=include_silent,
                on_progress=on_progress,
            )

    return extract_stereo_stems(
        analysis=analysis,
        output_dir=stems_dir,
        include_silent=include_silent,
        on_progress=on_progress,
    )


def create_projects_from_wav(
    config: ProjectConfig,
    on_stage: Callable[[str], None] | None = None,
    on_progress: Callable[[float], None] | None = None,
) -> ProjectResult:
    """Analyze a TP-7 multitrack WAV (or `.tp7/` / `.wv` backup), split stereo pairs, and build DAW project(s)."""
    resolved_bkp = resolve_backup_path(config.source_wav)
    tmp_wv_dir: tempfile.TemporaryDirectory[str] | None = None
    tmp_stems_dir: tempfile.TemporaryDirectory[str] | None = None
    working_source = config.source_wav
    source_bkp_path: Path | None = None
    source_bkp_fmt: BackupFormat | None = None
    if resolved_bkp is not None:
        source_bkp_path, source_bkp_fmt = resolved_bkp
        working_source = source_bkp_path

    try:
        if source_bkp_fmt == "wv" and source_bkp_path is not None:
            if on_stage:
                on_stage(f"Unpacking WavPack archive: {source_bkp_path.name}")
            tmp_wv_dir = tempfile.TemporaryDirectory(prefix="stlipseven_wv_convert_")
            unpacked_wav = Path(tmp_wv_dir.name) / f"{source_bkp_path.stem}.wav"
            decode_wv_to_wav(source_bkp_path, unpacked_wav)
            working_source = unpacked_wav

        if on_stage:
            if source_bkp_path is not None:
                on_stage(f"Analyzing TP-7 backup: {source_bkp_path.name}")
            else:
                on_stage(f"Analyzing TP-7 WAV file: {config.source_wav.name}")

        analysis = analyze_tp7_wav(
            wav_path=working_source,
            threshold_db=config.threshold_db,
            track_names=config.track_names,
            profile=config.profile,
            tempo_track=config.tempo_track,
            on_progress=(lambda p: on_progress(0.45 * max(0.0, min(1.0, p)))) if on_progress else None,
        )

        target_pairs = (
            analysis.stereo_pairs if config.include_silent_tracks else analysis.active_pairs
        )
        if not target_pairs:
            label = source_bkp_path.name if source_bkp_path is not None else config.source_wav.name
            raise NoActiveAudioTracksError(
                f"No stereo pairs in '{label}' exceeded the silence threshold "
                f"of {config.threshold_db:.1f} dBFS. Try lowering --threshold-db (e.g. -90) "
                "or pass --include-silent."
            )

        project_name = config.resolved_project_name
        output_dir = config.output_dir.expanduser().resolve()
        output_dir.mkdir(parents=True, exist_ok=True)

        result = ProjectResult(
            project_name=project_name,
            analysis=analysis,
        )

        # Extract stems directly into the primary DAW project's audio folder when generating Ableton,
        # or into a temporary directory when generating Logic-only so no `.stems` folder is left behind.
        if config.daw in ("ableton", "both"):
            ab_folder_name = (
                project_name if project_name.endswith(" Project") else f"{project_name} Project"
            )
            primary_stems_dir = output_dir / ab_folder_name / "Samples" / "Imported"
            if primary_stems_dir.is_dir():
                for old_wav in primary_stems_dir.iterdir():
                    if old_wav.is_file() and old_wav.suffix.lower() == ".wav":
                        old_wav.unlink(missing_ok=True)
        else:
            tmp_stems_dir = tempfile.TemporaryDirectory(prefix="stlipseven_logic_stems_")
            primary_stems_dir = Path(tmp_stems_dir.name)

        if on_stage:
            on_stage(
                f"Extracting {len(target_pairs)} active stereo pair(s) "
                f"(out of {len(analysis.stereo_pairs)} total pairs)"
            )

        extracted = extract_active_stereo_pairs(
            analysis=analysis,
            stems_dir=primary_stems_dir,
            include_silent=config.include_silent_tracks,
            on_progress=(
                (lambda p: on_progress(0.45 + 0.40 * max(0.0, min(1.0, p))))
                if on_progress
                else None
            ),
        )

        resolved_bpm = (
            float(config.bpm)
            if config.bpm is not None and config.bpm > 0
            else analysis.estimated_bpm
        )
        grid_offset_seconds = 0.0
        if config.align_grid:
            if config.bpm is not None and config.bpm > 0 and abs(config.bpm - analysis.estimated_bpm) > 0.05:
                if source_bkp_fmt in ("flac", "mka") and source_bkp_path is not None:
                    grid_offset_seconds = estimate_backup_beat_offset(
                        source_bkp_path,
                        bpm=resolved_bpm,
                        pair_index=analysis.tempo_pair_index,
                    )
                else:
                    grid_offset_seconds = estimate_wav_beat_offset(
                        working_source,
                        bpm=resolved_bpm,
                        pair_index=analysis.tempo_pair_index,
                    )
            else:
                grid_offset_seconds = analysis.beat_offset_seconds
        resolved_root, resolved_scale = config.resolve_key(analysis)
        resolved_key_str = f"{resolved_root} {resolved_scale}"
        result.resolved_key = resolved_key_str
        result.resolved_bpm = resolved_bpm
        result.grid_offset_seconds = grid_offset_seconds

        if config.daw in ("ableton", "both"):
            from .ableton import generate_ableton_project

            if on_stage:
                on_stage(
                    f"Generating Ableton Live project ({len(extracted)} stereo tracks, {resolved_bpm:.1f} BPM, {resolved_key_str})"
                )
            ab_dir, als_path = generate_ableton_project(
                project_name=project_name,
                output_dir=output_dir,
                analysis=analysis,
                active_stems=extracted,
                bpm=resolved_bpm,
                root_note=resolved_root,
                scale_mode=resolved_scale,
                time_sig_numerator=config.time_sig_numerator,
                time_sig_denominator=config.time_sig_denominator,
                warp_clips=config.warp_clips,
                grid_offset_seconds=grid_offset_seconds,
            )
            result.ableton_project_dir = ab_dir
            result.ableton_als_path = als_path
            if on_progress:
                on_progress(0.92 if config.daw == "both" else 1.0)

        if config.daw in ("logic", "both"):
            from .logic import generate_logic_project

            if on_stage:
                on_stage(
                    f"Generating Apple Logic Pro project ({len(extracted)} stereo tracks, {resolved_bpm:.1f} BPM, {resolved_key_str})"
                )
            lg_dir, bundle_path, fcpxml_path, tl_path = generate_logic_project(
                project_name=project_name,
                output_dir=output_dir,
                analysis=analysis,
                active_stems=extracted,
                bpm=resolved_bpm,
                root_note=resolved_root,
                scale_mode=resolved_scale,
                time_sig_numerator=config.time_sig_numerator,
                time_sig_denominator=config.time_sig_denominator,
                grid_offset_seconds=grid_offset_seconds,
            )
            result.logic_project_dir = lg_dir
            result.logic_bundle_path = bundle_path
            result.logic_fcpxml_path = fcpxml_path
            result.logic_opentl_path = tl_path

        for pair in extracted:
            if result.ableton_project_dir is not None:
                pair.stem_path = result.ableton_project_dir / "Samples" / "Imported" / pair.stem_filename
            elif result.logic_bundle_path is not None:
                pair.stem_path = result.logic_bundle_path / "Media" / "Audio Files" / pair.stem_filename

        if source_bkp_path is not None:
            analysis.source_path = source_bkp_path

        result.extracted_stems = extracted
        if on_progress and config.daw != "ableton":
            on_progress(1.0)
        return result
    finally:
        if tmp_stems_dir is not None:
            tmp_stems_dir.cleanup()
        if tmp_wv_dir is not None:
            tmp_wv_dir.cleanup()


def create_projects_from_tp7(
    output_dir: str | Path,
    tp7_selector: str | None = "latest",
    daw: str = "both",
    project_name: str | None = None,
    threshold_db: float = -70.0,
    bpm: float | None = None,
    key: str | None = None,
    warp_clips: bool = False,
    align_grid: bool = False,
    tempo_track: int | None = None,
    include_silent_tracks: bool = False,
    keep_downloaded_wav: bool = True,
    profile: str = "default",
    track_names: dict[int, str] | None = None,
    on_stage: Callable[[str], None] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    on_convert_progress: Callable[[float], None] | None = None,
) -> tuple[ProjectResult, TP7DeviceFile]:
    """Fetch a multitrack WAV directly from a TP-7 via USB MTP and generate DAW project(s)."""
    resolved_out = Path(output_dir).expanduser().resolve()
    resolved_out.mkdir(parents=True, exist_ok=True)

    if on_stage:
        on_stage(f"Connecting to TP-7 over USB MTP (selector: {tp7_selector or 'latest'})")

    tmp_dir: tempfile.TemporaryDirectory[str] | None = None
    if keep_downloaded_wav:
        download_dir = resolved_out / "_tp7_downloads"
    else:
        tmp_dir = tempfile.TemporaryDirectory(prefix="stlipseven_tp7_")
        download_dir = Path(tmp_dir.name)

    try:
        dl_kwargs: dict[str, object] = {
            "destination_dir": download_dir,
            "selector": tp7_selector,
        }
        if on_progress is not None:
            dl_kwargs["on_progress"] = on_progress
        local_wav, tp7_file = download_tp7_wav(**dl_kwargs)  # type: ignore[arg-type]

        if on_stage:
            on_stage(f"Downloaded '{tp7_file.display_path}' ({tp7_file.size_bytes:,} bytes)")

        cfg = ProjectConfig(
            source_wav=local_wav,
            output_dir=resolved_out,
            project_name=project_name or local_wav.stem,
            daw=daw,  # type: ignore[arg-type]
            threshold_db=threshold_db,
            bpm=bpm,
            key=key,
            warp_clips=warp_clips,
            align_grid=align_grid,
            tempo_track=tempo_track,
            include_silent_tracks=include_silent_tracks,
            profile=profile,
            track_names=track_names or {},
        )
        if on_convert_progress is not None:
            proj_result = create_projects_from_wav(
                cfg,
                on_stage=on_stage,
                on_progress=on_convert_progress,
            )
        else:
            proj_result = create_projects_from_wav(cfg, on_stage=on_stage)
        return proj_result, tp7_file
    finally:
        if tmp_dir is not None:
            tmp_dir.cleanup()


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(text)
            fh.flush()
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def extract_stems_with_sidecar(
    source_path: str | Path,
    output_dir: str | Path,
    project_name: str | None = None,
    threshold_db: float = -70.0,
    bpm: float | None = None,
    key: str | None = None,
    profile: str = "default",
    tempo_track: int | None = None,
    track_names: dict[int, str] | None = None,
    include_silent: bool = False,
    on_stage: Callable[[str], None] | None = None,
    on_progress: Callable[[float], None] | None = None,
) -> ExtractResult:
    """Analyze a recording/archive and extract active 2-ch WAV stems plus a roughcut `stems.json` sidecar."""
    src_path = Path(source_path).expanduser().resolve()
    resolved_bkp = resolve_backup_path(src_path)
    source_format: RepackFormat = "wav"
    if resolved_bkp is not None:
        src_path, source_format = resolved_bkp

    if on_stage:
        on_stage(f"Analyzing {src_path.name}...")

    tmp_wv_dir: tempfile.TemporaryDirectory[str] | None = None
    working_source = src_path
    try:
        if source_format == "wv":
            if on_stage:
                on_stage(f"Unpacking WavPack archive: {src_path.name}")
            tmp_wv_dir = tempfile.TemporaryDirectory(prefix="stlipseven_wv_extract_")
            unpacked_wav = Path(tmp_wv_dir.name) / f"{src_path.stem}.wav"
            decode_wv_to_wav(src_path, unpacked_wav)
            working_source = unpacked_wav

        analysis = analyze_tp7_wav(
            wav_path=working_source,
            threshold_db=threshold_db,
            track_names=track_names,
            profile=profile,
            tempo_track=tempo_track,
            on_progress=(lambda p: on_progress(0.45 * max(0.0, min(1.0, p)))) if on_progress else None,
        )

        target_pairs = analysis.stereo_pairs if include_silent else analysis.active_pairs
        if not target_pairs:
            raise NoActiveAudioTracksError(
                f"No stereo pairs in '{src_path.name}' exceeded the silence threshold "
                f"of {threshold_db:.1f} dBFS. Try lowering --threshold-db (e.g. -90) "
                "or pass --include-silent."
            )

        raw_name = (project_name or "").strip() or (
            src_path.stem if src_path.suffix.lower() in (".wav", ".mka", ".wv", ".tp7") else src_path.name
        )
        resolved_name = sanitize_path_component(raw_name, fallback="TP7_Recording")
        out_root = Path(output_dir).expanduser().resolve()
        session_dir = out_root / resolved_name
        if session_dir == src_path.parent:
            session_dir = out_root / f"{resolved_name}_stems"
        session_dir.mkdir(parents=True, exist_ok=True)
        sidecar_path = session_dir / "stems.json"
        if sidecar_path.is_file():
            try:
                prev_meta = json.loads(sidecar_path.read_text(encoding="utf-8"))
                prev_tracks = prev_meta.get("tracks") if isinstance(prev_meta, dict) else None
            except (OSError, ValueError):
                prev_tracks = None
            if isinstance(prev_tracks, list):
                for entry in prev_tracks:
                    fname = entry.get("filename") if isinstance(entry, dict) else None
                    if isinstance(fname, str) and fname == Path(fname).name and fname.lower().endswith(".wav"):
                        cand = (session_dir / fname).resolve()
                        if cand != src_path and cand.parent == session_dir and cand.is_file():
                            cand.unlink(missing_ok=True)

        if on_stage:
            on_stage(
                f"Extracting {len(target_pairs)} stereo stem(s) "
                f"(out of {len(analysis.stereo_pairs)} total pairs)"
            )

        extracted = extract_active_stereo_pairs(
            analysis=analysis,
            stems_dir=session_dir,
            include_silent=include_silent,
            on_progress=(
                (lambda p: on_progress(0.45 + 0.50 * max(0.0, min(1.0, p))))
                if on_progress
                else None
            ),
        )
        analysis.source_path = src_path
    finally:
        if tmp_wv_dir is not None:
            tmp_wv_dir.cleanup()

    resolved_bpm = float(bpm) if bpm is not None and bpm > 0 else analysis.estimated_bpm
    if key and key.strip().lower() not in ("auto", "none"):
        resolved_root, resolved_scale = parse_key_signature(key)
    else:
        resolved_root, resolved_scale = analysis.estimated_root, analysis.estimated_scale
    resolved_key = f"{resolved_root} {resolved_scale}"

    tracks_payload: list[dict[str, Any]] = []
    for pair in extracted:
        stem_path = pair.stem_path or (session_dir / pair.stem_filename)
        peak_db = None if pair.peak_dbfs == float("-inf") else round(pair.peak_dbfs, 2)
        rms_db = None if pair.rms_dbfs == float("-inf") else round(pair.rms_dbfs, 2)
        tracks_payload.append(
            {
                "pair_index": int(pair.pair_index),
                "name": pair.name,
                "filename": pair.stem_filename,
                "path": str(stem_path),
                "channels": [int(pair.left_channel), int(pair.right_channel)],
                "peak_db": peak_db,
                "rms_db": rms_db,
                "is_active": bool(pair.has_audio),
            }
        )

    sidecar_payload: dict[str, Any] = {
        "schema_version": 1,
        "project_name": resolved_name,
        "source": {
            "path": str(src_path),
            "filename": src_path.name,
            "format": source_format,
            "sample_rate": int(analysis.sample_rate),
            "bit_depth": int(analysis.bit_depth),
            "num_channels": int(analysis.num_channels),
            "num_frames": int(analysis.num_frames),
            "duration_seconds": round(float(analysis.duration_seconds), 4),
            "file_size_bytes": int(analysis.file_size_bytes),
        },
        "bpm": round(resolved_bpm, 2),
        "key": resolved_key,
        "key_confidence": round(analysis.key_confidence, 3) if analysis.key_confidence is not None else None,
        "cue_markers": [c.to_dict() for c in analysis.cue_markers],
        "tracks": tracks_payload,
    }
    sidecar_path = session_dir / "stems.json"
    _write_json_atomic(sidecar_path, sidecar_payload)

    if on_progress:
        on_progress(1.0)
    if on_stage:
        on_stage(f"Extracted {len(extracted)} stem(s) + {sidecar_path.name}")

    return ExtractResult(
        project_name=resolved_name,
        source_path=src_path,
        output_dir=session_dir,
        sidecar_path=sidecar_path,
        analysis=analysis,
        resolved_bpm=resolved_bpm,
        resolved_key=resolved_key,
        extracted_stems=extracted,
    )


def _library_item_from_manifest(
    path: Path,
    fmt: RepackFormat,
    size_bytes: int,
    mtime: float,
    manifest: dict[str, Any],
) -> LibraryItem:
    raw_pairs = manifest.get("stereo_pairs")
    active_pairs: int | None = None
    total_pairs: int | None = None
    if isinstance(raw_pairs, list):
        total_pairs = len(raw_pairs)
        active_pairs = sum(1 for p in raw_pairs if isinstance(p, dict) and p.get("has_audio"))

    raw_dur = manifest.get("duration_seconds")
    dur = float(raw_dur) if isinstance(raw_dur, (int, float)) else None

    raw_bpm = manifest.get("detected_bpm") or manifest.get("metadata_bpm")
    bpm = float(raw_bpm) if isinstance(raw_bpm, (int, float)) and raw_bpm > 0 else None

    root = manifest.get("detected_root") or manifest.get("metadata_root")
    scale = manifest.get("detected_scale") or "major"
    key = f"{root} {scale}" if isinstance(root, str) and root.strip() else None

    return LibraryItem(
        path=path,
        format=fmt,
        size_bytes=size_bytes,
        duration_seconds=dur,
        active_pairs=active_pairs,
        total_pairs=total_pairs,
        bpm=bpm,
        key=key,
        mtime=mtime,
    )


_WV_SAMPLE_RATES: tuple[int, ...] = (
    6000, 8000, 9600, 11025, 12000, 16000, 22050, 24000,
    32000, 44100, 48000, 64000, 88200, 96000, 192000,
)


def _read_wv_duration_seconds(wv_path: Path) -> float | None:
    """Read duration in seconds from a 32-byte WavPack (`wvpk`) block header without decoding."""
    try:
        with open(wv_path, "rb") as fp:
            hdr = fp.read(32)
    except OSError:
        return None
    if len(hdr) < 32 or hdr[:4] != b"wvpk":
        return None
    total_samples = struct.unpack_from("<I", hdr, 12)[0]
    flags = struct.unpack_from("<I", hdr, 24)[0]
    sr_idx = (flags >> 23) & 0x0F
    if total_samples == 0xFFFFFFFF or sr_idx >= len(_WV_SAMPLE_RATES):
        return None
    sr = _WV_SAMPLE_RATES[sr_idx]
    return total_samples / float(sr) if sr > 0 else None


def scan_library_folder(
    directory: str | Path,
    *,
    cancel_event: CancellationToken | None = None,
) -> list[LibraryItem]:
    """Scan a local folder for `.wav`, `.mka`, `.tp7/`, and `.wv` files using lightweight metadata reads."""
    items: list[LibraryItem] = []
    for path, fmt in collect_repack_sources(directory, cancel_event=cancel_event):
        if cancellation_requested(cancel_event):
            break
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        size_bytes = _path_size_bytes(path)

        if fmt in ("mka", "flac"):
            try:
                manifest = _load_manifest(path)
                items.append(_library_item_from_manifest(path, fmt, size_bytes, mtime, manifest))
                continue
            except BackupError:
                pass
        elif fmt == "wav":
            try:
                with open(path, "rb") as fp:
                    hdr = _read_wav_headers(fp)
                sr = int(hdr["sample_rate"])
                block_align = int(hdr["block_align"])
                num_ch = int(hdr["num_channels"])
                data_size = int(hdr["data_size"])
                frames = data_size // block_align if block_align > 0 else 0
                dur = frames / float(sr) if sr > 0 else None
                total_pairs = num_ch // 2 if num_ch >= 2 else None
                bpm_val = hdr.get("metadata_bpm")
                bpm = float(bpm_val) if isinstance(bpm_val, (int, float)) and bpm_val > 0 else None
                root_val = hdr.get("metadata_root")
                key = f"{root_val} major" if isinstance(root_val, str) and root_val.strip() else None
                items.append(
                    LibraryItem(
                        path=path,
                        format="wav",
                        size_bytes=size_bytes,
                        duration_seconds=dur,
                        active_pairs=None,
                        total_pairs=total_pairs,
                        bpm=bpm,
                        key=key,
                        mtime=mtime,
                    )
                )
                continue
            except Exception:
                pass

        elif fmt == "wv":
            dur = _read_wv_duration_seconds(path)
            items.append(
                LibraryItem(
                    path=path,
                    format="wv",
                    size_bytes=size_bytes,
                    duration_seconds=dur,
                    mtime=mtime,
                )
            )
            continue

        items.append(LibraryItem(path=path, format=fmt, size_bytes=size_bytes, mtime=mtime))
    return items


__all__ = [
    "BackupError",
    "BackupFormat",
    "BackupResult",
    "ExtractResult",
    "LibraryItem",
    "NoActiveAudioTracksError",
    "RestoreResult",
    "analyze_tp7_wav",
    "backup_tp7_recordings",
    "backup_wav_file",
    "create_projects_from_tp7",
    "create_projects_from_wav",
    "extract_active_stereo_pairs",
    "extract_stems_with_sidecar",
    "restore_backup",
    "scan_library_folder",
]
