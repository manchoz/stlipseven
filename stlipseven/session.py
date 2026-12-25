# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""Session archive discovery and plan review for independent field-recorder WAVs.

Implements the review half of the `session create <folder>` workflow (issue #2,
parent #1). A field recordist can discover recorder projects (Tascam Portacapture
X8 layouts in v1), validate their topology / formats / alignment, and review a
JSON session plan. **This module writes nothing** — archive creation on approval
(interactive or `--yes`) lives in `stlipseven/session_archive.py` (issue #3);
this module fails closed instead of silently dropping unsupported material.

X8 filename convention (v1 automatic discovery)
-----------------------------------------------
Files of one recording share a project prefix and are named::

    <prefix>_<track>.WAV        mono track,   e.g. TASCAM_0001_3.WAV
    <prefix>_<N>-<M>.WAV        stereo pair,  e.g. TASCAM_0001_3-4.WAV
    <prefix>_MIX.WAV            stereo mix,   e.g. TASCAM_0001_MIX.WAV

The project prefix is everything before the final ``_<spec>`` token, so the real
fixture ``260924_0038`` groups files such as ``260924_0038_1-2.WAV`` under the
prefix ``260924_0038``. Grouping key is (parent folder, prefix): identical
prefixes in different folders are never merged automatically.

Implementation-selectable decisions (documented per the parent spec)
-------------------------------------------------------------------
* Schema version / field names: ``SESSION_SCHEMA_VERSION`` and the ``to_dict``
  layout below.
* Source fingerprint: SHA-256 over the audio payload (``data`` chunk) plus frame
  count and file size. Doubles as the per-track integrity evidence.
* Alignment & originator are validated across **all** files in a project
  (including the excluded MIX) so contradictory material fails closed.
* Recorder-state exclusions (overdub/punch/split/dual/divided/file-increment)
  are enforced through the duplicate-track, input-envelope, alignment,
  originator, and extra-material gates below; filename-only detection of these
  states is unreliable (date-stamped prefixes are ambiguous) and is refined
  against the real fixture in the verification tickets.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .audio import WavFormatError, _read_wav_headers
from .models import sanitize_path_component

SESSION_SCHEMA_VERSION = 1
SESSION_PLAN_SCHEMA = "stlipseven.session-plan"

SUPPORTED_SAMPLE_RATES = (44100, 48000, 96000, 192000)
SUPPORTED_BIT_DEPTHS = (16, 24)
VALID_STEREO_PAIRS = ((1, 2), (3, 4), (5, 6))
MIN_TRACK_NUMBER = 1
MAX_TRACK_NUMBER = 6

_FINGERPRINT_CHUNK_BYTES = 1024 * 1024

# <prefix>_<spec>.wav where spec is MIX, a mono track number, or an N-M pair.
# The spec token never contains an underscore, so the split is unambiguous.
_X8_FILENAME_RE = re.compile(
    r"^(?P<prefix>.+)_(?P<spec>MIX|\d+(?:-\d+)?)\.wav$",
    re.IGNORECASE,
)


@dataclass
class _SpecInfo:
    """Parsed meaning of a filename ``<spec>`` token."""

    role: Literal["track", "mix"]
    track_numbers: tuple[int, ...]
    is_stereo: bool
    error: str | None = None


@dataclass
class SessionSource:
    """One discovered source WAV and its header/integrity metadata."""

    path: Path
    filename: str
    prefix: str
    role: Literal["track", "mix"]
    track_numbers: tuple[int, ...]
    is_stereo: bool
    logical_name: str
    track_id: str
    # Header fields (None when the header could not be read).
    sample_rate: int | None = None
    bit_depth: int | None = None
    sample_format: str | None = None
    num_channels: int | None = None
    num_frames: int | None = None
    file_size_bytes: int | None = None
    is_rf64: bool = False
    bwf_originator: str = ""
    bwf_time_reference: int | None = None
    fingerprint_sha256: str = ""
    errors: list[str] = field(default_factory=list)

    @property
    def layout(self) -> str:
        return "stereo" if self.is_stereo else "mono"

    def to_dict(self) -> dict[str, Any]:
        return {
            "track_id": self.track_id,
            "logical_name": self.logical_name,
            "role": self.role,
            "source_filename": self.filename,
            "source_path": str(self.path),
            "track_numbers": list(self.track_numbers),
            "layout": self.layout,
            "channels": self.num_channels,
            "sample_rate": self.sample_rate,
            "bit_depth": self.bit_depth,
            "sample_format": self.sample_format,
            "frame_count": self.num_frames,
            "file_size_bytes": self.file_size_bytes,
            "bwf_time_reference": self.bwf_time_reference,
            "bwf_originator": self.bwf_originator,
            "fingerprint_sha256": self.fingerprint_sha256,
            "errors": list(self.errors),
        }


@dataclass
class SessionProject:
    """One candidate session project (a parent folder + project prefix group)."""

    prefix: str
    folder: Path
    output_path: Path
    sources: list[SessionSource] = field(default_factory=list)  # selected (non-MIX)
    excluded_sources: list[SessionSource] = field(default_factory=list)  # MIX etc.
    errors: list[str] = field(default_factory=list)
    checks: dict[str, str] = field(default_factory=dict)

    @property
    def project_id(self) -> str:
        return self.prefix

    @property
    def is_valid(self) -> bool:
        return not self.errors and all(not s.errors for s in self.sources)

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "prefix": self.prefix,
            "folder": str(self.folder),
            "output_path": str(self.output_path),
            "valid": self.is_valid,
            "errors": list(self.errors),
            "validation": dict(self.checks),
            "selected_tracks": [s.to_dict() for s in self.sources],
            "excluded_sources": [s.to_dict() for s in self.excluded_sources],
        }


