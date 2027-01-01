# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""Data models for StlipSeven audio analysis, MTP device files, and DAW project generation."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol


class CancellationToken(Protocol):
    """Cooperative cancellation token shared by core transfers and UI workers."""

    def is_set(self) -> bool:
        """Return whether cancellation has been requested."""
        ...


def cancellation_requested(token: CancellationToken | None) -> bool:
    """Return whether a present token has been set."""
    return token is not None and token.is_set()


DawTarget = Literal["ableton", "logic", "both"]
BackupFormat = Literal["flac", "wv", "mka"]
RepackFormat = Literal["flac", "wv", "mka", "wav"]

CHROMATIC_NOTE_NAMES: list[str] = [
    "C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"
]

ROOT_NOTE_ALIASES: dict[str, str] = {
    "C": "C", "B#": "C",
    "C#": "C#", "DB": "C#",
    "D": "D",
    "D#": "D#", "EB": "D#",
    "E": "E", "FB": "E",
    "F": "F", "E#": "F",
    "F#": "F#", "GB": "F#",
    "G": "G",
    "G#": "G#", "AB": "G#",
    "A": "A",
    "A#": "A#", "BB": "A#",
    "B": "B", "CB": "B",
}

ROOT_TO_MIDI_PITCH: dict[str, int] = {
    "C": 0, "C#": 1, "D": 2, "D#": 3, "E": 4, "F": 5,
    "F#": 6, "G": 7, "G#": 8, "A": 9, "A#": 10, "B": 11,
}

LOGIC_SIGNATURE_KEYS_MAJOR: dict[str, int] = {
    "C": 7, "G": 8, "D": 9, "A": 10, "E": 11, "B": 12, "F#": 13, "GB": 13,
    "DB": 14, "C#": 14, "AB": 3, "G#": 3, "EB": 4, "D#": 4, "BB": 5, "A#": 5, "F": 6,
}

LOGIC_SIGNATURE_KEYS_MINOR: dict[str, int] = {
    "A": 23, "E": 24, "B": 25, "F#": 26, "C#": 27, "G#": 28, "D#": 29, "EB": 17,
    "BB": 18, "A#": 18, "F": 19, "C": 20, "G": 21, "D": 22,
}


def sanitize_path_component(name: str, fallback: str = "TP7_Recording") -> str:
    """Sanitize a string into a safe single path component (no slashes, NULs, or '..' traversal)."""
    leaf = name.strip().replace("\\", "/").rstrip("/").split("/")[-1]
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", "_", leaf).strip(". ")
    if not cleaned or cleaned in (".", ".."):
        return fallback
    return cleaned


def strip_xml_control_chars(text: str) -> str:
    """Strip ASCII control characters disallowed in XML 1.0."""
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)


