# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""Command-line interface for StlipSeven."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import TextIO

from . import __version__
from .audio import WavFormatError, generate_demo_tp7_wav
from .backup import (
    collect_repack_sources,
    publish_no_clobber,
    repack_backup,
    resolve_repack_source,
)
from .completions import generate_completion
from .config import StlipSevenConfig, get_config_path, load_config, reset_config
from .core import (
    BackupError,
    NoActiveAudioTracksError,
    analyze_tp7_wav,
    backup_wav_file,
    create_projects_from_tp7,
    create_projects_from_wav,
    extract_stems_with_sidecar,
    restore_backup,
)
from .models import (
    BackupResult,
    ExtractResult,
    ProjectConfig,
    ProjectResult,
    RepackResult,
    RestoreResult,
    WavAnalysis,
)
from .mtp import (
    _ACTIVE_CANCELLED_WORKER,
    TP7MtpError,
    backup_tp7_recordings,
    detect_te_usb_devices,
    download_tp7_wav,
    get_last_tp7_header_map,
    get_last_tp7_storage_info,
    inspect_tp7_wav_remote,
    is_libmtp_available,
    list_tp7_wav_files,
    query_tp7_midi_greet,
)
from .session import (
    SessionPlan,
    SessionPlanError,
    discover_session_plan,
    revalidate_session_plan,
)
from .session_archive import (
    SessionExtractResult,
    create_session_archive,
    extract_session_stems_with_sidecar,
    inspect_session_archive,
    is_session_archive,
    preflight_session_projects,
    restore_session_archive,
)
from .ui import add_ui_arguments, launch_from_namespace


def _parse_tp7_filename_datetime(filename: str) -> str | None:
    """Extract 'YYYY-MM-DD HH:MM:SS' from a TP-7 filename like '2026-01-29_232837_solo.wav'."""
    m = re.match(
        r"^(?P<y>\d{4})-?(?P<m>\d{2})-?(?P<d>\d{2})[_T -](?P<H>\d{2})-?(?P<M>\d{2})-?(?P<S>\d{2})(?:\D|$)",
        Path(filename).name,
    )
    if not m:
        return None
    try:
        dt = datetime(
            int(m.group("y")),
            int(m.group("m")),
            int(m.group("d")),
            int(m.group("H")),
            int(m.group("M")),
            int(m.group("S")),
        )
    except ValueError:
        return None
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _format_db(val: float) -> str:
    if val == float("-inf"):
        return "   -inf dB"
    return f"{val:7.1f} dB"


class _TransferProgressBar:
    """Render a single-line transfer progress bar for MTP downloads."""

    def __init__(self, stream: TextIO | None = None, width: int = 28) -> None:
        self.stream = stream if stream is not None else sys.stderr
        self.width = width
        self.is_tty = bool(getattr(self.stream, "isatty", lambda: False)())
        self._started_at: float | None = None
        self._last_update = 0.0
        self._last_pct = -1
        self._active = False

    @staticmethod
    def _fmt_duration(seconds: float) -> str:
        total_s = max(0, int(round(seconds)))
        h, rem = divmod(total_s, 3600)
        m, s = divmod(rem, 60)
        return f"{h}:{m:02d}:{s:02d}" if h > 0 else f"{m:02d}:{s:02d}"

    def update(self, sent: int, total: int) -> None:
        now = time.monotonic()
        if self._started_at is None:
            self._started_at = now
        elapsed = max(0.0, now - self._started_at)
        rate_bps = (sent / elapsed) if elapsed >= 0.1 and sent > 0 else 0.0
        speed_str = f"{rate_bps / (1024 * 1024):.1f} MB/s" if rate_bps > 0 else "-- MB/s"
        elapsed_str = self._fmt_duration(elapsed)
        sent_mb = sent / (1024 * 1024)

        if total > 0:
            pct = min(100.0, max(0.0, (sent / total) * 100.0))
            pct_int = int(pct)
            done = sent >= total
            if self.is_tty:
                if not done and pct_int == self._last_pct and (now - self._last_update) < 0.08:
                    return
            else:
                bucket = pct_int // 25
                last_bucket = -1 if self._last_pct < 0 else self._last_pct // 25
                if not done and bucket == last_bucket:
                    return
            filled = int(round(self.width * pct / 100.0))
            bar = "#" * filled + "-" * (self.width - filled)
            total_mb = total / (1024 * 1024)
            if sent >= total:
                eta_str = "00:00"
            elif rate_bps > 0:
                eta_str = self._fmt_duration((total - sent) / rate_bps)
            else:
                eta_str = "--:--"
            line = (
                f"  Transferring [{bar}] {pct:5.1f}% ({sent_mb:.1f} / {total_mb:.1f} MB)"
                f" | {speed_str} | {elapsed_str} / ETA {eta_str}"
            )
            self._last_pct = pct_int
        else:
            if not self.is_tty and self._last_update > 0 and (now - self._last_update) < 1.0:
                return
            if self.is_tty and (now - self._last_update) < 0.08:
                return
            line = f"  Transferring ... {sent_mb:.1f} MB | {speed_str} | {elapsed_str}"

        if self.is_tty:
            self.stream.write(f"\r{line}\033[K")
            self._active = True
        else:
            self.stream.write(f"{line}\n")
        self.stream.flush()
        self._last_update = now

    def finish(self) -> None:
        if self._active:
            self.stream.write("\n")
            self.stream.flush()
        self._active = False


def _render_meter_bar(peak_db: float, threshold_db: float, width: int = 20) -> str:
    """Render an ASCII level meter bar from -90 dBFS to 0 dBFS."""
    floor_db = -90.0
    if peak_db == float("-inf") or peak_db <= floor_db:
        filled = 0
    else:
        ratio = min(1.0, max(0.0, (peak_db - floor_db) / (0.0 - floor_db)))
        filled = int(round(ratio * width))
    thresh_ratio = min(1.0, max(0.0, (threshold_db - floor_db) / (0.0 - floor_db)))
    thresh_pos = min(width - 1, max(0, int(round(thresh_ratio * width))))

    chars: list[str] = []
    for i in range(width):
        if i == thresh_pos and i >= filled:
            chars.append("|")
        elif i < filled:
            chars.append("#" if peak_db > threshold_db else ".")
        else:
            chars.append("-")
    return "[" + "".join(chars) + "]"


def _parse_track_names(items: Sequence[str] | None) -> dict[int, str]:
    """Parse --track-name entries like '1=OP-XY' or '3:TX-6 Synth'."""
    result: dict[int, str] = {}
    if not items:
        return result
    for raw in items:
        sep = "=" if "=" in raw else (":" if ":" in raw else None)
        if not sep:
            raise ValueError(
                f"Invalid --track-name '{raw}'. Expected format '<pair_num>=<name>' (e.g. '1=OP-XY')."
            )
        k_str, val = raw.split(sep, 1)
        pair_idx = int(k_str.strip())
        if not 1 <= pair_idx <= 6:
            raise ValueError(f"Stereo pair index must be between 1 and 6 (got {pair_idx}).")
        result[pair_idx] = val.strip()
    return result


def print_analysis_summary(analysis: WavAnalysis) -> None:
    """Print a formatted table of the TP-7 WAV file and its 6 stereo pairs."""
    size_mb = analysis.file_size_bytes / (1024 * 1024)
    print(f"\nTP-7 Multitrack WAV: {analysis.source_path.name}")
    print(
        f"  Format     : {analysis.num_channels} ch | {analysis.sample_rate} Hz | "
        f"{analysis.bit_depth}-bit {analysis.sample_format.upper()}"
    )
    print(
        f"  Duration   : {analysis.duration_seconds:.2f}s ({analysis.num_frames:,} frames) | "
        f"{size_mb:.2f} MB"
    )
    print(f"  Threshold  : {analysis.threshold_db:.1f} dBFS")
    bpm_parts: list[str] = []
    if analysis.detected_bpm is not None:
        bpm_parts.append(f"{analysis.detected_bpm:.1f} BPM (detected)")
    elif analysis.estimated_bpm:
        bpm_parts.append(f"{analysis.estimated_bpm:.1f} BPM")
    if analysis.metadata_bpm is not None:
        bpm_parts.append(f"TP-7 Meta: {analysis.metadata_bpm:.1f} BPM")
    if analysis.tempo_pair_index is not None:
        bpm_parts.append(f"Anchor: Track {analysis.tempo_pair_index}")
    if analysis.beat_offset_seconds > 0.0:
        bpm_parts.append(f"Beat Offset: {analysis.beat_offset_seconds:.3f}s")
    if bpm_parts:
        print(f"  Tempo      : {' | '.join(bpm_parts)}")

    key_parts: list[str] = []
    if analysis.detected_root and analysis.detected_scale:
        conf_pct = (
            f" ({int(round((analysis.key_confidence or 0.0) * 100))}%)"
            if analysis.key_confidence
            else ""
        )
        key_parts.append(f"{analysis.estimated_key}{conf_pct} (detected)")
    elif analysis.metadata_root:
        key_parts.append(f"{analysis.metadata_root} (metadata)")
    if key_parts:
        print(f"  Musical Key: {' | '.join(key_parts)}")
    if analysis.cue_markers:
        cues_str = ", ".join(
            f"{c.label}@{c.time_seconds:.2f}s" for c in analysis.cue_markers
        )
        print(f"  Cue Markers: {len(analysis.cue_markers)} ({cues_str})")
    print()
    print(
        "  Pair  Channels   Track Name            Peak dBFS    RMS dBFS   Level Meter            Status"
    )
    print(
        "  ----  ---------  --------------------  ----------  ----------  ---------------------  ----------"
    )
    for pair in analysis.stereo_pairs:
        ch_str = f"Ch {pair.left_channel:2d}-{pair.right_channel:<2d}"
        meter = _render_meter_bar(pair.peak_dbfs, analysis.threshold_db)
        if pair.has_audio:
            status = "ACTIVE [✓]"
        elif pair.is_digital_zero:
            status = "SILENT (0)"
        else:
            status = "NOISE (<thr)"
        print(
            f"   #{pair.pair_index}   {ch_str:<9}  {pair.name:<20.20}  "
            f"{_format_db(pair.peak_dbfs)}  {_format_db(pair.rms_dbfs)}  {meter}  {status}"
        )
    print(
        f"\n  Active Stereo Pairs: {len(analysis.active_pairs)} / {len(analysis.stereo_pairs)}\n"
    )


def print_project_result(result: ProjectResult) -> None:
    """Print generated DAW project paths."""
    print_analysis_summary(result.analysis)
    key_info = f", {result.resolved_key}" if result.resolved_key else ""
    grid_info = (
        f", grid aligned +{result.grid_offset_seconds:.3f}s"
        if result.grid_offset_seconds > 0.0
        else ""
    )
    print(
        f"Generated Project '{result.project_name}' "
        f"({len(result.extracted_stems)} stereo tracks, {result.resolved_bpm:.1f} BPM{key_info}{grid_info}):"
    )
    if result.ableton_als_path:
        print(f"  [Ableton Live] Project Folder : {result.ableton_project_dir}")
        print(f"  [Ableton Live] Live Set (.als): {result.ableton_als_path}")
    if result.logic_bundle_path:
        print(f"  [Logic Pro]    Project Folder : {result.logic_project_dir}")
        print(f"  [Logic Pro]    Bundle (.logicx): {result.logic_bundle_path}")
        print(f"  [Logic Pro]    Timeline XML   : {result.logic_fcpxml_path}")
    print()


def _open_generated_projects(result: ProjectResult) -> None:
    """Open generated project(s) on macOS if --open was passed."""
    open_bin = shutil.which("open") or ("/usr/bin/open" if Path("/usr/bin/open").is_file() else None)
    if not open_bin:
        return
    if result.ableton_als_path and result.ableton_als_path.is_file():
        subprocess.run([open_bin, str(result.ableton_als_path)], check=False)
    if result.logic_bundle_path and result.logic_bundle_path.exists():
        subprocess.run([open_bin, str(result.logic_bundle_path)], check=False)


