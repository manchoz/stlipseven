# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""Typed, zero-dependency UI contract for StlipSeven frontend/backend communication."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast, get_args

from ..models import DawTarget

ThemeMode = Literal["white", "black"]
LayoutMode = Literal["console", "compact"]
SourceMode = Literal["library", "tp7"]
OperationType = Literal[
    "scan_library",
    "extract_stems",
    "batch_repack",
    "batch_extract",
    "inspect_wav",
    "reapply_analysis",
    "convert_wav",
    "backup_wav",
    "restore_backup",
    "repack_backup",
    "tp7_status",
    "tp7_list",
    "tp7_inspect",
    "tp7_pull",
    "tp7_backup",
    "tp7_convert",
]
StageKey = Literal[
    "idle",
    "connect",
    "download",
    "analyze",
    "extract",
    "backup",
    "ableton",
    "logic",
    "done",
]

THEME_MODES: tuple[str, ...] = get_args(ThemeMode)
LAYOUT_MODES: tuple[str, ...] = get_args(LayoutMode)
SOURCE_MODES: tuple[str, ...] = get_args(SourceMode)
OPERATIONS: tuple[str, ...] = get_args(OperationType)
STAGE_KEYS: tuple[str, ...] = get_args(StageKey)
DAW_TARGETS: tuple[str, ...] = get_args(DawTarget)


def _require_mapping(data: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(data, Mapping):
        raise ValueError(f"{label} must be a mapping, got {type(data).__name__}.")
    return data


def _require_choice(value: Any, allowed: tuple[str, ...], field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string, got {type(value).__name__}.")
    cleaned = value.strip()
    if cleaned not in allowed:
        raise ValueError(
            f"Invalid {field_name}: {value!r}. Expected one of: {', '.join(allowed)}."
        )
    return cleaned


def _coerce_str(value: Any, field_name: str, *, allow_empty: bool = True) -> str:
    if value is None:
        if allow_empty:
            return ""
        raise ValueError(f"Missing required field: {field_name}.")
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string, got {type(value).__name__}.")
    if not allow_empty and not value:
        raise ValueError(f"Field '{field_name}' cannot be empty.")
    return value


def _coerce_optional_str(value: Any, field_name: str) -> str | None:
    if value is None:
        return None
    if isinstance(value, Path):
        return str(value)
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string or None, got {type(value).__name__}.")
    return value


def _coerce_finite_float(value: Any, field_name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be a float, got bool.")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a finite float, got {value!r}.") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"{field_name} must be finite, got {value!r}.")
    return parsed


def _coerce_optional_float(value: Any, field_name: str) -> float | None:
    if value is None:
        return None
    return _coerce_finite_float(value, field_name)


def _coerce_optional_int(value: Any, field_name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be an integer, got bool.")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be an integer, got {value!r}.") from exc


def _coerce_bool(value: Any, field_name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    raise ValueError(f"{field_name} must be a boolean, got {value!r}.")


def _coerce_optional_dict(value: Any, field_name: str) -> dict[str, Any] | None:
    if value is None:
        return None
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        value = to_dict()
    if not isinstance(value, Mapping):
        raise ValueError(f"{field_name} must be a mapping or None, got {type(value).__name__}.")
    return dict(value)


def _coerce_track_names(value: Any) -> dict[int, str]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError(f"track_names must be a mapping, got {type(value).__name__}.")
    out: dict[int, str] = {}
    for raw_k, raw_v in value.items():
        if isinstance(raw_k, bool):
            raise ValueError("track_names keys must be integers.")
        try:
            idx = int(raw_k)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid track_names key {raw_k!r}: expected int.") from exc
        out[idx] = str(raw_v)
    return out


@dataclass
class UICommand:
    """Command sent from UI frontend to UIController."""

    operation: OperationType
    params: dict[str, Any] = field(default_factory=dict)
    request_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation": self.operation,
            "params": dict(self.params),
            "request_id": self.request_id,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict())

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> UICommand:
        mapping = _require_mapping(data, "UICommand")
        operation = cast(OperationType, _require_choice(mapping.get("operation"), OPERATIONS, "operation"))
        raw_params = mapping.get("params")
        if raw_params is None:
            params: dict[str, Any] = {}
        elif isinstance(raw_params, Mapping):
            params = dict(raw_params)
        else:
            raise ValueError(f"params must be a mapping, got {type(raw_params).__name__}.")
        request_id = _coerce_str(mapping.get("request_id", ""), "request_id")
        return cls(operation=operation, params=params, request_id=request_id)


@dataclass
class UIStageEvent:
    """Stage lifecycle notification emitted while executing an operation."""

    operation: OperationType
    stage: StageKey
    message: str
    request_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "event": "stage",
            "operation": self.operation,
            "stage": self.stage,
            "message": self.message,
            "request_id": self.request_id,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict())

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> UIStageEvent:
        mapping = _require_mapping(data, "UIStageEvent")
        ev_type = mapping.get("event")
        if ev_type is not None and ev_type != "stage":
            raise ValueError(f"Invalid event type for UIStageEvent: {ev_type!r}.")
        operation = cast(OperationType, _require_choice(mapping.get("operation"), OPERATIONS, "operation"))
        stage = cast(StageKey, _require_choice(mapping.get("stage"), STAGE_KEYS, "stage"))
        if "message" not in mapping or mapping["message"] is None:
            raise ValueError("Missing required field: message.")
        message = _coerce_str(mapping["message"], "message")
        request_id = _coerce_str(mapping.get("request_id", ""), "request_id")
        return cls(operation=operation, stage=stage, message=message, request_id=request_id)