@dataclass
class SessionPlan:
    """The full reviewable plan for a `session create <folder>` invocation."""

    root_folder: Path
    output_dir: Path
    projects: list[SessionProject] = field(default_factory=list)
    unrecognized_files: list[str] = field(default_factory=list)

    @property
    def has_errors(self) -> bool:
        return any(not p.is_valid for p in self.projects)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": SESSION_PLAN_SCHEMA,
            "schema_version": SESSION_SCHEMA_VERSION,
            "root_folder": str(self.root_folder),
            "output_dir": str(self.output_dir),
            "project_count": len(self.projects),
            "projects": [p.to_dict() for p in self.projects],
            "unrecognized_files": list(self.unrecognized_files),
        }


# ---------------------------------------------------------------------------
# Filename parsing
# ---------------------------------------------------------------------------


def _parse_x8_filename(name: str) -> tuple[str, str] | None:
    """Split an X8 filename into (prefix, spec). Returns None if it does not
    match the single-pass X8 layout."""
    m = _X8_FILENAME_RE.match(name)
    if not m:
        return None
    prefix = m.group("prefix")
    spec = m.group("spec")
    spec = "MIX" if spec.upper() == "MIX" else spec
    return prefix, spec


def _parse_spec(spec: str) -> _SpecInfo:
    """Interpret a spec token (MIX, mono track N, or stereo pair N-M)."""
    if spec == "MIX":
        return _SpecInfo(role="mix", track_numbers=(), is_stereo=True)
    if "-" in spec:
        left_s, right_s = spec.split("-", 1)
        try:
            left, right = int(left_s), int(right_s)
        except ValueError:
            return _SpecInfo(
                role="track", track_numbers=(), is_stereo=True,
                error=f"invalid stereo pairing '{spec}' (expected 1-2, 3-4, or 5-6)",
            )
        if (left, right) not in VALID_STEREO_PAIRS:
            return _SpecInfo(
                role="track", track_numbers=(left, right), is_stereo=True,
                error=(
                    f"invalid stereo pairing '{spec}' "
                    f"(expected one of 1-2, 3-4, 5-6 within tracks {MIN_TRACK_NUMBER}..{MAX_TRACK_NUMBER})"
                ),
            )
        return _SpecInfo(role="track", track_numbers=(left, right), is_stereo=True)
    try:
        number = int(spec)
    except ValueError:
        return _SpecInfo(
            role="track", track_numbers=(), is_stereo=False,
            error=f"invalid track number '{spec}'",
        )
    if not (MIN_TRACK_NUMBER <= number <= MAX_TRACK_NUMBER):
        return _SpecInfo(
            role="track", track_numbers=(number,), is_stereo=False,
            error=(
                f"track number {number} out of range "
                f"(expected {MIN_TRACK_NUMBER}..{MAX_TRACK_NUMBER})"
            ),
        )
    return _SpecInfo(role="track", track_numbers=(number,), is_stereo=False)