def _add_convert_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "wav_file",
        nargs="?",
        help="Path to the multitrack WAV file exported from TP-7 (omit if using --from-tp7).",
    )
    parser.add_argument(
        "--from-tp7",
        action="store_true",
        help="Fetch the multitrack WAV file directly from a connected TP-7 via USB MTP.",
    )
    parser.add_argument(
        "--tp7-file",
        default="latest",
        help="When using --from-tp7, specify 'latest' (default), an MTP File ID, or filename substring.",
    )
    parser.add_argument(
        "-d",
        "--daw",
        choices=["ableton", "logic", "both"],
        default=None,
        help="Target DAW project format to generate: 'ableton', 'logic', or 'both' (default: saved config or both).",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        default=None,
        help="Directory where the DAW project folder(s) will be created (default: saved config or user's home directory).",
    )
    parser.add_argument(
        "-n",
        "--name",
        default=None,
        help="Custom project name (defaults to the WAV file's stem name).",
    )
    parser.add_argument(
        "-t",
        "--threshold-db",
        type=float,
        default=None,
        help="Silence detection threshold in dBFS; stereo pairs at or below this peak level are omitted (default: saved config or -70.0).",
    )
    parser.add_argument(
        "--bpm",
        type=float,
        default=None,
        help="Project tempo in BPM (default: auto-detected from audio).",
    )
    parser.add_argument(
        "--tempo-track",
        type=int,
        default=None,
        choices=[1, 2, 3, 4, 5, 6],
        help="Stereo pair (1..6) used to detect tempo and beat grid phase (default: Track 1 when active).",
    )
    parser.add_argument(
        "--align-grid",
        action="store_true",
        help="Align all active tracks on Bar 1 Beat 1 using the anchor track's detected beat offset.",
    )
    parser.add_argument(
        "-k",
        "--key",
        default=None,
        help="Project musical key/scale (e.g. 'C#m', 'F minor', 'C major'); default is auto-detected from audio.",
    )
    parser.add_argument(
        "--warp",
        action="store_true",
        help="Enable clip warping in Ableton Live (default: unwarped linear stems).",
    )
    parser.add_argument(
        "--include-silent",
        action="store_true",
        help="Include all 6 stereo pairs even if silent (overrides silence filtering).",
    )
    parser.add_argument(
        "--profile",
        choices=["default", "opxy"],
        default=None,
        help="Preset track naming profile ('default' or 'opxy' where Track 1 is 'OP-XY Submix (Drums/Bass/Keys)').",
    )
    parser.add_argument(
        "--no-config",
        action="store_true",
        help="Ignore saved config.json and use built-in defaults.",
    )
    parser.add_argument(
        "--track-name",
        action="append",
        metavar="PAIR=NAME",
        help="Custom name for a stereo pair (1..6), e.g. --track-name '1=TX-6 Main' --track-name '2=OP-XY'.",
    )
    parser.add_argument(
        "--open",
        action="store_true",
        help="Open the generated project in Ableton Live / Logic Pro after creation.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output result as machine-readable JSON.",
    )


def print_extract_result(result: ExtractResult) -> None:
    print()
    print(f"Extracted Stems: {result.project_name}")
    print(f"  Source        : {result.source_path}")
    print(f"  Output Folder : {result.output_dir}")
    print(f"  Sidecar JSON  : {result.sidecar_path}")
    print(f"  Tempo / Key   : {result.resolved_bpm:.2f} BPM  |  {result.resolved_key}")
    print(f"  Stems ({len(result.extracted_stems)}):")
    for stem in result.extracted_stems:
        print(f"    - [{stem.channel_range_label}] {stem.name} -> {stem.stem_filename}")
    print()