def sanitize_xml_text(text: str) -> str:
    """Strip XML-disallowed ASCII control characters and escape XML special characters."""
    cleaned = strip_xml_control_chars(text)
    return (
        cleaned.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def parse_key_signature(raw: str) -> tuple[str, str]:
    """Parse a musical key string like 'C#m', 'F minor', 'Ab', 'Gmaj' into (root_note, scale_mode)."""
    s = raw.strip()
    if not s:
        return "C", "major"
    low = s.lower()
    is_minor = False
    if "min" in low or (low.endswith("m") and not low.endswith("dim") and not low.endswith("bpm")):
        if "maj" not in low:
            is_minor = True

    # Extract note name (1 or 2 chars, e.g. 'C#', 'Db', 'G')
    note_part = s[:2] if len(s) >= 2 and s[1] in ("#", "b", "B") else s[:1]
    root_norm = ROOT_NOTE_ALIASES.get(note_part.upper(), "C")
    scale_mode = "minor" if is_minor else "major"
    return root_norm, scale_mode


@dataclass
class CueMarker:
    """A cue point marker extracted from a TP-7 WAV file."""

    cue_id: int
    sample_offset: int
    time_seconds: float
    label: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class BwfMetadata:
    """Broadcast Wave Format (bext) metadata extracted from a WAV file."""

    description: str = ""
    originator: str = ""
    originator_reference: str = ""
    origination_date: str = ""
    origination_time: str = ""
    time_reference_samples: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class StereoPairInfo:
    """Analysis and stem output details for one stereo pair (e.g. Ch 1-2 .. Ch 11-12)."""

    pair_index: int  # 1-based: 1..6
    left_channel: int  # 1-based: 1, 3, 5, 7, 9, 11
    right_channel: int  # 1-based: 2, 4, 6, 8, 10, 12
    name: str  # e.g. "Track 1 (Ch 1-2)"
    peak_dbfs: float  # -inf if digital zero
    rms_dbfs: float  # -inf if digital zero
    left_peak_dbfs: float
    right_peak_dbfs: float
    has_audio: bool
    is_digital_zero: bool
    stem_filename: str = ""
    stem_path: Path | None = None

    @property
    def channel_range_label(self) -> str:
        return f"{self.left_channel}/{self.right_channel}"

    def to_dict(self) -> dict[str, Any]:
        def _fmt_db(val: float) -> float | None:
            return None if val == float("-inf") else round(val, 2)

        return {
            "pair_index": self.pair_index,
            "left_channel": self.left_channel,
            "right_channel": self.right_channel,
            "name": self.name,
            "peak_dbfs": _fmt_db(self.peak_dbfs),
            "rms_dbfs": _fmt_db(self.rms_dbfs),
            "left_peak_dbfs": _fmt_db(self.left_peak_dbfs),
            "right_peak_dbfs": _fmt_db(self.right_peak_dbfs),
            "has_audio": self.has_audio,
            "is_digital_zero": self.is_digital_zero,
            "stem_filename": self.stem_filename,
            "stem_path": str(self.stem_path) if self.stem_path else None,
        }


@dataclass
class WavAnalysis:
    """Complete analysis of a TP-7 multitrack WAV file."""

    source_path: Path
    sample_rate: int
    bit_depth: int
    sample_format: Literal["pcm", "float"]
    num_channels: int
    num_frames: int
    duration_seconds: float
    file_size_bytes: int
    threshold_db: float
    stereo_pairs: list[StereoPairInfo] = field(default_factory=list)
    cue_markers: list[CueMarker] = field(default_factory=list)
    bwf: BwfMetadata | None = None
    metadata_bpm: float | None = None
    detected_bpm: float | None = None
    tempo_pair_index: int | None = None
    beat_offset_seconds: float = 0.0
    metadata_root: str | None = None
    detected_root: str | None = None
    detected_scale: str | None = None
    key_confidence: float | None = None

    @property
    def estimated_root(self) -> str:
        """Best estimated root note (e.g. 'C#')."""
        if self.detected_root:
            return self.detected_root
        if self.metadata_root:
            return self.metadata_root
        return "C"

    @property
    def estimated_scale(self) -> str:
        """Best estimated scale mode ('major' or 'minor')."""
        if self.detected_scale:
            return self.detected_scale
        return "major"

    @property
    def estimated_key(self) -> str:
        """Best estimated musical key (e.g. 'C# minor')."""
        return f"{self.estimated_root} {self.estimated_scale}"

    @property
    def estimated_bpm(self) -> float:
        """Best estimated tempo in BPM: audio-detected BPM if available, else TP-7 metadata, else 120.0."""
        if self.detected_bpm is not None and self.detected_bpm > 0:
            return round(self.detected_bpm, 2)
        if self.metadata_bpm is not None and self.metadata_bpm > 0:
            return round(self.metadata_bpm, 2)
        return 120.0

    @property
    def active_pairs(self) -> list[StereoPairInfo]:
        """Return only stereo pairs that contain audio above the threshold."""
        return [pair for pair in self.stereo_pairs if pair.has_audio]

    @property
    def silent_pairs(self) -> list[StereoPairInfo]:
        """Return stereo pairs below the audio threshold."""
        return [pair for pair in self.stereo_pairs if not pair.has_audio]

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_path": str(self.source_path),
            "sample_rate": self.sample_rate,
            "bit_depth": self.bit_depth,
            "sample_format": self.sample_format,
            "num_channels": self.num_channels,
            "num_frames": self.num_frames,
            "duration_seconds": round(self.duration_seconds, 4),
            "file_size_bytes": self.file_size_bytes,
            "threshold_db": self.threshold_db,
            "metadata_bpm": self.metadata_bpm,
            "detected_bpm": self.detected_bpm,
            "estimated_bpm": self.estimated_bpm,
            "tempo_pair_index": self.tempo_pair_index,
            "beat_offset_seconds": round(self.beat_offset_seconds, 6),
            "metadata_root": self.metadata_root,
            "detected_root": self.detected_root,
            "detected_scale": self.detected_scale,
            "key_confidence": round(self.key_confidence, 3) if self.key_confidence is not None else None,
            "estimated_key": self.estimated_key,
            "active_pair_count": len(self.active_pairs),
            "total_pair_count": len(self.stereo_pairs),
            "stereo_pairs": [p.to_dict() for p in self.stereo_pairs],
            "cue_markers": [c.to_dict() for c in self.cue_markers],
            "bwf": self.bwf.to_dict() if self.bwf else None,
        }


