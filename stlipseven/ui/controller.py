# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""Stateful UI controller translating UI commands into StlipSeven core & MTP operations."""

from __future__ import annotations

import inspect
import math
import re
import shutil
import subprocess
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import backup as _backup, core as _core, mtp as _mtp
from ..audio import WavFormatError
from ..backup import repack_backup
from ..core import (
    BackupError,
    NoActiveAudioTracksError,
    analyze_tp7_wav,
    backup_wav_file,
    create_projects_from_tp7,
    create_projects_from_wav,
    extract_stems_with_sidecar,
    restore_backup,
    scan_library_folder,
)
from ..models import (
    BackupFormat,
    CancellationToken,
    DawTarget,
    ProjectConfig,
    ProjectResult,
    TP7DeviceFile,
    WavAnalysis,
    cancellation_requested,
)
from ..mtp import (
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
    switch_tp7_to_mtp_via_midi,
)
from ..runtime import prevent_idle_sleep
from .contract import (
    OperationType,
    SourceMode,
    StageKey,
    UICommand,
    UIErrorEvent,
    UIProgressEvent,
    UIResultEvent,
    UIStageEvent,
    UIStateSnapshot,
)

_ORIG_ANALYZE_TP7_WAV = analyze_tp7_wav
_ORIG_BACKUP_WAV_FILE = backup_wav_file
_ORIG_RESTORE_BACKUP = restore_backup
_ORIG_REPACK_BACKUP = repack_backup
_ORIG_EXTRACT_STEMS_WITH_SIDECAR = extract_stems_with_sidecar
_ORIG_SCAN_LIBRARY_FOLDER = scan_library_folder
_ORIG_CREATE_PROJECTS_FROM_WAV = create_projects_from_wav
_ORIG_CREATE_PROJECTS_FROM_TP7 = create_projects_from_tp7
_ORIG_BACKUP_TP7_RECORDINGS = backup_tp7_recordings
_ORIG_DETECT_TE_USB_DEVICES = detect_te_usb_devices
_ORIG_QUERY_TP7_MIDI_GREET = query_tp7_midi_greet
_ORIG_LIST_TP7_WAV_FILES = list_tp7_wav_files
_ORIG_INSPECT_TP7_WAV_REMOTE = inspect_tp7_wav_remote
_ORIG_DOWNLOAD_TP7_WAV = download_tp7_wav
_ORIG_SWITCH_TP7_TO_MTP = switch_tp7_to_mtp_via_midi
_ORIG_IS_LIBMTP_AVAILABLE = is_libmtp_available
_ORIG_GET_LAST_HEADER_MAP = get_last_tp7_header_map
_ORIG_GET_LAST_STORAGE_INFO = get_last_tp7_storage_info

_VALID_PROFILES = ("default", "opxy")
_VALID_DAWS = ("ableton", "logic", "both")
_VALID_BACKUP_FORMATS = ("flac", "wv", "mka")
_VALID_REPACK_FORMATS = ("flac", "wv", "mka", "wav")
_VALID_TP7_SORTS = ("id", "size", "date", "path", "duration", "channels")


def _resolve_callable(module: Any, name: str, local_fn: Any, orig_fn: Any) -> Any:
    """Resolve a potentially monkeypatched function on either this module or its source module."""
    return local_fn if local_fn is not orig_fn else getattr(module, name)


def _accepts_kwarg(fn: Any, kwarg_name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return True
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == kwarg_name:
            return True
    return False


def _param_lookup(params: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in params:
            return params[key]
    return default


def _parse_bool(value: Any, default: bool = False, field_name: str = "value") -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off", ""):
            return False
    raise ValueError(f"Invalid boolean for '{field_name}': {value!r}.")


def _parse_threshold_db(value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError("threshold_db must be a finite number, got bool.")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"threshold_db must be a finite number (got {value!r}).") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"threshold_db must be finite (got {value!r}).")
    return parsed


def _parse_bpm(value: Any) -> float | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool):
        raise ValueError("bpm must be a number between 5.0 and 990.0, got bool.")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"bpm must be a finite number between 5.0 and 990.0 (got {value!r}).") from exc
    if not math.isfinite(parsed) or not 5.0 <= parsed <= 990.0:
        raise ValueError(f"bpm must be a finite number between 5.0 and 990.0 (got {parsed}).")
    return parsed


def _parse_tempo_track(value: Any) -> int | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool):
        raise ValueError("tempo_track must be an integer between 1 and 6, got bool.")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"tempo_track must be an integer between 1 and 6 (got {value!r}).") from exc
    if not 1 <= parsed <= 6:
        raise ValueError(f"tempo_track must be between 1 and 6 (got {parsed}).")
    return parsed


def _parse_positive_int(value: Any, default: int, field_name: str) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be an integer, got bool.")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be an integer (got {value!r}).") from exc
    if parsed < 1:
        raise ValueError(f"{field_name} must be >= 1 (got {parsed}).")
    return parsed


def _parse_profile(value: Any) -> str:
    if value is None:
        return "default"
    if not isinstance(value, str):
        raise ValueError(f"profile must be a string (got {type(value).__name__}).")
    cleaned = value.strip().lower() or "default"
    if cleaned not in _VALID_PROFILES:
        raise ValueError(f"Invalid profile: {value!r}. Expected 'default' or 'opxy'.")
    return cleaned


def _parse_daw(value: Any) -> DawTarget:
    if not isinstance(value, str):
        raise ValueError(f"daw must be a string (got {type(value).__name__}).")
    cleaned = value.strip().lower()
    if cleaned not in _VALID_DAWS:
        raise ValueError(f"Invalid daw target: {value!r}. Expected 'ableton', 'logic', or 'both'.")
    return cleaned  # type: ignore[return-value]


def _parse_backup_format(value: Any) -> BackupFormat:
    if value is None:
        return "flac"
    if not isinstance(value, str):
        raise ValueError(f"backup_format must be a string (got {type(value).__name__}).")
    cleaned = value.strip().lower() or "flac"
    if cleaned not in _VALID_BACKUP_FORMATS:
        raise ValueError(f"Invalid backup_format: {value!r}. Expected 'flac', 'wv' or 'mka'.")
    return cleaned  # type: ignore[return-value]


def _normalize_track_names(raw: Any) -> dict[int, str]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError(f"track_names must be a mapping (got {type(raw).__name__}).")
    normalized: dict[int, str] = {}
    for raw_k, raw_v in raw.items():
        if isinstance(raw_k, bool):
            raise ValueError("track_names keys must be integers between 1 and 6.")
        try:
            idx = int(raw_k)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid stereo pair key {raw_k!r}; expected 1..6.") from exc
        if not 1 <= idx <= 6:
            raise ValueError(f"Stereo pair index must be between 1 and 6 (got {idx}).")
        if raw_v is None:
            continue
        text = str(raw_v).strip()
        if text:
            normalized[idx] = text
    return normalized


def _parse_optional_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _extract_selector(params: Mapping[str, Any], default: str = "latest") -> str:
    raw = _param_lookup(params, "selector", "tp7_selector", "tp7_file", "file", "file_id")
    if raw is None:
        return default
    if isinstance(raw, bool):
        raise ValueError("selector must be a string or integer file ID, got bool.")
    if isinstance(raw, int):
        return str(raw)
    if not isinstance(raw, str):
        raise ValueError(f"selector must be a string or integer file ID (got {type(raw).__name__}).")
    return raw.strip() or default


def _parse_tp7_filename_datetime(filename: str) -> str | None:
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


def _classify_stage(message: str, default: StageKey = "analyze") -> StageKey:
    low = message.lower()
    if "connect" in low or "midi" in low or "mtp" in low:
        return "connect"
    if "download" in low:
        return "download"
    if "compress" in low or "backup" in low or "encoding" in low or "restor" in low or "unpack" in low:
        return "backup"
    if "analyz" in low:
        return "analyze"
    if "extract" in low:
        return "extract"
    if "ableton" in low:
        return "ableton"
    if "logic" in low:
        return "logic"
    return default


def _stage_fraction_from_wav_overall(overall: float, stage: StageKey, daw: str) -> float:
    clamped = max(0.0, min(1.0, float(overall)))
    if stage == "analyze":
        return min(1.0, clamped / 0.45)
    if stage == "extract":
        return min(1.0, max(0.0, (clamped - 0.45) / 0.40))
    if stage == "ableton":
        span = 0.07 if daw == "both" else 0.15
        return min(1.0, max(0.0, (clamped - 0.85) / span))
    if stage == "logic":
        base = 0.92 if daw == "both" else 0.85
        span = max(1e-6, 1.0 - base)
        return min(1.0, max(0.0, (clamped - base) / span))
    return clamped