def _logical_identity(spec: _SpecInfo) -> tuple[str, str]:
    """Return (track_id, logical_name) for a parsed spec."""
    if spec.role == "mix":
        return "mix", "MIX"
    nums = spec.track_numbers
    if spec.is_stereo and len(nums) == 2:
        return f"track-{nums[0]}-{nums[1]}", f"Track {nums[0]}-{nums[1]}"
    if nums:
        return f"track-{nums[0]}", f"Track {nums[0]}"
    return "track-unknown", "Track (unknown)"


# ---------------------------------------------------------------------------
# Source reading & fingerprinting
# ---------------------------------------------------------------------------


def _detect_rf64(path: Path) -> bool:
    try:
        with path.open("rb") as fp:
            return fp.read(4) in (b"RF64", b"BW64")
    except OSError:
        return False


def _fingerprint_audio(path: Path, data_offset: int, data_size: int) -> str:
    """SHA-256 over the audio payload (data chunk), streamed in bounded chunks."""
    digest = hashlib.sha256()
    remaining = data_size
    try:
        with path.open("rb") as fp:
            fp.seek(data_offset)
            while remaining > 0:
                chunk = fp.read(min(_FINGERPRINT_CHUNK_BYTES, remaining))
                if not chunk:
                    break
                digest.update(chunk)
                remaining -= len(chunk)
    except OSError:
        return ""
    return digest.hexdigest()