@dataclass
class TP7UsbDevice:
    """Information about a physically connected Teenage Engineering USB device."""

    vendor_id: int
    product_id: int
    product_name: str
    serial_number: str = ""
    manufacturer: str = "Teenage Engineering"


@dataclass
class TP7DeviceFile:
    """A WAV file entry discovered on a TP-7 over MTP."""

    file_id: int
    filename: str
    size_bytes: int
    parent_id: int = 0
    folder_path: str = ""
    modified_timestamp: int = 0

    @property
    def display_path(self) -> str:
        if self.folder_path:
            return f"{self.folder_path.rstrip('/')}/{self.filename}"
        return self.filename

    def to_dict(self) -> dict[str, Any]:
        return {
            "file_id": self.file_id,
            "filename": self.filename,
            "display_path": self.display_path,
            "size_bytes": self.size_bytes,
            "parent_id": self.parent_id,
            "folder_path": self.folder_path,
            "modified_timestamp": self.modified_timestamp,
        }


@dataclass
class ProjectConfig:
    """Configuration options for generating Ableton Live and/or Logic Pro projects."""

    source_wav: Path
    output_dir: Path
    project_name: str | None = None
    daw: DawTarget = "both"
    threshold_db: float = -70.0
    bpm: float | None = None
    key: str | None = None
    time_sig_numerator: int = 4
    time_sig_denominator: int = 4
    warp_clips: bool = False
    align_grid: bool = False
    tempo_track: int | None = None
    include_silent_tracks: bool = False
    profile: str = "default"
    track_names: dict[int, str] = field(default_factory=dict)

    @property
    def resolved_project_name(self) -> str:
        if self.project_name:
            raw = self.project_name.strip()
        elif self.source_wav.name == "manifest.json" and self.source_wav.parent.name.lower().endswith(".tp7"):
            raw = self.source_wav.parent.stem
        else:
            raw = self.source_wav.stem
        return sanitize_path_component(raw, fallback="TP7_Recording")

    def resolve_key(self, analysis: WavAnalysis) -> tuple[str, str]:
        """Resolve musical key into (root_note, scale_mode)."""
        if self.key and self.key.strip().lower() not in ("auto", "none"):
            return parse_key_signature(self.key)
        return analysis.estimated_root, analysis.estimated_scale


@dataclass
class ProjectResult:
    """Result of generating DAW project(s) from a TP-7 multitrack WAV file."""

    project_name: str
    analysis: WavAnalysis
    resolved_key: str = ""
    resolved_bpm: float = 120.0
    grid_offset_seconds: float = 0.0
    extracted_stems: list[StereoPairInfo] = field(default_factory=list)
    ableton_project_dir: Path | None = None
    ableton_als_path: Path | None = None
    logic_project_dir: Path | None = None
    logic_bundle_path: Path | None = None
    logic_fcpxml_path: Path | None = None
    logic_opentl_path: Path | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_name": self.project_name,
            "resolved_key": self.resolved_key,
            "resolved_bpm": self.resolved_bpm,
            "grid_offset_seconds": round(self.grid_offset_seconds, 6),
            "analysis": self.analysis.to_dict(),
            "extracted_stems": [s.to_dict() for s in self.extracted_stems],
            "ableton_project_dir": str(self.ableton_project_dir) if self.ableton_project_dir else None,
            "ableton_als_path": str(self.ableton_als_path) if self.ableton_als_path else None,
            "logic_project_dir": str(self.logic_project_dir) if self.logic_project_dir else None,
            "logic_bundle_path": str(self.logic_bundle_path) if self.logic_bundle_path else None,
            "logic_fcpxml_path": str(self.logic_fcpxml_path) if self.logic_fcpxml_path else None,
            "logic_opentl_path": str(self.logic_opentl_path) if self.logic_opentl_path else None,
        }