def print_session_extract_result(result: SessionExtractResult) -> None:
    print()
    print(f"Extracted Session Stems: {result.project_id}")
    print(f"  Source Archive: {result.archive_path}")
    print(f"  Output Folder : {result.output_dir}")
    print(f"  Sidecar JSON  : {result.sidecar_path}")
    mode = "active only" if result.active_only else "all tracks"
    print(f"  Threshold     : {result.threshold_db:.1f} dBFS ({mode})")
    print(f"  Stems ({len(result.tracks)}):")
    for track in result.tracks:
        state = "active" if track.active else "silent"
        print(
            f"    - {track.logical_name} ({track.layout}, {track.channels}ch "
            f"{track.bit_depth}-bit/{track.sample_rate} Hz, {state}) -> {track.filename}"
        )
    print()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="stlipseven",
        description=(
            "StlipSeven: Field-recorder multitrack archive manager for analyzing recordings, "
            "lossless format repacking (.mka, .tp7/, .wv, .wav), and roughcut stem extraction "
            "(with Ableton Live & Logic Pro export available under 'legacy daw')."
        ),
    )
    parser.add_argument(
        "-V", "--version", action="version", version=f"stlipseven {__version__}"
    )

    subparsers = parser.add_subparsers(dest="command")

    # 1. `extract` subcommand (primary roughcut stem export)
    p_extract = subparsers.add_parser(
        "extract",
        help="Extract stems and a stems.json sidecar from a recording, backup archive, or session archive.",
    )
    p_extract.add_argument(
        "source",
        help="Path to a multitrack WAV file, .tp7/ backup bundle, .mka/.wv archive, or session .mka archive.",
    )
    p_extract.add_argument(
        "-o",
        "--output-dir",
        default=None,
        help="Destination directory for extracted stem folder (default: saved config stems_output_dir or home).",
    )
    p_extract.add_argument(
        "-n",
        "--name",
        default=None,
        help="Custom output folder name (default: source stem for recordings/legacy archives; session project_id for session archives).",
    )
    p_extract.add_argument(
        "-t",
        "--threshold-db",
        type=float,
        default=None,
        help="Silence detection threshold in dBFS (default: saved config or -70.0).",
    )
    p_extract.add_argument(
        "--bpm",
        type=float,
        default=None,
        help="Override tempo in BPM (default: auto-detected from audio).",
    )
    p_extract.add_argument(
        "-k",
        "--key",
        default=None,
        help="Override musical key/scale (e.g. 'C#m', 'F minor'); default is auto-detected.",
    )
    p_extract.add_argument(
        "--profile",
        choices=["default", "opxy"],
        default=None,
        help="Preset track naming profile ('default' or 'opxy').",
    )
    p_extract.add_argument(
        "--tempo-track",
        type=int,
        default=None,
        choices=[1, 2, 3, 4, 5, 6],
        help="Stereo pair (1..6) used for tempo analysis (default: Track 1 when active).",
    )
    p_extract.add_argument(
        "--track-name",
        action="append",
        metavar="PAIR=NAME",
        help="Custom name for a stereo pair (1..6).",
    )
    p_extract.add_argument(
        "--include-silent",
        action="store_true",
        help="Extract all stereo pairs even if silent, overriding silence filtering (legacy stereo-pair extraction; session archives include all tracks by default).",
    )
    p_extract.add_argument(
        "--active-only",
        action="store_true",
        help="Session archives only: extract only tracks active under the silence threshold (default: all tracks, including silent ones and an archived MIX).",
    )
    p_extract.add_argument(
        "--no-config",
        action="store_true",
        help="Ignore saved config.json and use built-in defaults.",
    )
    p_extract.add_argument(
        "--json",
        action="store_true",
        help="Output extraction result as machine-readable JSON.",
    )

    # 1b. `legacy` subcommand group (`legacy daw`)
    p_legacy = subparsers.add_parser(
        "legacy",
        help="Legacy DAW project exporters (Ableton Live & Logic Pro).",
    )
    legacy_sub = p_legacy.add_subparsers(dest="legacy_command")
    p_legacy_daw = legacy_sub.add_parser(
        "daw",
        help="Generate Ableton Live (.als) and/or Apple Logic Pro (.logicx / .fcpxml) project(s).",
    )
    _add_convert_arguments(p_legacy_daw)

    # 1c. `convert` deprecated alias
    p_convert = subparsers.add_parser(
        "convert",
        help="[Deprecated] Alias for 'legacy daw' (Ableton/Logic project export).",
    )
    _add_convert_arguments(p_convert)

    # 2. `inspect` subcommand
    p_inspect = subparsers.add_parser(
        "inspect",
        help="Inspect a TP-7 multitrack WAV, .tp7/ backup, .mka, or .wv archive and show levels for all stereo pairs.",
    )
    p_inspect.add_argument("wav_file", help="Path to the TP-7 WAV file, .tp7/ backup bundle, .mka (legacy or session) archive, or .wv archive to inspect.")
    p_inspect.add_argument(
        "-t",
        "--threshold-db",
        type=float,
        default=None,
        help="Silence detection threshold in dBFS (default: saved config or -70.0).",
    )
    p_inspect.add_argument(
        "--profile",
        choices=["default", "opxy"],
        default=None,
        help="Preset track naming profile ('default' or 'opxy').",
    )
    p_inspect.add_argument(
        "--no-config",
        action="store_true",
        help="Ignore saved config.json and use built-in defaults.",
    )
    p_inspect.add_argument(
        "--tempo-track",
        type=int,
        default=None,
        choices=[1, 2, 3, 4, 5, 6],
        help="Stereo pair (1..6) used for tempo and beat-offset analysis (default: Track 1 when active).",
    )
    p_inspect.add_argument(
        "--track-name",
        action="append",
        metavar="PAIR=NAME",
        help="Custom name for a stereo pair (1..6).",
    )
    p_inspect.add_argument(
        "--json", action="store_true", help="Output analysis as JSON."
    )

    # 3. `tp7` subcommand (MTP device operations)
    p_tp7 = subparsers.add_parser(
        "tp7",
        help="Interact directly with a TP-7 recorder over USB MTP.",
        description=(
            "Interact directly with a TP-7 recorder over USB MTP. "
            "To put the TP-7 into MTP mode, hold Stop while turning Power on (Power + Stop)."
        ),
    )
    p_tp7.add_argument(
        "tp7_action",
        nargs="?",
        choices=["list", "inspect", "pull", "backup", "status"],
        default="list",
        help="Action: 'list' WAV recordings, 'inspect' a remote WAV header (--peak for audio), 'pull' to disk, 'backup' losslessly, or 'status'.",
    )
    p_tp7.add_argument(
        "tp7_target",
        nargs="?",
        default=None,
        help="Optional target for 'inspect'/'pull'/'backup' ('latest', 'all', File ID, or filename substring).",
    )
    p_tp7.add_argument(
        "--file",
        default=None,
        help="For 'inspect'/'pull'/'backup': 'latest' (default for inspect/pull), 'all' (default for backup), MTP File ID, or filename substring.",
    )
    p_tp7.add_argument(
        "-o",
        "--output-dir",
        default=None,
        help="For 'pull'/'backup': destination directory (default: saved config or user's home directory).",
    )
    p_tp7.add_argument(
        "--format",
        choices=["flac", "wv", "mka"],
        default=None,
        help="For 'backup': lossless format: 'mka' (Matroska single file, default when MKVToolNix is installed), 'flac' (.tp7/ FLAC bundle), or 'wv' (WavPack single file).",
    )
    p_tp7.add_argument(
        "--include-silent",
        action="store_true",
        help="For 'backup': also compress silent/digital-zero tracks instead of omitting them.",
    )
    p_tp7.add_argument(
        "--profile",
        choices=["default", "opxy"],
        default=None,
        help="For 'backup': preset track naming profile saved into manifest.json ('default' or 'opxy').",
    )
    p_tp7.add_argument(
        "--force",
        action="store_true",
        help="For 'backup': re-compress even if an up-to-date backup already exists on disk, or overwrite an existing non-matching file at the target path.",
    )
    p_tp7.add_argument(
        "--flat",
        action="store_true",
        help="For 'backup': save all backups directly into --output-dir without preserving TP-7 subfolders.",
    )
    p_tp7.add_argument(
        "--sort",
        choices=["id", "size", "date", "path", "duration", "channels"],
        default=None,
        help="For 'list': sort recordings by 'id', 'size', 'date', 'path', 'duration', or 'channels'.",
    )
    p_tp7.add_argument(
        "--desc",
        action="store_true",
        help="For 'list': reverse the sort order (descending).",
    )
    p_tp7.add_argument(
        "-l",
        "--details",
        action="store_true",
        help="For 'list': also read WAV headers to display Format and BPM columns.",
    )
    p_tp7.add_argument(
        "--peak",
        action="store_true",
        help="For 'inspect': read a short audio slice via MTP to measure per-pair peak/RMS levels without downloading.",
    )
    p_tp7.add_argument(
        "--peak-seconds",
        type=float,
        default=1.0,
        help="For 'inspect --peak': seconds of audio to sample from the middle of the file (default: 1.0).",
    )
    p_tp7.add_argument(
        "--threshold-db",
        type=float,
        default=None,
        help="For 'inspect --peak'/'backup': silence threshold in dBFS (default: saved config or -70.0).",
    )
    p_tp7.add_argument(
        "--no-config",
        action="store_true",
        help="Ignore saved config.json and use built-in defaults.",
    )
    p_tp7.add_argument("--json", action="store_true", help="Output as JSON.")

    # 3b. `backup` subcommand (local WAV -> lossless .tp7/ or .wv)
    p_backup = subparsers.add_parser(
        "backup",
        help="Losslessly compress local TP-7 multitrack WAV file(s) into .mka (Matroska), .tp7/ (FLAC) or .wv (WavPack).",
    )
    p_backup.add_argument(
        "source",
        help="Path to a TP-7 multitrack WAV file or a directory containing WAV recordings.",
    )
    p_backup.add_argument(
        "-o",
        "--output-dir",
        default=None,
        help="Destination directory for backups (default: saved config or user's home directory).",
    )
    p_backup.add_argument(
        "--format",
        choices=["flac", "wv", "mka"],
        default=None,
        help="Lossless backup format: 'mka' (Matroska single file, default when MKVToolNix is installed), 'flac' (<stem>.tp7/ bundle), or 'wv' (WavPack single file).",
    )
    p_backup.add_argument(
        "-t",
        "--threshold-db",
        type=float,
        default=None,
        help="Silence detection threshold in dBFS for omitting silent pairs in .tp7/ bundles (default: saved config or -70.0).",
    )
    p_backup.add_argument(
        "--include-silent",
        action="store_true",
        help="Also compress silent/digital-zero stereo pairs instead of omitting them.",
    )
    p_backup.add_argument(
        "--profile",
        choices=["default", "opxy"],
        default=None,
        help="Preset track naming profile saved into manifest.json ('default' or 'opxy').",
    )
    p_backup.add_argument(
        "--no-config",
        action="store_true",
        help="Ignore saved config.json and use built-in defaults.",
    )
    p_backup.add_argument(
        "--track-name",
        action="append",
        metavar="PAIR=NAME",
        help="Custom name for a stereo pair (1..6) saved into manifest.json.",
    )
    p_backup.add_argument(
        "--force",
        action="store_true",
        help="Re-compress even if an up-to-date backup already exists, or overwrite an existing non-matching file at the target path.",
    )
    p_backup.add_argument("--json", action="store_true", help="Output backup result(s) as JSON.")

    # 3c. `restore` subcommand (.tp7/ or .wv -> bit-exact multitrack WAV;
    # session archive -> one WAV per logical track)
    p_restore = subparsers.add_parser(
        "restore",
        help="Restore a .tp7/ FLAC bundle, .mka Matroska file, or .wv WavPack archive back into a multitrack WAV; a session archive restores as one WAV per logical track.",
    )
    p_restore.add_argument(
        "backup_path",
        help="Path to a .tp7/ backup directory, its manifest.json, an .mka Matroska file (backup or session archive), or a .wv WavPack archive.",
    )
    p_restore.add_argument(
        "-o",
        "--output",
        default=None,
        help="Output WAV path or directory for backups (default: next to the backup with the original filename); for session archives, the output directory (default: a new <project>_restored/ next to the archive).",
    )
    p_restore.add_argument("--json", action="store_true", help="Output restore result as JSON.")
    p_restore.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing output file (legacy backups only; session archives always refuse to overwrite).",
    )

    # 3d. `repack` subcommand (lossless format-to-format translation)
    p_repack = subparsers.add_parser(
        "repack",
        help="Translate backups or WAV recordings losslessly between .mka, .tp7/ (flac), .wv, and .wav.",
        description=(
            "Translate backups or WAV recordings losslessly between .mka, .tp7/ (flac), .wv, and .wav.\n"
            "Session archives (.mka carrying a session.json manifest) are not repackable in v1:\n"
            "use 'stlipseven inspect', 'stlipseven restore', or 'stlipseven extract' on them instead."
        ),
    )
    p_repack.add_argument(
        "source",
        help="Source .tp7/ bundle, manifest.json, .mka, .wv, .wav file, or directory to scan recursively.",
    )
    p_repack.add_argument(
        "--to",
        required=True,
        choices=["mka", "flac", "wv", "wav"],
        help="Target format: mka, flac (.tp7/ bundle), wv (WavPack), or wav.",
    )
    p_repack.add_argument(
        "--from",
        dest="from_format",
        default=None,
        choices=["mka", "flac", "wv", "wav"],
        help="Optional source format filter when repacking a directory.",
    )
    p_repack.add_argument(
        "-o",
        "--output-dir",
        default=None,
        help="Output directory (default: next to each source; mirrors relative subfolders unless --flat).",
    )
    p_repack.add_argument(
        "--flat",
        action="store_true",
        help="When repacking a directory into --output-dir, place all outputs directly in --output-dir.",
    )
    p_repack.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing target files/bundles, including targets that are not valid repacks of the source.",
    )
    p_repack.add_argument(
        "--delete-source",
        action="store_true",
        help="Delete the original source after the repacked target is verified (never deletes on skip).",
    )
    p_repack.add_argument(
        "--include-silent",
        action="store_true",
        help="Include silent stereo pairs when encoding from .wav or .wv.",
    )
    p_repack.add_argument(
        "-t",
        "--threshold-db",
        type=float,
        default=-70.0,
        help="Silence threshold in dBFS when encoding from .wav or .wv (default: -70.0).",
    )
    p_repack.add_argument(
        "--profile",
        choices=["default", "opxy"],
        default="default",
        help="Track naming profile when encoding from .wav or .wv (default: default).",
    )
    p_repack.add_argument("--json", action="store_true", help="Output repack result(s) as JSON.")

    # 4. `demo-wav` subcommand
    p_demo = subparsers.add_parser(
        "demo-wav",
        help="Generate a synthetic 12-channel 24-bit/48kHz TP-7 WAV file for testing.",
    )
    p_demo.add_argument(
        "output_wav",
        nargs="?",
        default="TP7_Demo_12ch.wav",
        help="Output WAV file path (default: TP7_Demo_12ch.wav).",
    )
    p_demo.add_argument(
        "--duration",
        type=float,
        default=4.0,
        help="Duration in seconds (default: 4.0).",
    )
    p_demo.add_argument(
        "--sample-rate",
        type=int,
        default=48000,
        choices=[44100, 48000, 96000],
        help="Sample rate in Hz (default: 48000).",
    )
    p_demo.add_argument(
        "--bit-depth",
        type=int,
        default=24,
        choices=[16, 24, 32],
        help="Bit depth (default: 24).",
    )
    p_demo.add_argument(
        "--active-pairs",
        default="1,3,5",
        help="Comma-separated list of active stereo pairs 1..6 (default: '1,3,5').",
    )

    # 5. `ui` subcommand
    p_ui = subparsers.add_parser(
        "ui",
        help="Launch the optional PyQt6 Field desktop UI.",
        description=(
            "Launch the StlipSeven desktop UI (requires optional PyQt6 dependency: "
            'uv tool install "stlipseven[ui]" or pip install "stlipseven[ui]").'
        ),
    )
    add_ui_arguments(p_ui)

    # 5b. `install-app` subcommand (macOS .app bundle)
    p_install_app = subparsers.add_parser(
        "install-app",
        help="Install (or remove) StlipSeven.app in ~/Applications for macOS Dock & Finder.",
        description=(
            "Build and install a signed StlipSeven.app macOS application bundle with the custom "
            "Field icon, document-drop support (.wav/.tp7/.wv), and Keep-in-Dock support."
        ),
    )
    p_install_app.add_argument(
        "--dest",
        default=None,
        help="Target Applications directory (default: ~/Applications).",
    )
    p_install_app.add_argument(
        "--system",
        action="store_true",
        help="Install into /Applications instead of ~/Applications.",
    )
    p_install_app.add_argument(
        "--uninstall",
        action="store_true",
        help="Remove StlipSeven.app from the target directory.",
    )
    p_install_app.add_argument(
        "--launch",
        "--open",
        dest="launch",
        action="store_true",
        help="Open StlipSeven.app immediately after installing.",
    )

    # 6. `completions` subcommand
    p_completions = subparsers.add_parser(
        "completions",
        help="Generate shell completion script for bash, zsh, or fish.",
    )
    p_completions.add_argument(
        "shell",
        choices=["bash", "zsh", "fish"],
        help="Target shell ('bash', 'zsh', or 'fish').",
    )

    # 7. `help` subcommand (extended recursive help)
    p_help = subparsers.add_parser(
        "help",
        help="Show extended help for all commands recursively.",
    )
    p_help.add_argument(
        "topic",
        nargs="?",
        default=None,
        help="Optional subcommand name to show extended help for.",
    )

    # 8. `examples` subcommand
    p_examples = subparsers.add_parser(
        "examples",
        help="Show curated usage examples by workflow.",
    )
    p_examples.add_argument(
        "topic",
        nargs="?",
        choices=list(_EXAMPLE_SECTIONS.keys()),
        default=None,
        help="Optional topic to filter examples ('extract', 'backup', 'inspect', 'tp7', 'ui', 'config', 'completions', 'legacy', 'session').",
    )

    # 9. `config` subcommand
    p_config = subparsers.add_parser(
        "config",
        help="Inspect or reset persistent StlipSeven configuration (config.json).",
    )
    p_config.add_argument(
        "config_action",
        nargs="?",
        choices=["show", "path", "reset"],
        default="show",
        help="Action: 'show' active configuration (default), 'path' to config.json, or 'reset' to defaults.",
    )
    p_config.add_argument(
        "--json",
        action="store_true",
        help="Output as machine-readable JSON.",
    )

    # 12. `session` subcommand (independent field-recorder WAVs -> session archives)
    p_session = subparsers.add_parser(
        "session",
        help="Discover, validate, and archive multi-file session projects (Tascam X8 recorder layouts or any folder of WAVs).",
        description=(
            "Work with independent field-recorder WAVs (one file per track) as a single "
            "session. 'create' discovers recorder projects (X8 prefix layouts, or any "
            "X8-free folder of WAVs forming one project — leading <number>_ files keep "
            "their track number, numberless files append in sorted order), "
            "validates topology/formats/alignment, and displays a reviewable JSON session plan. Interactive approval "
            "or --yes creates one lossless .mka session archive per approved project in "
            "the same invocation; anything else writes nothing. '--edit' opens the plan "
            "in $EDITOR for reviewed corrections (revalidated before confirmation); "
            "'--plan-out' preserves the final approved plan for audit."
        ),
    )
    session_sub = p_session.add_subparsers(dest="session_command")
    p_session_create = session_sub.add_parser(
        "create",
        help="Discover recorder projects, review the session plan, and create archives on approval.",
    )
    p_session_create.add_argument(
        "folder",
        help="Folder to scan (recursively) for session projects (X8 prefix layouts, or any X8-free folder of WAVs as one project).",
    )
    p_session_create.add_argument(
        "-o",
        "--output-dir",
        default=None,
        help="Destination directory for session archives (default: saved config backup_output_dir or home).",
    )
    p_session_create.add_argument(
        "--yes",
        action="store_true",
        help="Accept the displayed plan and create the session archive(s) without interactive confirmation (for automation).",
    )
    p_session_create.add_argument(
        "--edit",
        action="store_true",
        help=(
            "Open the displayed JSON plan in $EDITOR within this invocation, revalidate "
            "the edited plan, and ask for confirmation (mutually exclusive with --yes; "
            "requires an interactive TTY)."
        ),
    )
    p_session_create.add_argument(
        "--plan-out",
        default=None,
        metavar="PATH",
        help=(
            "After approval, write the final approved plan (including all edits) as JSON "
            "to PATH for audit; never overwrites an existing file and writes nothing "
            "unless the plan is approved."
        ),
    )
    p_session_create.add_argument(
        "-t",
        "--threshold-db",
        type=float,
        default=None,
        help=(
            "Creation-time silence threshold in dBFS: classifies active tracks for the "
            "cached tempo/key analysis and is stored as the analysis settings label "
            "(default: saved config or -70.0)."
        ),
    )
    p_session_create.add_argument(
        "--tempo-track",
        type=int,
        default=None,
        help=(
            "Recorder track number whose logical track drives the cached tempo analysis "
            "(default: lowest-numbered active non-MIX track; an explicit missing, "
            "silent, or non-positive choice fails creation)."
        ),
    )
    p_session_create.add_argument(
        "--no-config",
        action="store_true",
        help="Ignore saved config.json and use built-in defaults.",
    )

    return parser


