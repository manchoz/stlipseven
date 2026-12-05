# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""High-level orchestration API for StlipSeven (CLI & future GUI backend)."""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from pathlib import Path

from .ableton import generate_ableton_project
from .audio import analyze_wav_file, estimate_wav_beat_offset, extract_stereo_stems
from .backup import (
    BackupError,
    backup_wav_file,
    decode_wv_to_wav,
    estimate_backup_beat_offset,
    extract_stems_from_tp7_backup,
    load_analysis_from_tp7_backup,
    resolve_backup_path,
    restore_backup,
)
from .logic import generate_logic_project
from .models import (
    BackupFormat,
    BackupResult,
    ProjectConfig,
    ProjectResult,
    RestoreResult,
    StereoPairInfo,
    TP7DeviceFile,
    WavAnalysis,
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


__all__ = [
    "BackupError",
    "BackupFormat",
    "BackupResult",
    "NoActiveAudioTracksError",
    "RestoreResult",
    "analyze_tp7_wav",
    "backup_tp7_recordings",
    "backup_wav_file",
    "create_projects_from_tp7",
    "create_projects_from_wav",
    "extract_active_stereo_pairs",
    "restore_backup",
]
