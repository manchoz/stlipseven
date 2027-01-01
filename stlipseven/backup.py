# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""Lossless compressed backup, restoration, and direct DAW input support for TP-7 recordings.

Supports two lossless formats:
1. `.tp7/` bundle directory (default, zero external Python dependencies):
   Contains stereo `.flac` stems (encoded via macOS built-in `/usr/bin/afconvert` for 16/24-bit PCM,
   `flac` CLI for 32-bit PCM, or stdlib `lzma` `.wav.xz` fallback for 32-bit IEEE float / headless systems)
   plus `manifest.json` preserving all TP-7 metadata (`bext`, `acid`, `cue ` markers, pair levels, and
   exact RIFF header/trailer chunks for bit-identical WAV restoration).
2. `.wv` WavPack single-file multitrack lossless archive (via `wavpack` / `wvunpack`).
"""

from __future__ import annotations

import base64
import errno
import io
import json
import lzma
import os
import shutil
import struct
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from .audio import (
    DEFAULT_CHUNK_FRAMES,
    DEFAULT_TP7_PAIR_NAMES,
    TP7_PRESET_PROFILES,
    WAVE_FORMAT_IEEE_FLOAT,
    WAVE_FORMAT_PCM,
    _read_wav_headers,
    _write_stereo_wav_header,
    analyze_wav_file,
    detect_audio_tempo,
    detect_beat_offset,
    extract_stereo_stems,
)
from .models import (
    BackupFormat,
    BackupResult,
    BwfMetadata,
    CancellationToken,
    CueMarker,
    RepackFormat,
    RepackResult,
    RestoreResult,
    StereoPairInfo,
    TP7DeviceFile,
    WavAnalysis,
    cancellation_requested,
    sanitize_path_component,
)

BACKUP_FORMAT_VERSION = 1
_MAX_RIFF_SLICE_BYTES = 16 * 1024 * 1024


class BackupError(RuntimeError):
    """Raised when lossless backup or restoration fails."""


def publish_no_clobber(
    staged: Path, target: Path, error: Callable[[Path], Exception]
) -> None:
    """Atomically publish *staged* to *target*, never overwriting an existing file.

    The hard link is the atomic no-clobber primitive. On filesystems without
    hard-link support (exFAT field drives, some network volumes) the link
    fails and we fall back to a rename after re-checking the target is absent:
    stdlib offers no atomic no-clobber rename there, so the fallback keeps a
    small TOCTOU window — a concurrent process creating *target* between the
    check and the rename would be overwritten. Accepted for this single-user
    CLI; strict no-clobber on such filesystems is impossible with stdlib.

    *error* builds the exception raised when *target* already exists, so each
    caller keeps its own message and exception type. If the fallback rename
    itself fails, a BackupError chaining the OSError is raised, so the link
    and rename calls never propagate a raw OSError.
    """
    try:
        os.link(staged, target)
    except OSError as exc:
        if exc.errno == errno.EEXIST or target.exists():
            raise error(target) from exc
        # Filesystems without hard-link support; target confirmed absent above.
        # os.replace is called directly (not via Path.replace) so the call seam
        # is stable on every supported Python: 3.10 pathlib routes replace
        # through a bound _accessor reference that patching os.replace misses.
        try:
            os.replace(staged, target)
        except OSError as replace_exc:
            raise BackupError(f"Failed to publish '{target}': {replace_exc}") from replace_exc


def _no_clobber_error(target: Path) -> BackupError:
    """Refusal raised when a legacy publish target already exists (issue #24).

    Used as the *error* callable for `publish_no_clobber` on legacy backup/restore
    publish sites; the pre-encoding refusal in `backup_wav_file`/`restore_backup`
    fires first in the normal case, so this covers publish-time races.
    """
    return BackupError(f"Refusing to overwrite existing target '{target}': pass --force to overwrite or choose a fresh output path.")


# ---------------------------------------------------------------------------
# Codec & Tool Discovery
# ---------------------------------------------------------------------------


def find_audio_binary(name: str) -> str | None:
    """Locate an audio CLI binary (`afconvert`, `flac`, `wavpack`, `wvunpack`, `mkvmerge`, `mkvextract`).

    When the ``STLIPSEVEN_TOOL_PATH`` environment variable is set (a
    ``os.pathsep``-separated list of directories), the search is restricted to
    exactly those directories, in order — a controlled tool search path for
    packaging, CI, and CLI-boundary failure injection. When unset, behavior is
    unchanged: bundled binary, then ``PATH``, then standard prefixes.
    """
    override = os.environ.get("STLIPSEVEN_TOOL_PATH")
    if override is not None:
        for directory in override.split(os.pathsep):
            if not directory:
                continue
            candidate = os.path.join(directory, name)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        return None

    from .runtime import find_bundled_binary

    bundled = find_bundled_binary(name)
    if bundled:
        return bundled
    found = shutil.which(name)
    if found:
        return found
    for prefix in ("/usr/bin", "/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin"):
        candidate = os.path.join(prefix, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def is_flac_supported() -> bool:
    """Return True if `.tp7/` lossless backup encoding is supported (always True via afconvert/flac/lzma)."""
    return True


def is_native_flac_supported() -> bool:
    """Return True if `/usr/bin/afconvert` or `flac` CLI is available."""
    return bool(find_audio_binary("afconvert") or find_audio_binary("flac"))


def is_wavpack_supported() -> bool:
    """Return True if both `wavpack` and `wvunpack` CLI binaries are installed."""
    return bool(find_audio_binary("wavpack") and find_audio_binary("wvunpack"))


def is_mka_supported() -> bool:
    """Return True if both `mkvmerge` and `mkvextract` (MKVToolNix) are installed."""
    return bool(find_audio_binary("mkvmerge") and find_audio_binary("mkvextract"))


def default_backup_format() -> BackupFormat:
    """Default lossless backup format: `mka` when MKVToolNix is installed, else `.tp7/` (`flac`)."""
    return "mka" if is_mka_supported() else "flac"


def _require_mkv_tool(name: str) -> str:
    found = find_audio_binary(name)
    if not found:
        raise BackupError(
            f"MKVToolNix (`{name}`) is not installed.\n"
            "Install it via Homebrew with:\n"
            "  brew install mkvtoolnix\n"
            "Or use the zero-dependency format (`--format flac`)."
        )
    return found


def _flac_streaminfo_bit_depth(flac_path: Path) -> int | None:
    """Read bits-per-sample from a FLAC file's STREAMINFO block."""
    try:
        with open(flac_path, "rb") as fp:
            hdr = fp.read(42)
    except OSError:
        return None
    if len(hdr) < 22 or hdr[:4] != b"fLaC":
        return None
    # STREAMINFO starts at byte 8 (4-byte magic + 4-byte metadata block header);
    # bits_per_sample - 1 spans the LSB of byte 20 and top 4 bits of byte 21.
    return (((hdr[20] & 0x01) << 4) | (hdr[21] >> 4)) + 1


def encode_stem_lossless(
    src_wav: Path,
    dst_dir: Path,
    stem_base: str,
    *,
    bit_depth: int = 24,
    sample_format: Literal["pcm", "float"] = "pcm",
    allow_xz: bool = True,
) -> Path:
    """Compress a stereo stem WAV losslessly into `dst_dir` (`.flac`, or `.wav.xz` / raw `.wav` fallback).

    With `allow_xz=False` (Matroska bundles, where PCM tracks are stored natively), the fallback copies the
    stem as an uncompressed `.wav` instead of `.wav.xz`.
    """
    dst_dir.mkdir(parents=True, exist_ok=True)
    flac_out = dst_dir / f"{stem_base}.flac"
    xz_out = dst_dir / f"{stem_base}.wav.xz"

    if sample_format == "pcm":
        afconvert_bin = find_audio_binary("afconvert")
        flac_bin = find_audio_binary("flac")

        # macOS afconvert handles 16-bit and 24-bit integer PCM FLAC bit-exactly,
        # whereas it silently truncates 32-bit PCM to 24-bit.
        if bit_depth in (16, 24) and afconvert_bin:
            proc = subprocess.run(
                [afconvert_bin, "-f", "flac", "-d", "flac", str(src_wav), str(flac_out)],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode == 0 and flac_out.is_file() and _flac_streaminfo_bit_depth(flac_out) == bit_depth:
                return flac_out
            flac_out.unlink(missing_ok=True)

        if flac_bin:
            proc = subprocess.run(
                [flac_bin, "--best", "-f", "--silent", str(src_wav), "-o", str(flac_out)],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode == 0 and flac_out.is_file() and _flac_streaminfo_bit_depth(flac_out) == bit_depth:
                return flac_out
            flac_out.unlink(missing_ok=True)

    if not allow_xz:
        wav_out = dst_dir / f"{stem_base}.wav"
        shutil.copyfile(src_wav, wav_out)
        return wav_out

    # Bit-exact fallback for 32-bit IEEE float, 32-bit PCM without flac 1.4+, or Linux/CI without codecs.
    with open(src_wav, "rb") as src_fp, lzma.open(xz_out, "wb", preset=3) as xz_fp:
        shutil.copyfileobj(src_fp, xz_fp, length=1024 * 1024)
    return xz_out


def decode_stem_lossless(
    src_stem: Path,
    dst_wav: Path,
    *,
    bit_depth: int = 24,
    sample_format: Literal["pcm", "float"] = "pcm",
) -> None:
    """Decompress a `.flac` or `.wav.xz` stereo stem back into a stereo `.wav` file."""
    dst_wav.parent.mkdir(parents=True, exist_ok=True)
    lower_name = src_stem.name.lower()
    if lower_name.endswith(".wav.xz") or lower_name.endswith(".xz"):
        with lzma.open(src_stem, "rb") as xz_fp, open(dst_wav, "wb") as dst_fp:
            shutil.copyfileobj(xz_fp, dst_fp, length=1024 * 1024)
        return

    if lower_name.endswith(".wav"):
        # Native Matroska PCM track (mkvextract adds JUNK chunks): rewrite as a clean stereo WAV.
        with open(src_stem, "rb") as src_fp, open(dst_wav, "wb", buffering=1024 * 1024) as dst_fp:
            hdr = _read_wav_headers(src_fp)
            block_align = int(hdr["block_align"])
            _write_stereo_wav_header(
                dst_fp,
                sample_rate=int(hdr["sample_rate"]),
                bit_depth=int(hdr["bit_depth"]),
                sample_format=hdr["sample_format"],
                num_frames=int(hdr["data_size"]) // block_align if block_align > 0 else 0,
            )
            src_fp.seek(int(hdr["data_offset"]))
            remaining = int(hdr["data_size"])
            while remaining > 0:
                chunk = src_fp.read(min(remaining, 1024 * 1024))
                if not chunk:
                    break
                dst_fp.write(chunk)
                remaining -= len(chunk)
        return

    afconvert_bin = find_audio_binary("afconvert")
    flac_bin = find_audio_binary("flac")

    if sample_format == "pcm" and bit_depth in (16, 24) and afconvert_bin:
        data_fmt = f"LEI{bit_depth}"
        proc = subprocess.run(
            [afconvert_bin, "-f", "WAVE", "-d", data_fmt, str(src_stem), str(dst_wav)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0 and dst_wav.is_file():
            return

    if flac_bin:
        proc = subprocess.run(
            [flac_bin, "-d", "-f", "--silent", str(src_stem), "-o", str(dst_wav)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0 and dst_wav.is_file():
            return
        err = (proc.stderr or proc.stdout or "").strip()
        raise BackupError(f"Failed to decode FLAC stem '{src_stem.name}': {err or f'exit code {proc.returncode}'}")

    if afconvert_bin and sample_format == "pcm" and bit_depth in (16, 24):
        raise BackupError(f"Failed to decode FLAC stem '{src_stem.name}' via afconvert.")

    raise BackupError(
        f"Cannot decode {bit_depth}-bit FLAC stem '{src_stem.name}' without `flac` installed (`brew install flac`)."
    )


def encode_wav_to_wv(src_wav: Path, dst_wv: Path) -> None:
    """Compress a multitrack WAV file into a single `.wv` archive using `wavpack`."""
    wavpack_bin = find_audio_binary("wavpack")
    if not wavpack_bin:
        raise BackupError(
            "WavPack encoder (`wavpack`) is not installed.\n"
            "Install it via Homebrew with:\n"
            "  brew install wavpack\n"
            "Or use the zero-dependency default format (`--format flac`)."
        )
    dst_wv.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [wavpack_bin, "-y", "-q", "-h", "-x1", str(src_wav), "-o", str(dst_wv)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not dst_wv.is_file():
        err = (proc.stderr or proc.stdout or "").strip()
        raise BackupError(f"WavPack encoding failed for '{src_wav.name}': {err or f'exit code {proc.returncode}'}")


def decode_wv_to_wav(src_wv: Path, dst_wav: Path) -> None:
    """Decompress a `.wv` archive back into its original multitrack WAV using `wvunpack`."""
    wvunpack_bin = find_audio_binary("wvunpack")
    if not wvunpack_bin:
        raise BackupError(
            "WavPack decoder (`wvunpack`) is not installed.\n"
            "Install it via Homebrew with:\n"
            "  brew install wavpack"
        )
    dst_wav.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [wvunpack_bin, "-y", "-q", str(src_wv), "-o", str(dst_wav)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not dst_wav.is_file():
        err = (proc.stderr or proc.stdout or "").strip()
        raise BackupError(f"WavPack decoding failed for '{src_wv.name}': {err or f'exit code {proc.returncode}'}")


# ---------------------------------------------------------------------------
# Matroska (`.mka`) Container Helpers
# ---------------------------------------------------------------------------

_EBML_ID_HEADER = 0x1A45DFA3
_EBML_ID_SEGMENT = 0x18538067
_EBML_ID_ATTACHMENTS = 0x1941A469
_EBML_ID_ATTACHED_FILE = 0x61A7
_EBML_ID_FILE_NAME = 0x466E
_EBML_ID_FILE_DATA = 0x465C
_MAX_MKA_ATTACHMENTS_BYTES = 16 * 1024 * 1024


def _ebml_read_id(fp: Any) -> int | None:
    first = fp.read(1)
    if not first:
        return None
    length = 1
    mask = 0x80
    while length <= 4 and not (first[0] & mask):
        mask >>= 1
        length += 1
    if length > 4:
        return None
    rest = fp.read(length - 1)
    if len(rest) != length - 1:
        return None
    return int.from_bytes(first + rest, "big")


def _ebml_read_size(fp: Any) -> int | None:
    """Return the element data size, `-1` for unknown size, or `None` at EOF/invalid."""
    first = fp.read(1)
    if not first:
        return None
    length = 1
    mask = 0x80
    while length <= 8 and not (first[0] & mask):
        mask >>= 1
        length += 1
    if length > 8:
        return None
    rest = fp.read(length - 1)
    if len(rest) != length - 1:
        return None
    value = first[0] & (mask - 1)
    for b in rest:
        value = (value << 8) | b
    if value == (1 << (7 * length)) - 1:
        return -1
    return value


def _ebml_children(buf: bytes) -> list[tuple[int, bytes]]:
    out: list[tuple[int, bytes]] = []
    stream = io.BytesIO(buf)
    while True:
        eid = _ebml_read_id(stream)
        size = _ebml_read_size(stream) if eid is not None else None
        if eid is None or size is None or size < 0:
            break
        data = stream.read(size)
        if len(data) != size:
            break
        out.append((eid, data))
    return out


def _read_mka_attachment(mka_path: Path, filename: str = "manifest.json") -> bytes | None:
    """Stdlib EBML scan: return the named attachment bytes from a Matroska file (no MKVToolNix needed)."""
    try:
        with open(mka_path, "rb") as fp:
            if _ebml_read_id(fp) != _EBML_ID_HEADER:
                return None
            hdr_size = _ebml_read_size(fp)
            if hdr_size is None or hdr_size < 0:
                return None
            fp.seek(hdr_size, os.SEEK_CUR)
            if _ebml_read_id(fp) != _EBML_ID_SEGMENT:
                return None
            if _ebml_read_size(fp) is None:
                return None
            while True:
                eid = _ebml_read_id(fp)
                size = _ebml_read_size(fp) if eid is not None else None
                if eid is None or size is None or size < 0:
                    return None
                if eid != _EBML_ID_ATTACHMENTS:
                    fp.seek(size, os.SEEK_CUR)
                    continue
                if size > _MAX_MKA_ATTACHMENTS_BYTES:
                    return None
                body = fp.read(size)
                for child_id, child in _ebml_children(body):
                    if child_id != _EBML_ID_ATTACHED_FILE:
                        continue
                    fields = dict(_ebml_children(child))
                    name = fields.get(_EBML_ID_FILE_NAME, b"").decode("utf-8", errors="replace")
                    if name == filename and _EBML_ID_FILE_DATA in fields:
                        return fields[_EBML_ID_FILE_DATA]
                return None
    except OSError:
        return None


def _load_mka_manifest(mka_path: Path) -> dict[str, Any]:
    raw = _read_mka_attachment(mka_path)
    if raw is None:
        raise BackupError(f"Missing manifest.json attachment in Matroska backup: {mka_path}")
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise BackupError(f"Corrupt manifest.json attachment in '{mka_path}': {exc}") from exc
    if not isinstance(data, dict):
        raise BackupError(f"Invalid manifest.json structure in '{mka_path}'.")
    return data


def _run_mkv_tool(cmd: list[str], what: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode not in (0, 1):  # MKVToolNix: 1 = warnings only
        err = (proc.stdout or proc.stderr or "").strip()
        raise BackupError(f"{what} failed: {err or f'exit code {proc.returncode}'}")
    return proc


def _mux_mka(stems: list[tuple[str, Path]], manifest_path: Path, out_path: Path) -> None:
    """Mux `(track_name, stem_path)` stems (in pair order) plus `manifest.json` into a `.mka` file."""
    mkvmerge = _require_mkv_tool("mkvmerge")
    cmd = [
        mkvmerge,
        "-o",
        str(out_path),
        "--attachment-name",
        "manifest.json",
        "--attachment-mime-type",
        "application/json",
        "--attach-file",
        str(manifest_path),
    ]
    for name, stem in stems:
        cmd += ["--track-name", f"0:{name}", str(stem)]
    _run_mkv_tool(cmd, "mkvmerge")
    if not out_path.is_file():
        raise BackupError(f"mkvmerge did not produce '{out_path.name}'.")


def _unpack_mka_stems(
    mka_path: Path,
    dest_dir: Path,
    manifest: dict[str, Any],
    pair_indices: set[int] | None = None,
) -> Path:
    """Extract stem tracks from a `.mka` into `dest_dir` under their manifest `flac_filename` names."""
    mkvextract = _require_mkv_tool("mkvextract")
    mkvmerge = _require_mkv_tool("mkvmerge")
    present = sorted(
        (p for p in (manifest.get("stereo_pairs") or []) if p.get("flac_filename")),
        key=lambda p: int(p["pair_index"]),
    )
    proc = _run_mkv_tool([mkvmerge, "-J", str(mka_path)], "mkvmerge identify")
    try:
        info = json.loads(proc.stdout)
    except Exception as exc:
        raise BackupError(f"Cannot identify tracks in '{mka_path.name}': {exc}") from exc
    audio_ids = [int(t["id"]) for t in info.get("tracks", []) if t.get("type") == "audio"]
    if len(audio_ids) != len(present):
        raise BackupError(
            f"'{mka_path.name}' has {len(audio_ids)} audio track(s) but manifest lists {len(present)} stem(s)."
        )
    dest_dir.mkdir(parents=True, exist_ok=True)
    specs: list[str] = []
    for track_id, entry in zip(audio_ids, present):
        if pair_indices is not None and int(entry["pair_index"]) not in pair_indices:
            continue
        stem_path = _resolve_manifest_stem_path(dest_dir, str(entry["flac_filename"]))
        specs.append(f"{track_id}:{stem_path}")
    if specs:
        _run_mkv_tool([mkvextract, str(mka_path), "tracks", *specs], "mkvextract")
    return dest_dir


# ---------------------------------------------------------------------------
# Path Resolution & Incremental Skip Helpers
# ---------------------------------------------------------------------------


def resolve_backup_path(path: str | Path) -> tuple[Path, BackupFormat] | None:
    """Return `(resolved_backup_path, backup_format)` if `path` is a `.tp7/` bundle or `.wv` file."""
    p = Path(path).expanduser()
    if p.is_dir() and (p / "manifest.json").is_file():
        return p.resolve(), "flac"
    if p.is_file():
        if p.name == "manifest.json" and p.parent.name.lower().endswith(".tp7"):
            return p.parent.resolve(), "flac"
        if p.suffix.lower() == ".wv":
            return p.resolve(), "wv"
        if p.suffix.lower() == ".mka":
            return p.resolve(), "mka"
    return None


def is_tp7_backup_path(path: str | Path) -> bool:
    """Return True if `path` points to a `.tp7/` backup bundle, `manifest.json`, or `.wv` file."""
    return resolve_backup_path(path) is not None


def _relative_tp7_subpath(folder_path: str) -> Path:
    parts = [p for p in str(folder_path or "").replace("\\", "/").strip("/").split("/") if p]
    if parts and parts[0].lower() == "recordings":
        parts = parts[1:]
    safe_parts = [sanitize_path_component(part, fallback="folder") for part in parts if part not in (".", "..")]
    return Path(*safe_parts) if safe_parts else Path()


def get_backup_target_path(
    output_dir: str | Path,
    source_filename: str,
    *,
    folder_path: str = "",
    backup_format: BackupFormat = "flac",
    preserve_subfolders: bool = True,
) -> Path:
    """Compute the destination `.tp7/` directory, `.wv` or `.mka` file path inside `output_dir`."""
    base_out = Path(output_dir).expanduser().resolve()
    raw_leaf = Path(source_filename.replace("\\", "/")).name
    stem = Path(raw_leaf).stem if raw_leaf.lower().endswith(".wav") else raw_leaf
    safe_stem = sanitize_path_component(stem, fallback="TP7_Recording")
    subdir = _relative_tp7_subpath(folder_path) if (preserve_subfolders and folder_path) else Path()
    ext = {"flac": ".tp7", "wv": ".wv", "mka": ".mka"}[backup_format]
    return base_out / subdir / f"{safe_stem}{ext}"


def _dir_size_bytes(directory: Path) -> int:
    total = 0
    for item in directory.rglob("*"):
        if item.is_file():
            total += item.stat().st_size
    return total


def _read_wv_original_riff_size(wv_path: Path) -> int | None:
    """Best-effort extraction of original WAV byte size from WavPack block metadata (`ID_RIFF_HEADER`)."""
    try:
        with open(wv_path, "rb") as fp:
            hdr = fp.read(32)
            if len(hdr) < 32 or hdr[:4] != b"wvpk":
                return None
            ck_size = struct.unpack_from("<I", hdr, 4)[0]
            block_payload_len = max(0, ck_size - 24)
            payload = fp.read(min(block_payload_len, 65536))
    except OSError:
        return None

    pos = 0
    while pos + 2 <= len(payload):
        sub_id = payload[pos]
        pos += 1
        is_large = bool(sub_id & 0x80)
        is_odd = bool(sub_id & 0x40)
        base_id = sub_id & 0x3F
        if is_large:
            if pos + 3 > len(payload):
                break
            words = payload[pos] | (payload[pos + 1] << 8) | (payload[pos + 2] << 16)
            pos += 3
        else:
            words = payload[pos]
            pos += 1
        byte_len = words * 2
        actual_len = byte_len - 1 if is_odd and byte_len > 0 else byte_len
        if pos + byte_len > len(payload):
            break
        if base_id == 0x21 and actual_len >= 8:  # ID_RIFF_HEADER
            riff_hdr = payload[pos : pos + actual_len]
            if riff_hdr[:4] == b"RIFF":
                riff_sz = struct.unpack_from("<I", riff_hdr, 4)[0]
                if riff_sz != 0xFFFFFFFF:
                    return riff_sz + 8
        pos += byte_len
    return None


def check_existing_backup(
    target_path: Path,
    *,
    backup_format: BackupFormat,
    expected_original_size: int | None = None,
    include_silent: bool = False,
    source_label: str = "",
    tp7_file: TP7DeviceFile | None = None,
) -> BackupResult | None:
    """Return a `BackupResult(skipped=True)` if a valid matching backup already exists at `target_path`."""
    if backup_format in ("flac", "mka"):
        manifest_path = target_path / "manifest.json"
        try:
            if backup_format == "mka":
                if not target_path.is_file():
                    return None
                manifest = _load_mka_manifest(target_path)
            else:
                if not target_path.is_dir() or not manifest_path.is_file():
                    return None
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            return None
        orig_sz = int(manifest.get("original_size_bytes") or 0)
        if expected_original_size is not None and orig_sz != expected_original_size:
            return None
        if bool(manifest.get("include_silent", False)) != bool(include_silent):
            return None
        pairs = manifest.get("stereo_pairs") or []
        for p in pairs:
            stem_name = p.get("flac_filename")
            if stem_name and backup_format == "flac":
                try:
                    stem_path = _resolve_manifest_stem_path(target_path, str(stem_name))
                except BackupError:
                    return None
                if not stem_path.is_file():
                    return None
        active_count = sum(1 for p in pairs if p.get("has_audio"))
        return BackupResult(
            source_label=source_label or str(manifest.get("source_filename") or target_path.name),
            backup_path=target_path,
            backup_format=backup_format,
            original_size_bytes=orig_sz,
            compressed_size_bytes=(
                target_path.stat().st_size if backup_format == "mka" else _dir_size_bytes(target_path)
            ),
            active_pair_count=active_count,
            total_pair_count=len(pairs),
            skipped=True,
            tp7_file=tp7_file,
        )

    # WavPack single file
    if not target_path.is_file():
        return None
    wv_size = target_path.stat().st_size
    if wv_size <= 0:
        return None
    parsed_orig = _read_wv_original_riff_size(target_path)
    if expected_original_size is not None and parsed_orig is not None and parsed_orig != expected_original_size:
        return None
    return BackupResult(
        source_label=source_label or target_path.name,
        backup_path=target_path,
        backup_format="wv",
        original_size_bytes=expected_original_size or parsed_orig or 0,
        compressed_size_bytes=wv_size,
        active_pair_count=0,
        total_pair_count=0,
        skipped=True,
        tp7_file=tp7_file,
    )


# ---------------------------------------------------------------------------
# Backup & Restore Implementation
# ---------------------------------------------------------------------------


def _resolve_manifest_stem_path(backup_dir: Path, raw_filename: str) -> Path:
    """Resolve a manifest stem filename strictly inside `backup_dir`."""
    raw = str(raw_filename or "").strip()
    if not raw or "/" in raw or "\\" in raw or raw in (".", ".."):
        raise BackupError(f"Unsafe stem filename in manifest.json: {raw_filename!r}")
    base = backup_dir.resolve()
    candidate = (base / raw).resolve()
    if not candidate.is_relative_to(base):
        raise BackupError(f"Manifest stem path escapes backup directory: {raw_filename!r}")
    return candidate


def _load_manifest(backup_dir: Path) -> dict[str, Any]:
    if backup_dir.is_file() and backup_dir.suffix.lower() == ".mka":
        return _load_mka_manifest(backup_dir)
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.is_file():
        raise BackupError(f"Missing manifest.json in TP-7 backup directory: {backup_dir}")
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise BackupError(f"Corrupt manifest.json in '{backup_dir}': {exc}") from exc
    if not isinstance(data, dict):
        raise BackupError(f"Invalid manifest.json structure in '{backup_dir}'.")
    return data


def _read_riff_slices(wav_path: Path, data_offset: int, data_size: int, file_size: int) -> tuple[str, str]:
    """Read RIFF pre-data header and post-data trailer slices as base64 strings."""
    hdr_b64 = ""
    trailer_b64 = ""
    with open(wav_path, "rb") as fp:
        if 0 < data_offset <= _MAX_RIFF_SLICE_BYTES:
            fp.seek(0)
            hdr_b64 = base64.b64encode(fp.read(data_offset)).decode("ascii")
        trailer_start = data_offset + data_size
        trailer_len = max(0, file_size - trailer_start)
        if 0 < trailer_len <= _MAX_RIFF_SLICE_BYTES:
            fp.seek(trailer_start)
            trailer_b64 = base64.b64encode(fp.read(trailer_len)).decode("ascii")
    return hdr_b64, trailer_b64


def backup_wav_file(
    wav_path: str | Path,
    output_dir: str | Path,
    *,
    backup_format: BackupFormat = "flac",
    threshold_db: float = -70.0,
    include_silent: bool = False,
    profile: str = "default",
    track_names: dict[int, str] | None = None,
    tp7_file: TP7DeviceFile | None = None,
    preserve_subfolders: bool = True,
    force: bool = False,
    on_stage: Callable[[str], None] | None = None,
    on_progress: Callable[[float], None] | None = None,
) -> BackupResult:
    """Compress a local TP-7 multitrack WAV file into `<stem>.tp7/` (FLAC) or `<stem>.wv` (WavPack)."""
    src = Path(wav_path).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"WAV file not found: {src}")

    if backup_format not in ("flac", "wv", "mka"):
        raise ValueError(f"Unsupported backup format: {backup_format!r}. Expected 'flac', 'wv' or 'mka'.")

    if backup_format == "mka":
        _require_mkv_tool("mkvmerge")
        _require_mkv_tool("mkvextract")

    src_name = tp7_file.filename if tp7_file is not None else src.name
    folder_path = tp7_file.folder_path if tp7_file is not None else ""
    target_path = get_backup_target_path(
        output_dir,
        src_name,
        folder_path=folder_path,
        backup_format=backup_format,
        preserve_subfolders=preserve_subfolders,
    )

    orig_size = src.stat().st_size
    source_label = tp7_file.display_path if tp7_file is not None else str(src)

    def _skip_existing(path: Path, fmt: BackupFormat) -> BackupResult | None:
        """Return a skipped result when a valid matching backup exists at `path` (never when force)."""
        if force:
            return None
        existing = check_existing_backup(
            path,
            backup_format=fmt,
            expected_original_size=orig_size,
            include_silent=include_silent,
            source_label=source_label,
            tp7_file=tp7_file,
        )
        if existing is None:
            return None
        if on_stage:
            on_stage(f"Skipping '{Path(src_name).name}' (already backed up at {path.name})")
        if on_progress:
            on_progress(1.0)
        return existing

    skipped = _skip_existing(target_path, backup_format)
    if skipped is not None:
        return skipped

    if on_stage:
        on_stage(f"Analyzing '{src.name}' for lossless {backup_format.upper()} backup...")

    analysis = analyze_wav_file(
        wav_path=src,
        threshold_db=threshold_db,
        track_names=track_names,
        profile=profile,
        on_progress=(lambda p: on_progress(0.35 * max(0.0, min(1.0, p)))) if on_progress else None,
    )

    if backup_format == "mka" and not (analysis.stereo_pairs if include_silent else analysis.active_pairs):
        # Matroska needs at least one audio track; an all-silent recording keeps the stem-less `.tp7/` bundle.
        backup_format = "flac"
        target_path = get_backup_target_path(
            output_dir,
            src_name,
            folder_path=folder_path,
            backup_format=backup_format,
            preserve_subfolders=preserve_subfolders,
        )
        # The fallback retargeted the archive: re-run the skip check on the new target.
        skipped = _skip_existing(target_path, backup_format)
        if skipped is not None:
            return skipped

    if not force and target_path.exists():
        # Issue #24: an existing target that is not a valid matching backup (foreign file,
        # session archive, or a backup made with different settings) is refused instead of
        # being silently overwritten; --force explicitly overrides the refusal.
        raise BackupError(
            f"Refusing to overwrite existing target '{target_path}': it is not a valid matching "
            f"{backup_format} backup of '{src.name}'. Choose a fresh output directory or pass --force to overwrite."
        )

    if backup_format == "wv":
        if on_stage:
            on_stage(f"Encoding WavPack archive '{target_path.name}'...")
        tmp_wv = target_path.with_name(f".{target_path.name}.tmp")
        try:
            encode_wav_to_wv(src, tmp_wv)
            target_path.parent.mkdir(parents=True, exist_ok=True)
            if force:
                tmp_wv.replace(target_path)
            else:
                publish_no_clobber(tmp_wv, target_path, _no_clobber_error)
        finally:
            tmp_wv.unlink(missing_ok=True)
        if on_progress:
            on_progress(1.0)
        return BackupResult(
            source_label=source_label,
            backup_path=target_path,
            backup_format="wv",
            original_size_bytes=analysis.file_size_bytes,
            compressed_size_bytes=target_path.stat().st_size,
            active_pair_count=len(analysis.active_pairs),
            total_pair_count=len(analysis.stereo_pairs),
            skipped=False,
            tp7_file=tp7_file,
        )

    # `.tp7/` FLAC bundle mode
    with open(src, "rb") as fp:
        hdr = _read_wav_headers(fp)
    riff_header_b64, riff_trailer_b64 = _read_riff_slices(
        src,
        data_offset=int(hdr["data_offset"]),
        data_size=int(hdr["data_size"]),
        file_size=int(hdr["file_size"]),
    )

    target_pairs = list(analysis.stereo_pairs) if include_silent else list(analysis.active_pairs)

    target_path.parent.mkdir(parents=True, exist_ok=True)
    staging_dir = Path(tempfile.mkdtemp(prefix=f".{target_path.stem}_", dir=str(target_path.parent)))
    try:
        stem_map: dict[int, str] = {}
        if target_pairs:
            with tempfile.TemporaryDirectory(prefix="stlipseven_bkp_stems_") as raw_stems_dir:
                if on_stage:
                    on_stage(f"Extracting {len(target_pairs)} stereo pair(s) from '{src.name}'...")
                extracted = extract_stereo_stems(
                    analysis=analysis,
                    output_dir=raw_stems_dir,
                    include_silent=include_silent,
                    on_progress=(
                        (lambda p: on_progress(0.35 + 0.30 * max(0.0, min(1.0, p))))
                        if on_progress
                        else None
                    ),
                )
                total_stems = len(extracted)
                for idx, pair in enumerate(extracted):
                    if pair.stem_path is None:
                        continue
                    if on_stage:
                        on_stage(
                            f"Compressing pair {pair.pair_index} (Ch {pair.left_channel}-{pair.right_channel}) "
                            f"[{idx + 1}/{total_stems}]..."
                        )
                    stem_base = f"pair{pair.pair_index}_ch{pair.left_channel}-{pair.right_channel}"
                    compressed_stem = encode_stem_lossless(
                        pair.stem_path,
                        staging_dir,
                        stem_base,
                        bit_depth=analysis.bit_depth,
                        sample_format=analysis.sample_format,
                        allow_xz=backup_format != "mka",
                    )
                    stem_map[pair.pair_index] = compressed_stem.name
                    if on_progress and total_stems > 0:
                        on_progress(0.65 + 0.30 * ((idx + 1) / float(total_stems)))

        def _clean_db(val: float) -> float | None:
            return None if val == float("-inf") else round(val, 4)

        manifest = {
            "format_version": BACKUP_FORMAT_VERSION,
            "backup_format": backup_format,
            "source_filename": Path(src_name).name,
            "tp7_file": tp7_file.to_dict() if tp7_file is not None else None,
            "original_size_bytes": int(analysis.file_size_bytes),
            "sample_rate": int(analysis.sample_rate),
            "bit_depth": int(analysis.bit_depth),
            "sample_format": analysis.sample_format,
            "num_channels": int(analysis.num_channels),
            "num_frames": int(analysis.num_frames),
            "duration_seconds": float(analysis.duration_seconds),
            "threshold_db": float(analysis.threshold_db),
            "include_silent": bool(include_silent),
            "metadata_bpm": analysis.metadata_bpm,
            "detected_bpm": analysis.detected_bpm,
            "tempo_pair_index": analysis.tempo_pair_index,
            "beat_offset_seconds": float(analysis.beat_offset_seconds),
            "metadata_root": analysis.metadata_root,
            "detected_root": analysis.detected_root,
            "detected_scale": analysis.detected_scale,
            "key_confidence": analysis.key_confidence,
            "bwf": analysis.bwf.to_dict() if analysis.bwf is not None else None,
            "cue_markers": [c.to_dict() for c in analysis.cue_markers],
            "stereo_pairs": [
                {
                    "pair_index": p.pair_index,
                    "left_channel": p.left_channel,
                    "right_channel": p.right_channel,
                    "name": p.name,
                    "peak_dbfs": _clean_db(p.peak_dbfs),
                    "rms_dbfs": _clean_db(p.rms_dbfs),
                    "left_peak_dbfs": _clean_db(p.left_peak_dbfs),
                    "right_peak_dbfs": _clean_db(p.right_peak_dbfs),
                    "has_audio": bool(p.has_audio),
                    "is_digital_zero": bool(p.is_digital_zero),
                    "flac_filename": stem_map.get(p.pair_index),
                }
                for p in analysis.stereo_pairs
            ],
            "riff_header_b64": riff_header_b64,
            "riff_trailer_b64": riff_trailer_b64,
        }
        (staging_dir / "manifest.json").write_text(
            json.dumps(manifest, indent=2),
            encoding="utf-8",
        )

        if backup_format == "mka":
            if on_stage:
                on_stage(f"Muxing Matroska archive '{target_path.name}'...")
            stem_tracks = [
                (p.name, staging_dir / stem_map[p.pair_index])
                for p in sorted(target_pairs, key=lambda q: q.pair_index)
                if p.pair_index in stem_map
            ]
            tmp_mka = target_path.with_name(f".{target_path.name}.tmp")
            try:
                _mux_mka(stem_tracks, staging_dir / "manifest.json", tmp_mka)
                if force:
                    if target_path.is_dir():
                        shutil.rmtree(target_path)
                    tmp_mka.replace(target_path)
                else:
                    publish_no_clobber(tmp_mka, target_path, _no_clobber_error)
            finally:
                tmp_mka.unlink(missing_ok=True)
            shutil.rmtree(staging_dir, ignore_errors=True)
        else:
            if force:
                if target_path.exists():
                    shutil.rmtree(target_path)
                staging_dir.rename(target_path)
            else:
                if target_path.exists():
                    # Race-only: the pre-encoding refusal already fired for this target.
                    raise _no_clobber_error(target_path)
                staging_dir.rename(target_path)
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise

    if on_progress:
        on_progress(1.0)

    return BackupResult(
        source_label=source_label,
        backup_path=target_path,
        backup_format=backup_format,
        original_size_bytes=analysis.file_size_bytes,
        compressed_size_bytes=(
            target_path.stat().st_size if backup_format == "mka" else _dir_size_bytes(target_path)
        ),
        active_pair_count=len(analysis.active_pairs),
        total_pair_count=len(analysis.stereo_pairs),
        skipped=False,
        tp7_file=tp7_file,
    )


def _insert_stereo_pair_bytes(
    src_mv: memoryview,
    dst_buf: bytearray,
    left_ch_idx: int,
    right_ch_idx: int,
    num_channels: int,
    sampwidth: int,
    num_frames: int,
) -> None:
    """Interleave a 2-channel stereo buffer `(L, R)` into an N-channel output buffer."""
    pair_stride = 2 * sampwidth
    stride = num_channels * sampwidth
    dst_mv = memoryview(dst_buf)[: num_frames * stride]

    if right_ch_idx == left_ch_idx:
        # Odd trailing mono channel stored duplicated in L/R stem
        left_offset = left_ch_idx * sampwidth
        for b in range(sampwidth):
            dst_mv[left_offset + b :: stride] = src_mv[b::pair_stride]
        return

    left_offset = left_ch_idx * sampwidth
    right_offset = right_ch_idx * sampwidth

    if right_ch_idx == left_ch_idx + 1:
        if sampwidth == 4 and (stride % 8 == 0) and (left_offset % 8 == 0):
            with src_mv.cast("Q") as src_u64, dst_mv.cast("Q") as dst_u64:
                dst_u64[left_offset // 8 :: stride // 8] = src_u64[:]
            return
        if sampwidth == 4 and (stride % 4 == 0) and (left_offset % 4 == 0):
            with src_mv.cast("I") as src_u32, dst_mv.cast("I") as dst_u32:
                u32_stride = stride // 4
                u32_off = left_offset // 4
                dst_u32[u32_off :: u32_stride] = src_u32[0::2]
                dst_u32[u32_off + 1 :: u32_stride] = src_u32[1::2]
            return
        if sampwidth == 3 and (stride % 2 == 0) and (left_offset % 2 == 0):
            with src_mv.cast("H") as src_u16, dst_mv.cast("H") as dst_u16:
                u16_stride = stride // 2
                u16_off = left_offset // 2
                dst_u16[u16_off :: u16_stride] = src_u16[0::3]
                dst_u16[u16_off + 1 :: u16_stride] = src_u16[1::3]
                dst_u16[u16_off + 2 :: u16_stride] = src_u16[2::3]
            return
        if sampwidth == 2 and (stride % 4 == 0) and (left_offset % 4 == 0):
            with src_mv.cast("I") as src_u32, dst_mv.cast("I") as dst_u32:
                dst_u32[left_offset // 4 :: stride // 4] = src_u32[:]
            return
        for b in range(pair_stride):
            dst_mv[left_offset + b :: stride] = src_mv[b::pair_stride]
    else:
        for b in range(sampwidth):
            dst_mv[left_offset + b :: stride] = src_mv[b::pair_stride]
            dst_mv[right_offset + b :: stride] = src_mv[sampwidth + b :: pair_stride]


def _synthesize_multitrack_wav_header(
    num_channels: int,
    sample_rate: int,
    bit_depth: int,
    sample_format: Literal["pcm", "float"],
    num_frames: int,
) -> bytes:
    sampwidth = bit_depth // 8
    block_align = num_channels * sampwidth
    byte_rate = sample_rate * block_align
    data_size = num_frames * block_align
    riff_size = 36 + data_size
    audio_fmt = WAVE_FORMAT_IEEE_FLOAT if sample_format == "float" else WAVE_FORMAT_PCM
    if data_size > 0xFFFFFFFF or riff_size > 0xFFFFFFFF:
        return struct.pack(
            "<4sI4s4sIQQQI4sIHHIIHH4sI",
            b"RF64",
            0xFFFFFFFF,
            b"WAVE",
            b"ds64",
            28,
            72 + data_size,
            data_size,
            num_frames,
            0,
            b"fmt ",
            16,
            audio_fmt,
            num_channels,
            sample_rate,
            byte_rate,
            block_align,
            bit_depth,
            b"data",
            0xFFFFFFFF,
        )
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        riff_size,
        b"WAVE",
        b"fmt ",
        16,
        audio_fmt,
        num_channels,
        sample_rate,
        byte_rate,
        block_align,
        bit_depth,
        b"data",
        data_size,
    )


def restore_backup(
    backup_path: str | Path,
    output_path: str | Path | None = None,
    *,
    force: bool = False,
    on_stage: Callable[[str], None] | None = None,
    on_progress: Callable[[float], None] | None = None,
) -> RestoreResult:
    """Restore a `.tp7/` backup bundle or `.wv` archive back into a multitrack `.wav` file.

    Issue #24: an existing output file is refused unless `force` is set (session
    archives never reach this function — they restore through `restore_session_archive`,
    which always refuses to overwrite).
    """
    resolved = resolve_backup_path(backup_path)
    if resolved is None:
        raise BackupError(
            f"Not a recognized StlipSeven backup (expected `.tp7/` folder, `.wv` or `.mka` file): {backup_path}"
        )
    bkp_path, bkp_fmt = resolved

    def _resolve_dest(default_filename: str) -> Path:
        if output_path is None:
            return (bkp_path.parent / default_filename).resolve()
        out_p = Path(output_path).expanduser().resolve()
        if out_p.is_dir() or (not out_p.suffix.lower().endswith(".wav") and not out_p.exists()):
            # Treat explicit directory or non-.wav directory path as folder target
            if str(output_path).endswith(("/", os.sep)) or out_p.is_dir() or not out_p.suffix:
                out_p.mkdir(parents=True, exist_ok=True)
                return (out_p / default_filename).resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        return out_p

    if bkp_fmt == "wv":
        default_name = f"{bkp_path.stem}.wav"
        dest_wav = _resolve_dest(default_name)
        if not force and dest_wav.exists():
            raise BackupError(
                f"Refusing to overwrite existing file '{dest_wav}'. Choose a fresh output path or pass --force to overwrite."
            )
        if on_stage:
            on_stage(f"Unpacking WavPack backup '{bkp_path.name}' -> '{dest_wav.name}'...")
        tmp_wav = dest_wav.with_name(f".{dest_wav.name}.tmp")
        try:
            decode_wv_to_wav(bkp_path, tmp_wav)
            if force:
                tmp_wav.replace(dest_wav)
            else:
                publish_no_clobber(tmp_wav, dest_wav, _no_clobber_error)
        finally:
            tmp_wav.unlink(missing_ok=True)
        with open(dest_wav, "rb") as fp:
            hdr = _read_wav_headers(fp)
        num_frames = int(hdr["data_size"]) // int(hdr["block_align"]) if hdr["block_align"] > 0 else 0
        if on_progress:
            on_progress(1.0)
        return RestoreResult(
            backup_path=bkp_path,
            restored_wav_path=dest_wav,
            backup_format="wv",
            num_channels=int(hdr["num_channels"]),
            sample_rate=int(hdr["sample_rate"]),
            bit_depth=int(hdr["bit_depth"]),
            num_frames=num_frames,
            file_size_bytes=dest_wav.stat().st_size,
        )

    manifest = _load_manifest(bkp_path)
    raw_source = str(manifest.get("source_filename") or f"{bkp_path.stem}.wav")
    source_filename = sanitize_path_component(
        Path(raw_source.replace("\\", "/")).name,
        fallback=f"{bkp_path.stem}.wav",
    )
    if not source_filename.lower().endswith(".wav"):
        source_filename = f"{source_filename}.wav"
    dest_wav = _resolve_dest(source_filename)
    if not force and dest_wav.exists():
        raise BackupError(
            f"Refusing to overwrite existing file '{dest_wav}'. Choose a fresh output path or pass --force to overwrite."
        )

    num_channels = int(manifest["num_channels"])
    sample_rate = int(manifest["sample_rate"])
    bit_depth = int(manifest["bit_depth"])
    sample_format: Literal["pcm", "float"] = (
        "float" if str(manifest.get("sample_format", "pcm")).lower() == "float" else "pcm"
    )
    num_frames = int(manifest["num_frames"])
    sampwidth = bit_depth // 8
    stride = num_channels * sampwidth

    pairs_data = manifest.get("stereo_pairs") or []
    hdr_b64 = str(manifest.get("riff_header_b64") or "")
    trailer_b64 = str(manifest.get("riff_trailer_b64") or "")
    hdr_bytes = (
        base64.b64decode(hdr_b64)
        if hdr_b64
        else _synthesize_multitrack_wav_header(num_channels, sample_rate, bit_depth, sample_format, num_frames)
    )
    trailer_bytes = base64.b64decode(trailer_b64) if trailer_b64 else b""

    tmp_wav = dest_wav.with_name(f".{dest_wav.name}.tmp")
    with tempfile.TemporaryDirectory(prefix="stlipseven_restore_") as tmp_dir:
        tmp_dir_p = Path(tmp_dir)
        decoded_sources: list[tuple[int, int, Any, int]] = []
        present_pairs = [p for p in pairs_data if p.get("flac_filename")]
        total_dec = len(present_pairs)
        stems_root = bkp_path
        if bkp_fmt == "mka":
            if on_stage:
                on_stage(f"Extracting tracks from '{bkp_path.name}'...")
            stems_root = _unpack_mka_stems(bkp_path, tmp_dir_p / "mka_stems", manifest)
        try:
            for idx, p in enumerate(present_pairs):
                stem_file = _resolve_manifest_stem_path(stems_root, str(p["flac_filename"]))
                if not stem_file.is_file():
                    raise BackupError(f"Missing compressed stem '{stem_file.name}' in '{bkp_path}'.")
                if on_stage:
                    on_stage(f"Decoding stem '{stem_file.name}' [{idx + 1}/{total_dec}]...")
                dec_wav = tmp_dir_p / f"pair_{p['pair_index']}.wav"
                decode_stem_lossless(
                    stem_file,
                    dec_wav,
                    bit_depth=bit_depth,
                    sample_format=sample_format,
                )
                fp_stem = open(dec_wav, "rb")
                s_hdr = _read_wav_headers(fp_stem)
                fp_stem.seek(int(s_hdr["data_offset"]))
                decoded_sources.append(
                    (
                        int(p["left_channel"]) - 1,
                        int(p["right_channel"]) - 1,
                        fp_stem,
                        int(s_hdr["block_align"]),
                    )
                )
                if on_progress and total_dec > 0:
                    on_progress(0.45 * ((idx + 1) / float(total_dec)))

            if on_stage:
                on_stage(f"Re-interleaving {num_channels}-channel WAV '{dest_wav.name}'...")

            dest_wav.parent.mkdir(parents=True, exist_ok=True)
            out_buf = bytearray(min(DEFAULT_CHUNK_FRAMES, max(1, num_frames)) * stride)
            with open(tmp_wav, "wb", buffering=1024 * 1024) as out_fp:
                out_fp.write(hdr_bytes)
                frames_done = 0
                while frames_done < num_frames:
                    to_read = min(DEFAULT_CHUNK_FRAMES, num_frames - frames_done)
                    chunk_out_bytes = to_read * stride
                    # Clear buffer so omitted silent pairs are exact digital zeros
                    out_buf[:chunk_out_bytes] = b"\x00" * chunk_out_bytes
                    for l_idx, r_idx, fp_stem, stem_align in decoded_sources:
                        raw_stem = fp_stem.read(to_read * stem_align)
                        actual_frames = len(raw_stem) // stem_align if stem_align > 0 else 0
                        if actual_frames <= 0:
                            continue
                        mv_stem = memoryview(raw_stem)[: actual_frames * stem_align]
                        _insert_stereo_pair_bytes(
                            mv_stem,
                            out_buf,
                            l_idx,
                            r_idx,
                            num_channels,
                            sampwidth,
                            actual_frames,
                        )
                        mv_stem.release()
                    out_fp.write(memoryview(out_buf)[:chunk_out_bytes])
                    frames_done += to_read
                    if on_progress and num_frames > 0:
                        on_progress(0.45 + 0.55 * min(1.0, frames_done / float(num_frames)))
                if trailer_bytes:
                    out_fp.write(trailer_bytes)

            if force:
                tmp_wav.replace(dest_wav)
            else:
                publish_no_clobber(tmp_wav, dest_wav, _no_clobber_error)
        finally:
            for _l, _r, fp_stem, _ba in decoded_sources:
                fp_stem.close()
            tmp_wav.unlink(missing_ok=True)

    if on_progress:
        on_progress(1.0)

    return RestoreResult(
        backup_path=bkp_path,
        restored_wav_path=dest_wav,
        backup_format=bkp_fmt,
        num_channels=num_channels,
        sample_rate=sample_rate,
        bit_depth=bit_depth,
        num_frames=num_frames,
        file_size_bytes=dest_wav.stat().st_size,
    )


# ---------------------------------------------------------------------------
# Direct Inspection & Conversion of `.tp7/` Backups
# ---------------------------------------------------------------------------


def load_analysis_from_tp7_backup(
    backup_path: str | Path,
    *,
    threshold_db: float = -70.0,
    profile: str = "default",
    track_names: dict[int, str] | None = None,
    tempo_track: int | None = None,
    on_progress: Callable[[float], None] | None = None,
) -> WavAnalysis:
    """Reconstruct a `WavAnalysis` directly from a `<stem>.tp7/manifest.json` bundle."""
    resolved = resolve_backup_path(backup_path)
    if resolved is None or resolved[1] not in ("flac", "mka"):
        raise BackupError(f"Expected a `.tp7/` backup directory or `.mka` file: {backup_path}")
    bkp_dir = resolved[0]
    manifest = _load_manifest(bkp_dir)

    sample_rate = int(manifest["sample_rate"])
    bit_depth = int(manifest["bit_depth"])
    sample_format: Literal["pcm", "float"] = (
        "float" if str(manifest.get("sample_format", "pcm")).lower() == "float" else "pcm"
    )
    num_channels = int(manifest["num_channels"])
    num_frames = int(manifest["num_frames"])
    duration_seconds = float(manifest["duration_seconds"])
    orig_size = int(manifest["original_size_bytes"])

    base_names = TP7_PRESET_PROFILES.get(profile, DEFAULT_TP7_PAIR_NAMES)
    merged_names = {**base_names, **(track_names or {})}

    stereo_pairs: list[StereoPairInfo] = []
    pair_file_map: dict[int, str] = {}
    for entry in manifest.get("stereo_pairs") or []:
        p_idx = int(entry["pair_index"])
        l_ch = int(entry["left_channel"])
        r_ch = int(entry["right_channel"])
        default_name = f"Track {p_idx} (Ch {l_ch}-{r_ch})"
        name = merged_names.get(p_idx, default_name)
        raw_peak = entry.get("peak_dbfs")
        raw_rms = entry.get("rms_dbfs")
        raw_l = entry.get("left_peak_dbfs")
        raw_r = entry.get("right_peak_dbfs")
        peak_db = float("-inf") if raw_peak is None else float(raw_peak)
        rms_db = float("-inf") if raw_rms is None else float(raw_rms)
        l_db = float("-inf") if raw_l is None else float(raw_l)
        r_db = float("-inf") if raw_r is None else float(raw_r)
        is_zero = bool(entry.get("is_digital_zero", peak_db == float("-inf")))
        has_audio = (not is_zero) and (peak_db > threshold_db)
        flac_fname = entry.get("flac_filename")
        if flac_fname:
            pair_file_map[p_idx] = str(flac_fname)
        stereo_pairs.append(
            StereoPairInfo(
                pair_index=p_idx,
                left_channel=l_ch,
                right_channel=r_ch,
                name=name,
                peak_dbfs=peak_db,
                rms_dbfs=rms_db,
                left_peak_dbfs=l_db,
                right_peak_dbfs=r_db,
                has_audio=has_audio,
                is_digital_zero=is_zero,
                stem_filename=f"Track_{p_idx:02d}_Ch{l_ch}-{r_ch}.wav",
            )
        )

    bwf_raw = manifest.get("bwf")
    bwf = (
        BwfMetadata(
            description=str(bwf_raw.get("description") or ""),
            originator=str(bwf_raw.get("originator") or ""),
            originator_reference=str(bwf_raw.get("originator_reference") or ""),
            origination_date=str(bwf_raw.get("origination_date") or ""),
            origination_time=str(bwf_raw.get("origination_time") or ""),
            time_reference_samples=int(bwf_raw.get("time_reference_samples") or 0),
        )
        if isinstance(bwf_raw, dict)
        else None
    )

    cues = [
        CueMarker(
            cue_id=int(c["cue_id"]),
            sample_offset=int(c["sample_offset"]),
            time_seconds=float(c["time_seconds"]),
            label=str(c.get("label") or ""),
        )
        for c in (manifest.get("cue_markers") or [])
    ]

    detected_bpm = manifest.get("detected_bpm")
    metadata_bpm = manifest.get("metadata_bpm")
    tempo_pair_index = manifest.get("tempo_pair_index")
    beat_offset_seconds = float(manifest.get("beat_offset_seconds") or 0.0)

    if tempo_track is not None:
        selected = next((p for p in stereo_pairs if p.pair_index == tempo_track), None)
        if selected is None:
            raise ValueError(
                f"Tempo track {tempo_track} is out of range for this {len(stereo_pairs)}-track backup."
            )
        if tempo_track != tempo_pair_index and tempo_track in pair_file_map:
            with tempfile.TemporaryDirectory(prefix="stlipseven_tpo_") as tmp_dir:
                stems_root = (
                    _unpack_mka_stems(bkp_dir, Path(tmp_dir) / "mka_stems", manifest, {tempo_track})
                    if resolved[1] == "mka"
                    else bkp_dir
                )
                stem_file = stems_root / pair_file_map[tempo_track]
                if stem_file.is_file():
                    dec_wav = Path(tmp_dir) / "anchor.wav"
                    decode_stem_lossless(
                        stem_file,
                        dec_wav,
                        bit_depth=bit_depth,
                        sample_format=sample_format,
                    )
                    with open(dec_wav, "rb") as fp_a:
                        s_hdr = _read_wav_headers(fp_a)
                        new_bpm, _conf = detect_audio_tempo(
                            fp=fp_a,
                            data_offset=s_hdr["data_offset"],
                            data_size=s_hdr["data_size"],
                            num_channels=s_hdr["num_channels"],
                            sample_rate=s_hdr["sample_rate"],
                            bit_depth=s_hdr["bit_depth"],
                            active_channel_indices=[0, 1] if s_hdr["num_channels"] >= 2 else [0],
                            sample_format=s_hdr["sample_format"],
                        )
                        phase_bpm = new_bpm if (new_bpm and new_bpm > 0) else metadata_bpm
                        new_offset = (
                            detect_beat_offset(
                                fp=fp_a,
                                data_offset=s_hdr["data_offset"],
                                data_size=s_hdr["data_size"],
                                num_channels=s_hdr["num_channels"],
                                sample_rate=s_hdr["sample_rate"],
                                bit_depth=s_hdr["bit_depth"],
                                bpm=phase_bpm,
                                active_channel_indices=[0, 1] if s_hdr["num_channels"] >= 2 else [0],
                                sample_format=s_hdr["sample_format"],
                            )
                            if phase_bpm and phase_bpm > 0
                            else 0.0
                        )
                    detected_bpm = new_bpm
                    beat_offset_seconds = new_offset
        tempo_pair_index = tempo_track

    if on_progress:
        on_progress(1.0)

    return WavAnalysis(
        source_path=bkp_dir,
        sample_rate=sample_rate,
        bit_depth=bit_depth,
        sample_format=sample_format,
        num_channels=num_channels,
        num_frames=num_frames,
        duration_seconds=duration_seconds,
        file_size_bytes=orig_size,
        threshold_db=threshold_db,
        stereo_pairs=stereo_pairs,
        cue_markers=cues,
        bwf=bwf,
        metadata_bpm=float(metadata_bpm) if metadata_bpm is not None else None,
        detected_bpm=float(detected_bpm) if detected_bpm is not None else None,
        tempo_pair_index=int(tempo_pair_index) if tempo_pair_index is not None else None,
        beat_offset_seconds=beat_offset_seconds,
        metadata_root=manifest.get("metadata_root"),
        detected_root=manifest.get("detected_root"),
        detected_scale=manifest.get("detected_scale"),
        key_confidence=float(manifest["key_confidence"]) if manifest.get("key_confidence") is not None else None,
    )


def estimate_backup_beat_offset(
    backup_path: str | Path,
    bpm: float,
    pair_index: int | None = None,
) -> float:
    """Compute the beat start offset (seconds) for a `.tp7/` backup at a given BPM."""
    resolved = resolve_backup_path(backup_path)
    if resolved is None or resolved[1] not in ("flac", "mka"):
        return 0.0
    bkp_dir = resolved[0]
    manifest = _load_manifest(bkp_dir)
    pairs = manifest.get("stereo_pairs") or []
    target_entry = None
    if pair_index is not None:
        target_entry = next((p for p in pairs if int(p["pair_index"]) == pair_index), None)
    if target_entry is None:
        target_entry = next((p for p in pairs if p.get("flac_filename")), None)
    if target_entry is None or not target_entry.get("flac_filename"):
        return 0.0
    bit_depth = int(manifest["bit_depth"])
    sample_format: Literal["pcm", "float"] = (
        "float" if str(manifest.get("sample_format", "pcm")).lower() == "float" else "pcm"
    )
    with tempfile.TemporaryDirectory(prefix="stlipseven_bkp_off_") as tmp_dir:
        stems_root = (
            _unpack_mka_stems(bkp_dir, Path(tmp_dir) / "mka_stems", manifest, {int(target_entry["pair_index"])})
            if resolved[1] == "mka"
            else bkp_dir
        )
        stem_file = stems_root / str(target_entry["flac_filename"])
        if not stem_file.is_file():
            return 0.0
        dec_wav = Path(tmp_dir) / "anchor.wav"
        decode_stem_lossless(stem_file, dec_wav, bit_depth=bit_depth, sample_format=sample_format)
        with open(dec_wav, "rb") as fp:
            hdr = _read_wav_headers(fp)
            return detect_beat_offset(
                fp=fp,
                data_offset=hdr["data_offset"],
                data_size=hdr["data_size"],
                num_channels=hdr["num_channels"],
                sample_rate=hdr["sample_rate"],
                bit_depth=hdr["bit_depth"],
                bpm=bpm,
                active_channel_indices=[0, 1] if hdr["num_channels"] >= 2 else [0],
                sample_format=hdr["sample_format"],
            )


def _write_silent_stereo_wav(
    out_path: Path,
    *,
    sample_rate: int,
    bit_depth: int,
    sample_format: Literal["pcm", "float"],
    num_frames: int,
) -> None:
    block_align = 2 * (bit_depth // 8)
    total_bytes = num_frames * block_align
    zero_chunk = b"\x00" * min(total_bytes, DEFAULT_CHUNK_FRAMES * block_align)
    with open(out_path, "wb", buffering=1024 * 1024) as fp:
        _write_stereo_wav_header(
            fp,
            sample_rate=sample_rate,
            bit_depth=bit_depth,
            sample_format=sample_format,
            num_frames=num_frames,
        )
        written = 0
        while written < total_bytes:
            n = min(len(zero_chunk), total_bytes - written)
            fp.write(zero_chunk[:n] if n < len(zero_chunk) else zero_chunk)
            written += n


def extract_stems_from_tp7_backup(
    backup_path: str | Path,
    analysis: WavAnalysis,
    output_dir: str | Path,
    *,
    include_silent: bool = False,
    on_progress: Callable[[float], None] | None = None,
) -> list[StereoPairInfo]:
    """Decode active (or all) stereo stems from a `.tp7/` backup into WAV stems inside `output_dir`."""
    resolved = resolve_backup_path(backup_path)
    if resolved is None or resolved[1] not in ("flac", "mka"):
        raise BackupError(f"Expected a `.tp7/` backup directory or `.mka` file: {backup_path}")
    bkp_dir = resolved[0]
    manifest = _load_manifest(bkp_dir)
    target_dir = Path(output_dir).expanduser().resolve()
    target_dir.mkdir(parents=True, exist_ok=True)

    pairs_to_extract = list(analysis.stereo_pairs) if include_silent else list(analysis.active_pairs)
    if not pairs_to_extract:
        return []

    if resolved[1] == "mka":
        with tempfile.TemporaryDirectory(prefix="stlipseven_mka_stems_") as unpack_dir:
            stems_root = _unpack_mka_stems(
                bkp_dir, Path(unpack_dir), manifest, {p.pair_index for p in pairs_to_extract}
            )
            return _decode_backup_stems(stems_root, manifest, analysis, pairs_to_extract, target_dir, on_progress)
    return _decode_backup_stems(bkp_dir, manifest, analysis, pairs_to_extract, target_dir, on_progress)


def _decode_backup_stems(
    bkp_dir: Path,
    manifest: dict[str, Any],
    analysis: WavAnalysis,
    pairs_to_extract: list[StereoPairInfo],
    target_dir: Path,
    on_progress: Callable[[float], None] | None,
) -> list[StereoPairInfo]:

    manifest_by_idx = {int(p["pair_index"]): p for p in (manifest.get("stereo_pairs") or [])}
    total = len(pairs_to_extract)
    for idx, pair in enumerate(pairs_to_extract):
        out_path = target_dir / pair.stem_filename
        pair.stem_path = out_path
        entry = manifest_by_idx.get(pair.pair_index, {})
        stem_name = entry.get("flac_filename")
        if stem_name:
            src_stem = _resolve_manifest_stem_path(bkp_dir, str(stem_name))
            if not src_stem.is_file():
                raise BackupError(f"Missing compressed stem '{src_stem.name}' in '{bkp_dir}'.")
            decode_stem_lossless(
                src_stem,
                out_path,
                bit_depth=analysis.bit_depth,
                sample_format=analysis.sample_format,
            )
        else:
            _write_silent_stereo_wav(
                out_path,
                sample_rate=analysis.sample_rate,
                bit_depth=analysis.bit_depth,
                sample_format=analysis.sample_format,
                num_frames=analysis.num_frames,
            )
        if on_progress and total > 0:
            on_progress(min(1.0, (idx + 1) / float(total)))

    return pairs_to_extract


# ---------------------------------------------------------------------------
# Format-to-Format Repack (mka / flac / wv / wav)
# ---------------------------------------------------------------------------


def _is_session_archive_file(path: Path) -> bool:
    """Content-sniff for a StlipSeven session archive (session.json attachment).

    The import stays function-local: `stlipseven.session_archive` imports this
    module, so a module-level import here would be circular.
    """
    from stlipseven.session_archive import is_session_archive

    return is_session_archive(path)


def resolve_repack_source(path: str | Path) -> tuple[Path, RepackFormat] | None:
    """Return `(resolved_path, format)` if `path` is a `.tp7/` bundle, `.mka`, `.wv`, or `.wav`."""
    resolved = resolve_backup_path(path)
    if resolved is not None:
        return resolved
    p = Path(path).expanduser()
    if p.is_file() and p.suffix.lower() == ".wav":
        return p.resolve(), "wav"
    return None


def _path_size_bytes(path: Path) -> int:
    if path.is_dir():
        return _dir_size_bytes(path)
    if path.is_file():
        return path.stat().st_size
    return 0


def _verify_repack_target(target_path: Path, target_format: RepackFormat) -> bool:
    """Verify that `target_path` is a valid, non-empty artifact for `target_format`."""
    if target_format == "mka":
        if not target_path.is_file() or target_path.stat().st_size <= 0:
            return False
        try:
            _load_mka_manifest(target_path)
            return True
        except Exception:
            return False
    if target_format == "flac":
        manifest_path = target_path / "manifest.json"
        if not target_path.is_dir() or not manifest_path.is_file():
            return False
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            return False
        if not isinstance(manifest, dict):
            return False
        for p in manifest.get("stereo_pairs") or []:
            stem_name = p.get("flac_filename") if isinstance(p, dict) else None
            if stem_name:
                try:
                    stem_path = _resolve_manifest_stem_path(target_path, str(stem_name))
                except BackupError:
                    return False
                if not stem_path.is_file():
                    return False
        return True
    return target_path.is_file() and target_path.stat().st_size > 0


def _repack_tp7_to_mka(
    src_dir: Path,
    target_path: Path,
    *,
    on_stage: Callable[[str], None] | None = None,
    on_progress: Callable[[float], None] | None = None,
) -> None:
    """Fast-path repack from `.tp7/` bundle to `.mka` without re-encoding FLAC stems."""
    _require_mkv_tool("mkvmerge")
    _require_mkv_tool("mkvextract")
    manifest_path = src_dir / "manifest.json"
    if not manifest_path.is_file():
        raise BackupError(f"Missing manifest.json in '{src_dir}'.")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if str(manifest.get("sample_format") or "").lower() == "float":
        raise BackupError(
            "Cannot repack 32-bit IEEE float .tp7/ bundle to .mka (mkvextract does not support A_PCM/FLOAT/IEEE extraction)."
        )
    present = sorted(
        (p for p in (manifest.get("stereo_pairs") or []) if p.get("flac_filename")),
        key=lambda p: int(p["pair_index"]),
    )
    if not present:
        raise BackupError(
            "Cannot repack an all-silent .tp7/ bundle to .mka (Matroska requires at least one audio track)."
        )

    if on_stage:
        on_stage(f"Repacking '{src_dir.name}' -> '{target_path.name}' (fast path)...")
    if on_progress:
        on_progress(0.1)

    with tempfile.TemporaryDirectory(prefix=".repack_mka_", dir=str(target_path.parent)) as tmp_dir:
        staging_dir = Path(tmp_dir)
        stem_tracks: list[tuple[str, Path]] = []
        total = len(present)
        for idx, entry in enumerate(present):
            src_stem = _resolve_manifest_stem_path(src_dir, str(entry["flac_filename"]))
            if not src_stem.is_file():
                raise BackupError(f"Missing compressed stem '{src_stem.name}' in '{src_dir}'.")
            track_name = str(entry.get("name") or f"Pair {entry['pair_index']}")
            if src_stem.name.lower().endswith(".wav.xz"):
                new_name = src_stem.name[:-3]
                dst_wav = _resolve_manifest_stem_path(staging_dir, new_name)
                with lzma.open(src_stem, "rb") as xz_fp, open(dst_wav, "wb") as dst_fp:
                    while True:
                        chunk = xz_fp.read(1024 * 1024)
                        if not chunk:
                            break
                        dst_fp.write(chunk)
                entry["flac_filename"] = new_name
                stem_tracks.append((track_name, dst_wav))
            else:
                stem_tracks.append((track_name, src_stem))
            if on_progress and total > 0:
                on_progress(0.1 + 0.5 * ((idx + 1) / float(total)))

        manifest["backup_format"] = "mka"
        staged_manifest = staging_dir / "manifest.json"
        staged_manifest.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

        if on_stage:
            on_stage(f"Muxing Matroska archive '{target_path.name}'...")
        tmp_mka = target_path.with_name(f".{target_path.name}.tmp")
        try:
            _mux_mka(stem_tracks, staged_manifest, tmp_mka)
            if target_path.is_dir():
                shutil.rmtree(target_path)
            tmp_mka.replace(target_path)
        finally:
            tmp_mka.unlink(missing_ok=True)
    if on_progress:
        on_progress(1.0)


def _repack_mka_to_tp7(
    src_mka: Path,
    target_path: Path,
    *,
    on_stage: Callable[[str], None] | None = None,
    on_progress: Callable[[float], None] | None = None,
) -> None:
    """Fast-path repack from `.mka` to `.tp7/` bundle without re-encoding FLAC stems."""
    if on_stage:
        on_stage(f"Repacking '{src_mka.name}' -> '{target_path.name}' (fast path)...")
    if on_progress:
        on_progress(0.1)

    manifest = _load_mka_manifest(src_mka)
    staging_dir = Path(
        tempfile.mkdtemp(prefix=f".{target_path.name}.", suffix=".tmp", dir=str(target_path.parent))
    )
    try:
        _unpack_mka_stems(src_mka, staging_dir, manifest)
        if on_progress:
            on_progress(0.6)

        for entry in manifest.get("stereo_pairs") or []:
            fname = entry.get("flac_filename") if isinstance(entry, dict) else None
            if not fname:
                continue
            fname_str = str(fname)
            if fname_str.lower().endswith(".wav"):
                raw_wav = _resolve_manifest_stem_path(staging_dir, fname_str)
                xz_name = f"{fname_str}.xz"
                xz_out = _resolve_manifest_stem_path(staging_dir, xz_name)
                with open(raw_wav, "rb") as src_fp, lzma.open(xz_out, "wb", preset=3) as xz_fp:
                    while True:
                        chunk = src_fp.read(1024 * 1024)
                        if not chunk:
                            break
                        xz_fp.write(chunk)
                raw_wav.unlink(missing_ok=True)
                entry["flac_filename"] = xz_name

        manifest["backup_format"] = "flac"
        (staging_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        if target_path.exists():
            if target_path.is_dir():
                shutil.rmtree(target_path)
            else:
                target_path.unlink()
        staging_dir.rename(target_path)
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise
    if on_progress:
        on_progress(1.0)


def repack_backup(
    source_path: str | Path,
    to_format: RepackFormat,
    output_dir: str | Path | None = None,
    *,
    force: bool = False,
    delete_source: bool = False,
    threshold_db: float = -70.0,
    include_silent: bool = False,
    profile: str = "default",
    track_names: dict[int, str] | None = None,
    on_stage: Callable[[str], None] | None = None,
    on_progress: Callable[[float], None] | None = None,
    cancel_event: CancellationToken | None = None,
) -> RepackResult:
    """Translate a TP-7 backup or WAV recording losslessly to `to_format` (`mka`, `flac`, `wv`, `wav`)."""
    if to_format not in ("flac", "wv", "mka", "wav"):
        raise BackupError(f"Unsupported repack target format: {to_format!r}")

    resolved = resolve_repack_source(source_path)
    if resolved is None:
        raise BackupError(
            f"Unrecognized repack source '{source_path}'. Expected .tp7/ bundle, .mka, .wv, or .wav."
        )
    src_path, src_fmt = resolved
    if _is_session_archive_file(src_path):
        # Issue #10: a session archive has no repack target in v1 — refuse
        # before any output directory or file is created, and never fall back
        # to legacy repacking or another archive format.
        raise BackupError(
            f"'{src_path.name}' is a StlipSeven session archive; session repack is not "
            "available in v1 (a session archive is already a single-file lossless .mka). "
            "Use 'stlipseven inspect', 'stlipseven restore', or 'stlipseven extract' on "
            "the archive, or re-run 'stlipseven session create' on the original sources."
        )
    src_size = _path_size_bytes(src_path)

    dest_dir = Path(output_dir).expanduser().resolve() if output_dir is not None else src_path.parent

    safe_stem = sanitize_path_component(src_path.stem, fallback="TP7_Recording")
    ext = {"flac": ".tp7", "wv": ".wv", "mka": ".mka", "wav": ".wav"}[to_format]
    target_path = dest_dir / f"{safe_stem}{ext}"

    if src_fmt == to_format:
        return RepackResult(
            source_path=src_path,
            source_format=src_fmt,
            target_path=src_path,
            target_format=to_format,
            source_size_bytes=src_size,
            target_size_bytes=src_size,
            fast_path=True,
            skipped=True,
            deleted_source=False,
        )

    is_fast_pair = (src_fmt, to_format) in {("flac", "mka"), ("mka", "flac")}
    if not force and target_path.exists() and _verify_repack_target(target_path, to_format):
        return RepackResult(
            source_path=src_path,
            source_format=src_fmt,
            target_path=target_path,
            target_format=to_format,
            source_size_bytes=src_size,
            target_size_bytes=_path_size_bytes(target_path),
            fast_path=is_fast_pair,
            skipped=True,
            deleted_source=False,
        )

    if not force and target_path.exists():
        # Issue #24: an existing target that failed verification is refused instead of
        # being silently overwritten; --force explicitly overrides the refusal.
        raise BackupError(
            f"Refusing to overwrite existing target '{target_path}': it is not a valid {to_format} repack of "
            f"'{src_path.name}'. Choose a fresh output directory or pass --force to overwrite."
        )
    dest_dir.mkdir(parents=True, exist_ok=True)

    fast_path = False
    if src_fmt == "flac" and to_format == "mka":
        _repack_tp7_to_mka(src_path, target_path, on_stage=on_stage, on_progress=on_progress)
        fast_path = True
    elif src_fmt == "mka" and to_format == "flac":
        _repack_mka_to_tp7(src_path, target_path, on_stage=on_stage, on_progress=on_progress)
        fast_path = True
    elif src_fmt == "wav":
        res = backup_wav_file(
            src_path,
            dest_dir,
            backup_format=to_format,
            threshold_db=threshold_db,
            include_silent=include_silent,
            force=True,
            profile=profile,
            track_names=track_names,
            on_stage=on_stage,
            on_progress=on_progress,
        )
        if res.backup_format != to_format:
            if res.backup_path != src_path:
                if res.backup_path.is_dir():
                    shutil.rmtree(res.backup_path, ignore_errors=True)
                else:
                    res.backup_path.unlink(missing_ok=True)
            raise BackupError(
                f"Cannot repack '{src_path.name}' to .{to_format} (no active audio tracks)."
            )
        target_path = res.backup_path
    elif to_format == "wav":
        res_r = restore_backup(
            src_path,
            target_path,
            force=force,
            on_stage=on_stage,
            on_progress=on_progress,
        )
        target_path = res_r.restored_wav_path
    else:
        with tempfile.TemporaryDirectory(prefix=".repack_wav_", dir=str(dest_dir)) as td:
            tmp_wav = Path(td) / f"{safe_stem}.wav"
            restore_backup(src_path, tmp_wav, force=force, on_stage=on_stage)
            res = backup_wav_file(
                tmp_wav,
                dest_dir,
                backup_format=to_format,
                threshold_db=threshold_db,
                include_silent=include_silent,
                force=True,
                profile=profile,
                track_names=track_names,
                on_stage=on_stage,
                on_progress=on_progress,
            )
            if res.backup_format != to_format:
                if res.backup_path != src_path:
                    if res.backup_path.is_dir():
                        shutil.rmtree(res.backup_path, ignore_errors=True)
                    else:
                        res.backup_path.unlink(missing_ok=True)
                raise BackupError(
                    f"Cannot repack '{src_path.name}' to .{to_format} (no active audio tracks)."
                )
            target_path = res.backup_path

    deleted_source = False
    cancel_requested = cancellation_requested(cancel_event)
    if delete_source and not cancel_requested and target_path.resolve() != src_path.resolve():
        if not _verify_repack_target(target_path, to_format):
            raise BackupError(
                f"Refusing to delete source '{src_path.name}': target '{target_path.name}' failed verification."
            )
        if not cancellation_requested(cancel_event):
            if src_path.is_dir():
                shutil.rmtree(src_path)
            else:
                src_path.unlink()
            deleted_source = True

    return RepackResult(
        source_path=src_path,
        source_format=src_fmt,
        target_path=target_path,
        target_format=to_format,
        source_size_bytes=src_size,
        target_size_bytes=_path_size_bytes(target_path),
        fast_path=fast_path,
        skipped=False,
        deleted_source=deleted_source,
    )


def collect_repack_sources(
    directory: str | Path,
    *,
    from_format: RepackFormat | None = None,
    cancel_event: CancellationToken | None = None,
) -> list[tuple[Path, RepackFormat]]:
    """Recursively collect `.tp7/`, `.mka`, `.wv`, and `.wav` sources, pruning nested bundle subtrees."""
    root_dir = Path(directory).expanduser().resolve()
    if not root_dir.is_dir():
        raise FileNotFoundError(f"Directory not found: '{root_dir}'")

    home_resolved = Path.home().resolve()
    skip_bundle_suffixes = (
        ".logicx",
        " project",
        " logic project",
        ".app",
        ".framework",
        ".bundle",
        ".photoslibrary",
        ".musiclibrary",
        ".tvlibrary",
        ".fcpbundle",
    )
    skip_dir_names = {"node_modules", "__pycache__", ".git"}

    results: list[tuple[Path, RepackFormat]] = []
    for root, dirnames, filenames in os.walk(root_dir, topdown=True):
        if cancellation_requested(cancel_event):
            break
        root_p = Path(root)
        dirnames.sort()
        filenames.sort()
        kept_dirs: list[str] = []
        for d in dirnames:
            if cancellation_requested(cancel_event):
                break
            if d.startswith(".") or d in skip_dir_names:
                continue
            if root_p == home_resolved and d in ("Library", "Applications"):
                continue
            low = d.lower()
            if low.endswith(".tp7"):
                bundle_dir = (root_p / d).resolve()
                if (bundle_dir / "manifest.json").is_file() and from_format in (None, "flac"):
                    results.append((bundle_dir, "flac"))
                continue
            if low.endswith(skip_bundle_suffixes):
                continue
            if ((root_p / d) / "stems.json").is_file():
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fname in filenames:
            if cancellation_requested(cancel_event):
                break
            if fname.startswith("."):
                continue
            suffix = Path(fname).suffix.lower()
            fmt: RepackFormat | None = {
                ".mka": "mka",
                ".wv": "wv",
                ".wav": "wav",
            }.get(suffix)
            if fmt is not None and from_format in (None, fmt):
                candidate = (root_p / fname).resolve()
                if fmt == "mka" and _is_session_archive_file(candidate):
                    # Issue #10: session archives have no repack target in v1;
                    # prune them so a directory repack never attempts legacy
                    # repacking of a session archive.
                    continue
                results.append((candidate, fmt))
    return results