def _effective_config(args: argparse.Namespace) -> StlipSevenConfig:
    if getattr(args, "no_config", False):
        return StlipSevenConfig()
    return load_config()


def _resolve_threshold_db(args: argparse.Namespace, user_cfg: StlipSevenConfig) -> float:
    """Resolve --threshold-db (explicit flag over saved config) and reject
    non-finite values with the standard actionable message (ValueError)."""
    value = args.threshold_db if args.threshold_db is not None else user_cfg.threshold_db
    if not math.isfinite(value):
        raise ValueError(f"--threshold-db must be finite (got {value}).")
    return value


def _handle_extract(args: argparse.Namespace) -> int:
    user_cfg = _effective_config(args)
    profile = args.profile if args.profile is not None else user_cfg.profile
    raw_out_dir = args.output_dir if args.output_dir else user_cfg.stems_output_dir
    out_dir = Path(raw_out_dir).expanduser().resolve() if raw_out_dir else Path.home()

    try:
        track_names = _parse_track_names(args.track_name)
        if args.bpm is not None and (not math.isfinite(args.bpm) or not 5.0 <= args.bpm <= 990.0):
            raise ValueError(f"--bpm must be a finite number between 5.0 and 990.0 (got {args.bpm}).")
        threshold_db = _resolve_threshold_db(args, user_cfg)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    # Session archives dispatch by their session.json attachment (content-based,
    # never suffix alone) to session stem extraction; the legacy stereo-pair
    # path below is untouched.
    try:
        session_source = is_session_archive(args.source)
    except (BackupError, OSError) as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, indent=2))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1
    if session_source:
        legacy_only = [
            flag
            for flag, present in (
                ("--include-silent", args.include_silent),
                ("--bpm", args.bpm is not None),
                ("--key", args.key is not None),
                ("--profile", args.profile is not None),
                ("--tempo-track", args.tempo_track is not None),
                ("--track-name", bool(args.track_name)),
            )
            if present
        ]
        if legacy_only:
            print(
                f"Error: {', '.join(legacy_only)} not valid for session archives "
                "(legacy stereo-pair extraction only). Session archives extract logical "
                "tracks from the session manifest; use --threshold-db and --active-only "
                "to control inclusion.",
                file=sys.stderr,
            )
            return 2
        try:
            result = extract_session_stems_with_sidecar(
                archive_path=args.source,
                output_dir=out_dir,
                project_name=args.name,
                threshold_db=threshold_db,
                active_only=args.active_only,
                on_stage=None if args.json else (lambda msg: print(f"-> {msg}")),
            )
        except (BackupError, OSError, ValueError) as exc:
            if args.json:
                print(json.dumps({"error": str(exc)}, indent=2))
            else:
                print(f"Error: {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(result.to_dict(), indent=2))
        else:
            print_session_extract_result(result)
        return 0

    if args.active_only:
        print(
            "Error: --active-only applies to session archives; legacy extraction is "
            "active-only by default; use --include-silent to include silent pairs.",
            file=sys.stderr,
        )
        return 2

    try:
        result = extract_stems_with_sidecar(
            source_path=args.source,
            output_dir=out_dir,
            project_name=args.name,
            threshold_db=threshold_db,
            bpm=args.bpm,
            key=args.key,
            profile=profile,
            tempo_track=args.tempo_track,
            track_names=track_names,
            include_silent=args.include_silent,
            on_stage=None if args.json else (lambda msg: print(f"-> {msg}")),
        )
        if args.json:
            print(json.dumps(result.to_dict(), indent=2))
        else:
            print_extract_result(result)
        return 0
    except (FileNotFoundError, WavFormatError, NoActiveAudioTracksError, BackupError, ValueError) as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, indent=2))
        else:
            print(f"\nError: {exc}", file=sys.stderr)
        return 1


def _handle_convert(args: argparse.Namespace) -> int:
    user_cfg = _effective_config(args)
    daw = args.daw if args.daw is not None else user_cfg.daw
    profile = args.profile if args.profile is not None else user_cfg.profile
    raw_out_dir = args.output_dir if args.output_dir else user_cfg.output_dir
    out_dir = Path(raw_out_dir).expanduser().resolve() if raw_out_dir else Path.home()

    try:
        track_names = _parse_track_names(args.track_name)
        if args.bpm is not None and (not math.isfinite(args.bpm) or not 5.0 <= args.bpm <= 990.0):
            raise ValueError(f"--bpm must be a finite number between 5.0 and 990.0 (got {args.bpm}).")
        threshold_db = _resolve_threshold_db(args, user_cfg)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if not args.from_tp7 and not args.wav_file:
        print(
            "Error: Provide a WAV file path or pass --from-tp7 to fetch directly from a connected TP-7.",
            file=sys.stderr,
        )
        return 2

    try:
        if args.from_tp7:
            progress_bar = None if args.json else _TransferProgressBar()
            try:
                result, tp7_file = create_projects_from_tp7(
                    output_dir=out_dir,
                    tp7_selector=args.tp7_file,
                    daw=daw,
                    project_name=args.name,
                    threshold_db=threshold_db,
                    bpm=args.bpm,
                    key=args.key,
                    warp_clips=args.warp,
                    align_grid=args.align_grid,
                    tempo_track=args.tempo_track,
                    include_silent_tracks=args.include_silent,
                    profile=profile,
                    track_names=track_names,
                    on_stage=None if args.json else (lambda msg: print(f"-> {msg}")),
                    on_progress=progress_bar.update if progress_bar else None,
                )
            finally:
                if progress_bar is not None:
                    progress_bar.finish()
            if args.json:
                payload = result.to_dict()
                payload["tp7_source_file"] = tp7_file.to_dict()
                print(json.dumps(payload, indent=2))
            else:
                print_project_result(result)
        else:
            cfg = ProjectConfig(
                source_wav=Path(args.wav_file).expanduser().resolve(),
                output_dir=out_dir,
                project_name=args.name,
                daw=daw,
                threshold_db=threshold_db,
                bpm=args.bpm,
                key=args.key,
                warp_clips=args.warp,
                align_grid=args.align_grid,
                tempo_track=args.tempo_track,
                include_silent_tracks=args.include_silent,
                profile=profile,
                track_names=track_names,
            )
            result = create_projects_from_wav(
                cfg,
                on_stage=None if args.json else (lambda msg: print(f"-> {msg}")),
            )
            if args.json:
                print(json.dumps(result.to_dict(), indent=2))
            else:
                print_project_result(result)

        if args.open:
            _open_generated_projects(result)
        return 0

    except (FileNotFoundError, WavFormatError, NoActiveAudioTracksError, TP7MtpError, BackupError, ValueError) as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, indent=2))
        else:
            print(f"\nError: {exc}", file=sys.stderr)
        return 1


def _format_session_inspection(report: dict) -> str:
    """Human-readable summary of a session archive inspection report."""
    lines = [
        f"Session archive: {report['archive_path']} ({report['archive_size_bytes']} bytes)"
    ]
    analysis = report.get("analysis")
    track_states: dict[str, dict] = {}
    if isinstance(analysis, dict) and analysis.get("status") == "cached":
        track_states = {t["track_id"]: t for t in analysis.get("tracks") or []}
    manifest = report.get("manifest")
    if manifest is not None:
        alignment = manifest.get("alignment") or {}
        lines.append(
            f"Project: {manifest['project_id']} "
            f"(schema {manifest['schema']} v{manifest['schema_version']})"
        )
        lines.append(
            f"Alignment: {alignment.get('strategy')} "
            f"(BWF time reference {alignment.get('bwf_time_reference_samples')}, "
            f"{manifest.get('frame_count')} frames, "
            f"{manifest.get('sample_rate')} Hz/{manifest.get('bit_depth')}-bit "
            f"{manifest.get('sample_format')})"
        )
        tracks = manifest.get("tracks") or []
        lines.append(f"Logical tracks ({len(tracks)}):")
        for t in tracks:
            line = (
                f"  {t['track_id']:<12} {t['logical_name']:<14} {t['layout']:<6} "
                f"{t['channels']}ch {t['sample_rate']} Hz/{t['bit_depth']}-bit  "
                f"{t['frame_count']} frames  uid={t['container_track_uid']}  "
                f"source={t['source_filename']}"
            )
            state = track_states.get(t["track_id"])
            if state is not None:
                peak = state["peak_db"]
                rms = state["rms_db"]
                peak_text = f"{peak:.1f}" if peak is not None else "-inf"
                rms_text = f"{rms:.1f}" if rms is not None else "-inf"
                line += (
                    f"  peak={peak_text} dBFS rms={rms_text} dBFS"
                    f" active={'yes' if state['active'] else 'no'}"
                )
            lines.append(line)
    if isinstance(analysis, dict):
        if analysis.get("status") == "cached":
            tempo_track = analysis.get("tempo_track")
            tempo_label = "none"
            if tempo_track:
                tempo_label = f"{tempo_track} [{analysis.get('tempo_track_selection')}]"
            lines.append(
                f"Analysis (cached at creation; threshold "
                f"{analysis['creation_threshold_db']:.1f} dBFS, tempo track {tempo_label}):"
            )
            bpm = analysis.get("bpm")
            if bpm is not None:
                lines.append(
                    f"  BPM: {bpm:.1f} (confidence {analysis['bpm_confidence']:.2f})"
                )
            else:
                lines.append("  BPM: none (no active non-MIX tempo track or undetectable)")
            key_root = analysis.get("key_root")
            if key_root is not None:
                lines.append(
                    f"  Key: {key_root} {analysis.get('key_scale')} "
                    f"(confidence {analysis['key_confidence']:.2f})"
                )
            else:
                lines.append("  Key: none (no active non-MIX channels or undetectable)")
            if analysis.get("threshold_changed"):
                lines.append(
                    f"  Note: current threshold {analysis['current_threshold_db']:.1f} dBFS "
                    "differs from the creation threshold; active flags above are derived "
                    "under the current threshold. Cached BPM/key are unchanged."
                )
        else:
            lines.append(f"Analysis: {analysis.get('reason', 'unavailable')}")
    lines.append(f"Status: {'VALID' if report['valid'] else 'INVALID'}")
    for key, value in (report.get("validation") or {}).items():
        lines.append(f"  {key}: {value}")
    for error in report["errors"]:
        lines.append(f"  error: {error}")
    return "\n".join(lines)