@dataclass
class BackupResult:
    """Result of compressing a TP-7 multitrack WAV recording into a lossless backup."""

    source_label: str
    backup_path: Path
    backup_format: BackupFormat
    original_size_bytes: int
    compressed_size_bytes: int
    active_pair_count: int
    total_pair_count: int
    skipped: bool = False
    tp7_file: TP7DeviceFile | None = None

    @property
    def saved_bytes(self) -> int:
        return max(0, int(self.original_size_bytes) - int(self.compressed_size_bytes))

    @property
    def savings_percent(self) -> float:
        if self.original_size_bytes <= 0:
            return 0.0
        return round((self.saved_bytes / float(self.original_size_bytes)) * 100.0, 2)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_label": self.source_label,
            "backup_path": str(self.backup_path),
            "backup_format": self.backup_format,
            "original_size_bytes": int(self.original_size_bytes),
            "compressed_size_bytes": int(self.compressed_size_bytes),
            "saved_bytes": self.saved_bytes,
            "savings_percent": self.savings_percent,
            "active_pair_count": int(self.active_pair_count),
            "total_pair_count": int(self.total_pair_count),
            "skipped": bool(self.skipped),
            "tp7_file": self.tp7_file.to_dict() if self.tp7_file is not None else None,
        }


@dataclass
class RestoreResult:
    """Result of restoring a lossless TP-7 backup back into a multitrack WAV file."""

    backup_path: Path
    restored_wav_path: Path
    backup_format: BackupFormat
    num_channels: int
    sample_rate: int
    bit_depth: int
    num_frames: int
    file_size_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "backup_path": str(self.backup_path),
            "restored_wav_path": str(self.restored_wav_path),
            "backup_format": self.backup_format,
            "num_channels": int(self.num_channels),
            "sample_rate": int(self.sample_rate),
            "bit_depth": int(self.bit_depth),
            "num_frames": int(self.num_frames),
            "file_size_bytes": int(self.file_size_bytes),
        }


@dataclass
class ExtractResult:
    """Result of extracting active stereo stems and a roughcut JSON sidecar."""

    project_name: str
    source_path: Path
    output_dir: Path
    sidecar_path: Path
    analysis: WavAnalysis
    resolved_bpm: float = 120.0
    resolved_key: str = ""
    extracted_stems: list[StereoPairInfo] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_name": self.project_name,
            "source_path": str(self.source_path),
            "output_dir": str(self.output_dir),
            "sidecar_path": str(self.sidecar_path),
            "resolved_bpm": self.resolved_bpm,
            "resolved_key": self.resolved_key,
            "analysis": self.analysis.to_dict(),
            "extracted_stems": [s.to_dict() for s in self.extracted_stems],
        }


@dataclass
class LibraryItem:
    """Lightweight metadata row for a local recording or archive in the Library browser."""

    path: Path
    format: RepackFormat
    size_bytes: int
    duration_seconds: float | None = None
    active_pairs: int | None = None
    total_pairs: int | None = None
    bpm: float | None = None
    key: str | None = None
    mtime: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "name": self.path.name,
            "format": self.format,
            "size_bytes": int(self.size_bytes),
            "duration_seconds": (
                round(float(self.duration_seconds), 4) if self.duration_seconds is not None else None
            ),
            "active_pairs": int(self.active_pairs) if self.active_pairs is not None else None,
            "total_pairs": int(self.total_pairs) if self.total_pairs is not None else None,
            "bpm": round(float(self.bpm), 2) if self.bpm is not None else None,
            "key": self.key,
            "mtime": float(self.mtime),
        }


@dataclass
class RepackResult:
    """Result of repacking a TP-7 backup or WAV recording into another lossless format."""

    source_path: Path
    source_format: RepackFormat
    target_path: Path
    target_format: RepackFormat
    source_size_bytes: int
    target_size_bytes: int
    fast_path: bool
    skipped: bool
    deleted_source: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_path": str(self.source_path),
            "source_format": self.source_format,
            "target_path": str(self.target_path),
            "target_format": self.target_format,
            "source_size_bytes": int(self.source_size_bytes),
            "target_size_bytes": int(self.target_size_bytes),
            "fast_path": bool(self.fast_path),
            "skipped": bool(self.skipped),
            "deleted_source": bool(self.deleted_source),
        }
