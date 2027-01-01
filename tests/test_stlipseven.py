# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""Comprehensive unit and integration tests for StlipSeven."""

from __future__ import annotations

import base64
import contextlib
import errno
import gzip
import hashlib
import io
import json
import math
import os
import plistlib
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import NamedTuple
from unittest import mock

from stlipseven.audio import (
    _write_stereo_wav_header,
    analyze_wav_file,
    extract_stereo_stems,
    generate_demo_tp7_wav,
)
from stlipseven.backup import (
    BackupError,
    _read_mka_attachment,
    backup_wav_file,
    default_backup_format,
    extract_stems_from_tp7_backup,
    is_mka_supported,
    load_analysis_from_tp7_backup,
    publish_no_clobber,
    resolve_backup_path,
    restore_backup,
)
from stlipseven.cli import main as cli_main
from stlipseven.core import (
    NoActiveAudioTracksError,
    analyze_tp7_wav,
    create_projects_from_tp7,
    create_projects_from_wav,
)
from stlipseven.models import (
    BackupResult,
    ProjectConfig,
    TP7DeviceFile,
    cancellation_requested,
    sanitize_path_component,
    sanitize_xml_text,
)
from stlipseven.mtp import (
    TP7MtpError,
    backup_tp7_recordings,
    download_tp7_wav,
    list_tp7_wav_files,
    parse_mtp_files_output,
    parse_mtp_folders_output,
    select_tp7_file,
    select_tp7_files,
)

# ---------------------------------------------------------------------------
# Synthetic X8 session fixtures (issue #2). Independent mono/stereo WAVs with a
# BWF bext chunk so discovery can validate originator + time reference.
# ---------------------------------------------------------------------------

_X8_ORIGINATOR = "TASCAM X8"
_X8_TIME_REF = 881600796


def _bext_chunk(
    originator: str,
    time_ref: int | None,
    description: str = "",
    *,
    umid: bytes | None = None,
    coding_history: str = "",
) -> bytes:
    """Build a BWF bext chunk matching audio._parse_bext_chunk layout.

    With `umid`/`coding_history`, extends the fixed 602-byte body with a
    version-2 UMID (offset 348) and trailing coding history text.
    """
    body = bytearray(602)

    def _put(offset: int, length: int, text: str) -> None:
        raw = text.encode("utf-8")[:length]
        body[offset : offset + len(raw)] = raw

    _put(0, 256, description)
    _put(256, 32, originator)
    _put(320, 10, "2026-09-24")
    _put(330, 8, "12:00:00")
    if time_ref is not None:
        struct.pack_into("<I", body, 338, time_ref & 0xFFFFFFFF)
        struct.pack_into("<I", body, 342, (time_ref >> 32) & 0xFFFFFFFF)
    struct.pack_into("<H", body, 346, 2)  # bext version
    if umid is not None:
        body[348 : 348 + min(len(umid), 64)] = umid[:64]
    if coding_history:
        body.extend(coding_history.encode("utf-8"))
    return b"bext" + struct.pack("<I", len(body)) + bytes(body)


def _write_test_wav(
    path: Path,
    channels: int,
    *,
    sample_rate: int = 44100,
    bit_depth: int = 24,
    frames: int = 1000,
    originator: str | None = _X8_ORIGINATOR,
    time_ref: int | None = _X8_TIME_REF,
    silent: bool = False,
    float_fmt: bool = False,
    rf64: bool = False,
    write_bext: bool = True,
    umid: bytes | None = None,
    coding_history: str = "",
    cue_markers: list[tuple[int, int, str]] | None = None,
    bpm: float | None = None,
    acid_root_midi: int = 48,
    extra_chunks: tuple[bytes, ...] = (),
) -> Path:
    """Write a deterministic synthetic test WAV (optionally BWF/RF64/float).

    `cue_markers` is a list of (cue_id, sample_offset, label); `bpm` adds an
    ACID tempo chunk; `extra_chunks` appends raw pre-built RIFF chunks before
    the data chunk (used for metadata-limit fixtures).
    """
    sampwidth = bit_depth // 8
    block_align = channels * sampwidth
    byte_rate = sample_rate * block_align
    data_size = frames * block_align
    audio_fmt = 0x0003 if float_fmt else 0x0001
    fmt = struct.pack(
        "<HHIIHH", audio_fmt, channels, sample_rate, byte_rate, block_align, bit_depth
    )
    if silent:
        payload = b"\x00" * data_size
    else:
        payload = bytes((i * 7 + 3) % 251 + 1 for i in range(data_size))
    bext = (
        _bext_chunk(originator or "", time_ref, umid=umid, coding_history=coding_history)
        if write_bext
        else b""
    )
    extra_list: list[bytes] = []
    if cue_markers:
        cue_payload = struct.pack("<I", len(cue_markers))
        adtl_subs = b""
        for cue_id, sample_offset, label in cue_markers:
            cue_payload += struct.pack(
                "<IIIIII",
                cue_id,
                sample_offset,
                int.from_bytes(b"data", "little"),
                0,
                0,
                sample_offset,
            )
            if label:
                lbl = label.encode("utf-8") + b"\x00"
                sub = struct.pack("<4sII", b"labl", 4 + len(lbl), cue_id) + lbl
                if len(sub) % 2:
                    sub += b"\x00"
                adtl_subs += sub
        extra_list.append(b"cue " + struct.pack("<I", len(cue_payload)) + cue_payload)
        if adtl_subs:
            adtl_body = b"adtl" + adtl_subs
            extra_list.append(b"LIST" + struct.pack("<I", len(adtl_body)) + adtl_body)
    if bpm is not None:
        acid_payload = struct.pack(
            "<IHHfIHHf", 1, acid_root_midi, 0, 0.0, 0, 4, 4, float(bpm)
        )
        extra_list.append(b"acid" + struct.pack("<I", len(acid_payload)) + acid_payload)
    extra_list.extend(extra_chunks)

    def _pad(chunk: bytes) -> bytes:
        """RIFF chunks are word-aligned: pad odd-sized chunks with one NUL byte."""
        return chunk + (b"\x00" if len(chunk) % 2 else b"")

    fmt_chunk = b"fmt " + struct.pack("<I", 16) + fmt
    if rf64:
        data_chunk = b"data" + struct.pack("<I", 0xFFFFFFFF) + payload
        parts = [fmt_chunk, bext, *extra_list, data_chunk]
        body_len = 8 + 28 + sum(len(_pad(c)) for c in parts if c)
        riff_size = 4 + body_len
        ds64 = struct.pack("<QQQ", riff_size, data_size, frames) + b"\x00" * 4
        header = struct.pack("<4sI4s", b"RF64", 0xFFFFFFFF, b"WAVE")
        header += b"ds64" + struct.pack("<I", 28) + ds64
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(header + b"".join(_pad(c) for c in parts if c))
        return path
    data_chunk = b"data" + struct.pack("<I", data_size) + payload
    parts = [fmt_chunk, bext, *extra_list, data_chunk]
    body = b"".join(_pad(c) for c in parts if c)
    header = struct.pack("<4sI4s", b"RIFF", 4 + len(body), b"WAVE")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + body)
    return path


# Synthetic musical X8 fixtures (issue #8). 4.5 s at 44.1 kHz/16-bit: long
# enough for tempo (>= 4 s) and key (>= 2 s) detection, short enough to keep
# the suite fast. All files in one project must share the frame count.
_SYNTH_SAMPLE_RATE = 44100
_SYNTH_FRAMES = int(44100 * 4.5)
_SYNTH_CACHE: dict[tuple, bytes] = {}


def _synth_payload(
    mode: str,
    channels: int,
    *,
    bpm: float = 120.0,
    midi_notes: tuple[int, ...] = (60, 64, 67),
    amplitude: float = 0.3,
    frames: int = _SYNTH_FRAMES,
    sample_rate: int = _SYNTH_SAMPLE_RATE,
    bit_depth: int = 16,
) -> bytes:
    """Deterministic musical payload (cached): "click" bursts every 60/bpm
    seconds (detected BPM == bpm), "tone" sustained sines at the MIDI notes
    (a major triad detects as its root major), "silent" exact digital zero."""
    key = (mode, channels, bpm, midi_notes, amplitude, frames, sample_rate, bit_depth)
    cached = _SYNTH_CACHE.get(key)
    if cached is not None:
        return cached
    sampwidth = bit_depth // 8
    full_scale = float(1 << (bit_depth - 1))
    limit_lo, limit_hi = -(1 << (bit_depth - 1)), (1 << (bit_depth - 1)) - 1
    freqs = [440.0 * 2.0 ** ((m - 69) / 12.0) for m in midi_notes]
    click_interval = max(1, int(round(60.0 / bpm * sample_rate)))
    click_len = int(0.010 * sample_rate)
    samples = bytearray()
    for i in range(frames):
        if mode == "silent":
            value = 0.0
        elif mode == "click":
            pos = i % click_interval
            value = (
                amplitude
                * math.sin(2.0 * math.pi * 2000.0 * pos / sample_rate)
                * math.exp(-pos / (0.002 * sample_rate))
                if pos < click_len
                else 0.0
            )
        elif mode == "tone":
            value = (amplitude / len(freqs)) * sum(
                math.sin(2.0 * math.pi * f * i / sample_rate) for f in freqs
            )
        else:
            raise ValueError(f"unknown synth mode {mode!r}")
        sample = max(limit_lo, min(limit_hi, int(round(value * full_scale))))
        samples += sample.to_bytes(sampwidth, "little", signed=True) * channels
    payload = bytes(samples)
    _SYNTH_CACHE[key] = payload
    return payload


def _write_x8_synth_wav(
    path: Path,
    channels: int,
    *,
    mode: str,
    bpm: float = 120.0,
    midi_notes: tuple[int, ...] = (60, 64, 67),
    amplitude: float = 0.3,
    frames: int = _SYNTH_FRAMES,
) -> Path:
    """Write a synthetic X8 WAV (BWF bext + musical payload) for analysis tests."""
    sample_rate = _SYNTH_SAMPLE_RATE
    bit_depth = 16
    payload = _synth_payload(
        mode,
        channels,
        bpm=bpm,
        midi_notes=midi_notes,
        amplitude=amplitude,
        frames=frames,
        sample_rate=sample_rate,
        bit_depth=bit_depth,
    )
    block_align = channels * (bit_depth // 8)
    fmt = struct.pack(
        "<HHIIHH", 1, channels, sample_rate, sample_rate * block_align, block_align, bit_depth
    )
    fmt_chunk = b"fmt " + struct.pack("<I", 16) + fmt
    bext = _bext_chunk(_X8_ORIGINATOR, _X8_TIME_REF)
    data_chunk = b"data" + struct.pack("<I", len(payload)) + payload
    body = fmt_chunk + bext + data_chunk
    header = struct.pack("<4sI4s", b"RIFF", 4 + len(body), b"WAVE")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + body)
    return path


def _wav_payload_bytes(path: Path) -> bytes:
    """Test-side independent RIFF walk: return the data chunk payload bytes.

    Used to derive expected payload hashes and prove sample-for-sample fidelity
    without reusing any StlipSeven parsing code.
    """
    raw = path.read_bytes()
    pos = 12
    while pos + 8 <= len(raw):
        cid, csize = struct.unpack_from("<4sI", raw, pos)
        if cid == b"data":
            return raw[pos + 8 : pos + 8 + csize]
        pos += 8 + csize + (csize & 1)
    return b""


def _wav_fmt_fields(path: Path) -> tuple[int, int, int]:
    """Test-side independent RIFF walk: return (channels, sample_rate, bit_depth)."""
    raw = path.read_bytes()
    pos = 12
    while pos + 8 <= len(raw):
        cid, csize = struct.unpack_from("<4sI", raw, pos)
        if cid == b"fmt ":
            _fmt, channels, rate, _byte_rate, _align, bits = struct.unpack_from(
                "<HHIIHH", raw, pos + 8
            )
            return channels, rate, bits
        pos += 8 + csize + (csize & 1)
    raise AssertionError(f"no 'fmt ' chunk in {path}")


def _wav_raw_metadata_chunks(path: Path) -> dict[bytes, list[bytes]]:
    """Test-side independent RIFF walk: raw preserved chunks (header + payload)."""
    raw = path.read_bytes()
    found: dict[bytes, list[bytes]] = {}
    pos = 12
    while pos + 8 <= len(raw):
        cid, csize = struct.unpack_from("<4sI", raw, pos)
        if cid in (b"bext", b"cue ", b"LIST", b"acid"):
            found.setdefault(cid, []).append(raw[pos : pos + 8 + csize])
        pos += 8 + csize + (csize & 1)
    return found


class _Source(NamedTuple):
    """One synthetic source track in the issue #9 format matrix."""

    path: Path
    channels: int
    layout: str


def _assert_track_format(
    testcase: unittest.TestCase,
    track: dict,
    source: _Source,
    *,
    sample_rate: int,
    bit_depth: int,
    frame_count: int,
) -> None:
    """Assert a manifest/restore/sidecar track entry matches its source format."""
    testcase.assertEqual(track["layout"], source.layout)
    testcase.assertEqual(track["channels"], source.channels)
    testcase.assertEqual(track["sample_rate"], sample_rate)
    testcase.assertEqual(track["bit_depth"], bit_depth)
    testcase.assertEqual(track["frame_count"], frame_count)


def _wav_expected_peak_dbfs(path: Path) -> float:
    """Test-side independent peak dBFS: decode integer PCM samples from the data chunk.

    Derives the expected peak straight from the fixture bytes (no StlipSeven
    parsing code), so sidecar peak_db values are checked against an independent
    calculation. Returns -inf for exact digital zero.
    """
    _channels, _rate, bits = _wav_fmt_fields(path)
    payload = _wav_payload_bytes(path)
    sampwidth = bits // 8
    full_scale = float(1 << (bits - 1))
    peak = 0
    for off in range(0, len(payload) - sampwidth + 1, sampwidth):
        sample = int.from_bytes(payload[off : off + sampwidth], "little", signed=True)
        if abs(sample) > peak:
            peak = abs(sample)
    if peak == 0:
        return float("-inf")
    return 20.0 * math.log10(peak / full_scale)


class _TtyInput(io.StringIO):
    """A stdin stand-in that reports itself as an interactive TTY."""

    def isatty(self) -> bool:  # noqa: D401
        return True


class _TamperingTtyInput(_TtyInput):
    """TTY stdin that flips one payload byte of a source file when the approval
    answer is read — simulates a source changing during the interactive review
    window (after the plan was displayed, before preflight runs). The file
    modification is real bytes on disk at the stdio boundary; no dependency
    (tool, library, service) is mocked."""

    def __init__(self, text: str, tamper_path: Path) -> None:
        super().__init__(text)
        self._tamper_path = tamper_path
        self._tampered = False

    def readline(self, *args) -> str:
        if not self._tampered:
            self._tampered = True
            with open(self._tamper_path, "r+b") as fh:
                fh.seek(-1, os.SEEK_END)
                last = fh.read(1)[0]
                fh.seek(-1, os.SEEK_END)
                fh.write(bytes([last ^ 0xFF]))
        return super().readline(*args)


def _run_cli_session(argv: list[str], stdin: io.StringIO | None = None) -> tuple[int, str, str]:
    """Run cli_main with captured stdout/stderr and an optional patched stdin."""
    out, err = io.StringIO(), io.StringIO()
    old_stdin = sys.stdin
    if stdin is not None:
        sys.stdin = stdin
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli_main(argv)
    finally:
        sys.stdin = old_stdin
    return rc, out.getvalue(), err.getvalue()


def _file_sha256(path: Path) -> str:
    """SHA-256 of a file's bytes (test helper for bit-exactness assertions)."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


# Fake $EDITOR script for issue-#6 plan-editing tests. Driven entirely through
# the CLI boundary: STLIPSEVEN_TEST_EDIT_MODE selects the edit, and the script
# receives the temporary plan file as its last argument.
_FAKE_EDITOR_SCRIPT = '''
import json, os, sys

path = sys.argv[-1]
mode = os.environ.get("STLIPSEVEN_TEST_EDIT_MODE", "noop")

if mode == "fail":
    sys.exit(3)
if mode == "break-json":
    with open(path, "w") as fh:
        fh.write("{not json")
    sys.exit(0)

with open(path) as fh:
    data = json.load(fh)

if mode == "utf16-json":
    # The editor saved the plan as UTF-16 (e.g. Windows Notepad): the CLI
    # reads UTF-8, so this must fail actionably, never as a raw traceback.
    with open(path, "wb") as fh:
        fh.write(json.dumps(data).encode("utf-16"))
    sys.exit(0)

if mode == "bump-schema":
    data["schema_version"] = 99
elif mode == "float-schema":
    # Float lookalike of the current schema version must be rejected.
    data["schema_version"] = float(data["schema_version"])
elif mode == "strip-fingerprint":
    del data["projects"][0]["selected_tracks"][0]["fingerprint_sha256"]
elif mode == "rename":
    track = data["projects"][0]["selected_tracks"][0]
    track["logical_name"] = "Edited Name"
    track["track_id"] = "track-edited"
elif mode == "include-mix":
    proj = data["projects"][0]
    proj["selected_tracks"].extend(proj["excluded_sources"])
    proj["excluded_sources"] = []
elif mode == "exclude-first":
    proj = data["projects"][0]
    proj["excluded_sources"].append(proj["selected_tracks"].pop(0))
elif mode == "drop-first-track":
    data["projects"][0]["selected_tracks"].pop(0)
elif mode == "drop-project":
    data["projects"].pop()
elif mode == "merge-projects":
    # Explicit cross-folder assembly: move the last project's sources into the
    # first project, then remove the last project.
    first = data["projects"][0]
    last = data["projects"].pop()
    first["selected_tracks"].extend(last["selected_tracks"])
    first["excluded_sources"].extend(last["excluded_sources"])
elif mode == "collide-outputs":
    data["projects"][1]["output_path"] = data["projects"][0]["output_path"]
elif mode == "escape-output-dir":
    out = data["projects"][0]["output_path"]
    data["projects"][0]["output_path"] = os.path.join(os.path.dirname(out), "..", "escaped.mka")
elif mode == "common-start-override":
    for proj in data["projects"]:
        proj["common_start_override"] = True
elif mode == "originator-classification":
    for proj in data["projects"]:
        proj["originator_classification"] = "Tascam Portacapture X8 (reviewed)"
elif mode == "clear-errors":
    for proj in data["projects"]:
        proj["errors"] = []
        proj["valid"] = True
elif mode == "duplicate-track-numbers":
    # Edited logical mapping double-claims track numbers 1-2.
    tracks = data["projects"][0]["selected_tracks"]
    tracks[1]["track_numbers"] = list(tracks[0]["track_numbers"])
elif mode == "misdeclare-layout":
    # Edited layout contradicts the file's real channel count (2ch declared mono).
    track = data["projects"][0]["selected_tracks"][0]
    track["layout"] = "mono"
    track["track_numbers"] = [1]
elif mode == "flip-convention":
    # Edited convention contradicts the fresh per-folder discovery mode.
    proj = data["projects"][0]
    proj["convention"] = "x8" if proj.get("convention") == "numbered" else "numbered"
elif mode == "dodge-folder-flip":
    # C1 regression: flip the convention AND point folder at an unrelated empty
    # directory — the check must still fire via the sources' real parent folders.
    proj = data["projects"][0]
    proj["convention"] = "x8" if proj.get("convention") == "numbered" else "numbered"
    proj["folder"] = os.environ["STLIPSEVEN_TEST_DODGE_DIR"]
elif mode == "drop-convention":
    # C3 regression: a v3 plan without the convention key must be rejected.
    del data["projects"][0]["convention"]
elif mode == "change-root-folder":
    # C2 regression: root_folder is pinned to the invocation's scan folder.
    data["root_folder"] = os.environ["STLIPSEVEN_TEST_DODGE_DIR"]
elif mode == "outside-root-source":
    # C1/C2 regression: a byte-identical source outside the scan root (physical
    # freshness checks pass) must fail the fresh-discovery gate.
    data["projects"][0]["selected_tracks"][0]["source_path"] = os.environ[
        "STLIPSEVEN_TEST_OUTSIDE_SOURCE"
    ]
elif mode == "numbered-two-numbers":
    # Numbered-convention track claiming two track numbers (X8 pair style).
    track = data["projects"][0]["selected_tracks"][0]
    track["track_numbers"] = [1, 2]
    track["layout"] = "stereo"
elif mode == "fake-sample-rate":
    # Edited physical claim that contradicts the fresh read (files are 44100).
    data["projects"][0]["selected_tracks"][0]["sample_rate"] = 48000
elif mode == "rename-output":
    out = data["projects"][0]["output_path"]
    data["projects"][0]["output_path"] = os.path.join(os.path.dirname(out), "edited-name.mka")
elif mode == "change-output-dir":
    data["output_dir"] = os.path.join(os.path.dirname(data["output_dir"]), "other-out")
elif mode == "symlink-loop":
    data["projects"][0]["selected_tracks"][0]["source_path"] = os.environ[
        "STLIPSEVEN_TEST_LOOP_TARGET"
    ]
elif mode == "stale-source":
    # Flip the final payload byte: the audio fingerprint changes while the
    # frame count and file size stay identical.
    target = os.environ["STLIPSEVEN_TEST_STALE_TARGET"]
    with open(target, "r+b") as fh:
        fh.seek(-1, os.SEEK_END)
        last = fh.read(1)
        fh.seek(-1, os.SEEK_END)
        fh.write(bytes([last[0] ^ 0xFF]))

with open(path, "w") as fh:
    json.dump(data, fh, indent=2)
'''

# Fake `mkvmerge` for issue-#7 CLI-boundary failure injection. The test writes
# this script into a controlled tool directory (STLIPSEVEN_TOOL_PATH) with the
# __PYTHON__ placeholder replaced by sys.executable, so no dependency is
# mocked: the fake is a real executable resolved through the env-configured
# search path. Behavior is driven entirely by environment configuration:
# STLIPSEVEN_TEST_REAL_MKVMERGE delegates to the real binary,
# STLIPSEVEN_TEST_FAIL_MATCH exits 3 when any argument contains the substring
# (MKVToolNix treats exit 1 as warnings-only, so injection uses 3), and
# STLIPSEVEN_TEST_TAMPER_FILE flips one payload byte of that file on the first
# invocation only (marker-guarded), simulating a source changing mid-batch.
_FAKE_MKVMERGE_SCRIPT = '''#!__PYTHON__
import os, sys

tamper = os.environ.get("STLIPSEVEN_TEST_TAMPER_FILE")
marker = (tamper + ".tampered") if tamper else ""
if tamper and not os.path.exists(marker):
    with open(tamper, "r+b") as fh:
        fh.seek(-1, os.SEEK_END)
        last = fh.read(1)[0]
        fh.seek(-1, os.SEEK_END)
        fh.write(bytes([last ^ 0xFF]))
    open(marker, "w").close()

fail_match = os.environ.get("STLIPSEVEN_TEST_FAIL_MATCH")
if fail_match and any(fail_match in arg for arg in sys.argv[1:]):
    print("fake mkvmerge: injected failure", file=sys.stderr)
    sys.exit(3)

real = os.environ["STLIPSEVEN_TEST_REAL_MKVMERGE"]
os.execv(real, [real, *sys.argv[1:]])
'''


def _session_invalid_plan(testcase: unittest.TestCase, setup, prefix: str) -> dict:
    """Build an invalid session project in a fresh dir; assert it fails closed.

    Returns the first project dict from the displayed plan. Shared by the
    topology and alignment/envelope/originator rejection tests. The explicit
    `-o` output dir confinement proves rejection leaves no unintended archives
    (issue #9: every rejection fails cleanly, without raw tracebacks).
    """
    folder = Path(tempfile.mkdtemp(prefix=prefix, dir=testcase.tmp_dir))
    setup(folder)
    out_dir = folder.with_name(folder.name + "_out")
    rc, out, err = _run_cli_session(
        ["session", "create", str(folder), "-o", str(out_dir)], stdin=io.StringIO("")
    )
    testcase.assertNotEqual(rc, 0)
    testcase.assertNotIn("Traceback", err)
    testcase.assertEqual(list(folder.rglob("*.mka")), [])
    existing = list(out_dir.rglob("*.mka")) if out_dir.exists() else []
    testcase.assertEqual(existing, [])
    return json.loads(out)["projects"][0]


class TestStlipSeven(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="stlipseven_test_")
        self.tmp_dir = Path(self._tmp.name)
        self._prev_cfg_env = os.environ.get("STLIPSEVEN_CONFIG")
        self._prev_no_cfg_env = os.environ.get("STLIPSEVEN_NO_CONFIG")
        os.environ["STLIPSEVEN_CONFIG"] = str(self.tmp_dir / "config.json")
        os.environ.pop("STLIPSEVEN_NO_CONFIG", None)

    def tearDown(self) -> None:
        if self._prev_cfg_env is None:
            os.environ.pop("STLIPSEVEN_CONFIG", None)
        else:
            os.environ["STLIPSEVEN_CONFIG"] = self._prev_cfg_env
        if self._prev_no_cfg_env is None:
            os.environ.pop("STLIPSEVEN_NO_CONFIG", None)
        else:
            os.environ["STLIPSEVEN_NO_CONFIG"] = self._prev_no_cfg_env
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # Session discovery & plan review (issue #2, parent #1)
    # ------------------------------------------------------------------

    def _make_valid_x8_project(self, folder: Path, prefix: str = "260924_0038") -> Path:
        """Three aligned stereo pairs + an excluded MIX, all sharing BWF timing."""
        for pair in ("1-2", "3-4", "5-6"):
            _write_test_wav(folder / f"{prefix}_{pair}.WAV", channels=2)
        _write_test_wav(folder / f"{prefix}_MIX.WAV", channels=2)
        return folder

    def test_session_create_discovery_and_plan_review(self) -> None:
        """Discovery groups by (folder, prefix); plan shows tracks/layout/fingerprints; MIX excluded."""
        root = self.tmp_dir / "x8root"
        self._make_valid_x8_project(root / "takeA", prefix="260924_0038")
        # A different take (different prefix) in the same folder stays separate.
        _write_test_wav(root / "takeA" / "260924_0039_1.WAV", channels=1)
        # Identical prefix in a different folder is NOT merged across the boundary.
        self._make_valid_x8_project(root / "takeB", prefix="260924_0038")

        out_dir = self.tmp_dir / "session_out"
        rc, out, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out_dir)], stdin=io.StringIO("")
        )
        # Non-TTY exits cleanly (rc 0) with a clear notice, displays the plan, writes nothing.
        self.assertEqual(rc, 0)
        self.assertIn("non-interactive", err)
        plan = json.loads(out)
        self.assertEqual(plan["schema"], "stlipseven.session-plan")
        self.assertEqual(plan["schema_version"], 3)
        self.assertEqual(plan["output_dir"], str(out_dir.resolve()))

        # Three projects: takeA/0038, takeA/0039, takeB/0038 (no cross-folder merge).
        self.assertEqual(plan["project_count"], 3)
        by_key = {(p["folder"], p["prefix"]): p for p in plan["projects"]}
        self.assertEqual(len(by_key), 3)

        proj = by_key[(str((root / "takeA").resolve()), "260924_0038")]
        self.assertTrue(proj["valid"], proj["errors"])
        # MIX excluded by default; three stereo pairs selected.
        selected = proj["selected_tracks"]
        self.assertEqual([t["logical_name"] for t in selected], ["Track 1-2", "Track 3-4", "Track 5-6"])
        self.assertEqual([t["layout"] for t in selected], ["stereo", "stereo", "stereo"])
        self.assertEqual([t["channels"] for t in selected], [2, 2, 2])
        self.assertEqual([t["role"] for t in proj["excluded_sources"]], ["mix"])
        # Logical mapping + fingerprints + intended output path present.
        for track in selected:
            self.assertTrue(track["track_id"].startswith("track-"))
            self.assertEqual(len(track["fingerprint_sha256"]), 64)
            self.assertEqual(track["frame_count"], 1000)
            self.assertEqual(track["bwf_time_reference"], _X8_TIME_REF)
            self.assertEqual(track["sample_rate"], 44100)
            self.assertEqual(track["bit_depth"], 24)
        # Same prefix in two folders keeps separate projects AND separate
        # intended output paths (no cross-folder merge at write time either).
        proj_b = by_key[(str((root / "takeB").resolve()), "260924_0038")]
        self.assertTrue(proj_b["valid"], proj_b["errors"])
        self.assertNotEqual(proj["output_path"], proj_b["output_path"])
        for p in (proj, proj_b):
            self.assertTrue(p["output_path"].startswith(str(out_dir.resolve())))
            self.assertTrue(p["output_path"].endswith(".mka"))
        # A unique prefix keeps the clean <prefix>.mka intended output name.
        proj_39 = by_key[(str((root / "takeA").resolve()), "260924_0039")]
        self.assertEqual(
            proj_39["output_path"], str(out_dir.resolve() / "260924_0039.mka")
        )
        self.assertEqual(proj["validation"]["alignment"], "pass")
        # No archives or plan artifacts written.
        self.assertEqual(list(root.rglob("*.mka")), [])

        # Mixed mono/stereo: mono channels are never paired or duplicated.
        mixed = self.tmp_dir / "mixed"
        _write_test_wav(mixed / "TASCAM_0001_1.WAV", channels=1)
        _write_test_wav(mixed / "TASCAM_0001_2.WAV", channels=1)
        _write_test_wav(mixed / "TASCAM_0001_3-4.WAV", channels=2)
        rc, out, _ = _run_cli_session(["session", "create", str(mixed)], stdin=io.StringIO(""))
        proj = json.loads(out)["projects"][0]
        self.assertTrue(proj["valid"], proj["errors"])
        layouts = {t["logical_name"]: t["layout"] for t in proj["selected_tracks"]}
        self.assertEqual(layouts, {"Track 1": "mono", "Track 2": "mono", "Track 3-4": "stereo"})
        self.assertEqual([t["channels"] for t in proj["selected_tracks"]], [1, 1, 2])

        # Numbering gaps and silent tracks are retained.
        gaps = self.tmp_dir / "gaps"
        _write_test_wav(gaps / "TASCAM_0007_1.WAV", channels=1)
        _write_test_wav(gaps / "TASCAM_0007_5.WAV", channels=1, silent=True)
        rc, out, _ = _run_cli_session(["session", "create", str(gaps)], stdin=io.StringIO(""))
        proj = json.loads(out)["projects"][0]
        self.assertTrue(proj["valid"], proj["errors"])
        self.assertEqual([t["track_numbers"] for t in proj["selected_tracks"]], [[1], [5]])

    def test_session_create_numbered_convention_discovery(self) -> None:
        """Generic folders ingest every WAV as one project; layout from headers."""
        root = self.tmp_dir / "numbered" / "My_Session"
        _write_test_wav(root / "01_Kick.wav", channels=1)
        _write_test_wav(root / "02_Snare.wav", channels=1)
        _write_test_wav(root / "03_Overheads.wav", channels=2)
        _write_test_wav(root / "10_Room_Mic.wav", channels=1)
        out_dir = self.tmp_dir / "numbered_out"
        rc, out, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out_dir)], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 0, err)
        plan = json.loads(out)
        self.assertEqual(plan["schema_version"], 3)
        self.assertEqual(plan["project_count"], 1)
        self.assertEqual(plan["unrecognized_files"], [])
        proj = plan["projects"][0]
        # One folder = one project; identity and output name come from the folder.
        self.assertEqual(proj["convention"], "numbered")
        self.assertEqual(proj["project_id"], "My_Session")
        self.assertEqual(proj["prefix"], "My_Session")
        self.assertEqual(proj["output_path"], str(out_dir.resolve() / "My_Session.mka"))
        self.assertTrue(proj["valid"], proj["errors"])
        tracks = proj["selected_tracks"]
        # Members sort by track number (not lexicographic filename order).
        self.assertEqual([t["track_numbers"] for t in tracks], [[1], [2], [3], [10]])
        self.assertEqual(
            [t["logical_name"] for t in tracks],
            ["Track 1 (Kick)", "Track 2 (Snare)", "Track 3 (Overheads)", "Track 10 (Room Mic)"],
        )
        self.assertEqual(
            [t["track_id"] for t in tracks], ["track-1", "track-2", "track-3", "track-10"]
        )
        # Layout derives from the file header, not the filename: the 2ch file is
        # one stereo logical track carrying a single track number.
        self.assertEqual([t["layout"] for t in tracks], ["mono", "mono", "stereo", "mono"])
        self.assertEqual([t["channels"] for t in tracks], [1, 1, 2, 1])
        self.assertEqual(proj["excluded_sources"], [])
        self.assertEqual(list(root.rglob("*.mka")), [])

        # Numberless WAVs in a generic folder are ingested, never dropped:
        # they append after the highest claimed track number in sorted order.
        _write_test_wav(root / "bounce.wav", channels=2)
        rc, out, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out_dir)], stdin=io.StringIO("")
        )
        plan = json.loads(out)
        self.assertEqual(plan["project_count"], 1)
        self.assertEqual(plan["unrecognized_files"], [])
        tracks = plan["projects"][0]["selected_tracks"]
        self.assertEqual([t["track_numbers"] for t in tracks], [[1], [2], [3], [10], [11]])
        self.assertEqual(tracks[-1]["logical_name"], "Track 11 (bounce)")
        self.assertEqual(tracks[-1]["track_id"], "track-11")
        self.assertEqual(tracks[-1]["layout"], "stereo")

        # Mixed folder: any X8 match keeps the folder in X8 mode; numbered files
        # there are not reclassified into a folder-level project.
        mixed = self.tmp_dir / "mixed_conv"
        _write_test_wav(mixed / "TASCAM_0001_1.WAV", channels=1)
        _write_test_wav(mixed / "01_Kick.wav", channels=1)
        rc, out, err = _run_cli_session(
            ["session", "create", str(mixed), "-o", str(out_dir)], stdin=io.StringIO("")
        )
        plan = json.loads(out)
        self.assertEqual(plan["project_count"], 1)
        proj = plan["projects"][0]
        self.assertEqual(proj["convention"], "x8")
        self.assertEqual(proj["prefix"], "TASCAM_0001")
        self.assertEqual(
            [t["source_filename"] for t in proj["selected_tracks"]], ["TASCAM_0001_1.WAV"]
        )
        self.assertEqual(len(plan["unrecognized_files"]), 1)
        self.assertTrue(plan["unrecognized_files"][0].endswith("01_Kick.wav"))

        # Duplicate track numbers fail closed.
        proj = _session_invalid_plan(
            self,
            lambda f: (
                _write_test_wav(f / "01_Kick.wav", channels=1),
                _write_test_wav(f / "01_Snare.wav", channels=1),
            ),
            "num_dup",
        )
        self.assertFalse(proj["valid"])
        self.assertTrue(
            any("duplicate assignment of track 1" in e for e in proj["errors"]), proj["errors"]
        )

        # The generic-convention cap is lifted: any positive integer is a valid
        # track number (the X8 cap stays 6).
        big_root = self.tmp_dir / "num_big"
        _write_test_wav(big_root / "100_Big.wav", channels=1)
        rc, out, err = _run_cli_session(
            ["session", "create", str(big_root), "-o", str(out_dir)], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 0, err)
        big_proj = json.loads(out)["projects"][0]
        self.assertTrue(big_proj["valid"], big_proj["errors"])
        self.assertEqual(big_proj["selected_tracks"][0]["track_numbers"], [100])
        self.assertEqual(big_proj["selected_tracks"][0]["logical_name"], "Track 100 (Big)")

        # Non-positive track numbers still fail closed.
        proj = _session_invalid_plan(
            self, lambda f: _write_test_wav(f / "0_Zero.wav", channels=1), "num_zero"
        )
        self.assertFalse(proj["valid"])
        self.assertTrue(
            any("positive integer" in e for e in proj["errors"]), proj["errors"]
        )

        # More than two channels cannot form a logical track.
        proj = _session_invalid_plan(
            self, lambda f: _write_test_wav(f / "01_Quad.wav", channels=4), "num_ch"
        )
        self.assertFalse(proj["valid"])
        self.assertTrue(
            any("4 channel(s) is not supported" in e for e in proj["errors"]), proj["errors"]
        )

    def test_session_create_generic_folder_ingests_numberless_wavs(self) -> None:
        """Any WAV filename ingests in X8-free folders; numberless append in order."""
        # Numberless-only folder: tracks number 1..N in sorted filename order.
        root = self.tmp_dir / "generic" / "Plain_Folder"
        _write_test_wav(root / "Snare.wav", channels=1)
        _write_test_wav(root / "Kick.wav", channels=1)
        _write_test_wav(root / "Overheads.wav", channels=2)
        out_dir = self.tmp_dir / "generic_out"
        rc, out, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out_dir)], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 0, err)
        plan = json.loads(out)
        self.assertEqual(plan["project_count"], 1)
        self.assertEqual(plan["unrecognized_files"], [])
        proj = plan["projects"][0]
        self.assertEqual(proj["convention"], "numbered")
        self.assertEqual(proj["project_id"], "Plain_Folder")
        self.assertTrue(proj["valid"], proj["errors"])
        tracks = proj["selected_tracks"]
        # Sorted filename order: Kick, Overheads, Snare -> tracks 1, 2, 3.
        self.assertEqual([t["track_numbers"] for t in tracks], [[1], [2], [3]])
        self.assertEqual(
            [t["logical_name"] for t in tracks],
            ["Track 1 (Kick)", "Track 2 (Overheads)", "Track 3 (Snare)"],
        )
        self.assertEqual([t["layout"] for t in tracks], ["mono", "stereo", "mono"])

        # Mixed folder: numbered files keep their numbers; numberless files
        # append after the highest claimed number in sorted order.
        mixed = self.tmp_dir / "generic" / "Mixed_Folder"
        _write_test_wav(mixed / "02_Snare.wav", channels=1)
        _write_test_wav(mixed / "05_Room.wav", channels=1)
        _write_test_wav(mixed / "Ambience.wav", channels=2)
        _write_test_wav(mixed / "Kick.wav", channels=1)
        rc, out, err = _run_cli_session(
            ["session", "create", str(mixed), "-o", str(out_dir)], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 0, err)
        proj = json.loads(out)["projects"][0]
        self.assertTrue(proj["valid"], proj["errors"])
        tracks = proj["selected_tracks"]
        # Claimed {2, 5}; numberless sorted: Ambience.wav, Kick.wav -> 6, 7.
        self.assertEqual([t["track_numbers"] for t in tracks], [[2], [5], [6], [7]])
        self.assertEqual(
            [t["logical_name"] for t in tracks],
            ["Track 2 (Snare)", "Track 5 (Room)", "Track 6 (Ambience)", "Track 7 (Kick)"],
        )

        # A numberless file sorting BEFORE the numbered files still appends
        # after the highest claimed number (sorted order only sequences the
        # numberless files among themselves).
        early = self.tmp_dir / "generic" / "Early_Folder"
        _write_test_wav(early / "!Intro.wav", channels=1)
        _write_test_wav(early / "02_Snare.wav", channels=1)
        rc, out, err = _run_cli_session(
            ["session", "create", str(early), "-o", str(out_dir)], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 0, err)
        proj = json.loads(out)["projects"][0]
        self.assertTrue(proj["valid"], proj["errors"])
        tracks = proj["selected_tracks"]
        self.assertEqual([t["track_numbers"] for t in tracks], [[2], [3]])
        self.assertEqual(
            [t["logical_name"] for t in tracks],
            ["Track 2 (Snare)", "Track 3 (!Intro)"],
        )

    def test_session_create_generic_folder_rejects_invalid_number_claims(self) -> None:
        """Signed/empty number claims fail closed, not silent numberless ingest."""
        # Signed tokens are attempted number claims, not numberless names.
        for name in ("-1_Kick.wav", "+5_Kick.wav"):
            proj = _session_invalid_plan(
                self, lambda f, n=name: _write_test_wav(f / n, channels=1), "num_signed"
            )
            self.assertFalse(proj["valid"])
            self.assertTrue(
                any("signed track number" in e for e in proj["errors"]), proj["errors"]
            )

        # Empty name parts fail closed instead of silently losing the claim.
        for name in ("05_.wav", "05___.wav"):
            proj = _session_invalid_plan(
                self, lambda f, n=name: _write_test_wav(f / n, channels=1), "num_empty_name"
            )
            self.assertFalse(proj["valid"])
            self.assertTrue(
                any("empty name" in e for e in proj["errors"]), proj["errors"]
            )

        # An invalid claim mixed with numberless files still fails the project
        # closed — the numberless append never launders the invalid claim.
        def mixed(f: Path) -> None:
            _write_test_wav(f / "0_Zero.wav", channels=1)
            _write_test_wav(f / "bounce.wav", channels=2)

        proj = _session_invalid_plan(self, mixed, "num_mixed_invalid")
        self.assertFalse(proj["valid"])
        self.assertTrue(
            any("positive integer" in e for e in proj["errors"]), proj["errors"]
        )

    def test_session_edit_revalidation_hardening(self) -> None:
        """C1-C3: root pin, required convention, per-source convention + confinement."""
        root = self.tmp_dir / "harden" / "Take1"
        _write_test_wav(root / "01_Kick.wav", channels=1)
        _write_test_wav(root / "02_Snare.wav", channels=1)
        out_dir = self.tmp_dir / "harden_out"
        dodge = self.tmp_dir / "dodge_empty"
        dodge.mkdir()
        os.environ["STLIPSEVEN_TEST_DODGE_DIR"] = str(dodge)

        # C2: root_folder is pinned to the invocation's scan folder.
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root), "-o", str(out_dir), "--edit"],
            "change-root-folder",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("differs from the invocation's scan folder", err)
        self.assertNotIn("Traceback", err)

        # C3: the convention key is required in v3 plans.
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root), "-o", str(out_dir), "--edit"],
            "drop-convention",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("missing required field 'convention'", err)

        # C1: flipping the convention while dodging folder at an empty directory
        # still fails — the check follows the sources' real parent folders.
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root), "-o", str(out_dir), "--edit"],
            "dodge-folder-flip",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("does not match the fresh discovery mode", err)

        # C1/C2: a byte-identical source outside the scan root fails closed.
        outside = self.tmp_dir / "outside_copy.wav"
        outside.write_bytes((root / "01_Kick.wav").read_bytes())
        os.environ["STLIPSEVEN_TEST_OUTSIDE_SOURCE"] = str(outside)
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root), "-o", str(out_dir), "--edit"],
            "outside-root-source",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("no fresh discovery group", err)
        self.assertNotIn("Traceback", err)
        for var in ("STLIPSEVEN_TEST_DODGE_DIR", "STLIPSEVEN_TEST_OUTSIDE_SOURCE"):
            os.environ.pop(var, None)

    def test_session_create_numbered_plan_revalidation(self) -> None:
        """Numbered plans round-trip through --edit; convention flips fail closed."""
        root = self.tmp_dir / "num_edit" / "Take1"
        _write_test_wav(root / "01_Kick.wav", channels=1)
        _write_test_wav(root / "02_Snare.wav", channels=1)
        _write_test_wav(root / "03_Overheads.wav", channels=2)
        out_dir = self.tmp_dir / "num_edit_out"
        plan_out = self.tmp_dir / "num_approved_plan.json"

        # Approved rename round-trips: the numbered convention and its
        # one-number-per-track mapping survive revalidation.
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root), "-o", str(out_dir), "--edit", "--plan-out", str(plan_out)],
            "rename",
            _TtyInput("y\n"),
        )
        self._assert_approval_rc(rc, err, out_dir)
        approved = json.loads(plan_out.read_text(encoding="utf-8"))
        proj = approved["projects"][0]
        self.assertEqual(proj["convention"], "numbered")
        self.assertIn("Edited Name", [t["logical_name"] for t in proj["selected_tracks"]])
        stereo = [t for t in proj["selected_tracks"] if t["layout"] == "stereo"]
        self.assertEqual(len(stereo), 1)
        self.assertEqual(stereo[0]["track_numbers"], [3])

        # Flipping the declared convention fails closed against fresh discovery
        # (mono-only folder, so the X8 parse rules alone would not catch it).
        mono_root = self.tmp_dir / "num_flip" / "Take2"
        _write_test_wav(mono_root / "01_Kick.wav", channels=1)
        _write_test_wav(mono_root / "02_Snare.wav", channels=1)
        flip_out = self.tmp_dir / "num_flip_out"
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(mono_root), "-o", str(flip_out), "--edit"],
            "flip-convention",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("does not match the fresh discovery mode", err)
        self.assertNotIn("Traceback", err)
        existing = list(flip_out.rglob("*.mka")) if flip_out.exists() else []
        self.assertEqual(existing, [])

        # A numbered track claiming two track numbers is rejected by the
        # convention's plan rules (one file = one logical track).
        two_out = self.tmp_dir / "num_two_out"
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root), "-o", str(two_out), "--edit"],
            "numbered-two-numbers",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("numbered-convention track needs exactly one track number", err)
        self.assertNotIn("Traceback", err)

    def test_session_create_topology_validation(self) -> None:
        """Duplicate/invalid/out-of-range/channel-mismatch/MIX-only fail closed with no writes."""

        def plan_for(setup) -> dict:
            return _session_invalid_plan(self, setup, "topo")

        # Duplicate track assignment (mono 1 + pair 1-2 both claim track 1).
        proj = plan_for(lambda f: (
            _write_test_wav(f / "P_1.WAV", channels=1),
            _write_test_wav(f / "P_1-2.WAV", channels=2),
        ))
        self.assertFalse(proj["valid"])
        self.assertTrue(any("duplicate assignment of track 1" in e for e in proj["errors"]), proj["errors"])

        # Invalid pairing (2-3 is not an allowed stereo link).
        proj = plan_for(lambda f: _write_test_wav(f / "P_2-3.WAV", channels=2))
        self.assertFalse(proj["valid"])
        self.assertTrue(any("invalid stereo pairing" in e for e in proj["errors"]), proj["errors"])

        # Out-of-range track number.
        proj = plan_for(lambda f: _write_test_wav(f / "P_7.WAV", channels=1))
        self.assertFalse(proj["valid"])
        self.assertTrue(any("out of range" in e for e in proj["errors"]), proj["errors"])

        # Filename/channel-count mismatch (mono name, stereo file).
        proj = plan_for(lambda f: _write_test_wav(f / "P_1.WAV", channels=2))
        self.assertFalse(proj["valid"])
        self.assertTrue(any("channel" in e for e in proj["errors"]), proj["errors"])

        # MIX-only project (no non-MIX input track).
        proj = plan_for(lambda f: _write_test_wav(f / "P_MIX.WAV", channels=2))
        self.assertFalse(proj["valid"])
        self.assertTrue(any("no non-MIX input track" in e for e in proj["errors"]), proj["errors"])

    def test_session_create_alignment_envelope_and_originator(self) -> None:
        """Rate/format/timing/frame mismatches, float/RF64/bad-rate, and originator issues fail closed."""

        def plan_for(setup) -> dict:
            return _session_invalid_plan(self, setup, "align")

        def two_mono(f: Path, **kw) -> None:
            _write_test_wav(f / "P_1.WAV", channels=1, **kw)
            _write_test_wav(f / "P_2.WAV", channels=1, **kw)

        # Conflicting BWF time references.
        proj = plan_for(lambda f: (
            _write_test_wav(f / "P_1.WAV", channels=1, time_ref=100),
            _write_test_wav(f / "P_2.WAV", channels=1, time_ref=200),
        ))
        self.assertTrue(any("conflicting BWF time references" in e for e in proj["errors"]), proj["errors"])

        # Unequal frame counts.
        proj = plan_for(lambda f: (
            _write_test_wav(f / "P_1.WAV", channels=1, frames=1000),
            _write_test_wav(f / "P_2.WAV", channels=1, frames=2000),
        ))
        self.assertTrue(any("unequal frame counts" in e for e in proj["errors"]), proj["errors"])

        # Sample-rate mismatch.
        proj = plan_for(lambda f: (
            _write_test_wav(f / "P_1.WAV", channels=1, sample_rate=44100),
            _write_test_wav(f / "P_2.WAV", channels=1, sample_rate=48000),
        ))
        self.assertTrue(any("conflicting sample rates" in e for e in proj["errors"]), proj["errors"])

        # Missing BWF time reference (no bext chunk) fails closed; the
        # common-start override is a manual plan-edit feature, not automatic.
        proj = plan_for(lambda f: two_mono(f, write_bext=False))
        self.assertTrue(any("missing BWF time reference" in e for e in proj["errors"]), proj["errors"])

        # A zeroed BWF time reference (recorder left the field unset) also fails
        # closed — a 0 timestamp does not demonstrate sample alignment.
        proj = plan_for(lambda f: two_mono(f, time_ref=0))
        self.assertTrue(any("missing BWF time reference" in e for e in proj["errors"]), proj["errors"])

        # 32-bit float rejected by the input envelope.
        proj = plan_for(lambda f: two_mono(f, float_fmt=True, bit_depth=32))
        self.assertTrue(any("sample format" in e or "bit depth" in e for e in proj["errors"]), proj["errors"])

        # Unsupported sample rate rejected.
        proj = plan_for(lambda f: two_mono(f, sample_rate=22050))
        self.assertTrue(any("sample rate" in e and "not supported" in e for e in proj["errors"]), proj["errors"])

        # RF64 (>4 GiB) rejected.
        proj = plan_for(lambda f: two_mono(f, rf64=True))
        self.assertTrue(any("RF64" in e for e in proj["errors"]), proj["errors"])

        # Missing originator fails closed.
        proj = plan_for(lambda f: two_mono(f, originator=None))
        self.assertTrue(any("missing BWF originator" in e for e in proj["errors"]), proj["errors"])

        # Conflicting originators fail closed.
        proj = plan_for(lambda f: (
            _write_test_wav(f / "P_1.WAV", channels=1, originator="TASCAM X8"),
            _write_test_wav(f / "P_2.WAV", channels=1, originator="Other Recorder"),
        ))
        self.assertTrue(any("conflicting BWF originators" in e for e in proj["errors"]), proj["errors"])

        # Extra non-single-pass material sharing the prefix fails closed.
        proj = plan_for(lambda f: (
            _write_test_wav(f / "P_1.WAV", channels=1),
            _write_test_wav(f / "P_2.WAV", channels=1),
            _write_test_wav(f / "P_1_take2.WAV", channels=1),
        ))
        self.assertTrue(any("non-single-pass material" in e for e in proj["errors"]), proj["errors"])

    def test_session_create_cli_safety_and_registration(self) -> None:
        """Interactive reject/accept, non-TTY, shorthand preservation, help, and completions."""
        root = self.tmp_dir / "safe"
        self._make_valid_x8_project(root)

        # Interactive rejection exits cleanly (rc 0) and writes nothing.
        rc, out, err = _run_cli_session(["session", "create", str(root)], stdin=_TtyInput("n\n"))
        self.assertEqual(rc, 0)
        self.assertIn("Aborted", out + err)
        self.assertEqual(list(root.rglob("*.mka")), [])

        # Interactive acceptance creates the archive when MKVToolNix is available
        # and fails actionably (no writes) when it is not (issue #3).
        accept_out = self.tmp_dir / "safe_accept_out"
        rc, out, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(accept_out)], stdin=_TtyInput("y\n")
        )
        if is_mka_supported():
            self.assertEqual(rc, 0, err)
            self.assertTrue((accept_out / "260924_0038.mka").is_file())
        else:
            self.assertEqual(rc, 1)
            self.assertIn("mkvtoolnix", err.lower())
            self.assertEqual(list(root.rglob("*.mka")), [])

        # Missing folder is an actionable error, not a traceback.
        rc, out, err = _run_cli_session(
            ["session", "create", str(self.tmp_dir / "does_not_exist")], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 2)
        self.assertIn("not found", err)

        # Unrecognized WAVs (no X8 prefix match) are surfaced on stderr, not
        # silently dropped, and are listed in the plan.
        mixed_root = self.tmp_dir / "with_extra"
        self._make_valid_x8_project(mixed_root)
        _write_test_wav(mixed_root / "random_field_note.wav", channels=1)
        rc, out, err = _run_cli_session(["session", "create", str(mixed_root)], stdin=io.StringIO(""))
        plan = json.loads(out)
        self.assertEqual(
            plan["unrecognized_files"], [str((mixed_root / "random_field_note.wav").resolve())]
        )
        self.assertIn("unrecognized WAV", err)
        self.assertIn("random_field_note.wav", err)

        # `session` is a registered subcommand (not swallowed by bare-path shorthand),
        # and the bare-path shorthand still routes a WAV to `inspect`.
        rc, _, err = _run_cli_session(["session"], stdin=io.StringIO(""))
        self.assertEqual(rc, 2)
        self.assertIn("session subcommand", err)
        demo = self.tmp_dir / "shorthand.wav"
        generate_demo_tp7_wav(demo, duration_seconds=0.2, active_pairs=(1,))
        rc, out, _ = _run_cli_session([str(demo), "--json"], stdin=io.StringIO(""))
        self.assertEqual(rc, 0)
        self.assertIn("active_pair_count", out)

        # Help and bash/zsh/fish completions expose `session` without breaking others.
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["help"])
        self.assertEqual(rc, 0)
        self.assertIn("stlipseven session", buf.getvalue())
        for shell in ("bash", "zsh", "fish"):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["completions", shell])
            self.assertEqual(rc, 0)
            script = buf.getvalue()
            self.assertIn("session", script)
            self.assertIn("create", script)
            for subcmd in ("inspect", "tp7", "backup", "repack"):
                self.assertIn(subcmd, script)

    # ------------------------------------------------------------------
    # Session plan editing, audit & revalidation (issue #6, parent #1)
    # ------------------------------------------------------------------

    def _run_cli_session_edit(
        self,
        argv: list[str],
        mode: str,
        stdin: io.StringIO,
        *,
        stale_target: Path | None = None,
        loop_target: Path | None = None,
    ) -> tuple[int, str, str]:
        """Run cli_main with a fake $EDITOR script (CLI-boundary simulation)."""
        script = self.tmp_dir / "fake_editor.py"
        script.write_text(_FAKE_EDITOR_SCRIPT, encoding="utf-8")
        keys = (
            "EDITOR",
            "VISUAL",
            "STLIPSEVEN_TEST_EDIT_MODE",
            "STLIPSEVEN_TEST_STALE_TARGET",
            "STLIPSEVEN_TEST_LOOP_TARGET",
        )
        old = {k: os.environ.get(k) for k in keys}
        os.environ["EDITOR"] = f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}"
        os.environ.pop("VISUAL", None)
        os.environ["STLIPSEVEN_TEST_EDIT_MODE"] = mode
        for key, value in (
            ("STLIPSEVEN_TEST_STALE_TARGET", stale_target),
            ("STLIPSEVEN_TEST_LOOP_TARGET", loop_target),
        ):
            if value is not None:
                os.environ[key] = str(value)
            else:
                os.environ.pop(key, None)
        try:
            return _run_cli_session(argv, stdin=stdin)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def _run_cli_with_tool_path(
        self,
        argv: list[str],
        tool_dirs: list[Path],
        extra_env: dict[str, str] | None = None,
    ) -> tuple[int, str, str]:
        """Run cli_main with STLIPSEVEN_TOOL_PATH restricting executable lookup
        to *tool_dirs* (controlled search path at the CLI boundary, issue #7);
        *extra_env* adds injection variables for fake tool scripts."""
        extra_env = extra_env or {}
        keys = {"STLIPSEVEN_TOOL_PATH", *extra_env}
        old = {k: os.environ.get(k) for k in keys}
        os.environ["STLIPSEVEN_TOOL_PATH"] = os.pathsep.join(str(d) for d in tool_dirs)
        os.environ.update(extra_env)
        try:
            return _run_cli_session(argv, stdin=io.StringIO(""))
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def _make_fake_mkvmerge_dir(self, name: str = "fakebin") -> tuple[Path, str]:
        """Write the env-driven fake mkvmerge into a controlled tool directory.

        Returns (fake_bin_dir, real_mkvmerge_path); the caller adds the real
        tool's directory to STLIPSEVEN_TOOL_PATH so mkvextract still resolves.
        """
        from stlipseven.backup import find_audio_binary

        real_mkvmerge = find_audio_binary("mkvmerge")
        assert real_mkvmerge is not None, "test requires real mkvmerge"
        fake_bin = self.tmp_dir / name
        fake_bin.mkdir()
        script = fake_bin / "mkvmerge"
        script.write_text(
            _FAKE_MKVMERGE_SCRIPT.replace("__PYTHON__", sys.executable), encoding="utf-8"
        )
        script.chmod(0o755)
        return fake_bin, real_mkvmerge

    def _assert_approval_rc(self, rc: int, err: str, out_dir: Path) -> None:
        """Approval succeeds with MKVToolNix; without it, archive creation fails
        actionably with no archives (plan-out, written before creation, may exist).
        """
        if is_mka_supported():
            self.assertEqual(rc, 0, err)
        else:
            self.assertEqual(rc, 1)
            self.assertIn("mkvtoolnix", err.lower())
            existing = list(out_dir.rglob("*.mka")) if out_dir.exists() else []
            self.assertEqual(existing, [])

    def test_session_create_edit_flag_safety(self) -> None:
        """--edit/--yes exclusivity, non-TTY abort, editor/JSON/schema failures."""
        root = self.tmp_dir / "edit_safe"
        self._make_valid_x8_project(root)
        out_dir = self.tmp_dir / "edit_safe_out"
        plan_out = self.tmp_dir / "plan.json"

        # --edit and --yes are mutually exclusive (usage error, no writes).
        rc, _, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out_dir), "--edit", "--yes"],
            stdin=_TtyInput("y\n"),
        )
        self.assertEqual(rc, 2)
        self.assertIn("mutually exclusive", err)
        self.assertFalse(out_dir.exists())

        # Non-TTY --edit aborts cleanly without invoking the editor (mode
        # "fail" would exit 1 if the editor had run).
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root), "-o", str(out_dir), "--edit"],
            "fail",
            io.StringIO(""),
        )
        self.assertEqual(rc, 0)
        self.assertIn("non-interactive", err)
        self.assertFalse(out_dir.exists())

        # Editor failure: actionable error, no writes, no plan-out.
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root), "-o", str(out_dir), "--edit", "--plan-out", str(plan_out)],
            "fail",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("exited with status 3", err)
        self.assertFalse(plan_out.exists())
        self.assertFalse(out_dir.exists())

        # Invalid JSON from the editor.
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root), "-o", str(out_dir), "--edit"],
            "break-json",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("not valid JSON", err)

        # A plan saved in a different encoding (UTF-16) is actionable, never a
        # raw traceback (issue #6 review follow-up).
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root), "-o", str(out_dir), "--edit"],
            "utf16-json",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("cannot read the edited plan", err)
        self.assertNotIn("Traceback", err)

        # Schema-version mismatch fails closed.
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root), "-o", str(out_dir), "--edit"],
            "bump-schema",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("schema_version", err)

        # A float lookalike of the current version is rejected too (strict int).
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root), "-o", str(out_dir), "--edit"],
            "float-schema",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("schema_version", err)

        # A stripped fingerprint is a structural error, not a silent re-accept.
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root), "-o", str(out_dir), "--edit"],
            "strip-fingerprint",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("fingerprint_sha256", err)

        # User rejection after a no-op edit: clean abort, no plan-out written.
        rc, out, err = self._run_cli_session_edit(
            ["session", "create", str(root), "-o", str(out_dir), "--edit", "--plan-out", str(plan_out)],
            "noop",
            _TtyInput("n\n"),
        )
        self.assertEqual(rc, 0)
        self.assertIn("Aborted", out + err)
        self.assertFalse(plan_out.exists())
        self.assertFalse(out_dir.exists())

    def test_session_create_edit_revalidation_fail_closed(self) -> None:
        """Stale sources, dropped material, collisions, enforced exclusions."""
        out_dir = self.tmp_dir / "edit_fail_out"

        # Stale fingerprint: the editor flips a payload byte between display
        # and revalidation; approval must fail closed with no writes.
        root = self.tmp_dir / "edit_stale"
        self._make_valid_x8_project(root)
        victim = root / "260924_0038_1-2.WAV"
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root), "-o", str(out_dir), "--edit"],
            "stale-source",
            _TtyInput("y\n"),
            stale_target=victim,
        )
        self.assertEqual(rc, 1)
        self.assertIn("changed since the plan was displayed", err)
        self.assertFalse(out_dir.exists())

        # Dropping a discovered track from the plan silently drops material.
        root2 = self.tmp_dir / "edit_drop"
        self._make_valid_x8_project(root2)
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root2), "-o", str(out_dir), "--edit"],
            "drop-first-track",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("not accounted for in the edited plan", err)
        self.assertFalse(out_dir.exists())

        # Two independent projects for the collision/drop-project cases.
        root3 = self.tmp_dir / "edit_multi"
        self._make_valid_x8_project(root3 / "takeA", prefix="260924_0038")
        self._make_valid_x8_project(root3 / "takeB", prefix="260924_0039")

        # Deleting a whole project without re-homing its sources fails closed.
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root3), "-o", str(out_dir), "--edit"],
            "drop-project",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("not accounted for in the edited plan", err)

        # Output collision between two projects.
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root3), "-o", str(out_dir), "--edit"],
            "collide-outputs",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("output collision", err)

        # Output path escaping the plan output directory.
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root3), "-o", str(out_dir), "--edit"],
            "escape-output-dir",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("escapes the plan output directory", err)
        self.assertFalse(out_dir.exists())

        # Recorder-state exclusions remain enforced: clearing the displayed
        # errors does not make extra non-single-pass material approvable.
        root4 = self.tmp_dir / "edit_recstate"
        root4.mkdir()
        _write_test_wav(root4 / "P_1.WAV", channels=1)
        _write_test_wav(root4 / "P_2.WAV", channels=1)
        _write_test_wav(root4 / "P_1_take2.WAV", channels=1)
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root4), "-o", str(out_dir), "--edit"],
            "clear-errors",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("non-single-pass material", err)
        self.assertFalse(out_dir.exists())

    def test_session_create_edit_gate_revalidation(self) -> None:
        """Edited plans are re-run through the topology/channel/format gates.

        Issue #6 review follow-up: criterion 4's "exact edited plan" path must
        be exercised through --edit, not only via discovery.
        """
        out_dir = self.tmp_dir / "edit_gates_out"

        # Topology: an edited logical mapping that double-claims track numbers.
        root = self.tmp_dir / "gate_topology"
        self._make_valid_x8_project(root)
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root), "-o", str(out_dir), "--edit"],
            "duplicate-track-numbers",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("duplicate assignment of track 1", err)
        self.assertFalse(out_dir.exists())

        # Channel counts: an edited layout contradicting the file's real channels.
        root2 = self.tmp_dir / "gate_channels"
        root2.mkdir()
        _write_test_wav(root2 / "P_1-2.WAV", channels=2)
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root2), "-o", str(out_dir), "--edit"],
            "misdeclare-layout",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("logical layout 'mono' implies 1 ch but the file has 2 channel(s)", err)
        self.assertFalse(out_dir.exists())

        # Format facts: edited physical claims must match the fresh read.
        root3 = self.tmp_dir / "gate_format"
        self._make_valid_x8_project(root3)
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root3), "-o", str(out_dir), "--edit"],
            "fake-sample-rate",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("'sample_rate' changed since the plan was displayed", err)
        self.assertFalse(out_dir.exists())

        # Unresolvable edited paths fail actionably, never as a raw traceback.
        # (Python <=3.12: resolve() raises on the symlink loop -> "cannot
        # resolve"; >=3.13: resolve() returns the loop path -> "not found".)
        root4 = self.tmp_dir / "gate_loop"
        self._make_valid_x8_project(root4)
        loop = self.tmp_dir / "loop.wav"
        os.symlink("loop.wav", loop)
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root4), "-o", str(out_dir), "--edit"],
            "symlink-loop",
            _TtyInput("y\n"),
            loop_target=loop,
        )
        self.assertEqual(rc, 1)
        self.assertIn("loop.wav", err)
        self.assertNotIn("Traceback", err)
        self.assertFalse(out_dir.exists())

        # The edited plan may not redirect the invocation's output directory
        # (issue #6 review decision: directory changes only via -o).
        root5 = self.tmp_dir / "gate_outdir"
        self._make_valid_x8_project(root5)
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root5), "-o", str(out_dir), "--edit"],
            "change-output-dir",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("differs from the invocation", err)
        self.assertNotIn("Traceback", err)
        self.assertFalse(out_dir.exists())

    def test_session_create_plan_out_backup_error_handled(self) -> None:
        """BackupError from the plan-out publish is handled cleanly, no traceback.

        Regression test for the publish_no_clobber fallback wrap (PR #18 review):
        the plan-out handler must catch BackupError, not just OSError. Injection
        uses the mandated os.link/os.replace seam (no hard-link support, then a
        failing fallback rename), so the real wrap fires end-to-end:
        os.replace failure -> wrapped BackupError -> plan-out handler catch."""
        root = self.tmp_dir / "plan_out_bkp_err"
        self._make_valid_x8_project(root)
        out_dir = self.tmp_dir / "plan_out_bkp_err_out"
        plan_out = self.tmp_dir / "plan.json"
        with (
            mock.patch(
                "stlipseven.backup.os.link",
                side_effect=OSError(errno.EXDEV, "Cross-device link"),
            ),
            mock.patch(
                "stlipseven.backup.os.replace",
                side_effect=OSError(errno.EIO, "simulated fallback rename failure"),
            ),
        ):
            rc, _, err = self._run_cli_session_edit(
                ["session", "create", str(root), "-o", str(out_dir), "--edit", "--plan-out", str(plan_out)],
                "noop",
                _TtyInput("y\n"),
            )
        self.assertEqual(rc, 1)
        self.assertIn("cannot write plan output", err)
        # The real wrap fired end-to-end: the chained BackupError message surfaces.
        self.assertIn("Failed to publish", err)
        self.assertNotIn("Traceback", err)
        self.assertFalse(plan_out.exists())
        # The handler returned before any archive write.
        existing = list(out_dir.rglob("*.mka")) if out_dir.exists() else []
        self.assertEqual(existing, [])

    def test_session_create_edit_approved_changes(self) -> None:
        """Approved edits: renames, MIX inclusion, selection, cross-folder assembly."""
        # Rename + --plan-out preserves the final edited plan for audit.
        root = self.tmp_dir / "edit_rename"
        self._make_valid_x8_project(root)
        out_dir = self.tmp_dir / "edit_rename_out"
        plan_out = self.tmp_dir / "approved_plan.json"
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root), "-o", str(out_dir), "--edit", "--plan-out", str(plan_out)],
            "rename",
            _TtyInput("y\n"),
        )
        self._assert_approval_rc(rc, err, out_dir)
        self.assertTrue(plan_out.is_file())
        approved = json.loads(plan_out.read_text(encoding="utf-8"))
        self.assertEqual(approved["schema_version"], 3)
        names = [t["logical_name"] for t in approved["projects"][0]["selected_tracks"]]
        self.assertIn("Edited Name", names)
        track_ids = [t["track_id"] for t in approved["projects"][0]["selected_tracks"]]
        self.assertIn("track-edited", track_ids)
        # Transient plan state is never persisted to preferences.
        self.assertFalse(Path(os.environ["STLIPSEVEN_CONFIG"]).exists())
        if is_mka_supported():
            archive = out_dir / "260924_0038.mka"
            self.assertTrue(archive.is_file(), err)
            rc, out, _ = _run_cli_session(["inspect", str(archive), "--json"], stdin=io.StringIO(""))
            self.assertEqual(rc, 0)
            manifest = json.loads(out)["manifest"]
            self.assertIn("Edited Name", [t["logical_name"] for t in manifest["tracks"]])

        # MIX inclusion: the reviewed plan can archive the MIX as a track.
        root2 = self.tmp_dir / "edit_mix"
        self._make_valid_x8_project(root2)
        out2 = self.tmp_dir / "edit_mix_out"
        plan_out2 = self.tmp_dir / "mix_plan.json"
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root2), "-o", str(out2), "--edit", "--plan-out", str(plan_out2)],
            "include-mix",
            _TtyInput("y\n"),
        )
        self._assert_approval_rc(rc, err, out2)
        proj2 = json.loads(plan_out2.read_text(encoding="utf-8"))["projects"][0]
        self.assertEqual(proj2["excluded_sources"], [])
        self.assertIn("mix", [t["role"] for t in proj2["selected_tracks"]])
        if is_mka_supported():
            rc, out, _ = _run_cli_session(
                ["inspect", str(out2 / "260924_0038.mka"), "--json"], stdin=io.StringIO("")
            )
            self.assertEqual(len(json.loads(out)["manifest"]["tracks"]), 4)

        # Track selection: an excluded pair stays accounted but is not archived.
        root3 = self.tmp_dir / "edit_exclude"
        self._make_valid_x8_project(root3)
        out3 = self.tmp_dir / "edit_exclude_out"
        plan_out3 = self.tmp_dir / "exclude_plan.json"
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root3), "-o", str(out3), "--edit", "--plan-out", str(plan_out3)],
            "exclude-first",
            _TtyInput("y\n"),
        )
        self._assert_approval_rc(rc, err, out3)
        proj3 = json.loads(plan_out3.read_text(encoding="utf-8"))["projects"][0]
        self.assertEqual(len(proj3["selected_tracks"]), 2)
        self.assertEqual(len(proj3["excluded_sources"]), 2)  # MIX + excluded pair
        if is_mka_supported():
            rc, out, _ = _run_cli_session(
                ["inspect", str(out3 / "260924_0038.mka"), "--json"], stdin=io.StringIO("")
            )
            self.assertEqual(len(json.loads(out)["manifest"]["tracks"]), 2)

        # Explicit cross-folder assembly: a project split across folders is
        # completed by moving the discovered entries. Discovery alone never
        # merges the identical prefix across the folder boundary.
        root4 = self.tmp_dir / "edit_xfolder"
        _write_test_wav(root4 / "takeA" / "P_1-2.WAV", channels=2)
        _write_test_wav(root4 / "takeA" / "P_3-4.WAV", channels=2)
        _write_test_wav(root4 / "takeA" / "P_MIX.WAV", channels=2)
        _write_test_wav(root4 / "takeB" / "P_5-6.WAV", channels=2)
        out4 = self.tmp_dir / "edit_xfolder_out"
        rc, out, _ = _run_cli_session(
            ["session", "create", str(root4), "-o", str(out4)], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["project_count"], 2)
        plan_out4 = self.tmp_dir / "xfolder_plan.json"
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root4), "-o", str(out4), "--edit", "--plan-out", str(plan_out4)],
            "merge-projects",
            _TtyInput("y\n"),
        )
        self._assert_approval_rc(rc, err, out4)
        approved4 = json.loads(plan_out4.read_text(encoding="utf-8"))
        self.assertEqual(approved4["project_count"], 1)
        self.assertEqual(len(approved4["projects"][0]["selected_tracks"]), 3)
        if is_mka_supported():
            archives = list(out4.rglob("*.mka"))
            self.assertEqual(len(archives), 1)
            rc, out, _ = _run_cli_session(["inspect", str(archives[0]), "--json"], stdin=io.StringIO(""))
            self.assertEqual(len(json.loads(out)["manifest"]["tracks"]), 3)

        # Output choices: an approved edited output_path is honored (a3).
        root5 = self.tmp_dir / "edit_output"
        self._make_valid_x8_project(root5)
        out5 = self.tmp_dir / "edit_output_out"
        plan_out5 = self.tmp_dir / "output_plan.json"
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root5), "-o", str(out5), "--edit", "--plan-out", str(plan_out5)],
            "rename-output",
            _TtyInput("y\n"),
        )
        self._assert_approval_rc(rc, err, out5)
        approved5 = json.loads(plan_out5.read_text(encoding="utf-8"))
        self.assertTrue(approved5["projects"][0]["output_path"].endswith("edited-name.mka"))
        if is_mka_supported():
            self.assertTrue((out5 / "edited-name.mka").is_file(), err)
            self.assertFalse((out5 / "260924_0038.mka").exists())

    def test_session_create_edit_overrides(self) -> None:
        """Common-start override and originator reclassification rules."""

        def two_mono(folder: Path, **kw) -> None:
            folder.mkdir(parents=True, exist_ok=True)
            _write_test_wav(folder / "P_1.WAV", channels=1, **kw)
            _write_test_wav(folder / "P_2.WAV", channels=1, **kw)

        # Missing BWF timing (zeroed time reference) with equal frame counts is
        # not approvable as detected...
        root = self.tmp_dir / "ov_missing_tr"
        two_mono(root, time_ref=0)
        out_dir = self.tmp_dir / "ov_missing_tr_out"
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root), "-o", str(out_dir), "--edit"],
            "noop",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("missing BWF time reference", err)
        # ...but approvable through the explicit common-start override.
        plan_out = self.tmp_dir / "override_plan.json"
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root), "-o", str(out_dir), "--edit", "--plan-out", str(plan_out)],
            "common-start-override",
            _TtyInput("y\n"),
        )
        self._assert_approval_rc(rc, err, out_dir)
        approved = json.loads(plan_out.read_text(encoding="utf-8"))
        self.assertTrue(approved["projects"][0]["common_start_override"])
        if is_mka_supported():
            archive = out_dir / "P.mka"
            self.assertTrue(archive.is_file(), err)
            rc, out, _ = _run_cli_session(["inspect", str(archive), "--json"], stdin=io.StringIO(""))
            self.assertEqual(rc, 0)
            manifest = json.loads(out)["manifest"]
            self.assertEqual(manifest["schema_version"], 3)
            self.assertEqual(manifest["alignment"]["strategy"], "common-start-override")
            self.assertIsNone(manifest["alignment"]["bwf_time_reference_samples"])

        # The override cannot excuse unequal frame counts.
        root2 = self.tmp_dir / "ov_unequal"
        root2.mkdir()
        _write_test_wav(root2 / "P_1.WAV", channels=1, time_ref=0, frames=1000)
        _write_test_wav(root2 / "P_2.WAV", channels=1, time_ref=0, frames=2000)
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root2), "-o", str(self.tmp_dir / "ov_unequal_out"), "--edit"],
            "common-start-override",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("unequal frame counts", err)

        # The override cannot excuse conflicting timestamps.
        root3 = self.tmp_dir / "ov_conflicting"
        root3.mkdir()
        _write_test_wav(root3 / "P_1.WAV", channels=1, time_ref=100)
        _write_test_wav(root3 / "P_2.WAV", channels=1, time_ref=200)
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root3), "-o", str(self.tmp_dir / "ov_conflicting_out"), "--edit"],
            "common-start-override",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("conflicting BWF time references", err)

        # Conflicting originators require explicit manual reclassification.
        root4 = self.tmp_dir / "ov_originator"
        root4.mkdir()
        _write_test_wav(root4 / "P_1.WAV", channels=1, originator="TASCAM X8")
        _write_test_wav(root4 / "P_2.WAV", channels=1, originator="Other Recorder")
        out4 = self.tmp_dir / "ov_originator_out"
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root4), "-o", str(out4), "--edit"],
            "noop",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("conflicting BWF originators", err)
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root4), "-o", str(out4), "--edit"],
            "originator-classification",
            _TtyInput("y\n"),
        )
        self._assert_approval_rc(rc, err, out4)
        if is_mka_supported():
            # The reclassification is recorded in the archive manifest (audit).
            rc, out, _ = _run_cli_session(
                ["inspect", str(out4 / "P.mka"), "--json"], stdin=io.StringIO("")
            )
            self.assertEqual(rc, 0)
            manifest = json.loads(out)["manifest"]
            self.assertEqual(
                manifest["originator_classification"], "Tascam Portacapture X8 (reviewed)"
            )

        # A missing originator may be accepted only through the reviewed plan.
        root5 = self.tmp_dir / "ov_missing_org"
        two_mono(root5, originator=None)
        out5 = self.tmp_dir / "ov_missing_org_out"
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root5), "-o", str(out5), "--edit"],
            "noop",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("missing BWF originator", err)
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root5), "-o", str(out5), "--edit"],
            "originator-classification",
            _TtyInput("y\n"),
        )
        self._assert_approval_rc(rc, err, out5)

        # The override cannot excuse sample-rate mismatches (a1).
        root6 = self.tmp_dir / "ov_rate"
        root6.mkdir()
        _write_test_wav(root6 / "P_1.WAV", channels=1, time_ref=0, sample_rate=44100)
        _write_test_wav(root6 / "P_2.WAV", channels=1, time_ref=0, sample_rate=48000)
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root6), "-o", str(self.tmp_dir / "ov_rate_out"), "--edit"],
            "common-start-override",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("conflicting sample rates", err)

        # The override cannot excuse sample-format/bit-depth mismatches (a1).
        root7 = self.tmp_dir / "ov_format"
        root7.mkdir()
        _write_test_wav(root7 / "P_1.WAV", channels=1, time_ref=0, bit_depth=16)
        _write_test_wav(root7 / "P_2.WAV", channels=1, time_ref=0, bit_depth=24)
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root7), "-o", str(self.tmp_dir / "ov_format_out"), "--edit"],
            "common-start-override",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("conflicting sample format/bit depth", err)

    def test_session_create_plan_out_audit(self) -> None:
        """--plan-out writes only the approved plan, no-clobber, prefs untouched."""
        root = self.tmp_dir / "planout_root"
        self._make_valid_x8_project(root)
        out_dir = self.tmp_dir / "planout_out"
        plan_out = self.tmp_dir / "plan.json"

        # Non-TTY without --yes: no approval, no plan-out.
        rc, _, _ = _run_cli_session(
            ["session", "create", str(root), "-o", str(out_dir), "--plan-out", str(plan_out)],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0)
        self.assertFalse(plan_out.exists())

        # --yes approves: plan-out preserves the approved plan for audit.
        rc, _, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out_dir), "--yes", "--plan-out", str(plan_out)],
            stdin=io.StringIO(""),
        )
        self._assert_approval_rc(rc, err, out_dir)
        self.assertTrue(plan_out.is_file())
        approved = json.loads(plan_out.read_text(encoding="utf-8"))
        self.assertEqual(approved["schema"], "stlipseven.session-plan")
        self.assertEqual(approved["project_count"], 1)
        if is_mka_supported():
            self.assertTrue((out_dir / "260924_0038.mka").is_file())
        # Transient plan state is never persisted to preferences.
        self.assertFalse(Path(os.environ["STLIPSEVEN_CONFIG"]).exists())

        # No-clobber: an existing plan-out path fails before any archive write.
        out_dir2 = self.tmp_dir / "planout_out2"
        rc, _, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out_dir2), "--yes", "--plan-out", str(plan_out)],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 1)
        self.assertIn("refusing to overwrite existing plan output", err)
        self.assertFalse(out_dir2.exists())

        # Collision with an archive output path fails before any write.
        out_dir3 = self.tmp_dir / "planout_out3"
        out_dir3.mkdir()
        colliding = out_dir3 / "260924_0038.mka"
        rc, _, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out_dir3), "--yes", "--plan-out", str(colliding)],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 1)
        self.assertIn("collides with a session archive output", err)
        self.assertEqual(list(out_dir3.rglob("*.mka")), [])

        # Missing plan-out parent directory is actionable.
        rc, _, err = _run_cli_session(
            [
                "session", "create", str(root), "-o", str(out_dir3), "--yes",
                "--plan-out", str(self.tmp_dir / "no_such_dir" / "plan.json"),
            ],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 1)
        self.assertIn("plan output directory does not exist", err)

        # The saved output-directory preference still drives the default target.
        from stlipseven.config import StlipSevenConfig, save_config

        pref_dir = self.tmp_dir / "pref_out"
        save_config(StlipSevenConfig(backup_output_dir=str(pref_dir)))
        rc, _, err = _run_cli_session(["session", "create", str(root), "--yes"], stdin=io.StringIO(""))
        self._assert_approval_rc(rc, err, pref_dir)
        if is_mka_supported():
            self.assertTrue((pref_dir / "260924_0038.mka").is_file())

    # ------------------------------------------------------------------
    # Session archive creation & inspection (issue #3, parent #1)
    # ------------------------------------------------------------------

    def _make_rich_x8_project(self, folder: Path, prefix: str = "260924_0038") -> dict:
        """Mixed mono/stereo project carrying UMID, coding history, cues, and tempo."""
        umid = bytes(range(64))
        coding = "A=PCM,F=44100,W=24,M=mono\r\n"
        _write_test_wav(
            folder / f"{prefix}_1.WAV",
            channels=1,
            umid=umid,
            coding_history=coding,
            cue_markers=[(1, 100, "Hit"), (2, 500, "")],
            bpm=123.5,
        )
        _write_test_wav(folder / f"{prefix}_3-4.WAV", channels=2)
        _write_test_wav(folder / f"{prefix}_MIX.WAV", channels=2)
        return {"umid": umid, "coding": coding}

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_create_approval_creates_validated_archive(self) -> None:
        """Interactive approval creates one validated .mka; inspect reports it read-only."""
        root = self.tmp_dir / "rich"
        meta = self._make_rich_x8_project(root)
        out_dir = self.tmp_dir / "session_out"
        sources_before = {p.name: p.read_bytes() for p in root.rglob("*.WAV")}
        rc, out, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out_dir)], stdin=_TtyInput("y\n")
        )
        self.assertEqual(rc, 0, err)
        archive = out_dir / "260924_0038.mka"
        self.assertTrue(archive.is_file(), err)
        # The plan is displayed on stdout in the same invocation.
        self.assertEqual(json.loads(out)["schema"], "stlipseven.session-plan")
        self.assertIn("Created session archive", err)
        # Sources are never modified or deleted.
        self.assertEqual({p.name: p.read_bytes() for p in root.rglob("*.WAV")}, sources_before)

        # Inspect dispatches by the session manifest and leaves the archive untouched.
        before_bytes = archive.read_bytes()
        before_mtime = archive.stat().st_mtime_ns
        rc, out, err = _run_cli_session(["inspect", str(archive), "--json"], stdin=io.StringIO(""))
        self.assertEqual(rc, 0, err)
        self.assertEqual(archive.read_bytes(), before_bytes)
        self.assertEqual(archive.stat().st_mtime_ns, before_mtime)
        report = json.loads(out)
        self.assertTrue(report["valid"], report["errors"])
        self.assertEqual(report["project_id"], "260924_0038")
        self.assertEqual(report["validation"]["manifest_schema"], "pass")
        self.assertEqual(report["validation"]["legacy_manifest_absent"], "pass")
        self.assertEqual(report["validation"]["container_mapping"], "pass")

        manifest = report["manifest"]
        self.assertEqual(manifest["schema"], "stlipseven.session-archive")
        self.assertEqual(manifest["schema_version"], 3)
        self.assertEqual(manifest["alignment"]["strategy"], "common-timeline-zero")
        self.assertEqual(manifest["alignment"]["bwf_time_reference_samples"], _X8_TIME_REF)
        self.assertEqual(manifest["frame_count"], 1000)
        tracks = {t["track_id"]: t for t in manifest["tracks"]}
        # MIX excluded; mono and stereo keep their real channel counts.
        self.assertEqual(set(tracks), {"track-1", "track-3-4"})
        expected = {
            "track-1": (root / "260924_0038_1.WAV", 1, "mono"),
            "track-3-4": (root / "260924_0038_3-4.WAV", 2, "stereo"),
        }
        uids = set()
        for tid, (wav_path, channels, layout) in expected.items():
            t = tracks[tid]
            self.assertEqual(t["channels"], channels)
            self.assertEqual(t["layout"], layout)
            self.assertEqual(t["frame_count"], 1000)
            self.assertEqual(t["sample_rate"], 44100)
            self.assertEqual(t["bit_depth"], 24)
            self.assertEqual(t["bwf_time_reference"], _X8_TIME_REF)
            self.assertEqual(t["source_filename"], wav_path.name)
            # Independently computed payload hash (test-side RIFF walk + SHA-256).
            self.assertEqual(
                t["payload_sha256"], hashlib.sha256(_wav_payload_bytes(wav_path)).hexdigest()
            )
            self.assertIsInstance(t["container_track_uid"], int)
            self.assertGreater(t["container_track_uid"], 0)
            uids.add(t["container_track_uid"])
        self.assertEqual(len(uids), 2, "container TrackUIDs must be unique")

        # Metadata: parsed fields + raw base64 chunks preserved.
        t1 = tracks["track-1"]
        bext = t1["metadata"]["bext"]
        self.assertEqual(bext["originator"], _X8_ORIGINATOR)
        self.assertEqual(bext["time_reference_samples"], _X8_TIME_REF)
        self.assertEqual(bext["version"], 2)
        self.assertEqual(bext["umid_hex"], meta["umid"].hex())
        self.assertEqual(bext["coding_history"], meta["coding"].strip())
        self.assertEqual(t1["metadata"]["acid"], {"bpm": 123.5, "root": "C"})
        markers = {m["cue_id"]: m for m in t1["metadata"]["cue_markers"]}
        self.assertEqual(set(markers), {1, 2})
        self.assertEqual(markers[1]["sample_offset"], 100)
        self.assertEqual(markers[1]["label"], "Hit")
        self.assertEqual(markers[2]["sample_offset"], 500)
        self.assertEqual(markers[2]["label"], "Cue 2")
        raw = t1["metadata"]["raw"]
        self.assertEqual(set(raw), {"bext", "cue", "list", "acid"})
        # Raw bext chunk round-trips byte-exactly (independent fixture rebuild).
        self.assertEqual(
            base64.b64decode(raw["bext"][0]),
            _bext_chunk(
                _X8_ORIGINATOR, _X8_TIME_REF, umid=meta["umid"], coding_history=meta["coding"]
            ),
        )
        self.assertTrue(base64.b64decode(raw["cue"][0]).startswith(b"cue "))
        self.assertTrue(base64.b64decode(raw["list"][0]).startswith(b"LIST"))
        self.assertTrue(base64.b64decode(raw["acid"][0]).startswith(b"acid"))
        # The stereo track carries its own (plainer) metadata.
        self.assertEqual(tracks["track-3-4"]["metadata"]["bext"]["umid_hex"], None)

        # Independent sample-for-sample proof: extract each container track by its
        # manifest TrackUID (test-side mkvmerge -J mapping) and compare payloads.
        proc = subprocess.run(
            ["mkvmerge", "-J", str(archive)], capture_output=True, text=True, check=True
        )
        info = json.loads(proc.stdout)
        by_uid = {
            t["properties"]["uid"]: t for t in info["tracks"] if t.get("type") == "audio"
        }
        extract_dir = Path(tempfile.mkdtemp(prefix="extract_", dir=self.tmp_dir))
        for tid, (wav_path, _channels, _layout) in expected.items():
            uid = tracks[tid]["container_track_uid"]
            self.assertIn(uid, by_uid)
            out_wav = extract_dir / f"{tid}.wav"
            subprocess.run(
                ["mkvextract", str(archive), "tracks", f"{by_uid[uid]['id']}:{out_wav}"],
                capture_output=True,
                check=True,
            )
            self.assertEqual(_wav_payload_bytes(out_wav), _wav_payload_bytes(wav_path))

        # Bare-path shorthand routes to inspect; dispatch is by content, not suffix.
        rc, out, _ = _run_cli_session([str(archive), "--json"], stdin=io.StringIO(""))
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["project_id"], "260924_0038")
        disguised = self.tmp_dir / "archive.bin"
        shutil.copyfile(archive, disguised)
        rc, out, _ = _run_cli_session(["inspect", str(disguised), "--json"], stdin=io.StringIO(""))
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["manifest"]["schema"], "stlipseven.session-archive")

        # Text (non-JSON) inspection reports the project and logical tracks.
        rc, out, _ = _run_cli_session(["inspect", str(archive)], stdin=io.StringIO(""))
        self.assertEqual(rc, 0)
        self.assertIn("Project: 260924_0038", out)
        self.assertIn("track-1", out)
        self.assertIn("VALID", out)

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_create_yes_flag_and_write_safety(self) -> None:
        """--yes creates non-interactively; non-TTY/rejection/validation write nothing."""
        root = self.tmp_dir / "yesroot"
        self._make_valid_x8_project(root)
        out_dir = self.tmp_dir / "yes_out"
        rc, out, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out_dir), "--yes"], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 0, err)
        self.assertTrue((out_dir / "260924_0038.mka").is_file())
        self.assertEqual(json.loads(out)["schema"], "stlipseven.session-plan")

        # Non-TTY without --yes: clean exit, clear notice, nothing written.
        out2 = self.tmp_dir / "yes_out2"
        rc, out, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out2)], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 0)
        self.assertIn("--yes", err)
        self.assertFalse(out2.exists())

        # Interactive rejection writes nothing.
        out3 = self.tmp_dir / "yes_out3"
        rc, out, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out3)], stdin=_TtyInput("n\n")
        )
        self.assertEqual(rc, 0)
        self.assertIn("Aborted", out + err)
        self.assertFalse(out3.exists())

        # Validation failure writes nothing even with --yes.
        bad = self.tmp_dir / "yes_bad"
        _write_test_wav(bad / "B_1.WAV", channels=1, time_ref=100)
        _write_test_wav(bad / "B_2.WAV", channels=1, time_ref=200)
        out4 = self.tmp_dir / "yes_out4"
        rc, out, err = _run_cli_session(
            ["session", "create", str(bad), "-o", str(out4), "--yes"], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 1)
        self.assertFalse(out4.exists())

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_create_never_overwrites_existing_archive(self) -> None:
        """Existing outputs are never overwritten; failed runs leave no staging dirs."""
        root = self.tmp_dir / "ovr"
        self._make_valid_x8_project(root)
        out_dir = self.tmp_dir / "ovr_out"
        rc, _, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out_dir), "--yes"], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 0, err)
        archive = out_dir / "260924_0038.mka"
        before_bytes = archive.read_bytes()
        before_mtime = archive.stat().st_mtime_ns

        rc, out, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out_dir), "--yes"], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 1)
        self.assertIn("overwrite", err)
        self.assertEqual(archive.read_bytes(), before_bytes)
        self.assertEqual(archive.stat().st_mtime_ns, before_mtime)
        self.assertEqual([p for p in out_dir.iterdir() if p.name.startswith(".")], [])

    def test_session_create_missing_mkvtoolnix_fails_actionably(self) -> None:
        """Missing MKVToolNix is an actionable error with no silent format fallback."""
        root = self.tmp_dir / "notools"
        self._make_valid_x8_project(root)
        out_dir = self.tmp_dir / "notools_out"
        with mock.patch("stlipseven.backup.find_audio_binary", return_value=None):
            rc, out, err = _run_cli_session(
                ["session", "create", str(root), "-o", str(out_dir), "--yes"],
                stdin=io.StringIO(""),
            )
        self.assertEqual(rc, 1)
        self.assertIn("mkvtoolnix", err.lower())
        self.assertIn("brew install mkvtoolnix", err)
        self.assertIn("no fallback", err)
        self.assertNotIn("Traceback", err)
        self.assertFalse(out_dir.exists())

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_create_metadata_limit_exceeded_fails(self) -> None:
        """Exceeding the documented per-track metadata limit fails creation."""
        root = self.tmp_dir / "bigmeta"
        giant_cue = struct.pack("<4sI", b"cue ", 300_000) + b"\x00" * 300_000
        _write_test_wav(root / "B_1.WAV", channels=1, extra_chunks=(giant_cue,))
        _write_test_wav(root / "B_2.WAV", channels=1)
        out_dir = self.tmp_dir / "bigmeta_out"
        rc, out, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out_dir), "--yes"], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 1)
        self.assertIn("metadata limit", err)
        self.assertNotIn("Traceback", err)
        self.assertFalse(out_dir.exists() and any(out_dir.rglob("*.mka")))
        self.assertEqual([p for p in out_dir.iterdir() if p.name.startswith(".")] if out_dir.exists() else [], [])

    # ------------------------------------------------------------------
    # Session batch creation with independent failure semantics (issue #7)
    # ------------------------------------------------------------------

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_create_batch_creates_each_project_deterministically(self) -> None:
        """A folder batch yields a reviewable plan; approval creates one .mka per
        project at deterministic unique paths; sources are never modified."""
        root = self.tmp_dir / "batch_root"
        self._make_valid_x8_project(root / "takeA", prefix="260924_0038")
        self._make_valid_x8_project(root / "takeB", prefix="260924_0038")
        self._make_valid_x8_project(root / "takeC", prefix="260924_0039")
        out_dir = self.tmp_dir / "batch_out"
        sources_before = {p: p.read_bytes() for p in root.rglob("*.WAV")}

        rc, out, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out_dir), "--yes"], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 0, err)
        plan = json.loads(out)
        self.assertEqual(plan["project_count"], 3)
        outputs = [p["output_path"] for p in plan["projects"]]
        self.assertEqual(len(set(outputs)), 3, "batch output paths must be unique")
        for path_str in outputs:
            self.assertTrue(Path(path_str).is_file(), err)
        # Same-prefix projects in different folders get distinct deterministic
        # folder-tagged names instead of colliding on one archive file.
        same_prefix = sorted(
            Path(p).name for p in outputs if Path(p).name.startswith("260924_0038")
        )
        self.assertEqual(len(same_prefix), 2)
        self.assertNotEqual(same_prefix[0], same_prefix[1])
        for name in same_prefix:
            self.assertTrue(name.startswith("260924_0038_"), name)
            self.assertTrue(name.endswith(".mka"), name)
        self.assertTrue((out_dir / "260924_0039.mka").is_file())
        self.assertEqual(err.count("Created session archive"), 3)
        # Sources are never modified or deleted.
        self.assertEqual({p: p.read_bytes() for p in root.rglob("*.WAV")}, sources_before)
        # Every archive reads back valid through the CLI inspect boundary.
        for proj in plan["projects"]:
            rc, out, err = _run_cli_session(
                ["inspect", proj["output_path"], "--json"], stdin=io.StringIO("")
            )
            self.assertEqual(rc, 0, err)
            report = json.loads(out)
            self.assertTrue(report["valid"], report["errors"])
            self.assertEqual(report["project_id"], proj["project_id"])
        # Deterministic: a fresh plan-only run reports identical output paths.
        rc, out, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out_dir)], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 0)
        self.assertEqual([p["output_path"] for p in json.loads(out)["projects"]], outputs)

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_create_batch_preflight_collision_blocks_all_writes(self) -> None:
        """An output collision in ANY project prevents all archive writes for
        the invocation (issue #7): the earlier project is not written either."""
        root = self.tmp_dir / "collide_root"
        self._make_valid_x8_project(root / "a_first", prefix="260924_0038")
        self._make_valid_x8_project(root / "b_second", prefix="260924_0039")
        out_dir = self.tmp_dir / "collide_out"
        out_dir.mkdir()
        existing = out_dir / "260924_0039.mka"
        existing.write_bytes(b"pre-existing archive")

        rc, out, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out_dir), "--yes"], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 1)
        self.assertIn("260924_0039", err)
        self.assertIn("overwrite", err)
        self.assertIn("no archives were written", err)
        self.assertNotIn("Traceback", err)
        # Preflight blocks the whole batch: the first project's archive was
        # NOT written before the collision was discovered.
        self.assertFalse((out_dir / "260924_0038.mka").exists())
        # The pre-existing file is untouched and no staging dirs remain.
        self.assertEqual(existing.read_bytes(), b"pre-existing archive")
        self.assertEqual([p for p in out_dir.iterdir() if p.name.startswith(".")], [])

    def test_session_create_batch_missing_tool_blocks_all_writes(self) -> None:
        """With the executable search path controlled to an empty directory,
        missing MKVToolNix fails the whole batch actionably — never a silent
        archive-format fallback (issue #7). Hermetic via STLIPSEVEN_TOOL_PATH."""
        root = self.tmp_dir / "batch_notools"
        self._make_valid_x8_project(root / "a_first", prefix="260924_0038")
        self._make_valid_x8_project(root / "b_second", prefix="260924_0039")
        out_dir = self.tmp_dir / "batch_notools_out"
        empty_bin = self.tmp_dir / "empty_bin"
        empty_bin.mkdir()

        rc, out, err = self._run_cli_with_tool_path(
            ["session", "create", str(root), "-o", str(out_dir), "--yes"], [empty_bin]
        )
        self.assertEqual(rc, 1)
        self.assertIn("mkvtoolnix", err.lower())
        self.assertIn("brew install mkvtoolnix", err)
        self.assertIn("no fallback", err)
        self.assertIn("no archives were written", err)
        self.assertNotIn("Traceback", err)
        self.assertFalse(out_dir.exists())

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_create_batch_later_failure_preserves_earlier_archives(self) -> None:
        """A simulated later failure (fake mkvmerge via controlled search path)
        keeps earlier archives present and valid, discards the failed archive's
        temporary output, and reports an honest partial failure naming the
        affected project (issue #7)."""
        root = self.tmp_dir / "partial_root"
        self._make_valid_x8_project(root / "a_first", prefix="260924_0038")
        self._make_valid_x8_project(root / "b_second", prefix="260924_0039")
        out_dir = self.tmp_dir / "partial_out"
        fake_bin, real_mkvmerge = self._make_fake_mkvmerge_dir()

        rc, out, err = self._run_cli_with_tool_path(
            ["session", "create", str(root), "-o", str(out_dir), "--yes"],
            [fake_bin, Path(real_mkvmerge).parent],
            {
                "STLIPSEVEN_TEST_REAL_MKVMERGE": real_mkvmerge,
                "STLIPSEVEN_TEST_FAIL_MATCH": "260924_0039",
            },
        )
        self.assertEqual(rc, 1)
        # Partial failure is reported accurately, naming the affected project.
        self.assertIn("Partial failure", err)
        self.assertIn("260924_0039", err)
        self.assertIn("injected failure", err)
        self.assertNotIn("Traceback", err)
        # The earlier archive completed, remains present, and reads back valid.
        earlier = out_dir / "260924_0038.mka"
        self.assertTrue(earlier.is_file(), err)
        rc, out, err = _run_cli_session(["inspect", str(earlier), "--json"], stdin=io.StringIO(""))
        self.assertEqual(rc, 0, err)
        self.assertTrue(json.loads(out)["valid"])
        # The failed project wrote no archive and left no temporary output.
        self.assertFalse((out_dir / "260924_0039.mka").exists())
        self.assertEqual([p for p in out_dir.iterdir() if p.name.startswith(".")], [])

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_create_batch_source_change_during_write_aborts_affected_only(self) -> None:
        """A source fingerprint change detected during writing (injected by a
        fake mkvmerge that tampers the later project's source mid-batch) aborts
        only the affected archive; completed archives are preserved (issue #7)."""
        root = self.tmp_dir / "tamper_root"
        self._make_valid_x8_project(root / "a_first", prefix="260924_0038")
        self._make_valid_x8_project(root / "b_second", prefix="260924_0039")
        out_dir = self.tmp_dir / "tamper_out"
        victim = root / "b_second" / "260924_0039_1-2.WAV"
        victim_before = victim.read_bytes()
        fake_bin, real_mkvmerge = self._make_fake_mkvmerge_dir()

        rc, out, err = self._run_cli_with_tool_path(
            ["session", "create", str(root), "-o", str(out_dir), "--yes"],
            [fake_bin, Path(real_mkvmerge).parent],
            {
                "STLIPSEVEN_TEST_REAL_MKVMERGE": real_mkvmerge,
                "STLIPSEVEN_TEST_TAMPER_FILE": str(victim),
            },
        )
        self.assertEqual(rc, 1)
        # The write-time fingerprint re-check caught the change; the affected
        # project is named in an honest partial-failure report.
        self.assertIn("changed since plan review", err)
        self.assertIn("260924_0039", err)
        self.assertIn("Partial failure", err)
        self.assertNotIn("Traceback", err)
        # The earlier archive completed and remains valid.
        earlier = out_dir / "260924_0038.mka"
        self.assertTrue(earlier.is_file(), err)
        rc, out, err = _run_cli_session(["inspect", str(earlier), "--json"], stdin=io.StringIO(""))
        self.assertEqual(rc, 0, err)
        self.assertTrue(json.loads(out)["valid"])
        # The affected archive was discarded together with its temporary output.
        self.assertFalse((out_dir / "260924_0039.mka").exists())
        self.assertEqual([p for p in out_dir.iterdir() if p.name.startswith(".")], [])
        # Proof the injection actually ran: the victim source was modified.
        self.assertNotEqual(victim.read_bytes(), victim_before)

    def test_session_create_batch_stale_input_blocks_all_writes(self) -> None:
        """A source changed during review (fake $EDITOR flips a payload byte)
        fails the whole batch closed: no project's archive is written (issue #7)."""
        root = self.tmp_dir / "stale_root"
        self._make_valid_x8_project(root / "a_first", prefix="260924_0038")
        self._make_valid_x8_project(root / "b_second", prefix="260924_0039")
        out_dir = self.tmp_dir / "stale_out"
        victim = root / "b_second" / "260924_0039_1-2.WAV"

        rc, out, err = self._run_cli_session_edit(
            ["session", "create", str(root), "-o", str(out_dir), "--edit"],
            "stale-source",
            _TtyInput("y\n"),
            stale_target=victim,
        )
        self.assertEqual(rc, 1)
        self.assertIn("changed since the plan was displayed", err)
        self.assertNotIn("Traceback", err)
        # Neither project's archive was written.
        existing = list(out_dir.rglob("*.mka")) if out_dir.exists() else []
        self.assertEqual(existing, [])

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_create_batch_preflight_detects_stale_input_at_approval(self) -> None:
        """A source changed during the interactive review window is caught by
        PREFLIGHT (not just edit-revalidation or the write-time gate): the
        whole batch is blocked and no archive is written for any project.
        Closes the issue-#7 gap where the preflight stale-input branches had
        no CLI-boundary test."""
        root = self.tmp_dir / "preflight_stale_root"
        self._make_valid_x8_project(root / "a_first", prefix="260924_0038")
        self._make_valid_x8_project(root / "b_second", prefix="260924_0039")
        out_dir = self.tmp_dir / "preflight_stale_out"
        victim = root / "b_second" / "260924_0039_1-2.WAV"
        victim_before = victim.read_bytes()

        rc, out, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out_dir)],
            stdin=_TamperingTtyInput("y\n", victim),
        )
        self.assertEqual(rc, 1)
        # The preflight layer caught the change (its own message prefix), naming
        # the affected project; the write-time gate never ran.
        self.assertIn("Preflight error", err)
        self.assertIn("260924_0039", err)
        self.assertIn("changed since plan review", err)
        self.assertIn("no archives were written", err)
        self.assertNotIn("Traceback", err)
        # Batch blocking: the earlier project's archive was NOT written either.
        self.assertFalse((out_dir / "260924_0038.mka").exists())
        self.assertFalse((out_dir / "260924_0039.mka").exists())
        # Proof the simulation ran: the victim source really changed on disk.
        self.assertNotEqual(victim.read_bytes(), victim_before)

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_create_batch_preflight_detects_duplicate_output_paths(self) -> None:
        """Two same-folder projects whose prefixes sanitize to the same output
        name still collide after discovery's folder-tagging; preflight's
        batch-internal duplicate check blocks the whole batch (issue #7
        output-collision criterion). Prefix "x\\y" sanitizes to "y"
        (backslash -> slash -> last path segment)."""
        root = self.tmp_dir / "dup_out_root"
        folder = root / "takes"
        self._make_valid_x8_project(folder, prefix="x\\y")
        self._make_valid_x8_project(folder, prefix="y")
        out_dir = self.tmp_dir / "dup_out_out"

        rc, out, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out_dir), "--yes"], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 1)
        plan = json.loads(out)
        self.assertEqual(plan["project_count"], 2)
        outputs = [p["output_path"] for p in plan["projects"]]
        # The sanitize collision survives folder-tagging (same folder -> same tag).
        self.assertEqual(outputs[0], outputs[1])
        self.assertIn("Preflight error", err)
        self.assertIn("output path collides", err)
        self.assertIn("no archives were written", err)
        self.assertNotIn("Traceback", err)
        existing = list(out_dir.rglob("*.mka")) if out_dir.exists() else []
        self.assertEqual(existing, [])

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_inspect_schema_enforcement_and_legacy_dispatch(self) -> None:
        """Corrupt session manifests fail explicitly; legacy .mka keeps legacy inspect."""
        root = self.tmp_dir / "badschema"
        self._make_valid_x8_project(root)
        wav = root / "260924_0038_1-2.WAV"
        bad_json = self.tmp_dir / "session.json"
        bad_json.write_text(
            json.dumps({"schema": "stlipseven.session-archive", "schema_version": 99}),
            encoding="utf-8",
        )
        bad_mka = self.tmp_dir / "bad.mka"
        subprocess.run(
            [
                "mkvmerge", "-o", str(bad_mka),
                "--attachment-name", "session.json",
                "--attachment-mime-type", "application/json",
                "--attach-file", str(bad_json),
                str(wav),
            ],
            capture_output=True,
            check=True,
        )
        rc, out, err = _run_cli_session(["inspect", str(bad_mka), "--json"], stdin=io.StringIO(""))
        self.assertEqual(rc, 1)
        report = json.loads(out)
        self.assertFalse(report["valid"])
        self.assertTrue(
            any("schema_version" in e for e in report["errors"]), report["errors"]
        )
        self.assertNotIn("Traceback", err)

        # Legacy per-file .mka backups (manifest.json) are NOT session-dispatched.
        demo = self.tmp_dir / "legacy.wav"
        generate_demo_tp7_wav(demo, duration_seconds=0.2, active_pairs=(1,))
        legacy_dir = self.tmp_dir / "legacy_out"
        rc, _, err = _run_cli_session(
            ["backup", str(demo), "--format", "mka", "-o", str(legacy_dir)],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0, err)
        legacy_mka = next(legacy_dir.rglob("*.mka"))
        rc, out, err = _run_cli_session(["inspect", str(legacy_mka), "--json"], stdin=io.StringIO(""))
        self.assertEqual(rc, 0, err)
        legacy_report = json.loads(out)
        self.assertIn("active_pair_count", legacy_report)
        self.assertNotIn("project_id", legacy_report)

    # ------------------------------------------------------------------
    # Session cached analysis & threshold-aware inspection (issue #8, parent #1)
    # ------------------------------------------------------------------

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_create_stores_cached_analysis(self) -> None:
        """Creation stores per-track measurements + labeled session BPM/key (v3)."""
        root = self.tmp_dir / "anal_src"
        _write_x8_synth_wav(root / "260924_0038_1.WAV", 1, mode="click", bpm=120.0)
        _write_x8_synth_wav(root / "260924_0038_2.WAV", 1, mode="silent")
        _write_x8_synth_wav(root / "260924_0038_3-4.WAV", 2, mode="click", bpm=120.0)
        out_dir = self.tmp_dir / "anal_out"
        rc, _out, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out_dir), "--yes",
             "--threshold-db", "-60"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0, err)
        archive = out_dir / "260924_0038.mka"
        self.assertTrue(archive.is_file(), err)

        rc, out, err = _run_cli_session(
            ["inspect", str(archive), "--json", "--threshold-db", "-60"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0, err)
        report = json.loads(out)
        manifest = report["manifest"]
        self.assertEqual(manifest["schema_version"], 3)
        tracks = {t["track_id"]: t for t in manifest["tracks"]}
        self.assertEqual(set(tracks), {"track-1", "track-2", "track-3-4"})

        # Per-track role + threshold-independent measurements (peak checked
        # against an independent test-side calculation from the fixture bytes).
        self.assertEqual(tracks["track-1"]["role"], "track")
        self.assertEqual(tracks["track-3-4"]["role"], "track")
        a1 = tracks["track-1"]["analysis"]
        self.assertFalse(a1["is_digital_zero"])
        self.assertAlmostEqual(
            a1["peak_db"], _wav_expected_peak_dbfs(root / "260924_0038_1.WAV"), places=6
        )
        self.assertIsNotNone(a1["rms_db"])
        a2 = tracks["track-2"]["analysis"]
        self.assertTrue(a2["is_digital_zero"])
        self.assertIsNone(a2["peak_db"])
        self.assertIsNone(a2["rms_db"])

        # Session-level cached analysis labeled with its settings.
        analysis = manifest["analysis"]
        self.assertEqual(analysis["threshold_db"], -60.0)
        self.assertEqual(analysis["tempo_track"], "track-1")
        self.assertEqual(analysis["tempo_track_selection"], "auto")
        self.assertIsNotNone(analysis["bpm"])
        self.assertAlmostEqual(analysis["bpm"], 120.0, delta=0.51)
        self.assertGreaterEqual(analysis["bpm_confidence"], 0.0)
        self.assertLessEqual(analysis["bpm_confidence"], 1.0)

        # Inspection derives active states under the current threshold from the
        # cached measurements: the silent track stays archived but inactive.
        insp = report["analysis"]
        self.assertEqual(insp["status"], "cached")
        states = {t["track_id"]: t for t in insp["tracks"]}
        self.assertTrue(states["track-1"]["active"])
        self.assertFalse(states["track-2"]["active"])
        self.assertTrue(states["track-3-4"]["active"])
        self.assertFalse(insp["threshold_changed"])

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_inspect_threshold_derivation_is_read_only(self) -> None:
        """Inspect derives active flags under the current threshold; bytes/mtime
        and cached BPM/key never change."""
        root = self.tmp_dir / "thr_src"
        # Quiet C4 sine peaks near -40 dBFS; the loud triad near -10 dBFS.
        _write_x8_synth_wav(root / "260924_0038_1.WAV", 1, mode="tone",
                            midi_notes=(60,), amplitude=0.01)
        _write_x8_synth_wav(root / "260924_0038_2.WAV", 1, mode="tone",
                            midi_notes=(60, 64, 67), amplitude=0.3)
        out_dir = self.tmp_dir / "thr_out"
        archive = self._create_session_archive(root, out_dir)
        digest_before = hashlib.sha256(archive.read_bytes()).hexdigest()
        mtime_before = archive.stat().st_mtime_ns

        rc, out, err = _run_cli_session(
            ["inspect", str(archive), "--json"], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 0, err)
        default_report = json.loads(out)
        default_states = {t["track_id"]: t["active"] for t in default_report["analysis"]["tracks"]}
        self.assertEqual(default_states, {"track-1": True, "track-2": True})

        # A higher current threshold reclassifies the quiet track only.
        rc, out, err = _run_cli_session(
            ["inspect", str(archive), "--json", "--threshold-db", "-30"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0, err)
        raised = json.loads(out)
        raised_states = {t["track_id"]: t["active"] for t in raised["analysis"]["tracks"]}
        self.assertEqual(raised_states, {"track-1": False, "track-2": True})
        self.assertTrue(raised["analysis"]["threshold_changed"])
        self.assertEqual(raised["analysis"]["current_threshold_db"], -30.0)
        self.assertEqual(raised["analysis"]["creation_threshold_db"], -70.0)
        # Cached BPM/key are labeled with their creation settings and never
        # re-analyzed or mutated by inspection under a different threshold.
        for key in ("bpm", "bpm_confidence", "key_root", "key_scale",
                    "key_confidence", "tempo_track", "tempo_track_selection"):
            self.assertEqual(
                raised["analysis"][key], default_report["analysis"][key], key
            )
        self.assertEqual(raised["analysis"]["tempo_track"], "track-1")

        # The archive itself is untouched: identical bytes and mtime.
        self.assertEqual(hashlib.sha256(archive.read_bytes()).hexdigest(), digest_before)
        self.assertEqual(archive.stat().st_mtime_ns, mtime_before)

        # Human-readable format surfaces the cached analysis block.
        rc, out, err = _run_cli_session(
            ["inspect", str(archive), "--threshold-db", "-30"], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("Analysis (cached at creation; threshold -70.0 dBFS", out)
        self.assertIn("active=no", out)
        self.assertIn("differs from the creation threshold", out)

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_create_tempo_track_selection(self) -> None:
        """Auto tempo track skips silent tracks; explicit missing/silent fails."""
        root = self.tmp_dir / "tempo_src"
        _write_x8_synth_wav(root / "260924_0038_1.WAV", 1, mode="silent")
        _write_x8_synth_wav(root / "260924_0038_2.WAV", 1, mode="click", bpm=120.0)

        # Auto: the lowest-numbered ACTIVE non-MIX track (track-1 is silent).
        out_auto = self.tmp_dir / "tempo_auto"
        archive = self._create_session_archive(root, out_auto)
        rc, out, err = _run_cli_session(
            ["inspect", str(archive), "--json"], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 0, err)
        analysis = json.loads(out)["manifest"]["analysis"]
        self.assertEqual(analysis["tempo_track"], "track-2")
        self.assertEqual(analysis["tempo_track_selection"], "auto")
        self.assertAlmostEqual(analysis["bpm"], 120.0, delta=0.51)

        # Explicit active choice is honored and labeled.
        out_explicit = self.tmp_dir / "tempo_explicit"
        rc, _out, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out_explicit), "--yes",
             "--tempo-track", "2"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0, err)
        rc, out, err = _run_cli_session(
            ["inspect", str(out_explicit / "260924_0038.mka"), "--json"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0, err)
        analysis = json.loads(out)["manifest"]["analysis"]
        self.assertEqual(analysis["tempo_track"], "track-2")
        self.assertEqual(analysis["tempo_track_selection"], "explicit")

        # Explicit silent choice fails actionably and writes nothing.
        out_silent = self.tmp_dir / "tempo_silent"
        rc, _out, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out_silent), "--yes",
             "--tempo-track", "1"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 1)
        self.assertIn("silent", err)
        self.assertIn("--tempo-track 1", err)
        self.assertNotIn("Traceback", err)
        self.assertFalse((out_silent / "260924_0038.mka").exists())

        # Explicit missing choice fails actionably and writes nothing.
        out_missing = self.tmp_dir / "tempo_missing"
        rc, _out, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out_missing), "--yes",
             "--tempo-track", "3"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 1)
        self.assertIn("matches no non-MIX logical track", err)
        self.assertNotIn("Traceback", err)
        self.assertFalse((out_missing / "260924_0038.mka").exists())

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_create_tempo_track_widened_range(self) -> None:
        """--tempo-track takes any positive integer (the argparse cap is lifted)."""
        root = self.tmp_dir / "tempo_wide" / "Take"
        _write_x8_synth_wav(root / "01_Click.wav", 1, mode="click", bpm=120.0)
        _write_x8_synth_wav(root / "02_Click.wav", 1, mode="click", bpm=120.0)

        # Explicit selection works in a generic (numbered-convention) project.
        out_ok = self.tmp_dir / "tempo_wide_ok"
        rc, _out, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out_ok), "--yes",
             "--tempo-track", "2"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0, err)
        rc, out, err = _run_cli_session(
            ["inspect", str(out_ok / "Take.mka"), "--json"], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 0, err)
        analysis = json.loads(out)["manifest"]["analysis"]
        self.assertEqual(analysis["tempo_track"], "track-2")
        self.assertEqual(analysis["tempo_track_selection"], "explicit")

        # Beyond the old 1..99 cap the value now parses and fails only at
        # creation when it matches no logical track (no argparse "invalid choice").
        out_big = self.tmp_dir / "tempo_wide_big"
        rc, _out, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out_big), "--yes",
             "--tempo-track", "150"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 1)
        self.assertIn("--tempo-track 150", err)
        self.assertIn("matches no non-MIX logical track", err)
        self.assertNotIn("invalid choice", err)
        self.assertFalse((out_big / "Take.mka").exists())

        # Non-positive choices fail fast, before any archive write.
        for value in ("0", "-3"):
            out_bad = self.tmp_dir / f"tempo_wide_bad_{value}"
            rc, _out, err = _run_cli_session(
                ["session", "create", str(root), "-o", str(out_bad), "--yes",
                 "--tempo-track", value],
                stdin=io.StringIO(""),
            )
            self.assertEqual(rc, 2)
            self.assertIn("positive integer", err)
            self.assertFalse((out_bad / "Take.mka").exists())

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_create_tempo_track_nonpositive_library_check(self) -> None:
        """Creation-time check fails closed for library callers (CLI fast-fail bypass)."""
        from stlipseven.session import discover_session_plan
        from stlipseven.session_archive import SessionArchiveError, create_session_archive

        root = self.tmp_dir / "tempo_lib" / "Take"
        _write_test_wav(root / "01_Kick.wav", channels=1)
        plan = discover_session_plan(root, self.tmp_dir / "tempo_lib_out")
        self.assertEqual(len(plan.projects), 1)
        proj = plan.projects[0]
        self.assertTrue(proj.is_valid, proj.errors)
        with self.assertRaises(SessionArchiveError) as ctx:
            create_session_archive(proj, tempo_track=0)
        self.assertIn("positive integer", str(ctx.exception))
        self.assertFalse(proj.output_path.exists())

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_create_key_aggregates_active_non_mix(self) -> None:
        """Key aggregates active non-MIX tracks; an archived MIX is excluded."""
        root = self.tmp_dir / "key_src"
        # Two soft C-major tracks; the MIX master carries a LOUD F# major
        # triad, so wrongly including it would flip the detected key to F#.
        _write_x8_synth_wav(root / "260924_0038_1.WAV", 1, mode="tone",
                            midi_notes=(60, 64, 67), amplitude=0.1)
        _write_x8_synth_wav(root / "260924_0038_3-4.WAV", 2, mode="tone",
                            midi_notes=(60, 64, 67), amplitude=0.1)
        _write_x8_synth_wav(root / "260924_0038_MIX.WAV", 2, mode="tone",
                            midi_notes=(54, 58, 61), amplitude=1.0)
        out_dir = self.tmp_dir / "key_out"
        rc, _out, err = self._run_cli_session_edit(
            ["session", "create", str(root), "-o", str(out_dir), "--edit"],
            "include-mix",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 0, err)
        archive = out_dir / "260924_0038.mka"
        self.assertTrue(archive.is_file(), err)
        rc, out, err = _run_cli_session(
            ["inspect", str(archive), "--json"], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 0, err)
        manifest = json.loads(out)["manifest"]
        tracks = {t["track_id"]: t for t in manifest["tracks"]}
        self.assertEqual(tracks["mix"]["role"], "mix")
        analysis = manifest["analysis"]
        self.assertEqual(analysis["key_root"], "C")
        self.assertEqual(analysis["key_scale"], "major")
        # Tempo auto-choice also excludes the MIX (lowest active non-MIX track).
        self.assertEqual(analysis["tempo_track"], "track-1")

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_all_silent_null_analysis(self) -> None:
        """All-silent sessions stay valid with null BPM/key at create/inspect."""
        root = self.tmp_dir / "silent_src"
        _write_x8_synth_wav(root / "260924_0038_1.WAV", 1, mode="silent")
        _write_x8_synth_wav(root / "260924_0038_2.WAV", 1, mode="silent")
        out_dir = self.tmp_dir / "silent_out"
        archive = self._create_session_archive(root, out_dir)
        rc, out, err = _run_cli_session(
            ["inspect", str(archive), "--json"], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 0, err)
        report = json.loads(out)
        self.assertTrue(report["valid"], report["errors"])
        analysis = report["manifest"]["analysis"]
        self.assertIsNone(analysis["bpm"])
        self.assertIsNone(analysis["key_root"])
        self.assertIsNone(analysis["key_scale"])
        self.assertIsNone(analysis["tempo_track"])
        self.assertIsNone(analysis["tempo_track_selection"])
        insp = report["analysis"]
        self.assertEqual(insp["status"], "cached")
        self.assertTrue(all(not t["active"] for t in insp["tracks"]))
        self.assertTrue(all(t["is_digital_zero"] for t in insp["tracks"]))

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_inspect_pre_v3_archive_analysis_unavailable(self) -> None:
        """A schema v2 session archive stays readable; analysis reported unavailable."""
        root = self.tmp_dir / "prev3_src"
        self._make_valid_x8_project(root)
        archive = self._create_session_archive(root, self.tmp_dir / "prev3_out")

        def downgrade(manifest) -> None:
            manifest["schema_version"] = 2
            del manifest["analysis"]
            for track in manifest["tracks"]:
                del track["analysis"]
                del track["role"]

        mutated = self._remux_session_archive(
            archive, self.tmp_dir / "prev3.mka", downgrade
        )
        rc, out, err = _run_cli_session(
            ["inspect", str(mutated), "--json"], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 0, err)
        report = json.loads(out)
        self.assertTrue(report["valid"], report["errors"])
        self.assertEqual(report["manifest"]["schema_version"], 2)
        self.assertEqual(report["analysis"]["status"], "unavailable")
        self.assertIn("predates cached analysis", report["analysis"]["reason"])

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_inspect_foreign_analysis_key_on_v2_reports_unavailable(self) -> None:
        """A v2 manifest carrying a foreign top-level "analysis" object must not
        crash inspection: cached analysis is reported unavailable. Regression
        test — presence-keyed lookup indexed cached["threshold_db"] and raised
        a raw KeyError (uncaught by the inspect handler)."""
        root = self.tmp_dir / "foreign_src"
        self._make_valid_x8_project(root)
        archive = self._create_session_archive(root, self.tmp_dir / "foreign_out")

        def downgrade(manifest) -> None:
            manifest["schema_version"] = 2
            manifest["analysis"] = {"unexpected": True}  # foreign key, no threshold_db
            for track in manifest["tracks"]:
                del track["analysis"]
                del track["role"]

        mutated = self._remux_session_archive(archive, self.tmp_dir / "foreign.mka", downgrade)
        rc, out, err = _run_cli_session(
            ["inspect", str(mutated), "--json"], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 0, err)
        self.assertNotIn("Traceback", err)
        report = json.loads(out)
        self.assertTrue(report["valid"], report["errors"])
        self.assertEqual(report["manifest"]["schema_version"], 2)
        self.assertEqual(report["analysis"]["status"], "unavailable")

    def test_session_analysis_invalid_threshold_rejected(self) -> None:
        """Non-finite thresholds fail actionably at create and inspect."""
        root = self.tmp_dir / "badthr_src"
        self._make_valid_x8_project(root)
        out_dir = self.tmp_dir / "badthr_out"
        rc, _out, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out_dir), "--yes",
             "--threshold-db", "nan"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 2)
        self.assertIn("--threshold-db must be finite", err)
        self.assertNotIn("Traceback", err)
        self.assertFalse(list(out_dir.rglob("*.mka")) if out_dir.exists() else [])

        if is_mka_supported():
            archive = self._create_session_archive(root, self.tmp_dir / "badthr_out2")
            rc, out, err = _run_cli_session(
                ["inspect", str(archive), "--threshold-db", "inf", "--json"],
                stdin=io.StringIO(""),
            )
            self.assertEqual(rc, 1)
            self.assertIn("must be finite", out)
            self.assertNotIn("Traceback", err)

    # ------------------------------------------------------------------
    # Session archive restoration (issue #4, parent #1)
    # ------------------------------------------------------------------

    def _make_restorable_x8_project(self, folder: Path, prefix: str = "260924_0038") -> dict:
        """Mono (rich metadata) + silent mono + stereo project for restore tests."""
        umid = bytes(range(64))
        coding = "A=PCM,F=44100,W=24,M=mono\r\n"
        _write_test_wav(
            folder / f"{prefix}_1.WAV",
            channels=1,
            umid=umid,
            coding_history=coding,
            cue_markers=[(1, 100, "Hit"), (2, 500, "")],
            bpm=123.5,
        )
        _write_test_wav(folder / f"{prefix}_2.WAV", channels=1, silent=True)
        _write_test_wav(folder / f"{prefix}_3-4.WAV", channels=2)
        return {"umid": umid, "coding": coding}

    def _create_session_archive(self, root: Path, out_dir: Path, prefix: str = "260924_0038") -> Path:
        """Create a validated session archive through the public CLI."""
        rc, _out, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out_dir), "--yes"], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 0, err)
        archive = out_dir / f"{prefix}.mka"
        self.assertTrue(archive.is_file(), err)
        return archive

    def _remux_session_archive(
        self, src_archive: Path, out_archive: Path, mutate, *, rebind_uids: bool = True
    ) -> Path:
        """Rebuild a session archive carrying a mutated session.json (test fixture).

        Mirrors the creation pipeline: extract tracks by TrackUID, re-mux,
        re-bind the fresh TrackUIDs into the manifest, apply `mutate`, then
        remux with the manifest attached (remuxing preserves TrackUIDs).
        `mutate` must not add or remove tracks. With `rebind_uids=False` the
        manifest keeps its original (now stale) TrackUIDs, simulating a
        container whose TrackUIDs were regenerated by an outside remux
        (issue #10).
        """
        rc, out, err = _run_cli_session(
            ["inspect", str(src_archive), "--json"], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 0, err)
        manifest = json.loads(out)["manifest"]

        info = json.loads(
            subprocess.run(
                ["mkvmerge", "-J", str(src_archive)], capture_output=True, text=True, check=True
            ).stdout
        )
        by_uid = {t["properties"]["uid"]: t for t in info["tracks"] if t.get("type") == "audio"}
        work = Path(tempfile.mkdtemp(prefix="remux_", dir=self.tmp_dir))
        wavs = []
        specs = []
        for index, track in enumerate(manifest["tracks"]):
            wav = work / f"track_{index}.wav"
            wavs.append(wav)
            specs.append(f"{by_uid[track['container_track_uid']]['id']}:{wav}")
        subprocess.run(
            ["mkvextract", str(src_archive), "tracks", *specs], capture_output=True, check=True
        )

        pass1 = work / "pass1.mka"
        cmd = ["mkvmerge", "-o", str(pass1)]
        for track, wav in zip(manifest["tracks"], wavs):
            cmd += ["--track-name", f"0:{track['track_id']}", str(wav)]
        subprocess.run(cmd, capture_output=True, check=True)

        if rebind_uids:
            info1 = json.loads(
                subprocess.run(
                    ["mkvmerge", "-J", str(pass1)], capture_output=True, text=True, check=True
                ).stdout
            )
            by_name = {
                t["properties"].get("track_name"): t
                for t in info1["tracks"]
                if t.get("type") == "audio"
            }
            for track in manifest["tracks"]:
                props = by_name[track["track_id"]]["properties"]
                track["container_track_uid"] = props["uid"]
                track["container_track_number"] = props.get("number", 0)

        mutate(manifest)
        manifest_path = work / "session.json"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        subprocess.run(
            [
                "mkvmerge", "-o", str(out_archive), str(pass1),
                "--attachment-name", "session.json",
                "--attachment-mime-type", "application/json",
                "--attach-file", str(manifest_path),
            ],
            capture_output=True,
            check=True,
        )
        return out_archive

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_restore_roundtrip_tracks_and_metadata(self) -> None:
        """Restore dispatches by session.json; per-track WAVs match sample-for-sample."""
        root = self.tmp_dir / "restore_src"
        meta = self._make_restorable_x8_project(root)
        out_dir = self.tmp_dir / "restore_out"
        archive = self._create_session_archive(root, out_dir)

        sources_before = {p.name: p.read_bytes() for p in root.rglob("*.WAV")}
        archive_before = archive.read_bytes()
        archive_mtime = archive.stat().st_mtime_ns

        # Default destination: a new <project>_restored/ next to the archive.
        rc, out, err = _run_cli_session(["restore", str(archive), "--json"], stdin=io.StringIO(""))
        self.assertEqual(rc, 0, err)
        result = json.loads(out)
        self.assertEqual(result["project_id"], "260924_0038")
        self.assertEqual(result["backup_format"], "mka")
        self.assertEqual(result["track_count"], 3)
        dest = out_dir / "260924_0038_restored"
        self.assertEqual(result["output_dir"], str(dest.resolve()))
        self.assertTrue(dest.is_dir())

        by_id = {t["track_id"]: t for t in result["tracks"]}
        self.assertEqual(set(by_id), {"track-1", "track-2", "track-3-4"})
        expected = {
            "track-1": (root / "260924_0038_1.WAV", 1, "mono"),
            "track-2": (root / "260924_0038_2.WAV", 1, "mono"),  # silent track restored too
            "track-3-4": (root / "260924_0038_3-4.WAV", 2, "stereo"),
        }
        for tid, (src, channels, layout) in expected.items():
            t = by_id[tid]
            self.assertEqual(t["layout"], layout)
            self.assertEqual(t["channels"], channels)
            self.assertEqual(t["sample_rate"], 44100)
            self.assertEqual(t["bit_depth"], 24)
            self.assertEqual(t["frame_count"], 1000)
            restored = Path(t["restored_path"])
            self.assertEqual(restored.parent, dest.resolve())
            self.assertEqual(restored.name, src.name)
            # Sample-for-sample payload vs an independent test-side RIFF walk.
            self.assertEqual(_wav_payload_bytes(restored), _wav_payload_bytes(src))
            self.assertEqual(
                t["payload_sha256"], hashlib.sha256(_wav_payload_bytes(src)).hexdigest()
            )
            # Format fields via an independent fmt-chunk parse (no flattening).
            self.assertEqual(_wav_fmt_fields(restored), (channels, 44100, 24))
        # The silent track is exact digital zero, frame count preserved.
        self.assertEqual(_wav_payload_bytes(dest / "260924_0038_2.WAV"), b"\x00" * (1000 * 3))

        # Preserved metadata recreated byte-identically (independent chunk walk):
        # bext (UMID + coding history), cue/LIST markers, and ACID tempo.
        src_chunks = _wav_raw_metadata_chunks(root / "260924_0038_1.WAV")
        restored_chunks = _wav_raw_metadata_chunks(dest / "260924_0038_1.WAV")
        for cid in (b"bext", b"cue ", b"LIST", b"acid"):
            self.assertEqual(restored_chunks.get(cid), src_chunks.get(cid), cid)
        bext_payload = restored_chunks[b"bext"][0][8:]
        self.assertEqual(bext_payload[348:412], meta["umid"])
        self.assertIn(meta["coding"].strip().encode(), bext_payload[602:])

        # The archive and the original sources are never modified.
        self.assertEqual(archive.read_bytes(), archive_before)
        self.assertEqual(archive.stat().st_mtime_ns, archive_mtime)
        self.assertEqual({p.name: p.read_bytes() for p in root.rglob("*.WAV")}, sources_before)

        # Human (non-JSON) output lists every restored track.
        rc, out, err = _run_cli_session(
            ["restore", str(archive), "-o", str(self.tmp_dir / "human_out")], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("Restored session '260924_0038' (3 track(s))", out)
        self.assertIn("260924_0038_1.WAV", out)
        self.assertIn("260924_0038_3-4.WAV", out)

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_generic_project_create_restore_extract_e2e(self) -> None:
        """Generic project end-to-end: create → restore → extract, bit-exact, Track N (Name) stems."""
        root = self.tmp_dir / "e2e" / "My_Session"
        _write_test_wav(root / "01_Kick.wav", channels=1)
        _write_test_wav(root / "02_Overheads.wav", channels=2)
        _write_test_wav(root / "Room.wav", channels=1)  # numberless → appends as track 3
        out_dir = self.tmp_dir / "e2e_out"
        archive = self._create_session_archive(root, out_dir, prefix="My_Session")

        # Restore: one WAV per logical track under the original source names,
        # payloads sample-for-sample vs an independent test-side RIFF walk.
        rc, out, err = _run_cli_session(
            ["restore", str(archive), "-o", str(self.tmp_dir / "e2e_restored"), "--json"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0, err)
        result = json.loads(out)
        self.assertEqual(result["project_id"], "My_Session")
        self.assertEqual(result["track_count"], 3)
        by_id = {t["track_id"]: t for t in result["tracks"]}
        self.assertEqual(set(by_id), {"track-1", "track-2", "track-3"})
        expected = {
            "track-1": (root / "01_Kick.wav", 1, "01_Kick.wav"),
            "track-2": (root / "02_Overheads.wav", 2, "02_Overheads.wav"),
            "track-3": (root / "Room.wav", 1, "Room.wav"),
        }
        for tid, (src, channels, fname) in expected.items():
            t = by_id[tid]
            restored = Path(t["restored_path"])
            self.assertTrue(restored.is_file(), tid)
            self.assertEqual(restored.name, fname)
            self.assertEqual(_wav_payload_bytes(restored), _wav_payload_bytes(src))
            self.assertEqual(_wav_fmt_fields(restored), (channels, 44100, 24))

        # Extract: stems named from logical names (Track N (Name).wav) + sidecar,
        # payloads sample-for-sample vs the sources.
        rc, out, err = _run_cli_session(
            ["extract", str(archive), "-o", str(self.tmp_dir / "e2e_stems"), "--json"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0, err)
        result = json.loads(out)
        dest = Path(result["output_dir"])
        sidecar = json.loads((dest / "stems.json").read_text(encoding="utf-8"))
        self.assertEqual(sidecar["schema"], "stlipseven.stems")
        self.assertEqual(sidecar["kind"], "session")
        tracks = {t["logical_name"]: t for t in sidecar["tracks"]}
        self.assertEqual(
            set(tracks), {"Track 1 (Kick)", "Track 2 (Overheads)", "Track 3 (Room)"}
        )
        stem_sources = {
            "Track 1 (Kick)": root / "01_Kick.wav",
            "Track 2 (Overheads)": root / "02_Overheads.wav",
            "Track 3 (Room)": root / "Room.wav",
        }
        for name, src in stem_sources.items():
            t = tracks[name]
            self.assertEqual(t["filename"], f"{name}.wav")
            stem = dest / t["filename"]
            self.assertTrue(stem.is_file(), name)
            self.assertEqual(_wav_payload_bytes(stem), _wav_payload_bytes(src))

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_restore_destinations_and_no_clobber(self) -> None:
        """Explicit -o honored; existing files/dirs never overwritten; no partial outputs."""
        root = self.tmp_dir / "dest_src"
        self._make_restorable_x8_project(root)
        archive = self._create_session_archive(root, self.tmp_dir / "dest_out")

        # Explicit output directory is honored (created fresh, nested).
        explicit = self.tmp_dir / "nested" / "explicit_out"
        rc, out, err = _run_cli_session(
            ["restore", str(archive), "-o", str(explicit), "--json"], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["output_dir"], str(explicit.resolve()))
        self.assertEqual(
            sorted(p.name for p in explicit.iterdir()),
            ["260924_0038_1.WAV", "260924_0038_2.WAV", "260924_0038_3-4.WAV"],
        )

        # Re-restoring into the same explicit directory fails cleanly, no overwrites.
        before = {p.name: p.read_bytes() for p in explicit.iterdir()}
        rc, _out, err = _run_cli_session(
            ["restore", str(archive), "-o", str(explicit)], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 1)
        self.assertIn("refusing to overwrite", err)
        self.assertNotIn("Traceback", err)
        self.assertEqual({p.name: p.read_bytes() for p in explicit.iterdir()}, before)

        # Default destination is a NEW directory: a second default restore fails.
        rc, _out, err = _run_cli_session(["restore", str(archive)], stdin=io.StringIO(""))
        self.assertEqual(rc, 0, err)
        rc, _out, err = _run_cli_session(["restore", str(archive)], stdin=io.StringIO(""))
        self.assertEqual(rc, 1)
        self.assertIn("already exists", err)
        self.assertNotIn("Traceback", err)

        # A .wav -o target is rejected actionably for session archives.
        rc, _out, err = _run_cli_session(
            ["restore", str(archive), "-o", str(self.tmp_dir / "single.wav")], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 1)
        self.assertIn("directory", err)
        self.assertNotIn("Traceback", err)

        # A pre-existing colliding file blocks the whole restore: no partial outputs.
        collide_dir = self.tmp_dir / "collide_out"
        collide_dir.mkdir()
        (collide_dir / "260924_0038_2.WAV").write_bytes(b"precious")
        rc, _out, err = _run_cli_session(
            ["restore", str(archive), "-o", str(collide_dir)], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 1)
        self.assertIn("refusing to overwrite", err)
        self.assertEqual((collide_dir / "260924_0038_2.WAV").read_bytes(), b"precious")
        self.assertEqual(sorted(p.name for p in collide_dir.iterdir()), ["260924_0038_2.WAV"])

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_restore_filename_safety_collisions_and_mix(self) -> None:
        """Unsafe names are sanitized/confined; collisions fail cleanly; MIX restored."""
        root = self.tmp_dir / "safe_src"
        self._make_restorable_x8_project(root)
        archive = self._create_session_archive(root, self.tmp_dir / "safe_out")

        # Unsafe source filenames are sanitized and confined to the destination;
        # an archived MIX is restored like any other logical track.
        def unsafe(manifest) -> None:
            manifest["tracks"][0]["source_filename"] = "../../evil.wav"
            manifest["tracks"][1]["source_filename"] = "/abs/path/nested.wav"
            manifest["tracks"][2]["logical_name"] = "MIX"

        mutated = self._remux_session_archive(archive, self.tmp_dir / "unsafe.mka", unsafe)
        dest = self.tmp_dir / "unsafe_dest"
        rc, out, err = _run_cli_session(
            ["restore", str(mutated), "-o", str(dest), "--json"], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 0, err)
        result = json.loads(out)
        self.assertEqual(
            sorted(p.name for p in dest.iterdir()),
            ["260924_0038_3-4.WAV", "evil.wav", "nested.wav"],
        )
        # Nothing escaped the destination directory.
        self.assertFalse((self.tmp_dir / "evil.wav").exists())
        self.assertFalse((self.tmp_dir / "abs").exists())
        mix = [t for t in result["tracks"] if t["logical_name"] == "MIX"]
        self.assertEqual(len(mix), 1)
        self.assertEqual(Path(mix[0]["restored_path"]).name, "260924_0038_3-4.WAV")
        # Payloads still match the original sources sample-for-sample.
        self.assertEqual(
            _wav_payload_bytes(dest / "evil.wav"), _wav_payload_bytes(root / "260924_0038_1.WAV")
        )
        self.assertEqual(
            _wav_payload_bytes(dest / "nested.wav"), _wav_payload_bytes(root / "260924_0038_2.WAV")
        )

        # Filename collisions (case-insensitive) fail cleanly with no outputs.
        def collide(manifest) -> None:
            manifest["tracks"][0]["source_filename"] = "same.wav"
            manifest["tracks"][1]["source_filename"] = "SAME.WAV"

        mutated2 = self._remux_session_archive(archive, self.tmp_dir / "collide.mka", collide)
        dest2 = self.tmp_dir / "collide_dest"
        rc, _out, err = _run_cli_session(
            ["restore", str(mutated2), "-o", str(dest2)], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 1)
        self.assertIn("both restore to the filename", err)
        self.assertNotIn("Traceback", err)
        self.assertFalse(dest2.exists())

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_restore_corrupt_archive_fails_cleanly(self) -> None:
        """Corrupt manifests/payloads/UIDs fail actionably; legacy restore unchanged."""
        root = self.tmp_dir / "corrupt_src"
        self._make_restorable_x8_project(root)
        archive = self._create_session_archive(root, self.tmp_dir / "corrupt_out")

        # Payload hash mismatch: the archive no longer matches its manifest.
        def bad_hash(manifest) -> None:
            manifest["tracks"][0]["payload_sha256"] = "0" * 64

        mutated = self._remux_session_archive(archive, self.tmp_dir / "badhash.mka", bad_hash)
        dest = self.tmp_dir / "badhash_dest"
        rc, _out, err = _run_cli_session(
            ["restore", str(mutated), "-o", str(dest)], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 1)
        self.assertIn("SHA-256 mismatch", err)
        self.assertNotIn("Traceback", err)
        self.assertFalse(dest.exists())

        # Broken TrackUID mapping fails validation before any output.
        def bad_uid(manifest) -> None:
            manifest["tracks"][0]["container_track_uid"] = 999999

        mutated2 = self._remux_session_archive(archive, self.tmp_dir / "baduid.mka", bad_uid)
        dest2 = self.tmp_dir / "baduid_dest"
        rc, _out, err = _run_cli_session(
            ["restore", str(mutated2), "-o", str(dest2)], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 1)
        self.assertIn("failed validation", err)
        self.assertNotIn("Traceback", err)
        self.assertFalse(dest2.exists())

        # Per-track sample_format missing or non-PCM fails schema validation
        # actionably (no KeyError traceback, no raw mkvextract tool error).
        def no_format(manifest) -> None:
            del manifest["tracks"][0]["sample_format"]

        def float_format(manifest) -> None:
            manifest["tracks"][0]["sample_format"] = "float"

        for name, mutate in (("noformat", no_format), ("floatfmt", float_format)):
            mutated3 = self._remux_session_archive(archive, self.tmp_dir / f"{name}.mka", mutate)
            rc, _out, err = _run_cli_session(["restore", str(mutated3)], stdin=io.StringIO(""))
            self.assertEqual(rc, 1, name)
            self.assertIn("sample_format", err, name)
            self.assertNotIn("Traceback", err, name)

        # Invalid-JSON and schema-invalid session.json attachments fail actionably.
        for name, payload, needle in (
            ("broken", "{not json", "not valid JSON"),
            (
                "badschema",
                json.dumps({"schema": "stlipseven.session-archive", "schema_version": 99}),
                "schema_version",
            ),
        ):
            bad_json = self.tmp_dir / f"{name}.json"
            bad_json.write_text(payload, encoding="utf-8")
            bad_mka = self.tmp_dir / f"{name}.mka"
            subprocess.run(
                [
                    "mkvmerge", "-o", str(bad_mka),
                    "--attachment-name", "session.json",
                    "--attachment-mime-type", "application/json",
                    "--attach-file", str(bad_json),
                    str(root / "260924_0038_3-4.WAV"),
                ],
                capture_output=True,
                check=True,
            )
            rc, _out, err = _run_cli_session(["restore", str(bad_mka)], stdin=io.StringIO(""))
            self.assertEqual(rc, 1, name)
            self.assertIn(needle, err, name)
            self.assertNotIn("Traceback", err, name)

        # Non-archive paths keep the legacy error contract.
        rc, _out, err = _run_cli_session(
            ["restore", str(self.tmp_dir / "missing.mka")], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 1)
        self.assertIn("Not a recognized", err)

        # Legacy .mka backups still restore through the legacy single-WAV path.
        demo = self.tmp_dir / "legacy_demo.wav"
        generate_demo_tp7_wav(demo, duration_seconds=0.2, active_pairs=(1,))
        legacy_dir = self.tmp_dir / "legacy_backup"
        rc, _out, err = _run_cli_session(
            ["backup", str(demo), "--format", "mka", "-o", str(legacy_dir)], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 0, err)
        legacy_mka = next(legacy_dir.rglob("*.mka"))
        rc, out, err = _run_cli_session(["restore", str(legacy_mka), "--json"], stdin=io.StringIO(""))
        self.assertEqual(rc, 0, err)
        legacy_result = json.loads(out)
        self.assertEqual(legacy_result["backup_format"], "mka")
        self.assertIn("restored_wav_path", legacy_result)
        self.assertNotIn("track_count", legacy_result)
        self.assertTrue(Path(legacy_result["restored_wav_path"]).is_file())

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_restore_missing_mkvtoolnix_fails_actionably(self) -> None:
        """Missing MKVToolNix on the restore path is actionable and writes nothing."""
        root = self.tmp_dir / "notools_restore"
        self._make_restorable_x8_project(root)
        archive = self._create_session_archive(root, self.tmp_dir / "notools_restore_out")
        dest = self.tmp_dir / "notools_restore_dest"
        with mock.patch("stlipseven.backup.find_audio_binary", return_value=None):
            rc, _out, err = _run_cli_session(
                ["restore", str(archive), "-o", str(dest)], stdin=io.StringIO("")
            )
        self.assertEqual(rc, 1)
        self.assertIn("mkvtoolnix", err.lower())
        self.assertIn("brew install mkvtoolnix", err)
        self.assertIn("no fallback", err)
        self.assertNotIn("Traceback", err)
        self.assertFalse(dest.exists())

    # ------------------------------------------------------------------
    # Session stem extraction with a versioned sidecar (issue #5, parent #1)
    # ------------------------------------------------------------------

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_extract_stems_default_and_active_only(self) -> None:
        """Session extract: all tracks by default (silent included), active-only on request.

        The sidecar is the explicitly versioned session schema; stems are
        sample-exact with real mono/stereo layouts; archive and sources untouched.
        """
        root = self.tmp_dir / "extract_src"
        self._make_restorable_x8_project(root)  # Track 1 mono active, Track 2 mono silent, Track 3-4 stereo
        archive = self._create_session_archive(root, self.tmp_dir / "extract_archives")
        sources_before = {p.name: p.read_bytes() for p in root.rglob("*.WAV")}
        archive_before = archive.read_bytes()
        archive_mtime = archive.stat().st_mtime_ns

        # Default extraction: every archived track, silent ones included.
        rc, out, err = _run_cli_session(
            ["extract", str(archive), "-o", str(self.tmp_dir / "stems_all"), "--json"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0, err)
        result = json.loads(out)
        self.assertEqual(result["project_id"], "260924_0038")
        self.assertEqual(result["track_count"], 3)
        self.assertIs(result["active_only"], False)
        dest = (self.tmp_dir / "stems_all" / "260924_0038").resolve()
        self.assertEqual(result["output_dir"], str(dest))
        sidecar_path = dest / "stems.json"
        self.assertEqual(result["sidecar_path"], str(sidecar_path))
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))

        # Explicitly versioned, session-aware schema; never legacy-roughcut labeled.
        self.assertEqual(sidecar["schema"], "stlipseven.stems")
        self.assertEqual(sidecar["schema_version"], 2)
        self.assertEqual(sidecar["kind"], "session")
        self.assertIs(sidecar["legacy_roughcut_compatible"], False)
        self.assertNotIn("bpm", sidecar)
        src_sess = sidecar["source_session"]
        self.assertEqual(src_sess["project_id"], "260924_0038")
        self.assertEqual(src_sess["session_schema"], "stlipseven.session-archive")
        self.assertEqual(src_sess["session_schema_version"], 3)
        self.assertEqual(src_sess["archive_filename"], archive.name)
        self.assertEqual(sidecar["active_threshold_db"], -70.0)
        self.assertIs(sidecar["active_only"], False)

        # Every archived track appears with its active/inactive state.
        tracks = {t["logical_name"]: t for t in sidecar["tracks"]}
        self.assertEqual(set(tracks), {"Track 1", "Track 2", "Track 3-4"})
        self.assertIs(tracks["Track 1"]["active"], True)
        self.assertIs(tracks["Track 2"]["active"], False)  # silent by construction
        self.assertIs(tracks["Track 2"]["is_digital_zero"], True)
        self.assertIsNone(tracks["Track 2"]["peak_db"])
        self.assertIs(tracks["Track 3-4"]["active"], True)
        for name in ("Track 1", "Track 2", "Track 3-4"):
            self.assertIs(tracks[name]["extracted"], True)
            self.assertEqual(tracks[name]["filename"], f"{name}.wav")

        # Stems on disk: real layouts (mono never duplicated into stereo),
        # sample-exact payloads, and independently calculated peak levels.
        expected = {
            "Track 1": (root / "260924_0038_1.WAV", 1, "mono"),
            "Track 2": (root / "260924_0038_2.WAV", 1, "mono"),
            "Track 3-4": (root / "260924_0038_3-4.WAV", 2, "stereo"),
        }
        for name, (src, channels, layout) in expected.items():
            stem = dest / f"{name}.wav"
            self.assertTrue(stem.is_file(), name)
            self.assertEqual(_wav_fmt_fields(stem), (channels, 44100, 24))
            self.assertEqual(tracks[name]["layout"], layout)
            self.assertEqual(tracks[name]["channels"], channels)
            self.assertEqual(tracks[name]["sample_rate"], 44100)
            self.assertEqual(tracks[name]["bit_depth"], 24)
            self.assertEqual(tracks[name]["frame_count"], 1000)
            # Sample-for-sample vs the original source (independent RIFF walk).
            self.assertEqual(_wav_payload_bytes(stem), _wav_payload_bytes(src))
            # Peak dBFS independently decoded from the source payload bytes.
            expected_peak = _wav_expected_peak_dbfs(src)
            if expected_peak == float("-inf"):
                self.assertIsNone(tracks[name]["peak_db"])
            else:
                self.assertEqual(tracks[name]["peak_db"], round(expected_peak, 2))
        # The silent track is exact digital zero, frame count preserved.
        self.assertEqual(_wav_payload_bytes(dest / "Track 2.wav"), b"\x00" * (1000 * 3))

        # The archive and the original sources are never modified.
        self.assertEqual(archive.read_bytes(), archive_before)
        self.assertEqual(archive.stat().st_mtime_ns, archive_mtime)
        self.assertEqual({p.name: p.read_bytes() for p in root.rglob("*.WAV")}, sources_before)

        # Human-readable output lists every stem.
        rc, out, err = _run_cli_session(
            ["extract", str(archive), "-o", str(self.tmp_dir / "stems_human")],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("Extracted Session Stems: 260924_0038", out)
        self.assertIn("Track 3-4", out)

        # Re-running into the same destination never overwrites existing outputs.
        rc, out, err = _run_cli_session(
            ["extract", str(archive), "-o", str(self.tmp_dir / "stems_all"), "--json"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 1)
        self.assertIn("refusing to overwrite", json.loads(out)["error"])

        # Explicit active-only: silent tracks filtered, state still recorded.
        rc, out, err = _run_cli_session(
            ["extract", str(archive), "-o", str(self.tmp_dir / "stems_active"), "--active-only", "--json"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0, err)
        result = json.loads(out)
        self.assertEqual(result["track_count"], 2)
        self.assertIs(result["active_only"], True)
        dest_active = (self.tmp_dir / "stems_active" / "260924_0038").resolve()
        self.assertEqual(
            sorted(p.name for p in dest_active.iterdir()),
            ["Track 1.wav", "Track 3-4.wav", "stems.json"],
        )
        sidecar = json.loads((dest_active / "stems.json").read_text(encoding="utf-8"))
        self.assertIs(sidecar["active_only"], True)
        tracks = {t["logical_name"]: t for t in sidecar["tracks"]}
        self.assertEqual(len(tracks), 3)  # every track still recorded in the sidecar
        self.assertIs(tracks["Track 2"]["active"], False)
        self.assertIs(tracks["Track 2"]["extracted"], False)
        self.assertIsNone(tracks["Track 2"]["filename"])
        self.assertIs(tracks["Track 1"]["extracted"], True)
        self.assertIs(tracks["Track 3-4"]["extracted"], True)

        # Explicit -n names the output folder (sanitized, confined).
        rc, out, err = _run_cli_session(
            ["extract", str(archive), "-o", str(self.tmp_dir / "stems_named"), "-n", "My Take", "--json"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(
            json.loads(out)["output_dir"],
            str((self.tmp_dir / "stems_named" / "My Take").resolve()),
        )

        # The configured stems-output location is honored when -o is omitted.
        cfg_path = Path(os.environ["STLIPSEVEN_CONFIG"])
        cfg_path.write_text(
            json.dumps({"stems_output_dir": str(self.tmp_dir / "cfg_stems")}), encoding="utf-8"
        )
        rc, out, err = _run_cli_session(["extract", str(archive), "--json"], stdin=io.StringIO(""))
        self.assertEqual(rc, 0, err)
        self.assertEqual(
            json.loads(out)["output_dir"],
            str((self.tmp_dir / "cfg_stems" / "260924_0038").resolve()),
        )

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_extract_all_silent_session(self) -> None:
        """Default extraction preserves an all-silent session; active-only fails cleanly."""
        root = self.tmp_dir / "silent_src"
        root.mkdir()
        _write_test_wav(root / "260924_0099_1.WAV", channels=1, silent=True)
        _write_test_wav(root / "260924_0099_2.WAV", channels=1, silent=True)
        archive = self._create_session_archive(
            root, self.tmp_dir / "silent_archives", prefix="260924_0099"
        )

        # Default: the complete all-silent session is preserved, all tracks inactive.
        rc, out, err = _run_cli_session(
            ["extract", str(archive), "-o", str(self.tmp_dir / "silent_all"), "--json"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0, err)
        result = json.loads(out)
        self.assertEqual(result["track_count"], 2)
        dest = (self.tmp_dir / "silent_all" / "260924_0099").resolve()
        sidecar = json.loads((dest / "stems.json").read_text(encoding="utf-8"))
        self.assertEqual(len(sidecar["tracks"]), 2)
        for t in sidecar["tracks"]:
            self.assertIs(t["active"], False)
            self.assertIs(t["is_digital_zero"], True)
            self.assertIsNone(t["peak_db"])
            self.assertIs(t["extracted"], True)
        self.assertEqual(_wav_payload_bytes(dest / "Track 1.wav"), b"\x00" * (1000 * 3))

        # Explicit active-only on an all-silent session fails cleanly, no outputs.
        rc, out, err = _run_cli_session(
            ["extract", str(archive), "-o", str(self.tmp_dir / "silent_active"), "--active-only"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 1)
        self.assertIn("silent", err)
        self.assertIn("--active-only", err)
        self.assertNotIn("Traceback", err)
        self.assertFalse((self.tmp_dir / "silent_active").exists())

        # The JSON error surface behaves the same way.
        rc, out, err = _run_cli_session(
            ["extract", str(archive), "-o", str(self.tmp_dir / "silent_active2"), "--active-only", "--json"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 1)
        self.assertIn("silent", json.loads(out)["error"])
        self.assertFalse((self.tmp_dir / "silent_active2").exists())

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_extract_archived_mix_and_stem_name_safety(self) -> None:
        """An archived MIX extracts like any track; stem names stay confined; collisions fail."""
        root = self.tmp_dir / "mix_src"
        self._make_restorable_x8_project(root)  # track-2 is the silent one
        archive = self._create_session_archive(root, self.tmp_dir / "mix_archives")

        # Fixture: rename the silent track's logical name to MIX (track count unchanged).
        def rename_to_mix(manifest: dict) -> None:
            for t in manifest["tracks"]:
                if t["track_id"] == "track-2":
                    t["logical_name"] = "MIX"
                    t["track_numbers"] = []

        mix_archive = self._remux_session_archive(archive, self.tmp_dir / "mix.mka", rename_to_mix)

        # Default extraction preserves the (silent) archived MIX.
        rc, out, err = _run_cli_session(
            ["extract", str(mix_archive), "-o", str(self.tmp_dir / "mix_all"), "--json"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0, err)
        dest = (self.tmp_dir / "mix_all" / "260924_0038").resolve()
        self.assertTrue((dest / "MIX.wav").is_file())
        sidecar = json.loads((dest / "stems.json").read_text(encoding="utf-8"))
        mix = {t["logical_name"]: t for t in sidecar["tracks"]}["MIX"]
        self.assertIs(mix["active"], False)
        self.assertIs(mix["extracted"], True)
        self.assertEqual(mix["filename"], "MIX.wav")

        # Active-only filters the silent MIX by its active state like any other track.
        rc, out, err = _run_cli_session(
            ["extract", str(mix_archive), "-o", str(self.tmp_dir / "mix_active"), "--active-only", "--json"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0, err)
        dest = (self.tmp_dir / "mix_active" / "260924_0038").resolve()
        self.assertFalse((dest / "MIX.wav").exists())
        sidecar = json.loads((dest / "stems.json").read_text(encoding="utf-8"))
        mix = {t["logical_name"]: t for t in sidecar["tracks"]}["MIX"]
        self.assertIs(mix["active"], False)
        self.assertIs(mix["extracted"], False)
        self.assertIsNone(mix["filename"])

        # Unsafe logical names are neutralized and confined to the destination.
        def unsafe_name(manifest: dict) -> None:
            for t in manifest["tracks"]:
                if t["track_id"] == "track-1":
                    t["logical_name"] = "../../escape"

        unsafe_archive = self._remux_session_archive(archive, self.tmp_dir / "unsafe.mka", unsafe_name)
        rc, out, err = _run_cli_session(
            ["extract", str(unsafe_archive), "-o", str(self.tmp_dir / "unsafe_out"), "--json"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0, err)
        dest = (self.tmp_dir / "unsafe_out" / "260924_0038").resolve()
        self.assertTrue((dest / "escape.wav").is_file())
        self.assertFalse((self.tmp_dir / "escape.wav").exists())
        for p in dest.iterdir():
            self.assertEqual(p.parent, dest)

        # Colliding logical names fail cleanly with no partial outputs.
        def collide_names(manifest: dict) -> None:
            for t in manifest["tracks"]:
                if t["track_id"] in ("track-1", "track-2"):
                    t["logical_name"] = "Dup"

        collide_archive = self._remux_session_archive(
            archive, self.tmp_dir / "collide_extract.mka", collide_names
        )
        rc, out, err = _run_cli_session(
            ["extract", str(collide_archive), "-o", str(self.tmp_dir / "collide_extract_out")],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 1)
        self.assertIn("Dup", err)
        self.assertNotIn("Traceback", err)
        self.assertFalse((self.tmp_dir / "collide_extract_out").exists())

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_extract_rejects_legacy_only_flags(self) -> None:
        """Legacy-only extract flags fail cleanly on session archives; --threshold-db is honored."""
        root = self.tmp_dir / "flags_src"
        self._make_restorable_x8_project(root)
        archive = self._create_session_archive(root, self.tmp_dir / "flags_archives")

        for extra in (
            ["--include-silent"],
            ["--bpm", "120"],
            ["--key", "C"],
            ["--profile", "opxy"],
            ["--tempo-track", "1"],
            ["--track-name", "1=X"],
        ):
            rc, out, err = _run_cli_session(
                ["extract", str(archive), "-o", str(self.tmp_dir / "flags_out"), *extra],
                stdin=io.StringIO(""),
            )
            self.assertEqual(rc, 2, extra)
            self.assertIn("not valid for session archives", err)
            self.assertFalse((self.tmp_dir / "flags_out").exists())

        # --threshold-db is honored and labeled in the sidecar.
        rc, out, err = _run_cli_session(
            ["extract", str(archive), "-o", str(self.tmp_dir / "flags_thr"), "-t", "-60.0", "--json"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0, err)
        dest = (self.tmp_dir / "flags_thr" / "260924_0038").resolve()
        sidecar = json.loads((dest / "stems.json").read_text(encoding="utf-8"))
        self.assertEqual(sidecar["active_threshold_db"], -60.0)

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_format_matrix_end_to_end(self) -> None:
        """Issue #9: the full input format matrix — 16/24-bit integer PCM at
        44.1/48/96/192 kHz, mono and stereo — passes through create, inspect,
        restore, and extract sample-exactly with preserved channel counts.

        Every expectation derives from independently written synthetic WAVs and
        test-side RIFF walks (no StlipSeven parsing code), exercised only
        through the public CLI.
        """
        frames = 256
        for rate in (44100, 48000, 96000, 192000):
            for bit_depth in (16, 24):
                with self.subTest(sample_rate=rate, bit_depth=bit_depth):
                    tag = f"{rate}_{bit_depth}"
                    root = self.tmp_dir / f"matrix_{tag}"
                    root.mkdir()
                    # One mono track + one stereo pair: both layouts per combo.
                    _write_test_wav(
                        root / "P_1.WAV",
                        channels=1,
                        sample_rate=rate,
                        bit_depth=bit_depth,
                        frames=frames,
                    )
                    _write_test_wav(
                        root / "P_3-4.WAV",
                        channels=2,
                        sample_rate=rate,
                        bit_depth=bit_depth,
                        frames=frames,
                    )
                    sources = {
                        "Track 1": _Source(root / "P_1.WAV", 1, "mono"),
                        "Track 3-4": _Source(root / "P_3-4.WAV", 2, "stereo"),
                    }
                    archive = self._create_session_archive(
                        root, self.tmp_dir / f"matrix_out_{tag}", prefix="P"
                    )

                    # Inspect: the manifest carries the exact format per track.
                    rc, out, err = _run_cli_session(
                        ["inspect", str(archive), "--json"], stdin=io.StringIO("")
                    )
                    self.assertEqual(rc, 0, err)
                    manifest = json.loads(out)["manifest"]
                    self.assertEqual(manifest["schema_version"], 3)
                    self.assertEqual(manifest["sample_rate"], rate)
                    self.assertEqual(manifest["bit_depth"], bit_depth)
                    self.assertEqual(manifest["frame_count"], frames)
                    self.assertEqual(len(manifest["tracks"]), 2)
                    by_name = {t["logical_name"]: t for t in manifest["tracks"]}
                    for name, source in sources.items():
                        _assert_track_format(
                            self,
                            by_name[name],
                            source,
                            sample_rate=rate,
                            bit_depth=bit_depth,
                            frame_count=frames,
                        )

                    # Restore: sample-exact payloads, preserved format fields,
                    # and byte-identical BWF metadata at every rate/depth.
                    rc, out, err = _run_cli_session(
                        [
                            "restore", str(archive),
                            "-o", str(self.tmp_dir / f"matrix_restore_{tag}"),
                            "--json",
                        ],
                        stdin=io.StringIO(""),
                    )
                    self.assertEqual(rc, 0, err)
                    restored = {t["logical_name"]: t for t in json.loads(out)["tracks"]}
                    self.assertEqual(set(restored), set(sources))
                    # Guard against a vacuous None == None bext comparison: the
                    # fixture must actually emit a bext chunk for every source.
                    src_bext = {
                        name: _wav_raw_metadata_chunks(source.path).get(b"bext")
                        for name, source in sources.items()
                    }
                    for name, bext in src_bext.items():
                        self.assertTrue(bext, f"fixture {name} emitted no bext chunk")
                    for name, source in sources.items():
                        t = restored[name]
                        _assert_track_format(
                            self,
                            t,
                            source,
                            sample_rate=rate,
                            bit_depth=bit_depth,
                            frame_count=frames,
                        )
                        wav = Path(t["restored_path"])
                        self.assertEqual(
                            _wav_fmt_fields(wav), (source.channels, rate, bit_depth)
                        )
                        self.assertEqual(
                            _wav_payload_bytes(wav), _wav_payload_bytes(source.path)
                        )
                        self.assertEqual(
                            _wav_raw_metadata_chunks(wav).get(b"bext"), src_bext[name]
                        )

                    # Extract: stems are sample-exact with real mono/stereo
                    # layouts (mono never duplicated into stereo).
                    rc, out, err = _run_cli_session(
                        [
                            "extract", str(archive),
                            "-o", str(self.tmp_dir / f"matrix_stems_{tag}"),
                            "--json",
                        ],
                        stdin=io.StringIO(""),
                    )
                    self.assertEqual(rc, 0, err)
                    dest = (self.tmp_dir / f"matrix_stems_{tag}" / "P").resolve()
                    sidecar = json.loads((dest / "stems.json").read_text(encoding="utf-8"))
                    stems = {t["logical_name"]: t for t in sidecar["tracks"]}
                    self.assertEqual(set(stems), set(sources))
                    for name, source in sources.items():
                        t = stems[name]
                        _assert_track_format(
                            self,
                            t,
                            source,
                            sample_rate=rate,
                            bit_depth=bit_depth,
                            frame_count=frames,
                        )
                        self.assertIs(t["extracted"], True)
                        stem = dest / t["filename"]
                        self.assertTrue(stem.is_file(), name)
                        self.assertEqual(
                            _wav_fmt_fields(stem), (source.channels, rate, bit_depth)
                        )
                        self.assertEqual(
                            _wav_payload_bytes(stem), _wav_payload_bytes(source.path)
                        )

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_topology_matrix_end_to_end(self) -> None:
        """Issue #9: sparse numbering, silent tracks, all-silent sessions, and
        reviewed MIX inclusion/exclusion survive the full create -> restore ->
        extract vertical. Silent logical tracks are never dropped; mono stays mono.
        """
        # Sparse numbering (tracks 1 and 5) + a silent track, end to end.
        root = self.tmp_dir / "sparse_src"
        root.mkdir()
        _write_test_wav(root / "S_1.WAV", channels=1)
        _write_test_wav(root / "S_5.WAV", channels=1, silent=True)
        archive = self._create_session_archive(root, self.tmp_dir / "sparse_out", prefix="S")

        rc, out, err = _run_cli_session(
            ["restore", str(archive), "-o", str(self.tmp_dir / "sparse_restore"), "--json"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0, err)
        result = json.loads(out)
        self.assertEqual(result["track_count"], 2)
        by_id = {t["track_id"]: t for t in result["tracks"]}
        # Numbering is preserved (no renumbering into a dense 1..N range).
        self.assertEqual(set(by_id), {"track-1", "track-5"})
        self.assertEqual(by_id["track-1"]["logical_name"], "Track 1")
        self.assertEqual(by_id["track-5"]["logical_name"], "Track 5")
        self.assertEqual(
            _wav_payload_bytes(Path(by_id["track-1"]["restored_path"])),
            _wav_payload_bytes(root / "S_1.WAV"),
        )
        # The silent track is restored, not dropped: payload matches the
        # digital-zero source exactly (no hardcoded fixture defaults).
        self.assertEqual(
            _wav_payload_bytes(Path(by_id["track-5"]["restored_path"])),
            _wav_payload_bytes(root / "S_5.WAV"),
        )

        rc, out, err = _run_cli_session(
            ["extract", str(archive), "-o", str(self.tmp_dir / "sparse_stems"), "--json"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0, err)
        dest = (self.tmp_dir / "sparse_stems" / "S").resolve()
        sidecar = json.loads((dest / "stems.json").read_text(encoding="utf-8"))
        tracks = {t["logical_name"]: t for t in sidecar["tracks"]}
        self.assertEqual(set(tracks), {"Track 1", "Track 5"})
        self.assertIs(tracks["Track 1"]["active"], True)
        self.assertIs(tracks["Track 5"]["active"], False)
        self.assertIs(tracks["Track 5"]["extracted"], True)  # silent not dropped
        self.assertEqual(_wav_fmt_fields(dest / "Track 1.wav"), (1, 44100, 24))  # mono stays mono
        self.assertEqual(
            _wav_payload_bytes(dest / "Track 5.wav"), _wav_payload_bytes(root / "S_5.WAV")
        )

        # All-silent session: restore preserves every track as digital zero.
        root2 = self.tmp_dir / "allsilent_src"
        root2.mkdir()
        _write_test_wav(root2 / "Z_1.WAV", channels=1, silent=True)
        _write_test_wav(root2 / "Z_2.WAV", channels=1, silent=True)
        archive2 = self._create_session_archive(root2, self.tmp_dir / "allsilent_out", prefix="Z")
        rc, out, err = _run_cli_session(
            ["restore", str(archive2), "-o", str(self.tmp_dir / "allsilent_restore"), "--json"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0, err)
        result2 = json.loads(out)
        self.assertEqual(result2["track_count"], 2)
        sources2 = {"track-1": root2 / "Z_1.WAV", "track-2": root2 / "Z_2.WAV"}
        for t in result2["tracks"]:
            # Every track restored bit-exactly from its digital-zero source.
            self.assertEqual(
                _wav_payload_bytes(Path(t["restored_path"])),
                _wav_payload_bytes(sources2[t["track_id"]]),
            )

        # Reviewed MIX inclusion flows through restore and extract like any
        # other logical track (not just via mutated-manifest fixtures).
        root3 = self.tmp_dir / "mixchain_src"
        self._make_valid_x8_project(root3)
        mix_out = self.tmp_dir / "mixchain_out"
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root3), "-o", str(mix_out), "--edit"],
            "include-mix",
            _TtyInput("y\n"),
        )
        self.assertEqual(rc, 0, err)
        mix_archive = mix_out / "260924_0038.mka"
        self.assertTrue(mix_archive.is_file(), err)

        rc, out, err = _run_cli_session(
            ["restore", str(mix_archive), "-o", str(self.tmp_dir / "mixchain_restore"), "--json"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0, err)
        result3 = json.loads(out)
        self.assertEqual(result3["track_count"], 4)
        mix_track = next(t for t in result3["tracks"] if t["logical_name"] == "MIX")
        self.assertEqual(Path(mix_track["restored_path"]).name, "260924_0038_MIX.WAV")
        self.assertEqual(
            _wav_payload_bytes(Path(mix_track["restored_path"])),
            _wav_payload_bytes(root3 / "260924_0038_MIX.WAV"),
        )

        rc, out, err = _run_cli_session(
            ["extract", str(mix_archive), "-o", str(self.tmp_dir / "mixchain_stems"), "--json"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0, err)
        dest3 = (self.tmp_dir / "mixchain_stems" / "260924_0038").resolve()
        self.assertTrue((dest3 / "MIX.wav").is_file())
        sidecar3 = json.loads((dest3 / "stems.json").read_text(encoding="utf-8"))
        tracks3 = {t["logical_name"]: t for t in sidecar3["tracks"]}
        self.assertEqual(len(tracks3), 4)
        self.assertIs(tracks3["MIX"]["extracted"], True)
        self.assertEqual(
            _wav_payload_bytes(dest3 / "MIX.wav"),
            _wav_payload_bytes(root3 / "260924_0038_MIX.WAV"),
        )

        # Default create excludes the recorder MIX; the exclusion must survive
        # restore and extract too (no MIX track, WAV, or sidecar entry).
        excl_archive = self._create_session_archive(
            root3, self.tmp_dir / "mixexcl_out", prefix="260924_0038"
        )
        rc, out, err = _run_cli_session(
            ["restore", str(excl_archive), "-o", str(self.tmp_dir / "mixexcl_restore"), "--json"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0, err)
        result4 = json.loads(out)
        self.assertEqual(result4["track_count"], 3)
        self.assertNotIn("MIX", {t["logical_name"] for t in result4["tracks"]})

        rc, out, err = _run_cli_session(
            ["extract", str(excl_archive), "-o", str(self.tmp_dir / "mixexcl_stems"), "--json"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0, err)
        dest4 = (self.tmp_dir / "mixexcl_stems" / "260924_0038").resolve()
        self.assertFalse((dest4 / "MIX.wav").exists())
        sidecar4 = json.loads((dest4 / "stems.json").read_text(encoding="utf-8"))
        tracks4 = {t["logical_name"]: t for t in sidecar4["tracks"]}
        self.assertEqual(len(tracks4), 3)
        self.assertNotIn("MIX", tracks4)

    def test_session_create_mixed_time_reference_override(self) -> None:
        """Issue #9: a mix of unset + present BWF time references fails closed
        automatically and is approvable only through the reviewed common-start
        override (present references must still agree with each other)."""
        root = self.tmp_dir / "mixed_tr"
        root.mkdir()
        _write_test_wav(root / "P_1.WAV", channels=1, time_ref=0)  # recorder left unset
        _write_test_wav(root / "P_2.WAV", channels=1, time_ref=100)  # present
        out_dir = self.tmp_dir / "mixed_tr_out"

        # Without the override: fail closed, no archives, no raw traceback.
        rc, _, err = _run_cli_session(
            ["session", "create", str(root), "-o", str(out_dir), "--yes"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 1)
        self.assertIn("missing BWF time reference", err)
        self.assertNotIn("Traceback", err)
        self.assertFalse(out_dir.exists())

        # The reviewed common-start override excuses the unset reference; the
        # single present reference is preserved as the project time reference.
        rc, _, err = self._run_cli_session_edit(
            ["session", "create", str(root), "-o", str(out_dir), "--edit"],
            "common-start-override",
            _TtyInput("y\n"),
        )
        self._assert_approval_rc(rc, err, out_dir)
        if is_mka_supported():
            rc, out, _ = _run_cli_session(
                ["inspect", str(out_dir / "P.mka"), "--json"], stdin=io.StringIO("")
            )
            self.assertEqual(rc, 0)
            alignment = json.loads(out)["manifest"]["alignment"]
            self.assertEqual(alignment["strategy"], "common-start-override")
            self.assertEqual(alignment["bwf_time_reference_samples"], 100)

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_schema_version_and_structure_enforcement(self) -> None:
        """Unsupported/malformed versions and corrupt integrity evidence fail actionably (issue #10).

        Bool/float lookalikes (true, 3.0) must not pass as integer schema
        versions, a future version is rejected, a bool BWF time reference on a
        v1 manifest is rejected, and corrupt preserved-metadata evidence fails
        during restore — all without tracebacks or partial outputs.
        """
        root = self.tmp_dir / "schema_src"
        self._make_valid_x8_project(root)
        archive = self._create_session_archive(root, self.tmp_dir / "schema_out")

        def future_version(manifest) -> None:
            manifest["schema_version"] = 4

        def bool_version(manifest) -> None:
            manifest["schema_version"] = True

        def float_version(manifest) -> None:
            manifest["schema_version"] = 3.0

        def v1_bool_time_ref(manifest) -> None:
            manifest["schema_version"] = 1
            manifest["alignment"]["bwf_time_reference_samples"] = True

        for name, mutate, needle in (
            ("future", future_version, "schema_version"),
            ("boolver", bool_version, "schema_version"),
            ("floatver", float_version, "schema_version"),
            ("v1boolref", v1_bool_time_ref, "bwf_time_reference_samples"),
        ):
            mutated = self._remux_session_archive(archive, self.tmp_dir / f"{name}.mka", mutate)
            rc, out, err = _run_cli_session(
                ["inspect", str(mutated), "--json"], stdin=io.StringIO("")
            )
            self.assertEqual(rc, 1, name)
            report = json.loads(out)
            self.assertFalse(report["valid"], name)
            self.assertTrue(
                any(needle in e for e in report["errors"]), (name, report["errors"])
            )
            self.assertNotIn("Traceback", err, name)
            dest = self.tmp_dir / f"{name}_dest"
            rc, _out, err = _run_cli_session(
                ["restore", str(mutated), "-o", str(dest)], stdin=io.StringIO("")
            )
            self.assertEqual(rc, 1, name)
            self.assertIn(needle, err, name)
            self.assertNotIn("Traceback", err, name)
            self.assertFalse(dest.exists(), name)

        # Corrupt preserved-metadata evidence fails during restore, actionably.
        def bad_metadata_b64(manifest) -> None:
            raw = manifest["tracks"][0]["metadata"].setdefault("raw", {})
            raw["bext"] = ["!!!not-base64!!!"]

        mutated = self._remux_session_archive(archive, self.tmp_dir / "badmeta.mka", bad_metadata_b64)
        dest = self.tmp_dir / "badmeta_dest"
        rc, _out, err = _run_cli_session(
            ["restore", str(mutated), "-o", str(dest)], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 1)
        self.assertIn("base64", err)
        self.assertNotIn("Traceback", err)
        self.assertFalse(dest.exists())

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_legacy_manifest_absent_and_legacy_reader_rejection(self) -> None:
        """Session archives omit manifest.json; legacy readers reject cleanly (issue #10)."""
        root = self.tmp_dir / "legacymf_src"
        self._make_valid_x8_project(root)
        archive = self._create_session_archive(root, self.tmp_dir / "legacymf_out")

        # A fresh session archive carries no legacy manifest.json attachment.
        rc, out, err = _run_cli_session(["inspect", str(archive), "--json"], stdin=io.StringIO(""))
        self.assertEqual(rc, 0, err)
        report = json.loads(out)
        self.assertTrue(report["valid"], report["errors"])
        self.assertEqual(report["validation"]["manifest_schema"], "pass")
        self.assertEqual(report["validation"]["legacy_manifest_absent"], "pass")

        # A session archive that ALSO carries a legacy manifest.json is invalid.
        fake_legacy = self.tmp_dir / "manifest.json"
        fake_legacy.write_text(json.dumps({"stereo_pairs": []}), encoding="utf-8")
        both = self.tmp_dir / "both.mka"
        subprocess.run(
            [
                "mkvmerge", "-o", str(both), str(archive),
                "--attachment-name", "manifest.json",
                "--attachment-mime-type", "application/json",
                "--attach-file", str(fake_legacy),
            ],
            capture_output=True,
            check=True,
        )
        rc, out, err = _run_cli_session(["inspect", str(both), "--json"], stdin=io.StringIO(""))
        self.assertEqual(rc, 1)
        report = json.loads(out)
        self.assertFalse(report["valid"])
        self.assertTrue(
            any("legacy manifest.json" in e for e in report["errors"]), report["errors"]
        )
        self.assertEqual(report["validation"]["legacy_manifest_absent"], "fail")
        dest = self.tmp_dir / "both_dest"
        rc, _out, err = _run_cli_session(
            ["restore", str(both), "-o", str(dest)], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 1)
        self.assertIn("legacy manifest.json", err)
        self.assertNotIn("Traceback", err)
        self.assertFalse(dest.exists())

        # When the session.json attachment is unreadable, dispatch falls through
        # to the legacy reader, which rejects the file cleanly as missing its
        # expected legacy manifest — never misparsing it as a single-WAV backup.
        damaged = self.tmp_dir / "damaged.mka"
        raw = bytearray(archive.read_bytes())
        raw[0:4] = b"\x00\x00\x00\x00"  # destroy the EBML header magic
        damaged.write_bytes(bytes(raw))
        restored_wav = self.tmp_dir / "damaged_restored.wav"
        rc, _out, err = _run_cli_session(
            ["restore", str(damaged), "-o", str(restored_wav)], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 1)
        self.assertIn("manifest.json", err)
        self.assertNotIn("Traceback", err)
        self.assertFalse(restored_wav.exists())
        rc, _out, err = _run_cli_session(
            ["repack", str(damaged), "--to", "flac", "-o", str(self.tmp_dir / "damaged_repack")],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 1)
        self.assertIn("manifest.json", err)
        self.assertNotIn("Traceback", err)

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_track_identity_by_track_id_not_name_order_position(self) -> None:
        """Audio association follows persistent track_id, not names/order (issue #10)."""
        root = self.tmp_dir / "ident_src"
        self._make_valid_x8_project(root)
        archive = self._create_session_archive(root, self.tmp_dir / "ident_out")

        rc, out, err = _run_cli_session(["inspect", str(archive), "--json"], stdin=io.StringIO(""))
        self.assertEqual(rc, 0, err)
        original = json.loads(out)["manifest"]
        original_ids = [t["track_id"] for t in original["tracks"]]
        original_names = {t["track_id"]: t["logical_name"] for t in original["tracks"]}
        source_by_id = {t["track_id"]: root / t["source_filename"] for t in original["tracks"]}

        def reorder_and_rename(manifest) -> None:
            manifest["tracks"].reverse()
            first, second = manifest["tracks"][0], manifest["tracks"][1]
            first["logical_name"], second["logical_name"] = (
                second["logical_name"],
                first["logical_name"],
            )

        mutated = self._remux_session_archive(
            archive, self.tmp_dir / "reordered.mka", reorder_and_rename
        )

        # Inspect stays valid: the UID-bound mapping is position-independent.
        rc, out, err = _run_cli_session(["inspect", str(mutated), "--json"], stdin=io.StringIO(""))
        self.assertEqual(rc, 0, err)
        report = json.loads(out)
        self.assertTrue(report["valid"], report["errors"])
        mutated_tracks = report["manifest"]["tracks"]
        self.assertEqual([t["track_id"] for t in mutated_tracks], list(reversed(original_ids)))
        swapped_names = {t["track_id"]: t["logical_name"] for t in mutated_tracks}
        self.assertNotEqual(swapped_names, original_names)  # the rename took effect

        # Restore: each track_id still yields its original audio, sample-exact.
        dest = self.tmp_dir / "ident_restored"
        rc, out, err = _run_cli_session(
            ["restore", str(mutated), "-o", str(dest), "--json"], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 0, err)
        restored = json.loads(out)
        self.assertEqual({t["track_id"] for t in restored["tracks"]}, set(original_ids))
        for track in restored["tracks"]:
            self.assertEqual(
                _wav_payload_bytes(Path(track["restored_path"])),
                _wav_payload_bytes(source_by_id[track["track_id"]]),
                track["track_id"],
            )

        # Extract: the sidecar keys identity by track_id; audio follows track_id
        # even though logical names (and thus stem filenames) were swapped.
        rc, out, err = _run_cli_session(
            ["extract", str(mutated), "-o", str(self.tmp_dir / "ident_stems"), "--json"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0, err)
        result = json.loads(out)
        sidecar = json.loads(Path(result["sidecar_path"]).read_text(encoding="utf-8"))
        by_id = {t["track_id"]: t for t in sidecar["tracks"]}
        self.assertEqual(set(by_id), set(original_ids))
        for track_id, entry in by_id.items():
            self.assertEqual(entry["logical_name"], swapped_names[track_id])
            stem = Path(result["output_dir"]) / entry["filename"]
            self.assertEqual(
                _wav_payload_bytes(stem),
                _wav_payload_bytes(source_by_id[track_id]),
                track_id,
            )

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_trackuid_remux_preserved_and_regenerated(self) -> None:
        """Preserved TrackUIDs stay readable; regenerated UIDs fail closed (issue #10)."""
        root = self.tmp_dir / "uid_src"
        self._make_valid_x8_project(root)
        archive = self._create_session_archive(root, self.tmp_dir / "uid_out")

        def container_uids(path: Path) -> list[int]:
            info = json.loads(
                subprocess.run(
                    ["mkvmerge", "-J", str(path)], capture_output=True, text=True, check=True
                ).stdout
            )
            return [t["properties"]["uid"] for t in info["tracks"] if t.get("type") == "audio"]

        rc, out, err = _run_cli_session(["inspect", str(archive), "--json"], stdin=io.StringIO(""))
        self.assertEqual(rc, 0, err)
        manifest = json.loads(out)["manifest"]
        manifest_uids = {t["track_id"]: t["container_track_uid"] for t in manifest["tracks"]}
        source_by_id = {t["track_id"]: root / t["source_filename"] for t in manifest["tracks"]}

        # (a) A plain remux preserves TrackUIDs: same logical mapping, readable.
        preserved = self.tmp_dir / "preserved.mka"
        subprocess.run(
            ["mkvmerge", "-o", str(preserved), str(archive)], capture_output=True, check=True
        )
        self.assertEqual(container_uids(preserved), container_uids(archive))
        rc, out, err = _run_cli_session(["inspect", str(preserved), "--json"], stdin=io.StringIO(""))
        self.assertEqual(rc, 0, err)
        self.assertTrue(json.loads(out)["valid"])
        dest = self.tmp_dir / "preserved_restored"
        rc, out, err = _run_cli_session(
            ["restore", str(preserved), "-o", str(dest), "--json"], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 0, err)
        for track in json.loads(out)["tracks"]:
            self.assertEqual(
                _wav_payload_bytes(Path(track["restored_path"])),
                _wav_payload_bytes(source_by_id[track["track_id"]]),
                track["track_id"],
            )
        rc, out, err = _run_cli_session(
            ["extract", str(preserved), "-o", str(self.tmp_dir / "preserved_stems"), "--json"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0, err)
        sidecar = json.loads(Path(json.loads(out)["sidecar_path"]).read_text(encoding="utf-8"))
        self.assertEqual({t["track_id"] for t in sidecar["tracks"]}, set(manifest_uids))

        # (b) A remux that regenerates TrackUIDs (re-muxed from the extracted
        # WAVs with the original manifest attached) must fail closed: no silent
        # reassignment of audio to a different logical track.
        regenerated = self._remux_session_archive(
            archive, self.tmp_dir / "regenerated.mka", lambda manifest: None, rebind_uids=False
        )
        self.assertNotEqual(sorted(container_uids(regenerated)), sorted(manifest_uids.values()))
        rc, out, err = _run_cli_session(
            ["inspect", str(regenerated), "--json"], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 1)
        report = json.loads(out)
        self.assertFalse(report["valid"])
        self.assertTrue(any("TrackUID" in e for e in report["errors"]), report["errors"])
        self.assertNotIn("Traceback", err)
        regen_dest = self.tmp_dir / "regen_restored"
        regen_stems = self.tmp_dir / "regen_stems"
        for argv in (
            ["restore", str(regenerated), "-o", str(regen_dest)],
            ["extract", str(regenerated), "-o", str(regen_stems)],
        ):
            rc, _out, err = _run_cli_session(argv, stdin=io.StringIO(""))
            self.assertEqual(rc, 1, argv[0])
            self.assertIn("TrackUID", err, argv[0])
            self.assertNotIn("Traceback", err, argv[0])
        self.assertFalse(regen_dest.exists())
        self.assertFalse(regen_stems.exists())

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_repack_refused_and_pruned_from_directory_scans(self) -> None:
        """Session repack reports no v1 target, writes nothing, never goes legacy (issue #10)."""
        root = self.tmp_dir / "repack_src"
        self._make_valid_x8_project(root)
        archive = self._create_session_archive(root, self.tmp_dir / "repack_out")

        for extra in (["--to", "flac"], ["--to", "mka"], ["--to", "wv", "--json"]):
            out_dir = self.tmp_dir / f"repack_refused_{extra[1]}"
            rc, out, err = _run_cli_session(
                ["repack", str(archive), *extra, "-o", str(out_dir)], stdin=io.StringIO("")
            )
            self.assertEqual(rc, 1, extra)
            payload = out if "--json" in extra else err
            self.assertIn("session archive", payload, extra)
            self.assertIn("not available in v1", payload, extra)
            self.assertNotIn("Traceback", err, extra)
            self.assertFalse(out_dir.exists(), extra)

        # A directory scan prunes session archives but still repacks legacy sources.
        scan_dir = self.tmp_dir / "repack_scan"
        scan_dir.mkdir()
        generate_demo_tp7_wav(scan_dir / "legacy_rec.wav", duration_seconds=0.2, active_pairs=(1,))
        scanned_archive = scan_dir / archive.name
        scanned_archive.write_bytes(archive.read_bytes())
        batch_out = self.tmp_dir / "repack_batch_out"
        rc, out, err = _run_cli_session(
            ["repack", str(scan_dir), "--to", "flac", "-o", str(batch_out)], stdin=io.StringIO("")
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("1 repacked", out)
        self.assertTrue((batch_out / "legacy_rec.tp7" / "manifest.json").is_file())
        # The session archive was pruned: untouched, not repacked, not deleted.
        self.assertEqual(scanned_archive.read_bytes(), archive.read_bytes())
        self.assertEqual(list(batch_out.rglob("*.mka")), [])

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_session_restore_malformed_container_track_id_fails_actionably(self) -> None:
        """Identify output without a track id fails actionably, not with a KeyError (issue #10)."""
        from stlipseven.backup import find_audio_binary

        root = self.tmp_dir / "noid_src"
        self._make_valid_x8_project(root)
        archive = self._create_session_archive(root, self.tmp_dir / "noid_out")

        rc, out, err = _run_cli_session(["inspect", str(archive), "--json"], stdin=io.StringIO(""))
        self.assertEqual(rc, 0, err)
        manifest = json.loads(out)["manifest"]

        # Fake `mkvmerge -J` identify output: UID-matched audio tracks whose
        # entries carry no track "id" (malformed container evidence). Real
        # executable resolved via STLIPSEVEN_TOOL_PATH; nothing is mocked.
        identify = {
            "tracks": [
                {
                    "type": "audio",
                    "properties": {
                        "uid": t["container_track_uid"],
                        "audio_channels": t["channels"],
                        "audio_sampling_frequency": t["sample_rate"],
                        "codec_id": "A_PCM/INT/LIT",
                    },
                }
                for t in manifest["tracks"]
            ]
        }
        identify_path = self.tmp_dir / "identify.json"
        identify_path.write_text(json.dumps(identify), encoding="utf-8")
        fake_bin = self.tmp_dir / "noid_bin"
        fake_bin.mkdir()
        fake_mkvmerge = fake_bin / "mkvmerge"
        fake_mkvmerge.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            f"sys.stdout.write(open({str(identify_path)!r}).read())\n",
            encoding="utf-8",
        )
        fake_mkvmerge.chmod(0o755)
        real_mkvmerge = find_audio_binary("mkvmerge")
        assert real_mkvmerge is not None, "test requires real mkvmerge"

        dest = self.tmp_dir / "noid_dest"
        rc, _out, err = self._run_cli_with_tool_path(
            ["restore", str(archive), "-o", str(dest)],
            [fake_bin, Path(real_mkvmerge).parent],
        )
        self.assertEqual(rc, 1)
        self.assertIn("track id", err)
        self.assertNotIn("Traceback", err)
        self.assertFalse(dest.exists())

    def test_extract_active_only_rejected_for_legacy_sources(self) -> None:
        """--active-only is session-only; legacy extraction and its sidecar are unchanged."""
        wav_path = generate_demo_tp7_wav(
            self.tmp_dir / "legacy_rec.wav",
            duration_seconds=0.2,
            sample_rate=48000,
            bit_depth=24,
            active_pairs=(1, 3),
        )
        rc, out, err = _run_cli_session(
            ["extract", str(wav_path), "-o", str(self.tmp_dir / "legacy_active"), "--active-only"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 2)
        self.assertIn("--active-only applies to session archives", err)
        self.assertFalse((self.tmp_dir / "legacy_active").exists())

        # Legacy extraction still works end to end through the CLI, with the
        # legacy (schema_version 1, stereo-pair) sidecar shape untouched.
        rc, out, err = _run_cli_session(
            ["extract", str(wav_path), "-o", str(self.tmp_dir / "legacy_ok"), "--json"],
            stdin=io.StringIO(""),
        )
        self.assertEqual(rc, 0, err)
        result = json.loads(out)
        self.assertEqual(len(result["extracted_stems"]), 2)
        sidecar_path = Path(result["sidecar_path"])
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
        self.assertEqual(sidecar["schema_version"], 1)
        self.assertNotIn("kind", sidecar)
        self.assertNotIn("schema", sidecar)
        self.assertIn("bpm", sidecar)
        self.assertEqual(len(sidecar["tracks"]), 2)

    def test_12ch_wav_analysis_and_6_stereo_pairs(self) -> None:
        """12-channel WAV is analyzed as 6 stereo pairs, distinguishing active audio, analog noise floor, and digital zero."""
        wav_path = generate_demo_tp7_wav(
            self.tmp_dir / "tp7_rec_01.wav",
            duration_seconds=1.5,
            sample_rate=48000,
            bit_depth=24,
            active_pairs=(1, 3, 5),
            noise_floor_pairs=(2,),
            use_extensible_header=True,
            include_cues=True,
        )

        analysis = analyze_wav_file(wav_path, threshold_db=-70.0)
        self.assertEqual(analysis.num_channels, 12)
        self.assertEqual(analysis.sample_rate, 48000)
        self.assertEqual(analysis.bit_depth, 24)
        self.assertEqual(analysis.sample_format, "pcm")
        self.assertEqual(len(analysis.stereo_pairs), 6)

        # Active pairs should be strictly 1, 3, 5
        active_indices = [p.pair_index for p in analysis.active_pairs]
        self.assertEqual(active_indices, [1, 3, 5])

        # Pair 2 has faint noise (~ -83 dBFS), so is_digital_zero is False, but has_audio is False
        pair2 = analysis.stereo_pairs[1]
        self.assertEqual(pair2.pair_index, 2)
        self.assertFalse(pair2.is_digital_zero)
        self.assertFalse(pair2.has_audio)
        self.assertLess(pair2.peak_dbfs, -70.0)

        # Pair 4 and Pair 6 are pure digital zero
        self.assertTrue(analysis.stereo_pairs[3].is_digital_zero)
        self.assertFalse(analysis.stereo_pairs[3].has_audio)
        self.assertTrue(analysis.stereo_pairs[5].is_digital_zero)
        self.assertFalse(analysis.stereo_pairs[5].has_audio)

        # Cue markers parsed from WAV
        self.assertEqual(len(analysis.cue_markers), 2)
        self.assertEqual(analysis.cue_markers[0].label, "Start Jam")
        self.assertEqual(analysis.cue_markers[1].label, "Drop Section")

    def test_96khz_24bit_3_stereo_pairs_mode(self) -> None:
        """TP-7 96kHz/24-bit mode records 3 stereo pairs (6 channels) and filters silent pairs."""
        wav_path = generate_demo_tp7_wav(
            self.tmp_dir / "tp7_96k.wav",
            duration_seconds=0.5,
            sample_rate=96000,
            bit_depth=24,
            active_pairs=(1, 3),
            noise_floor_pairs=(2,),
        )
        analysis = analyze_wav_file(wav_path, threshold_db=-70.0)
        self.assertEqual(analysis.sample_rate, 96000)
        self.assertEqual(analysis.bit_depth, 24)
        self.assertEqual(analysis.num_channels, 6)
        self.assertEqual(len(analysis.stereo_pairs), 3)
        self.assertEqual([p.pair_index for p in analysis.active_pairs], [1, 3])
        self.assertFalse(analysis.stereo_pairs[1].is_digital_zero)
        self.assertFalse(analysis.stereo_pairs[1].has_audio)

    def test_extract_stereo_stems_valid_wavs(self) -> None:
        """Extracted stereo stems are valid 2-channel WAV files with matching sample rate and bit depth."""
        wav_path = generate_demo_tp7_wav(
            self.tmp_dir / "tp7_rec_02.wav",
            duration_seconds=0.5,
            sample_rate=48000,
            bit_depth=24,
            active_pairs=(2, 6),
        )
        analysis = analyze_wav_file(wav_path, threshold_db=-70.0)
        stems_dir = self.tmp_dir / "stems"
        stems = extract_stereo_stems(analysis, stems_dir)

        self.assertEqual(len(stems), 2)
        self.assertEqual([s.pair_index for s in stems], [2, 6])

        for stem in stems:
            self.assertIsNotNone(stem.stem_path)
            assert stem.stem_path is not None
            self.assertTrue(stem.stem_path.is_file())
            stem_analysis = analyze_wav_file(stem.stem_path)
            self.assertEqual(stem_analysis.num_channels, 2)
            self.assertEqual(stem_analysis.sample_rate, 48000)
            self.assertEqual(stem_analysis.bit_depth, 24)
            self.assertEqual(stem_analysis.num_frames, analysis.num_frames)
            self.assertTrue(stem_analysis.stereo_pairs[0].has_audio)

            # Verify macOS afinfo recognizes the generated stereo WAV
            if Path("/usr/bin/afinfo").is_file():
                proc = subprocess.run(
                    ["/usr/bin/afinfo", str(stem.stem_path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0)
                self.assertIn("2 ch,  48000 Hz", proc.stdout)

    def test_ableton_and_logic_project_generation_only_active_tracks(self) -> None:
        """DAW project generator creates Ableton (.als) and Logic (.logicx/.fcpxml) with ONLY active stereo tracks."""
        wav_path = generate_demo_tp7_wav(
            self.tmp_dir / "FieldSession.wav",
            duration_seconds=1.0,
            sample_rate=48000,
            bit_depth=24,
            active_pairs=(1, 4, 5),
            noise_floor_pairs=(2, 3),
        )
        out_dir = self.tmp_dir / "OutputProjects"
        cfg = ProjectConfig(
            source_wav=wav_path,
            output_dir=out_dir,
            project_name="FieldSession",
            daw="both",
            threshold_db=-70.0,
            bpm=124.0,
            track_names={1: "OP-XY Synth", 4: "TX-6 Drums", 5: "TP-7 Internal Mic"},
        )
        result = create_projects_from_wav(cfg)

        # 1. Verify exactly 3 active stereo tracks extracted
        self.assertEqual(len(result.extracted_stems), 3)
        self.assertEqual([s.pair_index for s in result.extracted_stems], [1, 4, 5])

        # 2. Verify Ableton Live project structure & .als XML contents
        self.assertIsNotNone(result.ableton_als_path)
        assert result.ableton_als_path is not None
        assert result.ableton_project_dir is not None
        self.assertTrue(result.ableton_als_path.is_file())

        imported_wavs = sorted(
            p.name for p in (result.ableton_project_dir / "Samples" / "Imported").glob("*.wav")
        )
        self.assertEqual(
            imported_wavs,
            ["Track_01_Ch1-2.wav", "Track_04_Ch7-8.wav", "Track_05_Ch9-10.wav"],
        )

        with gzip.open(result.ableton_als_path, "rb") as fp:
            als_root = ET.fromstring(fp.read())

        audio_tracks = als_root.findall("LiveSet/Tracks/AudioTrack")
        midi_tracks = als_root.findall("LiveSet/Tracks/MidiTrack")
        self.assertEqual(len(midi_tracks), 0)
        self.assertEqual(len(audio_tracks), 3)

        track_names_in_als = [
            t.find("Name/EffectiveName").attrib["Value"]  # type: ignore[union-attr]
            for t in audio_tracks
        ]
        self.assertEqual(
            track_names_in_als,
            ["OP-XY Synth", "TX-6 Drums", "TP-7 Internal Mic"],
        )

        # Verify each AudioTrack has an AudioClip in Arrangement View
        for t in audio_tracks:
            arr_clip = t.find(
                "DeviceChain/MainSequencer/Sample/ArrangerAutomation/Events/AudioClip"
            )
            self.assertIsNotNone(arr_clip)

        # Verify NO parent XML element in .als has duplicate child 'Id' attributes
        # (prevents Ableton Live "Non-unique list ids" error)
        for parent in als_root.iter():
            child_ids = [ch.attrib["Id"] for ch in parent if "Id" in ch.attrib]
            self.assertEqual(
                len(child_ids),
                len(set(child_ids)),
                f"Duplicate child list IDs under <{parent.tag}>: {child_ids}",
            )

        # Verify all Pointee / AutomationTarget IDs across AudioTracks are unique
        seen_target_ids: set[int] = set()
        for t in audio_tracks:
            for el in t.iter():
                if el.tag in ("AutomationTarget", "ModulationTarget", "Pointee") and "Id" in el.attrib:
                    tid = int(el.attrib["Id"])
                    self.assertNotIn(tid, seen_target_ids)
                    seen_target_ids.add(tid)

        # Verify Ableton Live Tempo (Manual, Tempo AutomationEnvelope FloatEvents, and Scenes)
        for tempo_manual in als_root.findall(".//Tempo/Manual"):
            self.assertEqual(tempo_manual.attrib.get("Value"), "124")
        for mtag in ("MainTrack", "MasterTrack"):
            m_el = als_root.find(f"LiveSet/{mtag}")
            if m_el is None:
                continue
            t_target = m_el.find("DeviceChain/Mixer/Tempo/AutomationTarget")
            if t_target is not None and "Id" in t_target.attrib:
                tid = t_target.attrib["Id"]
                for env in m_el.findall("AutomationEnvelopes/Envelopes/AutomationEnvelope"):
                    pid = env.find("EnvelopeTarget/PointeeId")
                    if pid is not None and pid.attrib.get("Value") == tid:
                        for fe in env.findall("Automation/Events/FloatEvent"):
                            self.assertEqual(fe.attrib.get("Value"), "124")
        for scene_tempo in als_root.findall(".//Scenes/Scene/Tempo"):
            self.assertEqual(scene_tempo.attrib.get("Value"), "124")

        # Verify each Ableton AudioTrack has a distinct palette Color value
        ableton_colors = [t.find("Color").attrib["Value"] for t in audio_tracks]  # type: ignore[union-attr]
        self.assertEqual(len(set(ableton_colors)), 3)

        next_pointee = int(als_root.find("LiveSet/NextPointeeId").attrib["Value"])  # type: ignore[union-attr]
        self.assertGreater(next_pointee, max(seen_target_ids))

        # 3. Verify Apple Logic Pro project bundle (.logicx) and .fcpxml
        self.assertIsNotNone(result.logic_bundle_path)
        self.assertIsNotNone(result.logic_fcpxml_path)
        assert result.logic_bundle_path is not None
        assert result.logic_fcpxml_path is not None

        logic_wavs = sorted(
            p.name for p in (result.logic_bundle_path / "Media" / "Audio Files").glob("*.wav")
        )
        self.assertEqual(
            logic_wavs,
            ["Track_01_Ch1-2.wav", "Track_04_Ch7-8.wav", "Track_05_Ch9-10.wav"],
        )

        with open(
            result.logic_bundle_path / "Alternatives" / "000" / "MetaData.plist", "rb"
        ) as fp:
            meta = plistlib.load(fp)
        self.assertEqual(meta["NumberOfTracks"], 3)
        self.assertEqual(meta["SampleRate"], 48000)
        self.assertEqual(meta["BeatsPerMinute"], 124.0)
        self.assertEqual(len(meta["AudioFiles"]), 3)

        # Verify patched Alternatives/000/ProjectData binary inside .logicx
        proj_data_path = result.logic_bundle_path / "Alternatives" / "000" / "ProjectData"
        if proj_data_path.is_file():
            pdata = proj_data_path.read_bytes()
            self.assertEqual(pdata[:4], b"#G\xc0\xab")
            body_len = struct.unpack_from("<Q", pdata, 16)[0]
            self.assertEqual(body_len + 24, len(pdata))

            pos = 24
            chunks: list[tuple[str, bytes, bytes]] = []
            while pos + 36 <= len(pdata):
                tag = pdata[pos : pos + 4][::-1].decode("latin1")
                hdr24 = pdata[pos + 4 : pos + 28]
                plen = struct.unpack_from("<Q", pdata, pos + 28)[0]
                pay = pdata[pos + 36 : pos + 36 + plen]
                chunks.append((tag, hdr24, pay))
                pos += 36 + plen
            self.assertEqual(pos, len(pdata))
            self.assertEqual(chunks[0][0], "Song")

            # Verify every MSeq chunk is immediately followed by Trak chunk(s)
            for c_idx, (tag, _, _) in enumerate(chunks):
                if tag == "MSeq":
                    self.assertEqual(
                        chunks[c_idx + 1][0],
                        "Trak",
                        f"MSeq at index {c_idx} not followed by Trak (got {chunks[c_idx + 1][0]})",
                    )
                elif tag == "AuFl":
                    self.assertEqual(
                        chunks[c_idx + 1][0],
                        "AuRg",
                        f"AuFl at index {c_idx} not followed by AuRg (got {chunks[c_idx + 1][0]})",
                    )

            aufl_chunks = [c for c in chunks if c[0] == "AuFl"]
            aurg_chunks = [c for c in chunks if c[0] == "AuRg"]
            self.assertEqual(len(aufl_chunks), 3)
            self.assertEqual(len(aurg_chunks), 3)
            for _, _, aurg_pay in aurg_chunks:
                rname_len = struct.unpack_from("<H", aurg_pay, 74)[0]
                padded_rname_len = rname_len + (1 if rname_len % 2 == 1 else 0)
                self.assertEqual(len(aurg_pay), 76 + padded_rname_len + 133)
                tail = aurg_pay[76 + padded_rname_len :]
                self.assertNotEqual(tail[86:102], b"\x00" * 16)
                self.assertEqual(tail[102:106], b"\xff\xff\xff\xff")

            # Verify Main Arrangement MSeq has ONLY the 3 active stereo audio tracks (no Master track in arrangement)
            for c_idx, (tag, hdr24, mseq_pay) in enumerate(chunks):
                if tag == "MSeq" and hdr24[2] == 0x17 and hdr24[6:10] == b"\x04\x00\x00\x00":
                    main_traks = []
                    j = c_idx + 1
                    while j < len(chunks) and chunks[j][0] == "Trak":
                        if len(chunks[j][2]) > 0:
                            main_traks.append(chunks[j])
                        j += 1
                    self.assertEqual(len(main_traks), 3)  # ONLY 3 active audio tracks (no Master track)
                    self.assertEqual(mseq_pay[2], 0x01)
                    seq_name_len = struct.unpack_from("<H", mseq_pay, 16)[0]
                    padded_seq_name_len = seq_name_len + (1 if seq_name_len % 2 == 1 else 0)
                    marker_off = 18 + padded_seq_name_len + 8
                    self.assertEqual(
                        struct.unpack_from("<H", mseq_pay, marker_off + 2)[0],
                        len(main_traks) * 60,
                    )
                    # Verify Arrangement EvSq has 3 * 80 + 16 = 256 bytes (3 audio region events)
                    self.assertEqual(chunks[j][0], "EvSq")
                    self.assertEqual(len(chunks[j][2]), 3 * 80 + 16)
                    self.assertEqual(chunks[j][2][15], 0x00)
                    self.assertEqual(chunks[j][2][56], 0x00)
                    break

            # Verify no reverb bus Envi chunks (0x5c, 0x60) and no plugin names in ProjectData
            envi_cs_ids = [
                struct.unpack_from("<I", h, 6)[0] for t, h, _ in chunks if t == "Envi"
            ]
            self.assertNotIn(0x5C, envi_cs_ids)
            self.assertNotIn(0x60, envi_cs_ids)
            for forbidden_plugin in (b"Compressor", b"ChromaVerb", b"Space Designer"):
                self.assertNotIn(forbidden_plugin, pdata)

            # Verify audio channel strip AuCO chunks have clean settings, intact UUID bindings, and synced key flags
            audio_aucos = [
                (struct.unpack_from("<I", h, 10)[0], p)
                for t, h, p in chunks
                if t == "AuCO"
                and h[6:10] == b"\x24\x00\x00\x00"
                and struct.unpack_from("<I", h, 10)[0] < 3
                and len(p) >= 201
            ]
            self.assertEqual(len(audio_aucos), 3)
            envi_uuids = {
                struct.unpack_from("<I", h, 6)[0]: p[-16:]
                for t, h, p in chunks
                if t == "Envi" and len(p) >= 200
            }
            for _cs_idx, ac_pay in audio_aucos:
                fw = struct.unpack_from("<H", ac_pay, 26)[0]
                self.assertEqual(len(ac_pay), 201 + 4 * fw)
                self.assertEqual(ac_pay[24:26], b"\x01\x01")
                self.assertEqual(ac_pay[78], 215)
                self.assertEqual(ac_pay[80:84], b"\x00\x00\x00\x00")
                self.assertEqual(ac_pay[85], 90)
                self.assertEqual(ac_pay[89], 64)
                self.assertEqual(struct.unpack_from("<HH", ac_pay, 92), (0, 0xFFFF))
                self.assertEqual(ac_pay[112:114], b"\x00\x00")
                self.assertEqual(ac_pay[123], 2)
                for k in range(fw):
                    self.assertEqual(
                        struct.unpack_from("<I", ac_pay, 132 + 4 * k)[0],
                        1 if k == 9 else 0,
                    )
                self.assertNotEqual(ac_pay[-48:-32], b"\x00" * 16)
                self.assertNotEqual(ac_pay[-32:-16], b"\x00" * 16)
                self.assertEqual(ac_pay[-16:], b"\x00" * 16)
            self.assertEqual(envi_uuids[0x58], audio_aucos[0][1][-48:-32])

            # Verify active Envi tracks (+155) and AuRg regions (+3) carry matching distinct colors
            envi_colors = [
                next(
                    p[155]
                    for t, h, p in chunks
                    if t == "Envi" and len(p) >= 200 and struct.unpack_from("<I", h, 6)[0] == cs_id
                )
                for cs_id in (0x58, 0x64, 0x68)
            ]
            aurg_colors = [p[3] for _, _, p in aurg_chunks]
            self.assertEqual(envi_colors, aurg_colors)
            self.assertEqual(len(set(envi_colors)), 3)

            for expected_name in (b"OP-XY Synth", b"TX-6 Drums", b"TP-7 Internal Mic"):
                self.assertIn(expected_name, pdata)

        fcpxml_root = ET.parse(result.logic_fcpxml_path).getroot()
        self.assertEqual(fcpxml_root.attrib.get("version"), "1.8")
        assets = fcpxml_root.findall("resources/asset")
        self.assertEqual(len(assets), 3)
        audio_clips = list(fcpxml_root.iter("audio"))
        self.assertEqual(len(audio_clips), 3)

    def test_all_silent_tracks_raises_error_unless_forced(self) -> None:
        """If all 6 stereo pairs are silent, NoActiveAudioTracksError is raised unless include_silent_tracks=True."""
        wav_path = generate_demo_tp7_wav(
            self.tmp_dir / "SilentRec.wav",
            duration_seconds=0.5,
            active_pairs=(),
            noise_floor_pairs=(1, 2),
        )
        cfg = ProjectConfig(
            source_wav=wav_path,
            output_dir=self.tmp_dir / "out",
            threshold_db=-70.0,
        )
        with self.assertRaises(NoActiveAudioTracksError):
            create_projects_from_wav(cfg)

        # With include_silent_tracks=True, all 6 pairs are included
        cfg.include_silent_tracks = True
        res = create_projects_from_wav(cfg)
        self.assertEqual(len(res.extracted_stems), 6)

    def test_mtp_parsing_and_tp7_workflow(self) -> None:
        """MTP folder/file parsing and mocked TP-7 download -> project creation."""
        sample_folders = "10\trecordings\n  11\t2026-11\n20\tlibrary\n"
        folders = parse_mtp_folders_output(sample_folders)
        self.assertEqual(folders[10], "recordings")
        self.assertEqual(folders[11], "recordings/2026-11")

        sample_files = """
File ID: 101
   Filename: TP7_Jam_001.wav
   File size 24576000 (0x01770000) bytes
   Parent ID: 10
   Modification date: 1700000100
File ID: 102
   Filename: Notes.txt
   File size 120 bytes
   Parent ID: 10
File ID: 105
   Filename: TP7_Jam_002.wav
   File size 49152000 (0x02EE0000) bytes
   Parent ID: 11
   Modification date: 1700000500
"""
        wav_files = parse_mtp_files_output(sample_files, folders=folders, wav_only=True)
        self.assertEqual(len(wav_files), 2)
        self.assertEqual(wav_files[0].file_id, 101)
        self.assertEqual(wav_files[1].file_id, 105)
        self.assertEqual(wav_files[1].display_path, "recordings/2026-11/TP7_Jam_002.wav")

        # 'latest' picks file 105
        latest = select_tp7_file(wav_files, "latest")
        self.assertEqual(latest.file_id, 105)

        # By ID '101'
        by_id = select_tp7_file(wav_files, "101")
        self.assertEqual(by_id.file_id, 101)

        # By substring 'Jam_001'
        by_sub = select_tp7_file(wav_files, "Jam_001")
        self.assertEqual(by_sub.file_id, 101)

        # Mock download_tp7_wav to test create_projects_from_tp7 end-to-end
        demo_wav = generate_demo_tp7_wav(
            self.tmp_dir / "TP7_Jam_002.wav",
            duration_seconds=0.5,
            active_pairs=(1, 2),
        )

        def _fake_download(destination_dir: str | Path, selector: str | None = None, device_file=None):
            dest = Path(destination_dir) / "TP7_Jam_002.wav"
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(demo_wav.read_bytes())
            return dest, TP7DeviceFile(
                file_id=105,
                filename="TP7_Jam_002.wav",
                size_bytes=demo_wav.stat().st_size,
                folder_path="recordings",
            )

        with mock.patch("stlipseven.core.download_tp7_wav", side_effect=_fake_download):
            result, dev_file = create_projects_from_tp7(
                output_dir=self.tmp_dir / "tp7_out",
                tp7_selector="latest",
                daw="both",
            )
            self.assertEqual(dev_file.file_id, 105)
            self.assertEqual(len(result.extracted_stems), 2)
            self.assertTrue(result.ableton_als_path.is_file())  # type: ignore[union-attr]
            self.assertTrue(result.logic_bundle_path.is_dir())  # type: ignore[union-attr]

    def test_cli_commands_end_to_end(self) -> None:
        """Test CLI subcommands: demo-wav, inspect --json, convert shorthand."""
        import contextlib
        import io

        demo_wav = self.tmp_dir / "cli_demo.wav"
        with contextlib.redirect_stdout(io.StringIO()):
            rc = cli_main(
                [
                    "demo-wav",
                    str(demo_wav),
                    "--duration",
                    "0.5",
                    "--active-pairs",
                    "2,4",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertTrue(demo_wav.is_file())

        # Shorthand invocation: `stlipseven <wav_file> --json` routes to `inspect`
        inspect_json_out = io.StringIO()
        with contextlib.redirect_stdout(inspect_json_out):
            rc_insp = cli_main([str(demo_wav), "--json"])
        self.assertEqual(rc_insp, 0)
        insp_data = json.loads(inspect_json_out.getvalue())
        self.assertEqual(insp_data["active_pair_count"], 2)

        # Primary stem extraction: `stlipseven extract <wav_file> -o <stems_dir> --json`
        stems_dir = self.tmp_dir / "cli_stems"
        ext_json_out = io.StringIO()
        with contextlib.redirect_stdout(ext_json_out):
            rc_ext = cli_main(
                [
                    "extract",
                    str(demo_wav),
                    "-o",
                    str(stems_dir),
                    "--track-name",
                    "2=TX-6 Synth",
                    "--json",
                ]
            )
        self.assertEqual(rc_ext, 0)
        ext_data = json.loads(ext_json_out.getvalue())
        self.assertEqual(ext_data["project_name"], "cli_demo")
        sidecar_path = Path(ext_data["sidecar_path"])
        self.assertTrue(sidecar_path.is_file())
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
        self.assertEqual(sidecar["schema_version"], 1)
        self.assertEqual(sidecar["source"]["format"], "wav")
        self.assertEqual(len(sidecar["tracks"]), 2)
        self.assertEqual(sidecar["tracks"][0]["name"], "TX-6 Synth")
        for track in sidecar["tracks"]:
            self.assertTrue(Path(track["path"]).is_file())

        # Legacy DAW export: `stlipseven legacy daw <wav_file> -o <out_dir> --json`
        out_dir = self.tmp_dir / "cli_projects"
        json_out = io.StringIO()
        with contextlib.redirect_stdout(json_out):
            rc2 = cli_main(
                [
                    "legacy",
                    "daw",
                    str(demo_wav),
                    "-o",
                    str(out_dir),
                    "--daw",
                    "both",
                    "--track-name",
                    "2=TX-6 Synth",
                    "--json",
                ]
            )
        self.assertEqual(rc2, 0)
        self.assertIn('"project_name": "cli_demo"', json_out.getvalue())
        self.assertTrue((out_dir / "cli_demo Project" / "cli_demo.als").is_file())
        self.assertTrue((out_dir / "cli_demo Logic Project" / "cli_demo.logicx").is_dir())

        # Deprecated `convert` alias still works and emits stderr notice
        conv_err = io.StringIO()
        conv_out = io.StringIO()
        with contextlib.redirect_stdout(conv_out), contextlib.redirect_stderr(conv_err):
            rc3 = cli_main(["convert", str(demo_wav), "-d", "ableton", "-o", str(out_dir), "--json"])
        self.assertEqual(rc3, 0)
        self.assertIn("deprecated", conv_err.getvalue().lower())
        self.assertIn("legacy daw", conv_err.getvalue().lower())

    def test_tempo_detection_and_metadata(self) -> None:
        """Test audio tempo detection and ACID metadata BPM extraction."""
        tempo_wav = self.tmp_dir / "tempo_test.wav"
        generate_demo_tp7_wav(
            output_path=tempo_wav,
            duration_seconds=6.0,
            sample_rate=48000,
            tempo_bpm=128.0,
            active_pairs=(1, 3),
        )

        analysis = analyze_wav_file(tempo_wav)
        self.assertEqual(analysis.metadata_bpm, 128.0)
        self.assertIsNotNone(analysis.detected_bpm)
        self.assertAlmostEqual(analysis.detected_bpm, 128.0, delta=1.5)  # type: ignore[arg-type]
        self.assertAlmostEqual(analysis.estimated_bpm, 128.0, delta=1.5)

        # Ensure create_projects_from_wav uses estimated_bpm when bpm=None
        config = ProjectConfig(
            source_wav=tempo_wav,
            output_dir=self.tmp_dir / "auto_bpm_out",
            bpm=None,
            daw="both",
        )
        res = create_projects_from_wav(config)
        self.assertIsNotNone(res.ableton_als_path)
        self.assertIsNotNone(res.logic_bundle_path)

    def test_opxy_profile_and_track_prioritization(self) -> None:
        """Test OP-XY preset profile naming and rhythmic Track 1 tempo prioritization."""
        wav_path = self.tmp_dir / "opxy_test.wav"
        generate_demo_tp7_wav(
            output_path=wav_path,
            duration_seconds=4.0,
            sample_rate=48000,
            tempo_bpm=120.0,
            active_pairs=(1,),
        )
        analysis = analyze_wav_file(wav_path, profile="opxy")
        self.assertEqual(analysis.stereo_pairs[0].name, "OP-XY Submix (Drums/Bass/Keys)")
        self.assertTrue(analysis.stereo_pairs[0].has_audio)

    def test_musical_key_and_scale_detection_and_daw_export(self) -> None:
        """Test musical key/scale detection and corresponding Ableton/Logic DAW project settings."""
        # Test C Major synthetic WAV (pairs 1, 3, 5 default are C/E/G)
        cmaj_wav = self.tmp_dir / "cmaj_test.wav"
        generate_demo_tp7_wav(
            output_path=cmaj_wav,
            duration_seconds=6.0,
            sample_rate=48000,
            active_pairs=(1, 3, 5),
        )
        cmaj_analysis = analyze_wav_file(cmaj_wav)
        self.assertEqual(cmaj_analysis.detected_root, "C")
        self.assertEqual(cmaj_analysis.detected_scale, "major")
        self.assertEqual(cmaj_analysis.estimated_key, "C major")

        # Generate DAW projects with auto-detected key
        cfg = ProjectConfig(
            source_wav=cmaj_wav,
            output_dir=self.tmp_dir / "key_projects",
            daw="both",
        )
        res = create_projects_from_wav(cfg)
        self.assertEqual(res.resolved_key, "C major")

        # Verify Ableton Live .als has Root=0 (C), Name=0 (Major)
        with gzip.open(res.ableton_als_path, "rb") as gz:
            als_root = ET.fromstring(gz.read())
        si = als_root.find(".//LiveSet/ScaleInformation")
        self.assertIsNotNone(si)
        self.assertEqual(si.find("Root").attrib.get("Value"), "0")
        self.assertEqual(si.find("Name").attrib.get("Value"), "0")

        # Verify Logic Pro MetaData.plist has SongKey="C", SongGenderKey="major", SignatureKey=7
        meta_path = res.logic_bundle_path / "Alternatives" / "000" / "MetaData.plist"
        self.assertTrue(meta_path.is_file())
        with open(meta_path, "rb") as fp:
            meta = plistlib.load(fp)
        self.assertEqual(meta["SongKey"], "C")
        self.assertEqual(meta["SongGenderKey"], "major")
        self.assertEqual(meta["SignatureKey"], 7)

        # Test manual override with --key "C#m"
        cfg_override = ProjectConfig(
            source_wav=cmaj_wav,
            output_dir=self.tmp_dir / "key_override_projects",
            key="C#m",
            daw="both",
        )
        res_override = create_projects_from_wav(cfg_override)
        self.assertEqual(res_override.resolved_key, "C# minor")

        # Verify Ableton has Root=1 (C#), Name=1 (Minor)
        with gzip.open(res_override.ableton_als_path, "rb") as gz:
            als_override = ET.fromstring(gz.read())
        si_ov = als_override.find(".//LiveSet/ScaleInformation")
        self.assertEqual(si_ov.find("Root").attrib.get("Value"), "1")
        self.assertEqual(si_ov.find("Name").attrib.get("Value"), "1")

        # Verify Logic has SongKey="C#", SongGenderKey="minor", SignatureKey=27
        meta_ov_path = res_override.logic_bundle_path / "Alternatives" / "000" / "MetaData.plist"
        with open(meta_ov_path, "rb") as fp:
            meta_ov = plistlib.load(fp)
        self.assertEqual(meta_ov["SongKey"], "C#")
        self.assertEqual(meta_ov["SongGenderKey"], "minor")
        self.assertEqual(meta_ov["SignatureKey"], 27)

        # Verify binary ProjectData also carries C# minor when Logic template ProjectData is available
        pdata_ov_path = res_override.logic_bundle_path / "Alternatives" / "000" / "ProjectData"
        if pdata_ov_path.is_file():
            pdata_ov = pdata_ov_path.read_bytes()
            pos = 24
            found_sig_key = None
            found_song_roots = None
            while pos + 36 <= len(pdata_ov):
                tag = pdata_ov[pos : pos + 4][::-1].decode("latin1")
                length = struct.unpack_from("<I", pdata_ov, pos + 28)[0]
                pay = pdata_ov[pos + 36 : pos + 36 + length]
                pos += 36 + length
                if tag == "Song" and len(pay) >= 880:
                    found_song_roots = (pay[179], pay[879])
                elif (
                    tag == "EvSq"
                    and len(pay) >= 64
                    and struct.unpack_from("<H", pay, 0)[0] in (0x30, 0x32)
                ):
                    for off in range(0, len(pay) - 16 + 1, 16):
                        if not (pay[off + 7] & 0x80) and struct.unpack_from("<H", pay, off)[0] == 0x32:
                            found_sig_key = pay[off + 12]
            if found_song_roots is not None:
                self.assertEqual(found_song_roots, (1, 1))
                self.assertEqual(found_sig_key, 27)

    def test_tempo_track_selection_and_align_grid(self) -> None:
        """Test --tempo-track anchor selection and --align-grid beat offset in Ableton & Logic."""
        sr = 48000
        dur = 6.0
        n_frames = int(sr * dur)
        num_ch = 12
        wav_path = self.tmp_dir / "offset_grid.wav"

        # Pre-build 24-bit samples: pair 1 = steady tone, pair 3 = 0.35s silence + 120 BPM (0.5s) pulses
        import math as _m

        samples = bytearray(n_frames * num_ch * 3)
        preroll_frames = int(0.35 * sr)
        beat_frames = int(0.50 * sr)
        pulse_len = int(0.04 * sr)
        scale_24 = 4000000

        for f in range(n_frames):
            base = f * num_ch * 3
            # Pair 1: steady soft pad on Ch 1-2
            v1 = int(0.15 * scale_24 * _m.sin(2.0 * _m.pi * 220.0 * f / sr))
            b1 = v1.to_bytes(3, "little", signed=True)
            samples[base : base + 3] = b1
            samples[base + 3 : base + 6] = b1

            # Pair 3 (Ch 5-6, byte offsets 12..18): 0.35s pre-roll then sharp 120 BPM drum clicks
            if f >= preroll_frames:
                pos_in_beat = (f - preroll_frames) % beat_frames
                if pos_in_beat < pulse_len:
                    env = 1.0 - (pos_in_beat / pulse_len)
                    v3 = int(0.8 * scale_24 * env * _m.sin(2.0 * _m.pi * 100.0 * pos_in_beat / sr))
                    b3 = v3.to_bytes(3, "little", signed=True)
                    samples[base + 12 : base + 15] = b3
                    samples[base + 15 : base + 18] = b3

        data_sz = len(samples)
        riff_sz = 36 + data_sz
        hdr = struct.pack(
            "<4sI4s4sIHHIIHH4sI",
            b"RIFF",
            riff_sz,
            b"WAVE",
            b"fmt ",
            16,
            1,
            num_ch,
            sr,
            sr * num_ch * 3,
            num_ch * 3,
            24,
            b"data",
            data_sz,
        )
        wav_path.write_bytes(hdr + bytes(samples))

        analysis = analyze_wav_file(wav_path, tempo_track=3)
        self.assertEqual(analysis.tempo_pair_index, 3)
        self.assertIsNotNone(analysis.detected_bpm)
        self.assertAlmostEqual(analysis.detected_bpm, 120.0, delta=1.5)  # type: ignore[arg-type]
        self.assertAlmostEqual(analysis.beat_offset_seconds, 0.35, delta=0.02)

        cfg = ProjectConfig(
            source_wav=wav_path,
            output_dir=self.tmp_dir / "aligned_out",
            daw="both",
            bpm=120.0,
            tempo_track=3,
            align_grid=True,
        )
        res = create_projects_from_wav(cfg)
        self.assertAlmostEqual(res.grid_offset_seconds, 0.35, delta=0.02)
        expected_frames = int(round(res.grid_offset_seconds * sr))

        # Check Ableton AudioClip <LoopStart> and <WarpMarker Id="0" SecTime="...">
        with gzip.open(res.ableton_als_path, "rb") as gz:  # type: ignore[arg-type]
            als_root = ET.fromstring(gz.read())
        for t in als_root.findall("LiveSet/Tracks/AudioTrack"):
            wm0 = t.find("DeviceChain/MainSequencer/Sample/ArrangerAutomation/Events/AudioClip/WarpMarkers/WarpMarker[@Id='0']")
            self.assertIsNotNone(wm0)
            self.assertEqual(wm0.attrib.get("BeatTime"), "0")  # type: ignore[union-attr]
            self.assertAlmostEqual(float(wm0.attrib.get("SecTime", "0")), res.grid_offset_seconds, delta=1e-4)  # type: ignore[union-attr]
            ls = t.find("DeviceChain/MainSequencer/Sample/ArrangerAutomation/Events/AudioClip/Loop/LoopStart")
            self.assertAlmostEqual(float(ls.attrib.get("Value", "0")), res.grid_offset_seconds, delta=1e-4)  # type: ignore[union-attr]

        # Check Logic AuRg start frame (+6) and frame length (+22) when Logic template ProjectData is available
        pdata_path = res.logic_bundle_path / "Alternatives" / "000" / "ProjectData"  # type: ignore[operator]
        if pdata_path.is_file():
            pdata = pdata_path.read_bytes()
            pos = 24
            aurg_offsets = []
            aurg_lengths = []
            while pos + 36 <= len(pdata):
                tag = pdata[pos : pos + 4][::-1].decode("latin1")
                plen = struct.unpack_from("<I", pdata, pos + 28)[0]
                pay = pdata[pos + 36 : pos + 36 + plen]
                pos += 36 + plen
                if tag == "AuRg":
                    aurg_offsets.append(struct.unpack_from("<Q", pay, 6)[0])
                    aurg_lengths.append(struct.unpack_from("<Q", pay, 22)[0])
            self.assertEqual(aurg_offsets, [expected_frames, expected_frames])
            self.assertEqual(aurg_lengths, [n_frames - expected_frames, n_frames - expected_frames])
        else:
            self.assertTrue(res.logic_bundle_path.is_dir())  # type: ignore[union-attr]
            self.assertTrue(res.logic_fcpxml_path.is_file())  # type: ignore[union-attr]

    def test_cancellation_token_protocol(self) -> None:
        """Shared cancellation predicates accept absent, unset, and set tokens."""
        import threading

        self.assertFalse(cancellation_requested(None))
        cancel_token = threading.Event()
        self.assertFalse(cancellation_requested(cancel_token))
        cancel_token.set()
        self.assertTrue(cancellation_requested(cancel_token))

    def test_security_path_traversal_and_input_sanitization(self) -> None:
        """Verify path traversal sanitization, XML escaping, MTP filename confinement, and BPM bounds."""
        self.assertEqual(sanitize_path_component(".."), "TP7_Recording")
        self.assertEqual(sanitize_path_component("../../evil\x00name"), "evil_name")
        self.assertEqual(sanitize_xml_text("Bad\x00 & 'Track' <1>\x07"), "Bad &amp; &apos;Track&apos; &lt;1&gt;")

        # Project creation with path-traversal --name must remain inside output_dir
        wav_path = generate_demo_tp7_wav(
            self.tmp_dir / "sec_demo.wav",
            duration_seconds=0.5,
            active_pairs=(1,),
        )
        safe_out = (self.tmp_dir / "confined_out").resolve()
        res = create_projects_from_wav(
            ProjectConfig(
                source_wav=wav_path,
                output_dir=safe_out,
                project_name="../../escape_attempt",
                daw="both",
            )
        )
        assert res.ableton_als_path is not None and res.logic_bundle_path is not None
        self.assertTrue(res.ableton_als_path.resolve().is_relative_to(safe_out))
        self.assertTrue(res.logic_bundle_path.resolve().is_relative_to(safe_out))

        # MTP download must confine untrusted filenames inside destination_dir
        mtp_dest = (self.tmp_dir / "mtp_dest").resolve()

        def fake_getfile(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            Path(cmd[2]).write_bytes(b"RIFF")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            mock.patch("stlipseven.mtp._load_libmtp", return_value=None),
            mock.patch("stlipseven.mtp.find_mtp_binary", return_value="/usr/local/bin/mtp-getfile"),
            mock.patch("stlipseven.mtp.subprocess.run", side_effect=fake_getfile),
        ):
            dl_path, _ = download_tp7_wav(
                mtp_dest,
                device_file=TP7DeviceFile(file_id=7, filename="..\\..\\evil.wav", size_bytes=4),
            )
        self.assertEqual(dl_path.parent, mtp_dest)
        self.assertEqual(dl_path.name, "evil.wav")
        self.assertEqual(dl_path.read_bytes(), b"RIFF")
        mode_reference = mtp_dest / "mode-reference"
        mode_reference.write_bytes(b"")
        self.assertEqual(dl_path.stat().st_mode & 0o777, mode_reference.stat().st_mode & 0o777)
        self.assertEqual(list(mtp_dest.glob(".*.partial")), [])

        # MTP download timeout must raise TP7MtpError cleanly
        with (
            mock.patch("stlipseven.mtp._load_libmtp", return_value=None),
            mock.patch("stlipseven.mtp.find_mtp_binary", return_value="/usr/local/bin/mtp-getfile"),
            mock.patch(
                "stlipseven.mtp.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd=["mtp-getfile"], timeout=600),
            ),
        ):
            with self.assertRaises(TP7MtpError):
                download_tp7_wav(
                    mtp_dest,
                    device_file=TP7DeviceFile(file_id=8, filename="timeout.wav", size_bytes=4),
                )

        # Control characters in track names must be stripped in Ableton .als and Logic .tl
        ctrl_out = self.tmp_dir / "ctrl_out"
        ctrl_res = create_projects_from_wav(
            ProjectConfig(
                source_wav=wav_path,
                output_dir=ctrl_out,
                daw="both",
                track_names={1: "Synth\x00\x07Lead"},
            )
        )
        assert ctrl_res.ableton_als_path is not None and ctrl_res.logic_opentl_path is not None
        with gzip.open(ctrl_res.ableton_als_path, "rb") as fp:
            als_root = ET.fromstring(fp.read())
        eff_names = [el.attrib.get("Value") for el in als_root.findall(".//AudioTrack/Name/EffectiveName")]
        self.assertIn("SynthLead", eff_names)
        self.assertIn('TrackName="SynthLead"', ctrl_res.logic_opentl_path.read_text(encoding="utf-8"))

        # .tp7/ manifest.json path traversal is blocked for flac_filename and sanitized for source_filename
        from stlipseven.backup import BackupError

        trav_bkp = self.tmp_dir / "bkp_parent" / "trav.tp7"
        trav_bkp.mkdir(parents=True)
        outside_stem = self.tmp_dir / "secret.flac"
        outside_stem.write_bytes(b"fLaC")
        bad_manifest = {
            "format_version": 1,
            "backup_format": "flac",
            "source_filename": "../../evil_out.wav",
            "sample_rate": 48000,
            "bit_depth": 24,
            "sample_format": "pcm",
            "num_channels": 2,
            "num_frames": 480,
            "stereo_pairs": [
                {
                    "pair_index": 1,
                    "left_channel": 1,
                    "right_channel": 2,
                    "name": "Track 1",
                    "has_audio": True,
                    "is_digital_zero": False,
                    "flac_filename": "../../secret.flac",
                }
            ],
        }
        (trav_bkp / "manifest.json").write_text(json.dumps(bad_manifest), encoding="utf-8")
        with self.assertRaises(BackupError):
            restore_backup(trav_bkp)

        bad_manifest["stereo_pairs"][0]["flac_filename"] = None  # type: ignore[index]
        bad_manifest["stereo_pairs"][0]["has_audio"] = False  # type: ignore[index]
        (trav_bkp / "manifest.json").write_text(json.dumps(bad_manifest), encoding="utf-8")
        safe_restored = restore_backup(trav_bkp)
        self.assertEqual(safe_restored.restored_wav_path.parent, trav_bkp.parent.resolve())
        self.assertEqual(safe_restored.restored_wav_path.name, "evil_out.wav")

        # list_tp7_wav_files must retry once if macOS ptpcamerad was holding the USB lock
        from stlipseven.models import TP7UsbDevice
        mtp_list_calls = 0

        def fake_mtp_list_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            nonlocal mtp_list_calls
            if cmd[0].endswith("mtp-folders"):
                return subprocess.CompletedProcess(cmd, 0, "10\trecordings\n", "")
            mtp_list_calls += 1
            if mtp_list_calls == 1:
                return subprocess.CompletedProcess(cmd, 1, "", "Unable to open raw device 0\n")
            return subprocess.CompletedProcess(
                cmd,
                0,
                "File ID: 42\n   Filename: take.wav\n   File size 163615180 (0x0000000009C091CC) bytes\n   Parent ID: 10\n",
                "",
            )

        with (
            mock.patch("stlipseven.mtp._load_libmtp", return_value=None),
            mock.patch("stlipseven.mtp.find_mtp_binary", side_effect=lambda n: f"/opt/homebrew/bin/{n}"),
            mock.patch(
                "stlipseven.mtp.detect_te_usb_devices",
                return_value=[TP7UsbDevice(0x2367, 0x0019, "TP-7 MTP Device")],
            ),
            mock.patch("stlipseven.mtp._release_macos_ptpcamerad", return_value=True) as rel_mock,
            mock.patch("stlipseven.mtp.subprocess.run", side_effect=fake_mtp_list_run),
        ):
            files = list_tp7_wav_files()
        self.assertEqual(rel_mock.call_count, 1)
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].file_id, 42)
        self.assertEqual(files[0].size_bytes, 163615180)

        # Single-session libmtp.dylib download lists and fetches in one open device session
        fake_lib = mock.MagicMock()
        fake_lib.LIBMTP_Get_First_Device.return_value = 12345

        def fake_get_to_file(_dev: object, _fid: object, dest_bytes: bytes, _cb: object, _data: object) -> int:
            Path(dest_bytes.decode("utf-8")).write_bytes(b"RIFF")
            return 0

        fake_lib.LIBMTP_Get_File_To_File.side_effect = fake_get_to_file
        single_session_file = TP7DeviceFile(file_id=99, filename="2026-01-29_232837_solo.wav", size_bytes=4)
        with (
            mock.patch("stlipseven.mtp._load_libmtp", return_value=fake_lib),
            mock.patch("stlipseven.mtp.detect_te_usb_devices", return_value=[]),
            mock.patch("stlipseven.mtp._list_wav_files_via_lib", return_value=[single_session_file]) as list_lib_mock,
        ):
            ss_path, ss_file = download_tp7_wav(mtp_dest, selector="latest")
        self.assertEqual(ss_file.file_id, 99)
        self.assertEqual(ss_path.name, "2026-01-29_232837_solo.wav")
        self.assertEqual(fake_lib.LIBMTP_Get_First_Device.call_count, 1)
        self.assertEqual(list_lib_mock.call_count, 1)
        self.assertEqual(fake_lib.LIBMTP_Release_Device.call_count, 1)

        # TE CoreMIDI SysEx packing, framing, response parsing, and auto-switch trigger
        from stlipseven.mtp import (
            _build_te_sysex_request,
            _ensure_tp7_mtp_mode,
            _pack_te_7bit,
            _parse_midi_identity_response,
            _parse_te_sysex_response,
            _unpack_te_7bit,
        )

        raw_payload = bytes([0x01, 0x03, 0x80, 0xFF, ord("m"), ord("t"), ord("p")])
        self.assertEqual(_unpack_te_7bit(_pack_te_7bit(raw_payload)), raw_payload)
        self.assertEqual(
            _build_te_sysex_request(0x19, 5, 0x04, b"\x01\x03"),
            bytes([0xF0, 0x00, 0x20, 0x76, 0x19, 0x40, 0x60, 0x05, 0x04, 0x00, 0x01, 0x03, 0xF7]),
        )
        self.assertEqual(
            _parse_midi_identity_response(
                bytes([0xF0, 0x7E, 0x19, 0x06, 0x02, 0x00, 0x20, 0x76, 0x19, 0x00, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0xF7])
            ),
            0x19,
        )
        greet_resp = bytes(
            [0xF0, 0x00, 0x20, 0x76, 0x19, 0x40, 0x20, 0x01, 0x01, 0x00, 0x00]
            + list(b"mode:no\x00rmal;pr\x00oduct:T\x00P-7;")
            + [0xF7]
        )
        parsed_greet = _parse_te_sysex_response(greet_resp)
        self.assertIsNotNone(parsed_greet)
        self.assertEqual(parsed_greet[:3], (1, 0x01, 0x00))
        self.assertEqual(parsed_greet[3], b"mode:normal;product:TP-7;")

        import contextlib
        import io
        from contextlib import redirect_stdout

        with (
            mock.patch(
                "stlipseven.mtp.detect_te_usb_devices",
                return_value=[TP7UsbDevice(0x2367, 0x8019, "TP-7")],
            ),
            mock.patch("stlipseven.mtp.has_tp7_midi_endpoint", return_value=True),
            mock.patch("stlipseven.mtp.switch_tp7_to_mtp_via_midi", return_value=True) as sw_mock,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertTrue(_ensure_tp7_mtp_mode())
        self.assertEqual(sw_mock.call_count, 1)

        from stlipseven.mtp import _raise_no_mtp_device_error

        with (
            mock.patch(
                "stlipseven.mtp.detect_te_usb_devices",
                return_value=[TP7UsbDevice(0x2367, 0x8019, "TP-7")],
            ),
            mock.patch("stlipseven.mtp.has_tp7_midi_endpoint", return_value=False),
            mock.patch("stlipseven.mtp.sys.platform", "darwin"),
        ):
            self.assertFalse(_ensure_tp7_mtp_mode())
            with self.assertRaises(TP7MtpError) as ctx:
                _raise_no_mtp_device_error()
            self.assertIn("powered off or in standby", str(ctx.exception))

        # tp7 list CLI prints Date & Time parsed from TP-7 filenames and supports --sort/--desc
        sample_files = [
            TP7DeviceFile(file_id=2, filename="2026-01-29_232837_solo_sto0beat.wav", size_bytes=163615180),
            TP7DeviceFile(file_id=3, filename="untitled.wav", size_bytes=1048576),
            TP7DeviceFile(file_id=1, filename="2026-02-01_100000_jam.wav", size_bytes=52428800),
        ]
        from stlipseven.mtp import TP7StorageInfo

        buf = io.StringIO()
        with (
            mock.patch("stlipseven.cli.list_tp7_wav_files", return_value=list(sample_files)),
            mock.patch(
                "stlipseven.cli.get_last_tp7_storage_info",
                return_value=TP7StorageInfo(total_bytes=120244404224, free_bytes=77239255040),
            ),
            redirect_stdout(buf),
        ):
            self.assertEqual(cli_main(["tp7", "list"]), 0)
        out_str = buf.getvalue()
        self.assertIn("Date & Time", out_str)
        self.assertIn("2026-01-29 23:28:37", out_str)
        self.assertIn("-- 2026-01", out_str)
        self.assertIn("-- Undated", out_str)
        self.assertIn("-- 2026-02", out_str)
        self.assertLess(out_str.index("-- 2026-01"), out_str.index("-- Undated"))
        self.assertLess(out_str.index("-- Undated"), out_str.index("-- 2026-02"))
        self.assertIn("156.04", out_str)
        self.assertIn("total 207.04 MB | 71.93 GB / 111.99 GB free (64.2%)", out_str)

        # Remote WAV header parser, PCM peak analyzer, and `tp7 inspect --peak` CLI
        import struct

        from stlipseven.mtp import (
            TP7WavHeaderInfo,
            _analyze_raw_pcm_peak,
            _parse_cue_positions_from_bytes,
            _parse_wav_header_bytes,
        )

        sr = 48000
        ch = 4
        bps = 24
        ba = ch * (bps // 8)
        br = sr * ba
        fmt_payload = struct.pack("<HHIIHH", 1, ch, sr, br, ba, bps)
        acid_payload = struct.pack("<IHHfIHhf", 0, 48, 0, 0.0, 16, 4, 4, 124.5)
        fake_data_sz = br * 125  # 125 seconds
        synth_hdr = (
            b"RIFF"
            + struct.pack("<I", 0xFFFFFFFF)
            + b"WAVE"
            + b"fmt "
            + struct.pack("<I", len(fmt_payload))
            + fmt_payload
            + b"acid"
            + struct.pack("<I", len(acid_payload))
            + acid_payload
            + b"data"
            + struct.pack("<I", fake_data_sz)
        )
        parsed_hdr = _parse_wav_header_bytes(synth_hdr, total_file_size=len(synth_hdr) + fake_data_sz)
        self.assertIsNotNone(parsed_hdr)
        self.assertEqual(parsed_hdr.channels, 4)
        self.assertEqual(parsed_hdr.sample_rate, 48000)
        self.assertEqual(parsed_hdr.bit_depth, 24)
        self.assertAlmostEqual(parsed_hdr.duration_seconds, 125.0, places=2)
        self.assertAlmostEqual(parsed_hdr.bpm or 0.0, 124.5, places=2)

        cue_blob = b"cue " + struct.pack("<II", 4 + 24, 1) + struct.pack("<II4sIII", 1, 0, b"data", 0, 0, 48000)
        cues = _parse_cue_positions_from_bytes(cue_blob, 48000)
        self.assertEqual(len(cues), 1)
        self.assertEqual(cues[0]["seconds"], 1.0)

        # 2ch 16-bit PCM peak: ch0 active (~-6 dBFS), ch1 silent
        peak_frames = 200
        pcm16 = bytearray()
        for i in range(peak_frames):
            s0 = int(16384 * math.sin(2.0 * math.pi * 440.0 * i / 48000.0))
            pcm16.extend(struct.pack("<hhhh", s0, s0, 0, 0))
        peak_pairs = _analyze_raw_pcm_peak(bytes(pcm16), channels=4, bit_depth=16, sample_format="pcm")
        self.assertTrue(peak_pairs[0]["has_audio"])
        self.assertFalse(peak_pairs[1]["has_audio"])

        ibuf = io.StringIO()
        mock_inspect_payload = {
            "file": sample_files[0].to_dict(),
            "header": TP7WavHeaderInfo(
                channels=12,
                sample_rate=48000,
                bit_depth=24,
                sample_format="pcm",
                duration_seconds=568.1,
                bpm=120.0,
                root_note=48,
                meter_num=4,
                meter_den=4,
                data_offset=76,
                data_size=163615104,
            ).to_dict(),
            "cue_markers": [],
            "peak": {
                "offset_seconds": 283.5,
                "sampled_seconds": 1.0,
                "threshold_db": -70.0,
                "pairs": peak_pairs,
            },
        }
        with (
            mock.patch("stlipseven.cli.inspect_tp7_wav_remote", return_value=mock_inspect_payload) as insp_mock,
            redirect_stdout(ibuf),
        ):
            self.assertEqual(cli_main(["tp7", "inspect", "2", "--peak"]), 0)
        insp_mock.assert_called_once()
        self.assertIn("12 ch, 48000 Hz, 24-bit PCM", ibuf.getvalue())
        self.assertIn("ACTIVE", ibuf.getvalue())

        for sort_key, desc, expected_ids in (
            ("id", False, [1, 2, 3]),
            ("size", True, [2, 1, 3]),
            ("date", True, [1, 2, 3]),
            ("path", False, [2, 1, 3]),
        ):
            jbuf = io.StringIO()
            argv = ["tp7", "list", "--sort", sort_key, "--json"]
            if desc:
                argv.append("--desc")
            with (
                mock.patch("stlipseven.cli.list_tp7_wav_files", return_value=list(sample_files)),
                redirect_stdout(jbuf),
            ):
                self.assertEqual(cli_main(argv), 0)
            got_ids = [item["file_id"] for item in json.loads(jbuf.getvalue())]
            self.assertEqual(got_ids, expected_ids)

        # Transfer progress bar on `tp7 pull` and `convert --from-tp7`
        pulled_wav = self.tmp_dir / "pulled" / "2026-01-29_232837_solo_sto0beat.wav"
        pulled_wav.parent.mkdir(parents=True, exist_ok=True)
        pulled_wav.write_bytes(wav_path.read_bytes())

        def _fake_pull(destination_dir, selector=None, device_file=None, on_progress=None):
            if on_progress is not None:
                on_progress(524288, 1048576)
                on_progress(1048576, 1048576)
            return pulled_wav, sample_files[0]

        pull_out, pull_err = io.StringIO(), io.StringIO()
        with (
            mock.patch("stlipseven.cli.download_tp7_wav", side_effect=_fake_pull),
            redirect_stdout(pull_out),
            contextlib.redirect_stderr(pull_err),
        ):
            self.assertEqual(cli_main(["tp7", "pull", "2", "-o", str(pulled_wav.parent)]), 0)
        self.assertIn("Transferring [", pull_err.getvalue())
        self.assertIn("100.0%", pull_err.getvalue())
        self.assertIn("MB/s", pull_err.getvalue())
        self.assertIn("ETA ", pull_err.getvalue())
        self.assertIn("Downloaded '2026-01-29_232837_solo_sto0beat.wav'", pull_out.getvalue())

        from_tp7_out, from_tp7_err = io.StringIO(), io.StringIO()
        with (
            mock.patch("stlipseven.core.download_tp7_wav", side_effect=_fake_pull),
            redirect_stdout(from_tp7_out),
            contextlib.redirect_stderr(from_tp7_err),
        ):
            self.assertEqual(
                cli_main(["convert", "--from-tp7", "2", "--daw", "ableton", "-o", str(self.tmp_dir / "tp7_proj")]),
                0,
            )
        self.assertIn("Transferring [", from_tp7_err.getvalue())
        self.assertIn("100.0%", from_tp7_err.getvalue())

        # Ctrl-C / KeyboardInterrupt exits cleanly with 130 and cleans up partial downloads
        cancel_err = io.StringIO()
        with (
            mock.patch("stlipseven.cli.download_tp7_wav", side_effect=KeyboardInterrupt),
            contextlib.redirect_stderr(cancel_err),
        ):
            self.assertEqual(cli_main(["tp7", "pull", "2", "-o", str(pulled_wav.parent)]), 130)
        self.assertIn("Cancelled.", cancel_err.getvalue())

        partial_file = self.tmp_dir / "partial_dl" / "2026-01-29_232837_solo_sto0beat.wav"

        def _fake_mtp_interrupt(cmd: list[str], **_kwargs: object) -> None:
            partial_file.parent.mkdir(parents=True, exist_ok=True)
            Path(cmd[2]).write_bytes(b"RIFFPARTIAL")
            raise KeyboardInterrupt

        with (
            mock.patch("stlipseven.mtp._load_libmtp", return_value=None),
            mock.patch("stlipseven.mtp.find_mtp_binary", return_value="/usr/local/bin/mtp-getfile"),
            mock.patch("stlipseven.mtp.subprocess.run", side_effect=_fake_mtp_interrupt),
        ):
            with self.assertRaises(KeyboardInterrupt):
                download_tp7_wav(partial_file.parent, device_file=sample_files[0])
        self.assertFalse(partial_file.exists())
        self.assertEqual(list(partial_file.parent.glob(".*.partial")), [])

        # Invalid CLI BPM values must exit with status 2
        self.assertEqual(cli_main(["extract", str(wav_path), "--bpm", "-10"]), 2)
        self.assertEqual(cli_main(["legacy", "daw", str(wav_path), "--bpm", "nan"]), 2)
        self.assertEqual(cli_main(["inspect", str(wav_path), "--threshold-db", "nan"]), 1)

    def test_float32_wav_analysis_logic_cleanup_and_cue_zero(self) -> None:
        """Verify 32-bit IEEE float tempo/key/offset analysis, Logic .stems cleanup, and cue@0s."""
        sr = 48000
        num_ch = 12
        dur_sec = 8.0
        n_frames = int(sr * dur_sec)
        bpm_true = 120.0
        beat_period = 60.0 / bpm_true
        offset_true = 0.25

        # Build 32-bit IEEE float WAV: Pair 1 has 120 BPM pulses after 0.25s, Pair 2 has C major chord
        frames = bytearray()
        chord_freqs = (261.6256, 329.6276, 391.9954)  # C4, E4, G4
        for f in range(n_frames):
            t = f / sr
            pulse = 0.0
            if t >= offset_true:
                phase = (t - offset_true) % beat_period
                if phase < 0.05:
                    pulse = 0.6 * math.exp(-phase * 60.0) * math.sin(2.0 * math.pi * 110.0 * phase)
            chord = 0.15 * sum(math.sin(2.0 * math.pi * freq * t) for freq in chord_freqs)
            row = [0.0] * num_ch
            row[0] = pulse
            row[1] = pulse
            row[2] = chord
            row[3] = chord
            frames.extend(struct.pack("<12f", *row))

        data_bytes = bytes(frames)
        fmt_chunk = struct.pack("<HHIIHH", 3, num_ch, sr, sr * num_ch * 4, num_ch * 4, 32)
        cue_chunk = struct.pack("<I", 1) + struct.pack("<II4sIII", 1, 0, b"data", 0, 0, 0)
        riff_body = (
            b"WAVE"
            + b"fmt " + struct.pack("<I", len(fmt_chunk)) + fmt_chunk
            + b"cue " + struct.pack("<I", len(cue_chunk)) + cue_chunk
            + b"data" + struct.pack("<I", len(data_bytes)) + data_bytes
        )
        wav_path = self.tmp_dir / "float32_test.wav"
        wav_path.write_bytes(b"RIFF" + struct.pack("<I", len(riff_body)) + riff_body)

        analysis = analyze_wav_file(wav_path)
        self.assertEqual(analysis.sample_format, "float")
        self.assertIsNotNone(analysis.detected_bpm)
        assert analysis.detected_bpm is not None
        self.assertAlmostEqual(analysis.detected_bpm, bpm_true, delta=2.0)
        self.assertAlmostEqual(analysis.beat_offset_seconds, offset_true, delta=0.02)
        self.assertEqual(analysis.detected_root, "C")
        self.assertEqual(analysis.detected_scale, "major")

        # Logic-only mode must not leave a .stems directory behind and FCPXML must honor align_grid
        logic_out = self.tmp_dir / "logic_only_out"
        lg_res = create_projects_from_wav(
            ProjectConfig(source_wav=wav_path, output_dir=logic_out, daw="logic", align_grid=True)
        )
        assert lg_res.logic_project_dir is not None and lg_res.logic_fcpxml_path is not None
        self.assertFalse((lg_res.logic_project_dir / ".stems").exists())
        fcpxml_root = ET.fromstring(lg_res.logic_fcpxml_path.read_text(encoding="utf-8"))
        audio_lanes = fcpxml_root.findall(".//audio")
        self.assertTrue(audio_lanes)
        for lane in audio_lanes:
            self.assertNotEqual(lane.attrib.get("start"), "0s")

        # RF64 header must be emitted when stereo stem data exceeds 4 GiB
        import io
        buf = io.BytesIO()
        _write_stereo_wav_header(buf, sample_rate=48000, bit_depth=24, sample_format="pcm", num_frames=800_000_000)
        hdr_bytes = buf.getvalue()
        self.assertEqual(hdr_bytes[:4], b"RF64")
        self.assertEqual(hdr_bytes[12:16], b"ds64")

        # Ableton cue marker at 0.0s must write Value="0" (not empty string)
        ab_out = self.tmp_dir / "ableton_cue_out"
        ab_res = create_projects_from_wav(
            ProjectConfig(source_wav=wav_path, output_dir=ab_out, daw="ableton")
        )
        assert ab_res.ableton_als_path is not None
        with gzip.open(ab_res.ableton_als_path, "rb") as fp:
            root = ET.fromstring(fp.read())
        loc_times = [el.attrib.get("Value") for el in root.findall(".//Locators/Locators/Locator/Time")]
        self.assertIn("0", loc_times)

    def test_shell_completions_bash_zsh_fish(self) -> None:
        """Verify `completions` subcommand generates valid scripts for bash, zsh, and fish."""
        import contextlib
        import io
        import shutil
        import subprocess

        from stlipseven.cli import main as cli_main

        outputs: dict[str, str] = {}
        for shell in ("bash", "zsh", "fish"):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["completions", shell])
            self.assertEqual(rc, 0)
            script = buf.getvalue()
            outputs[shell] = script
            for subcmd in ("convert", "inspect", "tp7", "demo-wav", "completions"):
                self.assertIn(subcmd, script)
            prefix = "-l " if shell == "fish" else "--"
            for flag in ("align-grid", "details", "peak"):
                self.assertIn(f"{prefix}{flag}", script)

        self.assertIn("complete -F _stlipseven_completions stlipseven", outputs["bash"])
        self.assertIn("#compdef stlipseven", outputs["zsh"])
        self.assertIn("complete -c stlipseven", outputs["fish"])

        for shell in ("bash", "zsh"):
            shell_bin = shutil.which(shell)
            if shell_bin:
                proc = subprocess.run(
                    [shell_bin, "-n"],
                    input=outputs[shell],
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(proc.returncode, 0, f"{shell} -n failed: {proc.stderr}")

    def test_extended_recursive_help_command(self) -> None:
        """Verify `help` subcommand prints help for root and all subcommands recursively."""
        import contextlib
        import io

        from stlipseven.cli import main as cli_main

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["help"])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        for cmd in (
            "COMMAND: stlipseven convert",
            "COMMAND: stlipseven inspect",
            "COMMAND: stlipseven tp7",
            "COMMAND: stlipseven demo-wav",
            "COMMAND: stlipseven completions",
            "COMMAND: stlipseven help",
        ):
            self.assertIn(cmd, out)
        self.assertIn("--align-grid", out)
        self.assertIn("--details", out)

        buf_topic = io.StringIO()
        with contextlib.redirect_stdout(buf_topic):
            rc_topic = cli_main(["help", "tp7"])
        self.assertEqual(rc_topic, 0)
        self.assertIn("usage: stlipseven tp7", buf_topic.getvalue())

        # `help repack` states the v1 session-archive support boundary (issue #11).
        buf_repack = io.StringIO()
        with contextlib.redirect_stdout(buf_repack):
            rc_repack = cli_main(["help", "repack"])
        self.assertEqual(rc_repack, 0)
        repack_out = buf_repack.getvalue()
        self.assertIn("usage: stlipseven repack", repack_out)
        self.assertIn("not repackable in v1", repack_out)
        self.assertIn("stlipseven inspect", repack_out)

        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            rc_bad = cli_main(["help", "nonexistent"])
        self.assertEqual(rc_bad, 2)

    def test_examples_command(self) -> None:
        """Verify `examples` subcommand prints curated recipes and supports topic filtering."""
        import contextlib
        import io

        from stlipseven.cli import main as cli_main

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["examples"])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        for heading in ("Stem Extraction for roughcut (extract):", "TP-7 USB / MTP Workflow (tp7):", "Shell Completions & Extended Help (completions):", "Legacy DAW Project Export (Ableton Live & Logic Pro) (legacy):"):
            self.assertIn(heading, out)

        buf_tp7 = io.StringIO()
        with contextlib.redirect_stdout(buf_tp7):
            rc_tp7 = cli_main(["examples", "tp7"])
        self.assertEqual(rc_tp7, 0)
        tp7_out = buf_tp7.getvalue()
        self.assertIn("stlipseven tp7 inspect latest --peak", tp7_out)
        self.assertNotIn("Stem Extraction for roughcut (extract):", tp7_out)

        # The session topic reflects the final command and flags (issue #11).
        buf_session = io.StringIO()
        with contextlib.redirect_stdout(buf_session):
            rc_session = cli_main(["examples", "session"])
        self.assertEqual(rc_session, 0)
        session_out = buf_session.getvalue()
        for recipe in (
            "stlipseven session create ./recordings",
            "stlipseven session create ./recordings -o ./backups",
            "stlipseven session create ./recordings --yes",
            "stlipseven session create ./recordings --edit",
            "--plan-out ./backups/plan.json",
            "--threshold-db -60 --tempo-track 2",
            "stlipseven inspect backups/260924_0038.mka",
            "stlipseven restore ./backups/260924_0038.mka",
            "stlipseven extract ./backups/260924_0038.mka -o ./stems",
        ):
            self.assertIn(recipe, session_out)
        self.assertNotIn("TP-7 USB / MTP Workflow (tp7):", session_out)

        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                cli_main(["examples", "unknown-topic"])
        self.assertEqual(cm.exception.code, 2)

    def test_create_projects_from_wav_on_progress_monotonic(self) -> None:
        """create_projects_from_wav emits monotonic [0.0..1.0] progress reaching 1.0 for all DAW targets."""
        wav_path = generate_demo_tp7_wav(
            self.tmp_dir / "progress_demo.wav",
            duration_seconds=1.0,
            sample_rate=48000,
            bit_depth=24,
            active_pairs=(1, 3),
        )
        for daw in ("both", "ableton", "logic"):
            stages: list[str] = []
            progress: list[float] = []
            cfg = ProjectConfig(
                source_wav=wav_path,
                output_dir=self.tmp_dir / f"progress_{daw}",
                daw=daw,
            )
            create_projects_from_wav(cfg, on_stage=stages.append, on_progress=progress.append)

            self.assertGreaterEqual(len(progress), 3)
            self.assertTrue(all(0.0 <= p <= 1.0 for p in progress))
            for prev, curr in zip(progress, progress[1:]):
                self.assertGreaterEqual(curr, prev)
            self.assertEqual(progress[-1], 1.0)
            self.assertTrue(any(0.0 < p <= 0.45 for p in progress))
            self.assertTrue(any(0.45 <= p <= 0.85 for p in progress))
            if daw == "both":
                self.assertIn(0.92, progress)
            self.assertTrue(any("Analyzing" in s for s in stages))
            self.assertTrue(any("Extracting" in s for s in stages))

    def test_ui_contract_roundtrips_and_validation(self) -> None:
        """All stlipseven.ui.contract dataclasses serialize to JSON and round-trip via from_dict."""
        from stlipseven.ui.contract import (
            UICommand,
            UIErrorEvent,
            UIProgressEvent,
            UIResultEvent,
            UIStageEvent,
            UIStateSnapshot,
        )

        cmd = UICommand(
            operation="convert_wav",
            params={"wav_path": "/tmp/jam.wav", "daw": "both", "threshold_db": -68.0},
            request_id="req-1",
        )
        self.assertEqual(UICommand.from_dict(json.loads(cmd.to_json())), cmd)

        stage_ev = UIStageEvent(
            operation="convert_wav",
            stage="extract",
            message="Extracting stems",
            request_id="req-2",
        )
        stage_dict = json.loads(stage_ev.to_json())
        self.assertEqual(stage_dict["event"], "stage")
        self.assertEqual(UIStageEvent.from_dict(stage_dict), stage_ev)

        prog_ev = UIProgressEvent(
            operation="tp7_pull",
            stage="download",
            fraction=0.5,
            overall_fraction=0.2,
            bytes_done=512,
            bytes_total=1024,
            request_id="req-3",
        )
        prog_dict = json.loads(prog_ev.to_json())
        self.assertEqual(prog_dict["event"], "progress")
        self.assertEqual(UIProgressEvent.from_dict(prog_dict), prog_ev)

        res_ev = UIResultEvent(
            operation="inspect_wav",
            data={"active_pair_count": 2, "resolved_bpm": 120.0},
            request_id="req-4",
        )
        res_dict = json.loads(res_ev.to_json())
        self.assertEqual(res_dict["event"], "result")
        self.assertEqual(UIResultEvent.from_dict(res_dict), res_ev)

        err_ev = UIErrorEvent(
            operation="convert_wav",
            code="FILE_NOT_FOUND",
            message="Missing WAV",
            request_id="req-5",
        )
        err_dict = json.loads(err_ev.to_json())
        self.assertEqual(err_dict["event"], "error")
        self.assertEqual(UIErrorEvent.from_dict(err_dict), err_ev)

        default_snap = UIStateSnapshot()
        self.assertTrue(default_snap.align_grid)
        self.assertEqual(UIStateSnapshot.from_dict(json.loads(default_snap.to_json())), default_snap)

        populated_snap = UIStateSnapshot(
            source_mode="tp7",
            theme_mode="black",
            layout_mode="compact",
            wav_path="/tmp/session.wav",
            threshold_db=-64.5,
            profile="opxy",
            tempo_track=3,
            track_names={1: "OP-XY", 3: "Drums"},
            bpm_override=126.0,
            key_override="C#m",
            daw="logic",
            align_grid=True,
            warp_clips=True,
            include_silent=True,
            open_after=False,
            output_dir="/tmp/out",
            project_name="Session",
            analysis={"sample_rate": 48000},
            last_result={"project_name": "Session"},
            tp7_status={"connected": True},
            tp7_files=[{"file_id": 10, "filename": "take.wav"}],
        )
        round_tripped_snap = UIStateSnapshot.from_dict(json.loads(populated_snap.to_json()))
        self.assertEqual(round_tripped_snap, populated_snap)
        self.assertEqual(round_tripped_snap.track_names, {1: "OP-XY", 3: "Drums"})

        # Legacy source_mode values migrate cleanly to 'library'
        migrated = UIStateSnapshot.from_dict({"source_mode": "backup"})
        self.assertEqual(migrated.source_mode, "library")
        migrated_local = UIStateSnapshot.from_dict({"source_mode": "local"})
        self.assertEqual(migrated_local.source_mode, "library")
        lib_snap = UIStateSnapshot(source_mode="library", library_dir="/tmp/lib", stems_output_dir="/tmp/stems")
        self.assertEqual(UIStateSnapshot.from_dict(json.loads(lib_snap.to_json())), lib_snap)

        with self.assertRaises(ValueError):
            UICommand.from_dict({"operation": "unknown_op"})
        with self.assertRaises(ValueError):
            UIStageEvent.from_dict({"event": "progress", "operation": "inspect_wav", "stage": "analyze", "message": "x"})
        with self.assertRaises(ValueError):
            UIProgressEvent.from_dict(
                {"operation": "inspect_wav", "stage": "analyze", "fraction": float("nan"), "overall_fraction": 0.5}
            )
        with self.assertRaises(ValueError):
            UIStateSnapshot.from_dict({"theme_mode": "neon"})

    def test_default_output_dir_is_home(self) -> None:
        """Verify Path.home() defaults, StlipSevenConfig persistence, precedence, and CLI `config` subcommand."""
        import contextlib
        import io

        from stlipseven.config import (
            StlipSevenConfig,
            get_config_path,
            load_config,
            reset_config,
            save_config,
        )
        from stlipseven.ui.contract import UIStateSnapshot
        from stlipseven.ui.controller import UIController

        home = Path.home()
        cfg_file = self.tmp_dir / "config.json"
        self.assertEqual(get_config_path(), cfg_file)

        # 1. StlipSevenConfig defaults, platform paths, corrupt recovery, save/load/reset
        default_cfg = StlipSevenConfig()
        self.assertEqual(default_cfg.output_dir, str(home))
        self.assertEqual(default_cfg.backup_output_dir, str(home))
        self.assertEqual(default_cfg.last_browse_dir, str(home))
        self.assertEqual(default_cfg.daw, "both")
        self.assertEqual(default_cfg.profile, "default")
        self.assertEqual(default_cfg.backup_format, default_backup_format())
        with mock.patch("stlipseven.backup.find_audio_binary", return_value=None):
            self.assertEqual(StlipSevenConfig().backup_format, "flac")
        self.assertEqual(StlipSevenConfig(backup_format="mka").backup_format, "mka")
        self.assertTrue(default_cfg.align_grid)

        with mock.patch.dict(os.environ, {"STLIPSEVEN_CONFIG": "", "XDG_CONFIG_HOME": "/tmp/xdg_cfg"}, clear=False):
            with mock.patch("sys.platform", "darwin"):
                self.assertEqual(
                    get_config_path(),
                    home / "Library" / "Application Support" / "StlipSeven" / "config.json",
                )
            with mock.patch("sys.platform", "linux"):
                self.assertEqual(get_config_path(), Path("/tmp/xdg_cfg/stlipseven/config.json"))

        cfg_file.write_text("{corrupt json!!!", encoding="utf-8")
        self.assertEqual(load_config(cfg_file), default_cfg)
        cfg_file.write_text('["not", "a", "dict"]', encoding="utf-8")
        self.assertEqual(load_config(cfg_file), default_cfg)
        cfg_file.write_text(
            json.dumps({"daw": "invalid_daw", "threshold_db": "bad", "output_dir": "   ", "unknown_key": 123}),
            encoding="utf-8",
        )
        sanitized = load_config(cfg_file)
        self.assertEqual(sanitized.daw, "both")
        self.assertEqual(sanitized.threshold_db, -70.0)
        self.assertEqual(sanitized.output_dir, str(home))
        reset_config(cfg_file)
        self.assertFalse(cfg_file.exists())

        # 2. UIStateSnapshot & UIController defaults to Path.home()
        snap = UIStateSnapshot()
        self.assertEqual(snap.output_dir, str(home))
        self.assertEqual(UIStateSnapshot.from_dict({}).output_dir, str(home))
        self.assertEqual(UIStateSnapshot.from_dict({"output_dir": ""}).output_dir, str(home))

        demo_wav = self.tmp_dir / "home_default_demo.wav"
        with contextlib.redirect_stdout(io.StringIO()):
            cli_main(["demo-wav", str(demo_wav), "--duration", "0.5", "--active-pairs", "1"])

        fake_home = self.tmp_dir / "fake_home"
        fake_home.mkdir()
        with mock.patch("pathlib.Path.home", return_value=fake_home):
            ctrl = UIController()
            conv_ev = ctrl.dispatch(
                {"operation": "convert_wav", "params": {"wav_path": str(demo_wav), "daw": "ableton"}}
            )
            self.assertEqual(conv_ev["event"], "result")
            self.assertTrue(
                Path(conv_ev["data"]["ableton_project_dir"]).is_relative_to(fake_home.resolve())
            )
            bkp_ev = ctrl.dispatch({"operation": "backup_wav", "params": {"wav_path": str(demo_wav)}})
            self.assertEqual(bkp_ev["event"], "result")
            self.assertTrue(Path(bkp_ev["data"]["backup_path"]).is_relative_to(fake_home.resolve()))

        # 3. CLI convert, backup, and tp7 backup default to Path.home() when -o and config.json are absent
        fake_cli_home = self.tmp_dir / "fake_cli_home"
        fake_cli_home.mkdir()
        with mock.patch("pathlib.Path.home", return_value=fake_cli_home):
            json_out = io.StringIO()
            with contextlib.redirect_stdout(json_out):
                rc = cli_main(["legacy", "daw", str(demo_wav), "--daw", "ableton", "--json"])
            self.assertEqual(rc, 0)
            data = json.loads(json_out.getvalue())
            self.assertTrue(Path(data["ableton_project_dir"]).is_relative_to(fake_cli_home.resolve()))

            # New config fields default to Path.home() and legacy source_mode migrates to 'library'
            from stlipseven.config import StlipSevenConfig
            fresh_cfg = StlipSevenConfig()
            self.assertEqual(fresh_cfg.library_dir, str(fake_cli_home))
            self.assertEqual(fresh_cfg.stems_output_dir, str(fake_cli_home))
            self.assertEqual(StlipSevenConfig.from_dict({"source_mode": "local"}).source_mode, "library")
            self.assertEqual(StlipSevenConfig.from_dict({"source_mode": "backup"}).source_mode, "library")

            json_out2 = io.StringIO()
            with contextlib.redirect_stdout(json_out2):
                rc2 = cli_main(["backup", str(demo_wav), "--json"])
            self.assertEqual(rc2, 0)
            data2 = json.loads(json_out2.getvalue())
            self.assertTrue(Path(data2["backup_path"]).is_relative_to(fake_cli_home.resolve()))

            captured_tp7_dest: list[Path] = []

            def _fake_tp7_bkp(*, destination_dir: str | Path, **_kw: object) -> list[object]:
                captured_tp7_dest.append(Path(destination_dir))
                return []

            with (
                mock.patch("stlipseven.cli.backup_tp7_recordings", side_effect=_fake_tp7_bkp),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                rc_tp7 = cli_main(["tp7", "backup", "--json"])
            self.assertEqual(rc_tp7, 0)
            self.assertEqual(captured_tp7_dest, [fake_cli_home.resolve()])

        # 4. Precedence: Built-in Defaults < config.json < Explicit CLI Flags (and --no-config)
        saved_conv_out = self.tmp_dir / "cfg_conv_out"
        saved_bkp_out = self.tmp_dir / "cfg_bkp_out"
        explicit_out = self.tmp_dir / "explicit_cli_out"
        save_config(
            StlipSevenConfig(
                output_dir=str(saved_conv_out),
                backup_output_dir=str(saved_bkp_out),
                daw="ableton",
                profile="opxy",
            ),
            cfg_file,
        )

        # Uses config.json output_dir, daw="ableton", profile="opxy" when flags omitted
        cfg_conv_buf = io.StringIO()
        with contextlib.redirect_stdout(cfg_conv_buf):
            self.assertEqual(cli_main(["convert", str(demo_wav), "--json"]), 0)
        cfg_conv_data = json.loads(cfg_conv_buf.getvalue())
        self.assertTrue(Path(cfg_conv_data["ableton_project_dir"]).is_relative_to(saved_conv_out.resolve()))
        self.assertIsNone(cfg_conv_data["logic_project_dir"])
        self.assertIn("OP-XY", cfg_conv_data["analysis"]["stereo_pairs"][0]["name"])

        # Explicit CLI flags override config.json
        exp_conv_buf = io.StringIO()
        with contextlib.redirect_stdout(exp_conv_buf):
            self.assertEqual(
                cli_main(["convert", str(demo_wav), "-o", str(explicit_out), "-d", "logic", "--profile", "default", "--json"]),
                0,
            )
        exp_conv_data = json.loads(exp_conv_buf.getvalue())
        self.assertIsNone(exp_conv_data["ableton_project_dir"])
        self.assertTrue(Path(exp_conv_data["logic_project_dir"]).is_relative_to(explicit_out.resolve()))
        self.assertNotIn("OP-XY", exp_conv_data["analysis"]["stereo_pairs"][0]["name"])

        # --no-config ignores config.json and reverts to Path.home()
        with mock.patch("pathlib.Path.home", return_value=fake_cli_home):
            nocfg_buf = io.StringIO()
            with contextlib.redirect_stdout(nocfg_buf):
                self.assertEqual(cli_main(["backup", str(demo_wav), "--no-config", "--force", "--json"]), 0)
            nocfg_data = json.loads(nocfg_buf.getvalue())
            self.assertTrue(Path(nocfg_data["backup_path"]).is_relative_to(fake_cli_home.resolve()))

        # Backup without -o uses config.json backup_output_dir
        cfg_bkp_buf = io.StringIO()
        with contextlib.redirect_stdout(cfg_bkp_buf):
            self.assertEqual(cli_main(["backup", str(demo_wav), "--json"]), 0)
        cfg_bkp_data = json.loads(cfg_bkp_buf.getvalue())
        self.assertTrue(Path(cfg_bkp_data["backup_path"]).is_relative_to(saved_bkp_out.resolve()))

        # 5. `stlipseven config path|show|reset`
        path_buf = io.StringIO()
        with contextlib.redirect_stdout(path_buf):
            self.assertEqual(cli_main(["config", "path"]), 0)
        self.assertEqual(Path(path_buf.getvalue().strip()), cfg_file)

        show_buf = io.StringIO()
        with contextlib.redirect_stdout(show_buf):
            self.assertEqual(cli_main(["config", "show"]), 0)
        shown = json.loads(show_buf.getvalue())
        self.assertEqual(shown["output_dir"], str(saved_conv_out))
        self.assertEqual(shown["daw"], "ableton")

        reset_buf = io.StringIO()
        with contextlib.redirect_stdout(reset_buf):
            self.assertEqual(cli_main(["config", "reset", "--json"]), 0)
        reset_payload = json.loads(reset_buf.getvalue())
        self.assertTrue(reset_payload["reset"])
        self.assertFalse(cfg_file.exists())

    def test_ui_controller_inspect_reapply_convert_errors_and_tp7_status(self) -> None:
        """UIController handles inspect_wav, zero-I/O reapply_analysis, convert_wav, error codes, and passive tp7_status."""
        from stlipseven.models import TP7UsbDevice
        from stlipseven.ui.controller import UIController

        wav_path = generate_demo_tp7_wav(
            self.tmp_dir / "ctrl_demo.wav",
            duration_seconds=1.5,
            sample_rate=48000,
            bit_depth=24,
            active_pairs=(1, 3),
            noise_floor_pairs=(2,),
        )
        ctrl = UIController()

        # 1. inspect_wav returns WavAnalysis dict + emits stage/progress/result events
        inspect_events: list[dict[str, object]] = []
        insp_res = ctrl.dispatch(
            {
                "operation": "inspect_wav",
                "params": {"wav_path": str(wav_path), "threshold_db": -70.0},
                "request_id": "insp-1",
            },
            on_event=inspect_events.append,
        )
        self.assertEqual(insp_res["event"], "result")
        self.assertEqual(insp_res["request_id"], "insp-1")
        insp_data = insp_res["data"]
        self.assertEqual(insp_data["sample_rate"], 48000)
        self.assertEqual(insp_data["num_channels"], 12)
        self.assertEqual(insp_data["active_pair_count"], 2)
        self.assertEqual(insp_data["total_pair_count"], 6)
        self.assertIn("resolved_bpm", insp_data)
        self.assertIn("resolved_key", insp_data)
        self.assertEqual([e["event"] for e in inspect_events].count("result"), 1)
        self.assertIn("stage", [e["event"] for e in inspect_events])
        self.assertIn("progress", [e["event"] for e in inspect_events])
        self.assertEqual(inspect_events[-1]["event"], "result")

        # 2. Zero-disk-I/O reapply_analysis (threshold, opxy profile, custom track_names, bpm/key overrides)
        assert ctrl.cached_analysis is not None
        unchanged_tempo_track = ctrl.cached_analysis.tempo_pair_index
        with (
            mock.patch("stlipseven.ui.controller.analyze_tp7_wav") as mock_ctrl_analyze,
            mock.patch("stlipseven.core.analyze_tp7_wav") as mock_core_analyze,
        ):
            reapplied = ctrl.reapply_analysis(
                threshold_db=-95.0,
                profile="opxy",
                track_names={3: "TX-6 Drums"},
                bpm=132.0,
                key="C#m",
                tempo_track=unchanged_tempo_track,
            )
            mock_ctrl_analyze.assert_not_called()
            mock_core_analyze.assert_not_called()

        self.assertEqual(reapplied["active_pair_count"], 3)
        self.assertEqual(reapplied["stereo_pairs"][0]["name"], "OP-XY Submix (Drums/Bass/Keys)")
        self.assertEqual(reapplied["stereo_pairs"][2]["name"], "TX-6 Drums")
        self.assertEqual(reapplied["resolved_bpm"], 132.0)
        self.assertEqual(reapplied["resolved_key"], "C# minor")

        with (
            mock.patch("stlipseven.ui.controller.analyze_tp7_wav") as mock_ctrl_analyze,
            mock.patch("stlipseven.core.analyze_tp7_wav") as mock_core_analyze,
        ):
            reapplied_cmd = ctrl.dispatch(
                {
                    "operation": "reapply_analysis",
                    "params": {
                        "threshold_db": -5.0,
                        "profile": "opxy",
                        "track_names": {1: "Custom OP-XY", 3: "Drums"},
                    },
                    "request_id": "re-1",
                }
            )
            mock_ctrl_analyze.assert_not_called()
            mock_core_analyze.assert_not_called()

        self.assertEqual(reapplied_cmd["event"], "result")
        self.assertEqual(reapplied_cmd["data"]["active_pair_count"], 0)
        self.assertEqual(reapplied_cmd["data"]["stereo_pairs"][0]["name"], "Custom OP-XY")

        # 3. convert_wav stage/progress events and result schema
        conv_events: list[dict[str, object]] = []
        conv_res = ctrl.dispatch(
            {
                "operation": "convert_wav",
                "params": {
                    "wav_path": str(wav_path),
                    "output_dir": str(self.tmp_dir / "ctrl_out"),
                    "daw": "both",
                    "threshold_db": -70.0,
                    "bpm": 124.0,
                    "key": "Am",
                },
                "request_id": "conv-1",
            },
            on_event=conv_events.append,
        )
        self.assertEqual(conv_res["event"], "result")
        conv_data = conv_res["data"]
        self.assertEqual(conv_data["project_name"], "ctrl_demo")
        self.assertEqual(conv_data["resolved_bpm"], 124.0)
        self.assertEqual(conv_data["resolved_key"], "A minor")
        self.assertEqual(len(conv_data["extracted_stems"]), 2)
        self.assertTrue(Path(conv_data["ableton_als_path"]).is_file())
        self.assertTrue(Path(conv_data["logic_bundle_path"]).is_dir())

        stage_keys = [e["stage"] for e in conv_events if e["event"] == "stage"]
        for expected_stage in ("analyze", "extract", "ableton", "logic", "done"):
            self.assertIn(expected_stage, stage_keys)
        overall_fracs = [float(e["overall_fraction"]) for e in conv_events if e["event"] == "progress"]  # type: ignore[arg-type]
        self.assertTrue(overall_fracs)
        for prev, curr in zip(overall_fracs, overall_fracs[1:]):
            self.assertGreaterEqual(curr, prev)
        self.assertEqual(overall_fracs[-1], 1.0)

        # 4. Error event codes: NO_ACTIVE_AUDIO_TRACKS, FILE_NOT_FOUND, INVALID_ARGUMENT, MTP_ERROR
        silent_wav = generate_demo_tp7_wav(
            self.tmp_dir / "ctrl_silent.wav",
            duration_seconds=0.5,
            active_pairs=(),
            noise_floor_pairs=(1,),
        )
        err_no_audio = ctrl.dispatch(
            {
                "operation": "convert_wav",
                "params": {
                    "wav_path": str(silent_wav),
                    "output_dir": str(self.tmp_dir / "ctrl_silent_out"),
                    "threshold_db": -70.0,
                },
            }
        )
        self.assertEqual(err_no_audio["event"], "error")
        self.assertEqual(err_no_audio["code"], "NO_ACTIVE_AUDIO_TRACKS")

        err_missing = ctrl.dispatch(
            {
                "operation": "inspect_wav",
                "params": {"wav_path": str(self.tmp_dir / "does_not_exist.wav")},
            }
        )
        self.assertEqual(err_missing["event"], "error")
        self.assertEqual(err_missing["code"], "FILE_NOT_FOUND")

        fresh_ctrl = UIController()
        for bad_cmd in (
            {"operation": "nonexistent_op"},
            {"operation": "inspect_wav", "params": {}},
            {"operation": "reapply_analysis", "params": {}},
            {"operation": "convert_wav", "params": {"wav_path": str(wav_path), "bpm": -10}},
            {"operation": "convert_wav", "params": {"wav_path": str(wav_path), "daw": "cubase"}},
        ):
            err_bad = fresh_ctrl.dispatch(bad_cmd)
            self.assertEqual(err_bad["event"], "error")
            self.assertEqual(err_bad["code"], "INVALID_ARGUMENT")

        with mock.patch("stlipseven.ui.controller.list_tp7_wav_files", side_effect=TP7MtpError("USB locked")):
            err_mtp = ctrl.dispatch({"operation": "tp7_list"})
        self.assertEqual(err_mtp["event"], "error")
        self.assertEqual(err_mtp["code"], "MTP_ERROR")

        # 5. Passive tp7_status distinguishes active Audio/MIDI, powered-off/standby, MTP, and disconnected
        midi_events: list[dict[str, object]] = []
        with (
            mock.patch(
                "stlipseven.ui.controller.detect_te_usb_devices",
                return_value=[TP7UsbDevice(0x2367, 0x8019, "TP-7")],
            ),
            mock.patch("stlipseven.ui.controller.is_libmtp_available", return_value=True),
            mock.patch(
                "stlipseven.ui.controller.query_tp7_midi_greet",
                return_value={"product": "TP-7", "sw_version": "1.2.3"},
            ) as greet_mock,
            mock.patch("stlipseven.ui.controller.switch_tp7_to_mtp_via_midi") as switch_mock,
        ):
            status_midi = ctrl.dispatch({"operation": "tp7_status"}, on_event=midi_events.append)
        self.assertEqual(status_midi["event"], "result")
        self.assertTrue(status_midi["data"]["connected"])
        self.assertFalse(status_midi["data"]["mtp_ready"])
        self.assertFalse(status_midi["data"]["powered_off"])
        self.assertTrue(status_midi["data"]["libmtp_installed"])
        self.assertEqual(status_midi["data"]["midi_greet"]["sw_version"], "1.2.3")
        greet_mock.assert_called_once()
        switch_mock.assert_not_called()

        off_events: list[dict[str, object]] = []
        with (
            mock.patch(
                "stlipseven.ui.controller.detect_te_usb_devices",
                return_value=[TP7UsbDevice(0x2367, 0x0019, "TP-7")],
            ),
            mock.patch("stlipseven.ui.controller.is_libmtp_available", return_value=True),
            mock.patch("stlipseven.ui.controller.query_tp7_midi_greet", return_value=None) as greet_off_mock,
            mock.patch("stlipseven.ui.controller.switch_tp7_to_mtp_via_midi") as switch_off_mock,
        ):
            status_off = ctrl.dispatch({"operation": "tp7_status"}, on_event=off_events.append)
        self.assertEqual(status_off["event"], "result")
        self.assertTrue(status_off["data"]["connected"])
        self.assertFalse(status_off["data"]["mtp_ready"])
        self.assertTrue(status_off["data"]["powered_off"])
        greet_off_mock.assert_called_once()
        switch_off_mock.assert_not_called()
        off_done_msgs = [
            str(e["message"]).lower()
            for e in off_events
            if e["event"] == "stage" and e["stage"] == "done"
        ]
        self.assertTrue(any("powered off" in m and "standby" in m for m in off_done_msgs))

        with (
            mock.patch(
                "stlipseven.ui.controller.detect_te_usb_devices",
                return_value=[TP7UsbDevice(0x2367, 0x0019, "TP-7 MTP Device")],
            ),
            mock.patch("stlipseven.ui.controller.is_libmtp_available", return_value=True),
            mock.patch("stlipseven.ui.controller.query_tp7_midi_greet") as greet_mtp_mock,
            mock.patch("stlipseven.ui.controller.switch_tp7_to_mtp_via_midi") as switch_mtp_mock,
        ):
            status_mtp = ctrl.dispatch({"operation": "tp7_status"})
        self.assertEqual(status_mtp["event"], "result")
        self.assertTrue(status_mtp["data"]["connected"])
        self.assertTrue(status_mtp["data"]["mtp_ready"])
        self.assertFalse(status_mtp["data"]["powered_off"])
        greet_mtp_mock.assert_not_called()
        switch_mtp_mock.assert_not_called()

        with (
            mock.patch("stlipseven.ui.controller.detect_te_usb_devices", return_value=[]),
            mock.patch("stlipseven.ui.controller.is_libmtp_available", return_value=True),
        ):
            status_disc = ctrl.dispatch({"operation": "tp7_status"})
        self.assertEqual(status_disc["event"], "result")
        self.assertFalse(status_disc["data"]["connected"])
        self.assertFalse(status_disc["data"]["mtp_ready"])
        self.assertFalse(status_disc["data"]["powered_off"])

    def test_ui_theme_pure_python_without_pyqt6(self) -> None:
        """stlipseven.ui.theme and icons import cleanly without PyQt6 and expose valid palettes, SVG, and QSS."""
        import builtins
        import importlib
        import sys
        import xml.etree.ElementTree as ET
        from dataclasses import FrozenInstanceError

        orig_import = builtins.__import__

        def _block_pyqt6(name: str, globals=None, locals=None, fromlist=(), level=0):  # type: ignore[no-untyped-def]
            if name == "PyQt6" or name.startswith("PyQt6."):
                raise ImportError("PyQt6 intentionally blocked in test")
            return orig_import(name, globals, locals, fromlist, level)

        saved_theme_mod = sys.modules.pop("stlipseven.ui.theme", None)
        saved_icons_mod = sys.modules.pop("stlipseven.ui.icons", None)
        saved_pyqt_mods = {k: sys.modules.pop(k) for k in list(sys.modules) if k == "PyQt6" or k.startswith("PyQt6.")}
        try:
            with mock.patch("builtins.__import__", side_effect=_block_pyqt6):
                theme = importlib.import_module("stlipseven.ui.theme")
                icons = importlib.import_module("stlipseven.ui.icons")
            self.assertNotIn("PyQt6", sys.modules)

            self.assertEqual(theme.CONSOLE_WINDOW_SIZE, (1120, 650))
            self.assertEqual(theme.COMPACT_WINDOW_SIZE, (500, 780))
            self.assertEqual(theme.FIELD_WHITE.name, "white")
            self.assertEqual(theme.FIELD_WHITE.chassis, "#E6E6E3")
            self.assertEqual(theme.FIELD_WHITE.orange, "#FF3B00")
            self.assertEqual(theme.FIELD_BLACK.name, "black")
            self.assertEqual(theme.FIELD_BLACK.chassis, "#121214")
            self.assertEqual(theme.FIELD_BLACK.orange, "#FF4500")

            with self.assertRaises(FrozenInstanceError):
                theme.FIELD_WHITE.chassis = "#000000"  # type: ignore[misc]

            self.assertEqual(theme.get_palette("white"), theme.FIELD_WHITE)
            self.assertEqual(theme.get_palette("FIELD_WHITE"), theme.FIELD_WHITE)
            self.assertEqual(theme.get_palette("black"), theme.FIELD_BLACK)
            self.assertEqual(theme.get_palette("field-black"), theme.FIELD_BLACK)
            with self.assertRaises(ValueError):
                theme.get_palette("neon")

            self.assertEqual(theme.db_to_meter_fraction(None), 0.0)
            self.assertEqual(theme.db_to_meter_fraction(float("-inf")), 0.0)
            self.assertEqual(theme.db_to_meter_fraction(float("nan")), 0.0)
            self.assertEqual(theme.db_to_meter_fraction(-90.0), 0.0)
            self.assertEqual(theme.db_to_meter_fraction(-120.0), 0.0)
            self.assertAlmostEqual(theme.db_to_meter_fraction(-45.0), 0.5)
            self.assertEqual(theme.db_to_meter_fraction(0.0), 1.0)
            self.assertEqual(theme.db_to_meter_fraction(3.0), 1.0)
            self.assertAlmostEqual(theme.db_to_meter_fraction(-30.0, floor_db=-60.0), 0.5)

            self.assertNotIn("SF Mono", theme.MONO_FONT_STACK)
            self.assertIn("Menlo", theme.MONO_FONT_STACK)
            self.assertIn(("SF Mono", "SF"), theme.FIELD_FONT_CANDIDATES)
            self.assertIn(("Source Code Pro", "SCP"), theme.FIELD_FONT_CANDIDATES)
            self.assertIn(("Menlo", "MENLO"), theme.FIELD_FONT_CANDIDATES)
            self.assertNotIn(("Andale Mono", "ANDALE"), theme.FIELD_FONT_CANDIDATES)
            self.assertNotIn(("Courier New", "COUR"), theme.FIELD_FONT_CANDIDATES)
            self.assertEqual(theme.build_font_stack(), theme.MONO_FONT_STACK)
            scp_stack = theme.build_font_stack("Source Code Pro")
            self.assertLess(scp_stack.index("Source Code Pro"), scp_stack.index("Menlo"))
            self.assertEqual(theme.build_font_stack("Menlo").lower().count('"menlo"'), 1)

            for pal in (theme.FIELD_WHITE, theme.FIELD_BLACK):
                qss = theme.build_stylesheet(pal)
                self.assertIn(pal.chassis, qss)
                self.assertIn(pal.orange, qss)
                self.assertIn(pal.blue, qss)
                self.assertIn("Menlo", qss)
                self.assertNotIn("SF Mono", qss)

                qss_scp = theme.build_stylesheet(pal, font_family="Source Code Pro")
                font_lines = [line for line in qss_scp.splitlines() if "font-family:" in line]
                self.assertGreater(len(font_lines), 0)
                for font_line in font_lines:
                    self.assertIn("Source Code Pro", font_line)
                    self.assertIn("Menlo", font_line)
                    self.assertLess(font_line.index("Source Code Pro"), font_line.index("Menlo"))

            self.assertEqual(icons.DEFAULT_ICON_CONCEPT, "split_t")
            self.assertEqual(icons.ICON_CONCEPTS, ("split_t",))
            for concept in icons.ICON_CONCEPTS:
                for theme_name in ("white", "black"):
                    icon_svg = icons.build_app_icon_svg(theme=theme_name, concept=concept)
                    logo_svg = icons.build_logo_svg(theme=theme_name, concept=concept)
                    icon_root = ET.fromstring(icon_svg)
                    logo_root = ET.fromstring(logo_svg)
                    self.assertTrue(icon_root.tag.endswith("svg"))
                    self.assertTrue(logo_root.tag.endswith("svg"))
                    self.assertIn("stlipseven", logo_svg.lower())
            with self.assertRaises(ValueError):
                icons.build_app_icon_svg(concept="unknown")
        finally:
            if saved_icons_mod is not None:
                sys.modules["stlipseven.ui.icons"] = saved_icons_mod
            if saved_theme_mod is not None:
                sys.modules["stlipseven.ui.theme"] = saved_theme_mod
            sys.modules.update(saved_pyqt_mods)

    def test_ui_cli_packaging_completions_and_frontend_ast(self) -> None:
        """Verify UI CLI entry points, completions, missing-PyQt6 exit code 2, pyproject metadata, and UI AST."""
        import ast
        import builtins
        import contextlib
        import io
        import sys
        import types

        import stlipseven.ui as ui_pkg

        # 1. `stlipseven ui --help` and `stlipseven.ui.main(["--help"])`
        ui_help_buf = io.StringIO()
        with contextlib.redirect_stdout(ui_help_buf), self.assertRaises(SystemExit) as cm_cli:
            cli_main(["ui", "--help"])
        self.assertEqual(cm_cli.exception.code, 0)
        self.assertIn("usage: stlipseven ui", ui_help_buf.getvalue())
        for flag in ("--theme", "--compact", "--from-tp7", "--profile", "--threshold-db", "--daw", "--output-dir"):
            self.assertIn(flag, ui_help_buf.getvalue())

        pkg_help_buf = io.StringIO()
        with contextlib.redirect_stdout(pkg_help_buf), self.assertRaises(SystemExit) as cm_pkg:
            ui_pkg.main(["--help"])
        self.assertEqual(cm_pkg.exception.code, 0)
        self.assertIn("usage: stlipseven-ui", pkg_help_buf.getvalue())
        for flag in ("--theme", "--compact", "--from-tp7", "--profile", "--threshold-db", "--daw", "--output-dir"):
            self.assertIn(flag, pkg_help_buf.getvalue())

        # 2. `stlipseven examples ui` & `stlipseven help ui`
        ex_buf = io.StringIO()
        with contextlib.redirect_stdout(ex_buf):
            self.assertEqual(cli_main(["examples", "ui"]), 0)
        self.assertIn("stlipseven ui", ex_buf.getvalue())
        self.assertIn("stlipseven-ui", ex_buf.getvalue())

        help_buf = io.StringIO()
        with contextlib.redirect_stdout(help_buf):
            self.assertEqual(cli_main(["help", "ui"]), 0)
        self.assertIn("usage: stlipseven ui", help_buf.getvalue())

        # 3. `stlipseven completions bash|zsh|fish` include `ui` and its flags
        for shell in ("bash", "zsh", "fish"):
            comp_buf = io.StringIO()
            with contextlib.redirect_stdout(comp_buf):
                self.assertEqual(cli_main(["completions", shell]), 0)
            script = comp_buf.getvalue()
            self.assertIn("ui", script)
            if shell == "fish":
                for fish_flag in ("-l theme", "-l compact", "-l from-tp7", "-l profile", "-l threshold-db", "-l daw", "-l output-dir"):
                    self.assertIn(fish_flag, script)
            else:
                for flag in ("--theme", "--compact", "--from-tp7", "--profile", "--threshold-db", "--daw", "--output-dir"):
                    self.assertIn(flag, script)

        # 4. Missing PyQt6 / .app ImportError returns exit code 2 with `stlipseven[ui]` install hint on stderr
        orig_import = builtins.__import__

        def _fail_pyqt6_import(name: str, globals=None, locals=None, fromlist=(), level=0):  # type: ignore[no-untyped-def]
            if name == "PyQt6" or name.startswith("PyQt6."):
                raise ImportError("No module named 'PyQt6'", name="PyQt6")
            return orig_import(name, globals, locals, fromlist, level)

        saved_app_mod = sys.modules.pop("stlipseven.ui.app", None)
        saved_pyqt_mods = {k: sys.modules.pop(k) for k in list(sys.modules) if k == "PyQt6" or k.startswith("PyQt6.")}
        try:
            for argv, caller in ((["ui"], cli_main), ([], ui_pkg.main)):
                err_buf = io.StringIO()
                with (
                    mock.patch("builtins.__import__", side_effect=_fail_pyqt6_import),
                    contextlib.redirect_stderr(err_buf),
                ):
                    rc = caller(argv)
                self.assertEqual(rc, 2)
                self.assertIn("stlipseven[ui]", err_buf.getvalue())
                self.assertIn("PyQt6", err_buf.getvalue())
        finally:
            if saved_app_mod is not None:
                sys.modules["stlipseven.ui.app"] = saved_app_mod
            sys.modules.update(saved_pyqt_mods)

        # 5. Argument forwarding to run_ui_app when stlipseven.ui.app is available
        captured_calls: list[dict[str, object]] = []
        fake_app_mod = types.ModuleType("stlipseven.ui.app")

        def _fake_run_ui_app(**kwargs: object) -> int:
            captured_calls.append(kwargs)
            return 0

        fake_app_mod.run_ui_app = _fake_run_ui_app  # type: ignore[attr-defined]
        with mock.patch.dict(sys.modules, {"stlipseven.ui.app": fake_app_mod}):
            rc_fwd = cli_main(
                [
                    "ui",
                    "session.wav",
                    "--theme",
                    "black",
                    "--compact",
                    "--from-tp7",
                    "--profile",
                    "opxy",
                    "-t",
                    "-65.0",
                    "-d",
                    "logic",
                    "-o",
                    "/tmp/ui_out",
                ]
            )
        self.assertEqual(rc_fwd, 0)
        self.assertEqual(
            captured_calls,
            [
                {
                    "wav_path": "session.wav",
                    "theme": "black",
                    "compact": True,
                    "from_tp7": True,
                    "profile": "opxy",
                    "threshold_db": -65.0,
                    "daw": "logic",
                    "output_dir": "/tmp/ui_out",
                }
            ],
        )

        # 6. Verify pyproject.toml optional UI extras, package-data, bundled fonts, and UI module ASTs
        import stlipseven.ui.theme as theme_mod

        self.assertNotIn("SF Mono", theme_mod.MONO_FONT_STACK)
        self.assertIn("Menlo", theme_mod.MONO_FONT_STACK)

        repo_root = Path(__file__).resolve().parent.parent
        pyproject_text = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn("dependencies = []", pyproject_text)
        self.assertIn('ui = ["PyQt6>=6.6"]', pyproject_text)
        self.assertIn('stlipseven-ui = "stlipseven.ui:main"', pyproject_text)
        self.assertIn("[tool.setuptools.package-data]", pyproject_text)
        self.assertIn('"fonts/*.ttf"', pyproject_text)
        self.assertIn('"assets/*.svg"', pyproject_text)
        self.assertIn('"assets/*.icns"', pyproject_text)

        assets_dir = repo_root / "stlipseven" / "ui" / "assets"
        import xml.etree.ElementTree as ET

        for svg_name in ("icon-white.svg", "icon-black.svg", "logo-white.svg", "logo-black.svg"):
            svg_path = assets_dir / svg_name
            self.assertTrue(svg_path.is_file(), f"Missing bundled SVG asset: {svg_path}")
            svg_text = svg_path.read_text(encoding="utf-8")
            self.assertTrue(ET.fromstring(svg_text).tag.endswith("svg"))
        icns_path = assets_dir / "stlipseven.icns"
        self.assertTrue(icns_path.is_file(), f"Missing macOS .icns asset: {icns_path}")
        icns_bytes = icns_path.read_bytes()
        self.assertGreater(len(icns_bytes), 1024)
        self.assertEqual(icns_bytes[:4], b"icns")

        fonts_dir = repo_root / "stlipseven" / "ui" / "fonts"
        for ttf_name in ("SourceCodePro-Regular.ttf", "SourceCodePro-Bold.ttf"):
            ttf_path = fonts_dir / ttf_name
            self.assertTrue(ttf_path.is_file(), f"Missing bundled font: {ttf_path}")
            ttf_bytes = ttf_path.read_bytes()
            self.assertGreater(len(ttf_bytes), 0)
            self.assertEqual(ttf_bytes[:4], b"\x00\x01\x00\x00")

        for ui_file in sorted((repo_root / "stlipseven" / "ui").glob("*.py")):
            source_text = ui_file.read_text(encoding="utf-8")
            tree = ast.parse(source_text, filename=str(ui_file))
            if ui_file.name == "widgets.py":
                active_font_node = next(
                    (
                        node
                        for node in tree.body
                        if isinstance(node, ast.AnnAssign)
                        and isinstance(node.target, ast.Name)
                        and node.target.id == "_ACTIVE_MONO_FAMILY"
                    ),
                    None,
                )
                self.assertIsNotNone(active_font_node)
                assert active_font_node is not None
                self.assertEqual(ast.literal_eval(active_font_node.value), "Menlo")

                ensure_fonts_fn = next(
                    (
                        node
                        for node in tree.body
                        if isinstance(node, ast.FunctionDef) and node.name == "ensure_field_fonts_loaded"
                    ),
                    None,
                )
                self.assertIsNotNone(ensure_fonts_fn)

                oled_cls = next(
                    (
                        node
                        for node in tree.body
                        if isinstance(node, ast.ClassDef) and node.name == "OLEDStatusWidget"
                    ),
                    None,
                )
                self.assertIsNotNone(oled_cls)
                assert oled_cls is not None
                self.assertTrue(
                    any(isinstance(n, ast.FunctionDef) and n.name == "set_indeterminate" for n in oled_cls.body)
                )

                strip_cls = next(
                    (
                        node
                        for node in tree.body
                        if isinstance(node, ast.ClassDef) and node.name == "TX6StereoMeterStrip"
                    ),
                    None,
                )
                self.assertIsNotNone(strip_cls)
                assert strip_cls is not None
                self.assertTrue(
                    any(isinstance(n, ast.FunctionDef) and n.name == "refresh_fonts" for n in strip_cls.body)
                )

                collapse_fn = next(
                    (
                        node
                        for node in tree.body
                        if isinstance(node, ast.FunctionDef) and node.name == "_collapse_single_line"
                    ),
                    None,
                )
                self.assertIsNotNone(collapse_fn)
                assert collapse_fn is not None
                ns_w: dict[str, object] = {}
                exec(compile(ast.Module(body=[collapse_fn], type_ignores=[]), str(ui_file), "exec"), ns_w)
                collapse_impl = ns_w["_collapse_single_line"]
                self.assertEqual(collapse_impl("Line 1\n  Line 2\tLine 3"), "Line 1 Line 2 Line 3")  # type: ignore[operator]
                self.assertIn("setCursorPosition(0)", source_text)
            elif ui_file.name == "app.py":
                run_fn = next(
                    (node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "run_ui_app"),
                    None,
                )
                self.assertIsNotNone(run_fn)
                assert run_fn is not None
                arg_names = [a.arg for a in run_fn.args.args]
                self.assertEqual(
                    arg_names,
                    ["wav_path", "theme", "compact", "from_tp7", "profile", "threshold_db", "daw", "output_dir"],
                )

                stem_fn = next(
                    (
                        node
                        for node in tree.body
                        if isinstance(node, ast.FunctionDef) and node.name == "_format_tp7_recording_stem"
                    ),
                    None,
                )
                self.assertIsNotNone(stem_fn)
                assert stem_fn is not None
                ns_stem: dict[str, object] = {}
                exec(compile(ast.Module(body=[stem_fn], type_ignores=[]), str(ui_file), "exec"), ns_stem)
                stem_impl = ns_stem["_format_tp7_recording_stem"]
                self.assertEqual(
                    stem_impl("recordings/2026-01-29_232837_TP7.wav"),  # type: ignore[operator]
                    ("recordings", "2026-01-29_232837_TP7"),
                )
                self.assertEqual(
                    stem_impl("/memo/2026-01-29_232837_001.WAV"),  # type: ignore[operator]
                    ("memo", "2026-01-29_232837_001"),
                )
                self.assertEqual(
                    stem_impl("clip.wav", folder_path="/memo/"),  # type: ignore[operator]
                    ("memo", "clip"),
                )

                fmt_fn = next(
                    (
                        node
                        for node in tree.body
                        if isinstance(node, ast.FunctionDef) and node.name == "_format_friendly_error"
                    ),
                    None,
                )
                self.assertIsNotNone(fmt_fn)
                assert fmt_fn is not None
                ns_a: dict[str, object] = {}
                exec(compile(ast.Module(body=[fmt_fn], type_ignores=[]), str(ui_file), "exec"), ns_a)
                fmt_impl = ns_a["_format_friendly_error"]
                oled_off, banner_off = fmt_impl("MTP_ERROR", "TP-7 powered off or in standby.")  # type: ignore[operator]
                self.assertIn("POWERED OFF", oled_off)
                self.assertIn("STANDBY", banner_off)
                oled_gen, banner_gen = fmt_impl("MTP_ERROR", "Line one\nLine two")  # type: ignore[operator]
                self.assertEqual(oled_gen, "TP-7 CONNECTION FAILED")
                self.assertIn("Check TP-7 power and USB", banner_gen)
                self.assertIn("Details: Line one Line two", banner_gen)
                self.assertIn("EXTRACT STEMS", source_text)
                self.assertIn("DAW Exporter", source_text)
                self.assertIn("tp7_notice_label", source_text)
                self.assertIn("_usb_poll_timer", source_text)
                self.assertIn("font_cycle_btn", source_text)
                self.assertIn("tp7_details_btn", source_text)

                win_ast = next(
                    (
                        node
                        for node in tree.body
                        if isinstance(node, ast.ClassDef) and node.name == "StlipSevenFieldWindow"
                    ),
                    None,
                )
                self.assertIsNotNone(win_ast)
                assert win_ast is not None
                self.assertTrue(
                    any(
                        isinstance(n, ast.FunctionDef) and n.name == "toggle_details_view"
                        for n in win_ast.body
                    )
                )

        # 7. Verify StlipSevenFieldWindow command queuing behind in-flight tp7_status and quiet poll guards
        app_path = repo_root / "stlipseven" / "ui" / "app.py"
        app_tree = ast.parse(app_path.read_text(encoding="utf-8"), filename=str(app_path))
        app_fmt_fn = next(
            (
                node
                for node in app_tree.body
                if isinstance(node, ast.FunctionDef) and node.name == "_format_friendly_error"
            ),
            None,
        )
        assert app_fmt_fn is not None
        ns_fmt: dict[str, object] = {}
        exec(compile(ast.Module(body=[app_fmt_fn], type_ignores=[]), str(app_path), "exec"), ns_fmt)
        app_fmt_impl = ns_fmt["_format_friendly_error"]

        win_cls = next(
            (
                node
                for node in app_tree.body
                if isinstance(node, ast.ClassDef) and node.name == "StlipSevenFieldWindow"
            ),
            None,
        )
        self.assertIsNotNone(win_cls)
        assert win_cls is not None
        target_methods = (
            "_set_busy",
            "_poll_tp7_status_if_idle",
            "_dispatch_async",
            "_on_worker_finished",
            "_on_worker_event",
        )
        method_nodes = [
            node
            for node in win_cls.body
            if isinstance(node, ast.FunctionDef) and node.name in target_methods
        ]
        self.assertEqual(len(method_nodes), len(target_methods))

        import uuid

        started_workers: list[object] = []

        class _DummySignal:
            def __init__(self) -> None:
                self.callbacks: list[object] = []

            def connect(self, fn: object) -> None:
                self.callbacks.append(fn)

        class _DummyWorker:
            def __init__(self, controller: object, cmd: dict[str, object], parent: object = None) -> None:
                self.controller = controller
                self.command = cmd
                self.parent = parent
                self.event_emitted = _DummySignal()
                self.finished = _DummySignal()
                self.deleted = False

            def start(self) -> None:
                started_workers.append(self)

            def deleteLater(self) -> None:
                self.deleted = True

        future_ann = ast.parse("from __future__ import annotations").body[0]
        ns_win: dict[str, object] = {"uuid": uuid, "ControllerWorker": _DummyWorker}
        exec(
            compile(ast.Module(body=[future_ann, *method_nodes], type_ignores=[]), str(app_path), "exec"),
            ns_win,
        )

        class _DummyToggle:
            def __init__(self) -> None:
                self.enabled: list[bool] = []

            def setEnabled(self, val: bool) -> None:
                self.enabled.append(val)

        class _DummyWin:
            def __init__(self) -> None:
                self._controller = object()
                self._busy = False
                self._active_operation: str | None = None
                self._queued_command: tuple[str, dict[str, object]] | None = None
                self._quiet_status_poll = False
                self._worker: _DummyWorker | None = None
                self._source_mode = "tp7"
                self._current_wav_path = None
                self._tp7_files: list[object] = []
                self._visible = True
                self._usb_text = "TP-7 OFF / STANDBY"
                self.oled_stages: list[tuple[str, float | None, str | None]] = []
                self.oled_progress: list[float] = []
                self.reel_progress: list[float] = []
                self.reel_spinning: list[bool] = []
                self.handled_results: list[tuple[str, dict[str, object]]] = []
                self.notices: list[tuple[str, str]] = []
                self.reel = types.SimpleNamespace(
                    set_spinning=lambda val: self.reel_spinning.append(val),
                    set_progress=lambda val: self.reel_progress.append(val),
                )
                self.oled = types.SimpleNamespace(
                    set_stage=lambda msg, progress=None, accent=None: self.oled_stages.append(
                        (msg, progress, accent)
                    ),
                    set_progress=lambda val: self.oled_progress.append(val),
                )
                self.browse_wav_btn = _DummyToggle()
                self.scan_tp7_btn = _DummyToggle()
                self.tp7_inspect_btn = _DummyToggle()
                self.usb_status_label = types.SimpleNamespace(
                    text=lambda: self._usb_text,
                    setText=lambda t: setattr(self, "_usb_text", t),
                )
                self.tp7_device_label = types.SimpleNamespace(setText=lambda _t: None)

            def isVisible(self) -> bool:
                return self._visible

            def _selected_tp7_file_id(self) -> int | None:
                return None

            def _format_friendly_error(self, code: str, message: str) -> tuple[str, str]:
                return app_fmt_impl(code, message)  # type: ignore[operator]

            def _refresh_usb_led_color(self) -> None:
                return None

            def _show_tp7_notice(self, text: str, kind: str = "amber") -> None:
                self.notices.append((text, kind))

            def _handle_operation_result(self, op: str, data: dict[str, object]) -> None:
                self.handled_results.append((op, data))

        for m_name in target_methods:
            setattr(_DummyWin, m_name, ns_win[m_name])

        win = _DummyWin()
        win._visible = False
        win._poll_tp7_status_if_idle()  # type: ignore[attr-defined]
        self.assertEqual(len(started_workers), 0)

        win._visible = True
        win._poll_tp7_status_if_idle()  # type: ignore[attr-defined]
        self.assertEqual(len(started_workers), 1)
        self.assertTrue(win._busy)
        self.assertEqual(win._active_operation, "tp7_status")
        self.assertTrue(win._quiet_status_poll)

        # Quiet poll drops stage, progress, and error events without touching OLED or notices
        win._on_worker_event({"event": "stage", "operation": "tp7_status", "message": "Checking..."})  # type: ignore[attr-defined]
        win._on_worker_event({"event": "progress", "operation": "tp7_status", "overall_fraction": 0.5})  # type: ignore[attr-defined]
        win._on_worker_event({"event": "error", "operation": "tp7_status", "code": "MTP_ERROR", "message": "boom"})  # type: ignore[attr-defined]
        self.assertEqual(win.oled_stages, [])
        self.assertEqual(win.oled_progress, [])
        self.assertEqual(win.notices, [])

        # Result events from quiet status poll ARE still forwarded
        win._on_worker_event({"event": "result", "operation": "tp7_status", "data": {"connected": True}})  # type: ignore[attr-defined]
        self.assertEqual(win.handled_results, [("tp7_status", {"connected": True})])

        # Queuing non-status command behind in-flight tp7_status, while ignoring duplicate poll
        win._poll_tp7_status_if_idle()  # type: ignore[attr-defined]
        self.assertIsNone(win._queued_command)
        win._dispatch_async("tp7_list", {"include_headers": True})  # type: ignore[attr-defined]
        self.assertEqual(win._queued_command, ("tp7_list", {"include_headers": True}))
        self.assertEqual(len(started_workers), 1)

        # Finishing tp7_status drains and launches the queued tp7_list command
        first_worker = started_workers[0]
        win._on_worker_finished()  # type: ignore[attr-defined]
        self.assertTrue(first_worker.deleted)  # type: ignore[attr-defined]
        self.assertIsNone(win._queued_command)
        self.assertEqual(len(started_workers), 2)
        self.assertEqual(win._active_operation, "tp7_list")
        self.assertFalse(win._quiet_status_poll)
        self.assertEqual(started_workers[1].command["operation"], "tp7_list")  # type: ignore[attr-defined]

        # Batch state, direct progress, and quit callbacks remain optional in the AST namespace.
        win._on_worker_finished()  # type: ignore[attr-defined]
        win._dispatch_async("batch_repack", {"paths": ["take.wav"]})  # type: ignore[attr-defined]
        self.assertEqual(started_workers[-1].command["operation"], "batch_repack")  # type: ignore[attr-defined]
        win._on_worker_event({"event": "progress", "operation": "batch_repack", "overall_fraction": 0.5})  # type: ignore[attr-defined]
        win._quit_after_worker = True
        worker_count = len(started_workers)
        win._on_worker_finished()  # type: ignore[attr-defined]
        self.assertFalse(win._quit_after_worker)
        self.assertEqual(len(started_workers), worker_count)

    def test_coremidi_subprocess_helpers_and_mtp_open_retries(self) -> None:
        """Verify CoreMIDI subprocess probing/handshake wrappers and _open_libmtp_device MTP retry logic."""
        import os

        from stlipseven.midi import (
            _has_tp7_midi_endpoint_subprocess,
            _run_te_midi_handshake,
            _should_use_coremidi_subprocess,
        )
        from stlipseven.models import TP7UsbDevice
        from stlipseven.mtp import _open_libmtp_device

        # 1. _should_use_coremidi_subprocess checks platform, re-entrancy env var, and unmocked ctypes.CDLL
        with (
            mock.patch("stlipseven.midi.sys.platform", "darwin"),
            mock.patch.dict(os.environ, {}, clear=True),
        ):
            self.assertTrue(_should_use_coremidi_subprocess())
        with (
            mock.patch("stlipseven.midi.sys.platform", "darwin"),
            mock.patch.dict(os.environ, {"_STLIPSEVEN_COREMIDI_SUBPROC": "1"}, clear=True),
        ):
            self.assertFalse(_should_use_coremidi_subprocess())
        with (
            mock.patch("stlipseven.midi.sys.platform", "darwin"),
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch("stlipseven.midi.ctypes.CDLL"),
        ):
            self.assertFalse(_should_use_coremidi_subprocess())

        # 2. _has_tp7_midi_endpoint_subprocess JSON parsing & failure fallbacks
        seen_envs: list[dict[str, str]] = []

        def _fake_subproc_ok(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            seen_envs.append(dict(kwargs["env"]))  # type: ignore[arg-type]
            return subprocess.CompletedProcess(cmd, 0, '{"ok": true}\n', "")

        with mock.patch("stlipseven.midi.subprocess.run", side_effect=_fake_subproc_ok):
            self.assertTrue(_has_tp7_midi_endpoint_subprocess())
        self.assertEqual(seen_envs[0].get("_STLIPSEVEN_COREMIDI_SUBPROC"), "1")

        for proc_result in (
            subprocess.CompletedProcess(["python"], 0, '{"ok": false}\n', ""),
            subprocess.CompletedProcess(["python"], 1, "", "CoreMIDI error"),
            subprocess.CompletedProcess(["python"], 0, "not-json\n", ""),
        ):
            with mock.patch("stlipseven.midi.subprocess.run", return_value=proc_result):
                self.assertFalse(_has_tp7_midi_endpoint_subprocess())

        with mock.patch(
            "stlipseven.midi.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["python"], timeout=5.0),
        ):
            self.assertFalse(_has_tp7_midi_endpoint_subprocess())

        # 3. _run_te_midi_handshake delegates Steps 1-3 to subprocess and polls is_mtp_ready in parent
        ready_checks = [False, False, True]
        ready_mock = mock.Mock(side_effect=ready_checks)
        with (
            mock.patch("stlipseven.midi.sys.platform", "darwin"),
            mock.patch("stlipseven.midi._should_use_coremidi_subprocess", return_value=True),
            mock.patch(
                "stlipseven.midi.subprocess.run",
                return_value=subprocess.CompletedProcess(
                    ["python"],
                    0,
                    '{"ok": true, "info": {"sw_version": "1.2.3"}}\n',
                    "",
                ),
            ),
            mock.patch("stlipseven.midi.time.sleep") as midi_sleep_mock,
        ):
            ok, info = _run_te_midi_handshake(
                switch_to_mtp=True,
                timeout_seconds=5.0,
                is_mtp_ready=ready_mock,
            )
        self.assertTrue(ok)
        self.assertEqual(info, {"sw_version": "1.2.3"})
        self.assertEqual(ready_mock.call_count, 3)
        self.assertEqual(midi_sleep_mock.call_count, 2)

        # 4. _open_libmtp_device retries opening after ptpcamerad release when MTP device is present
        fake_lib = mock.MagicMock()
        fake_lib.LIBMTP_Get_First_Device.return_value = None
        mtp_usb_dev = [TP7UsbDevice(0x2367, 0x0019, "TP-7 MTP Device")]
        with (
            mock.patch("stlipseven.mtp._ensure_tp7_mtp_mode", return_value=True),
            mock.patch("stlipseven.mtp.detect_te_usb_devices", return_value=mtp_usb_dev),
            mock.patch("stlipseven.mtp._open_uncached_raw_device", side_effect=[None, None, 98765]) as open_mock,
            mock.patch("stlipseven.mtp._release_macos_ptpcamerad", return_value=True) as rel_mock,
            mock.patch("stlipseven.mtp.time.sleep") as mtp_sleep_mock,
        ):
            dev = _open_libmtp_device(fake_lib)
        self.assertEqual(dev, 98765)
        self.assertEqual(open_mock.call_count, 3)
        self.assertEqual(rel_mock.call_count, 2)
        self.assertEqual(mtp_sleep_mock.call_count, 2)

    def test_mtp_listing_cancellation_rejects_partial_libmtp_results(self) -> None:
        """A cancelled libmtp listing must not return or cache partial headers."""
        import threading

        import stlipseven.mtp as mtp_mod
        from stlipseven.mtp import get_last_tp7_header_map, list_tp7_wav_files_with_storage

        data_bytes = 4
        wav_hdr = struct.pack(
            "<4sI4s4sIHHIIHH4sI",
            b"RIFF",
            36 + data_bytes,
            b"WAVE",
            b"fmt ",
            16,
            1,
            2,
            48000,
            192000,
            4,
            16,
            b"data",
            data_bytes,
        )
        fake_files = [
            mtp_mod.TP7DeviceFile(
                file_id=file_id,
                filename=f"{file_id}.wav",
                folder_path="/recordings",
                size_bytes=44 + data_bytes,
                modified_timestamp=0,
            )
            for file_id in (101, 102)
        ]
        fake_storage = mtp_mod.TP7StorageInfo(total_bytes=128, free_bytes=64)
        fake_lib = mock.MagicMock()
        dev = object()
        cancel_event = threading.Event()

        def _cancel_after_first_header(*_args: object) -> bytes:
            cancel_event.set()
            return wav_hdr

        with (
            mock.patch.object(mtp_mod, "_load_libmtp", return_value=fake_lib),
            mock.patch.object(mtp_mod, "_open_libmtp_device", return_value=dev),
            mock.patch.object(mtp_mod, "_read_libmtp_storage_info", return_value=fake_storage),
            mock.patch.object(mtp_mod, "_list_wav_files_via_lib", return_value=fake_files),
            mock.patch.object(
                mtp_mod, "_read_mtp_partial_bytes", side_effect=_cancel_after_first_header
            ) as partial_mock,
        ):
            with self.assertRaisesRegex(TP7MtpError, "TP-7 listing cancelled"):
                list_tp7_wav_files_with_storage(include_headers=True, cancel_event=cancel_event)

        partial_mock.assert_called_once()
        fake_lib.LIBMTP_Release_Device.assert_called_once_with(dev)
        self.assertEqual(get_last_tp7_header_map(), {})

    def test_mtp_and_controller_granular_progress_and_datetime(self) -> None:
        """Verify granular on_stage/on_progress callbacks in MTP helpers and UIController tp7_list date_time."""
        import stlipseven.mtp as mtp_mod
        from stlipseven.mtp import (
            TP7StorageInfo,
            get_last_tp7_header_map,
            inspect_tp7_wav_remote,
            list_tp7_wav_files,
            list_tp7_wav_files_with_storage,
        )
        from stlipseven.ui.controller import UIController

        channels = 12
        sample_rate = 48000
        bit_depth = 24
        block_align = channels * (bit_depth // 8)
        byte_rate = sample_rate * block_align
        data_bytes = byte_rate * 2
        wav_hdr = struct.pack(
            "<4sI4s4sIHHIIHH4sI",
            b"RIFF",
            36 + data_bytes,
            b"WAVE",
            b"fmt ",
            16,
            1,
            channels,
            sample_rate,
            byte_rate,
            block_align,
            bit_depth,
            b"data",
            data_bytes,
        )
        total_size = 44 + data_bytes

        fake_files = [
            TP7DeviceFile(
                file_id=101,
                filename="2026-01-29_232837_TP7.wav",
                folder_path="/recordings",
                size_bytes=total_size,
                modified_timestamp=1769729317,
            ),
            TP7DeviceFile(
                file_id=102,
                filename="2026-01-30_081500_002.wav",
                folder_path="/recordings",
                size_bytes=total_size,
                modified_timestamp=1769760900,
            ),
        ]
        fake_storage = TP7StorageInfo(total_bytes=128 * 1024**3, free_bytes=64 * 1024**3)
        fake_lib = mock.MagicMock()

        def _fake_partial(_lib: object, _dev: object, _fid: int, offset: int, size: int) -> bytes:
            if offset == 0:
                return wav_hdr
            return b"\x00" * min(size, block_align * 480)

        # 1. list_tp7_wav_files_with_storage with include_headers=True emits granular stages & monotonic progress
        mtp_stages: list[str] = []
        mtp_fracs: list[float] = []
        with (
            mock.patch.object(mtp_mod, "_load_libmtp", return_value=fake_lib),
            mock.patch.object(mtp_mod, "_open_libmtp_device", return_value=1111) as open_mock,
            mock.patch.object(mtp_mod, "_read_libmtp_storage_info", return_value=fake_storage),
            mock.patch.object(mtp_mod, "_list_wav_files_via_lib", return_value=list(fake_files)),
            mock.patch.object(mtp_mod, "_read_mtp_partial_bytes", side_effect=_fake_partial) as partial_mock,
        ):
            got_files, got_storage = list_tp7_wav_files_with_storage(
                include_headers=True,
                on_stage=mtp_stages.append,
                on_progress=mtp_fracs.append,
            )

        self.assertEqual([f.file_id for f in got_files], [101, 102])
        self.assertEqual(got_storage, fake_storage)
        open_mock.assert_called_once()
        fake_lib.LIBMTP_Release_Device.assert_called_once_with(1111)
        self.assertEqual(partial_mock.call_count, 2)
        self.assertIn("Connecting to TP-7 USB MTP interface...", mtp_stages)
        self.assertIn("Reading TP-7 recording index...", mtp_stages)
        self.assertIn("Reading TP-7 WAV headers (1/2)...", mtp_stages)
        self.assertIn("Reading TP-7 WAV headers (2/2)...", mtp_stages)
        self.assertEqual(mtp_fracs, [0.08, 0.25, 0.4, 0.7, 1.0])
        self.assertEqual(len(get_last_tp7_header_map()), 2)

        # 2. list_tp7_wav_files forwards on_stage and on_progress
        fwd_stages: list[str] = []
        fwd_fracs: list[float] = []
        fake_lib.reset_mock()
        with (
            mock.patch.object(mtp_mod, "_load_libmtp", return_value=fake_lib),
            mock.patch.object(mtp_mod, "_open_libmtp_device", return_value=2222),
            mock.patch.object(mtp_mod, "_read_libmtp_storage_info", return_value=fake_storage),
            mock.patch.object(mtp_mod, "_list_wav_files_via_lib", return_value=list(fake_files)),
        ):
            fwd_files = list_tp7_wav_files(
                include_headers=False,
                on_stage=fwd_stages.append,
                on_progress=fwd_fracs.append,
            )
        self.assertEqual([f.file_id for f in fwd_files], [101, 102])
        self.assertEqual(fwd_fracs, [0.08, 0.25, 1.0])

        # 3. inspect_tp7_wav_remote emits stage/progress including peak sampling
        insp_stages: list[str] = []
        insp_fracs: list[float] = []
        fake_lib.reset_mock()
        with (
            mock.patch.object(mtp_mod, "_load_libmtp", return_value=fake_lib),
            mock.patch.object(mtp_mod, "_open_libmtp_device", return_value=3333),
            mock.patch.object(mtp_mod, "_list_wav_files_via_lib", return_value=list(fake_files)),
            mock.patch.object(mtp_mod, "_read_mtp_partial_bytes", side_effect=_fake_partial),
        ):
            remote_info = inspect_tp7_wav_remote(
                "101",
                peak=True,
                on_stage=insp_stages.append,
                on_progress=insp_fracs.append,
            )
        self.assertEqual(remote_info["file"]["file_id"], 101)  # type: ignore[index]
        self.assertIsNotNone(remote_info["peak"])
        self.assertEqual(
            insp_stages,
            [
                "Connecting to TP-7 USB MTP...",
                "Reading WAV header over MTP...",
                "Sampling audio peaks over MTP...",
            ],
        )
        self.assertEqual(insp_fracs, [0.1, 0.35, 0.65, 1.0])

        # 4. UIController tp7_list emits monotonic UIProgressEvent 0.0..1.0 and exposes date_time
        ctrl = UIController()
        ctrl_events: list[dict[str, object]] = []
        fake_lib.reset_mock()
        with (
            mock.patch.object(mtp_mod, "_load_libmtp", return_value=fake_lib),
            mock.patch.object(mtp_mod, "_open_libmtp_device", return_value=4444),
            mock.patch.object(mtp_mod, "_read_libmtp_storage_info", return_value=fake_storage),
            mock.patch.object(mtp_mod, "_list_wav_files_via_lib", return_value=list(fake_files)),
            mock.patch.object(mtp_mod, "_read_mtp_partial_bytes", side_effect=_fake_partial),
        ):
            list_res = ctrl.dispatch(
                {"operation": "tp7_list", "params": {"include_headers": True}},
                on_event=ctrl_events.append,
            )

        self.assertEqual(list_res["event"], "result")
        list_progress = [
            float(ev["overall_fraction"])  # type: ignore[arg-type]
            for ev in ctrl_events
            if ev["event"] == "progress"
        ]
        self.assertGreaterEqual(len(list_progress), 4)
        self.assertTrue(all(0.0 <= f <= 1.0 for f in list_progress))
        self.assertTrue(all(a <= b for a, b in zip(list_progress, list_progress[1:])))
        self.assertEqual(list_progress[-1], 1.0)

        stage_msgs = [str(ev["message"]) for ev in ctrl_events if ev["event"] == "stage"]
        self.assertIn("Reading TP-7 WAV headers (1/2)...", stage_msgs)
        self.assertIn("Reading TP-7 WAV headers (2/2)...", stage_msgs)

        returned_files = list_res["data"]["files"]
        self.assertEqual(len(returned_files), 2)
        by_id = {item["file_id"]: item for item in returned_files}
        self.assertEqual(by_id[101]["date_time"], "2026-01-29 23:28:37")
        self.assertEqual(by_id[102]["date_time"], "2026-01-30 08:15:00")
        self.assertIn("header", by_id[101])

        # 5. UIController tp7_inspect also emits monotonic UIProgressEvent reaching 1.0
        insp_events: list[dict[str, object]] = []
        fake_lib.reset_mock()
        with (
            mock.patch.object(mtp_mod, "_load_libmtp", return_value=fake_lib),
            mock.patch.object(mtp_mod, "_open_libmtp_device", return_value=5555),
            mock.patch.object(mtp_mod, "_list_wav_files_via_lib", return_value=list(fake_files)),
            mock.patch.object(mtp_mod, "_read_mtp_partial_bytes", side_effect=_fake_partial),
        ):
            insp_res = ctrl.dispatch(
                {"operation": "tp7_inspect", "params": {"selector": "101", "peak": True}},
                on_event=insp_events.append,
            )
        self.assertEqual(insp_res["event"], "result")
        insp_ctrl_progress = [
            float(ev["overall_fraction"])  # type: ignore[arg-type]
            for ev in insp_events
            if ev["event"] == "progress"
        ]
        self.assertGreaterEqual(len(insp_ctrl_progress), 3)
        self.assertTrue(all(0.0 <= f <= 1.0 for f in insp_ctrl_progress))
        self.assertTrue(all(a <= b for a, b in zip(insp_ctrl_progress, insp_ctrl_progress[1:])))
        self.assertEqual(insp_ctrl_progress[-1], 1.0)

    def test_ui_live_pyqt6_offscreen_widgets_fonts_and_tp7_table(self) -> None:
        """Exercise live PyQt6 widgets, bundled/system font loading, OLED pulse, and TP-7 table offscreen."""
        import importlib.util
        import os

        if importlib.util.find_spec("PyQt6") is None:
            message = "PyQt6 not installed in this Python interpreter"
            if os.environ.get("STLIPSEVEN_REQUIRE_UI_TESTS") == "1":
                self.fail(f"{message}; STLIPSEVEN_REQUIRE_UI_TESTS=1 requires live UI tests")
            self.skipTest(message)

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

        from PyQt6.QtCore import Qt
        from PyQt6.QtGui import QFontDatabase
        from PyQt6.QtWidgets import QApplication, QHeaderView

        import stlipseven.ui.app as app_mod
        from stlipseven.ui.icons import ICON_CONCEPTS, render_app_icon_qimage, render_logo_qimage
        from stlipseven.ui.widgets import ensure_field_fonts_loaded, get_active_mono_font_family

        app = QApplication.instance()
        if app is None:
            app = QApplication([])

        choices = ensure_field_fonts_loaded()
        families = set(QFontDatabase.families())
        self.assertIn("Source Code Pro", families)
        choice_families = [fam for fam, _badge in choices]
        self.assertIn("Source Code Pro", choice_families)
        self.assertNotIn("Andale Mono", choice_families)
        self.assertNotIn("Courier New", choice_families)
        sf_mono_otf = Path("/System/Applications/Utilities/Terminal.app/Contents/Resources/Fonts/SF-Mono-Regular.otf")
        if sf_mono_otf.is_file():
            self.assertIn("SF Mono", choice_families)

        win = None
        startup_patch = mock.patch.object(
            app_mod.StlipSevenFieldWindow, "_run_startup_tasks", lambda _self: None
        )
        poll_patch = mock.patch.object(
            app_mod.StlipSevenFieldWindow, "_poll_tp7_status_if_idle", lambda _self: None
        )
        startup_patch.start()
        poll_patch.start()
        try:
            win = app_mod.StlipSevenFieldWindow(theme="white", compact=False)
            win._usb_poll_timer.stop()
            win.show()
            app.processEvents()

            self.assertEqual(win.library_mode_btn.text(), "LIBRARY")
            self.assertEqual(win.tp7_mode_btn.text(), "TP-7 USB")
            self.assertEqual(win.extract_btn.text(), "EXTRACT STEMS")
            self.assertEqual(win.legacy_daw_link_btn.text(), "DAW Exporter")
            self.assertFalse(hasattr(win, "align_grid_btn"))
            self.assertFalse(hasattr(win, "warp_btn"))
            self.assertFalse(hasattr(win, "backup_mode_btn"))
            self.assertFalse(win.windowIcon().isNull())

            # output_dir_edit (stems_output_dir) and library_dir_edit default to Path.home()
            home_str = str(Path.home())
            self.assertEqual(win.output_dir_edit.text(), home_str)
            self.assertEqual(win.library_dir_edit.text(), home_str)

            # _browse_wav_file passes Path.home() as start_dir when no file is loaded
            browse_calls: list[tuple] = []
            with mock.patch(
                "stlipseven.ui.app.QFileDialog.getOpenFileName",
                side_effect=lambda *a, **kw: (browse_calls.append(a) or ("", "")),
            ):
                win._browse_wav_file()
            self.assertEqual(len(browse_calls), 1)
            self.assertEqual(browse_calls[0][2], home_str)  # start_dir arg

            brand_pm_white = win.brand_icon_label.pixmap()
            self.assertIsNotNone(brand_pm_white)
            self.assertFalse(brand_pm_white.isNull())

            # 1. Font selector cycles fonts and survives theme switching
            self.assertGreaterEqual(len(win._font_choices), 2)
            prev_font = get_active_mono_font_family()
            win.cycle_font()
            app.processEvents()
            new_font = get_active_mono_font_family()
            self.assertNotEqual(new_font, prev_font)
            self.assertTrue(win.font_cycle_btn.text().startswith("Aa "))
            win.apply_theme("black")
            app.processEvents()
            self.assertIn(new_font, win.styleSheet())
            self.assertFalse(win.windowIcon().isNull())
            brand_pm_black = win.brand_icon_label.pixmap()
            self.assertIsNotNone(brand_pm_black)
            self.assertFalse(brand_pm_black.isNull())

            for concept in ICON_CONCEPTS:
                for theme_name in ("white", "black"):
                    icon_img = render_app_icon_qimage(theme=theme_name, concept=concept, size=64)
                    logo_img = render_logo_qimage(theme=theme_name, concept=concept, width=460, height=110)
                    self.assertFalse(icon_img.isNull())
                    self.assertFalse(logo_img.isNull())

            # 2. OLED indeterminate scan pulse starts/renders and stops once real progress arrives
            win.oled.set_indeterminate(True)
            self.assertTrue(win.oled._indeterminate)
            self.assertTrue(win.oled._pulse_timer.isActive())
            pixmap = win.oled.grab()
            self.assertFalse(pixmap.isNull())
            win.oled.set_progress(0.5)
            self.assertFalse(win.oled._indeterminate)
            self.assertFalse(win.oled._pulse_timer.isActive())

            # 3. TP-7 table strips paths/extensions, sizes RECORDING >= 21 chars, and toggles EXT view
            win._set_source_mode("tp7", trigger_scan=False)
            win._apply_tp7_list(
                {
                    "files": [
                        {
                            "file_id": 101,
                            "filename": "2026-01-29_232837_TP7.wav",
                            "folder_path": "/recordings",
                            "display_path": "recordings/2026-01-29_232837_TP7.wav",
                            "date_time": "2026-01-29 23:28:37",
                            "size_bytes": 12582912,
                        },
                        {
                            "file_id": 102,
                            "filename": "2026-01-30_081500_002.WAV",
                            "folder_path": "/memo",
                            "display_path": "/memo/2026-01-30_081500_002.WAV",
                            "date_time": "2026-01-30 08:15:00",
                            "size_bytes": 6291456,
                        },
                    ],
                    "headers": {},
                }
            )
            app.processEvents()

            self.assertEqual(win.tp7_table.columnCount(), 4)
            std_headers = [
                hdr_item.text()
                for c in range(4)
                if (hdr_item := win.tp7_table.horizontalHeaderItem(c)) is not None
            ]
            self.assertEqual(std_headers, ["ID", "RECORDING", "SIZE", "FORMAT"])
            item_std_0 = win.tp7_table.item(0, 1)
            item_std_1 = win.tp7_table.item(1, 1)
            assert item_std_0 is not None and item_std_1 is not None
            self.assertEqual(item_std_0.text(), "2026-01-29_232837_TP7")
            self.assertEqual(item_std_1.text(), "2026-01-30_081500_002")
            self.assertGreaterEqual(win._source_deck.width(), 380)
            self.assertEqual(win.width(), 1120)
            min_stem_w = win.tp7_table.fontMetrics().horizontalAdvance("2026-01-29_232837_XXX") + 22
            self.assertGreaterEqual(win.tp7_table.columnWidth(1), min_stem_w)
            usb_hdr = win.tp7_table.horizontalHeader()
            assert usb_hdr is not None
            self.assertEqual(usb_hdr.sectionResizeMode(1), QHeaderView.ResizeMode.Stretch)
            self.assertEqual(usb_hdr.length(), win.tp7_table.viewport().width())

            win.tp7_table.selectRow(0)
            self.assertEqual(win._selected_tp7_file_id(), 101)
            win.toggle_details_view()
            app.processEvents()

            self.assertTrue(win._tp7_extended_view)
            self.assertEqual(win.tp7_table.columnCount(), 7)
            self.assertIs(win.browser_table, win.tp7_table)
            ext_headers = [
                hdr_item.text()
                for c in range(7)
                if (hdr_item := win.tp7_table.horizontalHeaderItem(c)) is not None
            ]
            self.assertEqual(ext_headers, ["ID", "FOLDER", "RECORDING", "DATE", "DUR", "FORMAT", "SIZE"])
            item_fld_0 = win.tp7_table.item(0, 1)
            item_fld_1 = win.tp7_table.item(1, 1)
            item_ext_rec = win.tp7_table.item(0, 2)
            item_ext_date = win.tp7_table.item(0, 3)
            assert (
                item_fld_0 is not None
                and item_fld_1 is not None
                and item_ext_rec is not None
                and item_ext_date is not None
            )
            self.assertEqual(item_fld_0.text(), "recordings")
            self.assertEqual(item_fld_1.text(), "memo")
            self.assertEqual(item_ext_rec.text(), "2026-01-29_232837_TP7")
            self.assertEqual(item_ext_date.text(), "2026-01-29 23:28:37")
            self.assertGreaterEqual(win._source_deck.width(), 480)
            self.assertEqual(win.width(), 1400)
            self.assertGreaterEqual(win.tp7_table.columnWidth(2), min_stem_w)
            self.assertEqual(usb_hdr.sectionResizeMode(2), QHeaderView.ResizeMode.Stretch)
            self.assertEqual(usb_hdr.length(), win.tp7_table.viewport().width())
            self.assertEqual(win._selected_tp7_file_id(), 101)

            # 4. Multi-select & sorting on unified TP-7 USB table
            win.browser_table.sortItems(0, Qt.SortOrder.DescendingOrder)
            app.processEvents()
            top_item = win.browser_table.item(0, 0)
            second_item = win.browser_table.item(1, 0)
            assert top_item is not None and second_item is not None
            self.assertEqual(top_item.text(), "102")
            self.assertEqual(second_item.text(), "101")
            win.browser_table.selectAll()
            app.processEvents()
            self.assertEqual(win.tp7_backup_btn.text(), "BACKUP (2)")
            self.assertEqual(win._selected_tp7_file_ids(), [102, 101])
            win._track_names = {1: "CustomLead"}
            dispatched: list[tuple[str, dict[str, object]]] = []
            with mock.patch.object(
                win,
                "_dispatch_async",
                side_effect=lambda op, params, quiet=False: dispatched.append((op, params)),
            ):
                win.backup_selected_tp7()
            self.assertEqual(len(dispatched), 1)
            self.assertEqual(dispatched[0][0], "tp7_backup")
            self.assertEqual(dispatched[0][1]["selector"], "102,101")
            self.assertEqual(dispatched[0][1]["track_names"], {1: "CustomLead"})

            # 5. Switch to LIBRARY mode: format pills, filter, and repack format cycling
            win._library_items = [
                {"path": "/tmp/a.mka", "name": "a.mka", "format": "mka", "size_bytes": 2048, "active_pairs": 2, "total_pairs": 6, "bpm": 120.0, "key": "C major", "duration_seconds": 12.0},
                {"path": "/tmp/b.tp7", "name": "b.tp7", "format": "flac", "size_bytes": 4096, "active_pairs": 3, "total_pairs": 6, "bpm": 128.0, "key": "A minor", "duration_seconds": 24.0},
            ]
            win._set_source_mode("library", trigger_scan=False)
            app.processEvents()
            self.assertTrue(win.library_mode_btn.isChecked())
            self.assertFalse(win.tp7_mode_btn.isChecked())
            self.assertEqual(win.browser_table.columnCount(), 8)
            self.assertEqual(win.browser_table.rowCount(), 2)
            self.assertEqual(win.browser_table.item(0, 0).text(), "MKA")
            self.assertEqual(win.browser_table.item(1, 0).text(), "TP7")
            win.library_filter_edit.setText("b.tp7")
            win._populate_library_table()  # flush the debounced filter update
            app.processEvents()
            self.assertEqual(win.browser_table.rowCount(), 1)
            self.assertEqual(win.browser_table.item(0, 1).text(), "b.tp7")
            win.library_filter_edit.clear()
            win._populate_library_table()

            # Only the operation-owning scan button exposes STOP.
            self.assertEqual(win.library_scan_btn.text(), "SCAN")
            win._active_operation = "scan_library"
            win._set_busy(True)
            self.assertEqual(win.library_scan_btn.text(), "STOP")
            self.assertTrue(win.library_scan_btn.isEnabled())
            self.assertEqual(win.scan_tp7_btn.text(), "SCAN TP-7")
            self.assertFalse(win.scan_tp7_btn.isEnabled())
            with mock.patch.object(win, "stop_current_operation") as stop:
                win._on_tp7_scan_or_stop_clicked()
                stop.assert_not_called()
            win.stop_current_operation()
            self.assertTrue(win._controller._cancel_event.is_set())
            self.assertEqual(win.library_scan_btn.text(), "STOPPING…")
            self.assertEqual(win.scan_tp7_btn.text(), "SCAN TP-7")
            win._active_operation = None
            win._set_busy(False)
            self.assertEqual(win.library_scan_btn.text(), "RESCAN")

            win._active_operation = "batch_repack"
            win._set_busy(True)
            self.assertEqual(win.library_scan_btn.text(), "STOP")
            self.assertEqual(win.scan_tp7_btn.text(), "SCAN TP-7")
            self.assertFalse(win.scan_tp7_btn.isEnabled())
            win._active_operation = None
            win._set_busy(False)

            # Legacy DAW Export modal opens cleanly and owns ALIGN GRID / WARP / DAW buttons
            win.open_legacy_daw_dialog()
            app.processEvents()
            dlg = win._legacy_dialog
            assert dlg is not None
            self.assertTrue(dlg.isVisible())
            self.assertTrue(dlg.align_grid_btn.isChecked())
            self.assertEqual(dlg.daw_ableton_btn.text(), "ABLETON")
            dlg.close()

            # Fullscreen preserves size & fills central widget
            win.setWindowState(Qt.WindowState.WindowFullScreen)
            app.processEvents()
            fs_size = win.size()
            cw = win.centralWidget()
            assert cw is not None
            self.assertTrue(win.isFullScreen())
            self.assertEqual(cw.size(), fs_size)
            win.setWindowState(Qt.WindowState.WindowNoState)
            win._sync_window_size()
            app.processEvents()

            # Mini spinning reel, header LED blink timer, & live MB OLED readout during busy transfer
            win._active_operation = "tp7_backup"
            win._set_busy(True)
            self.assertTrue(win.tp7_mini_reel.is_spinning())
            self.assertTrue(win._led_blink_timer.isActive())
            self.assertTrue(win.oled._busy)
            win._on_worker_event({"event": "stage", "operation": "tp7_backup", "message": "Downloading jam.wav..."})
            win._on_worker_event(
                {
                    "event": "progress",
                    "operation": "tp7_backup",
                    "overall_fraction": 0.5,
                    "bytes_done": 50 * 1024 * 1024,
                    "bytes_total": 100 * 1024 * 1024,
                }
            )
            win._flush_progress_update()
            self.assertIn("50.0 MB / 100.0 MB", win.oled._stage_text)
            win._active_operation = None
            win._set_busy(False)
            self.assertFalse(win.tp7_mini_reel.is_spinning())
            self.assertFalse(win._led_blink_timer.isActive())
            self.assertFalse(win.oled._busy)

            # Format selection is distinct from command execution; repack format sits beside REPACK.
            from PyQt6.QtWidgets import QComboBox

            win.set_compact(False)
            win._set_source_mode("library", trigger_scan=False)
            app.processEvents()
            self.assertTrue(win.repack_format_label.isVisible())
            self.assertTrue(win.batch_repack_format_selector.isVisible())
            self.assertFalse(win._backup_output_format_row.isVisible())
            library_rows = {
                win._library_actions_grid.getItemPosition(win._library_actions_grid.indexOf(btn))[0]
                for btn in (win.batch_repack_btn, win.delete_source_btn, win.batch_extract_btn, win.library_reveal_btn)
            }
            self.assertEqual(library_rows, {0})
            repack_positions = [
                win._library_actions_grid.getItemPosition(win._library_actions_grid.indexOf(widget))[:2]
                for widget in (win.repack_format_label, win.batch_repack_format_selector, win.batch_repack_btn)
            ]
            self.assertEqual(repack_positions, [(0, 0), (0, 1), (0, 2)])
            win._set_source_mode("tp7", trigger_scan=False)
            app.processEvents()
            tp7_rows = {
                win._tp7_actions_grid.getItemPosition(win._tp7_actions_grid.indexOf(btn))[0]
                for btn in (win.tp7_inspect_btn, win.tp7_backup_btn, win.tp7_backup_all_btn, win.tp7_pull_btn)
            }
            self.assertEqual(tp7_rows, {0})
            self.assertFalse(win.repack_format_label.isVisible())
            self.assertFalse(win.batch_repack_format_selector.isVisible())
            self.assertTrue(win._backup_output_format_row.isVisible())
            self.assertTrue(win.backup_format_label.isVisible())
            self.assertTrue(win.tp7_backup_format_selector.isVisible())
            win._set_source_mode("library", trigger_scan=False)
            app.processEvents()
            self.assertIsInstance(win.batch_repack_format_selector, QComboBox)
            self.assertIsInstance(win.tp7_backup_format_selector, QComboBox)
            self.assertGreaterEqual(win._library_actions_grid.indexOf(win.batch_repack_format_selector), 0)
            self.assertEqual(win._tp7_actions_grid.indexOf(win.tp7_backup_format_selector), -1)
            self.assertIs(win.batch_repack_format_selector.parentWidget(), win.batch_repack_btn.parentWidget())
            self.assertIsNot(win.batch_repack_format_selector.parentWidget(), win._output_box)
            self.assertIs(win.tp7_backup_format_selector.parentWidget(), win._backup_output_format_row)
            self.assertIs(win._backup_output_format_row.parentWidget(), win._output_box)
            self.assertEqual(win.repack_format_label.text(), "FORMAT")
            self.assertEqual(win.backup_format_label.text(), "BACKUP FORMAT")

            with mock.patch("stlipseven.ui.app.is_mka_supported", return_value=True):
                win._sync_repack_format_selector()
                win._sync_backup_format_selector()
                with mock.patch.object(win, "repack_selected_library_items") as repack_command:
                    for fmt, label in (("mka", "MKA"), ("flac", "TP7 (FLAC)"), ("wv", "WV"), ("wav", "WAV")):
                        win.batch_repack_format_selector.activated.emit(win.batch_repack_format_selector.findData(fmt))
                        self.assertEqual(win.batch_repack_format_selector.currentData(), fmt)
                        self.assertEqual(win.batch_repack_format_selector.currentText(), label)
                        if fmt == "flac":
                            self.assertGreater(win.batch_repack_format_selector.width(), win._scale_metric(72))
                        else:
                            self.assertEqual(win.batch_repack_format_selector.width(), win._scale_metric(72))
                        repack_command.assert_not_called()

                from stlipseven.config import load_config

                with (
                    mock.patch.object(win, "backup_selected_tp7") as backup_command,
                    mock.patch.object(win, "backup_all_tp7") as backup_all_command,
                ):
                    for fmt, label in (("mka", "MKA"), ("flac", "TP7 (FLAC)"), ("wv", "WV")):
                        win.tp7_backup_format_selector.activated.emit(win.tp7_backup_format_selector.findData(fmt))
                        self.assertEqual(win.tp7_backup_format_selector.currentData(), fmt)
                        self.assertEqual(win.tp7_backup_format_selector.currentText(), label)
                        self.assertEqual(load_config().backup_format, fmt)
                        backup_command.assert_not_called()
                        backup_all_command.assert_not_called()

            with mock.patch("stlipseven.ui.app.is_mka_supported", return_value=False):
                win._backup_format = "wv"
                win._set_backup_format("mka")
                self.assertEqual(win._backup_format, "wv")
                win._set_backup_format("flac")
                self.assertEqual(win.tp7_backup_format_selector.currentText(), "TP7 (FLAC)")
                self.assertEqual(win.tp7_backup_format_selector.currentData(), "flac")

            # macOS native menu bar & QFileOpenEvent filter wiring
            from PyQt6.QtCore import QEvent, QUrl

            from stlipseven.ui.app import _MacOSAppEventFilter

            fake_tp7 = self.tmp_dir / "DropTest.tp7"
            fake_tp7.mkdir(exist_ok=True)
            manifest_p = fake_tp7 / "manifest.json"
            manifest_p.write_text("{}", encoding="utf-8")

            win._setup_macos_menubar(force=True)
            mb = win.menuBar()
            assert mb is not None
            menu_titles = [act.text() for act in mb.actions()]
            self.assertIn("File", menu_titles)
            self.assertIn("View", menu_titles)
            self.assertIn("Window", menu_titles)

            ev_filter = _MacOSAppEventFilter(win)
            drop_wav = self.tmp_dir / "dock_drop.wav"

            class _FakeFileOpenEvent:
                def type(self) -> QEvent.Type:
                    return QEvent.Type.FileOpen

                def file(self) -> str:
                    return str(drop_wav)

                def url(self) -> QUrl:
                    return QUrl.fromLocalFile(str(drop_wav))

            with mock.patch("stlipseven.ui.app.QFileOpenEvent", _FakeFileOpenEvent), mock.patch.object(
                win, "load_wav"
            ) as mock_load_wav, mock.patch.object(win, "_bring_to_front") as mock_front:
                self.assertTrue(ev_filter.eventFilter(app, _FakeFileOpenEvent()))  # type: ignore[arg-type]
                mock_front.assert_called_once()
                mock_load_wav.assert_called_once_with(str(drop_wav))

            # macOS stay-alive close vs QEvent.Type.Quit handling
            from PyQt6.QtCore import QCoreApplication

            app.installEventFilter(ev_filter)
            try:
                win._stay_alive_on_close = True
                win._quitting = False
                win.show()
                win.close()
                self.assertFalse(win._quitting)
                self.assertFalse(win.isVisible())

                win.show()
                QCoreApplication.sendEvent(app, QEvent(QEvent.Type.Quit))
                app.processEvents()
                win.close()
                self.assertTrue(win._quitting)
            finally:
                app.removeEventFilter(ev_filter)
                win._stay_alive_on_close = False
                win._quitting = False

            drop_wv = self.tmp_dir / "rec.wv"
            drop_wv.write_bytes(b"wvpk")
            self.assertEqual(
                app_mod._BackupDropPanel._extract_backup_path([QUrl.fromLocalFile(str(manifest_p))]),
                str(fake_tp7.resolve()),
            )
            self.assertEqual(
                app_mod._BackupDropPanel._extract_backup_path([QUrl.fromLocalFile(str(drop_wv))]),
                str(drop_wv.resolve()),
            )

            # #4: TP-7 backup dispatches into the active Library directory with _backup_format (independent of _repack_format)
            win._repack_format = "wav"
            win._backup_format = "wv"
            with mock.patch.object(win, "_dispatch_async") as mock_disp:
                win.backup_selected_tp7()
                mock_disp.assert_called_once()
                self.assertEqual(mock_disp.call_args[0][0], "tp7_backup")
                self.assertEqual(mock_disp.call_args[0][1]["output_dir"], win._resolved_library_dir())
                self.assertEqual(mock_disp.call_args[0][1]["backup_format"], "wv")

            win._repack_format = "mka"
            win._backup_format = "flac"
            with mock.patch.object(win, "_dispatch_async") as mock_disp:
                win.backup_all_tp7()
                mock_disp.assert_called_once()
                self.assertEqual(mock_disp.call_args[0][0], "tp7_backup")
                self.assertEqual(mock_disp.call_args[0][1]["selector"], "all")
                self.assertEqual(mock_disp.call_args[0][1]["backup_format"], "flac")

            # Switching LIBRARY (with a path-string row selected) -> TP-7 must not crash on int(path)
            win._set_source_mode("library", trigger_scan=False)
            win._populate_library_table()
            win.browser_table.selectRow(0)
            app.processEvents()
            win._set_source_mode("tp7", trigger_scan=False)
            app.processEvents()
            self.assertEqual(win._source_mode, "tp7")

            # Failed inspect_wav preserves the last valid inspector context.
            win._current_wav_path = Path("ui")
            win._analysis_data = {"source_path": "ui"}
            win._reveal_target = (drop_wv, True)
            win.wav_path_edit.setText("ui")
            win.extract_btn.setEnabled(True)
            win._on_worker_event(
                {"event": "error", "operation": "inspect_wav", "code": "NOT_FOUND", "message": "File not found: ui"}
            )
            self.assertEqual(win._current_wav_path, Path("ui"))
            self.assertEqual(win._analysis_data, {"source_path": "ui"})
            self.assertEqual(win._reveal_target, (drop_wv, True))
            self.assertEqual(win.wav_path_edit.text(), "ui")
            self.assertTrue(win.extract_btn.isEnabled())

            # Remote TP-7 inspect clears prior local file state and keeps local export/reveal disabled
            win._current_wav_path = drop_wv
            win._analysis_data = {"source_path": str(drop_wv)}
            win._reveal_target = (drop_wv, True)
            win.extract_btn.setEnabled(True)
            win._apply_tp7_inspect(
                {
                    "file": {"filename": "remote_take.wav", "display_path": "recordings/remote_take.wav"},
                    "header": {"sample_rate": 48000, "bit_depth": 24, "channels": 2, "duration_seconds": 5.0},
                    "peak": {"pairs": [{"pair_index": 1, "peak_db": -6.0, "has_audio": True}]},
                }
            )
            win._set_busy(False)
            win._reapply_in_memory()
            self.assertEqual(win.wav_path_edit.text(), "remote_take.wav")
            self.assertEqual(win.wav_path_edit.toolTip(), "recordings/remote_take.wav")
            self.assertIsNone(win._current_wav_path)
            self.assertIsNone(win._analysis_data)
            self.assertIsNone(win._reveal_target)
            self.assertFalse(win.extract_btn.isEnabled())
            self.assertFalse(win.reveal_finder_btn.isEnabled())

            # Switching Console -> Compact must restore _mixer_deck horizontal Expanding policy
            from PyQt6.QtWidgets import QSizePolicy

            win.set_compact(False)
            app.processEvents()
            self.assertEqual(win._mixer_deck.sizePolicy().horizontalPolicy(), QSizePolicy.Policy.Fixed)
            win.set_compact(True)
            app.processEvents()
            self.assertEqual(win._mixer_deck.sizePolicy().horizontalPolicy(), QSizePolicy.Policy.Expanding)
            self.assertEqual(win.meter_strips[0].meter_canvas.maximumWidth(), 16777215)
            self.assertEqual(win.meter_strips[0].name_edit.maximumWidth(), 16777215)

            # `stlipseven-ui ui` and `stlipseven ui ui` ignore a redundant literal "ui" arg when no such file exists
            import stlipseven.cli as cli_mod
            import stlipseven.ui as ui_pkg

            captured_wav_paths: list[object] = []
            with mock.patch.object(
                app_mod,
                "run_ui_app",
                side_effect=lambda **kw: (captured_wav_paths.append(kw.get("wav_path")), 0)[1],
            ):
                self.assertEqual(ui_pkg.main(["ui"]), 0)
                self.assertEqual(cli_mod.main(["ui", "ui"]), 0)
            self.assertEqual(captured_wav_paths, [None, None])

            # #3: batch_repack completion while busy queues scan_library (and preserves failure OLED override)
            win._source_mode = "library"
            win._busy = True
            win._active_operation = "batch_repack"
            win._queued_command = None
            win._on_worker_event(
                {
                    "event": "result",
                    "operation": "batch_repack",
                    "data": {
                        "to_format": "mka",
                        "completed_count": 1,
                        "error_count": 1,
                        "results": [],
                        "errors": [{"path": "bad.wav", "error": "boom"}],
                    },
                }
            )
            self.assertIsNotNone(win._queued_command)
            assert win._queued_command is not None
            self.assertEqual(win._queued_command[0], "scan_library")
            self.assertEqual(win._post_scan_oled_override, ("BATCH REPACK MKA // 1 OK, 1 FAILED", "amber"))
            win._on_worker_event(
                {
                    "event": "result",
                    "operation": "scan_library",
                    "data": {"library_dir": win._resolved_library_dir(), "items": [], "cancelled": False},
                }
            )
            self.assertIsNone(win._post_scan_oled_override)
            self.assertEqual(win.oled._stage_text, "BATCH REPACK MKA // 1 OK, 1 FAILED")
            win._queued_command = None
            win._busy = False
            win._active_operation = None

            # New scan/load work clears stale inspection errors without clearing inspector context.
            for operation in ("scan_library", "inspect_wav"):
                with self.subTest(operation=operation):
                    win._on_worker_event(
                        {"event": "error", "operation": "inspect_wav", "code": "NOT_FOUND", "message": "File not found: ui"}
                    )
                    self.assertFalse(win.library_status_label.isHidden())
                    with mock.patch.object(app_mod, "ControllerWorker"):
                        try:
                            if operation == "scan_library":
                                win.scan_library()
                                result_data = {"library_dir": win._resolved_library_dir(), "items": [], "cancelled": False}
                            else:
                                win.load_wav(drop_wv)
                                result_data = {"source_path": str(drop_wv.resolve()), "stereo_pairs": []}
                            self.assertTrue(win.library_status_label.isHidden())
                            win._on_worker_event({"event": "result", "operation": operation, "data": result_data})
                            self.assertNotEqual(win.library_status_label.property("statusKind"), "error")
                            self.assertNotIn("File not found", win.library_status_label.text())
                        finally:
                            win._worker = None
                            win._active_operation = None
                            win._set_busy(False)

            # #7: _reveal_target follows latest extraction or newly loaded recording
            ext_folder = self.tmp_dir / "ext_reveal_dir"
            ext_folder.mkdir(exist_ok=True)
            win._on_worker_event(
                {
                    "event": "result",
                    "operation": "extract_stems",
                    "data": {"output_dir": str(ext_folder), "extracted_stems": []},
                }
            )
            self.assertEqual(win._reveal_target, (ext_folder, False))
            with mock.patch.object(win, "_dispatch_async"):
                win.load_wav(drop_wv)
            self.assertEqual(win._reveal_target, (ext_folder, False))
            win._on_worker_event(
                {
                    "event": "result",
                    "operation": "inspect_wav",
                    "data": {"source_path": str(drop_wv.resolve()), "stereo_pairs": []},
                }
            )
            self.assertEqual(win._reveal_target, (drop_wv.resolve(), True))
        finally:
            try:
                if win is not None:
                    win.close()
                    app.processEvents()
                    self.assertIsNone(win._worker)
            finally:
                poll_patch.stop()
                startup_patch.stop()

        import signal

        from PyQt6.QtCore import QTimer

        with (
            mock.patch.object(app_mod.StlipSevenFieldWindow, "_run_startup_tasks", lambda _self: None),
            mock.patch.object(app_mod.StlipSevenFieldWindow, "_poll_tp7_status_if_idle", lambda _self: None),
        ):
            QTimer.singleShot(20, lambda: signal.raise_signal(signal.SIGINT))
            sigint_rc = app_mod.run_ui_app(theme="white", compact=False)
        self.assertEqual(sigint_rc, 130)

        # Cocoa turns launch arguments into FileOpen events unless Qt can see them in QApplication.arguments().
        cocoa_argv_script = """
import sys
sys.argv = ["stlipseven", "ui"]
from stlipseven.ui import app as app_mod
class _StopLaunch(Exception):
    pass
captured = []
def _stop_launch(**kwargs):
    captured.append(app_mod.QApplication.instance().arguments())
    raise _StopLaunch
app_mod.StlipSevenFieldWindow = _stop_launch
try:
    app_mod.run_ui_app()
except _StopLaunch:
    pass
assert captured == [sys.argv], (captured, sys.argv)
"""
        cocoa_argv = subprocess.run(
            [sys.executable, "-c", cocoa_argv_script],
            capture_output=True,
            text=True,
            env={**os.environ, "QT_QPA_PLATFORM": "offscreen", "STLIPSEVEN_NO_CONFIG": "1"},
            timeout=30,
            check=False,
        )
        self.assertEqual(cocoa_argv.returncode, 0, cocoa_argv.stderr)

        # Persistent UI configuration across window close & re-creation + last_browse_dir fallback
        ui_cfg_path = self.tmp_dir / "ui_persist_config.json"
        browse_sub = self.tmp_dir / "browsed_recordings"
        browse_sub.mkdir()
        browsed_wav = browse_sub / "take01.wav"
        generate_demo_tp7_wav(browsed_wav, duration_seconds=0.5, active_pairs=(1,))
        persisted_out = self.tmp_dir / "persisted_out"
        persisted_bkp = self.tmp_dir / "persisted_bkp"

        with (
            mock.patch.dict(os.environ, {"STLIPSEVEN_CONFIG": str(ui_cfg_path)}, clear=False),
            mock.patch.object(app_mod.StlipSevenFieldWindow, "_run_startup_tasks", lambda _self: None),
            mock.patch.object(app_mod.StlipSevenFieldWindow, "_poll_tp7_status_if_idle", lambda _self: None),
        ):
            w1 = app_mod.StlipSevenFieldWindow()
            w1._usb_poll_timer.stop()
            w1.toggle_theme()  # white -> black
            w1.output_dir_edit.setText(str(persisted_out))
            w1.library_dir_edit.setText(str(persisted_bkp))
            w1.toggle_details_view()  # False -> True
            w1.delete_source_btn.setChecked(True)  # transient — must NOT persist
            w1._align_grid = False
            w1._warp_clips = True
            w1._set_daw("logic")
            with (
                mock.patch(
                    "stlipseven.ui.app.QFileDialog.getOpenFileName",
                    return_value=(str(browsed_wav), ""),
                ),
                mock.patch.object(w1, "_dispatch_async"),
            ):
                w1._browse_wav_file()
            self.assertEqual(w1._last_browse_dir, browse_sub)
            w1.close()
            app.processEvents()
            self.assertTrue(ui_cfg_path.is_file())

            # Re-open fresh window with no args: settings & last_browse_dir restored, wav_path & delete_source NOT persisted
            w2 = app_mod.StlipSevenFieldWindow()
            w2._usb_poll_timer.stop()
            try:
                self.assertIsNone(w2._current_wav_path)
                self.assertEqual(w2._palette.name, "black")
                self.assertEqual(w2.output_dir_edit.text(), str(persisted_out))
                self.assertEqual(w2.library_dir_edit.text(), str(persisted_bkp))
                self.assertTrue(w2._tp7_extended_view)
                self.assertFalse(w2._align_grid)
                self.assertTrue(w2._warp_clips)
                self.assertFalse(w2.delete_source_btn.isChecked())
                self.assertEqual(w2._daw, "logic")

                restored_browse_starts: list[str] = []
                with mock.patch(
                    "stlipseven.ui.app.QFileDialog.getOpenFileName",
                    side_effect=lambda *_a, **_kw: (restored_browse_starts.append(_a[2]) or ("", "")),
                ):
                    w2._browse_wav_file()
                self.assertEqual(restored_browse_starts, [str(browse_sub)])

                # #5: opening a one-off wav_path does not overwrite saved library_dir
                w_cli = app_mod.StlipSevenFieldWindow(wav_path=str(browsed_wav))
                w_cli._usb_poll_timer.stop()
                try:
                    self.assertEqual(w_cli._current_wav_path, browsed_wav)
                    self.assertEqual(w_cli._library_dir, persisted_bkp)
                    self.assertEqual(w_cli.library_dir_edit.text(), str(persisted_bkp))
                finally:
                    w_cli.close()
                    app.processEvents()
                self.assertEqual(json.loads(ui_cfg_path.read_text(encoding="utf-8"))["library_dir"], str(persisted_bkp))

                # If last_browse_dir is removed from disk, browsing falls back to Path.home()
                browsed_wav.unlink()
                browse_sub.rmdir()
                deleted_browse_starts: list[str] = []
                with mock.patch(
                    "stlipseven.ui.app.QFileDialog.getOpenFileName",
                    side_effect=lambda *_a, **_kw: (deleted_browse_starts.append(_a[2]) or ("", "")),
                ):
                    w2._browse_wav_file()
                self.assertEqual(deleted_browse_starts, [str(Path.home())])
            finally:
                w2.close()
                app.processEvents()

        reconv_wav = self.tmp_dir / "reconv_song.wav"
        reconv_out = self.tmp_dir / "reconv_out"
        generate_demo_tp7_wav(reconv_wav, duration_seconds=1.5, active_pairs=(1, 2, 3))
        res_first = create_projects_from_wav(
            ProjectConfig(
                source_wav=reconv_wav,
                output_dir=reconv_out,
                project_name="ReconvSong",
                daw="both",
            )
        )
        self.assertEqual(len(res_first.extracted_stems), 3)
        stems_dir = reconv_out / "ReconvSong Project" / "Samples" / "Imported"
        self.assertEqual(len(list(stems_dir.glob("*.wav"))), 3)

        generate_demo_tp7_wav(reconv_wav, duration_seconds=1.5, active_pairs=(1, 3))
        res_second = create_projects_from_wav(
            ProjectConfig(
                source_wav=reconv_wav,
                output_dir=reconv_out,
                project_name="ReconvSong",
                daw="both",
            )
        )
        self.assertEqual(len(res_second.extracted_stems), 2)
        self.assertEqual(len(list(stems_dir.glob("*.wav"))), 2)
        self.assertTrue(res_second.ableton_als_path and res_second.ableton_als_path.is_file())
        self.assertTrue(res_second.logic_bundle_path and res_second.logic_bundle_path.is_dir())

    def test_ui_semantic_tokens_contrast_and_preferences(self) -> None:
        """Semantic Field colors meet WCAG pairs and new preferences validate strictly."""
        from stlipseven.config import StlipSevenConfig
        from stlipseven.ui.icons import build_inspect_icon_svg
        from stlipseven.ui.theme import (
            FIELD_BLACK,
            FIELD_WHITE,
            build_stylesheet,
            contrast_ratio,
            readable_text_color,
        )

        for palette in (FIELD_WHITE, FIELD_BLACK):
            pairs = (
                (palette.ink, palette.surface, 4.5),
                (palette.blue, palette.surface, 3.0),
                (palette.muted_ink, palette.surface, 3.0),
                (palette.on_orange, palette.orange, 4.5),
                (palette.on_orange, palette.orange_button_hover, 4.5),
                (palette.on_orange, palette.orange_button_pressed, 4.5),
                (palette.on_green, palette.green, 4.5),
                (palette.on_blue, palette.blue, 4.5),
                (palette.on_blue, palette.blue_button_hover, 4.5),
                (palette.on_blue, palette.blue_button_pressed, 4.5),
                (palette.info_ink, palette.surface, 4.5),
                (palette.success_ink, palette.surface, 4.5),
                (palette.warning_ink, palette.surface, 4.5),
                (palette.archive_ink, palette.surface, 4.5),
                (palette.error_ink, palette.surface, 4.5),
                (palette.success_ink, palette.meter_well, 3.0),
                (palette.warning_ink, palette.meter_well, 3.0),
                (palette.archive_ink, palette.meter_well, 3.0),
                (palette.error_ink, palette.meter_well, 3.0),
                (palette.oled_info, palette.oled_bg, 4.5),
                (palette.oled_error, palette.oled_bg, 4.5),
            )
            for foreground, background, minimum in pairs:
                self.assertGreaterEqual(
                    contrast_ratio(foreground, background),
                    minimum,
                    f"{palette.name}: {foreground} on {background}",
                )
            self.assertEqual(readable_text_color(palette.orange), palette.on_orange)
            self.assertEqual(readable_text_color(palette.green), palette.on_green)
            self.assertEqual(readable_text_color(palette.blue), palette.on_blue)
            scaled_qss = build_stylesheet(palette, font_scale=2.0)
            self.assertIn("font-size: 22px", scaled_qss)
            self.assertIn("font-size: 20px", scaled_qss)
            self.assertIn("width: 24px", scaled_qss)
            self.assertIn("QPushButton#FieldInlineInspect", scaled_qss)
            self.assertIn("QPushButton:focus", scaled_qss)
            self.assertIn(f"outline-color: {palette.blue}", scaled_qss)
            self.assertIn("outline-width: 4px", scaled_qss)
            self.assertIn("outline-offset: 4px", scaled_qss)
            svg = build_inspect_icon_svg(palette)
            self.assertEqual(svg.count("<path"), 5)
            self.assertNotIn("<circle", svg)
            self.assertIn('stroke-linecap="square"', svg)
            self.assertIn('d="M12 3 V21"', svg)
            self.assertEqual(svg.count(f'stroke="{palette.ink}"'), 2)
            self.assertEqual(svg.count(f'stroke="{palette.blue}"'), 3)
            self.assertNotIn("<text", svg)
            disabled_svg = build_inspect_icon_svg(
                palette, ink=palette.muted_ink, accent=palette.muted_ink
            )
            self.assertEqual(disabled_svg.count(f'stroke="{palette.muted_ink}"'), 5)

        cfg = StlipSevenConfig.from_dict(
            {"text_scale": 1.5, "window_width": 1200, "window_height": 800}
        )
        self.assertEqual(cfg.text_scale, 1.5)
        self.assertEqual((cfg.window_width, cfg.window_height), (1200, 800))
        self.assertEqual(StlipSevenConfig.from_dict(cfg.to_dict()), cfg)
        for invalid in (True, 1.3, "2.0", None):
            self.assertEqual(StlipSevenConfig.from_dict({"text_scale": invalid}).text_scale, 1.0)
        for invalid in (True, 1200.5, -1, 20000, "1200", None):
            cfg = StlipSevenConfig.from_dict({"window_width": invalid, "window_height": invalid})
            self.assertEqual((cfg.window_width, cfg.window_height), (0, 0))

    def test_ui_zz_accessibility_motion_scaling_and_debounce_regressions(self) -> None:
        """Live Qt regressions for accessible names, motion, scaling, and coalesced updates."""
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication

        from stlipseven.ui import app as app_mod, widgets as widgets_mod
        from stlipseven.ui.widgets import get_field_font_scale, set_field_font_scale

        app = QApplication.instance() or QApplication([])
        app.setStyle("Fusion")
        previous_quit_on_last_window = app.quitOnLastWindowClosed()
        app.setQuitOnLastWindowClosed(False)

        class _LegacyStyleHints:
            pass

        class _LegacyApplication:
            def styleHints(self) -> _LegacyStyleHints:
                return _LegacyStyleHints()

        with mock.patch.object(widgets_mod.QApplication, "instance", return_value=_LegacyApplication()):
            self.assertIsNone(widgets_mod.get_motion_preference_hints())
            self.assertFalse(widgets_mod.reduce_motion_enabled())

        cfg_path = self.tmp_dir / "ui-regression-config.json"
        with (
            mock.patch.dict(os.environ, {"STLIPSEVEN_CONFIG": str(cfg_path)}, clear=False),
            mock.patch.object(app_mod.StlipSevenFieldWindow, "_run_startup_tasks", lambda _self: None),
            mock.patch.object(app_mod.StlipSevenFieldWindow, "_poll_tp7_status_if_idle", lambda _self: None),
        ):
            win = app_mod.StlipSevenFieldWindow(theme="white", compact=True)
            win._usb_poll_timer.stop()
            try:
                win.show()
                app.processEvents()
                self.assertTrue(win.font_cycle_btn.isVisible())
                self.assertTrue(win.theme_toggle_btn.isVisible())
                self.assertTrue(win.text_scale_selector.isVisible())
                self.assertEqual(len(win._fallback_shortcuts), 3)
                self.assertTrue(all(shortcut.isEnabled() for shortcut in win._fallback_shortcuts))

                try:
                    content_minimum = (
                        win._mixer_deck.layout().minimumSize().height()
                        + 2 * win._mixer_deck.frameWidth()
                    )
                    self.assertGreaterEqual(win._mixer_deck.minimumHeight(), content_minimum)
                finally:
                    win.set_compact(False)
                    app.processEvents()

                self.assertEqual(win.library_filter_edit.accessibleName(), "Filter recordings and archives")
                self.assertEqual(win.threshold_slider.accessibleName(), "Silence gate threshold in dBFS")
                self.assertIs(win.threshold_title.buddy(), win.threshold_slider)
                self.assertEqual(win.browser_table.accessibleName(), "Recordings and archives")
                tempo = win.meter_strips[0].tempo_button
                self.assertEqual(tempo.accessibleName(), "Tempo anchor Track 1")
                self.assertGreaterEqual(tempo.width(), 24)
                self.assertGreaterEqual(tempo.height(), 24)
                win.oled.set_stage("ACCESSIBLE TEST STATUS")
                win.oled.grab()
                self.assertEqual(win.oled.stage_label.text(), "ACCESSIBLE TEST STATUS")
                self.assertIn("ACCESSIBLE TEST STATUS", win.oled.accessibleDescription())
                long_stage = ("LONG STAGE STATUS " * 20).strip()
                win.oled.set_stage(long_stage)
                win.oled.grab()
                from PyQt6.QtGui import QFontMetrics

                stage_label = win.oled.stage_label
                stage_metrics = QFontMetrics(stage_label.font())
                self.assertNotEqual(stage_label.text(), long_stage)
                self.assertLessEqual(
                    stage_metrics.horizontalAdvance(stage_label.text()),
                    stage_label.width(),
                )
                self.assertIn(long_stage, stage_label.accessibleDescription())
                win.meter_strips[0].meter_canvas.set_levels(-6.0, -9.0, -70.0)
                self.assertIn("Left -6.0 dBFS", win.meter_strips[0].meter_canvas.accessibleDescription())

                win._source_mode = "library"
                win.usb_status_label.setText("USB: NO TP-7")
                win._usb_poll_timer.start()
                for expected_interval in (6000, 12000, 24000, 30000, 30000):
                    win._sync_usb_poll_interval(after_poll=True)
                    self.assertEqual(win._usb_poll_timer.interval(), expected_interval)
                win.usb_status_label.setText("TP-7 MIDI")
                win._sync_usb_poll_interval(after_poll=True)
                self.assertFalse(win._usb_poll_timer.isActive())
                self.assertEqual(win._usb_absent_poll_count, 0)
                win._source_mode = "tp7"
                win._usb_poll_timer.start()
                win._sync_usb_poll_interval(after_poll=True)
                self.assertEqual(win._usb_poll_timer.interval(), 3000)
                self.assertEqual(win._usb_absent_poll_count, 0)
                win._source_mode = "library"
                win._usb_poll_timer.stop()

                from PyQt6.QtGui import QResizeEvent

                win._tp7_files = [{"file_id": 1}]
                with mock.patch.object(win, "_resize_browser_table_columns") as resize_columns:
                    win.resizeEvent(QResizeEvent(win.size(), win.size()))
                    resize_columns.assert_not_called()
                    win._tp7_resize_timer.timeout.emit()
                    resize_columns.assert_called_once()
                win._tp7_files = []

                with (
                    mock.patch("stlipseven.ui.widgets.reduce_motion_enabled", return_value=True),
                    mock.patch("stlipseven.ui.app.reduce_motion_enabled", return_value=True),
                ):
                    win._active_operation = "tp7_backup"
                    win._set_busy(True)
                    self.assertFalse(win.tp7_mini_reel._timer.isActive())
                    self.assertFalse(win.oled._pulse_timer.isActive())
                    self.assertFalse(win._led_blink_timer.isActive())
                    win._set_busy(False)

                with (
                    mock.patch.object(win, "_reapply_in_memory") as reapply,
                    mock.patch.object(win, "_save_preferences") as save,
                ):
                    win._on_threshold_changed(-60)
                    win._on_threshold_changed(-55)
                    reapply.assert_not_called()
                    save.assert_not_called()
                    win._threshold_apply_timer.stop()
                    win._threshold_apply_timer.timeout.emit()
                    reapply.assert_called_once()
                    save.assert_called_once()

                win._library_items = [
                    {"path": "/tmp/a.mka", "name": "a.mka", "format": "mka"},
                    {"path": "/tmp/b.tp7", "name": "b.tp7", "format": "flac"},
                ]
                win._set_source_mode("library", trigger_scan=False)
                win.library_filter_edit.setText("b.tp7")
                self.assertEqual(win.browser_table.rowCount(), 2)  # debounce pending
                win._library_filter_timer.timeout.emit()
                self.assertEqual(win.browser_table.rowCount(), 1)
                win.browser_table.setFocus()
                win.browser_table.selectRow(0)
                win._edit_command("copy")
                self.assertIn("b.tp7", QApplication.clipboard().text())

                with mock.patch.object(win.oled, "set_progress", wraps=win.oled.set_progress) as progress:
                    win._on_worker_event({"event": "progress", "operation": "tp7_pull", "overall_fraction": 0.1})
                    win._on_worker_event({"event": "progress", "operation": "tp7_pull", "overall_fraction": 0.2})
                    progress.assert_not_called()
                    win._progress_update_timer.timeout.emit()
                    progress.assert_called_once_with(0.2)
                    win._on_worker_event({"event": "progress", "operation": "tp7_pull", "overall_fraction": 1.0})
                    self.assertEqual(progress.call_count, 2)
                    progress.assert_called_with(1.0)

                with mock.patch.object(win, "_progress_update_timer") as timer:
                    timer.isActive.side_effect = [False, True]
                    win._on_worker_event({"event": "progress", "operation": "tp7_pull", "overall_fraction": 0.1})
                    win._on_worker_event({"event": "progress", "operation": "tp7_pull", "overall_fraction": 0.2})
                    timer.start.assert_called_once()
                win._progress_update_timer.stop()
                win._pending_progress_payload = None

                win.batch_repack_format_selector.activated.emit(win.batch_repack_format_selector.findData("wv"))
                win.text_scale_selector.activated.emit(win.text_scale_selector.findData(2.0))
                self.assertEqual(get_field_font_scale(), 2.0)
                self.assertEqual(win.text_scale_selector.currentData(), 2.0)
                self.assertEqual(win.batch_repack_format_selector.width(), win._scale_metric(72))
                self.assertEqual(win.oled.minimumHeight(), 124)
                self.assertGreaterEqual(win.meter_strips[0].tempo_button.height(), 48)
                self.assertIn("font-size: 22px", win.styleSheet())
                self.assertEqual(json.loads(cfg_path.read_text(encoding="utf-8"))["text_scale"], 2.0)
                win.set_text_scale(1.0)
                self.assertEqual(win.text_scale_selector.currentData(), 1.0)

                win._setup_macos_menubar(force=True)
                self.assertTrue(win.text_scale_selector.isHidden())
                self.assertTrue(all(not shortcut.isEnabled() for shortcut in win._fallback_shortcuts))
                menu_titles = [action.text() for action in win.menuBar().actions()]
                self.assertIn("Edit", menu_titles)
                self.assertIn("Actions", menu_titles)
                self.assertIn("Help", menu_titles)
                view_action = next(action for action in win.menuBar().actions() if action.text() == "View")
                self.assertIn("Appearance", [action.text() for action in view_action.menu().actions()])
                win.apply_theme("system")
                self.assertEqual(win._theme_preference, "system")
                self.assertTrue(win._theme_actions["system"].isChecked())
                family, badge = win._font_choices[0]
                win.apply_font_family(family, label=badge)
                saved_appearance = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertEqual(saved_appearance["theme"], "system")
                self.assertEqual(saved_appearance["font_family"], family)
                win.apply_theme("white")
                win.activateWindow()
                win.library_filter_edit.setFocus()
                app.processEvents()
                win.library_filter_edit.setText("abc")
                win._edit_command("selectAll")
                self.assertEqual(win.library_filter_edit.selectedText(), "abc")
                win._edit_command("cut")
                self.assertEqual(win.library_filter_edit.text(), "")
                win.library_filter_edit.setText("abc")
                win.library_filter_edit.selectAll()
                win._sync_edit_actions()
                self.assertTrue(win._edit_actions["copy"].isEnabled())

                path_a = str(self.tmp_dir / "critique_a.wav")
                path_b = str(self.tmp_dir / "critique_b.wav")
                win._library_items = [
                    {"path": path_a, "name": "critique_a.wav", "format": "wav"},
                    {"path": path_b, "name": "critique_b.wav", "format": "wav"},
                ]
                win._set_source_mode("library", trigger_scan=False)
                win.library_filter_edit.clear()
                win._populate_library_table()
                from PyQt6.QtCore import Qt

                with mock.patch.object(win, "load_wav") as load:
                    win.browser_table.selectRow(0)
                    app.processEvents()
                    load.assert_not_called()
                    inline_inspect = win.browser_inline_inspect_btn
                    self.assertFalse(inline_inspect.isHidden())
                    self.assertTrue(inline_inspect.isEnabled())
                    self.assertEqual(inline_inspect.focusPolicy(), Qt.FocusPolicy.NoFocus)
                    self.assertEqual(inline_inspect.text(), "")
                    self.assertFalse(inline_inspect.icon().isNull())
                    self.assertEqual(inline_inspect.accessibleName(), "Inspect selected recording")
                    self.assertIn("Library", inline_inspect.accessibleDescription())
                    self.assertEqual(inline_inspect.width(), win._scale_metric(18))
                    self.assertEqual(inline_inspect.height(), win._scale_metric(18))
                    self.assertEqual(inline_inspect.iconSize().width(), win._scale_metric(14))
                    self.assertEqual(inline_inspect.iconSize().height(), win._scale_metric(14))
                    row_rect = win.browser_table.visualRect(win.browser_table.model().index(0, 0))
                    self.assertLessEqual(abs(inline_inspect.geometry().center().y() - row_rect.center().y()), 1)
                    self.assertTrue(win.browser_table.viewport().rect().contains(inline_inspect.geometry()))
                    recording_left = win.browser_table.columnViewportPosition(1)
                    recording_right = recording_left + win.browser_table.columnWidth(1)
                    self.assertGreaterEqual(inline_inspect.x(), recording_left)
                    self.assertLessEqual(inline_inspect.x() + inline_inspect.width(), recording_right)
                    win._set_busy(True)
                    self.assertFalse(inline_inspect.isEnabled())
                    inline_inspect.click()
                    win._on_browser_inline_inspect_clicked()
                    win._on_browser_double_clicked(win.browser_table.model().index(0, 0))
                    load.assert_not_called()
                    win._quiet_status_poll = True
                    win._set_busy(True)
                    self.assertTrue(inline_inspect.isEnabled())
                    win._on_browser_inline_inspect_clicked()
                    load.assert_called_once_with(path_a)
                    load.reset_mock()
                    win._quiet_status_poll = False
                    win._set_busy(False)
                    self.assertTrue(inline_inspect.isEnabled())
                    inline_inspect.click()
                    load.assert_called_once_with(path_a)
                    load.reset_mock()
                    win._on_browser_double_clicked(win.browser_table.model().index(0, 0))
                    load.assert_called_once_with(path_a)
                win._set_busy(True)
                with (
                    mock.patch.object(app_mod, "resolve_backup_path") as resolve,
                    mock.patch.object(win, "_dispatch_async") as dispatch,
                    mock.patch.object(win.oled, "set_stage") as set_stage,
                ):
                    win.load_wav(path_a)
                    resolve.assert_not_called()
                    dispatch.assert_not_called()
                    set_stage.assert_not_called()
                win._set_busy(False)
                win.browser_table.clearSelection()
                app.processEvents()
                self.assertTrue(inline_inspect.isHidden())
                win.browser_table.selectRow(0)
                from PyQt6.QtCore import QItemSelectionModel

                selection_model = win.browser_table.selectionModel()
                selection_model.select(
                    win.browser_table.model().index(1, 0),
                    QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows,
                )
                app.processEvents()
                self.assertTrue(inline_inspect.isHidden())
                win.browser_table.setFocus()
                app.processEvents()
                self.assertTrue(win._edit_actions["copy"].isEnabled())
                win._edit_actions["copy"].trigger()
                self.assertIn("critique_a.wav", QApplication.clipboard().text())
                self.assertIn("critique_b.wav", QApplication.clipboard().text())
                win.browser_table.clearSelection()
                app.processEvents()
                self.assertFalse(win._edit_actions["copy"].isEnabled())
                win.browser_table.selectRow(0)

                previous_mode = win._source_mode
                previous_tp7_files = list(win._tp7_files)
                previous_extended = win._tp7_extended_view
                try:
                    win._tp7_files = [
                        {
                            "file_id": 42,
                            "display_path": "remote_take.wav",
                            "filename": "remote_take.wav",
                            "size_bytes": 128,
                        }
                    ]
                    win._tp7_extended_view = True
                    win._set_source_mode("tp7", trigger_scan=False)
                    win.browser_table.selectRow(0)
                    app.processEvents()
                    self.assertFalse(inline_inspect.isHidden())
                    recording_col = 2 if win._tp7_extended_view else 1
                    recording_left = win.browser_table.columnViewportPosition(recording_col)
                    recording_right = recording_left + win.browser_table.columnWidth(recording_col)
                    self.assertGreaterEqual(inline_inspect.x(), recording_left)
                    self.assertLessEqual(inline_inspect.x() + inline_inspect.width(), recording_right)
                    with mock.patch.object(win, "_dispatch_async") as dispatch:
                        inline_inspect.click()
                        self.assertEqual(dispatch.call_args[0][0], "tp7_inspect")
                        self.assertEqual(dispatch.call_args[0][1]["selector"], "42")
                        dispatch.reset_mock()
                        preview_action = win._primary_actions["preview"]
                        self.assertTrue(preview_action.isEnabled())
                        preview_action.trigger()
                        self.assertEqual(dispatch.call_args[0][0], "tp7_inspect")
                        self.assertEqual(dispatch.call_args[0][1]["selector"], "42")
                finally:
                    win._tp7_files = previous_tp7_files
                    win._tp7_extended_view = previous_extended
                    win._set_source_mode(previous_mode, trigger_scan=False)
                    win.browser_table.selectRow(0)
                    app.processEvents()

                win._analysis_data = {"source_path": path_a}
                with (
                    mock.patch.object(win, "_dispatch_async") as dispatch,
                    mock.patch.object(win._controller, "dispatch") as sync_dispatch,
                ):
                    win._reapply_in_memory()
                    self.assertEqual(dispatch.call_args[0][0], "reapply_analysis")
                    sync_dispatch.assert_not_called()
                win._busy = True
                win._active_operation = "extract_stems"
                win._queued_reapply = None
                win._dispatch_async("reapply_analysis", {"threshold_db": -60.0})
                self.assertIsNotNone(win._queued_reapply)
                win._queued_reapply = None
                win._active_operation = None
                win._busy = False
                win._set_busy(False)

                win._busy = True
                win._active_operation = "tp7_backup"
                win._cancel_requested = False
                with mock.patch.object(win, "stop_current_operation") as stop:
                    win._on_library_scan_or_stop_clicked()
                    stop.assert_not_called()
                with mock.patch.object(win._controller, "cancel_current") as cancel:
                    win.stop_current_operation()
                    cancel.assert_called_once()
                self.assertTrue(win._cancel_requested)
                self.assertEqual(
                    win.library_scan_btn.text(),
                    "RESCAN" if win._library_items else "SCAN",
                )
                self.assertFalse(win.library_scan_btn.isEnabled())
                self.assertEqual(win.library_scan_btn.variant, "blue")
                self.assertEqual(win.scan_tp7_btn.text(), "STOPPING…")
                self.assertTrue(win.scan_tp7_btn.isEnabled())
                self.assertEqual(win.scan_tp7_btn.variant, "orange")
                win._active_operation = None
                win._set_busy(False)
                self.assertFalse(win._cancel_requested)

                class _FinishedWorker:
                    def isRunning(self) -> bool:
                        return False

                win._busy = True
                win._worker = _FinishedWorker()  # type: ignore[assignment]
                with mock.patch.object(win._controller, "cancel_current") as cancel:
                    win.stop_current_operation()
                    cancel.assert_not_called()
                self.assertFalse(win._cancel_requested)
                win._worker = None
                win._controller._cancel_event.set()
                win._queued_command = None
                win._queued_reapply = None
                win._quit_after_worker = False
                win._on_worker_finished()
                self.assertFalse(win._controller._cancel_event.is_set())

                win.delete_source_btn.setChecked(True)
                with (
                    mock.patch.object(win, "_confirm_delete_originals", return_value=False),
                    mock.patch.object(win, "_dispatch_async") as dispatch,
                ):
                    win.repack_selected_library_items()
                    dispatch.assert_not_called()
                with (
                    mock.patch.object(win, "_confirm_delete_originals", return_value=True),
                    mock.patch.object(win, "_dispatch_async") as dispatch,
                ):
                    win.repack_selected_library_items()
                    self.assertTrue(dispatch.call_args[0][1]["delete_source"])
                win.delete_source_btn.setChecked(False)
                win._on_delete_source_toggled()

                self.assertIsInstance(win._batch_retry, app_mod.BatchRetryState)
                errors = [
                    {"path": path_a, "error": "bad source"},
                    {"path": path_b, "error": "tool missing"},
                ]
                win._remember_batch_errors("batch_repack", {"errors": errors, "error_count": 2})
                self.assertTrue(win.review_failures_btn.isVisible())
                self.assertIn("REVIEW FAILURES (2)", win.review_failures_btn.text())
                win._batch_retry.params["batch_repack"] = {
                    "paths": [path_a, path_b, str(self.tmp_dir / "success.wav")],
                    "to_format": "wv",
                    "delete_source": False,
                }
                with mock.patch.object(win, "_dispatch_async") as dispatch:
                    win._retry_failed_batch()
                    self.assertEqual(dispatch.call_args[0][1]["paths"], [path_a, path_b])
                    self.assertEqual(dispatch.call_args[0][1]["to_format"], "wv")
                win._batch_retry.operation = None
                win._batch_retry.errors.clear()
                win.review_failures_btn.setVisible(False)

                with mock.patch.object(win, "load_wav") as load:
                    win._busy = True
                    win._quiet_status_poll = False
                    win._worker = None
                    win._quit_after_worker = False
                    win._queued_command = None
                    win._queued_reapply = None
                    win._pending_load_wav = None
                    win._handle_operation_result("tp7_pull", {"local_path": path_a})
                    load.assert_not_called()
                    self.assertEqual(win._pending_load_wav, Path(path_a))
                    win._on_worker_finished()
                    load.assert_called_once_with(path_a)
                    self.assertFalse(win._busy)
                    self.assertIsNone(win._pending_load_wav)

                win._busy = True
                win._active_operation = "tp7_backup"
                win._worker = object()  # type: ignore[assignment]
                win._quitting = False
                win._quit_after_worker = False
                with (
                    mock.patch.object(win, "_confirm_write_quit", return_value=True),
                    mock.patch.object(win, "stop_current_operation") as stop,
                    mock.patch.object(app, "quit") as quit_app,
                ):
                    win._request_quit()
                    stop.assert_called_once()
                    quit_app.assert_not_called()
                self.assertTrue(win._quitting)
                self.assertTrue(win._quit_after_worker)
                win._worker = None
                win._active_operation = None
                win._busy = False
                win._quitting = False
                win._quit_after_worker = False
                win._set_busy(False)

                from PyQt6.QtCore import Qt

                win.set_compact(True)
                app.processEvents()
                self.assertEqual(win._body_splitter.orientation(), Qt.Orientation.Vertical)
                self.assertIs(win._body_splitter.widget(0), win._source_deck)
                self.assertIs(win._body_splitter.widget(1), win._mixer_scroll)
                self.assertGreater(win._body_splitter.handleWidth(), 0)
                self.assertIn("Drag", win._body_splitter.accessibleDescription())
                split_sizes = win._body_splitter.sizes()
                self.assertGreaterEqual(split_sizes[0], split_sizes[1])
                self.assertGreaterEqual(win._mixer_deck.height(), win._mixer_deck.minimumSizeHint().height())
                self.assertGreater(win._mixer_scroll.verticalScrollBar().maximum(), 0)
                win.set_compact(False)
                app.processEvents()
                self.assertEqual(win._body_splitter.orientation(), Qt.Orientation.Horizontal)
                self.assertEqual(win._body_splitter.handleWidth(), 0)
                self.assertIn("fixed-width", win._body_splitter.accessibleDescription())
                self.assertEqual(win._mixer_deck.minimumWidth(), win._mixer_deck.maximumWidth())

                win._set_reveal_target(self.tmp_dir, False)
                self.assertTrue(win.destination_label.isVisible())
                self.assertIn("OUT:", win.destination_label.text())
                win._library_items = []
                win.library_filter_edit.clear()
                win._populate_library_table()
                self.assertIn("No recordings yet", win.library_status_label.text())
                win._library_items = [{"path": path_a, "name": "critique_a.wav", "format": "wav"}]
                win.library_filter_edit.setText("no-match")
                win._populate_library_table()
                self.assertIn("No recordings match", win.library_status_label.text())
                self.assertTrue(win.library_filter_clear_btn.isEnabled())
                win._source_deck._set_drag_active(True)
                self.assertTrue(win._source_deck.property("dragActive"))
                win._source_deck._set_drag_active(False)
                self.assertEqual(app_mod._format_size_compact(512), "512 B")
                self.assertEqual(app_mod._format_size_compact(2048), "2.0 KB")
                self.assertEqual(app_mod._format_size_compact(3 * 1024**3), "3.0 GB")
                self.assertEqual(app_mod._format_size_compact(5 * 1024**4), "5.0 TB")
                self.assertEqual(app_mod._format_size_compact(int(3468.5 * 1024**2)), "3.4 GB")
                win._apply_tp7_list({
                    "files": [],
                    "storage": {"total_bytes": 1024**3, "free_bytes": 512 * 1024**2},
                })
                self.assertIn("(512.0 MB FREE)", win.tp7_device_label.text())

                win._user_resized = True
                win.resize(1234, 700)
                app.processEvents()
                expected_size = win.size()
                win._set_source_mode("tp7", trigger_scan=False)
                app.processEvents()
                self.assertEqual(win.size(), expected_size)
                win._save_preferences()
                saved = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertEqual((saved["window_width"], saved["window_height"]), (expected_size.width(), expected_size.height()))
            finally:
                win._shutdown_worker()
                win.close()
                app.processEvents()
                app.setQuitOnLastWindowClosed(previous_quit_on_last_window)
                set_field_font_scale(1.0)

    def test_publish_no_clobber_link_fallback_and_rename_failure(self) -> None:
        """Existing target fires the caller's factory; hard-link fallback publishes;
        fallback rename failure raises BackupError chaining the OSError, never raw."""
        staged = self.tmp_dir / "staged.bin"
        target = self.tmp_dir / "target.bin"

        def factory(p: Path) -> BackupError:
            return BackupError(f"refusing to overwrite: {p}")

        def no_hard_link() -> mock._patch:
            return mock.patch(
                "stlipseven.backup.os.link",
                side_effect=OSError(errno.EPERM, "Operation not permitted"),
            )

        # Existing target: the caller's error factory fires, target untouched.
        staged.write_bytes(b"payload")
        target.write_bytes(b"precious")
        with self.assertRaisesRegex(BackupError, "refusing to overwrite"):
            publish_no_clobber(staged, target, factory)
        self.assertEqual(target.read_bytes(), b"precious")
        target.unlink()

        # No hard-link support (os.link fails, target absent): fallback rename publishes.
        staged.write_bytes(b"payload")
        with no_hard_link():
            publish_no_clobber(staged, target, factory)
        self.assertEqual(target.read_bytes(), b"payload")
        target.unlink()

        # Fallback rename itself fails (backup.py calls os.replace directly, so
        # this seam holds on every supported Python): BackupError chaining the
        # EXDEV OSError, staged left intact, target never created.
        staged.write_bytes(b"payload")
        with (
            no_hard_link(),
            mock.patch(
                "stlipseven.backup.os.replace",
                side_effect=OSError(errno.EXDEV, "Cross-device link"),
            ),
        ):
            with self.assertRaises(BackupError) as ctx:
                publish_no_clobber(staged, target, factory)
        self.assertIn("Failed to publish", str(ctx.exception))
        self.assertIsInstance(ctx.exception.__cause__, OSError)
        self.assertEqual(ctx.exception.__cause__.errno, errno.EXDEV)
        self.assertFalse(target.exists())
        self.assertEqual(staged.read_bytes(), b"payload")

    def test_backup_tp7_flac_and_bit_exact_restore_pcm_and_float(self) -> None:
        """Backup 16/24/32-bit PCM & 32-bit IEEE float WAVs to .tp7/ and restore bit-identically."""
        bkp_root = self.tmp_dir / "backups"

        # 1. 24-bit / 48 kHz 12-ch WAV with 3 active pairs & 3 pure digital-zero pairs
        wav_24 = generate_demo_tp7_wav(
            self.tmp_dir / "Session_24bit.wav",
            duration_seconds=1.0,
            sample_rate=48000,
            bit_depth=24,
            active_pairs=(1, 3, 5),
            noise_floor_pairs=(),
            use_extensible_header=True,
            include_cues=True,
        )
        res_24 = backup_wav_file(
            wav_24,
            bkp_root,
            backup_format="flac",
            profile="opxy",
            track_names={3: "TX-6 Synths"},
        )
        self.assertEqual(res_24.backup_format, "flac")
        self.assertFalse(res_24.skipped)
        self.assertEqual(res_24.active_pair_count, 3)
        self.assertGreater(res_24.savings_percent, 40.0)
        self.assertTrue((res_24.backup_path / "manifest.json").is_file())
        manifest_24 = json.loads((res_24.backup_path / "manifest.json").read_text(encoding="utf-8"))
        encoded_files_24 = [p["flac_filename"] for p in manifest_24["stereo_pairs"] if p["flac_filename"]]
        self.assertEqual(len(encoded_files_24), 3)

        # Incremental skip without force, overwrite with force=True
        res_24_skip = backup_wav_file(wav_24, bkp_root, backup_format="flac")
        self.assertTrue(res_24_skip.skipped)
        res_24_force = backup_wav_file(wav_24, bkp_root, backup_format="flac", force=True)
        self.assertFalse(res_24_force.skipped)

        restored_24_res = restore_backup(res_24.backup_path, output_path=self.tmp_dir / "restored_24.wav")
        self.assertEqual(restored_24_res.restored_wav_path.read_bytes(), wav_24.read_bytes())

        # 2. 16-bit / 48 kHz 12-ch WAV with noise-floor pair backed up using include_silent=True
        wav_16 = generate_demo_tp7_wav(
            self.tmp_dir / "Session_16bit.wav",
            duration_seconds=0.8,
            sample_rate=48000,
            bit_depth=16,
            active_pairs=(1, 4),
            noise_floor_pairs=(2,),
            include_cues=True,
        )
        res_16 = backup_wav_file(wav_16, bkp_root, backup_format="flac", include_silent=True)
        manifest_16 = json.loads((res_16.backup_path / "manifest.json").read_text(encoding="utf-8"))
        encoded_16 = [p["flac_filename"] for p in manifest_16["stereo_pairs"] if p["flac_filename"]]
        self.assertEqual(len(encoded_16), 6)
        restored_16_res = restore_backup(res_16.backup_path, output_path=self.tmp_dir / "restored_16.wav")
        self.assertEqual(restored_16_res.restored_wav_path.read_bytes(), wav_16.read_bytes())

        # 3. 32-bit PCM 12-ch WAV
        wav_32 = generate_demo_tp7_wav(
            self.tmp_dir / "Session_32pcm.wav",
            duration_seconds=0.5,
            sample_rate=48000,
            bit_depth=32,
            active_pairs=(1, 6),
            noise_floor_pairs=(),
        )
        res_32 = backup_wav_file(wav_32, bkp_root, backup_format="flac")
        restored_32_res = restore_backup(res_32.backup_path, output_path=self.tmp_dir / "restored_32.wav")
        self.assertEqual(restored_32_res.restored_wav_path.read_bytes(), wav_32.read_bytes())

        # 4. 32-bit IEEE Float 6-ch WAV (uses .wav.xz lossless fallback)
        sr_f = 48000
        n_frames_f = sr_f // 2
        n_ch_f = 6
        wav_f32 = self.tmp_dir / "Session_float32.wav"
        data_bytes_f = n_frames_f * n_ch_f * 4
        riff_size_f = 36 + data_bytes_f
        hdr_f = struct.pack(
            "<4sI4s4sIHHIIHH4sI",
            b"RIFF",
            riff_size_f,
            b"WAVE",
            b"fmt ",
            16,
            3,  # IEEE_FLOAT
            n_ch_f,
            sr_f,
            sr_f * n_ch_f * 4,
            n_ch_f * 4,
            32,
            b"data",
            data_bytes_f,
        )
        buf_f = bytearray(data_bytes_f)
        for i in range(n_frames_f):
            val = 0.25 * math.sin(2.0 * math.pi * 220.0 * (i / sr_f))
            # Pair 1 (ch 0, 1) active; Pair 2 & 3 digital zero
            struct.pack_into("<ff", buf_f, i * n_ch_f * 4, val, -val)
        wav_f32.write_bytes(hdr_f + bytes(buf_f))

        res_f32 = backup_wav_file(wav_f32, bkp_root, backup_format="flac")
        manifest_f32 = json.loads((res_f32.backup_path / "manifest.json").read_text(encoding="utf-8"))
        stem_f32 = next(p["flac_filename"] for p in manifest_f32["stereo_pairs"] if p["flac_filename"])
        self.assertTrue(str(stem_f32).endswith(".wav.xz"))
        restored_f32_res = restore_backup(res_f32.backup_path, output_path=self.tmp_dir / "restored_f32.wav")
        self.assertEqual(restored_f32_res.restored_wav_path.read_bytes(), wav_f32.read_bytes())

    def test_backup_direct_inspect_convert_and_cli_roundtrip(self) -> None:
        """Verify CLI `backup`/`restore`/`inspect`/`convert` & directory skip from .tp7/."""
        import contextlib
        import io

        rec_dir = self.tmp_dir / "recordings"
        rec_dir.mkdir()
        wav_a = generate_demo_tp7_wav(
            rec_dir / "Jam_Alpha.wav",
            duration_seconds=1.5,
            sample_rate=48000,
            bit_depth=24,
            active_pairs=(1, 3),
            noise_floor_pairs=(),
            include_cues=True,
        )
        wav_b = generate_demo_tp7_wav(
            rec_dir / "sub" / "Jam_Beta.wav",
            duration_seconds=1.0,
            sample_rate=48000,
            bit_depth=24,
            active_pairs=(2,),
            noise_floor_pairs=(),
        )

        # CLI `backup` on directory skips any .tp7/ subfolders and outputs valid JSON
        out_dir = self.tmp_dir / "cli_backups"
        buf_bkp = io.StringIO()
        with contextlib.redirect_stdout(buf_bkp):
            rc = cli_main(
                ["backup", str(rec_dir), "-o", str(out_dir), "--profile", "opxy", "--format", "flac", "--json"]
            )
        self.assertEqual(rc, 0)
        bkp_json = json.loads(buf_bkp.getvalue())
        self.assertEqual(bkp_json["backed_up"], 2)
        self.assertEqual(bkp_json["skipped"], 0)
        alpha_tp7 = out_dir / "Jam_Alpha.tp7"
        beta_tp7 = out_dir / "sub" / "Jam_Beta.tp7"
        self.assertTrue((alpha_tp7 / "manifest.json").is_file())
        self.assertTrue((beta_tp7 / "manifest.json").is_file())

        # Direct analyze_tp7_wav and create_projects_from_wav via manifest.json resolve project_name cleanly
        analysis_tp7 = analyze_tp7_wav(alpha_tp7, profile="opxy")
        self.assertEqual([p.pair_index for p in analysis_tp7.active_pairs], [1, 3])
        self.assertEqual(len(analysis_tp7.cue_markers), 2)

        daw_out = self.tmp_dir / "daw_from_tp7"
        proj_res = create_projects_from_wav(
            ProjectConfig(
                source_wav=alpha_tp7 / "manifest.json",
                output_dir=daw_out,
                daw="both",
                align_grid=True,
            )
        )
        self.assertEqual(proj_res.project_name, "Jam_Alpha")
        self.assertIsNotNone(proj_res.ableton_als_path)
        assert proj_res.ableton_als_path is not None
        self.assertTrue(proj_res.ableton_als_path.is_file())
        self.assertIsNotNone(proj_res.logic_bundle_path)
        assert proj_res.logic_bundle_path is not None
        self.assertTrue(proj_res.logic_bundle_path.is_dir())

        # CLI `inspect` and `convert` on .tp7/ directory + `restore` back to bit-identical WAV
        buf_insp = io.StringIO()
        with contextlib.redirect_stdout(buf_insp):
            self.assertEqual(cli_main(["inspect", str(alpha_tp7), "--json"]), 0)
        insp_data = json.loads(buf_insp.getvalue())
        self.assertEqual(insp_data["active_pair_count"], 2)

        buf_conv = io.StringIO()
        with contextlib.redirect_stdout(buf_conv):
            self.assertEqual(
                cli_main(["convert", str(alpha_tp7), "-d", "ableton", "-o", str(self.tmp_dir / "cli_als"), "--json"]),
                0,
            )
        conv_data = json.loads(buf_conv.getvalue())
        self.assertTrue(Path(conv_data["ableton_als_path"]).is_file())

        restored_wav = self.tmp_dir / "restored_alpha.wav"
        buf_rest = io.StringIO()
        with contextlib.redirect_stdout(buf_rest):
            self.assertEqual(cli_main(["restore", str(alpha_tp7), "-o", str(restored_wav), "--json"]), 0)
        rest_data = json.loads(buf_rest.getvalue())
        self.assertEqual(Path(rest_data["restored_wav_path"]).read_bytes(), wav_a.read_bytes())
        self.assertTrue(wav_b.is_file())

        # Completions include backup & restore subcommands
        for shell in ("bash", "zsh", "fish"):
            buf_c = io.StringIO()
            with contextlib.redirect_stdout(buf_c):
                self.assertEqual(cli_main(["completions", shell]), 0)
            script = buf_c.getvalue()
            self.assertIn("backup", script)
            self.assertIn("restore", script)

    def test_tp7_mtp_single_session_backup_and_wavpack_errors(self) -> None:
        """Verify single-session TP-7 MTP batch backup, incremental skip, --flat, and WavPack behavior."""
        src_1 = generate_demo_tp7_wav(
            self.tmp_dir / "src_1.wav",
            duration_seconds=0.6,
            sample_rate=48000,
            bit_depth=16,
            active_pairs=(1,),
            noise_floor_pairs=(),
        )
        src_2 = generate_demo_tp7_wav(
            self.tmp_dir / "src_2.wav",
            duration_seconds=0.6,
            sample_rate=48000,
            bit_depth=16,
            active_pairs=(2,),
            noise_floor_pairs=(),
        )
        f1 = TP7DeviceFile(
            file_id=10,
            filename="2026-01-29_100000_jam1.wav",
            size_bytes=src_1.stat().st_size,
            folder_path="recordings",
        )
        f2 = TP7DeviceFile(
            file_id=11,
            filename="2026-01-29_110000_jam2.wav",
            size_bytes=src_2.stat().st_size,
            folder_path="recordings/live",
        )
        payloads = {10: src_1.read_bytes(), 11: src_2.read_bytes()}

        state = {"opens": 0, "releases": 0, "downloads": 0}

        class _FakeLib:
            def LIBMTP_Release_Device(self, _dev: object) -> None:
                state["releases"] += 1

        fake_lib = _FakeLib()

        def _fake_open(_lib: object) -> object:
            state["opens"] += 1
            return object()

        def _fake_dl(_lib: object, _dev: object, tp7_file: TP7DeviceFile, dl_dir: Path, **_kw: object) -> Path:
            state["downloads"] += 1
            dst = dl_dir / tp7_file.filename
            dst.write_bytes(payloads[tp7_file.file_id])
            return dst

        dest = self.tmp_dir / "tp7_archives"
        with (
            mock.patch("stlipseven.mtp._load_libmtp", return_value=fake_lib),
            mock.patch("stlipseven.mtp._open_libmtp_device", side_effect=_fake_open),
            mock.patch("stlipseven.mtp._list_wav_files_via_lib", return_value=[f1, f2]),
            mock.patch("stlipseven.mtp._download_tp7_file_in_session", side_effect=_fake_dl),
        ):
            results_1 = backup_tp7_recordings(dest, selector="all")
            self.assertEqual(len(results_1), 2)
            self.assertEqual(state["opens"], 1)
            self.assertEqual(state["releases"], 1)
            self.assertEqual(state["downloads"], 2)
            self.assertTrue((dest / "2026-01-29_100000_jam1.tp7" / "manifest.json").is_file())
            self.assertTrue((dest / "live" / "2026-01-29_110000_jam2.tp7" / "manifest.json").is_file())

            # Second pass increments opens=2, releases=2, but downloads stays 2 (both skipped!)
            results_2 = backup_tp7_recordings(dest, selector="all")
            self.assertTrue(all(r.skipped for r in results_2))
            self.assertEqual(state["opens"], 2)
            self.assertEqual(state["releases"], 2)
            self.assertEqual(state["downloads"], 2)

            # Force + flat mode writes directly in `dest/` and re-downloads both
            results_3 = backup_tp7_recordings(dest, selector="all", preserve_subfolders=False, force=True)
            self.assertFalse(any(r.skipped for r in results_3))
            self.assertEqual(state["downloads"], 4)
            self.assertTrue((dest / "2026-01-29_110000_jam2.tp7" / "manifest.json").is_file())

            # Comma-separated multi-ID selection runs in a single MTP session preserving order
            self.assertEqual([f.file_id for f in select_tp7_files([f1, f2], "11,10")], [11, 10])
            results_multi = backup_tp7_recordings(dest, selector="10,11", force=True)
            self.assertEqual(len(results_multi), 2)
            self.assertEqual(state["opens"], 4)
            self.assertEqual(state["releases"], 4)
            self.assertEqual(state["downloads"], 6)

        # WavPack missing binary raises actionable BackupError; mocked binary roundtrips
        with mock.patch("stlipseven.backup.find_audio_binary", return_value=None):
            with self.assertRaises(BackupError) as ctx:
                backup_wav_file(src_1, self.tmp_dir / "wv_out", backup_format="wv")
            self.assertIn("brew install wavpack", str(ctx.exception))

        def _fake_wv_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            bin_name = Path(cmd[0]).name
            if bin_name == "wavpack":
                self.assertIn("-h", cmd)
                self.assertIn("-x1", cmd)
                out_p = Path(cmd[cmd.index("-o") + 1])
                in_p = Path(cmd[cmd.index("-o") - 1])
                out_p.write_bytes(b"wvpkFAKE" + in_p.read_bytes())
            elif bin_name == "wvunpack":
                out_p = Path(cmd[cmd.index("-o") + 1])
                in_p = Path(cmd[cmd.index("-o") - 1])
                out_p.write_bytes(in_p.read_bytes()[8:])
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            mock.patch("stlipseven.backup.find_audio_binary", side_effect=lambda name: f"/opt/homebrew/bin/{name}"),
            mock.patch("stlipseven.backup.subprocess.run", side_effect=_fake_wv_run),
        ):
            wv_res = backup_wav_file(src_1, self.tmp_dir / "wv_out", backup_format="wv")
            self.assertEqual(wv_res.backup_format, "wv")
            self.assertTrue(wv_res.backup_path.is_file())
            wv_analysis = analyze_tp7_wav(wv_res.backup_path)
            self.assertEqual(wv_analysis.source_path, wv_res.backup_path)
            wv_rest = restore_backup(wv_res.backup_path, output_path=self.tmp_dir / "wv_restored.wav")
            self.assertEqual(wv_rest.restored_wav_path.read_bytes(), src_1.read_bytes())

    def test_ui_controller_and_widgets_backup_restore(self) -> None:
        """Exercise UIController backup_wav/restore_backup/tp7_backup + BackupError + UI buttons."""
        from stlipseven.ui.controller import UIController

        wav = generate_demo_tp7_wav(
            self.tmp_dir / "UI_Backup_Test.wav",
            duration_seconds=1.0,
            sample_rate=48000,
            bit_depth=16,
            active_pairs=(1, 3),
            noise_floor_pairs=(),
        )
        ctrl = UIController()
        bkp_dir = self.tmp_dir / "ui_backups"

        events_bkp: list[dict[str, object]] = []
        res_ev = ctrl.dispatch(
            {"operation": "backup_wav", "params": {"wav_path": str(wav), "output_dir": str(bkp_dir)}, "request_id": "b1"},
            on_event=events_bkp.append,
        )
        self.assertEqual(res_ev["event"], "result", res_ev)
        tp7_bkp_path = Path(str(res_ev["data"]["backup_path"]))
        self.assertTrue((tp7_bkp_path / "manifest.json").is_file())
        self.assertTrue(any(ev.get("stage") == "backup" for ev in events_bkp if ev.get("event") == "stage"))

        # Inspect & reapply_analysis on .tp7/ directory (tests .exists() instead of .is_file())
        insp_ev = ctrl.dispatch({"operation": "inspect_wav", "params": {"wav_path": str(tp7_bkp_path)}, "request_id": "i1"})
        self.assertEqual(insp_ev["event"], "result")
        reapply_ev = ctrl.dispatch(
            {"operation": "reapply_analysis", "params": {"profile": "opxy", "tempo_track": 3}, "request_id": "r1"}
        )
        self.assertEqual(reapply_ev["event"], "result")
        self.assertEqual(reapply_ev["data"]["tempo_pair_index"], 3)

        # Restore via UIController
        restored_out = self.tmp_dir / "ui_restored.wav"
        rest_ev = ctrl.dispatch(
            {
                "operation": "restore_backup",
                "params": {"backup_path": str(tp7_bkp_path), "output_path": str(restored_out)},
                "request_id": "rs1",
            }
        )
        self.assertEqual(rest_ev["event"], "result")
        self.assertEqual(restored_out.read_bytes(), wav.read_bytes())

        # BackupError maps cleanly to BACKUP_ERROR
        err_ev = ctrl.dispatch(
            {"operation": "restore_backup", "params": {"backup_path": str(self.tmp_dir / "not_a_backup.bin")}, "request_id": "e1"}
        )
        self.assertEqual(err_ev["event"], "error")
        self.assertEqual(err_ev["code"], "BACKUP_ERROR")

        # tp7_backup aggregates BackupResult items cleanly
        fake_res = BackupResult(
            source_label="2026-01-29_jam.wav",
            backup_path=tp7_bkp_path,
            backup_format="flac",
            original_size_bytes=1000,
            compressed_size_bytes=400,
            active_pair_count=2,
            total_pair_count=6,
            skipped=False,
        )
        with mock.patch("stlipseven.mtp.backup_tp7_recordings", return_value=[fake_res]):
            tp7_bkp_ev = ctrl.dispatch(
                {"operation": "tp7_backup", "params": {"output_dir": str(bkp_dir), "selector": "all"}, "request_id": "t1"}
            )
        self.assertEqual(tp7_bkp_ev["event"], "result")
        self.assertEqual(tp7_bkp_ev["data"]["backed_up"], 1)
        self.assertEqual(tp7_bkp_ev["data"]["savings_percent"], 60.0)

    def test_macos_app_bundle_and_install_cli(self) -> None:
        import os
        import plistlib
        import sys

        from stlipseven.cli import build_parser, main as cli_main
        from stlipseven.macos_app import (
            APP_BUNDLE_NAME,
            APP_NAME,
            build_info_plist,
            install_macos_app,
            uninstall_macos_app,
        )

        plist_bytes = build_info_plist(version="1.2.3")
        plist = plistlib.loads(plist_bytes)
        self.assertEqual(plist["CFBundleExecutable"], APP_NAME)
        self.assertEqual(plist["CFBundleIconFile"], "stlipseven.icns")
        self.assertEqual(plist["CFBundleIdentifier"], "com.stlipseven.field")
        self.assertEqual(plist["CFBundleShortVersionString"], "1.2.3")
        doc_exts = {
            ext
            for doc in plist["CFBundleDocumentTypes"]
            for ext in doc.get("CFBundleTypeExtensions", [])
        }
        self.assertTrue({"wav", "tp7", "wv"}.issubset(doc_exts))

        apps_dir = self.tmp_dir / "Applications"
        bundle = install_macos_app(apps_dir, sign=False)
        self.assertEqual(bundle, apps_dir.resolve() / APP_BUNDLE_NAME)
        self.assertTrue((bundle / "Contents" / "Info.plist").is_file())
        self.assertTrue((bundle / "Contents" / "PkgInfo").is_file())
        self.assertTrue((bundle / "Contents" / "Resources" / "stlipseven.icns").is_file())
        launcher = bundle / "Contents" / "MacOS" / APP_NAME
        self.assertTrue(launcher.is_file())
        self.assertTrue(os.access(launcher, os.X_OK))

        # Idempotent reinstall & uninstall
        bundle2 = install_macos_app(apps_dir, sign=False)
        self.assertEqual(bundle2, bundle)
        self.assertTrue(uninstall_macos_app(apps_dir))
        self.assertFalse(bundle.exists())
        self.assertFalse(uninstall_macos_app(apps_dir))

        # CLI `install-app` parser & handler
        parser = build_parser()
        parsed = parser.parse_args(["install-app", "--dest", str(apps_dir)])
        self.assertEqual(parsed.command, "install-app")
        self.assertEqual(parsed.dest, str(apps_dir))

        if sys.platform == "darwin":
            rc = cli_main(["install-app", "--dest", str(apps_dir)])
            self.assertEqual(rc, 0)
            self.assertTrue((apps_dir / APP_BUNDLE_NAME).is_dir())
            rc_rm = cli_main(["install-app", "--dest", str(apps_dir), "--uninstall"])
            self.assertEqual(rc_rm, 0)
            self.assertFalse((apps_dir / APP_BUNDLE_NAME).exists())


    def test_mka_attachment_scan_without_mkvtoolnix(self) -> None:
        """The stdlib EBML scan reads the manifest attachment from hand-built Matroska bytes."""

        def el(eid: bytes, payload: bytes) -> bytes:
            return eid + bytes([0x80 | len(payload)]) + payload if len(payload) < 0x7F else self.fail("too big")

        manifest = b'{"hello": 1}'
        attached = el(b"\x46\x6e", b"manifest.json") + el(b"\x46\x5c", manifest)
        attachments = el(b"\x19\x41\xa4\x69", el(b"\x61\xa7", attached))
        info = el(b"\x15\x49\xa9\x66", b"\x00")
        segment_body = info + attachments
        data = (
            el(b"\x1a\x45\xdf\xa3", el(b"\x42\x82", b"matroska"))
            + b"\x18\x53\x80\x67"
            + bytes([0x80 | len(segment_body)])
            + segment_body
        )
        good = self.tmp_dir / "hand.mka"
        good.write_bytes(data)
        self.assertEqual(_read_mka_attachment(good), manifest)
        self.assertEqual(resolve_backup_path(good), (good.resolve(), "mka"))

        no_att = self.tmp_dir / "none.mka"
        no_att.write_bytes(data.replace(b"\x19\x41\xa4\x69", b"\xec\x80\x80\x80"))
        self.assertIsNone(_read_mka_attachment(no_att))
        bad = self.tmp_dir / "bad.mka"
        bad.write_bytes(b"not matroska")
        self.assertIsNone(_read_mka_attachment(bad))
        with self.assertRaises(BackupError):
            load_analysis_from_tp7_backup(bad)

    @unittest.skipUnless(is_mka_supported(), "MKVToolNix (mkvmerge/mkvextract) not installed")
    def test_mka_backup_restore_convert_roundtrip(self) -> None:
        """`.mka` backups are single files, bit-exact on restore, skippable, and convertible directly."""
        import hashlib

        def sha(path: Path) -> str:
            return hashlib.sha256(Path(path).read_bytes()).hexdigest()

        for name, kwargs in (
            ("m24", {"bit_depth": 24}),
            ("m32", {"bit_depth": 32}),
            ("m6ch96k", {"sample_rate": 96000, "num_channels": 6}),
        ):
            wav = generate_demo_tp7_wav(self.tmp_dir / f"{name}.wav", duration_seconds=1.0, **kwargs)
            res = backup_wav_file(wav, self.tmp_dir / "mka_out", backup_format="mka", include_silent=True)
            self.assertEqual(res.backup_format, "mka")
            self.assertTrue(res.backup_path.is_file())
            self.assertEqual(res.backup_path.suffix, ".mka")
            self.assertFalse(list(res.backup_path.parent.glob(".*")))  # no staging leftovers

            again = backup_wav_file(wav, self.tmp_dir / "mka_out", backup_format="mka", include_silent=True)
            self.assertTrue(again.skipped)
            # Issue #24: re-backing up with different settings over an existing target
            # refuses unless force is passed (no silent overwrite of a non-matching backup).
            with self.assertRaises(BackupError):
                backup_wav_file(wav, self.tmp_dir / "mka_out", backup_format="mka")
            res = backup_wav_file(wav, self.tmp_dir / "mka_out", backup_format="mka", include_silent=True, force=True)

            restored = restore_backup(res.backup_path, self.tmp_dir / f"{name}_restored.wav")
            self.assertEqual(restored.backup_format, "mka")
            self.assertEqual(sha(wav), sha(restored.restored_wav_path))

            analysis = analyze_tp7_wav(res.backup_path)
            self.assertEqual(analysis.source_path, res.backup_path)
            stems = extract_stems_from_tp7_backup(
                res.backup_path, analysis, self.tmp_dir / f"{name}_stems", include_silent=True
            )
            self.assertEqual(len(stems), len(analysis.stereo_pairs))
            for pair in stems:
                self.assertTrue(pair.stem_path is not None and pair.stem_path.is_file())

        # Truncated/mismatched track count is rejected on stem access.
        manifest_only = backup_wav_file(
            self.tmp_dir / "m24.wav", self.tmp_dir / "mka_out2", backup_format="mka", force=True
        )
        with mock.patch("stlipseven.backup._load_mka_manifest") as fake_manifest:
            fake_manifest.return_value = {
                "num_channels": 12, "sample_rate": 48000, "bit_depth": 24, "num_frames": 1,
                "stereo_pairs": [
                    {"pair_index": i, "left_channel": 2 * i - 1, "right_channel": 2 * i, "flac_filename": f"p{i}.flac"}
                    for i in range(1, 7)
                ],
            }
            with self.assertRaises(BackupError):
                restore_backup(manifest_only.backup_path, self.tmp_dir / "never.wav")

        # All-silent recordings fall back to a stem-less `.tp7/` bundle (Matroska needs a track).
        silent = generate_demo_tp7_wav(
            self.tmp_dir / "silent.wav", duration_seconds=0.5, active_pairs=(), noise_floor_pairs=()
        )
        sil_res = backup_wav_file(silent, self.tmp_dir / "mka_out3", backup_format="mka")
        self.assertEqual(sil_res.backup_format, "flac")
        self.assertTrue((sil_res.backup_path / "manifest.json").is_file())

        # CLI default format follows tool availability, `--format mka` and direct inspect/convert work.
        wav = generate_demo_tp7_wav(self.tmp_dir / "cli_take.wav", duration_seconds=1.0)
        cli_out = self.tmp_dir / "cli_mka"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["backup", str(wav), "-o", str(cli_out), "--format", "mka", "--no-config", "--json"])
        self.assertEqual(rc, 0)
        self.assertTrue((cli_out / "cli_take.mka").is_file())
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["inspect", str(cli_out / "cli_take.mka"), "--json"])
        self.assertEqual(rc, 0)

    def test_backup_no_clobber_refusal_skip_and_force(self) -> None:
        """Issue #24: backup skips valid matching targets, refuses foreign ones, --force overrides."""
        wav = generate_demo_tp7_wav(self.tmp_dir / "nc_wav.wav", duration_seconds=1.0, active_pairs=(1,))
        out = self.tmp_dir / "nc_out"
        rc, out_txt, err = _run_cli_session(["backup", str(wav), "-o", str(out), "--no-config", "--json"])
        self.assertEqual(rc, 0, err)
        target = Path(json.loads(out_txt)["backup_path"])
        self.assertTrue(target.exists())

        # Valid matching target: skip preserved (incremental re-runs keep working).
        rc, out_txt, err = _run_cli_session(["backup", str(wav), "-o", str(out), "--no-config", "--json"])
        self.assertEqual(rc, 0, err)
        self.assertTrue(json.loads(out_txt)["skipped"])

        # Foreign content at the target path: refused, target untouched.
        ext = target.suffix
        foreign_dir = self.tmp_dir / "nc_foreign"
        foreign_dir.mkdir()
        foreign = foreign_dir / f"nc_wav{ext}"
        if ext == ".tp7":
            foreign.mkdir()
            (foreign / "junk.bin").write_bytes(b"junk")
        else:
            foreign.write_bytes(b"NOT A BACKUP")
        rc, _, err = _run_cli_session(["backup", str(wav), "-o", str(foreign_dir), "--no-config"])
        self.assertEqual(rc, 1)
        self.assertIn("Refusing to overwrite", err)
        if ext == ".tp7":
            self.assertEqual(sorted(p.name for p in foreign.iterdir()), ["junk.bin"])
        else:
            self.assertEqual(foreign.read_bytes(), b"NOT A BACKUP")

        # --force overrides; the result is a valid matching backup (a re-run then skips).
        rc, _, err = _run_cli_session(["backup", str(wav), "-o", str(foreign_dir), "--no-config", "--force"])
        self.assertEqual(rc, 0, err)
        rc, out_txt, err = _run_cli_session(["backup", str(wav), "-o", str(foreign_dir), "--no-config", "--json"])
        self.assertEqual(rc, 0, err)
        self.assertTrue(json.loads(out_txt)["skipped"])

    def test_backup_refuses_session_archive_at_target_path(self) -> None:
        """Issue #24: a session archive sitting at the legacy backup target is never silently overwritten."""
        if not is_mka_supported():
            self.skipTest("MKVToolNix not available")
        root = self.tmp_dir / "nc_x8"
        self._make_valid_x8_project(root)
        sess_out = self.tmp_dir / "nc_sess"
        rc, _, err = _run_cli_session(["session", "create", str(root), "-o", str(sess_out), "--yes", "--no-config"])
        self.assertEqual(rc, 0, err)
        archive = sess_out / "260924_0038.mka"
        self.assertTrue(archive.is_file())
        before = _file_sha256(archive)

        # A legacy backup whose target path collides with the session archive refuses.
        wav = generate_demo_tp7_wav(self.tmp_dir / "260924_0038.wav", duration_seconds=1.0, active_pairs=(1,))
        rc, _, err = _run_cli_session(["backup", str(wav), "-o", str(sess_out), "--format", "mka", "--no-config"])
        self.assertEqual(rc, 1)
        self.assertIn("Refusing to overwrite", err)
        self.assertEqual(_file_sha256(archive), before)

        # The session archive is untouched and still inspects as a session archive.
        rc, out_txt, _ = _run_cli_session(["inspect", str(archive), "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(json.loads(out_txt)["manifest"]["tracks"]), 3)

    def test_restore_no_clobber_refusal_and_force(self) -> None:
        """Issue #24: restore refuses to overwrite an existing output file unless --force."""
        wav = generate_demo_tp7_wav(self.tmp_dir / "rs_wav.wav", duration_seconds=1.0, active_pairs=(1,))
        out = self.tmp_dir / "rs_out"
        # --include-silent archives every pair so the roundtrip stays whole-file bit-exact
        # (with the default, non-active pairs are re-created as digital zeros on restore).
        rc, out_txt, err = _run_cli_session(["backup", str(wav), "-o", str(out), "--no-config", "--include-silent", "--json"])
        self.assertEqual(rc, 0, err)
        backup_path = Path(json.loads(out_txt)["backup_path"])

        # Fresh explicit target: succeeds, bit-identical to the source.
        restored = self.tmp_dir / "rs_restored.wav"
        rc, _, err = _run_cli_session(["restore", str(backup_path), "-o", str(restored)])
        self.assertEqual(rc, 0, err)
        self.assertEqual(_file_sha256(wav), _file_sha256(restored))

        # Existing explicit target: refused, file untouched.
        before = _file_sha256(restored)
        rc, _, err = _run_cli_session(["restore", str(backup_path), "-o", str(restored)])
        self.assertEqual(rc, 1)
        self.assertIn("Refusing to overwrite", err)
        self.assertEqual(_file_sha256(restored), before)

        # --force overrides.
        rc, _, err = _run_cli_session(["restore", str(backup_path), "-o", str(restored), "--force"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(_file_sha256(wav), _file_sha256(restored))

        # Default next-to-archive target: the first restore creates it, the second refuses.
        rc, _, err = _run_cli_session(["restore", str(backup_path)])
        self.assertEqual(rc, 0, err)
        default_target = backup_path.parent / "rs_wav.wav"
        self.assertTrue(default_target.is_file())
        before = _file_sha256(default_target)
        rc, _, err = _run_cli_session(["restore", str(backup_path)])
        self.assertEqual(rc, 1)
        self.assertIn("Refusing to overwrite", err)
        self.assertEqual(_file_sha256(default_target), before)

    def test_repack_no_clobber_refusal_and_force(self) -> None:
        """Issue #24: repack skips valid targets, refuses invalid ones, --force overrides."""
        wav = generate_demo_tp7_wav(self.tmp_dir / "rp_wav.wav", duration_seconds=1.0, active_pairs=(1,))
        out = self.tmp_dir / "rp_out"
        rc, out_txt, err = _run_cli_session(["backup", str(wav), "-o", str(out), "--no-config", "--json"])
        self.assertEqual(rc, 0, err)
        backed_up = json.loads(out_txt)
        backup_path = Path(backed_up["backup_path"])
        to_fmt = "flac" if backed_up["backup_format"] == "mka" else "mka"

        repack_out = self.tmp_dir / "rp_repack"
        rc, out_txt, err = _run_cli_session(["repack", str(backup_path), "--to", to_fmt, "-o", str(repack_out), "--json"])
        self.assertEqual(rc, 0, err)
        target = Path(json.loads(out_txt)["target_path"])
        self.assertTrue(target.exists())

        # Valid target: skip preserved.
        rc, out_txt, err = _run_cli_session(["repack", str(backup_path), "--to", to_fmt, "-o", str(repack_out), "--json"])
        self.assertEqual(rc, 0, err)
        self.assertTrue(json.loads(out_txt)["skipped"])

        # Foreign target: refused, untouched.
        ext = target.suffix
        foreign_dir = self.tmp_dir / "rp_foreign"
        foreign_dir.mkdir()
        foreign = foreign_dir / f"rp_wav{ext}"
        if ext == ".tp7":
            foreign.mkdir()
            (foreign / "junk.bin").write_bytes(b"junk")
        else:
            foreign.write_bytes(b"NOT A REPACK")
        rc, _, err = _run_cli_session(["repack", str(backup_path), "--to", to_fmt, "-o", str(foreign_dir)])
        self.assertEqual(rc, 1)
        self.assertIn("Refusing to overwrite", err)
        self.assertTrue(foreign.exists())

        # --force overrides and produces a valid target (a re-run then skips).
        rc, _, err = _run_cli_session(["repack", str(backup_path), "--to", to_fmt, "-o", str(foreign_dir), "--force"])
        self.assertEqual(rc, 0, err)
        rc, out_txt, err = _run_cli_session(["repack", str(backup_path), "--to", to_fmt, "-o", str(foreign_dir), "--json"])
        self.assertEqual(rc, 0, err)
        self.assertTrue(json.loads(out_txt)["skipped"])

    def test_mka_backup_requires_mkvtoolnix(self) -> None:
        wav = generate_demo_tp7_wav(self.tmp_dir / "need_tools.wav", duration_seconds=0.5)
        with mock.patch("stlipseven.backup.find_audio_binary", return_value=None):
            self.assertFalse(is_mka_supported())
            self.assertEqual(default_backup_format(), "flac")
            with self.assertRaises(BackupError):
                backup_wav_file(wav, self.tmp_dir / "x", backup_format="mka")

    @unittest.skipUnless(is_mka_supported(), "mkvmerge/mkvextract not installed")
    def test_repack_tp7_mka_fast_path_and_float_xz_roundtrip(self) -> None:
        import hashlib

        from stlipseven import collect_repack_sources, repack_backup

        wav = generate_demo_tp7_wav(self.tmp_dir / "fast_take.wav", duration_seconds=0.5, active_pairs=(1, 3))
        orig_sha = hashlib.sha256(wav.read_bytes()).hexdigest()

        bkp = backup_wav_file(wav, self.tmp_dir / "bkp", backup_format="flac", include_silent=True)
        res_mka = repack_backup(bkp.backup_path, "mka", self.tmp_dir / "mka_out")
        self.assertTrue(res_mka.fast_path)
        self.assertFalse(res_mka.skipped)
        self.assertTrue(res_mka.target_path.is_file())

        res_tp7 = repack_backup(res_mka.target_path, "flac", self.tmp_dir / "tp7_out")
        self.assertTrue(res_tp7.fast_path)
        self.assertTrue((res_tp7.target_path / "manifest.json").is_file())

        restored = restore_backup(res_tp7.target_path, self.tmp_dir / "restored.wav")
        self.assertEqual(hashlib.sha256(restored.restored_wav_path.read_bytes()).hexdigest(), orig_sha)

        # .wav.xz <-> raw .wav PCM stem fast-path using 24-bit PCM forced to .wav.xz
        with mock.patch("stlipseven.backup.find_audio_binary", return_value=None):
            bkp_xz = backup_wav_file(wav, self.tmp_dir / "xz_bkp", backup_format="flac", include_silent=True)
        xz_stems = list(bkp_xz.backup_path.glob("*.wav.xz"))
        self.assertGreater(len(xz_stems), 0)

        mka_xz = repack_backup(bkp_xz.backup_path, "mka", self.tmp_dir / "xz_mka")
        self.assertTrue(mka_xz.fast_path)
        tp7_xz = repack_backup(mka_xz.target_path, "flac", self.tmp_dir / "xz_tp7")
        self.assertTrue(tp7_xz.fast_path)
        self.assertGreater(len(list(tp7_xz.target_path.glob("*.wav.xz"))), 0)
        restored_xz = restore_backup(tp7_xz.target_path, self.tmp_dir / "xz_restored.wav")
        self.assertEqual(hashlib.sha256(restored_xz.restored_wav_path.read_bytes()).hexdigest(), orig_sha)
        self.assertGreater(len(collect_repack_sources(self.tmp_dir / "xz_tp7")), 0)

        # 32-bit IEEE float .tp7/ -> .mka raises BackupError and leaves source intact
        import struct
        import wave

        float_wav = self.tmp_dir / "float32_take.wav"
        n_frames = 2400
        n_ch = 6
        samples = [0.25 if (i % n_ch) in (0, 1) else 0.0 for i in range(n_frames * n_ch)]
        pcm_bytes = struct.pack(f"<{len(samples)}f", *samples)
        with wave.open(str(float_wav), "wb") as wf:
            wf.setnchannels(n_ch)
            wf.setsampwidth(4)
            wf.setframerate(48000)
            wf.writeframes(pcm_bytes)
        raw = bytearray(float_wav.read_bytes())
        raw[20:22] = struct.pack("<H", 3)
        float_wav.write_bytes(bytes(raw))

        bkp_f = backup_wav_file(float_wav, self.tmp_dir / "f_bkp", backup_format="flac")
        with self.assertRaises(BackupError):
            repack_backup(bkp_f.backup_path, "mka", self.tmp_dir / "f_mka", delete_source=True)
        self.assertTrue(bkp_f.backup_path.is_dir())

    def test_repack_wav_tp7_roundtrip_and_batch_delete_safety(self) -> None:
        from stlipseven import collect_repack_sources, repack_backup

        batch_dir = self.tmp_dir / "batch"
        nested_dir = batch_dir / "nested"
        nested_dir.mkdir(parents=True, exist_ok=True)
        # Create a .logicx dir that must be pruned
        (batch_dir / "Ignore.logicx").mkdir(parents=True, exist_ok=True)
        (batch_dir / "Ignore.logicx" / "dummy.wav").write_bytes(b"RIFF")

        wav1 = generate_demo_tp7_wav(batch_dir / "take1.wav", duration_seconds=0.4, active_pairs=(1,))
        wav2 = generate_demo_tp7_wav(nested_dir / "take2.wav", duration_seconds=0.4, active_pairs=(2,))

        # .wav -> .tp7/ -> .wav
        r_tp7 = repack_backup(wav1, "flac")
        self.assertFalse(r_tp7.fast_path)
        self.assertTrue((batch_dir / "take1.tp7" / "manifest.json").is_file())

        # Same-format skip never deletes source
        r_skip = repack_backup(r_tp7.target_path, "flac", delete_source=True)
        self.assertTrue(r_skip.skipped)
        self.assertFalse(r_skip.deleted_source)
        self.assertTrue(r_tp7.target_path.is_dir())

        # collect_repack_sources prunes .tp7/ inner stems and .logicx/
        found = collect_repack_sources(batch_dir)
        found_names = sorted(p.name for p, _ in found)
        self.assertEqual(found_names, ["take1.tp7", "take1.wav", "take2.wav"])

        # CLI batch repack --from flac --to wav --delete-source
        out_dir = self.tmp_dir / "batch_out"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main([
                "repack", str(batch_dir), "--from", "flac", "--to", "wav",
                "-o", str(out_dir), "--delete-source", "--force", "--json",
            ])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["repacked"], 1)
        self.assertEqual(payload["deleted"], 1)
        self.assertFalse((batch_dir / "take1.tp7").exists())
        self.assertTrue((out_dir / "take1.wav").is_file())
        self.assertTrue(wav2.is_file())

        # All-silent .tp7/ -> .mka raises BackupError and leaves source intact
        silent_wav = generate_demo_tp7_wav(self.tmp_dir / "silent.wav", duration_seconds=0.3, active_pairs=())
        silent_bkp = backup_wav_file(silent_wav, self.tmp_dir / "silent_bkp", backup_format="flac")
        if is_mka_supported():
            with self.assertRaises(BackupError):
                repack_backup(silent_bkp.backup_path, "mka", delete_source=True)
            self.assertTrue(silent_bkp.backup_path.is_dir())

    def test_repack_ui_controller_and_offscreen_widgets(self) -> None:
        from stlipseven.ui.controller import UIController

        wav = generate_demo_tp7_wav(self.tmp_dir / "ui_repack.wav", duration_seconds=0.4, active_pairs=(1,))
        ctrl = UIController()
        events: list[dict[str, object]] = []
        res_ev = ctrl.dispatch(
            {"operation": "repack_backup", "params": {"source_path": str(wav), "to_format": "flac"}},
            on_event=events.append,
        )
        self.assertEqual(res_ev["event"], "result", res_ev)
        self.assertEqual(res_ev["data"]["target_format"], "flac")
        self.assertTrue(Path(res_ev["data"]["target_path"]).is_dir())

    def test_archive_manager_import_isolation_extract_and_library_controller(self) -> None:
        """Primary imports exclude legacy DAW modules; scan_library, extract_stems, and batch ops work."""
        import subprocess
        import sys
        import time

        from stlipseven.core import scan_library_folder
        from stlipseven.ui.controller import UIController

        # 1. Subprocess check: importing stlipseven and stlipseven.core never loads ableton or logic
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, stlipseven, stlipseven.core; "
                "assert 'stlipseven.ableton' not in sys.modules; "
                "assert 'stlipseven.logic' not in sys.modules",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

        # 2. Library scan + extract_stems + batch_repack + batch_extract via UIController
        lib_dir = self.tmp_dir / "lib_scan"
        lib_dir.mkdir()
        wav = generate_demo_tp7_wav(lib_dir / "session_take.wav", duration_seconds=0.4, active_pairs=(1, 3))
        items = scan_library_folder(lib_dir)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].format, "wav")
        self.assertEqual(items[0].total_pairs, 6)

        import threading

        cancel_ev = threading.Event()
        cancel_ev.set()
        self.assertEqual(scan_library_folder(lib_dir, cancel_event=cancel_ev), [])

        ctrl = UIController()
        scan_ev = ctrl.dispatch({"operation": "scan_library", "params": {"library_dir": str(lib_dir)}})
        self.assertEqual(scan_ev["event"], "result", scan_ev)
        self.assertEqual(scan_ev["data"]["count"], 1)

        stems_out = self.tmp_dir / "stems_out"
        ext_ev = ctrl.dispatch(
            {
                "operation": "extract_stems",
                "params": {"source_path": str(wav), "output_dir": str(stems_out), "key": "A minor", "bpm": 124.0},
            }
        )
        self.assertEqual(ext_ev["event"], "result", ext_ev)
        sidecar_p = Path(ext_ev["data"]["sidecar_path"])
        self.assertTrue(sidecar_p.is_file())
        sidecar_data = json.loads(sidecar_p.read_text(encoding="utf-8"))
        self.assertEqual(sidecar_data["bpm"], 124.0)
        self.assertEqual(sidecar_data["key"], "A minor")
        self.assertEqual(len(sidecar_data["tracks"]), 2)

        batch_repack_ev = ctrl.dispatch(
            {"operation": "batch_repack", "params": {"paths": [str(wav)], "to_format": "flac"}}
        )
        self.assertEqual(batch_repack_ev["event"], "result", batch_repack_ev)
        self.assertEqual(batch_repack_ev["data"]["completed_count"], 1)
        self.assertEqual(batch_repack_ev["data"]["error_count"], 0)

        batch_ext_ev = ctrl.dispatch(
            {"operation": "batch_extract", "params": {"paths": [str(wav)], "output_dir": str(stems_out)}}
        )
        self.assertEqual(batch_ext_ev["event"], "result", batch_ext_ev)
        self.assertEqual(batch_ext_ev["data"]["completed_count"], 1)
        self.assertEqual(batch_ext_ev["data"]["error_count"], 0)

        # 3. In-place stem extraction safety (#1) & stem-folder pruning (#2)
        from stlipseven.backup import collect_repack_sources
        from stlipseven.core import extract_stems_with_sidecar

        inplace_lib = self.tmp_dir / "inplace_lib"
        jam_dir = inplace_lib / "Jam01"
        jam_dir.mkdir(parents=True)
        jam_wav = generate_demo_tp7_wav(jam_dir / "Jam01.wav", duration_seconds=0.4, active_pairs=(1, 3))
        sibling_wav = generate_demo_tp7_wav(jam_dir / "other.wav", duration_seconds=0.2, active_pairs=(1,))
        inplace_res = extract_stems_with_sidecar(jam_wav, output_dir=inplace_lib, threshold_db=-70.0)
        self.assertEqual(inplace_res.output_dir, (inplace_lib / "Jam01_stems").resolve())
        self.assertTrue(jam_wav.is_file())
        self.assertTrue(sibling_wav.is_file())

        # Re-extracting removes stale stems listed in stems.json while keeping unrelated .wav files
        unrelated_stem = inplace_res.output_dir / "keep_me.wav"
        unrelated_stem.write_bytes(b"keep")
        prior_stems = {p.stem_filename for p in inplace_res.extracted_stems}
        self.assertEqual(len(prior_stems), 2)
        reext_res = extract_stems_with_sidecar(
            jam_wav,
            output_dir=inplace_lib,
            threshold_db=-70.0,
            track_names={1: "RenamedOne"},
            include_silent=False,
        )
        self.assertTrue(unrelated_stem.is_file())
        self.assertTrue(jam_wav.is_file())
        new_stems = {p.stem_filename for p in reext_res.extracted_stems}
        for stale_name in prior_stems - new_stems:
            self.assertFalse((reext_res.output_dir / stale_name).exists())

        # Folders containing stems.json are pruned by collect_repack_sources & scan_library_folder
        repack_paths = {p.resolve() for p, _fmt in collect_repack_sources(inplace_lib)}
        self.assertIn(jam_wav.resolve(), repack_paths)
        self.assertIn(sibling_wav.resolve(), repack_paths)
        for stem_file in reext_res.output_dir.glob("*.wav"):
            self.assertNotIn(stem_file.resolve(), repack_paths)
        lib_paths = {it.path.resolve() for it in scan_library_folder(inplace_lib)}
        self.assertEqual(lib_paths, repack_paths)

        # 4. Manifest-backed .tp7/ & WavPack binary header scanning (#10)
        import struct

        tp7_item = next(it for it in scan_library_folder(lib_dir) if it.format == "flac")
        self.assertEqual(tp7_item.active_pairs, 2)
        self.assertEqual(tp7_item.total_pairs, 6)
        self.assertIsNotNone(tp7_item.bpm)
        self.assertTrue(bool(tp7_item.key))

        wv_file = lib_dir / "header_only.wv"
        # 32-byte wvpk header: total_samples=48000 @ offset 12, flags sr_idx=10 (48 kHz) @ offset 24
        wv_hdr = bytearray(32)
        wv_hdr[0:4] = b"wvpk"
        struct.pack_into("<I", wv_hdr, 12, 48000)
        struct.pack_into("<I", wv_hdr, 24, 10 << 23)
        wv_file.write_bytes(bytes(wv_hdr))
        wv_item = next(it for it in scan_library_folder(lib_dir) if it.path.name == "header_only.wv")
        self.assertEqual(wv_item.format, "wv")
        self.assertAlmostEqual(wv_item.duration_seconds or 0.0, 1.0, places=4)

        # 5. Single .wv decode during extract_stems_with_sidecar (#8)
        import shutil

        def _fake_decode(_src_wv: Path, dst_wav: Path) -> None:
            shutil.copy2(wav, dst_wav)

        with mock.patch("stlipseven.core.decode_wv_to_wav", side_effect=_fake_decode) as mock_dec:
            wv_ext = extract_stems_with_sidecar(wv_file, output_dir=self.tmp_dir / "wv_stems")
        self.assertEqual(mock_dec.call_count, 1)
        wv_sidecar = json.loads(wv_ext.sidecar_path.read_text(encoding="utf-8"))
        self.assertEqual(wv_sidecar["source"]["format"], "wv")

        # 6. Cooperative batch cancellation (#6)
        import types

        wav2 = generate_demo_tp7_wav(lib_dir / "session_take_2.wav", duration_seconds=0.3, active_pairs=(1,))
        repack_calls: list[str] = []

        def _cancelling_repack(**kwargs: object) -> object:
            repack_calls.append(str(kwargs["source_path"]))
            ctrl._cancel_event.set()
            return types.SimpleNamespace(to_dict=lambda: {"source_path": str(kwargs["source_path"])})

        with mock.patch("stlipseven.ui.controller.repack_backup", side_effect=_cancelling_repack):
            c_repack = ctrl.dispatch(
                {"operation": "batch_repack", "params": {"paths": [str(wav), str(wav2)], "to_format": "flac"}}
            )
        self.assertEqual(c_repack["event"], "result", c_repack)
        self.assertTrue(c_repack["data"]["cancelled"])
        self.assertEqual(len(repack_calls), 1)

        extract_calls: list[str] = []

        def _cancelling_extract(**kwargs: object) -> object:
            extract_calls.append(str(kwargs["source_path"]))
            ctrl._cancel_event.set()
            return types.SimpleNamespace(to_dict=lambda: {"source_path": str(kwargs["source_path"])})

        with mock.patch("stlipseven.ui.controller.extract_stems_with_sidecar", side_effect=_cancelling_extract):
            c_ext = ctrl.dispatch(
                {"operation": "batch_extract", "params": {"paths": [str(wav), str(wav2)], "output_dir": str(stems_out)}}
            )
        self.assertEqual(c_ext["event"], "result", c_ext)
        self.assertTrue(c_ext["data"]["cancelled"])
        self.assertEqual(len(extract_calls), 1)

        # Pre-cancelled work fails closed and cannot leak into the next dispatch.
        ctrl._cancel_event.set()
        pre_cancel = ctrl.dispatch({"operation": "inspect_wav", "params": {}})
        self.assertEqual(pre_cancel["event"], "error")
        self.assertEqual(pre_cancel["code"], "OPERATION_CANCELLED")
        self.assertFalse(ctrl._cancel_event.is_set())

        # Read-only analysis honors cancellation from its progress callback.
        def _cancel_during_analysis(**kwargs: object) -> object:
            ctrl._cancel_event.set()
            progress = kwargs["on_progress"]
            assert callable(progress)
            progress(0.5)  # type: ignore[operator]
            raise AssertionError("cancelled analysis should not return")

        with mock.patch("stlipseven.ui.controller.analyze_tp7_wav", side_effect=_cancel_during_analysis):
            cancelled_inspect = ctrl.dispatch(
                {"operation": "inspect_wav", "params": {"wav_path": str(wav)}}
            )
        self.assertEqual(cancelled_inspect["event"], "error")
        self.assertEqual(cancelled_inspect["code"], "OPERATION_CANCELLED")

        # Cancellation during target verification preserves the original WAV.
        from stlipseven.backup import repack_backup

        delete_cancel = threading.Event()

        def _verify_then_cancel(_target: Path, _fmt: str) -> bool:
            delete_cancel.set()
            return True

        with mock.patch("stlipseven.backup._verify_repack_target", side_effect=_verify_then_cancel):
            guarded = repack_backup(
                wav,
                "flac",
                output_dir=self.tmp_dir / "cancel_verified_repack",
                delete_source=True,
                cancel_event=delete_cancel,
            )
        self.assertTrue(wav.exists())
        self.assertFalse(guarded.deleted_source)
        self.assertTrue(Path(guarded.target_path).exists())

        # Staged TP-7 downloads preserve a completed destination on cancel/read failure.
        from stlipseven.mtp import _download_tp7_file_in_session, download_tp7_wav

        class _ChunkLib:
            LIBMTP_GetPartialObject = object()

        staged_dir = self.tmp_dir / "staged_download"
        staged_file = staged_dir / "take.wav"
        staged_dir.mkdir()
        staged_file.write_bytes(b"COMPLETE")
        staged_file.chmod(0o640)
        staged_target = TP7DeviceFile(file_id=99, filename="take.wav", size_bytes=8)

        def _read_chunks(_lib: object, _dev: object, _file_id: int, offset: int, _req_len: int) -> bytes:
            return b"RIFF" if offset == 0 else b"DATA"

        with mock.patch("stlipseven.mtp._read_mtp_partial_bytes", side_effect=_read_chunks):
            downloaded = _download_tp7_file_in_session(_ChunkLib(), object(), staged_target, staged_dir)
        self.assertEqual(downloaded, staged_file.resolve())
        self.assertEqual(staged_file.read_bytes(), b"RIFFDATA")
        self.assertEqual(staged_file.stat().st_mode & 0o777, 0o640)
        self.assertEqual(list(staged_dir.glob(".*.partial")), [])

        staged_file.write_bytes(b"COMPLETE")
        cancel_download = threading.Event()

        def _cancel_after_first(_sent: int, _total: int) -> None:
            cancel_download.set()

        with mock.patch("stlipseven.mtp._read_mtp_partial_bytes", side_effect=_read_chunks):
            with self.assertRaises(TP7MtpError):
                _download_tp7_file_in_session(
                    _ChunkLib(), object(), staged_target, staged_dir,
                    on_progress=_cancel_after_first, cancel_event=cancel_download,
                )
        self.assertEqual(staged_file.read_bytes(), b"COMPLETE")
        self.assertEqual(list(staged_dir.glob(".*.partial")), [])
        with self.assertRaises(TP7MtpError):
            _download_tp7_file_in_session(
                _ChunkLib(), object(), staged_target, staged_dir, cancel_event=cancel_download,
            )
        self.assertEqual(staged_file.read_bytes(), b"COMPLETE")

        # Cooperative fallback cancellation finishes the driver transaction before one release.
        fallback_cancel = threading.Event()
        allow_finish = threading.Event()

        class _FallbackLib:
            def __init__(self) -> None:
                self.active = False
                self.finished = threading.Event()
                self.releases = 0
                self.resets = 0
                self.release_while_active = False

            def LIBMTP_Get_File_To_File(self, _dev: object, _file_id: object, raw_path: bytes, _cb: object, _data: object) -> int:
                self.active = True
                fallback_cancel.set()
                try:
                    allow_finish.wait(2.0)
                    Path(os.fsdecode(raw_path)).write_bytes(b"RIFFDATA")
                    return 0
                finally:
                    self.active = False
                    self.finished.set()

            def LIBMTP_Release_Device(self, _dev: object) -> None:
                self.releases += 1
                self.release_while_active = self.active

            def LIBMTP_Reset_Device(self, _dev: object) -> None:
                self.resets += 1

        fallback_lib = _FallbackLib()
        finisher = threading.Timer(0.2, allow_finish.set)
        finisher.start()
        with (
            mock.patch("stlipseven.mtp._load_libmtp", return_value=fallback_lib),
            mock.patch("stlipseven.mtp._open_libmtp_device", return_value=object()),
            self.assertRaises(TP7MtpError),
        ):
            download_tp7_wav(staged_dir, device_file=staged_target, cancel_event=fallback_cancel)
        finisher.join(1.0)
        self.assertEqual(fallback_lib.releases, 1)
        self.assertEqual(fallback_lib.resets, 0)
        self.assertFalse(fallback_lib.release_while_active)
        self.assertEqual(staged_file.read_bytes(), b"COMPLETE")
        self.assertEqual(list(staged_dir.glob(".*.partial")), [])

        # Ctrl-C never releases dev from the main thread while the fallback worker owns it.
        allow_interrupt_finish = threading.Event()

        class _InterruptLib(_FallbackLib):
            def LIBMTP_Get_File_To_File(self, _dev: object, _file_id: object, raw_path: bytes, _cb: object, _data: object) -> int:
                self.active = True
                try:
                    allow_interrupt_finish.wait(2.0)
                    Path(os.fsdecode(raw_path)).write_bytes(b"RIFFDATA")
                    return 0
                finally:
                    self.active = False
                    self.finished.set()

        interrupt_lib = _InterruptLib()

        class _InterruptToken:
            def is_set(self) -> bool:
                if interrupt_lib.active:
                    raise KeyboardInterrupt
                return False

        from stlipseven.mtp import _ACTIVE_CANCELLED_WORKER

        _ACTIVE_CANCELLED_WORKER.clear()
        try:
            with (
                mock.patch("stlipseven.mtp._load_libmtp", return_value=interrupt_lib),
                mock.patch("stlipseven.mtp._open_libmtp_device", return_value=object()),
                self.assertRaises(KeyboardInterrupt),
            ):
                download_tp7_wav(staged_dir, device_file=staged_target, cancel_event=_InterruptToken())
            self.assertTrue(_ACTIVE_CANCELLED_WORKER.is_set())
            self.assertEqual(interrupt_lib.releases, 0)
            allow_interrupt_finish.set()
            self.assertTrue(interrupt_lib.finished.wait(1.0))
            for _ in range(100):
                if not list(staged_dir.glob(".*.partial")):
                    break
                time.sleep(0.01)
            self.assertEqual(interrupt_lib.releases, 0)
            self.assertEqual(staged_file.read_bytes(), b"COMPLETE")
            self.assertEqual(list(staged_dir.glob(".*.partial")), [])
        finally:
            allow_interrupt_finish.set()
            _ACTIVE_CANCELLED_WORKER.clear()

        def _fail_second_chunk(_lib: object, _dev: object, _file_id: int, offset: int, _req_len: int) -> bytes | None:
            return b"RIFF" if offset == 0 else None

        with mock.patch("stlipseven.mtp._read_mtp_partial_bytes", side_effect=_fail_second_chunk):
            with self.assertRaises(TP7MtpError):
                _download_tp7_file_in_session(_ChunkLib(), object(), staged_target, staged_dir)
        self.assertEqual(staged_file.read_bytes(), b"COMPLETE")
        self.assertEqual(list(staged_dir.glob(".*.partial")), [])

    def test_native_packaging_runtime_launcher_updates_and_uti(self) -> None:
        import stat
        import sys
        from unittest import mock

        from stlipseven import backup as backup_mod, launcher, mtp as mtp_mod, runtime, updates
        from stlipseven.macos_app import (
            TP7_BUNDLE_UTI,
            build_info_plist_dict,
            install_cli_symlink,
        )

        # 1. Info.plist includes UTExportedTypeDeclarations for .tp7 bundles
        plist = build_info_plist_dict(version="2.0.0")
        utis = plist["UTExportedTypeDeclarations"]
        self.assertIsInstance(utis, list)
        self.assertEqual(utis[0]["UTTypeIdentifier"], TP7_BUNDLE_UTI)
        self.assertEqual(utis[0]["UTTypeTagSpecification"]["public.filename-extension"], ["tp7"])
        tp7_doc = next(
            d for d in plist["CFBundleDocumentTypes"] if "tp7" in d.get("CFBundleTypeExtensions", [])
        )
        self.assertEqual(tp7_doc["LSItemContentTypes"], [TP7_BUNDLE_UTI])

        # 2. runtime.py frozen binary/library discovery takes precedence in backup & mtp
        fake_app = self.tmp_dir / "StlipSeven.app"
        fake_exe = fake_app / "Contents" / "MacOS" / "StlipSeven"
        fake_bin = fake_app / "Contents" / "Resources" / "bin"
        fake_fw = fake_app / "Contents" / "Frameworks"
        fake_exe.parent.mkdir(parents=True)
        fake_bin.mkdir(parents=True)
        fake_fw.mkdir(parents=True)
        fake_exe.write_bytes(b"")
        fake_cli_tool = fake_bin / "mkvmerge"
        fake_cli_tool.write_bytes(b"#!/bin/sh\n")
        fake_cli_tool.chmod(fake_cli_tool.stat().st_mode | stat.S_IXUSR)
        fake_mtp_tool = fake_bin / "mtp-files"
        fake_mtp_tool.write_bytes(b"#!/bin/sh\n")
        fake_mtp_tool.chmod(fake_mtp_tool.stat().st_mode | stat.S_IXUSR)
        fake_lib = fake_fw / "libmtp.dylib"
        fake_lib.write_bytes(b"")

        with (
            mock.patch.object(sys, "frozen", True, create=True),
            mock.patch.object(sys, "executable", str(fake_exe)),
            mock.patch.object(sys, "platform", "darwin"),
        ):
            self.assertTrue(runtime.is_frozen())
            self.assertEqual(runtime.app_bundle_path(), fake_app.resolve())
            self.assertEqual(runtime.bundled_bin_dir(), fake_bin.resolve())
            self.assertEqual(runtime.bundled_lib_dir(), fake_fw.resolve())
            self.assertEqual(runtime.find_bundled_binary("mkvmerge"), str(fake_cli_tool.resolve()))
            self.assertEqual(runtime.find_bundled_library(("libmtp.dylib",)), str(fake_lib.resolve()))
            self.assertEqual(backup_mod.find_audio_binary("mkvmerge"), str(fake_cli_tool.resolve()))
            self.assertEqual(mtp_mod.find_mtp_binary("mtp-files"), str(fake_mtp_tool.resolve()))

        # 3. launcher.py argv[0] dispatch and -psn_ stripping
        self.assertTrue(launcher.should_dispatch_cli("/Applications/StlipSeven.app/Contents/MacOS/stlipseven"))
        self.assertFalse(launcher.should_dispatch_cli("/Applications/StlipSeven.app/Contents/MacOS/StlipSeven"))
        self.assertEqual(launcher._strip_psn_args(["-psn_0_12345", "demo.wav"]), ["demo.wav"])

        with mock.patch("stlipseven.cli.main", return_value=7) as mock_cli:
            self.assertEqual(launcher.main(["-psn_0_1", "--version"], prog="/bin/stlipseven"), 7)
            mock_cli.assert_called_once_with(["--version"])
        with mock.patch("stlipseven.ui.main", return_value=9) as mock_ui:
            self.assertEqual(launcher.main(["-psn_0_99"], prog="/Applications/StlipSeven.app/Contents/MacOS/StlipSeven"), 9)
            mock_ui.assert_called_once_with([])
        with (
            mock.patch.dict("os.environ", {"STLIPSEVEN_CLI_MODE": "1"}, clear=False),
            mock.patch("stlipseven.cli.main", return_value=5) as mock_cli_env,
        ):
            self.assertEqual(launcher.main(["--version"], prog="/Applications/StlipSeven.app/Contents/MacOS/StlipSeven"), 5)
            mock_cli_env.assert_called_once_with(["--version"])
            self.assertNotIn("STLIPSEVEN_CLI_MODE", __import__("os").environ)
        with (
            mock.patch.dict("os.environ", {"_STLIPSEVEN_COREMIDI_SUBPROC": "1"}, clear=False),
            mock.patch("stlipseven.cli.main") as mock_cli_sub,
            mock.patch("stlipseven.ui.main") as mock_ui_sub,
        ):
            rc = launcher.main(
                ["-c", "import sys; assert sys.argv == ['-c', '/tmp/pkg']", "/tmp/pkg"],
                prog="/Applications/StlipSeven.app/Contents/MacOS/StlipSeven",
            )
            self.assertEqual(rc, 0)
            mock_cli_sub.assert_not_called()
            mock_ui_sub.assert_not_called()

        # 4. CLI symlink install is idempotent on self-PATH and preserves regular files
        fake_cli_src = self.tmp_dir / "fake_stlipseven"
        fake_cli_src.write_bytes(b"#!/bin/sh\n")
        fake_cli_src.chmod(0o755)
        bin_dir = self.tmp_dir / "local_bin"
        link_path, in_path = install_cli_symlink(bin_dir, cli_path=fake_cli_src)
        self.assertEqual(link_path, bin_dir.resolve() / "stlipseven")
        self.assertTrue(link_path.is_symlink())
        self.assertEqual(link_path.resolve(), fake_cli_src.resolve())
        self.assertFalse(in_path)

        with (
            mock.patch.dict("os.environ", {"PATH": str(bin_dir)}, clear=False),
            mock.patch.object(sys, "frozen", False, create=True),
        ):
            link_path_2, in_path_2 = install_cli_symlink(bin_dir)
            self.assertEqual(link_path_2, link_path)
            self.assertTrue(link_path_2.is_symlink())
            self.assertEqual(link_path_2.resolve(), fake_cli_src.resolve())
            self.assertTrue(in_path_2)

        real_bin_dir = self.tmp_dir / "real_bin"
        real_bin_dir.mkdir()
        real_cli = real_bin_dir / "stlipseven"
        real_cli.write_bytes(b"#!/bin/sh\necho keep\n")
        real_cli.chmod(0o755)
        with (
            mock.patch.dict("os.environ", {"PATH": str(real_bin_dir)}, clear=False),
            mock.patch.object(sys, "frozen", False, create=True),
        ):
            preserved, preserved_on_path = install_cli_symlink(real_bin_dir)
            self.assertEqual(preserved, real_cli.resolve())
            self.assertFalse(preserved.is_symlink())
            self.assertEqual(preserved.read_bytes(), b"#!/bin/sh\necho keep\n")
            self.assertTrue(preserved_on_path)

        # 5. updates.py semver parsing & GitHub release payload
        self.assertEqual(updates.parse_version_tuple("v1.2.3"), (1, 2, 3))
        self.assertEqual(updates.parse_version_tuple("0.3"), (0, 3, 0))
        self.assertIsNone(updates.parse_version_tuple("nightly"))
        info = updates.parse_release_payload(
            {
                "tag_name": "v9.9.9",
                "html_url": "https://github.com/manchoz/stlipseven/releases/tag/v9.9.9",
                "assets": [
                    {
                        "name": "StlipSeven-9.9.9-macos-arm64.dmg",
                        "browser_download_url": "https://github.com/manchoz/stlipseven/releases/download/v9.9.9/StlipSeven-9.9.9-macos-arm64.dmg",
                    },
                    {
                        "name": "StlipSeven-9.9.9-macos-x86_64.dmg",
                        "browser_download_url": "https://github.com/manchoz/stlipseven/releases/download/v9.9.9/StlipSeven-9.9.9-macos-x86_64.dmg",
                    },
                ],
                "body": "Native app release",
            },
            current_version="0.2.1",
        )
        self.assertTrue(info.has_update)
        self.assertEqual(info.latest_version, "9.9.9")
        self.assertIsNotNone(info.dmg_url)
        same_info = updates.parse_release_payload({"tag_name": "v0.2.1"}, current_version="0.2.1")
        self.assertFalse(same_info.has_update)

        # 6. prevent_idle_sleep context manager is safe and returns a bool
        with runtime.prevent_idle_sleep("StlipSeven unit test") as acquired:
            self.assertIsInstance(acquired, bool)

        # 7. notify_desktop safely no-ops off macOS
        with mock.patch.object(sys, "platform", "linux"):
            self.assertFalse(runtime.notify_desktop("Title", "Body"))


if __name__ == "__main__":
    unittest.main()