def _handle_inspect(args: argparse.Namespace) -> int:
    user_cfg = _effective_config(args)
    profile = args.profile if args.profile is not None else user_cfg.profile
    try:
        threshold_db = _resolve_threshold_db(args, user_cfg)
    except ValueError as exc:
        # Session archives derive active states under the current threshold, so
        # an invalid threshold fails actionably for every input kind.
        if args.json:
            print(json.dumps({"error": str(exc)}, indent=2))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1
    # Session archives dispatch by their session.json manifest (content-based,
    # never suffix alone) and are reported read-only; legacy paths are untouched.
    try:
        session_report = inspect_session_archive(args.wav_file, threshold_db=threshold_db)
    except (BackupError, OSError) as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, indent=2))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1
    if session_report is not None:
        if args.json:
            print(json.dumps(session_report, indent=2))
        else:
            print(_format_session_inspection(session_report))
        return 0 if session_report["valid"] else 1

    try:
        track_names = _parse_track_names(args.track_name)
        analysis = analyze_tp7_wav(
            wav_path=args.wav_file,
            threshold_db=threshold_db,
            track_names=track_names,
            profile=profile,
            tempo_track=args.tempo_track,
        )
    except (FileNotFoundError, WavFormatError, BackupError, ValueError) as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, indent=2))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(analysis.to_dict(), indent=2))
    else:
        print_analysis_summary(analysis)
    return 0


def _handle_tp7(args: argparse.Namespace) -> int:
    user_cfg = _effective_config(args)
    threshold_db = args.threshold_db if args.threshold_db is not None else user_cfg.threshold_db
    backup_format = args.format if args.format is not None else user_cfg.backup_format
    profile = args.profile if args.profile is not None else user_cfg.profile
    action = args.tp7_action
    if action == "status":
        usb_devs = detect_te_usb_devices()
        libmtp_ok = is_libmtp_available()
        greet_info = (
            query_tp7_midi_greet()
            if any(d.product_id == 0x8019 or "mtp" not in d.product_name.lower() for d in usb_devs)
            else None
        )
        if args.json:
            print(
                json.dumps(
                    {
                        "libmtp_installed": libmtp_ok,
                        "usb_devices": [
                            {
                                "vendor_id": f"0x{d.vendor_id:04x}",
                                "product_id": f"0x{d.product_id:04x}",
                                "product_name": d.product_name,
                                "serial_number": d.serial_number,
                            }
                            for d in usb_devs
                        ],
                        "midi_greet": greet_info,
                    },
                    indent=2,
                )
            )
        else:
            print(f"libmtp available: {'Yes' if libmtp_ok else 'No (run: brew install libmtp)'}")
            if usb_devs:
                print(f"Connected TP-7 / TE USB device(s) ({len(usb_devs)}):")
                for d in usb_devs:
                    sn = f" (S/N: {d.serial_number})" if d.serial_number else ""
                    mode_hint = (
                        " [USB Audio/MIDI mode — auto-switches to MTP via MIDI on list/pull]"
                        if d.product_id == 0x8019 or "mtp" not in d.product_name.lower()
                        else " [MTP mode ready]"
                    )
                    print(f"  - {d.product_name} [0x{d.vendor_id:04x}:0x{d.product_id:04x}]{sn}{mode_hint}")
                if greet_info:
                    parts: list[str] = []
                    if greet_info.get("sw_version"):
                        parts.append(f"Firmware: {greet_info['sw_version']}")
                    if greet_info.get("os_version"):
                        parts.append(f"OS: {greet_info['os_version']}")
                    if greet_info.get("mode"):
                        parts.append(f"Mode: {greet_info['mode']}")
                    if greet_info.get("sku"):
                        base = greet_info.get("base_sku")
                        sku_str = f"{greet_info['sku']} (base {base})" if base and base != greet_info["sku"] else greet_info["sku"]
                        parts.append(f"SKU: {sku_str}")
                    if parts:
                        print(f"    MIDI SysEx info: {' | '.join(parts)}")
                elif all("mtp" not in d.product_name.lower() for d in usb_devs):
                    print("    Status: Powered off or in standby (no active MIDI or MTP interface).")
            else:
                print("No compatible TP-7 USB devices currently detected on USB bus.")
                print("Tip: Connect the TP-7 via USB-C (auto-switches via MIDI, or hold Power + Stop for MTP).")
        return 0

    try:
        if action == "list":
            need_headers = bool(args.details or args.sort in ("duration", "channels"))
            files = list_tp7_wav_files(include_headers=need_headers)
            headers = get_last_tp7_header_map() if need_headers else {}
            if args.sort == "id":
                files.sort(key=lambda f: f.file_id, reverse=args.desc)
            elif args.sort == "size":
                files.sort(key=lambda f: (f.size_bytes, f.file_id), reverse=args.desc)
            elif args.sort == "date":
                files.sort(
                    key=lambda f: (_parse_tp7_filename_datetime(f.filename) or "", f.file_id),
                    reverse=args.desc,
                )
            elif args.sort == "path":
                files.sort(key=lambda f: (f.display_path.lower(), f.file_id), reverse=args.desc)
            elif args.sort == "duration":
                files.sort(
                    key=lambda f: (
                        headers[f.file_id].duration_seconds if f.file_id in headers else -1.0,
                        f.file_id,
                    ),
                    reverse=args.desc,
                )
            elif args.sort == "channels":
                files.sort(
                    key=lambda f: (
                        headers[f.file_id].channels if f.file_id in headers else -1,
                        f.file_id,
                    ),
                    reverse=args.desc,
                )
            elif args.desc:
                files.reverse()
            if args.json:
                payload = []
                for f in files:
                    item = f.to_dict()
                    if f.file_id in headers:
                        item["header"] = headers[f.file_id].to_dict()
                    payload.append(item)
                print(json.dumps(payload, indent=2))
            else:
                storage = get_last_tp7_storage_info()

                def _fmt_bytes(n: int) -> str:
                    return (
                        f"{n / (1024 ** 3):.2f} GB"
                        if n >= 1024 ** 3
                        else f"{n / (1024 ** 2):.2f} MB"
                    )

                storage_str = (
                    f" | {_fmt_bytes(storage.free_bytes)} / {_fmt_bytes(storage.total_bytes)} free ({storage.free_percent:.1f}%)"
                    if storage is not None
                    else ""
                )
                if not files:
                    print(f"No WAV files found on TP-7.{storage_str}")
                else:
                    total_bytes = sum(f.size_bytes for f in files)
                    total_str = _fmt_bytes(total_bytes)
                    print(f"\nFound {len(files)} WAV recording(s) on TP-7 (total {total_str}{storage_str}):")
                    if args.details:
                        header = "  ID    Size (MB)   Format          BPM    Date & Time          Path on TP-7"
                        rule = "  ----  ----------  --------------  -----  -------------------  ----------------------------------------"
                    else:
                        header = "  ID    Size (MB)   Date & Time          Path on TP-7"
                        rule = "  ----  ----------  -------------------  ----------------------------------------"
                    print(header)
                    print(rule)
                    prev_month: object = object()
                    for f in files:
                        dt_raw = _parse_tp7_filename_datetime(f.filename)
                        month_key = dt_raw[:7] if dt_raw else "Undated"
                        if month_key != prev_month:
                            prefix = f"  -- {month_key} "
                            print(f"{prefix}{'-' * max(4, len(rule) - len(prefix))}")
                            prev_month = month_key
                        mb = f.size_bytes / (1024 * 1024)
                        dt_str = dt_raw or "-"
                        if args.details:
                            hdr = headers.get(f.file_id)
                            fmt_str = hdr.format_label if hdr else "-"
                            bpm_str = f"{hdr.bpm:.1f}" if (hdr and hdr.bpm is not None) else "-"
                            print(
                                f"  {f.file_id:<4d}  {mb:9.2f}   {fmt_str:<14s}  {bpm_str:<5s}  {dt_str:<19s}  {f.display_path}"
                            )
                        else:
                            print(f"  {f.file_id:<4d}  {mb:9.2f}   {dt_str:<19s}  {f.display_path}")
                    print()
            return 0

        if action == "inspect":
            target_sel = args.tp7_target or args.file or "latest"
            info = inspect_tp7_wav_remote(
                selector=target_sel,
                peak=args.peak,
                peak_seconds=args.peak_seconds,
                threshold_db=threshold_db,
            )
            if args.json:
                print(json.dumps(info, indent=2))
            else:
                f_info = info["file"]
                h_info = info["header"]
                total_s = max(0, int(round(float(h_info["duration_seconds"]))))
                hh, rem = divmod(total_s, 3600)
                mm, ss = divmod(rem, 60)
                dur_str = f"{hh:d}:{mm:02d}:{ss:02d}" if hh else f"{mm:02d}:{ss:02d}"
                mb = int(f_info["size_bytes"]) / (1024 * 1024)
                print(f"\nTP-7 Remote Inspect: {f_info['display_path']} (ID {f_info['file_id']}, {mb:.2f} MB)")
                print(
                    f"  Format: {h_info['channels']} ch, {h_info['sample_rate']} Hz, "
                    f"{h_info['bit_depth']}-bit {h_info['sample_format'].upper()} | Duration: {dur_str} ({h_info['duration_seconds']:.2f}s)"
                )
                acid_parts: list[str] = []
                if h_info.get("bpm") is not None:
                    acid_parts.append(f"BPM: {h_info['bpm']:.2f}")
                if h_info.get("meter"):
                    acid_parts.append(f"Meter: {h_info['meter']}")
                if h_info.get("root_note") is not None:
                    acid_parts.append(f"Root MIDI: {h_info['root_note']}")
                if acid_parts:
                    print(f"  ACID metadata: {' | '.join(acid_parts)}")
                if any(h_info.get(k) for k in ("bext_description", "bext_originator", "bext_orig_date")):
                    print(
                        f"  BEXT: desc={h_info.get('bext_description') or '-'} | "
                        f"orig={h_info.get('bext_originator') or '-'} | "
                        f"date={h_info.get('bext_orig_date') or '-'} {h_info.get('bext_orig_time') or ''}".rstrip()
                    )
                cues = info.get("cue_markers") or []
                print(f"  Cue markers: {len(cues)}")
                for c in cues[:10]:
                    print(f"    - Cue {c['cue_id']}: {c['seconds']}s (sample {c['sample_offset']})")
                peak_info = info.get("peak")
                if peak_info is not None:
                    print(
                        f"  Audio peak ({peak_info['sampled_seconds']}s @ {peak_info['offset_seconds']}s, "
                        f"threshold {peak_info['threshold_db']} dBFS):"
                    )
                    for p in peak_info["pairs"]:
                        pk = f"{p['peak_dbfs']:.2f} dBFS" if p["peak_dbfs"] is not None else "-inf (digital zero)"
                        rms = f"{p['rms_dbfs']:.2f} dBFS" if p["rms_dbfs"] is not None else "-inf"
                        status = "ACTIVE" if p["has_audio"] else "silent"
                        print(f"    Pair {p['pair_index']} ({p['channels']}): {status:<6s} | Peak {pk} | RMS {rms}")
                print()
            return 0

        if action == "pull":
            target_sel = args.tp7_target or args.file or "latest"
            raw_dest = args.output_dir if args.output_dir else user_cfg.output_dir
            dest_dir = Path(raw_dest).expanduser().resolve() if raw_dest else Path.home()
            progress_bar = None if args.json else _TransferProgressBar()
            try:
                local_path, tp7_file = download_tp7_wav(
                    destination_dir=dest_dir,
                    selector=target_sel,
                    on_progress=progress_bar.update if progress_bar else None,
                )
            finally:
                if progress_bar is not None:
                    progress_bar.finish()
            if args.json:
                print(
                    json.dumps(
                        {
                            "local_path": str(local_path),
                            "tp7_file": tp7_file.to_dict(),
                        },
                        indent=2,
                    )
                )
            else:
                print(f"Downloaded '{tp7_file.display_path}' -> {local_path}")
            return 0

        if action == "backup":
            threshold_db = _resolve_threshold_db(args, user_cfg)
            target_sel = args.tp7_target or args.file or "all"
            raw_dest = args.output_dir if args.output_dir else user_cfg.backup_output_dir
            dest_dir = Path(raw_dest).expanduser().resolve() if raw_dest else Path.home()
            active_bar: list[_TransferProgressBar | None] = [None]

            def _on_tp7_backup_stage(msg: str) -> None:
                if active_bar[0] is not None:
                    active_bar[0].finish()
                    active_bar[0] = None
                if not args.json:
                    print(f"-> {msg}")
                    if "Downloading " in msg:
                        active_bar[0] = _TransferProgressBar()

            def _on_tp7_backup_progress(sent: int, total: int) -> None:
                if active_bar[0] is not None:
                    active_bar[0].update(sent, total)

            try:
                from .runtime import prevent_idle_sleep

                with prevent_idle_sleep("StlipSeven TP-7 backup"):
                    results = backup_tp7_recordings(
                        destination_dir=dest_dir,
                        selector=target_sel,
                        backup_format=backup_format,
                        threshold_db=threshold_db,
                        include_silent=args.include_silent,
                        profile=profile,
                        preserve_subfolders=not args.flat,
                        force=args.force,
                        on_stage=_on_tp7_backup_stage,
                        on_file_progress=None if args.json else _on_tp7_backup_progress,
                    )
            finally:
                if active_bar[0] is not None:
                    active_bar[0].finish()

            total_src = sum(r.original_size_bytes for r in results)
            total_bkp = sum(r.compressed_size_bytes for r in results)
            saved = max(0, total_src - total_bkp)
            pct = (saved / total_src * 100.0) if total_src > 0 else 0.0
            backed_up_count = sum(1 for r in results if not r.skipped)
            skipped_count = sum(1 for r in results if r.skipped)

            if args.json:
                print(
                    json.dumps(
                        {
                            "backups": [r.to_dict() for r in results],
                            "backed_up": backed_up_count,
                            "skipped": skipped_count,
                            "original_size_bytes": total_src,
                            "compressed_size_bytes": total_bkp,
                            "saved_bytes": saved,
                            "savings_percent": round(pct, 2),
                        },
                        indent=2,
                    )
                )
            else:
                print()
                for r in results:
                    tag = "SKIPPED" if r.skipped else "BACKED UP"
                    src_mb = r.original_size_bytes / (1024 * 1024)
                    bkp_mb = r.compressed_size_bytes / (1024 * 1024)
                    print(
                        f"  [{tag:<9s}] {r.backup_path}  "
                        f"({src_mb:.2f} MB -> {bkp_mb:.2f} MB, -{r.savings_percent:.1f}%)"
                    )
                src_tot_mb = total_src / (1024 * 1024)
                bkp_tot_mb = total_bkp / (1024 * 1024)
                print(
                    f"\nTP-7 backup complete: {backed_up_count} backed up, {skipped_count} skipped | "
                    f"Total: {src_tot_mb:.2f} MB -> {bkp_tot_mb:.2f} MB (saved {pct:.1f}%)."
                )
            return 0
    except (TP7MtpError, BackupError, FileNotFoundError, WavFormatError, ValueError) as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, indent=2))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1

    return 0


