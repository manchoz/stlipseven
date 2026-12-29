# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""Session archive discovery and plan review for independent field-recorder WAVs.

Implements the review half of the `session create <folder>` workflow (issue #2,
parent #1). A field recordist can discover session projects (Tascam Portacapture
X8 prefix layouts, or any X8-free folder of WAVs under the generic folder
convention), validate their topology / formats / alignment, and review a
JSON session plan. **This module writes nothing** — archive creation on approval
(interactive or `--yes`) lives in `stlipseven/session_archive.py` (issue #3);
this module fails closed instead of silently dropping unsupported material.
Issue #6 adds `revalidate_session_plan`: an edited plan (via `session create
--edit`) is re-parsed and every gate is re-derived from fresh source reads plus
the edited choices, so stale fingerprints, dropped material, output collisions,
or unsafe overrides fail closed before any archive write.

X8 filename convention (automatic discovery)
-------------------------------------------
Files of one recording share a project prefix and are named::

    <prefix>_<track>.WAV        mono track,   e.g. TASCAM_0001_3.WAV
    <prefix>_<N>-<M>.WAV        stereo pair,  e.g. TASCAM_0001_3-4.WAV
    <prefix>_MIX.WAV            stereo mix,   e.g. TASCAM_0001_MIX.WAV

The project prefix is everything before the final ``_<spec>`` token, so the real
fixture ``260924_0038`` groups files such as ``260924_0038_1-2.WAV`` under the
prefix ``260924_0038``. Grouping key is (parent folder, prefix): identical
prefixes in different folders are never merged automatically.

Generic folder convention (any WAV filename)
--------------------------------------------
X8-free folders ingest EVERY WAV as ONE folder-level project whose prefix is
the folder name — DAW stem exports, plain names, anything::

    01_Kick.wav                 claims track number 1, named "Kick"
    150_Room.wav                claims track number 150 (any positive integer)
    Overheads.wav               numberless: appended after the highest claim

The convention is detected **per parent folder**: when any WAV in the folder
matches the X8 layout the folder is X8-mode (other files there stay
unrecognized); otherwise every WAV ingests. A leading ``<number>_`` token
claims that track number (any positive integer, no cap; signed tokens like
``-1_Kick.wav`` and empty name parts like ``05_.wav`` fail closed with an
error); numberless files append after the highest claimed number in sorted
filename order. One file = one logical track with exactly one track number;
the filename implies no channel count, so the mono/stereo layout derives from
the file's actual header and the descriptive name labels the logical track
(``Track <N> (<Name>)``).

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

SESSION_SCHEMA_VERSION = 3
SESSION_PLAN_SCHEMA = "stlipseven.session-plan"


class SessionPlanError(ValueError):
    """Actionable failure while parsing or revalidating an edited session plan."""

SUPPORTED_SAMPLE_RATES = (44100, 48000, 96000, 192000)
SUPPORTED_BIT_DEPTHS = (16, 24)
VALID_STEREO_PAIRS = ((1, 2), (3, 4), (5, 6))
MIN_TRACK_NUMBER = 1
MAX_TRACK_NUMBER = 6
# Generic folder convention (folders with no X8 material): one folder = one
# project ingesting every WAV. A leading <number>_ filename token claims that
# track number — any positive integer, no upper cap; numberless files append
# after the highest claimed number in sorted filename order.

_FINGERPRINT_CHUNK_BYTES = 1024 * 1024

# X8: <prefix>_<spec>.wav where spec is MIX, a mono track number, or an N-M pair.
# The spec token never contains an underscore, so the split is unambiguous.
_X8_FILENAME_RE = re.compile(
    r"^(?P<prefix>.+)_(?P<spec>MIX|\d+(?:-\d+)?)\.wav$",
    re.IGNORECASE,
)

# Generic folder convention: a leading <number>_ token claims that track
# number (any digit count). The number token never contains an underscore and
# the name part may, so the split is unambiguous. The name part allows empty
# so empty claims (`05_.wav`) match and fail closed instead of ingesting as
# numberless. Files without any leading number token ingest as numberless —
# see _attribute_wav_files.
_NUMBERED_FILENAME_RE = re.compile(
    r"^(?P<number>\d+)_(?P<name>.*)\.wav$",
    re.IGNORECASE,
)

# Attempted number claims with a sign (`-1_Kick.wav`, `+5_Kick.wav`) — these
# would otherwise silently ingest as numberless; they fail closed instead
# (owner decision from code-review finding C-1).
_SIGNED_NUMBERED_FILENAME_RE = re.compile(
    r"^(?P<token>[+-]\d+)_(?P<name>.*)\.wav$",
    re.IGNORECASE,
)


# Naming conventions discovery detects per parent folder.
Convention = Literal["x8", "numbered"]
CONVENTIONS: tuple[Convention, ...] = ("x8", "numbered")


@dataclass
class _SpecInfo:
    """Parsed meaning of a filename spec token (X8) or generic-folder name.

    For the generic folder convention, ``track_name`` carries the descriptive
    name (humanized filename stem) and ``layout_from_header`` marks that the
    filename implies no channel count, so the logical layout derives from the
    file's header in ``_read_source``.
    """

    role: Literal["track", "mix"]
    track_numbers: tuple[int, ...]
    is_stereo: bool
    error: str | None = None
    track_name: str = ""
    layout_from_header: bool = False


@dataclass
class _DiscoveredGroup:
    """One (parent folder, prefix) group of WAVs under a naming convention."""

    convention: Convention
    members: list[tuple[Path, _SpecInfo]] = field(default_factory=list)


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
    """One candidate session project (a parent folder + project prefix group).

    ``convention`` is the naming layout discovery detected for the project's
    folder: ``"x8"`` (prefix-grouped recorder files) or ``"numbered"`` (the
    generic folder convention: one folder-level project ingesting every WAV —
    leading-number files keep their track number, numberless files append in
    sorted order). It gates which track-number/layout rules edited-plan
    revalidation applies.
    """

    prefix: str
    folder: Path
    output_path: Path
    convention: Convention = "x8"
    sources: list[SessionSource] = field(default_factory=list)  # selected (non-MIX)
    excluded_sources: list[SessionSource] = field(default_factory=list)  # MIX etc.
    errors: list[str] = field(default_factory=list)
    checks: dict[str, str] = field(default_factory=dict)
    # Reviewed-plan overrides (issue #6): set only through explicit plan edits.
    common_start_override: bool = False
    originator_classification: str = ""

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
            "convention": self.convention,
            "folder": str(self.folder),
            "output_path": str(self.output_path),
            "valid": self.is_valid,
            "errors": list(self.errors),
            "validation": dict(self.checks),
            "common_start_override": self.common_start_override,
            "originator_classification": self.originator_classification,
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
    errors: list[str] = field(default_factory=list)  # plan-level (issue #6)

    @property
    def has_errors(self) -> bool:
        return bool(self.errors) or any(not p.is_valid for p in self.projects)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": SESSION_PLAN_SCHEMA,
            "schema_version": SESSION_SCHEMA_VERSION,
            "root_folder": str(self.root_folder),
            "output_dir": str(self.output_dir),
            "project_count": len(self.projects),
            "projects": [p.to_dict() for p in self.projects],
            "unrecognized_files": list(self.unrecognized_files),
            "errors": list(self.errors),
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


def _humanize_name(raw: str) -> str:
    """Humanize a filename name part for logical-track display."""
    return raw.replace("_", " ").strip()


def _parse_numbered_filename(name: str) -> _SpecInfo | None:
    """Classify a generic-convention filename into a _SpecInfo.

    Returns None for numberless files (no leading number token — these ingest
    with an appended number, see _attribute_wav_files). Returns an error
    _SpecInfo for attempted-but-invalid number claims, which fail closed
    instead of silently ingesting as numberless: signed tokens
    (``-1_Kick.wav``, ``+5_Kick.wav``) and empty name parts (``05_.wav``,
    ``05___.wav``). Valid claims delegate to _parse_numbered_spec; the name
    part is humanized (underscores become spaces) for logical-track display.
    """
    m = _NUMBERED_FILENAME_RE.match(name)
    if m:
        number = int(m.group("number"))
        track_name = _humanize_name(m.group("name"))
        if not track_name:
            return _SpecInfo(
                role="track", track_numbers=(number,), is_stereo=False,
                error=(
                    f"track number {number} has an empty name "
                    "(expected <number>_<Name>.wav, e.g. 05_Kick.wav)"
                ),
                track_name=m.group("name"),
                layout_from_header=True,
            )
        return _parse_numbered_spec(number, track_name)
    sm = _SIGNED_NUMBERED_FILENAME_RE.match(name)
    if sm:
        token = sm.group("token")
        track_name = _humanize_name(sm.group("name")) or sm.group("name")
        return _SpecInfo(
            role="track", track_numbers=(int(token),), is_stereo=False,
            error=(
                f"signed track number '{token}' is not supported "
                "(track numbers are unsigned positive integers, e.g. 05_Kick.wav)"
            ),
            track_name=track_name,
            layout_from_header=True,
        )
    return None


def _parse_numbered_spec(number: int, track_name: str) -> _SpecInfo:
    """Interpret a generic-convention filename: one file = one logical track.

    The layout placeholder stays mono with ``layout_from_header`` set:
    ``_read_source`` derives the real mono/stereo layout from the file's
    header. Track numbers are any positive integer (no upper cap);
    non-positive numbers fail closed.
    """
    if number < MIN_TRACK_NUMBER:
        return _SpecInfo(
            role="track", track_numbers=(number,), is_stereo=False,
            error=(
                f"track number {number} is not a positive integer "
                f"(expected >= {MIN_TRACK_NUMBER})"
            ),
            track_name=track_name,
            layout_from_header=True,
        )
    return _SpecInfo(
        role="track", track_numbers=(number,), is_stereo=False, track_name=track_name,
        layout_from_header=True,
    )


def _logical_identity(spec: _SpecInfo) -> tuple[str, str]:
    """Return (track_id, logical_name) for a parsed spec."""
    if spec.role == "mix":
        return "mix", "MIX"
    nums = spec.track_numbers
    if spec.layout_from_header and nums:
        # Generic convention: one number per file, descriptive name labels it.
        return f"track-{nums[0]}", f"Track {nums[0]} ({spec.track_name})"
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


@dataclass
class _PhysicalRead:
    """Fresh on-disk physical facts about one source WAV (no logical mapping)."""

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


def _read_source_physical(path: Path) -> _PhysicalRead:
    """Read one WAV's header + audio-payload fingerprint fresh from disk."""
    phys = _PhysicalRead()
    phys.is_rf64 = _detect_rf64(path)
    try:
        with path.open("rb") as fp:
            header = _read_wav_headers(fp)
    except WavFormatError as exc:
        phys.errors.append(f"unreadable/unsupported WAV header: {exc}")
        return phys
    except OSError as exc:
        phys.errors.append(f"cannot read file: {exc}")
        return phys

    phys.sample_rate = header["sample_rate"]
    phys.bit_depth = header["bit_depth"]
    phys.sample_format = header["sample_format"]
    phys.num_channels = header["num_channels"]
    block_align = header["block_align"] or (phys.num_channels * (phys.bit_depth // 8))
    data_size = header["data_size"]
    phys.file_size_bytes = header["file_size"]
    phys.num_frames = (data_size // block_align) if block_align > 0 else 0
    bwf = header.get("bwf")
    if bwf is not None:
        phys.bwf_originator = bwf.originator
        phys.bwf_time_reference = bwf.time_reference_samples
    phys.fingerprint_sha256 = _fingerprint_audio(path, header["data_offset"], data_size)
    return phys


def _apply_physical(src: SessionSource, phys: _PhysicalRead) -> None:
    """Copy fresh on-disk physical facts (header + fingerprint) into a source."""
    src.is_rf64 = phys.is_rf64
    src.sample_rate = phys.sample_rate
    src.bit_depth = phys.bit_depth
    src.sample_format = phys.sample_format
    src.num_channels = phys.num_channels
    src.num_frames = phys.num_frames
    src.file_size_bytes = phys.file_size_bytes
    src.bwf_originator = phys.bwf_originator
    src.bwf_time_reference = phys.bwf_time_reference
    src.fingerprint_sha256 = phys.fingerprint_sha256
    src.errors.extend(phys.errors)


def _read_source(path: Path, prefix: str, spec: _SpecInfo) -> SessionSource:
    """Read one source WAV's header + fingerprint into a SessionSource.

    X8 specs carry the filename-implied layout; generic-convention specs
    (``layout_from_header``) derive mono/stereo from the file's actual header
    and reject channel counts beyond stereo, with the descriptive name
    labeling the logical track. One file = one logical track with exactly one
    track number in the generic convention.
    """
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
    phys = _read_source_physical(path)
    _apply_physical(src, phys)
    if phys.errors or not spec.layout_from_header:
        return src
    channels = phys.num_channels
    if channels == 2:
        src.is_stereo = True
    elif channels is not None and channels != 1:
        src.errors.append(
            f"{path.name}: {channels} channel(s) is not supported "
            "(session archives support mono (1 ch) or stereo (2 ch) logical tracks)"
        )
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
    # Layout/channel-count consistency: the claimed logical layout (X8 filename
    # spec, or the numbered convention's header-derived/plan-claimed layout)
    # must match the file's actual channel count.
    expected = _expected_channels(src)
    if src.num_channels is not None and src.num_channels != expected:
        errors.append(
            f"{src.filename}: logical layout '{src.layout}' implies "
            f"{expected} ch but the file has {src.num_channels} channel(s)"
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
    if not any(s.role == "track" for s in sources):
        topology_errors.append(
            "project has no non-MIX input track (MIX-only or empty projects are rejected)"
        )
    # Logical track_ids must be unique across selected tracks (the session
    # manifest keys tracks by track_id); discovery derives them uniquely, but
    # reviewed-plan edits can collide them.
    seen_track_ids: dict[str, str] = {}
    for src in sources:
        if src.track_id in seen_track_ids:
            topology_errors.append(
                f"duplicate logical track_id '{src.track_id}' across selected tracks: "
                f"{seen_track_ids[src.track_id]}, {src.filename}"
            )
        else:
            seen_track_ids[src.track_id] = src.filename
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
        # Reviewed-plan rule (issue #6, kept explicit per review decision): under
        # the common-start override, unset (0/None) references are excused and a
        # mix of unset + present references is approvable — but present
        # references must still agree with each other (conflicts never excused).
        missing_tr = [s.filename for s in readable if not s.bwf_time_reference]
        if missing_tr and not project.common_start_override:
            alignment_errors.append(
                "missing BWF time reference on: "
                + ", ".join(missing_tr)
                + " (automatic alignment cannot be verified; re-run 'session create --edit' "
                "to review the plan and set the explicit common-start override)"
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
    # A non-empty originator_classification is the reviewer's explicit manual
    # reclassification (issue #6): it resolves missing/conflicting originators.
    originator_errors: list[str] = []
    originators = [(s.filename, s.bwf_originator) for s in readable]
    if not project.originator_classification:
        missing = [fn for fn, org in originators if not org]
        if missing:
            originator_errors.append(
                "missing BWF originator on: "
                + ", ".join(missing)
                + " (automatic classification refused; re-run 'session create --edit' to "
                "accept the originator through the reviewed plan)"
            )
        distinct = {org for _, org in originators if org}
        if len(distinct) > 1:
            originator_errors.append(
                f"conflicting BWF originators across files: {sorted(distinct)} "
                "(automatic X8 classification blocked; re-run 'session create --edit' to "
                "set an explicit originator reclassification)"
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


def _attribute_wav_files(
    root: Path,
) -> tuple[
    dict[tuple[Path, str], _DiscoveredGroup],
    dict[tuple[Path, str], list[str]],
    list[str],
]:
    """Group WAVs under *root* by (parent folder, prefix) — filename-only.

    The naming convention is detected per parent folder: when any WAV in the
    folder matches the X8 layout, the folder is X8-mode and files group by
    prefix (unparsed files sharing a known prefix are attributed as extra
    non-single-pass material, the rest are unrecognized). Otherwise the folder
    uses the generic convention: EVERY wav ingests into ONE group whose prefix
    is the folder name (one file = one logical track). A leading ``<number>_``
    token claims that track number (any positive integer; signed or empty
    claims fail closed); numberless files append after the highest claimed
    number, assigned in sorted filename order — nothing in a generic folder
    is unrecognized.

    Returns (groups, extra_material, unrecognized). Identical prefixes in
    different folders are never merged. Shared by discovery and edited-plan
    revalidation.
    """
    folders: dict[Path, list[Path]] = {}
    for path in _iter_wav_files(root):
        folders.setdefault(path.parent.resolve(), []).append(path)

    groups: dict[tuple[Path, str], _DiscoveredGroup] = {}
    extra_material: dict[tuple[Path, str], list[str]] = {}
    unrecognized: list[str] = []
    for folder, paths in sorted(folders.items()):
        x8_parsed = [(path, _parse_x8_filename(path.name)) for path in paths]
        if any(parsed is not None for _, parsed in x8_parsed):
            # X8 mode: group by prefix; attribute unparsed prefix-sharers as
            # extra (non-single-pass) material — longest prefix wins so nested
            # prefixes attribute correctly.
            prefixes: set[str] = set()
            for path, parsed in x8_parsed:
                if parsed is None:
                    continue
                prefix, spec_token = parsed
                prefixes.add(prefix)
                key = (folder, prefix)
                group = groups.setdefault(key, _DiscoveredGroup(convention="x8"))
                group.members.append((path, _parse_spec(spec_token)))
            for path, parsed in x8_parsed:
                if parsed is not None:
                    continue
                match = None
                for prefix in sorted(prefixes, key=len, reverse=True):
                    if path.name.lower().startswith(prefix.lower() + "_"):
                        match = prefix
                        break
                if match is not None:
                    extra_material.setdefault((folder, match), []).append(path.name)
                else:
                    unrecognized.append(str(path))
            continue
        # No X8 material in this folder: generic convention — ingest EVERY wav.
        # Leading-<number>_ files keep their track number (any positive
        # integer); signed/empty number claims fail closed with an error spec;
        # numberless files append after the highest claimed number in sorted
        # filename order (paths arrive sorted within each folder).
        members: list[tuple[Path, _SpecInfo]] = []
        numberless: list[tuple[Path, str]] = []
        highest_claimed = 0
        for path in paths:
            spec = _parse_numbered_filename(path.name)
            if spec is None:
                track_name = _humanize_name(path.stem) or path.stem
                numberless.append((path, track_name))
                continue
            members.append((path, spec))
            if spec.error is None and spec.track_numbers:
                highest_claimed = max(highest_claimed, spec.track_numbers[0])
        next_number = highest_claimed + 1
        for path, track_name in numberless:
            members.append((path, _parse_numbered_spec(next_number, track_name)))
            next_number += 1
        if members:
            prefix = folder.name or "session"
            groups[(folder, prefix)] = _DiscoveredGroup(
                convention="numbered", members=members
            )
    return groups, extra_material, unrecognized


def discover_session_plan(root: Path, output_dir: Path) -> SessionPlan:
    """Scan *root* recursively, group X8 material by (parent folder, prefix)
    and ingest every WAV in X8-free folders as one folder-level project,
    validate each project, and return a reviewable SessionPlan. Writes nothing."""
    root = root.expanduser().resolve()
    output_dir = output_dir.expanduser().resolve()
    plan = SessionPlan(root_folder=root, output_dir=output_dir)

    groups, extra_material, unrecognized = _attribute_wav_files(root)
    plan.unrecognized_files = unrecognized

    # Build and validate each project.
    for (folder, prefix), group in sorted(groups.items()):
        safe_name = sanitize_path_component(prefix, fallback="session")
        project = SessionProject(
            prefix=prefix,
            folder=folder,
            output_path=output_dir / f"{safe_name}.mka",
            convention=group.convention,
        )
        if group.convention == "numbered":
            # One folder = one project; members sort by track number so plan
            # and archive track order follow the numbering.
            for path, spec in sorted(
                group.members, key=lambda m: (m[1].track_numbers, m[0].name)
            ):
                project.sources.append(_read_source(path, prefix, spec))
        else:
            for path, spec in sorted(group.members, key=lambda m: m[0].name):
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
                "automatic classification and remains enforced in reviewed plans; "
                "remove the material from the folder)"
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


# ---------------------------------------------------------------------------
# Edited-plan revalidation (issue #6)
# ---------------------------------------------------------------------------

# Claimed physical fields compared against a fresh read at approval time.
# The fingerprint covers only the audio payload, so header-carried facts
# (BWF timing/originator, format, size) are compared field by field.
_PLAN_SOURCE_COMPARE_FIELDS: tuple[tuple[str, str], ...] = (
    ("fingerprint_sha256", "fingerprint_sha256"),
    ("frame_count", "num_frames"),
    ("sample_rate", "sample_rate"),
    ("bit_depth", "bit_depth"),
    ("sample_format", "sample_format"),
    ("channels", "num_channels"),
    ("file_size_bytes", "file_size_bytes"),
    ("bwf_time_reference", "bwf_time_reference"),
    ("bwf_originator", "bwf_originator"),
)

_PLAN_SOURCE_REQUIRED_KEYS: tuple[str, ...] = (
    "track_id",
    "logical_name",
    "role",
    "source_path",
    "track_numbers",
    "layout",
    *(key for key, _attr in _PLAN_SOURCE_COMPARE_FIELDS),
)


def _plan_require(cond: bool, message: str) -> None:
    if not cond:
        raise SessionPlanError(message)


def _plan_nonempty_str(data: dict[str, Any], key: str, where: str) -> str:
    value = data.get(key)
    _plan_require(
        isinstance(value, str) and bool(value),
        f"{where}: '{key}' must be a non-empty string (got {value!r})",
    )
    return value


def _plan_absolute_path(data: dict[str, Any], key: str, where: str) -> Path:
    raw = _plan_nonempty_str(data, key, where)
    try:
        path = Path(raw).expanduser()
        _plan_require(path.is_absolute(), f"{where}: '{key}' must be an absolute path (got {raw!r})")
        return path.resolve()
    except (OSError, RuntimeError) as exc:
        # e.g. symlink loops in an edited path: actionable, never a traceback.
        raise SessionPlanError(f"{where}: cannot resolve '{key}' {raw!r}: {exc}") from exc


def _parse_plan_source(
    data: Any, where: str, project: SessionProject
) -> SessionSource:
    """Shape-check one edited source entry and build its SessionSource.

    Logical fields (track_id/logical_name/role/track_numbers/layout) come from
    the edited plan; physical fields are filled by the fresh read in
    _revalidate_source. Raises SessionPlanError on structural problems.
    """
    _plan_require(isinstance(data, dict), f"{where}: source entry must be a JSON object")
    for key in _PLAN_SOURCE_REQUIRED_KEYS:
        _plan_require(key in data, f"{where}: missing required field '{key}'")
    track_id = _plan_nonempty_str(data, "track_id", where)
    logical_name = data.get("logical_name")
    _plan_require(
        isinstance(logical_name, str),
        f"{where}: 'logical_name' must be a string (got {logical_name!r})",
    )
    role = data.get("role")
    _plan_require(
        role in ("track", "mix"),
        f"{where}: 'role' must be 'track' or 'mix' (got {role!r})",
    )
    layout = data.get("layout")
    _plan_require(
        layout in ("mono", "stereo"),
        f"{where}: 'layout' must be 'mono' or 'stereo' (got {layout!r})",
    )
    numbers = data.get("track_numbers")
    _plan_require(
        isinstance(numbers, list)
        and all(isinstance(n, int) and not isinstance(n, bool) for n in numbers),
        f"{where}: 'track_numbers' must be an array of integers (got {numbers!r})",
    )
    if role == "mix":
        _plan_require(
            not numbers and layout == "stereo",
            f"{where}: a MIX source needs track_numbers [] and layout 'stereo'",
        )
    else:
        _plan_require(bool(numbers), f"{where}: a track source needs at least one track number")
        _plan_require(
            len(set(numbers)) == len(numbers),
            f"{where}: duplicate track numbers {numbers}",
        )
        if project.convention == "numbered":
            # Numbered convention: one file = one logical track with exactly
            # one track number, mono or stereo (the layout claim is verified
            # against the fresh header read by the input-envelope gate).
            _plan_require(
                len(numbers) == 1,
                f"{where}: a numbered-convention track needs exactly one track "
                f"number (got {numbers})",
            )
            _plan_require(
                all(n >= MIN_TRACK_NUMBER for n in numbers),
                f"{where}: track numbers must be positive integers "
                f"(>= {MIN_TRACK_NUMBER}) for the numbered convention (got {numbers})",
            )
        else:
            _plan_require(
                all(MIN_TRACK_NUMBER <= n <= MAX_TRACK_NUMBER for n in numbers),
                f"{where}: track numbers must be within {MIN_TRACK_NUMBER}..{MAX_TRACK_NUMBER} "
                f"(got {numbers})",
            )
            expected = 2 if layout == "stereo" else 1
            _plan_require(
                len(numbers) == expected,
                f"{where}: layout '{layout}' needs exactly {expected} track number(s) "
                f"(got {numbers})",
            )
    path = _plan_absolute_path(data, "source_path", where)
    return SessionSource(
        path=path,
        filename=path.name,
        prefix=project.prefix,
        role=role,  # type: ignore[arg-type]
        track_numbers=tuple(numbers),
        is_stereo=(layout == "stereo"),
        logical_name=logical_name,
        track_id=track_id,
    )


def _revalidate_source(src: SessionSource, claimed: dict[str, Any], project: SessionProject) -> None:
    """Fresh-read one edited source; collect stale/missing failures.

    Claimed physical facts must still hold on disk (stale-plan detection);
    the fresh read then wins so every gate and the archive creation use
    on-disk facts, never plan claims.
    """
    if not src.path.is_file():
        src.errors.append(
            f"source file not found on disk: {src.path} "
            "(re-run 'session create' to review a fresh plan)"
        )
        return
    phys = _read_source_physical(src.path)
    if phys.errors:
        src.errors.extend(phys.errors)
        return
    for key, attr in _PLAN_SOURCE_COMPARE_FIELDS:
        fresh = getattr(phys, attr)
        claimed_value = claimed.get(key)
        if claimed_value != fresh:
            project.errors.append(
                f"{src.filename}: '{key}' changed since the plan was displayed "
                f"(plan {claimed_value!r} != disk {fresh!r}); re-run 'session create' "
                "to review a fresh plan"
            )
    src.is_rf64 = phys.is_rf64
    src.sample_rate = phys.sample_rate
    src.bit_depth = phys.bit_depth
    src.sample_format = phys.sample_format
    src.num_channels = phys.num_channels
    src.num_frames = phys.num_frames
    src.file_size_bytes = phys.file_size_bytes
    src.bwf_originator = phys.bwf_originator
    src.bwf_time_reference = phys.bwf_time_reference
    src.fingerprint_sha256 = phys.fingerprint_sha256


def revalidate_session_plan(
    data: Any, *, invocation_output_dir: Path, invocation_root_folder: Path
) -> SessionPlan:
    """Revalidate an edited session-plan document (issue #6).

    Parses the edited JSON plan, fresh-reads every referenced source, and
    re-derives all validation gates from on-disk facts plus the edited
    choices. Display-only fields (valid/errors/validation/project_count/
    unrecognized_files) are ignored and re-derived; claimed physical facts are
    verified against fresh reads so stale or unsafe edits fail closed.

    The edited plan's output_dir must equal *invocation_output_dir* (the
    invocation's -o/config value, issue #6 review decision): output choices
    are edited per project via output_path, while the directory itself
    changes only through -o, so the confinement anchor cannot be moved by an
    edit. Likewise root_folder must equal *invocation_root_folder* (the
    invocation's scan folder): fresh discovery and material accounting run
    under it, so an edit cannot point them at an empty or foreign directory.

    Raises SessionPlanError for structural problems (bad schema/schema_version,
    malformed entries, output_dir mismatch). Returns a plan whose
    plan/project/source errors collect every validation failure: stale
    fingerprints, dropped or duplicate material, recorder-state exclusions,
    output collisions, and all discovery gates re-run on the edited selection.
    """
    _plan_require(isinstance(data, dict), "edited plan must be a JSON object")
    _plan_require(
        data.get("schema") == SESSION_PLAN_SCHEMA,
        f"edited plan schema must be {SESSION_PLAN_SCHEMA!r} "
        f"(got {data.get('schema')!r}); re-run 'session create'",
    )
    version = data.get("schema_version")
    _plan_require(
        isinstance(version, int)
        and not isinstance(version, bool)
        and version == SESSION_SCHEMA_VERSION,
        f"edited plan schema_version must be the integer {SESSION_SCHEMA_VERSION} "
        f"(got {version!r}); re-run 'session create' to review a fresh plan",
    )
    root_folder = _plan_absolute_path(data, "root_folder", "plan")
    _plan_require(root_folder.is_dir(), f"plan: root folder is not a directory: {root_folder}")
    invocation_root = invocation_root_folder.expanduser().resolve()
    if root_folder != invocation_root:
        raise SessionPlanError(
            f"edited plan root_folder {root_folder} differs from the invocation's scan "
            f"folder {invocation_root}; re-run 'session create' on that folder to change it"
        )
    output_dir = _plan_absolute_path(data, "output_dir", "plan")
    invocation_dir = invocation_output_dir.resolve()
    if output_dir != invocation_dir:
        raise SessionPlanError(
            f"edited plan output_dir {output_dir} differs from the invocation's output "
            f"directory {invocation_dir}; re-run with -o to change the output directory"
        )
    projects_data = data.get("projects")
    _plan_require(isinstance(projects_data, list), "plan: 'projects' must be an array")

    plan = SessionPlan(root_folder=root_folder, output_dir=output_dir)
    accounted: set[Path] = set()

    for index, proj_data in enumerate(projects_data):
        where = f"projects[{index}]"
        _plan_require(isinstance(proj_data, dict), f"{where}: project must be a JSON object")
        prefix = _plan_nonempty_str(proj_data, "prefix", where)
        _plan_require(
            "convention" in proj_data, f"{where}: missing required field 'convention'"
        )
        convention = proj_data.get("convention")
        _plan_require(
            convention in CONVENTIONS,
            f"{where}: 'convention' must be 'x8' or 'numbered' (got {convention!r})",
        )
        folder = _plan_absolute_path(proj_data, "folder", where)
        output_path = _plan_absolute_path(proj_data, "output_path", where)
        override = proj_data.get("common_start_override", False)
        _plan_require(
            isinstance(override, bool),
            f"{where}: 'common_start_override' must be true or false (got {override!r})",
        )
        classification = proj_data.get("originator_classification", "")
        _plan_require(
            isinstance(classification, str),
            f"{where}: 'originator_classification' must be a string (got {classification!r})",
        )
        project = SessionProject(
            prefix=prefix,
            folder=folder,
            output_path=output_path,
            convention=convention,
            common_start_override=override,
            originator_classification=classification,
        )

        for list_key, target in (
            ("selected_tracks", project.sources),
            ("excluded_sources", project.excluded_sources),
        ):
            entries = proj_data.get(list_key, [])
            _plan_require(isinstance(entries, list), f"{where}: '{list_key}' must be an array")
            for sub_index, entry in enumerate(entries):
                src = _parse_plan_source(entry, f"{where}.{list_key}[{sub_index}]", project)
                _revalidate_source(src, entry, project)
                target.append(src)
                if src.path in accounted:
                    plan.errors.append(
                        f"source referenced more than once in the edited plan: {src.path}"
                    )
                accounted.add(src.path)

        # The project folder must be a real source parent (it is recorded in the
        # archive manifest as source_folder and used for recorder-state matching),
        # so an edit cannot attach a project to an unrelated directory. Cross-folder
        # assembly stays legal: the folder need only be ONE of the source parents.
        source_parents = {
            src.path.parent.resolve() for src in (*project.sources, *project.excluded_sources)
        }
        if source_parents and folder not in source_parents:
            project.errors.append(
                f"project folder {folder} is not a parent of any source in the project "
                f"(source folders: {sorted(str(p) for p in source_parents)}); re-run "
                "'session create' to review a fresh plan"
            )

        # Output-path safety: .mka, confined to the plan output directory,
        # never an existing file (session archives are never overwritten).
        if output_path.suffix.lower() != ".mka":
            project.errors.append(
                f"output_path must end in .mka (got {output_path.name!r})"
            )
        if not output_path.is_relative_to(output_dir):
            project.errors.append(
                f"output_path {output_path} escapes the plan output directory {output_dir}"
            )
        if output_path.exists():
            project.errors.append(
                f"output_path already exists (session archives are never overwritten): "
                f"{output_path}"
            )

        _validate_project(project)
        plan.projects.append(project)

    # Material accounting: every WAV that fresh discovery attributes under the
    # root must be referenced by the edited plan (selected or excluded), so no
    # material is silently dropped by edits. Unrecognized files are re-derived.
    groups, extra_material, unrecognized = _attribute_wav_files(root_folder)
    plan.unrecognized_files = unrecognized
    for (folder, prefix), group in sorted(groups.items()):
        for path, _spec in group.members:
            resolved = path.resolve()
            if resolved not in accounted:
                plan.errors.append(
                    f"discovered material is not accounted for in the edited plan: "
                    f"{resolved} (prefix '{prefix}' in {folder}); keep it in a project "
                    "(selected or excluded) or re-run 'session create'"
                )
    # Convention consistency: every source's REAL parent folder must fresh-discover
    # with the project's declared convention, so edits cannot flip a project between
    # layouts to bypass the other convention's track-number rules — and cannot dodge
    # the check by pointing the plan's folder field at an unrelated directory.
    # Cross-folder assembly stays legal when every source folder shares the declared
    # convention. A source whose parent fresh-discovers no group (outside the scan
    # root, or unattributed material) fails closed as well.
    folder_conventions: dict[Path, Convention] = {}
    for (folder, _prefix), group in groups.items():
        folder_conventions.setdefault(folder, group.convention)
    for project in plan.projects:
        for src in (*project.sources, *project.excluded_sources):
            parent = src.path.parent.resolve()
            fresh = folder_conventions.get(parent)
            if fresh is None:
                plan.errors.append(
                    f"project '{project.project_id}': source {src.path} has no fresh "
                    f"discovery group in {parent} (outside the scan root or not "
                    "attributed by discovery); re-run 'session create' to review a "
                    "fresh plan"
                )
            elif fresh != project.convention:
                plan.errors.append(
                    f"project '{project.project_id}': source {src.path} in {parent} — "
                    f"convention '{project.convention}' does not match the fresh "
                    f"discovery mode '{fresh}'; re-run 'session create' to review a "
                    "fresh plan"
                )
    # Recorder-state exclusions remain enforced: extra non-single-pass
    # material can never be edited away.
    for (folder, prefix), names in sorted(extra_material.items()):
        message = (
            f"unrecognized or non-single-pass material sharing prefix '{prefix}' in "
            f"{folder}: {', '.join(sorted(names))} (recorder-state exclusions remain "
            "enforced in reviewed plans; remove the material from the folder)"
        )
        match = next(
            (p for p in plan.projects if p.folder == folder and p.prefix == prefix), None
        )
        if match is not None:
            match.checks["recorder_state"] = "fail"
            match.errors.append(message)
        else:
            plan.errors.append(message)

    # Output collisions across projects (checked before any archive write).
    seen_outputs: dict[Path, str] = {}
    for project in plan.projects:
        existing = seen_outputs.get(project.output_path)
        if existing is not None:
            plan.errors.append(
                f"output collision: projects '{existing}' and '{project.project_id}' "
                f"both target {project.output_path}"
            )
        else:
            seen_outputs[project.output_path] = project.project_id
    return plan
