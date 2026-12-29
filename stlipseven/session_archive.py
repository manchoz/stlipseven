# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""Session archive creation, read-back verification, inspection, and restoration
(issues #3/#4, parent #1).

Completes the approved single-project path of `session create <folder>`: an
approved plan (interactive acceptance or `--yes`) creates one lossless Matroska
session archive per project in the same invocation, and `inspect` recognizes
session archives by their `session.json` attachment (content-based dispatch,
never suffix alone) and reports them read-only.

Archive layout (v1)
-------------------
* Each selected source WAV becomes **one** Matroska audio track with its real
  mono/stereo channel count (mkvmerge stores integer PCM as `A_PCM/INT/LIT`).
  Audio is never flattened into an anonymous multichannel stream.
* All tracks start at container timeline zero; the original BWF time reference
  is preserved in the manifest (project `alignment` block and per track).
* A separate, explicitly versioned `session.json` attachment
  (``schema`` = ``stlipseven.session-archive``) carries logical-track identity,
  integrity evidence, and metadata. The legacy `manifest.json` attachment is
  **absent**; legacy archive formats are untouched.
* Every logical track has a persistent ``track_id`` mapped to a valid, nonzero,
  unique current container TrackUID (``container_track_uid``). Names and order
  are informational only: read-back verification maps manifest tracks to
  container tracks **by TrackUID** (via `mkvmerge -J`), never by position or
  name, and proves sample-for-sample fidelity by re-hashing each extracted
  track's audio payload against the manifest SHA-256 and frame count.

Creation pipeline (two mkvmerge passes, all output staged beside the target)
---------------------------------------------------------------------------
1. Mux payload-faithful WAV copies (raw `fmt ` chunk + byte-exact audio
   payload, plan order) with ``--track-name 0:<track_id>``. Metadata chunks
   stay out of the mux input because mkvmerge's WAV demuxer rejects some
   recorder header layouts (e.g. odd-sized chunks); they are preserved raw
   in `session.json` instead.
2. Identify the fresh container (`mkvmerge -J`) and bind each ``track_id`` to
   its random TrackUID (verified nonzero/unique).
3. Build `session.json` (schema-validated) and remux pass 1 with the manifest
   attached. Remuxing a Matroska input preserves TrackUIDs (verified against
   MKVToolNix v104), so the manifest mapping stays current.
4. Read-back verify the staged archive (attachment scan, UID-based container
   cross-check, mkvextract payload SHA-256 + frame counts). Any failure
   discards the staging directory; nothing is published.
5. Publish atomically with a no-clobber hard link (falling back to a
   re-checked rename on filesystems without hard links). Existing outputs are
   never overwritten and sources are never modified or deleted.

Metadata preservation
---------------------
Raw per-track `bext`, `cue `/LIST, and `acid` chunks are preserved as base64
(full chunk bytes including the 8-byte chunk header) alongside parsed fields:
BWF description/originator/references/date/time/time-reference, bext version,
UMID (hex), coding history, cue markers (with adtl labels), and ACID
tempo/root. Unknown chunk types are not promised. **Metadata limit:** the
preserved raw chunks of one track may total at most ``SESSION_METADATA_LIMIT_BYTES``
(256 KiB); exceeding the limit fails creation rather than dropping metadata.
The limit keeps `session.json` far below the 16 MiB stdlib EBML
attachment-scan ceiling (`_MAX_MKA_ATTACHMENTS_BYTES`), so tool-free
inspection always works.

Restoration (issue #4)
----------------------
`restore_session_archive()` recovers a session archive as **one separate
source-like WAV per logical track** (silent tracks and an archived MIX
included; mono stays mono, stereo stays stereo — never flattened, duplicated,
or re-paired). Each restored WAV is a canonical RIFF/WAVE container built from
the extracted `fmt ` chunk, the preserved raw `bext`/`cue `/`LIST`/`acid`
chunks, and the byte-exact audio payload — **not** a byte-identical copy of
the original recorder file, and unknown chunks are not restored. Every track
is verified sample-for-sample against the manifest SHA-256 / frame count
before anything is published. The default destination is a new
``<project>_restored/`` directory next to the archive (an explicit directory
is honored); existing files are never overwritten, unsafe or colliding
filenames fail cleanly, and any failure leaves no partial outputs. The archive
and original sources are never modified.

Stem extraction (issue #5)
--------------------------
`extract_session_stems_with_sidecar()` recovers every logical track as one
sample-exact stem (real mono/stereo layout, verified against the manifest
SHA-256 via the restore machinery) plus an explicitly versioned, session-aware
`stems.json` sidecar (schema ``stlipseven.stems`` version 2, kind ``session``,
``legacy_roughcut_compatible`` false). Every archived track is included by
default — silent tracks and an archived MIX included; active-only filtering
happens only on explicit request, and each sidecar track records its
active/inactive state derived at extraction time under the current threshold
(same rule as legacy: not digital-zero and peak above threshold). Stems are
named from sanitized logical track names, confined to the destination; the
source archive and original sources are never modified, existing outputs are
never overwritten, and any failure leaves no partial outputs.

Cached analysis (issue #8)
-------------------------
Schema v3 creation stores threshold-independent per-track peak/RMS/
digital-zero measurements (full precision, null when digital zero) plus the
logical `role` of every track, and a session-level `analysis` object holding
the creation-time BPM/key results labeled with their settings (creation
threshold and tempo-track choice). Tempo analysis uses the lowest-numbered
active non-MIX logical track by default; an explicit `--tempo-track` that is
missing or silent fails creation actionably. Key analysis aggregates the
chroma of all active non-MIX tracks (MIX excluded by default). All-silent
sessions remain valid with null BPM/key. Inspection derives each track's
active/inactive state under the *current* threshold from the cached
measurements — read-only, no audio re-read, no musical reanalysis, cached
BPM/key reported exactly as stored; archives predating schema v3 report the
cached analysis as unavailable.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import shutil
import struct
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import backup as _backup
from .audio import (
    WavFormatError,
    _channel_stats_from_bytes,
    _compute_chroma,
    _extract_channel_bytes,
    _linear_to_dbfs,
    _match_key_profile,
    _read_wav_headers,
    detect_audio_tempo,
)
from .backup import BackupError
from .models import sanitize_path_component
from .session import SessionProject, SessionSource

SESSION_ARCHIVE_SCHEMA = "stlipseven.session-archive"
# v2 (issue #6): records the reviewed-plan common-start override explicitly
# (alignment.strategy "common-start-override" allows a null project time
# reference). Readers accept both v1 and v2 manifests.
# v3 (issue #8): stores creation-time cached analysis — per-track role plus
# threshold-independent peak/RMS/digital-zero measurements, and session-level
# BPM/key results labeled with their analysis settings (creation threshold and
# tempo-track choice). Readers accept v1, v2, and v3 manifests; inspection
# derives active/inactive states under the current threshold from the cached
# measurements without re-reading audio or rewriting the archive.
SESSION_ARCHIVE_SCHEMA_VERSION = 3
# Compatibility policy (issue #10): a version bump is deliberate — readers
# accept exactly the integers v1..current and reject anything else (including
# bool/float lookalikes) with an actionable error. Session archives never
# carry the legacy manifest.json; logical identity is the persistent track_id
# bound to a container TrackUID, and an unresolved UID mapping fails closed.
# First schema version carrying creation-time cached analysis; inspection keys
# off the schema version (not mere key presence) so a foreign "analysis" object
# on an older manifest can never crash the read-only derivation.
_CACHED_ANALYSIS_MIN_SCHEMA_VERSION = 3
SESSION_MANIFEST_NAME = "session.json"
LEGACY_MANIFEST_NAME = "manifest.json"

# Session stem sidecar (stems.json) schema: explicitly versioned and marked
# session-aware. It is NOT the legacy roughcut sidecar (bare schema_version 1,
# stereo-pair tracks); legacy_roughcut_compatible is always false.
SESSION_STEMS_SCHEMA = "stlipseven.stems"
SESSION_STEMS_SCHEMA_VERSION = 2

# Per-track cap on preserved raw metadata chunk bytes (header + payload).
SESSION_METADATA_LIMIT_BYTES = 256 * 1024
# session.json must stay well below the 16 MiB stdlib EBML attachment-scan cap.
_MAX_SESSION_MANIFEST_BYTES = 8 * 1024 * 1024

_HASH_CHUNK_BYTES = 1024 * 1024

# RIFF chunk ids preserved raw (base64) in the session manifest.
_PRESERVED_CHUNK_IDS = {
    b"bext": "bext",
    b"cue ": "cue",
    b"LIST": "list",
    b"acid": "acid",
}

_HEX_SHA256_LEN = 64


class SessionArchiveError(BackupError):
    """Actionable failure while creating, validating, or inspecting a session archive."""


def _overwrite_error(target: Path) -> SessionArchiveError:
    """Standard no-clobber publish error shared by the session file publishers."""
    return SessionArchiveError(f"refusing to overwrite existing file: {target}")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _require_session_tool(name: str) -> str:
    """Session archives are `.mka` only: missing MKVToolNix is a hard, actionable error."""
    found = _backup.find_audio_binary(name)
    if not found:
        raise SessionArchiveError(
            f"MKVToolNix (`{name}`) is required for session archives "
            "(`.mka` only; there is no fallback format).\n"
            "Install it via Homebrew with:\n"
            "  brew install mkvtoolnix"
        )
    return found


def _hash_payload(path: Path, data_offset: int, data_size: int) -> str:
    """Streamed SHA-256 over a WAV data chunk (the audio payload)."""
    digest = hashlib.sha256()
    remaining = data_size
    with path.open("rb") as fp:
        fp.seek(data_offset)
        while remaining > 0:
            chunk = fp.read(min(_HASH_CHUNK_BYTES, remaining))
            if not chunk:
                break
            digest.update(chunk)
            remaining -= len(chunk)
    return digest.hexdigest()


def _identify_audio_tracks(mka_path: Path, mkvmerge: str) -> list[dict[str, Any]]:
    """Return the audio track entries of `mkvmerge -J` for *mka_path*."""
    proc = _backup._run_mkv_tool([mkvmerge, "-J", str(mka_path)], "mkvmerge identify")
    try:
        info = json.loads(proc.stdout)
    except Exception as exc:
        raise SessionArchiveError(
            f"Cannot identify tracks in '{mka_path.name}': {exc}"
        ) from exc
    return [t for t in info.get("tracks", []) if t.get("type") == "audio"]


# ---------------------------------------------------------------------------
# RIFF chunk walking, raw metadata collection, and mux-ready payload copies
# ---------------------------------------------------------------------------


def _walk_riff_chunks(path: Path, filename: str) -> Iterator[tuple[bytes, int, int]]:
    """Yield (chunk_id, chunk_header_offset, payload_size) for each RIFF chunk.

    `chunk_header_offset` points at the 8-byte chunk header. Corrupt chunk
    sizes (declared beyond EOF) fail closed. RF64 data chunks (0xFFFFFFFF)
    stop the walk; RF64 inputs are rejected at discovery anyway.
    """
    file_size = path.stat().st_size
    with path.open("rb") as fp:
        header = fp.read(12)
        if len(header) < 12:
            raise SessionArchiveError(f"{filename}: file too short to be a WAV file.")
        riff_id, _riff_size, wave_id = struct.unpack("<4sI4s", header)
        if riff_id not in (b"RIFF", b"RF64", b"BW64") or wave_id != b"WAVE":
            raise SessionArchiveError(f"{filename}: not a RIFF/RF64 WAVE file.")
        while fp.tell() + 8 <= file_size:
            chunk_hdr = fp.read(8)
            if len(chunk_hdr) < 8:
                break
            chunk_id, chunk_size = struct.unpack("<4sI", chunk_hdr)
            chunk_start = fp.tell() - 8
            payload_start = fp.tell()
            remaining_file = file_size - payload_start
            if chunk_id == b"data":
                if chunk_size == 0xFFFFFFFF:
                    break
                advance = min(chunk_size, remaining_file)
            else:
                if chunk_size > remaining_file:
                    raise SessionArchiveError(
                        f"{filename}: corrupt WAV chunk {chunk_id!r} "
                        f"(declared size {chunk_size} exceeds file bounds)"
                    )
                advance = chunk_size
            yield chunk_id, chunk_start, advance
            next_pos = payload_start + advance + (advance & 1)
            if next_pos <= payload_start or next_pos > file_size:
                break
            fp.seek(next_pos)


def _collect_raw_metadata_chunks(path: Path, filename: str) -> dict[str, list[bytes]]:
    """Return full raw bytes (header + payload) of the preserved chunk types,
    keyed by normalized name. Enforces the per-track metadata limit: exceeding
    it raises instead of dropping metadata."""
    collected: dict[str, list[bytes]] = {}
    budget = SESSION_METADATA_LIMIT_BYTES
    with path.open("rb") as fp:
        for chunk_id, chunk_start, payload_size in _walk_riff_chunks(path, filename):
            normalized = _PRESERVED_CHUNK_IDS.get(chunk_id)
            if normalized is None:
                continue
            total = 8 + payload_size
            if total > budget:
                raise SessionArchiveError(
                    f"{filename}: preserved metadata chunk '{normalized}' totals "
                    f"{total} bytes, exceeding the per-track session metadata limit "
                    f"of {SESSION_METADATA_LIMIT_BYTES} bytes. Reduce the metadata "
                    "or raise SESSION_METADATA_LIMIT_BYTES; metadata is never "
                    "silently dropped."
                )
            budget -= total
            fp.seek(chunk_start)
            collected.setdefault(normalized, []).append(fp.read(total))
    return collected


def _write_mux_ready_wav(src_path: Path, header: dict[str, Any], out_path: Path, filename: str) -> None:
    """Write a minimal mux-ready WAV: the raw `fmt ` chunk plus the byte-exact
    audio payload. mkvmerge's WAV demuxer rejects some recorder header layouts
    (e.g. odd-sized metadata chunks); all metadata is preserved raw in
    session.json, so the mux input carries only format + untouched payload."""
    fmt_raw: bytes | None = None
    for chunk_id, chunk_start, payload_size in _walk_riff_chunks(src_path, filename):
        if chunk_id == b"fmt ":
            with src_path.open("rb") as fp:
                fp.seek(chunk_start)
                fmt_raw = fp.read(8 + payload_size)
            break
    if fmt_raw is None:
        raise SessionArchiveError(f"{filename}: missing 'fmt ' chunk")
    data_offset = int(header["data_offset"])
    data_size = int(header["data_size"])
    fmt_padded = fmt_raw + (b"\x00" if len(fmt_raw) % 2 else b"")
    riff_size = 4 + len(fmt_padded) + 8 + data_size + (data_size & 1)
    with src_path.open("rb") as src_fp, out_path.open("wb") as out_fp:
        out_fp.write(struct.pack("<4sI4s", b"RIFF", riff_size, b"WAVE"))
        out_fp.write(fmt_padded)
        out_fp.write(b"data" + struct.pack("<I", data_size))
        src_fp.seek(data_offset)
        remaining = data_size
        while remaining > 0:
            chunk = src_fp.read(min(_HASH_CHUNK_BYTES, remaining))
            if not chunk:
                raise SessionArchiveError(
                    f"{filename}: source truncated while copying the audio payload"
                )
            out_fp.write(chunk)
            remaining -= len(chunk)
        if data_size & 1:
            out_fp.write(b"\x00")


def _parse_bext_extras(raw_bext: bytes) -> dict[str, Any]:
    """Parse bext version, UMID (hex), and coding history from raw chunk payload."""
    extras: dict[str, Any] = {"version": None, "umid_hex": None, "coding_history": ""}
    if len(raw_bext) >= 348:
        (version,) = struct.unpack_from("<H", raw_bext, 346)
        extras["version"] = version
        if version >= 1 and len(raw_bext) >= 412:
            umid = raw_bext[348:412]
            if any(umid):
                extras["umid_hex"] = umid.hex()
    if len(raw_bext) > 602:
        extras["coding_history"] = (
            raw_bext[602:].decode("utf-8", errors="replace").strip("\x00").strip()
        )
    return extras


def _build_track_metadata(header: dict[str, Any], raw: dict[str, list[bytes]]) -> dict[str, Any]:
    """Assemble the per-track metadata block: raw base64 chunks + parsed fields."""
    metadata: dict[str, Any] = {
        "raw": {
            name: [base64.b64encode(chunk).decode("ascii") for chunk in chunks]
            for name, chunks in sorted(raw.items())
        },
        "bext": None,
        "cue_markers": [c.to_dict() for c in header.get("cue_markers", [])],
        "acid": None,
    }
    bwf = header.get("bwf")
    if bwf is not None:
        bext = bwf.to_dict()
        raw_bext_list = raw.get("bext") or []
        if raw_bext_list:
            # Strip the 8-byte chunk header to reach the bext payload.
            bext.update(_parse_bext_extras(raw_bext_list[0][8:]))
        metadata["bext"] = bext
    if header.get("metadata_bpm") is not None or header.get("metadata_root") is not None:
        metadata["acid"] = {
            "bpm": header.get("metadata_bpm"),
            "root": header.get("metadata_root"),
        }
    return metadata


# ---------------------------------------------------------------------------
# session.json schema validation (explicit, never incidental key errors)
# ---------------------------------------------------------------------------


def _require(cond: bool, message: str, source: str) -> None:
    if not cond:
        raise SessionArchiveError(f"Invalid session manifest in '{source}': {message}")


def _validate_session_manifest(data: Any, source: str) -> dict[str, Any]:
    """Explicitly validate a parsed session.json document (schema v1, v2, or the
    current SESSION_ARCHIVE_SCHEMA_VERSION)."""
    _require(isinstance(data, dict), "top level must be a JSON object", source)
    _require(
        data.get("schema") == SESSION_ARCHIVE_SCHEMA,
        f"schema must be {SESSION_ARCHIVE_SCHEMA!r} (got {data.get('schema')!r})",
        source,
    )
    version = data.get("schema_version")
    # Membership alone is not enough: in Python True == 1 and 1.0 == 1, so
    # JSON `true` / `1.0` would otherwise pass as a supported version.
    _require(
        isinstance(version, int)
        and not isinstance(version, bool)
        and version in (1, 2, SESSION_ARCHIVE_SCHEMA_VERSION),
        f"schema_version must be the integer 1, 2, or {SESSION_ARCHIVE_SCHEMA_VERSION} "
        f"(got {version!r})",
        source,
    )
    _require(
        isinstance(data.get("project_id"), str) and bool(data["project_id"]),
        "project_id must be a non-empty string",
        source,
    )
    # Optional additive audit field (issue #6 review): the reviewer's explicit
    # originator reclassification. Unknown keys are otherwise ignored, so this
    # needs no schema version bump.
    classification = data.get("originator_classification")
    if classification is not None:
        _require(
            isinstance(classification, str) and bool(classification),
            "originator_classification must be a non-empty string when present",
            source,
        )
    for key in ("sample_rate", "bit_depth", "frame_count", "metadata_limit_bytes"):
        _require(
            isinstance(data.get(key), int) and not isinstance(data.get(key), bool),
            f"{key} must be an integer",
            source,
        )
    _require(data["sample_rate"] > 0, "sample_rate must be positive", source)
    _require(data["bit_depth"] > 0, "bit_depth must be positive", source)
    _require(data["frame_count"] >= 0, "frame_count must be non-negative", source)
    _require(
        isinstance(data.get("sample_format"), str) and bool(data["sample_format"]),
        "sample_format must be a non-empty string",
        source,
    )
    alignment = data.get("alignment")
    _require(isinstance(alignment, dict), "alignment must be an object", source)
    align_tr = alignment.get("bwf_time_reference_samples")
    strategy = alignment.get("strategy")
    if version == 1:
        # Schema v1 always demonstrated alignment via a present time reference.
        _require(
            isinstance(align_tr, int) and not isinstance(align_tr, bool),
            "alignment.bwf_time_reference_samples must be an integer",
            source,
        )
    else:
        # Schema v2 records the reviewed-plan common-start override explicitly.
        _require(
            strategy in ("common-timeline-zero", "common-start-override"),
            "alignment.strategy must be 'common-timeline-zero' or "
            f"'common-start-override' (got {strategy!r})",
            source,
        )
        if strategy == "common-timeline-zero":
            _require(
                isinstance(align_tr, int) and not isinstance(align_tr, bool),
                "alignment.bwf_time_reference_samples must be an integer for strategy "
                "'common-timeline-zero'",
                source,
            )
        else:
            _require(
                align_tr is None
                or (isinstance(align_tr, int) and not isinstance(align_tr, bool)),
                "alignment.bwf_time_reference_samples must be an integer or null for "
                "strategy 'common-start-override'",
                source,
            )
    if version >= 3:
        # Schema v3 carries creation-time cached analysis (issue #8): session
        # BPM/key results labeled with the settings that produced them.
        analysis = data.get("analysis")
        _require(
            isinstance(analysis, dict),
            "analysis must be an object (schema v3)",
            source,
        )

        def _finite_number(value: Any) -> bool:
            return (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(value)
            )

        _require(
            _finite_number(analysis.get("threshold_db")),
            "analysis.threshold_db must be a finite number",
            source,
        )
        tempo_track = analysis.get("tempo_track")
        selection = analysis.get("tempo_track_selection")
        if tempo_track is None:
            _require(
                selection is None,
                "analysis.tempo_track_selection must be null when tempo_track is null",
                source,
            )
        else:
            _require(
                isinstance(tempo_track, str) and bool(tempo_track),
                "analysis.tempo_track must be a non-empty string or null",
                source,
            )
            _require(
                selection in ("auto", "explicit"),
                "analysis.tempo_track_selection must be 'auto' or 'explicit' "
                "when tempo_track is set",
                source,
            )
        bpm = analysis.get("bpm")
        _require(
            bpm is None or (_finite_number(bpm) and bpm > 0),
            "analysis.bpm must be a positive finite number or null",
            source,
        )
        for key in ("bpm_confidence", "key_confidence"):
            confidence = analysis.get(key)
            _require(
                _finite_number(confidence) and 0.0 <= confidence <= 1.0,
                f"analysis.{key} must be a finite number in [0, 1]",
                source,
            )
        key_root = analysis.get("key_root")
        key_scale = analysis.get("key_scale")
        _require(
            (key_root is None) == (key_scale is None),
            "analysis.key_root and analysis.key_scale must both be null or both be set",
            source,
        )
        if key_root is not None:
            _require(
                isinstance(key_root, str)
                and bool(key_root)
                and isinstance(key_scale, str)
                and bool(key_scale),
                "analysis.key_root and analysis.key_scale must be non-empty strings",
                source,
            )
    tracks = data.get("tracks")
    _require(
        isinstance(tracks, list) and len(tracks) > 0,
        "tracks must be a non-empty array",
        source,
    )
    seen_ids: set[str] = set()
    seen_uids: set[int] = set()
    for index, track in enumerate(tracks):
        where = f"tracks[{index}]"
        _require(isinstance(track, dict), f"{where} must be an object", source)
        track_id = track.get("track_id")
        _require(
            isinstance(track_id, str) and bool(track_id),
            f"{where}.track_id must be a non-empty string",
            source,
        )
        _require(track_id not in seen_ids, f"duplicate track_id {track_id!r}", source)
        seen_ids.add(track_id)
        _require(
            isinstance(track.get("logical_name"), str),
            f"{where}.logical_name must be a string",
            source,
        )
        _require(
            isinstance(track.get("track_numbers"), list)
            and all(isinstance(n, int) and not isinstance(n, bool) for n in track["track_numbers"]),
            f"{where}.track_numbers must be an array of integers",
            source,
        )
        layout = track.get("layout")
        _require(layout in ("mono", "stereo"), f"{where}.layout must be 'mono' or 'stereo'", source)
        channels = track.get("channels")
        _require(
            isinstance(channels, int) and not isinstance(channels, bool) and channels >= 1,
            f"{where}.channels must be a positive integer",
            source,
        )
        _require(
            channels == (1 if layout == "mono" else 2),
            f"{where}.channels ({channels}) contradicts layout {layout!r}",
            source,
        )
        for key in ("sample_rate", "bit_depth", "frame_count"):
            _require(
                isinstance(track.get(key), int) and not isinstance(track.get(key), bool),
                f"{where}.{key} must be an integer",
                source,
            )
        _require(track["sample_rate"] > 0, f"{where}.sample_rate must be positive", source)
        _require(track["bit_depth"] > 0, f"{where}.bit_depth must be positive", source)
        _require(track["frame_count"] >= 0, f"{where}.frame_count must be non-negative", source)
        _require(
            track.get("sample_format") == "pcm",
            f"{where}.sample_format must be 'pcm' (integer PCM; other sample formats "
            "are not supported in session archive schema v1)",
            source,
        )
        digest = track.get("payload_sha256")
        _require(
            isinstance(digest, str)
            and len(digest) == _HEX_SHA256_LEN
            and all(c in "0123456789abcdef" for c in digest),
            f"{where}.payload_sha256 must be 64 lowercase hex characters",
            source,
        )
        _require(
            isinstance(track.get("source_filename"), str) and bool(track["source_filename"]),
            f"{where}.source_filename must be a non-empty string",
            source,
        )
        uid = track.get("container_track_uid")
        _require(
            isinstance(uid, int) and not isinstance(uid, bool) and uid > 0,
            f"{where}.container_track_uid must be a positive integer",
            source,
        )
        _require(uid not in seen_uids, f"duplicate container_track_uid {uid}", source)
        seen_uids.add(uid)
        _require(
            isinstance(track.get("container_track_number"), int)
            and not isinstance(track.get("container_track_number"), bool)
            and track["container_track_number"] > 0,
            f"{where}.container_track_number must be a positive integer",
            source,
        )
        bwf_tr = track.get("bwf_time_reference")
        _require(
            bwf_tr is None or (isinstance(bwf_tr, int) and not isinstance(bwf_tr, bool)),
            f"{where}.bwf_time_reference must be an integer or null",
            source,
        )
        if version >= 2 and strategy == "common-timeline-zero":
            _require(
                bwf_tr is not None,
                f"{where}.bwf_time_reference must be an integer (not null) for strategy "
                "'common-timeline-zero'",
                source,
            )
        _require(
            isinstance(track.get("metadata"), dict),
            f"{where}.metadata must be an object",
            source,
        )
        if version >= 3:
            # Schema v3 per-track cached analysis (issue #8): the logical role
            # (MIX exclusion) plus threshold-independent level measurements.
            _require(
                track.get("role") in ("track", "mix"),
                f"{where}.role must be 'track' or 'mix' (schema v3)",
                source,
            )
            track_analysis = track.get("analysis")
            _require(
                isinstance(track_analysis, dict),
                f"{where}.analysis must be an object (schema v3)",
                source,
            )
            is_zero = track_analysis.get("is_digital_zero")
            _require(
                isinstance(is_zero, bool),
                f"{where}.analysis.is_digital_zero must be a boolean",
                source,
            )
            peak = track_analysis.get("peak_db")
            for label, value in (
                ("peak_db", peak),
                ("rms_db", track_analysis.get("rms_db")),
            ):
                _require(
                    value is None
                    or (
                        isinstance(value, (int, float))
                        and not isinstance(value, bool)
                        and math.isfinite(value)
                    ),
                    f"{where}.analysis.{label} must be a finite number or null",
                    source,
                )
            _require(
                (peak is None) == is_zero,
                f"{where}.analysis.peak_db must be null exactly when "
                "is_digital_zero is true",
                source,
            )
    if version >= 3 and data["analysis"].get("tempo_track") is not None:
        _require(
            any(t.get("track_id") == data["analysis"]["tempo_track"] for t in tracks),
            "analysis.tempo_track must match an archived track_id",
            source,
        )
    return data


def _parse_session_manifest(raw: bytes, source: str) -> dict[str, Any]:
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise SessionArchiveError(
            f"Invalid session manifest in '{source}': session.json is not valid JSON ({exc})"
        ) from exc
    return _validate_session_manifest(data, source)


def load_session_manifest(mka_path: Path) -> dict[str, Any]:
    """Read + schema-validate the session.json attachment (stdlib EBML scan, no tools)."""
    raw = _backup._read_mka_attachment(mka_path, SESSION_MANIFEST_NAME)
    if raw is None:
        raise SessionArchiveError(
            f"Missing {SESSION_MANIFEST_NAME} attachment in '{mka_path}'; "
            "not a StlipSeven session archive."
        )
    return _parse_session_manifest(raw, source=str(mka_path))


def is_session_archive(path: str | Path) -> bool:
    """Content-based detection: a file with a readable session.json attachment."""
    p = Path(path).expanduser()
    if not p.is_file():
        return False
    return _backup._read_mka_attachment(p, SESSION_MANIFEST_NAME) is not None


# ---------------------------------------------------------------------------
# Read-back verification
# ---------------------------------------------------------------------------


def verify_session_archive(
    mka_path: Path,
    manifest: dict[str, Any] | None = None,
    *,
    verify_payloads: bool = False,
) -> tuple[list[str], dict[str, str]]:
    """Validate a session archive read-only. Returns (errors, checks).

    The logical-to-container mapping is verified **by TrackUID** (never by
    position, name, or assumed UID assignment). With `verify_payloads=True`
    each track is extracted and its audio payload SHA-256 / frame count are
    compared against the manifest (sample-for-sample proof).
    """
    errors: list[str] = []
    checks: dict[str, str] = {}

    # 1. Manifest attachment: present, parses, schema-valid; legacy absent.
    raw = _backup._read_mka_attachment(mka_path, SESSION_MANIFEST_NAME)
    if raw is None:
        return [f"missing {SESSION_MANIFEST_NAME} attachment"], {"manifest_schema": "fail"}
    if manifest is None:
        try:
            manifest = _parse_session_manifest(raw, source=str(mka_path))
        except SessionArchiveError as exc:
            return [str(exc)], {"manifest_schema": "fail"}
    checks["manifest_schema"] = "pass"
    if _backup._read_mka_attachment(mka_path, LEGACY_MANIFEST_NAME) is not None:
        errors.append(
            f"legacy {LEGACY_MANIFEST_NAME} attachment must be absent in a session archive"
        )
        checks["legacy_manifest_absent"] = "fail"
    else:
        checks["legacy_manifest_absent"] = "pass"

    # 2. Container cross-check via mkvmerge -J (UID-based mapping).
    mkvmerge = _backup.find_audio_binary("mkvmerge")
    if mkvmerge is None:
        checks["container_mapping"] = "skipped (MKVToolNix not installed)"
        if verify_payloads:
            errors.append("mkvmerge is required for container read-back verification")
        return errors, checks

    tracks = _identify_audio_tracks(mka_path, mkvmerge)
    by_uid: dict[int, dict[str, Any]] = {}
    for track in tracks:
        props = track.get("properties") or {}
        uid = props.get("uid")
        if isinstance(uid, int) and not isinstance(uid, bool) and uid > 0:
            if uid in by_uid:
                errors.append(f"duplicate container TrackUID {uid}")
            by_uid[uid] = track
    expected_tracks = manifest["tracks"]
    if len(tracks) != len(expected_tracks):
        errors.append(
            f"container has {len(tracks)} audio track(s) but the session manifest "
            f"lists {len(expected_tracks)}"
        )
    for entry in expected_tracks:
        track_id = entry["track_id"]
        uid = entry["container_track_uid"]
        container = by_uid.get(uid)
        if container is None:
            errors.append(
                f"track '{track_id}': container TrackUID {uid} not found "
                "(logical-to-container mapping is broken)"
            )
            continue
        props = container.get("properties") or {}
        if props.get("audio_channels") != entry["channels"]:
            errors.append(
                f"track '{track_id}': container channels {props.get('audio_channels')} "
                f"!= manifest {entry['channels']}"
            )
        if props.get("audio_sampling_frequency") != entry["sample_rate"]:
            errors.append(
                f"track '{track_id}': container sample rate "
                f"{props.get('audio_sampling_frequency')} != manifest {entry['sample_rate']}"
            )
        bits = props.get("audio_bits_per_sample")
        if bits is not None and bits != entry["bit_depth"]:
            errors.append(
                f"track '{track_id}': container bit depth {bits} != manifest {entry['bit_depth']}"
            )
        expected_codec = (
            "A_PCM/INT/LIT" if entry["sample_format"] == "pcm" else "A_PCM/FLOAT/IEEE"
        )
        if props.get("codec_id") != expected_codec:
            errors.append(
                f"track '{track_id}': container codec {props.get('codec_id')!r} "
                f"!= expected {expected_codec!r}"
            )
        min_ts = props.get("minimum_timestamp")
        if min_ts is not None and min_ts != 0:
            errors.append(
                f"track '{track_id}': does not start at timeline zero "
                f"(minimum_timestamp={min_ts})"
            )
    checks["container_mapping"] = "fail" if errors else "pass"

    # 3. Optional payload read-back: extract by UID-mapped track id and re-hash.
    if verify_payloads:
        mkvextract = _backup.find_audio_binary("mkvextract")
        if mkvextract is None:
            errors.append("mkvextract is required for payload read-back verification")
            checks["payload_fidelity"] = "fail"
            return errors, checks
        payload_errors_before = len(errors)
        with tempfile.TemporaryDirectory(prefix="stlipseven_session_verify_") as tmp_dir:
            specs: list[tuple[int, Path, dict[str, Any]]] = []
            for entry in expected_tracks:
                container = by_uid.get(entry["container_track_uid"])
                if container is None:
                    continue
                raw_id = container.get("id")
                if not isinstance(raw_id, int) or isinstance(raw_id, bool) or raw_id < 0:
                    errors.append(
                        f"track '{entry['track_id']}': container track matched by TrackUID "
                        "has no valid track id"
                    )
                    continue
                out_wav = Path(tmp_dir) / (
                    sanitize_path_component(entry["track_id"], fallback="track") + ".wav"
                )
                specs.append((raw_id, out_wav, entry))
            if specs:
                cmd = [mkvextract, str(mka_path), "tracks"]
                cmd += [f"{track_id}:{out}" for track_id, out, _ in specs]
                _backup._run_mkv_tool(cmd, "mkvextract (session read-back)")
            for _track_id, out_wav, entry in specs:
                tid = entry["track_id"]
                if not out_wav.is_file():
                    errors.append(f"track '{tid}': mkvextract produced no output")
                    continue
                try:
                    with out_wav.open("rb") as fp:
                        hdr = _read_wav_headers(fp)
                except (OSError, WavFormatError) as exc:
                    errors.append(f"track '{tid}': extracted track unreadable: {exc}")
                    continue
                if hdr["num_channels"] != entry["channels"]:
                    errors.append(
                        f"track '{tid}': extracted channels {hdr['num_channels']} "
                        f"!= manifest {entry['channels']}"
                    )
                if hdr["sample_rate"] != entry["sample_rate"]:
                    errors.append(
                        f"track '{tid}': extracted sample rate {hdr['sample_rate']} "
                        f"!= manifest {entry['sample_rate']}"
                    )
                if hdr["bit_depth"] != entry["bit_depth"]:
                    errors.append(
                        f"track '{tid}': extracted bit depth {hdr['bit_depth']} "
                        f"!= manifest {entry['bit_depth']}"
                    )
                digest = _hash_payload(out_wav, int(hdr["data_offset"]), int(hdr["data_size"]))
                if digest != entry["payload_sha256"]:
                    errors.append(
                        f"track '{tid}': payload SHA-256 mismatch after read-back "
                        "(archive is not sample-for-sample identical to the source)"
                    )
                block_align = int(hdr["block_align"] or 0)
                frames = int(hdr["data_size"]) // block_align if block_align > 0 else 0
                if frames != entry["frame_count"]:
                    errors.append(
                        f"track '{tid}': extracted frame count {frames} "
                        f"!= manifest {entry['frame_count']}"
                    )
        checks["payload_fidelity"] = "fail" if len(errors) > payload_errors_before else "pass"
    return errors, checks


# ---------------------------------------------------------------------------
# Creation
# ---------------------------------------------------------------------------


def _verify_source_fresh(src: SessionSource) -> tuple[dict[str, Any], str, int]:
    """Re-read one source and prove it still matches the reviewed plan.

    Shared by batch preflight (before any write) and the write-time gate in
    `_build_track_entry` (to catch changes during writing), so both gates
    verify the same facts: payload SHA-256, frame count, and the header format
    fields (sample rate, bit depth, sample format, channel count).

    Returns (parsed_header, payload_sha256, frame_count); raises
    SessionArchiveError with an actionable message on any mismatch.
    """
    path = src.path
    try:
        with path.open("rb") as fp:
            header = _read_wav_headers(fp)
    except (OSError, WavFormatError) as exc:
        raise SessionArchiveError(f"{src.filename}: cannot re-read source: {exc}") from exc
    digest = _hash_payload(path, int(header["data_offset"]), int(header["data_size"]))
    if digest != src.fingerprint_sha256:
        raise SessionArchiveError(
            f"{src.filename}: source audio changed since plan review (SHA-256 mismatch); "
            "re-run 'session create' to review a fresh plan"
        )
    block_align = int(header["block_align"] or 0)
    frames = int(header["data_size"]) // block_align if block_align > 0 else 0
    if frames != src.num_frames:
        raise SessionArchiveError(
            f"{src.filename}: source frame count changed since plan review "
            f"({frames} != {src.num_frames}); re-run 'session create'"
        )
    for field, fresh, claimed in (
        ("sample rate", int(header["sample_rate"]), src.sample_rate),
        ("bit depth", int(header["bit_depth"]), src.bit_depth),
        ("sample format", header["sample_format"], src.sample_format),
        ("channel count", int(header["num_channels"]), src.num_channels),
    ):
        if fresh != claimed:
            raise SessionArchiveError(
                f"{src.filename}: {field} changed since plan review "
                f"({fresh} != {claimed}); re-run 'session create'"
            )
    return header, digest, frames


def _build_track_entry(src: SessionSource) -> tuple[dict[str, Any], dict[str, Any]]:
    """Re-read one source at creation time, prove it matches the reviewed plan,
    and build its manifest track entry (without container UID fields yet).

    Returns (track_entry, parsed_header); the header drives the mux-ready copy.
    """
    path = src.path
    header, digest, frames = _verify_source_fresh(src)
    raw_chunks = _collect_raw_metadata_chunks(path, src.filename)
    entry = {
        "track_id": src.track_id,
        "logical_name": src.logical_name,
        "role": src.role,
        "track_numbers": list(src.track_numbers),
        "layout": src.layout,
        "channels": int(header["num_channels"]),
        "sample_rate": int(header["sample_rate"]),
        "bit_depth": int(header["bit_depth"]),
        "sample_format": header["sample_format"],
        "frame_count": frames,
        "payload_sha256": digest,
        "source_filename": src.filename,
        "bwf_time_reference": src.bwf_time_reference,
        "bwf_originator": src.bwf_originator,
        "metadata": _build_track_metadata(header, raw_chunks),
    }
    return entry, header


def _preflight_source_errors(src: SessionSource, project_id: str) -> list[str]:
    """Re-read one selected source and return error strings when it no longer
    matches the reviewed plan (stale or invalid selected input)."""
    try:
        _verify_source_fresh(src)
    except SessionArchiveError as exc:
        return [f"project '{project_id}': {exc}"]
    return []


def preflight_session_projects(projects: list[SessionProject]) -> list[str]:
    """Batch preflight (issue #7): validate every approved project before the
    first archive write. Returns human-readable error strings; when the list is
    non-empty the invocation must write no archives at all.

    Checks across the whole batch: required MKVToolNix tools are available
    (session archives are `.mka` only, never a silent fallback format), output
    paths are unique within the batch and collide with no existing file, and
    every selected source still matches the reviewed plan (fresh header read +
    payload SHA-256 + frame count + format fields).
    """
    errors: list[str] = []
    for tool in ("mkvmerge", "mkvextract"):
        try:
            _require_session_tool(tool)
        except SessionArchiveError as exc:
            errors.append(str(exc))
    seen_outputs: dict[Path, str] = {}
    for project in projects:
        target = project.output_path
        other = seen_outputs.get(target)
        if other is not None:
            errors.append(
                f"project '{project.project_id}': output path collides with project "
                f"'{other}': both target {target}"
            )
        else:
            seen_outputs[target] = project.project_id
        if target.exists():
            errors.append(
                f"project '{project.project_id}': refusing to overwrite existing "
                f"session archive: {target} (session archives are never overwritten; "
                "choose a fresh output directory)"
            )
        if not project.sources:
            errors.append(
                f"project '{project.project_id}' has no selected tracks to archive"
            )
            continue
        for src in project.sources:
            errors.extend(_preflight_source_errors(src, project.project_id))
    return errors


def _derive_active(peak_db: float | None, is_digital_zero: bool, threshold_db: float) -> bool:
    """Session active rule under a threshold (same rule as legacy `has_audio`:
    not digital-zero AND peak above threshold). A null peak (digital-zero
    tracks store null in the manifest) is never active. Single implementation
    shared by creation-time analysis, read-only inspection, and stem extraction."""
    return (
        peak_db is not None
        and (not is_digital_zero)
        and (float(peak_db) > threshold_db)
    )


def _select_tempo_source(
    project: SessionProject,
    entries: list[dict[str, Any]],
    actives: list[bool],
    threshold_db: float,
    tempo_track: int | None,
) -> tuple[int | None, str | None]:
    """Choose the logical track that drives cached tempo analysis.

    Returns (source_index, selection) where selection is "auto", "explicit",
    or None when no track qualifies (all-silent session). An explicit
    missing, ambiguous, or silent --tempo-track choice fails closed with an
    actionable error instead of silently falling back to another track.
    """
    sources = project.sources
    if tempo_track is not None:
        if tempo_track < 1:
            raise SessionArchiveError(
                f"project '{project.project_id}': --tempo-track must be a positive "
                f"integer (got {tempo_track})"
            )
        matches = [
            index
            for index, src in enumerate(sources)
            if src.role != "mix" and tempo_track in src.track_numbers
        ]
        if not matches:
            raise SessionArchiveError(
                f"project '{project.project_id}': --tempo-track {tempo_track} matches "
                "no non-MIX logical track in this session"
            )
        if len(matches) > 1:
            raise SessionArchiveError(
                f"project '{project.project_id}': --tempo-track {tempo_track} is "
                f"ambiguous (matches {len(matches)} logical tracks)"
            )
        index = matches[0]
        if not actives[index]:
            raise SessionArchiveError(
                f"project '{project.project_id}': --tempo-track {tempo_track} "
                f"(logical track '{entries[index]['track_id']}') is silent under the "
                f"creation threshold of {threshold_db:.1f} dBFS; choose an active "
                "track or lower --threshold-db"
            )
        return index, "explicit"
    # Automatic choice: the lowest-numbered active non-MIX logical track.
    best: tuple[int, int] | None = None
    for index, src in enumerate(sources):
        if src.role == "mix" or not actives[index] or not src.track_numbers:
            continue
        number = min(src.track_numbers)
        if best is None or number < best[0]:
            best = (number, index)
    if best is None:
        return None, None
    return best[1], "auto"


def _wav_analysis_kwargs(hdr: dict[str, Any]) -> dict[str, Any]:
    """Common keyword arguments for tempo/chroma analysis over one WAV header
    (single source of the header-derived kwarg shape)."""
    num_channels = int(hdr["num_channels"])
    return {
        "data_offset": int(hdr["data_offset"]),
        "data_size": int(hdr["data_size"]),
        "num_channels": num_channels,
        "sample_rate": int(hdr["sample_rate"]),
        "bit_depth": int(hdr["bit_depth"]),
        "active_channel_indices": list(range(num_channels)),
        "sample_format": str(hdr["sample_format"]),
    }


def _analyze_session_sources(
    project: SessionProject,
    entries: list[dict[str, Any]],
    *,
    threshold_db: float,
    tempo_track: int | None,
) -> dict[str, Any]:
    """Measure every source and compute the creation-time cached analysis.

    Per-track peak/RMS/digital-zero measurements are threshold-independent
    (stored at full precision so inspection classification stays consistent);
    the session BPM/key are computed under *threshold_db* because active-track
    selection depends on it, and are stored together with their settings.
    All-silent sessions stay valid with null BPM/key. Mutates *entries* with
    each track's `analysis` object and returns the top-level analysis dict.
    """
    sources = project.sources
    actives: list[bool] = []
    for src, entry in zip(sources, entries):
        peak_db, rms_db, is_zero = _measure_wav_track_levels(src.path)
        entry["analysis"] = {
            "peak_db": None if not math.isfinite(peak_db) else peak_db,
            "rms_db": None if not math.isfinite(rms_db) else rms_db,
            "is_digital_zero": bool(is_zero),
        }
        actives.append(_derive_active(peak_db, is_zero, threshold_db))

    tempo_index, selection = _select_tempo_source(
        project, entries, actives, threshold_db, tempo_track
    )
    bpm: float | None = None
    bpm_confidence = 0.0
    tempo_track_id: str | None = None
    if tempo_index is not None:
        src = sources[tempo_index]
        tempo_track_id = str(entries[tempo_index]["track_id"])
        try:
            with src.path.open("rb") as fp:
                hdr = _read_wav_headers(fp)
                detected_bpm, confidence = detect_audio_tempo(
                    fp, **_wav_analysis_kwargs(hdr)
                )
        except (OSError, WavFormatError) as exc:
            raise SessionArchiveError(
                f"{src.filename}: cannot run tempo analysis at creation time: {exc}"
            ) from exc
        if detected_bpm is not None and math.isfinite(detected_bpm) and detected_bpm > 0:
            bpm = float(detected_bpm)
            bpm_confidence = float(confidence)

    # Key analysis aggregates the chroma of every active non-MIX track (the
    # MIX master is excluded by default); silent tracks contribute nothing.
    chroma_total = [0.0] * 12
    chroma_seen = False
    for src, active in zip(sources, actives):
        if src.role == "mix" or not active:
            continue
        try:
            with src.path.open("rb") as fp:
                hdr = _read_wav_headers(fp)
                chroma = _compute_chroma(fp, **_wav_analysis_kwargs(hdr))
        except (OSError, WavFormatError) as exc:
            raise SessionArchiveError(
                f"{src.filename}: cannot run key analysis at creation time: {exc}"
            ) from exc
        if chroma is None:
            continue
        chroma_seen = True
        for bin_index in range(12):
            chroma_total[bin_index] += chroma[bin_index]
    key_root: str | None = None
    key_scale: str | None = None
    key_confidence = 0.0
    if chroma_seen:
        key_root, key_scale, key_confidence = _match_key_profile(chroma_total)

    return {
        "threshold_db": float(threshold_db),
        "tempo_track": tempo_track_id,
        "tempo_track_selection": selection,
        "bpm": bpm,
        "bpm_confidence": bpm_confidence,
        "key_root": key_root,
        "key_scale": key_scale,
        "key_confidence": float(key_confidence),
    }


def create_session_archive(
    project: SessionProject,
    *,
    on_stage: Callable[[str], None] | None = None,
    threshold_db: float = -70.0,
    tempo_track: int | None = None,
) -> Path:
    """Create one validated `.mka` session archive for an approved project.

    Atomic, never overwrites an existing output, never modifies sources, and
    discards all temporary output when any write or read-back validation fails.
    Returns the published archive path.

    *threshold_db* is the creation-time silence threshold: it classifies
    active tracks for the cached tempo/key analysis and is stored as the
    analysis settings label. *tempo_track* explicitly selects the recorder
    track number driving tempo analysis (default: lowest-numbered active
    non-MIX logical track); an explicit missing or silent choice fails
    creation actionably.
    """
    if not math.isfinite(threshold_db):
        raise SessionArchiveError(f"threshold_db must be finite (got {threshold_db}).")
    if not project.sources:
        raise SessionArchiveError(
            f"project '{project.project_id}' has no selected tracks to archive"
        )
    target = project.output_path
    if target.exists():
        raise SessionArchiveError(
            f"refusing to overwrite existing session archive: {target} "
            "(session archives are never overwritten; choose a fresh output directory)"
        )
    mkvmerge = _require_session_tool("mkvmerge")
    _require_session_tool("mkvextract")

    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{target.stem}_", dir=str(target.parent)))
    try:
        # Re-read sources and prove they still match the reviewed plan.
        built = [_build_track_entry(src) for src in project.sources]
        entries = [entry for entry, _header in built]

        # Uniform project-level format/timing (re-verified against fresh reads).
        rates = {e["sample_rate"] for e in entries}
        depths = {e["bit_depth"] for e in entries}
        formats = {e["sample_format"] for e in entries}
        frames = {e["frame_count"] for e in entries}
        time_refs = {e["bwf_time_reference"] for e in entries}
        if len(rates) > 1 or len(depths) > 1 or len(formats) > 1:
            raise SessionArchiveError(
                f"project '{project.project_id}': sources changed since plan review "
                "(sample rate/bit depth/format are no longer uniform)"
            )
        if len(frames) > 1:
            raise SessionArchiveError(
                f"project '{project.project_id}': sources changed since plan review "
                f"(frame counts are no longer equal: {sorted(frames)})"
            )
        # A time reference of 0 means the recorder left the field unset; it
        # counts as missing here exactly like the plan gates treat it.
        # Reviewed-plan rule (issue #6, kept explicit per review decision):
        # under the common-start override, unset (0/None) references are
        # excused and a mix of unset + present references is approvable — but
        # present references must still agree with each other (conflicting
        # present values are never excused).
        present_refs = {r for r in time_refs if r}
        if len(present_refs) > 1:
            # Conflicting timestamps are never excused, not even by the
            # reviewed-plan common-start override.
            raise SessionArchiveError(
                f"project '{project.project_id}': sources changed since plan review "
                f"(conflicting BWF time references: {sorted(present_refs)}); the "
                "common-start override cannot excuse conflicting timestamps"
            )
        if any(not r for r in time_refs) and not project.common_start_override:
            raise SessionArchiveError(
                f"project '{project.project_id}': sources changed since plan review "
                "(BWF time references are no longer uniform and present); re-run "
                "'session create --edit' to review an explicit common-start override"
            )

        # Creation-time cached analysis (issue #8): threshold-independent
        # per-track measurements plus session BPM/key under the creation
        # threshold. Runs before any mux write so an analysis failure (e.g. an
        # explicit silent --tempo-track) leaves no partial output.
        if on_stage:
            on_stage(
                f"Analyzing {len(entries)} track(s) for session archive "
                f"'{target.name}' (threshold {threshold_db:.1f} dBFS)..."
            )
        analysis = _analyze_session_sources(
            project, entries, threshold_db=threshold_db, tempo_track=tempo_track
        )

        # Pass 1: mux payload-faithful WAV copies (raw fmt + byte-exact data)
        # as individual real-channel-count PCM tracks. Metadata chunks stay out
        # of the mux input (mkvmerge rejects some recorder header layouts); they
        # are preserved raw in session.json instead.
        if on_stage:
            on_stage(
                f"Muxing {len(entries)} track(s) for session archive '{target.name}'..."
            )
        pass1 = staging / "audio.mka"
        cmd = [mkvmerge, "-o", str(pass1)]
        for (entry, header), src in zip(built, project.sources):
            mux_wav = staging / (
                sanitize_path_component(entry["track_id"], fallback="track") + ".wav"
            )
            _write_mux_ready_wav(src.path, header, mux_wav, src.filename)
            cmd += ["--track-name", f"0:{entry['track_id']}", str(mux_wav)]
        _backup._run_mkv_tool(cmd, "mkvmerge (session audio pass)")

        # Bind each logical track_id to its fresh, random container TrackUID.
        container_tracks = _identify_audio_tracks(pass1, mkvmerge)
        if len(container_tracks) != len(entries):
            raise SessionArchiveError(
                f"mkvmerge produced {len(container_tracks)} audio track(s) for "
                f"{len(entries)} source(s)"
            )
        by_name: dict[str, dict[str, Any]] = {}
        for track in container_tracks:
            props = track.get("properties") or {}
            name = props.get("track_name")
            uid = props.get("uid")
            if not isinstance(name, str) or not name:
                raise SessionArchiveError("mkvmerge returned a track without a track name")
            if not isinstance(uid, int) or isinstance(uid, bool) or uid <= 0:
                raise SessionArchiveError(
                    f"mkvmerge returned track {name!r} without a valid nonzero TrackUID"
                )
            if name in by_name:
                raise SessionArchiveError(f"duplicate container track name {name!r}")
            by_name[name] = track
        used_uids: set[int] = set()
        for entry in entries:
            track = by_name.get(entry["track_id"])
            if track is None:
                raise SessionArchiveError(
                    f"container track for logical track '{entry['track_id']}' not found "
                    "after muxing"
                )
            props = track.get("properties") or {}
            uid = int(props["uid"])
            if uid in used_uids:
                raise SessionArchiveError(f"duplicate container TrackUID {uid} after muxing")
            used_uids.add(uid)
            entry["container_track_uid"] = uid
            entry["container_track_number"] = int(props.get("number") or 0)

        # Versioned session.json manifest (legacy manifest.json is never written).
        if project.common_start_override:
            align_strategy = "common-start-override"
            align_time_ref = next(iter(present_refs)) if present_refs else None
            align_note = (
                "Every track starts at container timeline zero; the common start was "
                "asserted through the explicit reviewed-plan override. Per-track BWF "
                "time references are preserved as recorded (null where the recorder "
                "left them unset)."
            )
        else:
            align_strategy = "common-timeline-zero"
            align_time_ref = entries[0]["bwf_time_reference"]
            align_note = (
                "Every track starts at container timeline zero; the original BWF "
                "time reference is preserved here and per track."
            )
        manifest = {
            "schema": SESSION_ARCHIVE_SCHEMA,
            "schema_version": SESSION_ARCHIVE_SCHEMA_VERSION,
            "project_id": project.project_id,
            "prefix": project.prefix,
            "source_folder": str(project.folder),
            "created_by": "stlipseven session create",
            "sample_rate": entries[0]["sample_rate"],
            "bit_depth": entries[0]["bit_depth"],
            "sample_format": entries[0]["sample_format"],
            "frame_count": entries[0]["frame_count"],
            "alignment": {
                "strategy": align_strategy,
                "bwf_time_reference_samples": align_time_ref,
                "note": align_note,
            },
            "metadata_limit_bytes": SESSION_METADATA_LIMIT_BYTES,
            "analysis": analysis,
            "tracks": entries,
        }
        if project.originator_classification:
            # Audit record of the reviewer's explicit originator
            # reclassification (issue #6 review decision); optional additive
            # field, readers ignore it when absent.
            manifest["originator_classification"] = project.originator_classification
        _validate_session_manifest(manifest, source=f"{target.name} (pre-write)")
        manifest_path = staging / SESSION_MANIFEST_NAME
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        if manifest_path.stat().st_size > _MAX_SESSION_MANIFEST_BYTES:
            raise SessionArchiveError(
                f"session.json is {manifest_path.stat().st_size} bytes, exceeding the "
                f"{_MAX_SESSION_MANIFEST_BYTES}-byte attachment safety cap"
            )

        # Pass 2: remux with the manifest attached (TrackUIDs are preserved when
        # remuxing a Matroska input, so the manifest mapping stays current).
        if on_stage:
            on_stage(f"Attaching session manifest to '{target.name}'...")
        staged_archive = staging / "session.mka"
        _backup._run_mkv_tool(
            [
                mkvmerge,
                "-o",
                str(staged_archive),
                str(pass1),
                "--attachment-name",
                SESSION_MANIFEST_NAME,
                "--attachment-mime-type",
                "application/json",
                "--attach-file",
                str(manifest_path),
            ],
            "mkvmerge (session archive pass)",
        )
        if not staged_archive.is_file():
            raise SessionArchiveError("mkvmerge did not produce the session archive")

        # Full read-back validation before anything is published.
        if on_stage:
            on_stage(f"Verifying session archive '{target.name}' (read-back)...")
        errors, _checks = verify_session_archive(
            staged_archive, manifest, verify_payloads=True
        )
        if errors:
            raise SessionArchiveError(
                "session archive read-back validation failed; no archive written: "
                + "; ".join(errors)
            )

        # Publish atomically without clobbering an existing output (the helper
        # performs the atomic no-clobber check).
        _backup.publish_no_clobber(
            staged_archive,
            target,
            lambda p: SessionArchiveError(f"refusing to overwrite existing session archive: {p}"),
        )
        return target
    finally:
        shutil.rmtree(staging, ignore_errors=True)


# ---------------------------------------------------------------------------
# Read-only inspection
# ---------------------------------------------------------------------------


def _build_inspection_analysis(
    manifest: dict[str, Any], threshold_db: float | None
) -> dict[str, Any]:
    """Read-only inspection view of the cached creation-time analysis.

    Schema v3 manifests carry threshold-independent per-track measurements;
    each track's active/inactive state is derived here under the *current*
    threshold (default: the creation threshold) without re-reading audio.
    Older manifests report the cached analysis as unavailable. Cached BPM/key
    values are reported exactly as stored, labeled with their creation
    settings; inspection never re-analyzes or mutates them.
    """
    cached = manifest.get("analysis")
    if (
        int(manifest["schema_version"]) < _CACHED_ANALYSIS_MIN_SCHEMA_VERSION
        or not isinstance(cached, dict)
    ):
        return {
            "status": "unavailable",
            "reason": (
                f"session archive schema v{manifest['schema_version']} predates "
                "cached analysis; re-create the session archive with a current "
                "StlipSeven to store per-track measurements and BPM/key"
            ),
        }
    creation_threshold = float(cached["threshold_db"])
    current = creation_threshold if threshold_db is None else float(threshold_db)
    tracks: list[dict[str, Any]] = []
    for entry in manifest["tracks"]:
        track_analysis = entry.get("analysis") or {}
        peak = track_analysis.get("peak_db")
        is_zero = bool(track_analysis.get("is_digital_zero"))
        active = _derive_active(peak, is_zero, current)
        tracks.append(
            {
                "track_id": entry["track_id"],
                "peak_db": peak,
                "rms_db": track_analysis.get("rms_db"),
                "is_digital_zero": is_zero,
                "active": active,
            }
        )
    return {
        "status": "cached",
        "creation_threshold_db": creation_threshold,
        "current_threshold_db": current,
        "threshold_changed": current != creation_threshold,
        "tempo_track": cached.get("tempo_track"),
        "tempo_track_selection": cached.get("tempo_track_selection"),
        "bpm": cached.get("bpm"),
        "bpm_confidence": cached.get("bpm_confidence"),
        "key_root": cached.get("key_root"),
        "key_scale": cached.get("key_scale"),
        "key_confidence": cached.get("key_confidence"),
        "tracks": tracks,
    }


def inspect_session_archive(
    path: str | Path, *, threshold_db: float | None = None
) -> dict[str, Any] | None:
    """Return a read-only inspection report for a session archive, or None when
    *path* is not a session archive (no session.json attachment). The archive
    bytes and modification time are never touched.

    *threshold_db* is the current silence threshold used to derive per-track
    active/inactive states from the cached measurements (schema v3); it
    defaults to the creation threshold stored in the manifest.
    """
    if threshold_db is not None and not math.isfinite(threshold_db):
        raise SessionArchiveError(f"threshold_db must be finite (got {threshold_db}).")
    p = Path(path).expanduser()
    if not p.is_file():
        return None
    raw = _backup._read_mka_attachment(p, SESSION_MANIFEST_NAME)
    if raw is None:
        return None
    report: dict[str, Any] = {
        "archive_path": str(p.resolve()),
        "archive_size_bytes": p.stat().st_size,
        "schema": SESSION_ARCHIVE_SCHEMA,
        "valid": False,
        "errors": [],
        "validation": {},
        "manifest": None,
        "analysis": None,
    }
    try:
        manifest = _parse_session_manifest(raw, source=str(p))
    except SessionArchiveError as exc:
        report["errors"].append(str(exc))
        report["validation"]["manifest_schema"] = "fail"
        return report
    report["manifest"] = manifest
    report["project_id"] = manifest["project_id"]
    report["schema_version"] = manifest["schema_version"]
    report["analysis"] = _build_inspection_analysis(manifest, threshold_db)
    errors, checks = verify_session_archive(p, manifest, verify_payloads=False)
    report["errors"].extend(errors)
    report["validation"] = checks
    report["valid"] = not errors
    return report


# ---------------------------------------------------------------------------
# Restoration (issue #4, parent #1)
# ---------------------------------------------------------------------------

# Canonical write order for preserved raw metadata chunks in restored WAVs
# (derived from _PRESERVED_CHUNK_IDS so the two never drift apart).
_PRESERVED_CHUNK_ORDER: tuple[tuple[str, bytes], ...] = tuple(
    (name, chunk_id) for chunk_id, name in _PRESERVED_CHUNK_IDS.items()
)


@dataclass
class SessionRestoredTrack:
    """One logical track restored from a session archive as a separate WAV."""

    track_id: str
    logical_name: str
    source_filename: str
    restored_path: Path
    layout: str
    channels: int
    sample_rate: int
    bit_depth: int
    frame_count: int
    payload_sha256: str
    file_size_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "track_id": self.track_id,
            "logical_name": self.logical_name,
            "source_filename": self.source_filename,
            "restored_path": str(self.restored_path),
            "layout": self.layout,
            "channels": int(self.channels),
            "sample_rate": int(self.sample_rate),
            "bit_depth": int(self.bit_depth),
            "frame_count": int(self.frame_count),
            "payload_sha256": self.payload_sha256,
            "file_size_bytes": int(self.file_size_bytes),
        }


@dataclass
class SessionRestoreResult:
    """Result of restoring a session archive into separate per-track WAVs."""

    archive_path: Path
    output_dir: Path
    project_id: str
    tracks: list[SessionRestoredTrack]

    def to_dict(self) -> dict[str, Any]:
        return {
            "archive_path": str(self.archive_path),
            "output_dir": str(self.output_dir),
            "project_id": self.project_id,
            "backup_format": "mka",
            "track_count": len(self.tracks),
            "tracks": [t.to_dict() for t in self.tracks],
        }


def _restored_track_filename(entry: dict[str, Any]) -> str:
    """Sanitize one manifest source filename into a confined `.wav` leaf name."""
    fallback = sanitize_path_component(str(entry["track_id"]), fallback="track") + ".wav"
    name = sanitize_path_component(str(entry["source_filename"]), fallback=fallback)
    if not name.lower().endswith(".wav"):
        name = f"{name}.wav"
    return name


def _plan_session_restore_targets(
    manifest: dict[str, Any], dest_dir: Path
) -> list[tuple[dict[str, Any], Path]]:
    """Map every manifest track to a sanitized, confined, collision-free target.

    Unsafe source filenames are neutralized to a safe leaf inside `dest_dir`;
    two tracks mapping to the same name (case-insensitively) fail cleanly.
    """
    targets: list[tuple[dict[str, Any], Path]] = []
    seen: dict[str, str] = {}
    for entry in manifest["tracks"]:
        track_id = str(entry["track_id"])
        name = _restored_track_filename(entry)
        key = name.casefold()
        if key in seen:
            raise SessionArchiveError(
                f"tracks '{seen[key]}' and '{track_id}' both restore to the filename "
                f"'{name}'; rename the sources and re-create the session archive"
            )
        seen[key] = track_id
        target = dest_dir / name
        if target.parent != dest_dir or name in (".", ".."):
            raise SessionArchiveError(f"track '{track_id}': unsafe restored filename {name!r}")
        targets.append((entry, target))
    return targets


def _decode_manifest_metadata_chunks(entry: dict[str, Any]) -> dict[str, list[bytes]]:
    """Decode + validate the preserved raw metadata chunks of one manifest track.

    Returns raw chunk bytes (8-byte header + payload) keyed by normalized name,
    in manifest order. Corrupt base64, wrong chunk ids, or size-field mismatches
    fail with an actionable error instead of producing a broken WAV.
    """
    tid = str(entry["track_id"])
    metadata = entry.get("metadata")
    raw_meta = (metadata.get("raw") or {}) if isinstance(metadata, dict) else {}
    if not isinstance(raw_meta, dict):
        raise SessionArchiveError(f"track '{tid}': metadata.raw must be an object")
    decoded: dict[str, list[bytes]] = {}
    for name, expected_id in _PRESERVED_CHUNK_ORDER:
        encoded_list = raw_meta.get(name) or []
        if not isinstance(encoded_list, list):
            raise SessionArchiveError(f"track '{tid}': metadata.raw.{name} must be an array")
        for b64 in encoded_list:
            try:
                chunk = base64.b64decode(str(b64), validate=True)
            except Exception as exc:
                raise SessionArchiveError(
                    f"track '{tid}': preserved '{name}' metadata is not valid base64: {exc}"
                ) from exc
            if len(chunk) < 8 or chunk[:4] != expected_id:
                raise SessionArchiveError(
                    f"track '{tid}': preserved '{name}' metadata has an unexpected chunk id"
                )
            (declared,) = struct.unpack_from("<I", chunk, 4)
            if declared != len(chunk) - 8:
                raise SessionArchiveError(
                    f"track '{tid}': preserved '{name}' metadata chunk size field "
                    "does not match its bytes"
                )
            decoded.setdefault(name, []).append(chunk)
    return decoded


def _read_raw_preserved_chunks(path: Path, filename: str) -> dict[str, list[bytes]]:
    """Read the raw preserved chunk bytes (header + payload) from a WAV, in order."""
    collected: dict[str, list[bytes]] = {}
    with path.open("rb") as fp:
        for chunk_id, chunk_start, payload_size in _walk_riff_chunks(path, filename):
            normalized = _PRESERVED_CHUNK_IDS.get(chunk_id)
            if normalized is None:
                continue
            fp.seek(chunk_start)
            collected.setdefault(normalized, []).append(fp.read(8 + payload_size))
    return collected


def _restore_one_track(entry: dict[str, Any], extracted: Path, rebuilt: Path) -> None:
    """Verify one extracted container track against the manifest, then rebuild its
    restored WAV: extracted `fmt ` chunk + preserved raw metadata chunks + the
    byte-exact audio payload (canonical RIFF/WAVE, not the original container)."""
    tid = str(entry["track_id"])
    try:
        with extracted.open("rb") as fp:
            hdr = _read_wav_headers(fp)
    except (OSError, WavFormatError) as exc:
        raise SessionArchiveError(f"track '{tid}': extracted audio is unreadable: {exc}") from exc
    for header_key, manifest_key in (
        ("num_channels", "channels"),
        ("sample_rate", "sample_rate"),
        ("bit_depth", "bit_depth"),
        ("sample_format", "sample_format"),
    ):
        if hdr[header_key] != entry[manifest_key]:
            raise SessionArchiveError(
                f"track '{tid}': extracted {header_key} {hdr[header_key]!r} != manifest "
                f"{entry[manifest_key]!r} (the archive does not match its session.json)"
            )
    block_align = int(hdr["block_align"] or 0)
    data_size = int(hdr["data_size"])
    frames = data_size // block_align if block_align > 0 else 0
    if frames != int(entry["frame_count"]):
        raise SessionArchiveError(
            f"track '{tid}': extracted frame count {frames} != manifest "
            f"{entry['frame_count']} (the archive does not match its session.json)"
        )
    if _hash_payload(extracted, int(hdr["data_offset"]), data_size) != entry["payload_sha256"]:
        raise SessionArchiveError(
            f"track '{tid}': audio payload SHA-256 mismatch; the archive is corrupt "
            "or was modified after creation"
        )
    if data_size >= 0xFFFFFFFF:
        raise SessionArchiveError(
            f"track '{tid}': payload is too large for a RIFF/WAVE restore "
            "(RF64 output is not supported)"
        )

    # Raw `fmt ` chunk from the extracted track. mkvextract writes a JUNK chunk
    # before `fmt `, so chunks are always walked, never assumed at fixed offsets.
    fmt_raw: bytes | None = None
    for chunk_id, chunk_start, payload_size in _walk_riff_chunks(extracted, tid):
        if chunk_id == b"fmt ":
            with extracted.open("rb") as fp:
                fp.seek(chunk_start)
                fmt_raw = fp.read(8 + payload_size)
            break
    if fmt_raw is None:
        raise SessionArchiveError(f"track '{tid}': extracted track has no 'fmt ' chunk")

    metadata_by_name = _decode_manifest_metadata_chunks(entry)
    metadata_chunks = [
        chunk
        for name, _expected_id in _PRESERVED_CHUNK_ORDER
        for chunk in metadata_by_name.get(name, [])
    ]

    def _pad(chunk: bytes) -> bytes:
        """RIFF chunks are word-aligned: pad odd-sized chunks with one NUL byte."""
        return chunk + (b"\x00" if len(chunk) % 2 else b"")

    head_parts = [_pad(fmt_raw), *[_pad(c) for c in metadata_chunks]]
    data_offset = int(hdr["data_offset"])
    riff_size = 4 + sum(len(p) for p in head_parts) + 8 + data_size + (data_size & 1)
    with extracted.open("rb") as src_fp, rebuilt.open("wb") as out_fp:
        out_fp.write(struct.pack("<4sI4s", b"RIFF", riff_size, b"WAVE"))
        for part in head_parts:
            out_fp.write(part)
        out_fp.write(b"data" + struct.pack("<I", data_size))
        src_fp.seek(data_offset)
        remaining = data_size
        while remaining > 0:
            chunk = src_fp.read(min(_HASH_CHUNK_BYTES, remaining))
            if not chunk:
                raise SessionArchiveError(
                    f"track '{tid}': extracted payload ended early while restoring"
                )
            out_fp.write(chunk)
            remaining -= len(chunk)
        if data_size & 1:
            out_fp.write(b"\x00")

    # Independent re-verification of the rebuilt file: format, frame count,
    # sample-for-sample payload hash, and byte-identical preserved metadata.
    try:
        with rebuilt.open("rb") as fp:
            out_hdr = _read_wav_headers(fp)
    except (OSError, WavFormatError) as exc:
        raise SessionArchiveError(f"track '{tid}': restored WAV failed re-read: {exc}") from exc
    if (
        int(out_hdr["num_channels"]) != int(entry["channels"])
        or int(out_hdr["sample_rate"]) != int(entry["sample_rate"])
        or int(out_hdr["bit_depth"]) != int(entry["bit_depth"])
    ):
        raise SessionArchiveError(f"track '{tid}': restored WAV format mismatch")
    out_align = int(out_hdr["block_align"] or 0)
    out_frames = int(out_hdr["data_size"]) // out_align if out_align > 0 else 0
    if out_frames != int(entry["frame_count"]):
        raise SessionArchiveError(f"track '{tid}': restored WAV frame count mismatch")
    if (
        _hash_payload(rebuilt, int(out_hdr["data_offset"]), int(out_hdr["data_size"]))
        != entry["payload_sha256"]
    ):
        raise SessionArchiveError(f"track '{tid}': restored payload SHA-256 mismatch")
    found_raw = _read_raw_preserved_chunks(rebuilt, tid)
    for name, _expected_id in _PRESERVED_CHUNK_ORDER:
        if found_raw.get(name, []) != metadata_by_name.get(name, []):
            raise SessionArchiveError(
                f"track '{tid}': preserved '{name}' metadata did not round-trip byte-identically"
            )


def restore_session_archive(
    archive_path: str | Path,
    output_dir: str | Path | None = None,
    *,
    on_stage: Callable[[str], None] | None = None,
) -> SessionRestoreResult:
    """Restore a session archive as one separate source-like WAV per logical track.

    Content-dispatched by the `session.json` attachment (never suffix alone).
    Every manifest track is restored — including silent tracks and an archived
    MIX — with its real mono/stereo channel count; audio is never flattened,
    duplicated, or re-paired. Each restored WAV carries the extracted `fmt `
    chunk, the preserved raw `bext`/`cue `/`LIST`/`acid` chunks, and the
    byte-exact audio payload, verified sample-for-sample against the manifest
    SHA-256 and frame count before anything is published. The result is a
    canonical RIFF/WAVE container, not a byte-identical copy of the original
    recorder file; unknown chunks are not restored.

    The default destination is a new `<project>_restored/` directory next to
    the archive; an explicit directory is honored. Existing files are never
    overwritten, unsafe/colliding filenames fail cleanly, and any failure
    leaves no partial outputs. The archive and original sources are never
    modified.
    """
    p = Path(archive_path).expanduser()
    if not p.is_file():
        raise SessionArchiveError(f"Session archive not found: {p}")
    manifest = load_session_manifest(p)
    p = p.resolve()

    # Destination: a new <project>_restored/ dir by default; explicit dir honored.
    if output_dir is None:
        leaf = sanitize_path_component(str(manifest["project_id"]), fallback=p.stem)
        dest_dir = (p.parent / f"{leaf}_restored").resolve()
        if dest_dir.exists():
            raise SessionArchiveError(
                f"default restore directory already exists: {dest_dir} "
                "(session restores never overwrite; pass -o <dir> to choose a fresh destination)"
            )
    else:
        raw_out = Path(output_dir).expanduser()
        if raw_out.suffix.lower() == ".wav":
            raise SessionArchiveError(
                "session restore writes one WAV per logical track into a directory; "
                f"pass a directory path, not a .wav file: {output_dir}"
            )
        dest_dir = raw_out.resolve()
        if dest_dir.exists() and not dest_dir.is_dir():
            raise SessionArchiveError(f"restore destination is not a directory: {dest_dir}")

    entries = manifest["tracks"]
    targets = _plan_session_restore_targets(manifest, dest_dir)
    existing = [str(target) for _entry, target in targets if target.exists()]
    if existing:
        raise SessionArchiveError("refusing to overwrite existing file(s): " + ", ".join(existing))

    mkvmerge = _require_session_tool("mkvmerge")
    mkvextract = _require_session_tool("mkvextract")

    # Container cross-check (UID-based mapping) before touching any output.
    if on_stage:
        on_stage(f"Validating session archive '{p.name}'...")
    errors, _checks = verify_session_archive(p, manifest, verify_payloads=False)
    if errors:
        raise SessionArchiveError(
            "session archive failed validation; nothing restored: "
            + "; ".join(errors)
            + f" (run 'stlipseven inspect \"{p}\"' for the full report)"
        )

    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{dest_dir.name}_restore_", dir=str(dest_dir.parent)))
    moved: list[Path] = []
    created_dest = False
    try:
        # Map manifest tracks to container tracks by TrackUID (never position/name).
        by_uid: dict[int, dict[str, Any]] = {}
        for track in _identify_audio_tracks(p, mkvmerge):
            props = track.get("properties") or {}
            uid = props.get("uid")
            if isinstance(uid, int) and not isinstance(uid, bool) and uid > 0:
                by_uid[uid] = track

        # Extract every track in one mkvextract session (integer PCM only in v1).
        if on_stage:
            on_stage(f"Extracting {len(entries)} track(s) from '{p.name}'...")
        plan: list[tuple[dict[str, Any], Path, Path, Path]] = []  # entry, extracted, rebuilt, target
        cmd = [mkvextract, str(p), "tracks"]
        for index, (entry, target) in enumerate(targets):
            container = by_uid.get(entry["container_track_uid"])
            if container is None:
                raise SessionArchiveError(
                    f"track '{entry['track_id']}': container TrackUID "
                    f"{entry['container_track_uid']} not found in '{p.name}'"
                )
            extracted = staging / f"extracted_{index}.wav"
            rebuilt = staging / f"restored_{index}.wav"
            raw_id = container.get("id")
            if not isinstance(raw_id, int) or isinstance(raw_id, bool) or raw_id < 0:
                raise SessionArchiveError(
                    f"track '{entry['track_id']}': container track matched by TrackUID "
                    f"{entry['container_track_uid']} has no valid track id"
                )
            plan.append((entry, extracted, rebuilt, target))
            cmd.append(f"{raw_id}:{extracted}")
        _backup._run_mkv_tool(cmd, "mkvextract (session restore)")

        for index, (entry, extracted, rebuilt, _target) in enumerate(plan):
            if on_stage:
                on_stage(f"Restoring '{entry['logical_name']}' [{index + 1}/{len(plan)}]...")
            if not extracted.is_file():
                raise SessionArchiveError(f"track '{entry['track_id']}': mkvextract produced no output")
            _restore_one_track(entry, extracted, rebuilt)

        # Publish: no-clobber, all-or-nothing (rolled back on any failure).
        if on_stage:
            on_stage(f"Publishing {len(plan)} restored track(s) to '{dest_dir}'...")
        if output_dir is None and dest_dir.exists():
            raise SessionArchiveError(f"default restore directory appeared during restore: {dest_dir}")
        for _entry, _extracted, _rebuilt, target in plan:
            if target.exists():
                raise SessionArchiveError(f"refusing to overwrite existing file: {target}")
        created_dest = not dest_dir.exists()
        dest_dir.mkdir(parents=True, exist_ok=True)
        for _entry, _extracted, rebuilt, target in plan:
            _backup.publish_no_clobber(rebuilt, target, _overwrite_error)
            moved.append(target)

        restored = [
            SessionRestoredTrack(
                track_id=str(entry["track_id"]),
                logical_name=str(entry["logical_name"]),
                source_filename=str(entry["source_filename"]),
                restored_path=target,
                layout=str(entry["layout"]),
                channels=int(entry["channels"]),
                sample_rate=int(entry["sample_rate"]),
                bit_depth=int(entry["bit_depth"]),
                frame_count=int(entry["frame_count"]),
                payload_sha256=str(entry["payload_sha256"]),
                file_size_bytes=target.stat().st_size,
            )
            for entry, _extracted, _rebuilt, target in plan
        ]
        return SessionRestoreResult(
            archive_path=p,
            output_dir=dest_dir,
            project_id=str(manifest["project_id"]),
            tracks=restored,
        )
    except Exception:
        # No partial final outputs: roll back anything already published.
        for path in moved:
            path.unlink(missing_ok=True)
        if created_dest:
            try:
                dest_dir.rmdir()
            except OSError:
                pass
        raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)


# ---------------------------------------------------------------------------
# Session stem extraction with a versioned sidecar (issue #5)
# ---------------------------------------------------------------------------


@dataclass
class SessionStemTrack:
    """One extracted session stem: sample-exact, real mono/stereo layout."""

    track_id: str
    logical_name: str
    filename: str
    stem_path: Path
    layout: str
    channels: int
    sample_rate: int
    bit_depth: int
    frame_count: int
    peak_db: float
    rms_db: float
    is_digital_zero: bool
    active: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "track_id": self.track_id,
            "logical_name": self.logical_name,
            "filename": self.filename,
            "stem_path": str(self.stem_path),
            "layout": self.layout,
            "channels": int(self.channels),
            "sample_rate": int(self.sample_rate),
            "bit_depth": int(self.bit_depth),
            "frame_count": int(self.frame_count),
            "peak_db": _dbfs_or_none(self.peak_db),
            "rms_db": _dbfs_or_none(self.rms_db),
            "is_digital_zero": bool(self.is_digital_zero),
            "active": bool(self.active),
        }


@dataclass
class SessionExtractResult:
    """Result of extracting session stems plus the versioned stems.json sidecar."""

    archive_path: Path
    output_dir: Path
    project_id: str
    project_name: str
    sidecar_path: Path
    threshold_db: float
    active_only: bool
    tracks: list[SessionStemTrack]

    def to_dict(self) -> dict[str, Any]:
        return {
            "archive_path": str(self.archive_path),
            "output_dir": str(self.output_dir),
            "project_id": self.project_id,
            "project_name": self.project_name,
            "sidecar_path": str(self.sidecar_path),
            "threshold_db": round(float(self.threshold_db), 2),
            "active_only": bool(self.active_only),
            "track_count": len(self.tracks),
            "tracks": [t.to_dict() for t in self.tracks],
        }


def _dbfs_or_none(value: float) -> float | None:
    """JSON-safe dBFS value: non-finite (digital zero) becomes null."""
    return None if not math.isfinite(value) else round(float(value), 2)


def _measure_wav_track_levels(path: Path) -> tuple[float, float, bool]:
    """Streaming (peak_db, rms_db, is_digital_zero) across ALL channels of a WAV.

    Reuses the same per-channel stats helpers as legacy stereo-pair analysis,
    so the session active rule (not digital-zero AND peak above threshold)
    matches the legacy `has_audio` rule exactly, generalized to N channels.
    """
    try:
        with path.open("rb") as fp:
            hdr = _read_wav_headers(fp)
    except (OSError, WavFormatError) as exc:
        raise SessionArchiveError(f"cannot measure track '{path.name}': {exc}") from exc
    num_channels = int(hdr["num_channels"])
    bit_depth = int(hdr["bit_depth"])
    sample_format = str(hdr["sample_format"])
    block_align = int(hdr["block_align"] or 0)
    data_offset = int(hdr["data_offset"])
    data_size = int(hdr["data_size"])
    if num_channels <= 0 or block_align <= 0:
        raise SessionArchiveError(f"track '{path.name}' has an invalid format block")
    sampwidth = bit_depth // 8
    total_frames = data_size // block_align
    chunk_frames = max(1, _HASH_CHUNK_BYTES // block_align)

    peak = 0.0
    sum_sq = 0.0
    all_zero = True
    with path.open("rb") as fp:
        fp.seek(data_offset)
        frames_left = total_frames
        while frames_left > 0:
            n = min(chunk_frames, frames_left)
            buf = fp.read(n * block_align)
            if len(buf) != n * block_align:
                raise SessionArchiveError(
                    f"track '{path.name}' payload ended early while measuring"
                )
            mv = memoryview(buf)
            for ch in range(num_channels):
                ch_bytes = _extract_channel_bytes(mv, ch, num_channels, sampwidth, n)
                pk, sq, z = _channel_stats_from_bytes(ch_bytes, bit_depth, sample_format, n)
                if pk > peak:
                    peak = pk
                sum_sq += sq
                if not z:
                    all_zero = False
            frames_left -= n

    peak_db = _linear_to_dbfs(peak)
    if total_frames > 0 and not all_zero:
        rms_db = _linear_to_dbfs(math.sqrt(sum_sq / (num_channels * total_frames)))
    else:
        rms_db = float("-inf")
    return peak_db, rms_db, all_zero


def _session_stem_filename(entry: dict[str, Any]) -> str:
    """Sanitize one manifest logical name into a confined `.wav` leaf name."""
    fallback = sanitize_path_component(str(entry["track_id"]), fallback="track") + ".wav"
    name = sanitize_path_component(str(entry["logical_name"]), fallback=fallback)
    if not name.lower().endswith(".wav"):
        name = f"{name}.wav"
    return name


def _plan_session_stem_targets(
    manifest: dict[str, Any], dest_dir: Path
) -> list[tuple[dict[str, Any], Path]]:
    """Map every manifest track to a sanitized, confined, collision-free stem target.

    Stems are named from logical track names (never source filenames); unsafe
    names are neutralized to a safe leaf inside `dest_dir` and two tracks
    mapping to the same name (case-insensitively) fail cleanly.
    """
    targets: list[tuple[dict[str, Any], Path]] = []
    seen: dict[str, str] = {}
    for entry in manifest["tracks"]:
        track_id = str(entry["track_id"])
        name = _session_stem_filename(entry)
        key = name.casefold()
        if key in seen:
            raise SessionArchiveError(
                f"tracks '{seen[key]}' and '{track_id}' both map to the stem filename "
                f"'{name}'; rename the logical tracks and re-create the session archive"
            )
        seen[key] = track_id
        target = dest_dir / name
        if target.parent != dest_dir or name in (".", ".."):
            raise SessionArchiveError(f"track '{track_id}': unsafe stem filename {name!r}")
        targets.append((entry, target))
    return targets


@dataclass
class _StemPlanItem:
    """One manifest track mapped to its stem target, restored WAV, and measured levels."""

    entry: dict[str, Any]
    target: Path
    restored_path: Path
    peak_db: float
    rms_db: float
    is_digital_zero: bool
    active: bool

    @property
    def track_id(self) -> str:
        return str(self.entry["track_id"])

    def to_sidecar_entry(self, extracted: bool) -> dict[str, Any]:
        """Sidecar track record: identity, layout, levels, active state, extraction."""
        entry = self.entry
        return {
            "track_id": self.track_id,
            "logical_name": str(entry["logical_name"]),
            "layout": str(entry["layout"]),
            "channels": int(entry["channels"]),
            "sample_rate": int(entry["sample_rate"]),
            "bit_depth": int(entry["bit_depth"]),
            "frame_count": int(entry["frame_count"]),
            "peak_db": _dbfs_or_none(self.peak_db),
            "rms_db": _dbfs_or_none(self.rms_db),
            "is_digital_zero": bool(self.is_digital_zero),
            "active": bool(self.active),
            "extracted": extracted,
            "filename": self.target.name if extracted else None,
        }

    def to_stem_track(self) -> SessionStemTrack:
        entry = self.entry
        return SessionStemTrack(
            track_id=self.track_id,
            logical_name=str(entry["logical_name"]),
            filename=self.target.name,
            stem_path=self.target,
            layout=str(entry["layout"]),
            channels=int(entry["channels"]),
            sample_rate=int(entry["sample_rate"]),
            bit_depth=int(entry["bit_depth"]),
            frame_count=int(entry["frame_count"]),
            peak_db=self.peak_db,
            rms_db=self.rms_db,
            is_digital_zero=self.is_digital_zero,
            active=self.active,
        )


def _publish_sidecar_no_clobber(path: Path, payload: dict[str, Any]) -> None:
    """Publish stems.json atomically and no-clobber (hard link + checked rename fallback)."""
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
        _backup.publish_no_clobber(tmp_path, path, _overwrite_error)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def extract_session_stems_with_sidecar(
    archive_path: str | Path,
    output_dir: str | Path,
    *,
    project_name: str | None = None,
    threshold_db: float = -70.0,
    active_only: bool = False,
    on_stage: Callable[[str], None] | None = None,
) -> SessionExtractResult:
    """Extract every logical track of a session archive as sample-exact stems
    plus an explicitly versioned, session-aware `stems.json` sidecar.

    Content-dispatched by the `session.json` attachment (never suffix alone).
    Every archived track is included by default — silent tracks and an archived
    MIX included, mono never duplicated into stereo, unrelated channels never
    paired. Active-only filtering happens only when explicitly requested
    (`active_only=True`); each sidecar track records its active/inactive state,
    derived at extraction time under `threshold_db` with the same rule as
    legacy analysis (not digital-zero AND peak above threshold). Explicit
    active-only extraction from an all-silent session fails cleanly rather than
    claiming success. Stems are named from sanitized logical track names and
    confined to the destination; each stem's audio payload is verified
    sample-for-sample against the manifest SHA-256 (via the restore machinery)
    before anything is published. The sidecar (schema `stlipseven.stems`
    version 2, kind `session`) identifies the source session, stable logical
    track IDs, filenames, channel layouts, and active states, and is never
    labeled as compatible with the legacy roughcut consumer. Existing outputs
    are never overwritten, any failure leaves no partial outputs, and the
    source archive and original sources are never modified.
    """
    p = Path(archive_path).expanduser()
    if not p.is_file():
        raise SessionArchiveError(f"Session archive not found: {p}")
    manifest = load_session_manifest(p)
    p = p.resolve()
    if not math.isfinite(threshold_db):
        raise SessionArchiveError(f"threshold_db must be finite (got {threshold_db}).")

    out_root = Path(output_dir).expanduser().resolve()
    raw_name = (project_name or "").strip() or str(manifest["project_id"])
    resolved_name = sanitize_path_component(raw_name, fallback=p.stem)
    session_dir = out_root / resolved_name
    if session_dir == p.parent:
        session_dir = out_root / f"{resolved_name}_stems"

    targets = _plan_session_stem_targets(manifest, session_dir)
    sidecar_path = session_dir / "stems.json"
    existing = [str(target) for _entry, target in targets if target.exists()]
    if sidecar_path.exists():
        existing.append(str(sidecar_path))
    if existing:
        raise SessionArchiveError(
            "refusing to overwrite existing file(s): " + ", ".join(existing)
        )

    # Track destination ancestors we create so a clean failure removes them.
    created_ancestors: list[Path] = []
    probe = out_root
    while not probe.exists() and probe.parent != probe:
        created_ancestors.append(probe)
        probe = probe.parent
    out_root.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".stlipseven_stems_", dir=str(out_root)))
    published: list[Path] = []
    created_dir = False
    try:
        # Restore every track into staging: full container cross-check plus
        # per-track sample-for-sample payload verification happens inside.
        if on_stage:
            on_stage(f"Verifying and restoring {len(targets)} track(s) from '{p.name}'...")
        restore = restore_session_archive(p, staging, on_stage=on_stage)
        restored_by_id = {t.track_id: t for t in restore.tracks}

        # Measure every track and derive its active state under the threshold.
        plan: list[_StemPlanItem] = []
        for entry, target in targets:
            tid = str(entry["track_id"])
            restored = restored_by_id.get(tid)
            if restored is None:
                raise SessionArchiveError(f"track '{tid}': missing from restore result")
            peak_db, rms_db, is_zero = _measure_wav_track_levels(restored.restored_path)
            plan.append(
                _StemPlanItem(
                    entry=entry,
                    target=target,
                    restored_path=restored.restored_path,
                    peak_db=peak_db,
                    rms_db=rms_db,
                    is_digital_zero=is_zero,
                    active=_derive_active(peak_db, is_zero, threshold_db),
                )
            )

        included = [item for item in plan if item.active or not active_only]
        if active_only and not included:
            raise SessionArchiveError(
                f"all {len(plan)} track(s) in session archive '{p.name}' are silent under "
                f"the current threshold of {threshold_db:.1f} dBFS; nothing extracted. "
                "Run without --active-only to preserve the complete session, or lower "
                "--threshold-db."
            )

        # Publish stems (no-clobber, all-or-nothing) + the sidecar.
        if on_stage:
            on_stage(f"Publishing {len(included)} stem(s) to '{session_dir}'...")
        created_dir = not session_dir.exists()
        session_dir.mkdir(parents=True, exist_ok=True)
        for item in included:
            target = item.target
            _backup.publish_no_clobber(item.restored_path, target, _overwrite_error)
            published.append(target)

        included_ids = {item.track_id for item in included}
        sidecar_payload: dict[str, Any] = {
            "schema": SESSION_STEMS_SCHEMA,
            "schema_version": SESSION_STEMS_SCHEMA_VERSION,
            "kind": "session",
            "created_by": "stlipseven extract",
            "project_name": resolved_name,
            "source_session": {
                "archive_path": str(p),
                "archive_filename": p.name,
                "project_id": str(manifest["project_id"]),
                "session_schema": str(manifest["schema"]),
                "session_schema_version": int(manifest["schema_version"]),
                "sample_rate": int(manifest["sample_rate"]),
                "bit_depth": int(manifest["bit_depth"]),
                "frame_count": int(manifest["frame_count"]),
            },
            "active_threshold_db": round(float(threshold_db), 2),
            "active_only": bool(active_only),
            "legacy_roughcut_compatible": False,
            "tracks": [
                item.to_sidecar_entry(item.track_id in included_ids) for item in plan
            ],
        }
        _publish_sidecar_no_clobber(sidecar_path, sidecar_payload)
        published.append(sidecar_path)

        stems = [item.to_stem_track() for item in included]
        return SessionExtractResult(
            archive_path=p,
            output_dir=session_dir,
            project_id=str(manifest["project_id"]),
            project_name=resolved_name,
            sidecar_path=sidecar_path,
            threshold_db=float(threshold_db),
            active_only=bool(active_only),
            tracks=stems,
        )
    except Exception:
        # No partial final outputs: roll back anything already published.
        for path in published:
            path.unlink(missing_ok=True)
        shutil.rmtree(staging, ignore_errors=True)  # before rmdir: staging lives in out_root
        if created_dir:
            try:
                session_dir.rmdir()
            except OSError:
                pass
        for dirpath in created_ancestors:  # deepest first; only empty dirs are removed
            try:
                dirpath.rmdir()
            except OSError:
                break
        raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)