@dataclass
class UIProgressEvent:
    """Progress update emitted during download, analysis, extraction, or project generation."""

    operation: OperationType
    stage: StageKey
    fraction: float
    overall_fraction: float
    bytes_done: int | None = None
    bytes_total: int | None = None
    request_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "event": "progress",
            "operation": self.operation,
            "stage": self.stage,
            "fraction": float(self.fraction),
            "overall_fraction": float(self.overall_fraction),
            "bytes_done": self.bytes_done,
            "bytes_total": self.bytes_total,
            "request_id": self.request_id,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict())

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> UIProgressEvent:
        mapping = _require_mapping(data, "UIProgressEvent")
        ev_type = mapping.get("event")
        if ev_type is not None and ev_type != "progress":
            raise ValueError(f"Invalid event type for UIProgressEvent: {ev_type!r}.")
        operation = cast(OperationType, _require_choice(mapping.get("operation"), OPERATIONS, "operation"))
        stage = cast(StageKey, _require_choice(mapping.get("stage"), STAGE_KEYS, "stage"))
        if "fraction" not in mapping:
            raise ValueError("Missing required field: fraction.")
        if "overall_fraction" not in mapping:
            raise ValueError("Missing required field: overall_fraction.")
        fraction = _coerce_finite_float(mapping["fraction"], "fraction")
        overall_fraction = _coerce_finite_float(mapping["overall_fraction"], "overall_fraction")
        bytes_done = _coerce_optional_int(mapping.get("bytes_done"), "bytes_done")
        bytes_total = _coerce_optional_int(mapping.get("bytes_total"), "bytes_total")
        request_id = _coerce_str(mapping.get("request_id", ""), "request_id")
        return cls(
            operation=operation,
            stage=stage,
            fraction=fraction,
            overall_fraction=overall_fraction,
            bytes_done=bytes_done,
            bytes_total=bytes_total,
            request_id=request_id,
        )


@dataclass
class UIResultEvent:
    """Terminal success event emitted when an operation completes."""

    operation: OperationType
    data: dict[str, Any]
    request_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "event": "result",
            "operation": self.operation,
            "data": dict(self.data),
            "request_id": self.request_id,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict())

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> UIResultEvent:
        mapping = _require_mapping(data, "UIResultEvent")
        ev_type = mapping.get("event")
        if ev_type is not None and ev_type != "result":
            raise ValueError(f"Invalid event type for UIResultEvent: {ev_type!r}.")
        operation = cast(OperationType, _require_choice(mapping.get("operation"), OPERATIONS, "operation"))
        raw_payload = mapping.get("data")
        if raw_payload is None:
            payload: dict[str, Any] = {}
        elif isinstance(raw_payload, Mapping):
            payload = dict(raw_payload)
        else:
            raise ValueError(f"data must be a mapping, got {type(raw_payload).__name__}.")
        request_id = _coerce_str(mapping.get("request_id", ""), "request_id")
        return cls(operation=operation, data=payload, request_id=request_id)