def _collect_local_wavs(directory: Path) -> list[Path]:
    """Collect TP-7 multitrack WAV files in a directory without entering backups or DAW projects."""
    skip_suffixes = (".tp7", ".logicx", " project", " logic project")
    wavs: list[Path] = []
    for p in sorted(directory.rglob("*")):
        if not p.is_file() or p.suffix.lower() != ".wav":
            continue
        rel_parts = p.relative_to(directory).parts[:-1]
        if any(part.lower().endswith(skip_suffixes) or part == "_tp7_downloads" for part in rel_parts):
            continue
        wavs.append(p)
    return wavs


def _print_backup_result(res: BackupResult) -> None:
    src_mb = res.original_size_bytes / (1024 * 1024)
    bkp_mb = res.compressed_size_bytes / (1024 * 1024)
    tag = "SKIPPED (up to date)" if res.skipped else "BACKED UP"
    print(f"{tag}: {res.source_label} -> {res.backup_path}")
    print(
        f"  Format: {res.backup_format} | "
        f"Active tracks: {res.active_pair_count}/{res.total_pair_count} | "
        f"Size: {src_mb:.2f} MB -> {bkp_mb:.2f} MB (saved {res.savings_percent:.1f}%)"
    )


def _handle_backup(args: argparse.Namespace) -> int:
    user_cfg = _effective_config(args)
    backup_format = args.format if args.format is not None else user_cfg.backup_format
    profile = args.profile if args.profile is not None else user_cfg.profile
    raw_out_dir = args.output_dir if args.output_dir else user_cfg.backup_output_dir
    resolved_out_dir = Path(raw_out_dir).expanduser().resolve() if raw_out_dir else Path.home()

    try:
        threshold_db = _resolve_threshold_db(args, user_cfg)
        track_names = _parse_track_names(args.track_name)
    except ValueError as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, indent=2))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 2

    src = Path(args.source).expanduser().resolve()
    try:
        if src.is_dir():
            wavs = _collect_local_wavs(src)
            if not wavs:
                raise FileNotFoundError(f"No .wav files found in directory: {src}")
            base_out = resolved_out_dir
            results: list[BackupResult] = []
            for idx, wav in enumerate(wavs, start=1):
                rel_parent = wav.relative_to(src).parent
                target_out = base_out / rel_parent
                if not args.json:
                    print(f"[{idx}/{len(wavs)}] {wav.relative_to(src)}")
                res = backup_wav_file(
                    wav_path=wav,
                    output_dir=target_out,
                    backup_format=backup_format,
                    threshold_db=threshold_db,
                    include_silent=args.include_silent,
                    profile=profile,
                    track_names=track_names,
                    force=args.force,
                    on_stage=None if args.json else (lambda msg: print(f"-> {msg}")),
                )
                results.append(res)
            total_src = sum(r.original_size_bytes for r in results)
            total_bkp = sum(r.compressed_size_bytes for r in results)
            saved = max(0, total_src - total_bkp)
            pct = (saved / total_src * 100.0) if total_src > 0 else 0.0
            backed_up_count = sum(1 for r in results if not r.skipped)
            skipped_count = sum(1 for r in results if r.skipped)
            if args.json:
                print(
                    json.dumps(
                        {
                            "source_dir": str(src),
                            "results": [r.to_dict() for r in results],
                            "backed_up": backed_up_count,
                            "skipped": skipped_count,
                            "original_size_bytes": total_src,
                            "compressed_size_bytes": total_bkp,
                            "saved_bytes": saved,
                            "savings_percent": round(pct, 2),
                        },
                        indent=2,
                    )
                )
            else:
                print(
                    f"\nBackup complete: {backed_up_count} backed up, {skipped_count} skipped | "
                    f"Total: {total_src / (1024 * 1024):.2f} MB -> {total_bkp / (1024 * 1024):.2f} MB (saved {pct:.1f}%)."
                )
            return 0

        if not src.is_file():
            raise FileNotFoundError(f"WAV file or directory not found: {src}")
        out_dir = resolved_out_dir
        res = backup_wav_file(
            wav_path=src,
            output_dir=out_dir,
            backup_format=backup_format,
            threshold_db=threshold_db,
            include_silent=args.include_silent,
            profile=profile,
            track_names=track_names,
            force=args.force,
            on_stage=None if args.json else (lambda msg: print(f"-> {msg}")),
        )
        if args.json:
            print(json.dumps(res.to_dict(), indent=2))
        else:
            _print_backup_result(res)
        return 0
    except (FileNotFoundError, WavFormatError, BackupError, ValueError) as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, indent=2))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1


def _handle_restore(args: argparse.Namespace) -> int:
    # Session archives dispatch by their session.json manifest (content-based,
    # never suffix alone) and restore as separate per-track WAVs; legacy
    # .tp7/ / .mka / .wv backup paths are untouched.
    if is_session_archive(args.backup_path):
        try:
            res = restore_session_archive(
                args.backup_path,
                args.output,
                on_stage=None if args.json else (lambda msg: print(f"-> {msg}")),
            )
        except (BackupError, OSError, ValueError) as exc:
            if args.json:
                print(json.dumps({"error": str(exc)}, indent=2))
            else:
                print(f"Error: {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(res.to_dict(), indent=2))
        else:
            print(f"Restored session '{res.project_id}' ({len(res.tracks)} track(s)) -> {res.output_dir}")
            for track in res.tracks:
                print(
                    f"  {track.logical_name} ({track.layout}, {track.channels}ch "
                    f"{track.bit_depth}-bit/{track.sample_rate} Hz, {track.frame_count} frames): "
                    f"{track.restored_path}"
                )
        return 0

    try:
        res: RestoreResult = restore_backup(
            backup_path=args.backup_path,
            output_path=args.output,
            force=bool(args.force),
            on_stage=None if args.json else (lambda msg: print(f"-> {msg}")),
        )
        if args.json:
            print(json.dumps(res.to_dict(), indent=2))
        else:
            out_mb = res.file_size_bytes / (1024 * 1024)
            print(
                f"Restored ({res.backup_format}, {res.num_channels}ch {res.bit_depth}-bit / "
                f"{res.sample_rate} Hz): {res.restored_wav_path} ({out_mb:.2f} MB)"
            )
        return 0
    except (FileNotFoundError, WavFormatError, BackupError, ValueError) as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, indent=2))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1


def _handle_repack(args: argparse.Namespace) -> int:
    try:
        stage_cb = None if args.json else (lambda msg: print(f"-> {msg}"))
        resolved = resolve_repack_source(args.source)
        if resolved is not None:
            src_path, src_fmt = resolved
            if args.from_format is not None and src_fmt != args.from_format:
                raise ValueError(
                    f"Source '{src_path.name}' is '{src_fmt}', which does not match --from {args.from_format}."
                )
            res: RepackResult = repack_backup(
                src_path,
                to_format=args.to,
                output_dir=args.output_dir,
                force=bool(args.force),
                delete_source=bool(args.delete_source),
                threshold_db=float(args.threshold_db),
                include_silent=bool(args.include_silent),
                profile=str(args.profile),
                on_stage=stage_cb,
            )
            if args.json:
                print(json.dumps(res.to_dict(), indent=2))
            else:
                tag = "SKIPPED" if res.skipped else ("FAST" if res.fast_path else "REPACKED")
                del_note = " [deleted source]" if res.deleted_source else ""
                print(
                    f"{tag} ({res.source_format} -> {res.target_format}): "
                    f"{res.target_path}{del_note}"
                )
            return 0

        src_dir = Path(args.source).expanduser().resolve()
        if not src_dir.is_dir():
            raise FileNotFoundError(
                f"Repack source not found or unrecognized: '{args.source}'"
            )

        sources = collect_repack_sources(src_dir, from_format=args.from_format)
        results: list[RepackResult] = []
        from .runtime import prevent_idle_sleep

        with prevent_idle_sleep("StlipSeven batch repack"):
            for item_path, _item_fmt in sources:
                if args.output_dir is None:
                    item_out = None
                elif args.flat:
                    item_out = Path(args.output_dir).expanduser().resolve()
                else:
                    rel_parent = item_path.parent.relative_to(src_dir)
                    item_out = Path(args.output_dir).expanduser().resolve() / rel_parent
                res = repack_backup(
                    item_path,
                    to_format=args.to,
                    output_dir=item_out,
                    force=bool(args.force),
                    delete_source=bool(args.delete_source),
                    threshold_db=float(args.threshold_db),
                    include_silent=bool(args.include_silent),
                    profile=str(args.profile),
                    on_stage=stage_cb,
                )
                results.append(res)

        repacked_count = sum(1 for r in results if not r.skipped)
        skipped_count = sum(1 for r in results if r.skipped)
        deleted_count = sum(1 for r in results if r.deleted_source)
        if args.json:
            print(
                json.dumps(
                    {
                        "repacked": repacked_count,
                        "skipped": skipped_count,
                        "deleted": deleted_count,
                        "results": [r.to_dict() for r in results],
                    },
                    indent=2,
                )
            )
        else:
            print(
                f"Repack complete: {repacked_count} repacked, {skipped_count} skipped, "
                f"{deleted_count} source(s) deleted."
            )
        return 0
    except (FileNotFoundError, WavFormatError, BackupError, ValueError) as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, indent=2))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1