def _resolve_bpm_and_key(
    analysis: WavAnalysis,
    bpm: float | None,
    key: str | None,
    output_dir: Path,
) -> tuple[float, str]:
    cfg = ProjectConfig(source_wav=analysis.source_path, output_dir=output_dir, bpm=bpm, key=key)
    resolved_bpm = (
        float(cfg.bpm)
        if cfg.bpm is not None and cfg.bpm > 0
        else analysis.estimated_bpm
    )
    resolved_root, resolved_scale = cfg.resolve_key(analysis)
    return resolved_bpm, f"{resolved_root} {resolved_scale}"


def _open_generated_projects(result: ProjectResult) -> None:
    open_bin = shutil.which("open") or ("/usr/bin/open" if Path("/usr/bin/open").is_file() else None)
    if not open_bin:
        return
    if result.ableton_als_path and result.ableton_als_path.is_file():
        subprocess.run([open_bin, str(result.ableton_als_path)], check=False)
    if result.logic_bundle_path and result.logic_bundle_path.exists():
        subprocess.run([open_bin, str(result.logic_bundle_path)], check=False)


@dataclass(frozen=True)
class _ConversionOptions:
    output_dir: Path
    daw: DawTarget
    threshold_db: float
    profile: str
    track_names: dict[int, str]
    bpm: float | None
    key: str | None
    tempo_track: int | None
    project_name: str | None
    align_grid: bool
    warp_clips: bool
    include_silent: bool
    open_after: bool
    time_sig_numerator: int
    time_sig_denominator: int


def _extract_conversion_options(params: Mapping[str, Any], state: UIStateSnapshot) -> _ConversionOptions:
    raw_out = params.get("output_dir", state.output_dir) or str(Path.home())
    return _ConversionOptions(
        output_dir=Path(str(raw_out)).expanduser().resolve(),
        daw=_parse_daw(params.get("daw", state.daw)),
        threshold_db=_parse_threshold_db(params.get("threshold_db", state.threshold_db)),
        profile=_parse_profile(params.get("profile", state.profile)),
        track_names=_normalize_track_names(_param_lookup(params, "track_names", default=state.track_names)),
        bpm=_parse_bpm(_param_lookup(params, "bpm", "bpm_override", default=state.bpm_override)),
        key=_parse_optional_text(_param_lookup(params, "key", "key_override", default=state.key_override)),
        tempo_track=_parse_tempo_track(_param_lookup(params, "tempo_track", default=state.tempo_track)),
        project_name=_parse_optional_text(_param_lookup(params, "project_name", "name", default=state.project_name)),
        align_grid=_parse_bool(params.get("align_grid"), state.align_grid, "align_grid"),
        warp_clips=_parse_bool(_param_lookup(params, "warp_clips", "warp"), state.warp_clips, "warp_clips"),
        include_silent=_parse_bool(
            _param_lookup(params, "include_silent", "include_silent_tracks"),
            state.include_silent,
            "include_silent",
        ),
        open_after=_parse_bool(_param_lookup(params, "open_after", "open"), state.open_after, "open_after"),
        time_sig_numerator=_parse_positive_int(params.get("time_sig_numerator"), 4, "time_sig_numerator"),
        time_sig_denominator=_parse_positive_int(params.get("time_sig_denominator"), 4, "time_sig_denominator"),
    )


@dataclass
class BatchRetryState:
    """Last batch parameters, failures, and the operation offered for retry."""

    errors: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    params: dict[str, dict[str, Any]] = field(default_factory=dict)
    operation: str | None = None


class OperationCancelledError(Exception):
    """Raised at a safe cooperative cancellation boundary."""


class _StageProgressTracker:
    """Track stage transitions and emit clamped monotonic stage/progress events."""

    def __init__(
        self,
        operation: OperationType,
        *,
        req_id: str,
        emit: Callable[[dict[str, Any]], dict[str, Any]],
        default_stage: StageKey = "connect",
        cancel_event: CancellationToken | None = None,
    ) -> None:
        self.operation = operation
        self.req_id = req_id
        self.emit = emit
        self.default_stage = default_stage
        self.cancel_event = cancel_event
        self.current_stage: StageKey = default_stage
        self.last_overall: float = 0.0

    def _raise_if_cancelled(self) -> None:
        if cancellation_requested(self.cancel_event):
            raise OperationCancelledError("Operation cancelled")

    def on_stage(self, message: str) -> None:
        self._raise_if_cancelled()
        self.current_stage = _classify_stage(message, default=self.default_stage)
        self.emit(
            UIStageEvent(
                operation=self.operation,
                stage=self.current_stage,
                message=message,
                request_id=self.req_id,
            ).to_dict()
        )

    def on_progress(self, fraction: float) -> None:
        self._raise_if_cancelled()
        value = float(fraction)
        if not math.isfinite(value):
            return
        clamped = max(self.last_overall, min(1.0, max(0.0, value)))
        self.last_overall = clamped
        self.emit(
            UIProgressEvent(
                operation=self.operation,
                stage=self.current_stage,
                fraction=clamped,
                overall_fraction=clamped,
                request_id=self.req_id,
            ).to_dict()
        )

    def ensure_complete(self) -> None:
        self._raise_if_cancelled()
        if self.last_overall < 1.0:
            self.last_overall = 1.0
            self.emit(
                UIProgressEvent(
                    operation=self.operation,
                    stage="done",
                    fraction=1.0,
                    overall_fraction=1.0,
                    request_id=self.req_id,
                ).to_dict()
            )