@dataclass
class UIErrorEvent:
    """Terminal failure event emitted when an operation fails."""

    operation: OperationType
    code: str
    message: str
    request_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "event": "error",
            "operation": self.operation,
            "code": self.code,
            "message": self.message,
            "request_id": self.request_id,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict())

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> UIErrorEvent:
        mapping = _require_mapping(data, "UIErrorEvent")
        ev_type = mapping.get("event")
        if ev_type is not None and ev_type != "error":
            raise ValueError(f"Invalid event type for UIErrorEvent: {ev_type!r}.")
        raw_op = mapping.get("operation")
        if not isinstance(raw_op, str) or not raw_op.strip():
            raise ValueError("Missing required field: operation.")
        operation = cast(OperationType, raw_op.strip())
        code = _coerce_str(mapping.get("code"), "code", allow_empty=False)
        if "message" not in mapping or mapping["message"] is None:
            raise ValueError("Missing required field: message.")
        message = _coerce_str(mapping["message"], "message")
        request_id = _coerce_str(mapping.get("request_id", ""), "request_id")
        return cls(operation=operation, code=code, message=message, request_id=request_id)


@dataclass
class UIStateSnapshot:
    """Serializable snapshot of the StlipSeven UI configuration and latest results."""

    source_mode: SourceMode = "library"
    theme_mode: ThemeMode = "white"
    layout_mode: LayoutMode = "console"
    library_dir: str = field(default_factory=lambda: str(Path.home()))
    stems_output_dir: str = field(default_factory=lambda: str(Path.home()))
    library_items: list[dict[str, Any]] = field(default_factory=list)
    wav_path: str | None = None
    threshold_db: float = -70.0
    profile: str = "default"
    tempo_track: int | None = None
    track_names: dict[int, str] = field(default_factory=dict)
    bpm_override: float | None = None
    key_override: str | None = None
    daw: DawTarget = "both"
    align_grid: bool = True
    warp_clips: bool = False
    include_silent: bool = False
    open_after: bool = False
    output_dir: str = field(default_factory=lambda: str(Path.home()))
    project_name: str | None = None
    analysis: dict[str, Any] | None = None
    last_result: dict[str, Any] | None = None
    tp7_status: dict[str, Any] | None = None
    tp7_files: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_mode": self.source_mode,
            "theme_mode": self.theme_mode,
            "layout_mode": self.layout_mode,
            "library_dir": str(self.library_dir),
            "stems_output_dir": str(self.stems_output_dir),
            "library_items": [dict(item) for item in self.library_items],
            "wav_path": str(self.wav_path) if self.wav_path is not None else None,
            "threshold_db": float(self.threshold_db),
            "profile": self.profile,
            "tempo_track": self.tempo_track,
            "track_names": {int(k): str(v) for k, v in self.track_names.items()},
            "bpm_override": float(self.bpm_override) if self.bpm_override is not None else None,
            "key_override": self.key_override,
            "daw": self.daw,
            "align_grid": bool(self.align_grid),
            "warp_clips": bool(self.warp_clips),
            "include_silent": bool(self.include_silent),
            "open_after": bool(self.open_after),
            "output_dir": str(self.output_dir),
            "project_name": self.project_name,
            "analysis": dict(self.analysis) if self.analysis is not None else None,
            "last_result": dict(self.last_result) if self.last_result is not None else None,
            "tp7_status": dict(self.tp7_status) if self.tp7_status is not None else None,
            "tp7_files": [dict(item) for item in self.tp7_files],
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict())

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> UIStateSnapshot:
        mapping = _require_mapping(data, "UIStateSnapshot")
        raw_source_mode = mapping.get("source_mode", "library")
        if isinstance(raw_source_mode, str) and raw_source_mode.strip().lower() in ("local", "backup"):
            raw_source_mode = "library"
        source_mode = cast(
            SourceMode,
            _require_choice(raw_source_mode, SOURCE_MODES, "source_mode"),
        )
        theme_mode = cast(
            ThemeMode,
            _require_choice(mapping.get("theme_mode", "white"), THEME_MODES, "theme_mode"),
        )
        layout_mode = cast(
            LayoutMode,
            _require_choice(mapping.get("layout_mode", "console"), LAYOUT_MODES, "layout_mode"),
        )
        daw = cast(
            DawTarget,
            _require_choice(mapping.get("daw", "both"), DAW_TARGETS, "daw"),
        )
        raw_files = mapping.get("tp7_files")
        tp7_files: list[dict[str, Any]] = []
        if raw_files is not None:
            if isinstance(raw_files, (str, bytes, Mapping)) or not isinstance(raw_files, Sequence):
                raise ValueError("tp7_files must be a sequence of mappings.")
            for idx, item in enumerate(raw_files):
                coerced = _coerce_optional_dict(item, f"tp7_files[{idx}]")
                if coerced is not None:
                    tp7_files.append(coerced)

        raw_lib_items = mapping.get("library_items")
        library_items: list[dict[str, Any]] = []
        if raw_lib_items is not None:
            if isinstance(raw_lib_items, (str, bytes, Mapping)) or not isinstance(raw_lib_items, Sequence):
                raise ValueError("library_items must be a sequence of mappings.")
            for idx, item in enumerate(raw_lib_items):
                coerced = _coerce_optional_dict(item, f"library_items[{idx}]")
                if coerced is not None:
                    library_items.append(coerced)

        raw_out_dir = mapping.get("output_dir", None)
        if isinstance(raw_out_dir, Path):
            output_dir = str(raw_out_dir)
        else:
            output_dir = _coerce_str(raw_out_dir, "output_dir") or str(Path.home())

        raw_lib_dir = mapping.get("library_dir", None)
        library_dir = str(raw_lib_dir) if isinstance(raw_lib_dir, Path) else (_coerce_str(raw_lib_dir, "library_dir") or str(Path.home()))

        raw_stems_dir = mapping.get("stems_output_dir", None)
        stems_output_dir = str(raw_stems_dir) if isinstance(raw_stems_dir, Path) else (_coerce_str(raw_stems_dir, "stems_output_dir") or str(Path.home()))

        return cls(
            source_mode=source_mode,
            theme_mode=theme_mode,
            layout_mode=layout_mode,
            library_dir=library_dir,
            stems_output_dir=stems_output_dir,
            library_items=library_items,
            wav_path=_coerce_optional_str(mapping.get("wav_path"), "wav_path"),
            threshold_db=_coerce_finite_float(mapping.get("threshold_db", -70.0), "threshold_db"),
            profile=_coerce_str(mapping.get("profile", "default"), "profile") or "default",
            tempo_track=_coerce_optional_int(mapping.get("tempo_track"), "tempo_track"),
            track_names=_coerce_track_names(mapping.get("track_names")),
            bpm_override=_coerce_optional_float(mapping.get("bpm_override"), "bpm_override"),
            key_override=_coerce_optional_str(mapping.get("key_override"), "key_override"),
            daw=daw,
            align_grid=_coerce_bool(mapping.get("align_grid", True), "align_grid"),
            warp_clips=_coerce_bool(mapping.get("warp_clips", False), "warp_clips"),
            include_silent=_coerce_bool(mapping.get("include_silent", False), "include_silent"),
            open_after=_coerce_bool(mapping.get("open_after", False), "open_after"),
            output_dir=output_dir,
            project_name=_coerce_optional_str(mapping.get("project_name"), "project_name"),
            analysis=_coerce_optional_dict(mapping.get("analysis"), "analysis"),
            last_result=_coerce_optional_dict(mapping.get("last_result"), "last_result"),
            tp7_status=_coerce_optional_dict(mapping.get("tp7_status"), "tp7_status"),
            tp7_files=tp7_files,
        )


__all__ = [
    "DAW_TARGETS",
    "LAYOUT_MODES",
    "OPERATIONS",
    "SOURCE_MODES",
    "STAGE_KEYS",
    "THEME_MODES",
    "LayoutMode",
    "OperationType",
    "SourceMode",
    "StageKey",
    "ThemeMode",
    "UICommand",
    "UIErrorEvent",
    "UIProgressEvent",
    "UIResultEvent",
    "UIStageEvent",
    "UIStateSnapshot",
]