def _handle_demo_wav(args: argparse.Namespace) -> int:
    try:
        if not math.isfinite(args.duration) or args.duration <= 0:
            raise ValueError(f"--duration must be > 0 (got {args.duration}).")
        active = tuple(
            int(x.strip()) for x in args.active_pairs.split(",") if x.strip()
        )
        for p in active:
            if not 1 <= p <= 6:
                raise ValueError(f"Active pair number must be 1..6 (got {p})")
    except ValueError as exc:
        print(f"Error: Invalid --active-pairs: {exc}", file=sys.stderr)
        return 2

    out_path = generate_demo_tp7_wav(
        output_path=args.output_wav,
        duration_seconds=args.duration,
        sample_rate=args.sample_rate,
        bit_depth=args.bit_depth,
        active_pairs=active,
    )
    print(
        f"Created 12-channel ({args.bit_depth}-bit / {args.sample_rate} Hz) demo TP-7 WAV at:\n"
        f"  {out_path}\n"
        f"Active stereo pairs: {list(active)} (remaining pairs are silent/noise floor)."
    )
    return 0


_EXAMPLE_SECTIONS: dict[str, tuple[str, tuple[tuple[str, str], ...]]] = {
    "extract": (
        "Stem Extraction for roughcut",
        (
            ("Extract active 2-ch WAV stems + stems.json sidecar from a recording or legacy archive", "stlipseven extract recording.mka -o ./stems"),
            ("Extract every logical track from a session archive (silent tracks and an archived MIX included)", "stlipseven extract 260924_0038.mka -o ./stems"),
            ("Extract only the active tracks from a session archive", "stlipseven extract 260924_0038.mka -o ./stems --active-only"),
            ("Extract from a WAV file with OP-XY track names and custom BPM", "stlipseven extract recording.wav --profile opxy --bpm 124 -o ./stems"),
            ("Extract from a .tp7/ bundle and emit JSON summary", "stlipseven extract ./backups/recording.tp7 -o ./stems --json"),
        ),
    ),
    "backup": (
        "Lossless Compression, Repacking & Restoration",
        (
            ("Compress a local WAV recording into a single <stem>.mka (or --format flac for a <stem>.tp7/ bundle)", "stlipseven backup recording.wav -o ./backups"),
            ("Compress a recording as a single .wv WavPack archive (requires `wavpack`)", "stlipseven backup recording.wav --format wv"),
            ("Back up all TP-7 recordings over USB MTP incrementally in one session", "stlipseven tp7 backup -o ./tp7_backups"),
            ("Restore a .mka, .tp7/, or .wv backup bit-identically back to multitrack .wav", "stlipseven restore ./backups/recording.mka -o ./restored.wav"),
            ("Restore a session archive as one separate WAV per logical track", "stlipseven restore ./backups/260924_0038.mka"),
            ("Repack .tp7/ bundles in a folder to .mka losslessly (fast path, deleting verified sources)", "stlipseven repack ./backups --from flac --to mka --delete-source"),
        ),
    ),
    "inspect": (
        "Inspection & Demo WAV",
        (
            ("Inspect a recording or archive directly (shorthand)", "stlipseven recording.mka"),
            ("Inspect a local 12ch/6ch WAV (levels, tempo, key, cue markers)", "stlipseven inspect recording.wav"),
            ("Inspect with OP-XY naming and output JSON", "stlipseven inspect recording.wav --profile opxy --json"),
            ("Generate a synthetic 12-channel 24-bit/48kHz test WAV", "stlipseven demo-wav TP7_Demo.wav --duration 8 --active-pairs 1,3,5"),
        ),
    ),
    "tp7": (
        "TP-7 USB / MTP Workflow",
        (
            ("Check TP-7 USB connection, MTP mode, and SysEx greet info", "stlipseven tp7 status"),
            ("List WAV recordings on the TP-7 with storage usage", "stlipseven tp7 list"),
            ("List recordings with Format & BPM columns, newest first", "stlipseven tp7 list -l --sort date --desc"),
            ("Inspect the latest remote WAV header + 1s audio peak scan", "stlipseven tp7 inspect latest --peak"),
            ("Download a recording by MTP File ID to ./recordings", "stlipseven tp7 pull 2 -o ./recordings"),
            ("Losslessly back up all recordings from TP-7 into ./tp7_backups", "stlipseven tp7 backup -o ./tp7_backups"),
        ),
    ),
    "ui": (
        "Field Desktop UI",
        (
            ("Launch the Field White Archive Manager console", "stlipseven ui"),
            ("Open a local recording directly in Field Black theme", "stlipseven ui recording.mka --theme black"),
            ("Launch Compact Vertical Field Strip in TP-7 USB mode", "stlipseven ui --compact --from-tp7"),
            ("Launch standalone UI entry point with OP-XY profile", "stlipseven-ui recording.wav --profile opxy"),
        ),
    ),
    "config": (
        "Persistent Configuration",
        (
            ("Show active configuration (merged defaults + config.json)", "stlipseven config show"),
            ("Print path to config.json", "stlipseven config path"),
            ("Reset saved configuration back to defaults", "stlipseven config reset"),
        ),
    ),
    "completions": (
        "Shell Completions & Extended Help",
        (
            ("Load bash completions in the current shell", "source <(stlipseven completions bash)"),
            ("Install zsh completions into $fpath", "stlipseven completions zsh > \"${fpath[1]}/_stlipseven\""),
            ("Install fish completions", "stlipseven completions fish > ~/.config/fish/completions/stlipseven.fish"),
            ("Print full recursive help for all commands (or one command)", "stlipseven help\n  stlipseven help tp7"),
        ),
    ),
    "legacy": (
        "Legacy DAW Project Export (Ableton Live & Logic Pro)",
        (
            ("Generate both Ableton Live & Logic Pro projects", "stlipseven legacy daw recording.wav"),
            ("Generate only an Ableton Live project in ./out and open it", "stlipseven legacy daw recording.wav -d ableton -o ./out --open"),
            ("Detect tempo from Track 2 and align clips to Bar 1 Beat 1", "stlipseven legacy daw recording.mka --tempo-track 2 --align-grid"),
            ("Override BPM and key, and enable Ableton clip warping", "stlipseven legacy daw recording.wav --bpm 124 -k \"F minor\" --warp"),
        ),
    ),
    "session": (
        "Session Archives for Independent Field-Recorder WAVs (X8 or any WAV folder)",
        (
            ("Discover recorder projects and review the session plan (writes nothing without approval)", "stlipseven session create ./recordings"),
            ("Review the plan with an explicit output directory", "stlipseven session create ./recordings -o ./backups"),
            ("Accept the plan and create session archives non-interactively", "stlipseven session create ./recordings --yes"),
            ("Reviewed edits: open the plan in $EDITOR, revalidate, then confirm (interactive TTY only)", "stlipseven session create ./recordings --edit"),
            ("Preserve the final approved plan (including all edits) as JSON for audit", "stlipseven session create ./recordings --yes --plan-out ./backups/plan.json"),
            ("Set the creation-time silence threshold and explicit tempo track", "stlipseven session create ./recordings --yes --threshold-db -60 --tempo-track 2"),
            ("Inspect a session archive (read-only, dispatched by its session.json manifest)", "stlipseven inspect backups/260924_0038.mka"),
            ("Restore a session archive as one separate WAV per logical track", "stlipseven restore ./backups/260924_0038.mka"),
            ("Extract every logical track as a sample-exact stem + session-aware stems.json", "stlipseven extract ./backups/260924_0038.mka -o ./stems"),
        ),
    ),
}