class UIController:
    """Orchestrates StlipSeven local WAV and TP-7 USB/MTP workflows for UI frontends."""

    def __init__(self, state: UIStateSnapshot | None = None) -> None:
        self.state: UIStateSnapshot = state if state is not None else UIStateSnapshot()
        self.cached_analysis: WavAnalysis | None = None
        self.last_result: ProjectResult | None = None
        self.cached_tp7_files: list[TP7DeviceFile] = []
        self._cancel_event = threading.Event()

    def cancel_current(self) -> None:
        """Signal cooperative cancellation for the currently running operation (e.g. library scan)."""
        self._cancel_event.set()

    def clear_current_cancellation(self) -> None:
        """Clear a late STOP at the UI worker boundary before another operation starts."""
        self._cancel_event.clear()

    @property
    def analysis(self) -> WavAnalysis | None:
        return self.cached_analysis

    @analysis.setter
    def analysis(self, value: WavAnalysis | None) -> None:
        self.cached_analysis = value

    def _augment_analysis_dict(
        self,
        analysis: WavAnalysis,
        bpm: float | None,
        key: str | None,
    ) -> dict[str, Any]:
        resolved_bpm, resolved_key = _resolve_bpm_and_key(
            analysis, bpm=bpm, key=key, output_dir=Path(self.state.output_dir)
        )
        payload = analysis.to_dict()
        payload["resolved_bpm"] = resolved_bpm
        payload["resolved_key"] = resolved_key
        return payload

    def _record_conversion_result(
        self,
        result: ProjectResult,
        opts: _ConversionOptions,
        payload: dict[str, Any],
        source_mode: SourceMode,
    ) -> None:
        self.cached_analysis = result.analysis
        self.last_result = result
        self.state.source_mode = source_mode
        self.state.wav_path = str(result.analysis.source_path)
        self.state.output_dir = str(opts.output_dir)
        self.state.project_name = opts.project_name
        self.state.daw = opts.daw
        self.state.threshold_db = opts.threshold_db
        self.state.bpm_override = opts.bpm
        self.state.key_override = opts.key
        self.state.align_grid = opts.align_grid
        self.state.warp_clips = opts.warp_clips
        self.state.include_silent = opts.include_silent
        self.state.open_after = opts.open_after
        self.state.tempo_track = opts.tempo_track
        self.state.profile = opts.profile
        self.state.track_names = dict(opts.track_names)
        self.state.analysis = self._augment_analysis_dict(result.analysis, bpm=opts.bpm, key=opts.key)
        self.state.last_result = payload
        if opts.open_after:
            _open_generated_projects(result)

    def reapply_analysis(
        self,
        threshold_db: float = -70.0,
        profile: str = "default",
        track_names: dict[int, str] | None = None,
        bpm: float | None = None,
        key: str | None = None,
        tempo_track: int | None = None,
    ) -> dict[str, Any]:
        """Recompute pair active flags, names, and resolved BPM/key in memory.

        Disk re-analysis is only triggered if ``tempo_track`` explicitly changed from
        the cached ``analysis.tempo_pair_index`` and the source WAV exists on disk.
        """
        if self.cached_analysis is None:
            raise ValueError("No WAV analysis is currently cached. Inspect a WAV file first.")

        parsed_threshold = _parse_threshold_db(threshold_db)
        parsed_profile = _parse_profile(profile)
        normalized_names = _normalize_track_names(track_names)
        parsed_bpm = _parse_bpm(bpm)
        parsed_key = _parse_optional_text(key)
        parsed_tempo_track = _parse_tempo_track(tempo_track)

        analysis = self.cached_analysis
        if (
            parsed_tempo_track is not None
            and parsed_tempo_track != analysis.tempo_pair_index
            and analysis.source_path.exists()
        ):
            analyze_fn = _resolve_callable(_core, "analyze_tp7_wav", analyze_tp7_wav, _ORIG_ANALYZE_TP7_WAV)
            analysis = analyze_fn(
                wav_path=analysis.source_path,
                threshold_db=parsed_threshold,
                track_names=normalized_names,
                profile=parsed_profile,
                tempo_track=parsed_tempo_track,
            )
            self.cached_analysis = analysis
        else:
            if (
                parsed_tempo_track is not None
                and analysis.stereo_pairs
                and parsed_tempo_track > len(analysis.stereo_pairs)
            ):
                raise ValueError(
                    f"Tempo track {parsed_tempo_track} is out of range for this "
                    f"{len(analysis.stereo_pairs)}-track WAV."
                )
            analysis.threshold_db = parsed_threshold
            for pair in analysis.stereo_pairs:
                idx = pair.pair_index
                pair.has_audio = (not pair.is_digital_zero) and (pair.peak_dbfs > parsed_threshold)
                if idx in normalized_names:
                    pair.name = normalized_names[idx]
                elif parsed_profile == "opxy" and idx == 1:
                    pair.name = "OP-XY Submix (Drums/Bass/Keys)"
                else:
                    pair.name = f"Track {idx} (Ch {pair.left_channel}-{pair.right_channel})"

        payload = self._augment_analysis_dict(analysis, bpm=parsed_bpm, key=parsed_key)
        self.state.threshold_db = parsed_threshold
        self.state.profile = parsed_profile
        self.state.track_names = dict(normalized_names)
        self.state.bpm_override = parsed_bpm
        self.state.key_override = parsed_key
        if parsed_tempo_track is not None:
            self.state.tempo_track = parsed_tempo_track
        self.state.analysis = payload
        return payload

    def dispatch(
        self,
        command: UICommand | Mapping[str, Any],
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Execute a UICommand, stream stage/progress events to ``on_event``, and return terminal event dict."""

        def _emit(ev_dict: dict[str, Any]) -> dict[str, Any]:
            if on_event is not None:
                on_event(ev_dict)
            return ev_dict

        if isinstance(command, UICommand):
            cmd = command
        else:
            raw_op = str(command.get("operation", "") or "") if isinstance(command, Mapping) else ""
            raw_req = str(command.get("request_id", "") or "") if isinstance(command, Mapping) else ""
            try:
                cmd = UICommand.from_dict(command)
            except (ValueError, TypeError) as exc:
                return _emit(
                    UIErrorEvent(
                        operation=raw_op or "inspect_wav",  # type: ignore[arg-type]
                        code="INVALID_ARGUMENT",
                        message=str(exc),
                        request_id=raw_req,
                    ).to_dict()
                )

        req_id = cmd.request_id
        op = cmd.operation
        params = cmd.params
        if cancellation_requested(self._cancel_event):
            self._cancel_event.clear()
            return _emit(
                UIErrorEvent(
                    operation=op,
                    code="OPERATION_CANCELLED",
                    message="Operation cancelled before it started.",
                    request_id=req_id,
                ).to_dict()
            )

        try:
            if op == "scan_library":
                data = self._handle_scan_library(params, req_id=req_id, emit=_emit)
            elif op == "extract_stems":
                data = self._handle_extract_stems(params, req_id=req_id, emit=_emit)
            elif op == "batch_repack":
                data = self._handle_batch_repack(params, req_id=req_id, emit=_emit)
            elif op == "batch_extract":
                data = self._handle_batch_extract(params, req_id=req_id, emit=_emit)
            elif op == "inspect_wav":
                data = self._handle_inspect_wav(params, req_id=req_id, emit=_emit)
            elif op == "reapply_analysis":
                data = self._handle_reapply_analysis(params)
            elif op == "convert_wav":
                data = self._handle_convert_wav(params, req_id=req_id, emit=_emit)
            elif op == "backup_wav":
                data = self._handle_backup_wav(params, req_id=req_id, emit=_emit)
            elif op == "restore_backup":
                data = self._handle_restore_backup(params, req_id=req_id, emit=_emit)
            elif op == "repack_backup":
                data = self._handle_repack_backup(params, req_id=req_id, emit=_emit)
            elif op == "tp7_status":
                data = self._handle_tp7_status(params, req_id=req_id, emit=_emit)
            elif op == "tp7_list":
                data = self._handle_tp7_list(params, req_id=req_id, emit=_emit)
            elif op == "tp7_inspect":
                data = self._handle_tp7_inspect(params, req_id=req_id, emit=_emit)
            elif op == "tp7_pull":
                data = self._handle_tp7_pull(params, req_id=req_id, emit=_emit)
            elif op == "tp7_backup":
                data = self._handle_tp7_backup(params, req_id=req_id, emit=_emit)
            elif op == "tp7_convert":
                data = self._handle_tp7_convert(params, req_id=req_id, emit=_emit)
            else:
                raise ValueError(f"Unsupported operation: {op!r}")

            if isinstance(data, dict) and cancellation_requested(self._cancel_event):
                data["cancelled"] = True
            return _emit(UIResultEvent(operation=op, data=data, request_id=req_id).to_dict())

        except OperationCancelledError as exc:
            return _emit(
                UIErrorEvent(
                    operation=op,
                    code="OPERATION_CANCELLED",
                    message=str(exc),
                    request_id=req_id,
                ).to_dict()
            )
        except NoActiveAudioTracksError as exc:
            return _emit(UIErrorEvent(operation=op, code="NO_ACTIVE_AUDIO_TRACKS", message=str(exc), request_id=req_id).to_dict())
        except FileNotFoundError as exc:
            return _emit(UIErrorEvent(operation=op, code="FILE_NOT_FOUND", message=str(exc), request_id=req_id).to_dict())
        except BackupError as exc:
            return _emit(UIErrorEvent(operation=op, code="BACKUP_ERROR", message=str(exc), request_id=req_id).to_dict())
        except TP7MtpError as exc:
            code = "OPERATION_CANCELLED" if cancellation_requested(self._cancel_event) else "MTP_ERROR"
            return _emit(UIErrorEvent(operation=op, code=code, message=str(exc), request_id=req_id).to_dict())
        except (ValueError, TypeError, WavFormatError) as exc:
            return _emit(UIErrorEvent(operation=op, code="INVALID_ARGUMENT", message=str(exc), request_id=req_id).to_dict())
        except Exception as exc:  # noqa: BLE001
            return _emit(UIErrorEvent(operation=op, code="INTERNAL_ERROR", message=str(exc), request_id=req_id).to_dict())
        finally:
            self._cancel_event.clear()

    def _handle_scan_library(
        self,
        params: Mapping[str, Any],
        *,
        req_id: str,
        emit: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        raw_dir = _param_lookup(params, "library_dir", "directory", "path", default=self.state.library_dir)
        lib_dir = Path(str(raw_dir)).expanduser().resolve() if (raw_dir and str(raw_dir).strip()) else Path.home()
        if not lib_dir.is_dir():
            raise FileNotFoundError(f"Library folder not found: '{lib_dir}'")
        emit(
            UIStageEvent(
                operation="scan_library",
                stage="analyze",
                message=f"Scanning library '{lib_dir.name or lib_dir}'...",
                request_id=req_id,
            ).to_dict()
        )
        scan_fn = _resolve_callable(_core, "scan_library_folder", scan_library_folder, _ORIG_SCAN_LIBRARY_FOLDER)
        scan_kwargs: dict[str, Any] = {}
        if _accepts_kwarg(scan_fn, "cancel_event"):
            scan_kwargs["cancel_event"] = self._cancel_event
        items = scan_fn(lib_dir, **scan_kwargs)
        cancelled = cancellation_requested(self._cancel_event)
        item_dicts = [item.to_dict() if hasattr(item, "to_dict") else dict(item) for item in items]
        self.state.library_dir = str(lib_dir)
        self.state.library_items = item_dicts
        self.state.source_mode = "library"
        emit(
            UIStageEvent(
                operation="scan_library",
                stage="done",
                message=(
                    f"Scan stopped ({len(item_dicts)} item(s) found so far)"
                    if cancelled
                    else f"Found {len(item_dicts)} recording(s) / archive(s)"
                ),
                request_id=req_id,
            ).to_dict()
        )
        return {
            "library_dir": str(lib_dir),
            "items": item_dicts,
            "count": len(item_dicts),
            "cancelled": cancelled,
        }

    def _handle_extract_stems(
        self,
        params: Mapping[str, Any],
        *,
        req_id: str,
        emit: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        raw_src = _param_lookup(params, "source_path", "wav_path", "path", default=self.state.wav_path)
        if raw_src is None or not str(raw_src).strip():
            raise ValueError("Missing required parameter: source_path.")
        source_path = Path(str(raw_src)).expanduser().resolve()

        raw_out = _param_lookup(params, "output_dir", "stems_output_dir", default=self.state.stems_output_dir)
        output_dir = Path(str(raw_out)).expanduser().resolve() if (raw_out and str(raw_out).strip()) else Path.home()

        threshold_db = _parse_threshold_db(_param_lookup(params, "threshold_db", default=self.state.threshold_db))
        profile = _parse_profile(_param_lookup(params, "profile", default=self.state.profile))
        tempo_track = _parse_tempo_track(_param_lookup(params, "tempo_track", default=self.state.tempo_track))
        bpm = _parse_bpm(_param_lookup(params, "bpm", default=self.state.bpm_override))
        key = _parse_optional_text(_param_lookup(params, "key", default=self.state.key_override))
        project_name = _parse_optional_text(_param_lookup(params, "project_name", "name", default=self.state.project_name))
        include_silent = _parse_bool(
            _param_lookup(params, "include_silent", default=self.state.include_silent),
            default=self.state.include_silent,
            field_name="include_silent",
        )
        raw_names = _param_lookup(params, "track_names", default=self.state.track_names)
        track_names = _normalize_track_names(raw_names)

        tracker = _StageProgressTracker("extract_stems", req_id=req_id, emit=emit, default_stage="extract")
        emit(
            UIStageEvent(
                operation="extract_stems",
                stage="extract",
                message=f"Extracting stems from '{source_path.name}'...",
                request_id=req_id,
            ).to_dict()
        )
        extract_fn = _resolve_callable(
            _core,
            "extract_stems_with_sidecar",
            extract_stems_with_sidecar,
            _ORIG_EXTRACT_STEMS_WITH_SIDECAR,
        )
        kwargs: dict[str, Any] = {
            "source_path": source_path,
            "output_dir": output_dir,
            "project_name": project_name,
            "threshold_db": threshold_db,
            "bpm": bpm,
            "key": key,
            "profile": profile,
            "tempo_track": tempo_track,
            "track_names": track_names,
            "include_silent": include_silent,
        }
        if _accepts_kwarg(extract_fn, "on_stage"):
            kwargs["on_stage"] = tracker.on_stage
        if _accepts_kwarg(extract_fn, "on_progress"):
            kwargs["on_progress"] = tracker.on_progress

        result = extract_fn(**kwargs)
        tracker.ensure_complete()
        payload = result.to_dict()
        self.state.stems_output_dir = str(output_dir)
        self.state.last_result = payload
        emit(
            UIStageEvent(
                operation="extract_stems",
                stage="done",
                message=f"Extracted {len(result.extracted_stems)} stem(s) + {result.sidecar_path.name}",
                request_id=req_id,
            ).to_dict()
        )
        return payload

    def _handle_batch_repack(
        self,
        params: Mapping[str, Any],
        *,
        req_id: str,
        emit: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        raw_paths = _param_lookup(params, "paths", "source_paths", default=None)
        if not isinstance(raw_paths, list) or not raw_paths:
            raise ValueError("Missing required parameter: paths (non-empty list).")
        raw_fmt = str(_param_lookup(params, "to_format", "format", default="mka") or "mka").strip().lower()
        if raw_fmt not in _VALID_REPACK_FORMATS:
            raise ValueError(f"Unsupported repack format: {raw_fmt!r}")
        raw_out = _param_lookup(params, "output_dir", default=None)
        output_dir = Path(str(raw_out)).expanduser().resolve() if (raw_out and str(raw_out).strip()) else None
        force = _parse_bool(_param_lookup(params, "force", default=False), field_name="force")
        delete_source = _parse_bool(_param_lookup(params, "delete_source", default=False), field_name="delete_source")
        include_silent = _parse_bool(_param_lookup(params, "include_silent", default=False), field_name="include_silent")
        threshold_db = _parse_threshold_db(_param_lookup(params, "threshold_db", default=self.state.threshold_db))
        profile = _parse_profile(_param_lookup(params, "profile", default=self.state.profile))

        repack_fn = _resolve_callable(_backup, "repack_backup", repack_backup, _ORIG_REPACK_BACKUP)
        results: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        total = len(raw_paths)
        with prevent_idle_sleep("StlipSeven batch repack"):
            for idx, raw_p in enumerate(raw_paths, start=1):
                if cancellation_requested(self._cancel_event):
                    break
                src = Path(str(raw_p)).expanduser().resolve()
                emit(
                    UIStageEvent(
                        operation="batch_repack",
                        stage="backup",
                        message=f"[{idx}/{total}] Repacking '{src.name}' -> .{raw_fmt}...",
                        request_id=req_id,
                    ).to_dict()
                )
                try:
                    kwargs: dict[str, Any] = {
                        "source_path": src,
                        "to_format": raw_fmt,
                        "output_dir": output_dir,
                        "force": force,
                        "delete_source": delete_source,
                        "threshold_db": threshold_db,
                        "include_silent": include_silent,
                        "profile": profile,
                    }
                    if _accepts_kwarg(repack_fn, "cancel_event"):
                        kwargs["cancel_event"] = self._cancel_event
                    res = repack_fn(**kwargs)
                    entry = res.to_dict()
                    if cancellation_requested(self._cancel_event):
                        entry["cancelled"] = True
                    results.append(entry)
                except OperationCancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    errors.append({"path": str(src), "error": str(exc)})
                emit(
                    UIProgressEvent(
                        operation="batch_repack",
                        stage="backup",
                        fraction=idx / float(total),
                        overall_fraction=idx / float(total),
                        request_id=req_id,
                    ).to_dict()
                )

        cancelled = cancellation_requested(self._cancel_event)
        emit(
            UIStageEvent(
                operation="batch_repack",
                stage="done",
                message=(
                    f"Batch repack cancelled: {len(results)} ok, {len(errors)} failed"
                    if cancelled
                    else f"Batch repack complete: {len(results)} ok, {len(errors)} failed"
                ),
                request_id=req_id,
            ).to_dict()
        )
        return {
            "to_format": raw_fmt,
            "results": results,
            "errors": errors,
            "completed_count": len(results),
            "error_count": len(errors),
            "cancelled": cancelled,
        }

    def _handle_batch_extract(
        self,
        params: Mapping[str, Any],
        *,
        req_id: str,
        emit: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        raw_paths = _param_lookup(params, "paths", "source_paths", default=None)
        if not isinstance(raw_paths, list) or not raw_paths:
            raise ValueError("Missing required parameter: paths (non-empty list).")
        raw_out = _param_lookup(params, "output_dir", "stems_output_dir", default=self.state.stems_output_dir)
        output_dir = Path(str(raw_out)).expanduser().resolve() if (raw_out and str(raw_out).strip()) else Path.home()
        threshold_db = _parse_threshold_db(_param_lookup(params, "threshold_db", default=self.state.threshold_db))
        profile = _parse_profile(_param_lookup(params, "profile", default=self.state.profile))
        include_silent = _parse_bool(
            _param_lookup(params, "include_silent", default=self.state.include_silent),
            default=self.state.include_silent,
            field_name="include_silent",
        )

        extract_fn = _resolve_callable(
            _core,
            "extract_stems_with_sidecar",
            extract_stems_with_sidecar,
            _ORIG_EXTRACT_STEMS_WITH_SIDECAR,
        )
        results: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        total = len(raw_paths)
        for idx, raw_p in enumerate(raw_paths, start=1):
            if cancellation_requested(self._cancel_event):
                break
            src = Path(str(raw_p)).expanduser().resolve()
            emit(
                UIStageEvent(
                    operation="batch_extract",
                    stage="extract",
                    message=f"[{idx}/{total}] Extracting stems from '{src.name}'...",
                    request_id=req_id,
                ).to_dict()
            )
            try:
                res = extract_fn(
                    source_path=src,
                    output_dir=output_dir,
                    threshold_db=threshold_db,
                    profile=profile,
                    include_silent=include_silent,
                )
                results.append(res.to_dict())
            except Exception as exc:  # noqa: BLE001
                errors.append({"path": str(src), "error": str(exc)})
            emit(
                UIProgressEvent(
                    operation="batch_extract",
                    stage="extract",
                    fraction=idx / float(total),
                    overall_fraction=idx / float(total),
                    request_id=req_id,
                ).to_dict()
            )

        cancelled = cancellation_requested(self._cancel_event)
        emit(
            UIStageEvent(
                operation="batch_extract",
                stage="done",
                message=(
                    f"Batch extract cancelled: {len(results)} ok, {len(errors)} failed"
                    if cancelled
                    else f"Batch extract complete: {len(results)} ok, {len(errors)} failed"
                ),
                request_id=req_id,
            ).to_dict()
        )
        return {
            "output_dir": str(output_dir),
            "results": results,
            "errors": errors,
            "completed_count": len(results),
            "error_count": len(errors),
            "cancelled": cancelled,
        }

    def _handle_inspect_wav(
        self,
        params: Mapping[str, Any],
        *,
        req_id: str,
        emit: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        raw_wav = params.get("wav_path", params.get("path", self.state.wav_path))
        if raw_wav is None or not str(raw_wav).strip():
            raise ValueError("Missing required parameter: wav_path.")
        wav_path = Path(str(raw_wav)).expanduser().resolve()

        threshold_db = _parse_threshold_db(params.get("threshold_db", self.state.threshold_db))
        profile = _parse_profile(params.get("profile", self.state.profile))
        tempo_track = _parse_tempo_track(_param_lookup(params, "tempo_track", default=self.state.tempo_track))
        track_names = _normalize_track_names(_param_lookup(params, "track_names", default=self.state.track_names))
        bpm = _parse_bpm(_param_lookup(params, "bpm", "bpm_override", default=self.state.bpm_override))
        key = _parse_optional_text(_param_lookup(params, "key", "key_override", default=self.state.key_override))

        emit(UIStageEvent(operation="inspect_wav", stage="analyze", message=f"Analyzing TP-7 WAV file: {wav_path.name}", request_id=req_id).to_dict())

        analyze_fn = _resolve_callable(_core, "analyze_tp7_wav", analyze_tp7_wav, _ORIG_ANALYZE_TP7_WAV)

        def _on_progress(frac: float) -> None:
            if cancellation_requested(self._cancel_event):
                raise OperationCancelledError("Inspection cancelled")
            clamped = max(0.0, min(1.0, float(frac)))
            emit(
                UIProgressEvent(
                    operation="inspect_wav",
                    stage="analyze",
                    fraction=clamped,
                    overall_fraction=clamped,
                    request_id=req_id,
                ).to_dict()
            )

        kwargs: dict[str, Any] = {
            "wav_path": wav_path,
            "threshold_db": threshold_db,
            "track_names": track_names,
            "profile": profile,
            "tempo_track": tempo_track,
        }
        if _accepts_kwarg(analyze_fn, "on_progress"):
            kwargs["on_progress"] = _on_progress

        if cancellation_requested(self._cancel_event):
            raise OperationCancelledError("Inspection cancelled")
        analysis = analyze_fn(**kwargs)
        if cancellation_requested(self._cancel_event):
            raise OperationCancelledError("Inspection cancelled")
        self.cached_analysis = analysis
        payload = self._augment_analysis_dict(analysis, bpm=bpm, key=key)

        self.state.source_mode = "local"
        self.state.wav_path = str(analysis.source_path)
        self.state.threshold_db = threshold_db
        self.state.profile = profile
        self.state.tempo_track = tempo_track
        self.state.track_names = dict(track_names)
        self.state.bpm_override = bpm
        self.state.key_override = key
        self.state.analysis = payload

        emit(
            UIStageEvent(
                operation="inspect_wav",
                stage="done",
                message=f"Analyzed {analysis.source_path.name} ({len(analysis.active_pairs)} active pairs)",
                request_id=req_id,
            ).to_dict()
        )
        return payload

    def _handle_reapply_analysis(self, params: Mapping[str, Any]) -> dict[str, Any]:
        if cancellation_requested(self._cancel_event):
            raise OperationCancelledError("Reanalysis cancelled")
        if "tempo_track" in params and params["tempo_track"] is None:
            self.state.tempo_track = None

        result = self.reapply_analysis(
            threshold_db=params.get("threshold_db", self.state.threshold_db),
            profile=params.get("profile", self.state.profile),
            track_names=_param_lookup(params, "track_names", default=self.state.track_names),
            bpm=_param_lookup(params, "bpm", "bpm_override", default=self.state.bpm_override),
            key=_param_lookup(params, "key", "key_override", default=self.state.key_override),
            tempo_track=params.get("tempo_track"),
        )
        if cancellation_requested(self._cancel_event):
            raise OperationCancelledError("Reanalysis cancelled")
        return result

    def _handle_convert_wav(
        self,
        params: Mapping[str, Any],
        *,
        req_id: str,
        emit: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        raw_wav = params.get("wav_path", params.get("path", self.state.wav_path))
        if raw_wav is None or not str(raw_wav).strip():
            raise ValueError("Missing required parameter: wav_path.")
        wav_path = Path(str(raw_wav)).expanduser().resolve()
        opts = _extract_conversion_options(params, self.state)

        cfg = ProjectConfig(
            source_wav=wav_path,
            output_dir=opts.output_dir,
            project_name=opts.project_name,
            daw=opts.daw,
            threshold_db=opts.threshold_db,
            bpm=opts.bpm,
            key=opts.key,
            time_sig_numerator=opts.time_sig_numerator,
            time_sig_denominator=opts.time_sig_denominator,
            warp_clips=opts.warp_clips,
            align_grid=opts.align_grid,
            tempo_track=opts.tempo_track,
            include_silent_tracks=opts.include_silent,
            profile=opts.profile,
            track_names=opts.track_names,
        )

        current_stage: StageKey = "analyze"

        def _on_stage(msg: str) -> None:
            nonlocal current_stage
            current_stage = _classify_stage(msg, default=current_stage)
            emit(UIStageEvent(operation="convert_wav", stage=current_stage, message=msg, request_id=req_id).to_dict())

        def _on_progress(overall: float) -> None:
            clamped = max(0.0, min(1.0, float(overall)))
            emit(
                UIProgressEvent(
                    operation="convert_wav",
                    stage=current_stage,
                    fraction=_stage_fraction_from_wav_overall(clamped, current_stage, opts.daw),
                    overall_fraction=clamped,
                    request_id=req_id,
                ).to_dict()
            )

        create_fn = _resolve_callable(
            _core, "create_projects_from_wav", create_projects_from_wav, _ORIG_CREATE_PROJECTS_FROM_WAV
        )
        kwargs: dict[str, Any] = {"on_stage": _on_stage}
        if _accepts_kwarg(create_fn, "on_progress"):
            kwargs["on_progress"] = _on_progress

        result = create_fn(cfg, **kwargs)
        result_dict = result.to_dict()
        self._record_conversion_result(result, opts, result_dict, source_mode="local")

        emit(
            UIStageEvent(
                operation="convert_wav",
                stage="done",
                message=f"Generated project '{result.project_name}'",
                request_id=req_id,
            ).to_dict()
        )
        return result_dict

    def _handle_backup_wav(
        self,
        params: Mapping[str, Any],
        *,
        req_id: str,
        emit: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        raw_wav = params.get("wav_path", params.get("path", self.state.wav_path))
        if raw_wav is None or not str(raw_wav).strip():
            raise ValueError("Missing required parameter: wav_path.")
        wav_path = Path(str(raw_wav)).expanduser().resolve()

        raw_out = _param_lookup(params, "output_dir", "destination_dir", default=None)
        out_dir = Path(str(raw_out)).expanduser().resolve() if (raw_out is not None and str(raw_out).strip()) else Path(self.state.output_dir or str(Path.home()))
        backup_format = _parse_backup_format(_param_lookup(params, "backup_format", "format", default="flac"))
        threshold_db = _parse_threshold_db(params.get("threshold_db", self.state.threshold_db))
        include_silent = _parse_bool(
            _param_lookup(params, "include_silent", "include_silent_tracks", default=self.state.include_silent),
            self.state.include_silent,
            "include_silent",
        )
        profile = _parse_profile(params.get("profile", self.state.profile))
        track_names = _normalize_track_names(_param_lookup(params, "track_names", default=self.state.track_names))
        force = _parse_bool(params.get("force"), False, "force")

        tracker = _StageProgressTracker("backup_wav", req_id=req_id, emit=emit, default_stage="backup")
        emit(
            UIStageEvent(
                operation="backup_wav",
                stage="backup",
                message=f"Backing up '{wav_path.name}' ({backup_format})...",
                request_id=req_id,
            ).to_dict()
        )

        backup_fn = _resolve_callable(_core, "backup_wav_file", backup_wav_file, _ORIG_BACKUP_WAV_FILE)
        kwargs: dict[str, Any] = {
            "wav_path": wav_path,
            "output_dir": out_dir,
            "backup_format": backup_format,
            "threshold_db": threshold_db,
            "include_silent": include_silent,
            "profile": profile,
            "track_names": track_names,
            "force": force,
        }
        if _accepts_kwarg(backup_fn, "on_stage"):
            kwargs["on_stage"] = tracker.on_stage
        if _accepts_kwarg(backup_fn, "on_progress"):
            kwargs["on_progress"] = tracker.on_progress

        result = backup_fn(**kwargs)
        tracker.ensure_complete()
        payload = result.to_dict()
        emit(
            UIStageEvent(
                operation="backup_wav",
                stage="done",
                message=f"Backed up '{wav_path.name}' -> {result.backup_path.name}",
                request_id=req_id,
            ).to_dict()
        )
        return payload

    def _handle_restore_backup(
        self,
        params: Mapping[str, Any],
        *,
        req_id: str,
        emit: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        raw_bkp = _param_lookup(params, "backup_path", "path", "wav_path", default=self.state.wav_path)
        if raw_bkp is None or not str(raw_bkp).strip():
            raise ValueError("Missing required parameter: backup_path.")
        backup_path = Path(str(raw_bkp)).expanduser().resolve()
        raw_out = _param_lookup(params, "output_path", "output", default=None)
        output_path = Path(str(raw_out)).expanduser().resolve() if (raw_out is not None and str(raw_out).strip()) else None

        tracker = _StageProgressTracker("restore_backup", req_id=req_id, emit=emit, default_stage="backup")
        emit(
            UIStageEvent(
                operation="restore_backup",
                stage="backup",
                message=f"Restoring '{backup_path.name}' to WAV...",
                request_id=req_id,
            ).to_dict()
        )

        restore_fn = _resolve_callable(_core, "restore_backup", restore_backup, _ORIG_RESTORE_BACKUP)
        kwargs: dict[str, Any] = {
            "backup_path": backup_path,
            "output_path": output_path,
        }
        if _accepts_kwarg(restore_fn, "on_stage"):
            kwargs["on_stage"] = tracker.on_stage
        if _accepts_kwarg(restore_fn, "on_progress"):
            kwargs["on_progress"] = tracker.on_progress

        result = restore_fn(**kwargs)
        tracker.ensure_complete()
        payload = result.to_dict()
        emit(
            UIStageEvent(
                operation="restore_backup",
                stage="done",
                message=f"Restored '{result.restored_wav_path.name}'",
                request_id=req_id,
            ).to_dict()
        )
        return payload

    def _handle_repack_backup(
        self,
        params: Mapping[str, Any],
        *,
        req_id: str,
        emit: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        raw_src = _param_lookup(params, "source_path", "backup_path", "path", "wav_path", default=self.state.wav_path)
        if raw_src is None or not str(raw_src).strip():
            raise ValueError("Missing required parameter: source_path.")
        source_path = Path(str(raw_src)).expanduser().resolve()

        raw_fmt = str(_param_lookup(params, "to_format", "format", default="mka") or "mka").strip().lower()
        if raw_fmt not in _VALID_REPACK_FORMATS:
            raise ValueError(f"Unsupported repack format: {raw_fmt!r}")

        raw_out = _param_lookup(params, "output_dir", "output_path", "output", default=None)
        output_dir = Path(str(raw_out)).expanduser().resolve() if (raw_out is not None and str(raw_out).strip()) else None

        force = bool(_param_lookup(params, "force", default=False))
        delete_source = bool(_param_lookup(params, "delete_source", default=False))
        include_silent = bool(_param_lookup(params, "include_silent", default=False))
        threshold_db = float(_param_lookup(params, "threshold_db", default=self.state.threshold_db))
        profile = str(_param_lookup(params, "profile", default=self.state.profile) or "default")
        track_names = _param_lookup(params, "track_names", default=None)

        tracker = _StageProgressTracker("repack_backup", req_id=req_id, emit=emit, default_stage="backup")
        emit(
            UIStageEvent(
                operation="repack_backup",
                stage="backup",
                message=f"Repacking '{source_path.name}' -> .{raw_fmt}...",
                request_id=req_id,
            ).to_dict()
        )

        repack_fn = _resolve_callable(_backup, "repack_backup", repack_backup, _ORIG_REPACK_BACKUP)
        kwargs: dict[str, Any] = {
            "source_path": source_path,
            "to_format": raw_fmt,
            "output_dir": output_dir,
            "force": force,
            "delete_source": delete_source,
            "threshold_db": threshold_db,
            "include_silent": include_silent,
            "profile": profile,
            "track_names": track_names,
        }
        if _accepts_kwarg(repack_fn, "on_stage"):
            kwargs["on_stage"] = tracker.on_stage
        if _accepts_kwarg(repack_fn, "on_progress"):
            kwargs["on_progress"] = tracker.on_progress
        if _accepts_kwarg(repack_fn, "cancel_event"):
            kwargs["cancel_event"] = self._cancel_event

        result = repack_fn(**kwargs)
        tracker.ensure_complete()
        payload = result.to_dict()
        payload["delete_source_requested"] = delete_source
        emit(
            UIStageEvent(
                operation="repack_backup",
                stage="done",
                message=f"Repacked '{source_path.name}' -> {result.target_path.name}",
                request_id=req_id,
            ).to_dict()
        )
        return payload

    def _handle_tp7_status(
        self,
        params: Mapping[str, Any],
        *,
        req_id: str,
        emit: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        switch_to_mtp = _parse_bool(params.get("switch_to_mtp"), False, "switch_to_mtp")
        raw_timeout = params.get("timeout_seconds", 12.0)
        if isinstance(raw_timeout, bool):
            raise ValueError("timeout_seconds must be a positive number.")
        timeout_seconds = float(raw_timeout)
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError(f"timeout_seconds must be > 0 (got {timeout_seconds}).")

        emit(UIStageEvent(operation="tp7_status", stage="connect", message="Checking TP-7 USB connection...", request_id=req_id).to_dict())

        detect_fn = _resolve_callable(_mtp, "detect_te_usb_devices", detect_te_usb_devices, _ORIG_DETECT_TE_USB_DEVICES)
        libmtp_fn = _resolve_callable(_mtp, "is_libmtp_available", is_libmtp_available, _ORIG_IS_LIBMTP_AVAILABLE)
        greet_fn = _resolve_callable(_mtp, "query_tp7_midi_greet", query_tp7_midi_greet, _ORIG_QUERY_TP7_MIDI_GREET)
        switch_fn = _resolve_callable(_mtp, "switch_tp7_to_mtp_via_midi", switch_tp7_to_mtp_via_midi, _ORIG_SWITCH_TP7_TO_MTP)

        usb_devs = detect_fn()
        libmtp_ok = bool(libmtp_fn())

        def _dev_is_mtp(dev: Any) -> bool:
            return dev.product_id != 0x8019 and "mtp" in dev.product_name.lower()

        in_mtp_mode = any(_dev_is_mtp(d) for d in usb_devs)
        has_midi_dev = any(not _dev_is_mtp(d) for d in usb_devs)
        greet_info = greet_fn() if has_midi_dev else None

        switched: bool | None = None
        if switch_to_mtp and usb_devs and not in_mtp_mode:
            emit(
                UIStageEvent(
                    operation="tp7_status",
                    stage="connect",
                    message="Switching TP-7 from USB Audio/MIDI mode to MTP mode...",
                    request_id=req_id,
                ).to_dict()
            )
            switched = bool(switch_fn(timeout_seconds=timeout_seconds))
            usb_devs = detect_fn()
            in_mtp_mode = any(_dev_is_mtp(d) for d in usb_devs)

        powered_off = bool(usb_devs and not in_mtp_mode and not greet_info)

        status_data: dict[str, Any] = {
            "connected": bool(usb_devs),
            "mtp_ready": in_mtp_mode,
            "powered_off": powered_off,
            "libmtp_installed": libmtp_ok,
            "usb_devices": [
                {
                    "vendor_id": f"0x{d.vendor_id:04x}",
                    "product_id": f"0x{d.product_id:04x}",
                    "product_name": d.product_name,
                    "serial_number": d.serial_number,
                    "manufacturer": d.manufacturer,
                    "mtp_ready": _dev_is_mtp(d),
                }
                for d in usb_devs
            ],
            "midi_greet": greet_info,
        }
        if switched is not None:
            status_data["switched_to_mtp"] = switched

        if in_mtp_mode:
            done_message = "TP-7 MTP ready"
        elif powered_off:
            done_message = "TP-7 connected — powered off or in standby (turn on TP-7)"
        elif usb_devs:
            done_message = "TP-7 connected (Audio/MIDI)"
        else:
            done_message = "No TP-7 USB device detected"

        self.state.tp7_status = status_data
        emit(
            UIStageEvent(
                operation="tp7_status",
                stage="done",
                message=done_message,
                request_id=req_id,
            ).to_dict()
        )
        return status_data

    def _handle_tp7_list(
        self,
        params: Mapping[str, Any],
        *,
        req_id: str,
        emit: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        include_headers = _parse_bool(
            _param_lookup(params, "include_headers", "details"),
            False,
            "include_headers",
        )
        raw_sort = _param_lookup(params, "sort_by", "sort")
        sort_by: str | None = None
        if raw_sort is not None and str(raw_sort).strip():
            sort_by = str(raw_sort).strip().lower()
            if sort_by not in _VALID_TP7_SORTS:
                raise ValueError(
                    f"Invalid sort field: {raw_sort!r}. Expected one of: {', '.join(_VALID_TP7_SORTS)}."
                )
        desc = _parse_bool(params.get("desc"), False, "desc")
        need_headers = bool(include_headers or sort_by in ("duration", "channels"))

        emit(
            UIStageEvent(
                operation="tp7_list",
                stage="connect",
                message="Scanning TP-7 WAV recordings over USB MTP...",
                request_id=req_id,
            ).to_dict()
        )

        list_fn = _resolve_callable(_mtp, "list_tp7_wav_files", list_tp7_wav_files, _ORIG_LIST_TP7_WAV_FILES)
        hdr_fn = _resolve_callable(_mtp, "get_last_tp7_header_map", get_last_tp7_header_map, _ORIG_GET_LAST_HEADER_MAP)
        storage_fn = _resolve_callable(
            _mtp, "get_last_tp7_storage_info", get_last_tp7_storage_info, _ORIG_GET_LAST_STORAGE_INFO
        )

        tracker = _StageProgressTracker(
            "tp7_list", req_id=req_id, emit=emit, default_stage="connect", cancel_event=self._cancel_event
        )
        list_kwargs: dict[str, Any] = {}
        if _accepts_kwarg(list_fn, "include_headers"):
            list_kwargs["include_headers"] = need_headers
        if _accepts_kwarg(list_fn, "on_stage"):
            list_kwargs["on_stage"] = tracker.on_stage
        if _accepts_kwarg(list_fn, "on_progress"):
            list_kwargs["on_progress"] = tracker.on_progress
        if _accepts_kwarg(list_fn, "cancel_event"):
            list_kwargs["cancel_event"] = self._cancel_event

        files = list(list_fn(**list_kwargs))
        headers = hdr_fn() if need_headers else {}
        storage = storage_fn()

        sort_keys: dict[str, Callable[[TP7DeviceFile], Any]] = {
            "id": lambda f: f.file_id,
            "size": lambda f: (f.size_bytes, f.file_id),
            "date": lambda f: (_parse_tp7_filename_datetime(f.filename) or "", f.file_id),
            "path": lambda f: (f.display_path.lower(), f.file_id),
            "duration": lambda f: (headers[f.file_id].duration_seconds if f.file_id in headers else -1.0, f.file_id),
            "channels": lambda f: (headers[f.file_id].channels if f.file_id in headers else -1, f.file_id),
        }
        if sort_by is not None:
            files.sort(key=sort_keys[sort_by], reverse=desc)
        elif desc:
            files.reverse()

        files_payload: list[dict[str, Any]] = []
        headers_payload: dict[str, dict[str, Any]] = {}
        for f in files:
            item = f.to_dict()
            item["date_time"] = _parse_tp7_filename_datetime(f.filename)
            hdr_obj = headers.get(f.file_id)
            if hdr_obj is not None:
                hdr_dict = dict(hdr_obj.to_dict())
                hdr_dict.setdefault("format_label", hdr_obj.format_label)
                item["header"] = hdr_dict
                headers_payload[str(f.file_id)] = hdr_dict
            files_payload.append(item)

        storage_payload: dict[str, Any] | None = None
        if storage is not None:
            storage_payload = {
                "total_bytes": storage.total_bytes,
                "free_bytes": storage.free_bytes,
                "free_percent": round(storage.free_percent, 2),
            }

        self.cached_tp7_files = list(files)
        self.state.tp7_files = files_payload

        tracker.ensure_complete()
        emit(
            UIStageEvent(
                operation="tp7_list",
                stage="done",
                message=f"Found {len(files_payload)} WAV recording(s) on TP-7",
                request_id=req_id,
            ).to_dict()
        )
        return {
            "files": files_payload,
            "headers": headers_payload,
            "count": len(files_payload),
            "storage": storage_payload,
        }

    def _handle_tp7_inspect(
        self,
        params: Mapping[str, Any],
        *,
        req_id: str,
        emit: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        selector = _extract_selector(params, default="latest")
        peak = _parse_bool(params.get("peak"), False, "peak")
        raw_peak_sec = params.get("peak_seconds", 1.0)
        if isinstance(raw_peak_sec, bool):
            raise ValueError("peak_seconds must be a positive number.")
        peak_seconds = float(raw_peak_sec)
        if not math.isfinite(peak_seconds) or peak_seconds <= 0:
            raise ValueError(f"peak_seconds must be > 0 (got {peak_seconds}).")
        threshold_db = _parse_threshold_db(params.get("threshold_db", self.state.threshold_db))

        emit(
            UIStageEvent(
                operation="tp7_inspect",
                stage="connect",
                message=f"Inspecting remote TP-7 WAV ({selector})...",
                request_id=req_id,
            ).to_dict()
        )

        inspect_fn = _resolve_callable(
            _mtp, "inspect_tp7_wav_remote", inspect_tp7_wav_remote, _ORIG_INSPECT_TP7_WAV_REMOTE
        )
        tracker = _StageProgressTracker(
            "tp7_inspect", req_id=req_id, emit=emit, default_stage="connect", cancel_event=self._cancel_event
        )
        inspect_kwargs: dict[str, Any] = {
            "selector": selector,
            "peak": peak,
            "peak_seconds": peak_seconds,
            "threshold_db": threshold_db,
        }
        if _accepts_kwarg(inspect_fn, "on_stage"):
            inspect_kwargs["on_stage"] = tracker.on_stage
        if _accepts_kwarg(inspect_fn, "on_progress"):
            inspect_kwargs["on_progress"] = tracker.on_progress
        if _accepts_kwarg(inspect_fn, "cancel_event"):
            inspect_kwargs["cancel_event"] = self._cancel_event
        info = inspect_fn(**inspect_kwargs)

        tracker.ensure_complete()
        emit(UIStageEvent(operation="tp7_inspect", stage="done", message="Remote TP-7 inspection complete", request_id=req_id).to_dict())
        return dict(info)

    def _handle_tp7_pull(
        self,
        params: Mapping[str, Any],
        *,
        req_id: str,
        emit: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        selector = _extract_selector(params, default="latest")
        raw_dest = _param_lookup(params, "output_dir", "destination_dir", default=self.state.output_dir) or str(Path.home())
        dest_dir = Path(str(raw_dest)).expanduser().resolve()

        emit(
            UIStageEvent(
                operation="tp7_pull",
                stage="download",
                message=f"Downloading TP-7 recording ({selector})...",
                request_id=req_id,
            ).to_dict()
        )

        download_fn = _resolve_callable(_mtp, "download_tp7_wav", download_tp7_wav, _ORIG_DOWNLOAD_TP7_WAV)

        def _on_progress(sent: int, total: int) -> None:
            frac = min(1.0, max(0.0, sent / float(total))) if total > 0 else 0.0
            emit(
                UIProgressEvent(
                    operation="tp7_pull",
                    stage="download",
                    fraction=frac,
                    overall_fraction=frac,
                    bytes_done=int(sent),
                    bytes_total=int(total) if total > 0 else None,
                    request_id=req_id,
                ).to_dict()
            )

        kwargs: dict[str, Any] = {"destination_dir": dest_dir, "selector": selector}
        if _accepts_kwarg(download_fn, "on_progress"):
            kwargs["on_progress"] = _on_progress
        if _accepts_kwarg(download_fn, "cancel_event"):
            kwargs["cancel_event"] = self._cancel_event

        with prevent_idle_sleep("StlipSeven TP-7 download"):
            local_path, tp7_file = download_fn(**kwargs)
        self.state.wav_path = str(local_path)
        self.state.output_dir = str(dest_dir)

        emit(UIStageEvent(operation="tp7_pull", stage="done", message=f"Downloaded '{tp7_file.display_path}'", request_id=req_id).to_dict())
        return {"local_path": str(local_path), "tp7_file": tp7_file.to_dict()}

    def _handle_tp7_backup(
        self,
        params: Mapping[str, Any],
        *,
        req_id: str,
        emit: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        selector = _extract_selector(params, default="all")
        raw_dest = _param_lookup(params, "output_dir", "destination_dir", default=self.state.output_dir) or str(Path.home())
        dest_dir = Path(str(raw_dest)).expanduser().resolve()
        backup_format = _parse_backup_format(_param_lookup(params, "backup_format", "format", default="flac"))
        threshold_db = _parse_threshold_db(params.get("threshold_db", self.state.threshold_db))
        include_silent = _parse_bool(
            _param_lookup(params, "include_silent", "include_silent_tracks", default=self.state.include_silent),
            self.state.include_silent,
            "include_silent",
        )
        profile = _parse_profile(params.get("profile", self.state.profile))
        track_names = _normalize_track_names(_param_lookup(params, "track_names", default=self.state.track_names))
        preserve_subfolders = _parse_bool(params.get("preserve_subfolders"), True, "preserve_subfolders")
        force = _parse_bool(params.get("force"), False, "force")

        tracker = _StageProgressTracker("tp7_backup", req_id=req_id, emit=emit, default_stage="connect")
        emit(
            UIStageEvent(
                operation="tp7_backup",
                stage="connect",
                message=f"Backing up TP-7 recordings ({selector}, {backup_format})...",
                request_id=req_id,
            ).to_dict()
        )

        def _on_file_progress(sent: int, total: int) -> None:
            frac = min(1.0, max(0.0, sent / float(total))) if total > 0 else 0.0
            emit(
                UIProgressEvent(
                    operation="tp7_backup",
                    stage="download",
                    fraction=frac,
                    overall_fraction=tracker.last_overall,
                    bytes_done=int(sent),
                    bytes_total=int(total) if total > 0 else None,
                    request_id=req_id,
                ).to_dict()
            )

        backup_tp7_fn = _resolve_callable(
            _mtp, "backup_tp7_recordings", backup_tp7_recordings, _ORIG_BACKUP_TP7_RECORDINGS
        )
        kwargs: dict[str, Any] = {
            "destination_dir": dest_dir,
            "selector": selector,
            "backup_format": backup_format,
            "threshold_db": threshold_db,
            "include_silent": include_silent,
            "profile": profile,
            "track_names": track_names,
            "preserve_subfolders": preserve_subfolders,
            "force": force,
        }
        if _accepts_kwarg(backup_tp7_fn, "on_stage"):
            kwargs["on_stage"] = tracker.on_stage
        if _accepts_kwarg(backup_tp7_fn, "on_progress"):
            kwargs["on_progress"] = tracker.on_progress
        if _accepts_kwarg(backup_tp7_fn, "on_file_progress"):
            kwargs["on_file_progress"] = _on_file_progress
        if _accepts_kwarg(backup_tp7_fn, "cancel_event"):
            kwargs["cancel_event"] = self._cancel_event

        with prevent_idle_sleep("StlipSeven TP-7 backup"):
            results = backup_tp7_fn(**kwargs)
        tracker.ensure_complete()
        self.state.output_dir = str(dest_dir)

        total_src = sum(r.original_size_bytes for r in results)
        total_bkp = sum(r.compressed_size_bytes for r in results)
        saved = max(0, total_src - total_bkp)
        pct = (saved / total_src * 100.0) if total_src > 0 else 0.0
        backed_up_count = sum(1 for r in results if not r.skipped)
        skipped_count = sum(1 for r in results if r.skipped)

        emit(
            UIStageEvent(
                operation="tp7_backup",
                stage="done",
                message=f"TP-7 backup finished ({backed_up_count} backed up, {skipped_count} skipped)",
                request_id=req_id,
            ).to_dict()
        )
        return {
            "backups": [r.to_dict() for r in results],
            "backed_up": backed_up_count,
            "skipped": skipped_count,
            "original_size_bytes": total_src,
            "compressed_size_bytes": total_bkp,
            "saved_bytes": saved,
            "savings_percent": round(pct, 2),
        }

    def _handle_tp7_convert(
        self,
        params: Mapping[str, Any],
        *,
        req_id: str,
        emit: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        selector = _extract_selector(params, default="latest")
        opts = _extract_conversion_options(params, self.state)
        keep_downloaded_wav = _parse_bool(params.get("keep_downloaded_wav"), True, "keep_downloaded_wav")

        current_stage: StageKey = "connect"
        dl_started = False

        def _on_stage(msg: str) -> None:
            nonlocal current_stage, dl_started
            current_stage = _classify_stage(msg, default=current_stage)
            if current_stage == "download":
                dl_started = True
            emit(UIStageEvent(operation="tp7_convert", stage=current_stage, message=msg, request_id=req_id).to_dict())
            if current_stage == "download":
                emit(
                    UIProgressEvent(
                        operation="tp7_convert",
                        stage="download",
                        fraction=1.0,
                        overall_fraction=0.40,
                        request_id=req_id,
                    ).to_dict()
                )

        def _on_dl_progress(sent: int, total: int) -> None:
            nonlocal current_stage, dl_started
            if not dl_started:
                dl_started = True
                current_stage = "download"
                emit(
                    UIStageEvent(
                        operation="tp7_convert",
                        stage="download",
                        message=f"Downloading WAV from TP-7 ({selector})...",
                        request_id=req_id,
                    ).to_dict()
                )
            frac = min(1.0, max(0.0, sent / float(total))) if total > 0 else 0.0
            emit(
                UIProgressEvent(
                    operation="tp7_convert",
                    stage="download",
                    fraction=frac,
                    overall_fraction=0.40 * frac,
                    bytes_done=int(sent),
                    bytes_total=int(total) if total > 0 else None,
                    request_id=req_id,
                ).to_dict()
            )

        def _on_conv_progress(conv_frac: float) -> None:
            clamped = max(0.0, min(1.0, float(conv_frac)))
            emit(
                UIProgressEvent(
                    operation="tp7_convert",
                    stage=current_stage,
                    fraction=_stage_fraction_from_wav_overall(clamped, current_stage, opts.daw),
                    overall_fraction=0.40 + 0.60 * clamped,
                    request_id=req_id,
                ).to_dict()
            )

        create_tp7_fn = _resolve_callable(
            _core, "create_projects_from_tp7", create_projects_from_tp7, _ORIG_CREATE_PROJECTS_FROM_TP7
        )
        kwargs: dict[str, Any] = {
            "output_dir": opts.output_dir,
            "tp7_selector": selector,
            "daw": opts.daw,
            "project_name": opts.project_name,
            "threshold_db": opts.threshold_db,
            "bpm": opts.bpm,
            "key": opts.key,
            "warp_clips": opts.warp_clips,
            "align_grid": opts.align_grid,
            "tempo_track": opts.tempo_track,
            "include_silent_tracks": opts.include_silent,
            "keep_downloaded_wav": keep_downloaded_wav,
            "profile": opts.profile,
            "track_names": opts.track_names,
            "on_stage": _on_stage,
            "on_progress": _on_dl_progress,
        }
        if _accepts_kwarg(create_tp7_fn, "on_convert_progress"):
            kwargs["on_convert_progress"] = _on_conv_progress

        result, tp7_file = create_tp7_fn(**kwargs)
        payload = result.to_dict()
        payload["tp7_source_file"] = tp7_file.to_dict()
        self._record_conversion_result(result, opts, payload, source_mode="tp7")

        emit(
            UIStageEvent(
                operation="tp7_convert",
                stage="done",
                message=f"Generated project '{result.project_name}' from TP-7",
                request_id=req_id,
            ).to_dict()
        )
        return payload


__all__ = ["UIController"]
