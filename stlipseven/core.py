# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""High-level orchestration API for StlipSeven (CLI & future GUI backend)."""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from pathlib import Path

from .ableton import generate_ableton_project
from .audio import analyze_wav_file, estimate_wav_beat_offset, extract_stereo_stems
from .logic import generate_logic_project
from .models import ProjectConfig, ProjectResult, StereoPairInfo, TP7DeviceFile, WavAnalysis
from .mtp import download_tp7_wav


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
    """Analyze a TP-7 multitrack WAV file and return per-stereo-pair audio metrics."""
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
    return extract_stereo_stems(
        analysis=analysis,
        output_dir=stems_dir,
        include_silent=include_silent,
        on_progress=on_progress,
    )


def create_projects_from_wav(
    config: ProjectConfig,
    on_stage: Callable[[str], None] | None = None,
) -> ProjectResult:
    """Analyze a TP-7 multitrack WAV, split non-silent stereo pairs, and build DAW project(s)."""
    if on_stage:
        on_stage(f"Analyzing TP-7 WAV file: {config.source_wav.name}")

    analysis = analyze_tp7_wav(
        wav_path=config.source_wav,
        threshold_db=config.threshold_db,
        track_names=config.track_names,
        profile=config.profile,
        tempo_track=config.tempo_track,
    )

    target_pairs = (
        analysis.stereo_pairs if config.include_silent_tracks else analysis.active_pairs
    )
    if not target_pairs:
        raise NoActiveAudioTracksError(
            f"No stereo pairs in '{config.source_wav.name}' exceeded the silence threshold "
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
    tmp_stems_dir: tempfile.TemporaryDirectory[str] | None = None
    if config.daw in ("ableton", "both"):
        ab_folder_name = (
            project_name if project_name.endswith(" Project") else f"{project_name} Project"
        )
        primary_stems_dir = output_dir / ab_folder_name / "Samples" / "Imported"
    else:
        tmp_stems_dir = tempfile.TemporaryDirectory(prefix="stlipseven_logic_stems_")
        primary_stems_dir = Path(tmp_stems_dir.name)

    try:
        if on_stage:
            on_stage(
                f"Extracting {len(target_pairs)} active stereo pair(s) "
                f"(out of {len(analysis.stereo_pairs)} total pairs)"
            )

        extracted = extract_active_stereo_pairs(
            analysis=analysis,
            stems_dir=primary_stems_dir,
            include_silent=config.include_silent_tracks,
        )

        resolved_bpm = (
            float(config.bpm)
            if config.bpm is not None and config.bpm > 0
            else analysis.estimated_bpm
        )
        grid_offset_seconds = 0.0
        if config.align_grid:
            if config.bpm is not None and config.bpm > 0 and abs(config.bpm - analysis.estimated_bpm) > 0.05:
                grid_offset_seconds = estimate_wav_beat_offset(
                    config.source_wav,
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

        result.extracted_stems = extracted
        return result
    finally:
        if tmp_stems_dir is not None:
            tmp_stems_dir.cleanup()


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
        proj_result = create_projects_from_wav(cfg, on_stage=on_stage)
        return proj_result, tp7_file
    finally:
        if tmp_dir is not None:
            tmp_dir.cleanup()