def _format_examples(topic: str | None = None) -> str:
    keys = [topic] if topic else list(_EXAMPLE_SECTIONS.keys())
    blocks: list[str] = []
    for key in keys:
        title, items = _EXAMPLE_SECTIONS[key]
        lines = [f"{title} ({key}):"]
        for desc, cmd in items:
            lines.append(f"  # {desc}")
            lines.append(f"  {cmd}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + "\n"


def _handle_ui(args: argparse.Namespace) -> int:
    return launch_from_namespace(args)


def _handle_install_app(args: argparse.Namespace) -> int:
    if sys.platform != "darwin":
        print("Error: `stlipseven install-app` is only supported on macOS.", file=sys.stderr)
        return 2

    from .macos_app import default_applications_dir, install_macos_app, uninstall_macos_app

    dest = Path("/Applications") if getattr(args, "system", False) else (
        Path(args.dest).expanduser() if getattr(args, "dest", None) else default_applications_dir()
    )
    if getattr(args, "uninstall", False):
        removed = uninstall_macos_app(dest)
        if removed:
            print(f"Removed {dest / 'StlipSeven.app'}")
        else:
            print(f"Not found: {dest / 'StlipSeven.app'}")
        return 0

    try:
        bundle_path = install_macos_app(dest)
    except (OSError, FileNotFoundError) as exc:
        print(f"Error installing StlipSeven.app: {exc}", file=sys.stderr)
        return 1

    print(f"Installed macOS app: {bundle_path}")
    print("Tip: Launch it once and choose Dock -> Options -> Keep in Dock.")
    if getattr(args, "launch", False):
        open_bin = shutil.which("open") or "/usr/bin/open"
        subprocess.run([open_bin, str(bundle_path)], check=False)
    return 0


def _handle_config(args: argparse.Namespace) -> int:
    action = args.config_action
    cfg_path = get_config_path()
    if action == "path":
        if args.json:
            print(json.dumps({"path": str(cfg_path), "exists": cfg_path.is_file()}, indent=2))
        else:
            print(cfg_path)
        return 0
    if action == "reset":
        cfg = reset_config(cfg_path)
        if args.json:
            print(json.dumps({"reset": True, "path": str(cfg_path), "config": cfg.to_dict()}, indent=2))
        else:
            print(f"Reset configuration: {cfg_path}")
        return 0
    cfg = load_config(cfg_path)
    print(json.dumps(cfg.to_dict(), indent=2))
    return 0


def _handle_examples(args: argparse.Namespace) -> int:
    print(_format_examples(args.topic), end="")
    return 0


def _handle_completions(args: argparse.Namespace) -> int:
    print(generate_completion(args.shell, build_parser()), end="")
    return 0


def _iter_subparsers(
    parser: argparse.ArgumentParser,
) -> list[tuple[str, argparse.ArgumentParser]]:
    """Return direct (name, subparser) pairs in definition order."""
    out: list[tuple[str, argparse.ArgumentParser]] = []
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, subparser in action.choices.items():
                out.append((name, subparser))
    return out


def _format_recursive_help(parser: argparse.ArgumentParser) -> str:
    """Format help text for ``parser`` and all nested subcommands recursively."""
    sections: list[str] = [parser.format_help().rstrip()]

    def _walk(current: argparse.ArgumentParser) -> None:
        for _name, subparser in _iter_subparsers(current):
            bar = "=" * 78
            sections.append(f"\n{bar}\nCOMMAND: {subparser.prog}\n{bar}\n{subparser.format_help().rstrip()}")
            _walk(subparser)

    _walk(parser)
    return "\n".join(sections) + "\n"


def _handle_help(args: argparse.Namespace) -> int:
    parser = build_parser()
    if args.topic:
        subparsers = dict(_iter_subparsers(parser))
        target = subparsers.get(args.topic)
        if target is None:
            print(f"Error: unknown command '{args.topic}'.", file=sys.stderr)
            return 2
        print(_format_recursive_help(target), end="")
        return 0
    print(_format_recursive_help(parser), end="")
    return 0


class _SessionPlanEditError(Exception):
    """Actionable failure in the --edit/$EDITOR or --plan-out flow (issue #6)."""


def _edit_plan_in_editor(plan_dict: dict) -> dict:
    """Open the displayed plan JSON in $EDITOR and return the edited document.

    The temporary plan file is always discarded; editor failure or invalid
    JSON raises _SessionPlanEditError with an actionable message.
    """
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
    try:
        argv = shlex.split(editor)
    except ValueError as exc:
        raise _SessionPlanEditError(f"cannot parse editor command {editor!r}: {exc}") from exc
    if not argv:
        raise _SessionPlanEditError("editor command is empty; set $VISUAL or $EDITOR")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix="stlipseven-session-plan-",
            suffix=".json",
            delete=False,
        ) as fh:
            json.dump(plan_dict, fh, indent=2)
            fh.write("\n")
            tmp_path = Path(fh.name)
        try:
            proc = subprocess.run([*argv, str(tmp_path)], check=False)
        except OSError as exc:
            raise _SessionPlanEditError(f"cannot run editor {argv[0]!r}: {exc}") from exc
        if proc.returncode != 0:
            raise _SessionPlanEditError(
                f"editor {argv[0]!r} exited with status {proc.returncode}; "
                "no changes were applied and nothing was written"
            )
        try:
            text = tmp_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise _SessionPlanEditError(f"cannot read the edited plan: {exc}") from exc
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise _SessionPlanEditError(f"edited plan is not valid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise _SessionPlanEditError("edited plan must be a JSON object")
        return data
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _write_plan_output_no_clobber(path: Path, payload: dict) -> None:
    """Publish the approved plan JSON atomically, never overwriting (issue #6)."""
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
        publish_no_clobber(
            tmp_path,
            path,
            lambda p: _SessionPlanEditError(f"refusing to overwrite existing plan output: {p}"),
        )
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _print_session_plan_errors(plan: SessionPlan) -> None:
    """Print every plan/project error actionably (never a raw traceback)."""
    for err in plan.errors:
        print(f"Error: {err}", file=sys.stderr)
    for proj in plan.projects:
        for err in proj.errors:
            print(f"Error [{proj.project_id}]: {err}", file=sys.stderr)


def _handle_session_create(args: argparse.Namespace) -> int:
    """`session create <folder>`: discover, validate, display a JSON plan, and on
    approval (interactive, --yes, or --edit reviewed) create one validated .mka
    session archive per project in the same invocation. --edit opens the plan in
    $EDITOR and revalidates the edited plan before confirmation; --plan-out
    preserves the final approved plan for audit. Anything short of approval
    writes nothing. After approval, every selected project is preflighted
    before the first archive write (issue #7): any preflight failure prevents
    all archive writes; each archive is then committed atomically and
    independently with honest partial-failure reporting."""
    folder = Path(args.folder).expanduser()
    if not folder.is_dir():
        print(f"Error: folder not found or not a directory: {folder}", file=sys.stderr)
        return 2
    if args.edit and args.yes:
        print("Error: --edit and --yes are mutually exclusive.", file=sys.stderr)
        return 2
    if args.tempo_track is not None and args.tempo_track < 1:
        print(
            f"Error: --tempo-track must be a positive integer (got {args.tempo_track}).",
            file=sys.stderr,
        )
        return 2
    user_cfg = _effective_config(args)
    try:
        threshold_db = _resolve_threshold_db(args, user_cfg)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    raw_out = args.output_dir if args.output_dir else user_cfg.backup_output_dir
    output_dir = Path(raw_out).expanduser().resolve() if raw_out else Path.home()

    try:
        plan = discover_session_plan(folder, output_dir)
    except OSError as exc:
        print(f"Error: cannot scan folder: {exc}", file=sys.stderr)
        return 1

    # Always display the reviewable plan as JSON on stdout.
    print(json.dumps(plan.to_dict(), indent=2))

    # Surface unrecognized WAVs so no material is silently dropped from review.
    if plan.unrecognized_files:
        print(
            f"Warning: {len(plan.unrecognized_files)} unrecognized WAV file(s) were not "
            "included in any session project (no X8 prefix group matched):",
            file=sys.stderr,
        )
        for name in plan.unrecognized_files:
            print(f"  {name}", file=sys.stderr)

    if not plan.projects:
        print(f"No session projects discovered under {folder}.", file=sys.stderr)
        return 0

    if args.edit:
        # Reviewed plan editing (issue #6): interactive TTY only.
        if not sys.stdin.isatty():
            print(
                "Note: non-interactive terminal detected — cannot open $EDITOR or "
                "confirm interactively. Re-run in a TTY with --edit, or use --yes to "
                "accept the displayed plan. No archives written.",
                file=sys.stderr,
            )
            return 0
        if plan.has_errors:
            print(
                "The detected plan has validation errors; edit the plan to resolve "
                "them (or fix the sources and re-run).",
                file=sys.stderr,
            )
            _print_session_plan_errors(plan)
        try:
            edited = _edit_plan_in_editor(plan.to_dict())
        except _SessionPlanEditError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        try:
            plan = revalidate_session_plan(
                edited, invocation_output_dir=output_dir, invocation_root_folder=folder
            )
        except (SessionPlanError, OSError) as exc:
            print(f"Error: invalid edited plan: {exc}", file=sys.stderr)
            return 1
        # Fail closed: any revalidation error blocks approval and writes nothing.
        if plan.has_errors:
            _print_session_plan_errors(plan)
            print(
                "Edited session plan has validation errors; no archives written.",
                file=sys.stderr,
            )
            return 1
        if plan.unrecognized_files:
            print(
                f"Warning: {len(plan.unrecognized_files)} unrecognized WAV file(s) were not "
                "included in any session project (no X8 prefix group matched):",
                file=sys.stderr,
            )
            for name in plan.unrecognized_files:
                print(f"  {name}", file=sys.stderr)
        # Display the final edited plan so the user confirms the exact version.
        print(json.dumps(plan.to_dict(), indent=2))
        print(
            f"Review the edited plan above. Approve {len(plan.projects)} session "
            "project(s)? [y/N] ",
            end="",
            file=sys.stderr,
        )
        sys.stderr.flush()
        answer = sys.stdin.readline().strip().lower()
        if answer not in ("y", "yes"):
            print("Aborted. No archives written.")
            return 0
    else:
        # Fail closed: any validation error blocks approval and writes nothing.
        if plan.has_errors:
            _print_session_plan_errors(plan)
            print("Session plan has validation errors; no archives written.", file=sys.stderr)
            return 1

        if not args.yes:
            if not sys.stdin.isatty():
                # Non-TTY without --yes: display the plan and exit cleanly (0), writing nothing.
                print(
                    "Note: non-interactive terminal detected — displaying the session plan only. "
                    "Re-run with --yes to accept the plan and create archives, or run in a TTY "
                    "to review and confirm interactively. No archives written.",
                    file=sys.stderr,
                )
                return 0
            print(
                f"Review the plan above. Approve {len(plan.projects)} session project(s)? [y/N] ",
                end="",
                file=sys.stderr,
            )
            sys.stderr.flush()
            answer = sys.stdin.readline().strip().lower()
            if answer not in ("y", "yes"):
                print("Aborted. No archives written.")
                return 0

    # Approved: preserve the final approved plan for audit when requested
    # (before any archive write, so a plan-output failure writes nothing).
    if args.plan_out:
        plan_out = Path(args.plan_out).expanduser()
        if not plan_out.is_absolute():
            plan_out = Path.cwd() / plan_out
        plan_out = plan_out.resolve()
        if plan_out.exists():
            print(
                f"Error: refusing to overwrite existing plan output: {plan_out}",
                file=sys.stderr,
            )
            return 1
        if not plan_out.parent.is_dir():
            print(
                f"Error: plan output directory does not exist: {plan_out.parent}",
                file=sys.stderr,
            )
            return 1
        collision = next(
            (p.output_path for p in plan.projects if p.output_path == plan_out), None
        )
        if collision is not None:
            print(
                f"Error: --plan-out path collides with a session archive output: {collision}",
                file=sys.stderr,
            )
            return 1
        try:
            _write_plan_output_no_clobber(plan_out, plan.to_dict())
        except _SessionPlanEditError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        except (BackupError, OSError) as exc:
            print(f"Error: cannot write plan output {plan_out}: {exc}", file=sys.stderr)
            return 1
        print(f"Wrote approved session plan to {plan_out}", file=sys.stderr)

    # Batch preflight (issue #7): every selected project is validated before
    # the first archive write; any preflight failure (output collision, stale
    # or invalid selected input, unavailable required tool) prevents all
    # archive writes for this invocation.
    preflight_errors = preflight_session_projects(plan.projects)
    if preflight_errors:
        for message in preflight_errors:
            print(f"Preflight error: {message}", file=sys.stderr)
        print(
            "Session batch preflight failed; no archives were written "
            "(fix the reported issues and re-run 'session create').",
            file=sys.stderr,
        )
        return 1

    # Approved: create one validated session archive per project in this
    # invocation. Each archive is committed atomically and independently: a
    # later failure keeps earlier completed archives in place and discards only
    # the failed archive's temporary output.
    failed: list[str] = []
    created = 0
    for proj in plan.projects:
        try:
            archive = create_session_archive(
                proj,
                on_stage=lambda msg: print(msg, file=sys.stderr),
                threshold_db=threshold_db,
                tempo_track=args.tempo_track,
            )
        except (BackupError, OSError) as exc:
            print(f"Error [{proj.project_id}]: {exc}", file=sys.stderr)
            failed.append(proj.project_id)
            continue
        created += 1
        print(
            f"Created session archive '{archive.name}' "
            f"({archive.stat().st_size} bytes, {len(proj.sources)} track(s)) at {archive}",
            file=sys.stderr,
        )
    if failed:
        print(
            f"Partial failure: session archive creation failed for "
            f"{', '.join(failed)} ({len(failed)} of {len(plan.projects)} "
            f"project(s)). {created} archive(s) completed successfully and remain "
            "in place; failed projects wrote no archive (each project is "
            "committed independently).",
            file=sys.stderr,
        )
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)

    # Convenience shorthand: if the first argument is not a known subcommand
    # and isn't -h/--help/-V/--version, treat it as `stlipseven inspect ...`
    known_subcommands = {
        "extract",
        "legacy",
        "convert",
        "inspect",
        "tp7",
        "backup",
        "restore",
        "repack",
        "session",
        "demo-wav",
        "ui",
        "install-app",
        "config",
        "completions",
        "help",
        "examples",
    }
    if (
        raw_args
        and raw_args[0] not in known_subcommands
        and raw_args[0] not in ("-h", "--help", "-V", "--version")
    ):
        raw_args = ["inspect", *raw_args]

    parser = build_parser()
    if not raw_args:
        parser.print_help()
        return 0

    args = parser.parse_args(raw_args)
    try:
        if args.command == "extract":
            return _handle_extract(args)
        if args.command == "legacy":
            if getattr(args, "legacy_command", None) == "daw":
                return _handle_convert(args)
            print("Error: specify a legacy subcommand (e.g. 'stlipseven legacy daw ...').", file=sys.stderr)
            return 2
        if args.command == "convert":
            print(
                "Warning: 'stlipseven convert' is deprecated; use 'stlipseven legacy daw' "
                "(or 'stlipseven extract' for roughcut stems).",
                file=sys.stderr,
            )
            return _handle_convert(args)
        if args.command == "inspect":
            return _handle_inspect(args)
        if args.command == "tp7":
            return _handle_tp7(args)
        if args.command == "backup":
            return _handle_backup(args)
        if args.command == "restore":
            return _handle_restore(args)
        if args.command == "repack":
            return _handle_repack(args)
        if args.command == "session":
            if getattr(args, "session_command", None) == "create":
                return _handle_session_create(args)
            print(
                "Error: specify a session subcommand (e.g. 'stlipseven session create <folder>').",
                file=sys.stderr,
            )
            return 2
        if args.command == "demo-wav":
            return _handle_demo_wav(args)
        if args.command == "ui":
            return _handle_ui(args)
        if args.command == "install-app":
            return _handle_install_app(args)
        if args.command == "config":
            return _handle_config(args)
        if args.command == "completions":
            return _handle_completions(args)
        if args.command == "help":
            return _handle_help(args)
        if args.command == "examples":
            return _handle_examples(args)
    except KeyboardInterrupt:
        print("Cancelled.", file=sys.stderr)
        if _ACTIVE_CANCELLED_WORKER.is_set():
            sys.stdout.flush()
            sys.stderr.flush()
            os._exit(130)
        return 130

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