def _read_source(path: Path, prefix: str, spec: _SpecInfo) -> SessionSource:
    """Read one source WAV's header + fingerprint into a SessionSource."""
    track_id, logical_name = _logical_identity(spec)
    src = SessionSource(
        path=path,
        filename=path.name,
        prefix=prefix,
        role=spec.role,
        track_numbers=spec.track_numbers,
        is_stereo=spec.is_stereo,
        logical_name=logical_name,
        track_id=track_id,
    )
    if spec.error:
        src.errors.append(spec.error)
        return src
    src.is_rf64 = _detect_rf64(path)
    try:
        with path.open("rb") as fp:
            header = _read_wav_headers(fp)
    except WavFormatError as exc:
        src.errors.append(f"unreadable/unsupported WAV header: {exc}")
        return src
    except OSError as exc:
        src.errors.append(f"cannot read file: {exc}")
        return src

    src.sample_rate = header["sample_rate"]
    src.bit_depth = header["bit_depth"]
    src.sample_format = header["sample_format"]
    src.num_channels = header["num_channels"]
    block_align = header["block_align"] or (src.num_channels * (src.bit_depth // 8))
    data_size = header["data_size"]
    src.file_size_bytes = header["file_size"]
    src.num_frames = (data_size // block_align) if block_align > 0 else 0
    bwf = header.get("bwf")
    if bwf is not None:
        src.bwf_originator = bwf.originator
        src.bwf_time_reference = bwf.time_reference_samples
    src.fingerprint_sha256 = _fingerprint_audio(path, header["data_offset"], data_size)
    return src


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _expected_channels(src: SessionSource) -> int:
    """Channels the filename implies: mono track=1, stereo pair/MIX=2."""
    if src.role == "mix" or src.is_stereo:
        return 2
    return 1


def _validate_source_envelope(src: SessionSource) -> list[str]:
    """Per-file input-envelope and filename/channel-count checks."""
    errors: list[str] = []
    if src.errors:
        return errors  # header/spec errors already recorded on the source
    if src.is_rf64:
        errors.append(
            f"{src.filename}: RF64/BW64 (>4 GiB) input is not supported for session archives"
        )
    if src.sample_format != "pcm":
        errors.append(
            f"{src.filename}: {src.sample_format} sample format is not supported "
            "(expected integer PCM; 32-bit float is rejected in v1)"
        )
    if src.bit_depth not in SUPPORTED_BIT_DEPTHS:
        errors.append(
            f"{src.filename}: bit depth {src.bit_depth} is not supported "
            f"(expected {'/'.join(str(b) for b in SUPPORTED_BIT_DEPTHS)}-bit integer PCM)"
        )
    if src.sample_rate not in SUPPORTED_SAMPLE_RATES:
        errors.append(
            f"{src.filename}: sample rate {src.sample_rate} Hz is not supported "
            f"(expected {'/'.join(str(r) for r in SUPPORTED_SAMPLE_RATES)} Hz)"
        )
    # Filename/channel-count consistency: mono file must be 1ch, pair/MIX must be 2ch.
    expected = _expected_channels(src)
    if src.num_channels is not None and src.num_channels != expected:
        errors.append(
            f"{src.filename}: filename indicates a {src.layout} source "
            f"({expected} ch) but the file has {src.num_channels} channel(s)"
        )
    return errors


def _record(project: SessionProject, gate: str, errors: list[str]) -> None:
    """Record one validation gate's outcome on the project."""
    project.checks[gate] = "fail" if errors else "pass"
    project.errors.extend(errors)


def _validate_project(project: SessionProject) -> None:
    """Populate project.errors/checks for topology, envelope, alignment,
    originator, and recorder-state (extra material) gates."""
    sources = project.sources
    every = [*sources, *project.excluded_sources]

    # -- Topology -----------------------------------------------------------
    topology_errors: list[str] = []
    claim: dict[int, list[str]] = {}
    for src in sources:
        for num in src.track_numbers:
            claim.setdefault(num, []).append(src.filename)
    for num, files in sorted(claim.items()):
        if len(files) > 1:
            topology_errors.append(
                f"duplicate assignment of track {num} across files: {', '.join(files)}"
            )
    if not sources:
        topology_errors.append(
            "project has no non-MIX input track (MIX-only or empty projects are rejected)"
        )
    # Spec/channel errors already recorded per-source; surface them here too.
    for src in every:
        topology_errors.extend(src.errors)
    _record(project, "topology", topology_errors)

    # -- Input envelope & filename/channel-count ----------------------------
    envelope_errors: list[str] = []
    for src in every:
        envelope_errors.extend(_validate_source_envelope(src))
    _record(project, "input_envelope", envelope_errors)

    # -- Alignment (across all files incl. MIX) -----------------------------
    alignment_errors: list[str] = []
    readable = [s for s in every if s.sample_rate is not None]
    if readable:
        rates = {s.sample_rate for s in readable}
        if len(rates) > 1:
            alignment_errors.append(f"conflicting sample rates across files: {sorted(rates)}")
        formats = {(s.sample_format, s.bit_depth) for s in readable}
        if len(formats) > 1:
            alignment_errors.append(
                "conflicting sample format/bit depth across files: "
                + ", ".join(f"{f}/{b}-bit" for f, b in sorted(formats))
            )
        # A time reference of 0 means the recorder left the field unset; it does
        # not demonstrate alignment, so it fails closed like a missing reference.
        missing_tr = [s.filename for s in readable if not s.bwf_time_reference]
        if missing_tr:
            alignment_errors.append(
                "missing BWF time reference on: "
                + ", ".join(missing_tr)
                + " (automatic alignment cannot be verified; the common-start override "
                "requires manual plan review)"
            )
        present_trs = {s.bwf_time_reference for s in readable if s.bwf_time_reference}
        if len(present_trs) > 1:
            alignment_errors.append(
                f"conflicting BWF time references across files: {sorted(present_trs)} "
                "(tracks are not demonstrably sample-aligned)"
            )
        frames = {s.num_frames for s in readable}
        if len(frames) > 1:
            alignment_errors.append(
                f"unequal frame counts across files: {sorted(frames)} "
                "(no padding/trimming/offset guessing is performed)"
            )
    _record(project, "alignment", alignment_errors)

    # -- Originator ---------------------------------------------------------
    originator_errors: list[str] = []
    originators = [(s.filename, s.bwf_originator) for s in readable]
    missing = [fn for fn, org in originators if not org]
    if missing:
        originator_errors.append(
            "missing BWF originator on: "
            + ", ".join(missing)
            + " (automatic classification refused; manual plan review required)"
        )
    distinct = {org for _, org in originators if org}
    if len(distinct) > 1:
        originator_errors.append(
            f"conflicting BWF originators across files: {sorted(distinct)} "
            "(automatic X8 classification blocked; manual reclassification required)"
        )
    _record(project, "originator", originator_errors)


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def _iter_wav_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for p in sorted(root.rglob("*")):
        if p.is_file() and p.suffix.lower() == ".wav":
            files.append(p)
    return files


def discover_session_plan(root: Path, output_dir: Path) -> SessionPlan:
    """Scan *root* recursively, group X8 material by (parent folder, prefix),
    validate each project, and return a reviewable SessionPlan. Writes nothing."""
    root = root.expanduser().resolve()
    output_dir = output_dir.expanduser().resolve()
    plan = SessionPlan(root_folder=root, output_dir=output_dir)

    wav_files = _iter_wav_files(root)
    # Parse filenames into (path, prefix, spec) and collect unparsed files.
    parsed: list[tuple[Path, str, _SpecInfo]] = []
    unparsed: list[Path] = []
    for path in wav_files:
        parsed_name = _parse_x8_filename(path.name)
        if parsed_name is None:
            unparsed.append(path)
            continue
        prefix, spec_token = parsed_name
        parsed.append((path, prefix, _parse_spec(spec_token)))

    # Group parsed files by (parent folder, prefix).
    groups: dict[tuple[Path, str], list[tuple[Path, _SpecInfo]]] = {}
    for path, prefix, spec in parsed:
        key = (path.parent.resolve(), prefix)
        groups.setdefault(key, []).append((path, spec))

    # Attribute unparsed files that share a known prefix to that project as
    # extra (non-single-pass) material; the rest are globally unrecognized.
    prefixes_by_folder: dict[Path, set[str]] = {}
    for (folder, prefix) in groups:
        prefixes_by_folder.setdefault(folder, set()).add(prefix)
    extra_material: dict[tuple[Path, str], list[str]] = {}
    for path in unparsed:
        folder = path.parent.resolve()
        candidates = prefixes_by_folder.get(folder, set())
        # Longest matching prefix wins so nested prefixes attribute correctly.
        match = None
        for prefix in sorted(candidates, key=len, reverse=True):
            if path.name.lower().startswith(prefix.lower() + "_"):
                match = prefix
                break
        if match is not None:
            extra_material.setdefault((folder, match), []).append(path.name)
        else:
            plan.unrecognized_files.append(str(path))

    # Build and validate each project.
    for (folder, prefix), members in sorted(groups.items()):
        safe_name = sanitize_path_component(prefix, fallback="session")
        project = SessionProject(
            prefix=prefix,
            folder=folder,
            output_path=output_dir / f"{safe_name}.mka",
        )
        for path, spec in sorted(members, key=lambda m: m[0].name):
            src = _read_source(path, prefix, spec)
            if spec.role == "mix":
                project.excluded_sources.append(src)  # MIX excluded by default
            else:
                project.sources.append(src)
        # Extra (non-single-pass) material sharing the prefix fails closed.
        extras = extra_material.get((folder, prefix), [])
        if extras:
            project.checks["recorder_state"] = "fail"
            project.errors.append(
                "unrecognized or non-single-pass material sharing prefix "
                f"'{prefix}': {', '.join(sorted(extras))} "
                "(overdub/punch/file-increment/divided material is excluded from "
                "automatic classification; manual plan review required)"
            )
        else:
            project.checks.setdefault("recorder_state", "pass")
        _validate_project(project)
        plan.projects.append(project)

    # Resolve output-path collisions so that same-prefix projects discovered in
    # different folders never target the same archive file. This preserves the
    # "never merge identical prefixes across folder boundaries" invariant at
    # write time (creation in a later ticket relies on these intended paths).
    path_counts: dict[Path, int] = {}
    for proj in plan.projects:
        path_counts[proj.output_path] = path_counts.get(proj.output_path, 0) + 1
    for proj in plan.projects:
        if path_counts[proj.output_path] > 1:
            safe_name = sanitize_path_component(proj.prefix, fallback="session")
            folder_tag = hashlib.sha256(str(proj.folder).encode("utf-8")).hexdigest()[:8]
            proj.output_path = output_dir / f"{safe_name}_{folder_tag}.mka"

    return plan
