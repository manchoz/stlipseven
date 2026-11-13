# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""Apple Logic Pro (.logicx bundle, .fcpxml, and .tl) multitrack project generator."""

from __future__ import annotations

import glob
import math
import plistlib
import random
import shutil
import struct
import urllib.parse
import uuid
from pathlib import Path
from typing import Sequence

from .audio import fast_copy_or_clone
from .models import (
    LOGIC_SIGNATURE_KEYS_MAJOR,
    LOGIC_SIGNATURE_KEYS_MINOR,
    ROOT_NOTE_ALIASES,
    ROOT_TO_MIDI_PITCH,
    CueMarker,
    StereoPairInfo,
    WavAnalysis,
    sanitize_path_component,
    sanitize_xml_text,
    strip_xml_control_chars,
)

# Channel strip IDs for Audio 1 .. Audio 6 in 05 Multi-Track Stereo Production.logicx
_AUDIO_TRACK_CS_IDS: tuple[int, ...] = (0x58, 0x64, 0x68, 0x6C, 0x70, 0x74)
_STEREO_OUT_CS_ID: int = 0x54
_MASTER_CS_ID: int = 0x50

# Well-spaced Logic Pro color palette indices (Envi +155 / AuRg +3) across the color wheel
_LOGIC_TRACK_COLOR_PALETTE: tuple[int, ...] = (
    24, 28, 32, 36, 40, 44, 48, 52, 56, 60, 64, 68, 72, 76, 81, 85, 88, 92, 96,
)


def _find_logic_template_bundle() -> Path | None:
    """Locate a base .logicx template bundle inside an installed Logic Pro app on macOS.

    Always prefers `05 Multi-Track Stereo Production.logicx` because it contains pure
    stereo audio channel strips (no Drummer or software instrument tracks) at 48 kHz.
    """
    preferred = [
        "/Applications/Logic Pro Creator Studio.app/Contents/Resources/Project Templates/NewProject/05 Multi-Track Stereo Production.logicx",
        "/Applications/Logic Pro.app/Contents/Resources/Project Templates/NewProject/05 Multi-Track Stereo Production.logicx",
    ]
    for p_str in preferred:
        p = Path(p_str)
        if p.is_dir():
            return p

    for match in sorted(
        glob.glob(
            "/Applications/Logic Pro*.app/Contents/Resources/Project Templates/NewProject/*.logicx"
        )
    ):
        return Path(match)
    return None


def _xml_escape(text: str) -> str:
    return sanitize_xml_text(text)


def _opentl_escape(text: str) -> str:
    return strip_xml_control_chars(text).replace('"', "'").replace("\r", " ").replace("\n", " ")


def _format_rational_seconds(num_frames: int, sample_rate: int) -> str:
    """Format a frame count and sample rate as an FCPXML rational time string '<frames>/<sr>s'."""
    if num_frames <= 0 or sample_rate <= 0:
        return "0s"
    return f"{num_frames}/{sample_rate}s"


def generate_logic_fcpxml(
    fcpxml_path: Path,
    project_name: str,
    analysis: WavAnalysis,
    stem_files: Sequence[tuple[StereoPairInfo, Path]],
    bpm: float = 120.0,
    offset_frames: int = 0,
) -> Path:
    """Generate a Final Cut Pro XML (.fcpxml v1.8) multi-lane audio timeline for Logic Pro.

    Uses FCPXML version="1.8" and the exact `<gap>` + `<audio lane="-N">` schema expected by
    Logic Pro's `MAVideo.framework` FCPXML importer (`File > Import > Final Cut Pro XML...`).
    """
    sr = analysis.sample_rate
    clamped_offset = max(0, min(max(0, analysis.num_frames - 1), offset_frames))
    region_frames = max(1, analysis.num_frames - clamped_offset)
    dur_str = _format_rational_seconds(analysis.num_frames, sr)
    clip_start_str = _format_rational_seconds(clamped_offset, sr)
    clip_dur_str = _format_rational_seconds(region_frames, sr)

    assets_xml: list[str] = []
    audio_lanes_xml: list[str] = []

    for idx, (pair, abs_wav_path) in enumerate(stem_files, start=1):
        asset_id = f"r{idx + 1}"
        file_url = "file://" + urllib.parse.quote(str(abs_wav_path.resolve()))
        role_name = f"dialogue.dialogue-{idx}"
        assets_xml.append(
            f'        <asset id="{asset_id}" name="{_xml_escape(pair.name)}" '
            f'src="{file_url}" start="0s" duration="{dur_str}" '
            f'hasAudio="1" audioSources="1" audioChannels="2" audioRate="{sr}" />'
        )
        audio_lanes_xml.append(
            f'                        <audio name="{_xml_escape(pair.name)}" '
            f'lane="-{idx}" offset="0s" ref="{asset_id}" start="{clip_start_str}" '
            f'duration="{clip_dur_str}" role="{role_name}" srcCh="1, 2" />'
        )

    markers_xml: list[str] = []
    if analysis.cue_markers:
        for cue in analysis.cue_markers:
            cue_start = _format_rational_seconds(cue.sample_offset, sr)
            markers_xml.append(
                f'                        <marker start="{cue_start}" duration="1/{sr}s" '
                f'value="{_xml_escape(cue.label or f"Cue {cue.cue_id}")}" />'
            )

    gap_children = audio_lanes_xml + markers_xml
    if gap_children:
        gap_inner = "\n" + "\n".join(gap_children) + "\n                    "
        spine_body = (
            f'                    <gap name="Gap" offset="0s" duration="{dur_str}" start="0s">'
            f"{gap_inner}</gap>"
        )
    else:
        spine_body = (
            f'                    <gap name="Gap" offset="0s" duration="{dur_str}" start="0s" />'
        )

    fcpxml_content = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.8">
    <resources>
        <format id="r1" name="FFVideoFormatRateUndefined" width="1280" height="720" />
{chr(10).join(assets_xml)}
    </resources>
    <library>
        <event name="Event for {_xml_escape(project_name)}">
            <project name="{_xml_escape(project_name)}">
                <sequence format="r1" duration="{dur_str}" tcStart="0s" tcFormat="NDF" audioLayout="stereo" audioRate="{sr / 1000.0:g}k">
                    <spine>
{spine_body}
                    </spine>
                </sequence>
            </project>
        </event>
    </library>
</fcpxml>
"""
    fcpxml_path.write_text(fcpxml_content, encoding="utf-8")
    return fcpxml_path


def _pack_chunk(tag: str, hdr24: bytes, payload: bytes) -> bytes:
    """Pack a Logic Pro ProjectData chunk (`4s` reversed tag + 24-byte header + `<Q` length + payload)."""
    rev_tag = tag.encode("latin1")[::-1]
    return rev_tag + hdr24 + struct.pack("<Q", len(payload)) + payload


def _wav_data_offset(wav_path: Path) -> int:
    """Return byte offset of the PCM `data` chunk in a WAV file (defaults to 44)."""
    if not wav_path.is_file():
        return 44
    try:
        with open(wav_path, "rb") as fp:
            header = fp.read(4096)
    except OSError:
        return 44
    if len(header) < 12 or header[:4] != b"RIFF" or header[8:12] != b"WAVE":
        return 44
    pos = 12
    while pos + 8 <= len(header):
        tag = header[pos : pos + 4]
        sz = struct.unpack_from("<I", header, pos + 4)[0]
        if tag == b"data":
            return pos + 8
        pos += 8 + sz + (sz & 1)
    return 44


def _build_aufl_chunk(
    file_index: int,
    total_files: int,
    wav_path: Path,
    analysis: WavAnalysis,
    ver_tail: bytes,
) -> bytes:
    """Build an `AuFl` (Audio File, ver=4) chunk referencing `Media/Audio Files/<stem>.wav`."""
    hdr24 = (
        b"\x04\x00\x0b\x00\x00\x00"
        + struct.pack("<I", file_index * 4)
        + b"\xff" * 8
        + ver_tail
    )
    next_id = (file_index + 1) * 4 if (file_index + 1) < total_files else -1
    fname = wav_path.name
    utf16_fname = fname.encode("utf-16le")
    prefix = struct.pack("<HHHHH", 952, 0, 952, 0, len(utf16_fname) // 2) + utf16_fname

    rest = bytearray(578)
    rest[0:4] = b"LFUA"
    rest[4:10] = b"\x01\x00\x00\x00\x00\x00"
    rest[7] = 1 if file_index == total_files - 1 else 0
    folder_ascii = b"Audio Files"
    rest[138 : 138 + len(folder_ascii)] = folder_ascii
    rest[394:406] = b"\x03\x00\x00\x00\x02\x02\x02\x00\x00\x00\x00\x00"
    file_size = (
        wav_path.stat().st_size
        if wav_path.is_file()
        else (44 + analysis.num_frames * 2 * (analysis.bit_depth // 8))
    )
    struct.pack_into("<Q", rest, 406, file_size)
    rest[456:460] = b"EVAW"  # 'WAVE' reversed FourCC
    struct.pack_into("<I", rest, 464, _wav_data_offset(wav_path))
    struct.pack_into("<Q", rest, 468, analysis.num_frames)
    struct.pack_into("<I", rest, 476, analysis.sample_rate)
    struct.pack_into("<H", rest, 480, 2)  # 2 channels (stereo)
    struct.pack_into("<H", rest, 482, analysis.bit_depth)
    struct.pack_into("<I", rest, 508, 1)
    struct.pack_into("<I", rest, 512, file_index + 1)
    struct.pack_into("<i", rest, 518, next_id)
    struct.pack_into("<I", rest, 530, max(1, analysis.num_frames // 64))

    return _pack_chunk("AuFl", hdr24, prefix + bytes(rest))


def _build_aurg_chunk(
    file_index: int,
    region_name: str,
    analysis: WavAnalysis,
    ver_tail: bytes,
    total_files: int = 1,
    colour: int = 16,
    offset_frames: int = 0,
) -> bytes:
    """Build an `AuRg` (Audio Region, ver=3) chunk spanning `offset_frames .. analysis.num_frames`."""
    clamped_offset = max(0, min(max(0, analysis.num_frames - 1), offset_frames))
    region_frames = max(1, analysis.num_frames - clamped_offset)

    hdr24 = (
        b"\x03\x00\x0b\x00\x00\x00"
        + struct.pack("<I", file_index * 4)
        + b"\x00\x00\x00\x00\xff\xff\xff\xff"
        + ver_tail
    )
    rname = region_name.encode("utf-8")
    rname_padded = rname + (b"\x00" if len(rname) % 2 == 1 else b"")

    head = bytearray(76)
    head[0:4] = b"\x01\x00\x00\x20"
    head[3] = colour & 0xFF
    struct.pack_into("<Q", head, 6, clamped_offset)  # Start frame within WAV
    struct.pack_into("<Q", head, 14, 0)  # Anchor offset = 0
    struct.pack_into("<Q", head, 22, region_frames)  # Region length in frames
    head[38] = 1 if file_index == total_files - 1 else 0
    head[42:50] = b"\x1c\xa3\x00\x0b\x1f\x6d\x62\xff"
    struct.pack_into("<H", head, 74, len(rname))

    tail = bytearray(133)
    tail[86:102] = uuid.uuid4().bytes
    tail[102:106] = b"\xff\xff\xff\xff"
    tail[126:133] = b"\x00\x01\x00\x00\x00\x00\x3f"

    return _pack_chunk("AuRg", hdr24, bytes(head) + rname_padded + bytes(tail))


def _build_audio_region_event(
    track_index_0based: int,
    channel_strip_id: int,
    file_index: int,
    start_tick: int = 0x00008700,
) -> bytes:
    """Build an 80-byte `0x24` (`CEvLaunchAudio`) event for an Arrangement `EvSq` chunk."""
    ev = bytearray(80)
    struct.pack_into("<I", ev, 0, 0x00000024)  # 0x24 = CEvLaunchAudio event
    struct.pack_into("<I", ev, 4, start_tick)  # 0x00008700 = Bar 1 Beat 1 (1 1 1 1)
    # ev[12:16] left 0x00000000 (standard movable/selectable region; 0x20 implies extended 0x07aa/0x03aa blocks)
    struct.pack_into("<I", ev, 16, channel_strip_id)
    struct.pack_into("<I", ev, 20, (track_index_0based + 1) | (0x89 << 24))
    struct.pack_into("<I", ev, 28, 0x3FFFFFFF)  # Compute clock length from AuRg frames
    struct.pack_into("<I", ev, 32, 0xFFFFFFFF)  # mseq_index = -1 (not a folder)
    struct.pack_into("<I", ev, 36, 0xBC000000)
    struct.pack_into("<I", ev, 40, 0)  # Segment 0 of AuFl
    struct.pack_into("<I", ev, 44, file_index * 4)  # AuFl / AuRg seq_id (file_index * 4)
    struct.pack_into("<I", ev, 48, 0x00000080)
    struct.pack_into("<I", ev, 52, 0x8A000000)
    # ev[56:60] left 0x00000000 (standard linear region without extended lock/flex records)
    struct.pack_into("<I", ev, 68, 0x89000000)
    return bytes(ev)


def _patch_logic_project_data(
    project_data_path: Path,
    analysis: WavAnalysis,
    copied_stems: Sequence[tuple[StereoPairInfo, Path]],
    bpm: float = 120.0,
    root_semitone: int = 0,
    sig_key: int = 7,
    offset_frames: int = 0,
) -> None:
    """Patch a Logic Pro `Alternatives/000/ProjectData` binary file in-place so that:
      1. Only `len(copied_stems)` stereo audio tracks (plus Stereo Out & Master) appear in
         the main Arrangement `MSeq`.
      2. Channel strips `Audio 1..N` are renamed to the active TP-7 stereo track names
         in `AuCO`, `AuCU`, and `Envi`, with clean strip flags, key-flag words, and intact
         UUID bindings.
      3. Tempo (`Song` + Tempo `EvSq`) and key signature (`Song +179/+879` + Signature `EvSq`)
         are written into binary `ProjectData`.
      4. `AuFl` (Audio File) and `AuRg` (Audio Region) chunks are injected for each active
         stereo `.wav` stem in `Media/Audio Files/`.
      5. `0x24` Audio Region events are added to the Arrangement `EvSq` at Bar 1 Beat 1 (`0x8700`).
    """
    data = project_data_path.read_bytes()
    if len(data) < 60 or data[:4] != b"#G\xc0\xab":
        return

    file_hdr_prefix = data[:16]
    pos = 24
    raw_chunks: list[tuple[str, bytes, bytes]] = []
    while pos + 36 <= len(data):
        tag = data[pos : pos + 4][::-1].decode("latin1")
        hdr24 = data[pos + 4 : pos + 28]
        length = struct.unpack_from("<Q", data, pos + 28)[0]
        payload = data[pos + 36 : pos + 36 + length]
        raw_chunks.append((tag, hdr24, payload))
        pos += 36 + length

    if pos != len(data) or not raw_chunks:
        return

    num_active = min(len(copied_stems), len(_AUDIO_TRACK_CS_IDS))
    active_cs_ids = _AUDIO_TRACK_CS_IDS[:num_active]
    cs_id_to_stem_idx = {cs_id: idx for idx, cs_id in enumerate(active_cs_ids)}
    track_colors = (
        random.sample(_LOGIC_TRACK_COLOR_PALETTE, num_active)
        if num_active <= len(_LOGIC_TRACK_COLOR_PALETTE)
        else [random.choice(_LOGIC_TRACK_COLOR_PALETTE) for _ in range(num_active)]
    )
    ver_tail = raw_chunks[0][1][18:24]
    bpm_int = int(round(bpm * 10000))

    # Compute song end tick so the arrangement timeline spans the entire recording
    beats_total = math.ceil(analysis.duration_seconds * (bpm / 60.0))
    bars_total = max(130, math.ceil(beats_total / 4.0) + 4)
    end_tick = max(0x00078F00, 0x00008700 + bars_total * 0x00001E00)

    out_chunks: list[bytes] = []
    aufl_injected = False
    idx = 0
    total_chunks = len(raw_chunks)

    while idx < total_chunks:
        tag, hdr24, payload = raw_chunks[idx]
        pg = struct.unpack_from("<i", hdr24, 2)[0]

        # Inject AuFl + AuRg chunks right before the first Styl (0x0c) chunk
        # (never before Song or inside an MSeq -> Trak sequence!)
        if not aufl_injected and tag not in ("Song", "Trak") and pg >= 0x0C:
            for s_idx, (pair, wav_path) in enumerate(copied_stems[:num_active]):
                out_chunks.append(
                    _build_aufl_chunk(s_idx, num_active, wav_path, analysis, ver_tail)
                )
                out_chunks.append(
                    _build_aurg_chunk(
                        s_idx,
                        pair.name,
                        analysis,
                        ver_tail,
                        total_files=num_active,
                        colour=track_colors[s_idx],
                        offset_frames=offset_frames,
                    )
                )
            aufl_injected = True

        if tag == "Song" and len(payload) >= 880:
            buf = bytearray(payload)
            for bpm_off in (110, 114, 198):
                struct.pack_into("<I", buf, bpm_off, bpm_int)
            # Key root semitone above C (0..11) and its +700 mirror copy
            buf[179] = root_semitone % 12
            buf[879] = root_semitone % 12
            out_chunks.append(_pack_chunk(tag, hdr24, bytes(buf)))
            idx += 1
            continue

        # Update Tempo EvSq chunks (section 0x03)
        if tag == "EvSq" and pg == 0x03 and len(payload) >= 24:
            buf = bytearray(payload)
            if buf[0] == 0x60:
                struct.pack_into("<I", buf, 16, bpm_int)
            out_chunks.append(_pack_chunk(tag, hdr24, bytes(buf)))
            idx += 1
            continue

        # Update Key Signature event (type 0x32) in the Signature EvSq
        if (
            tag == "EvSq"
            and len(payload) >= 32
            and struct.unpack_from("<H", payload, 0)[0] in (0x30, 0x32)
        ):
            buf = bytearray(payload)
            for ev_off in range(0, len(buf) - 16 + 1, 16):
                if buf[ev_off + 7] & 0x80:
                    continue
                ev_type = struct.unpack_from("<H", buf, ev_off)[0]
                if ev_type == 0xF1:
                    break
                if ev_type == 0x32:
                    buf[ev_off + 12] = sig_key & 0xFF
            out_chunks.append(_pack_chunk(tag, hdr24, bytes(buf)))
            idx += 1
            continue

        # Drop the two unneeded reverb bus Envi chunks (cs_id 0x5c 'Small Ambience', 0x60 '1.0 Small Hall')
        if tag == "Envi":
            cs_id = struct.unpack_from("<I", hdr24, 6)[0]
            if cs_id in (0x5C, 0x60):
                idx += 1
                continue

        # Drop unneeded plugin, send, and Smart Control AuCU chunks on audio channel strips,
        # and drop all AuCU records for unused audio strips (num_active..23) and reverb auxes (288, 289)
        if tag == "AuCU" and hdr24[6:10] == b"\x24\x00\x00\x00":
            cs_idx = struct.unpack_from("<I", hdr24, 10)[0]
            s2 = struct.unpack_from("<I", hdr24, 14)[0]
            if cs_idx in (288, 289):
                idx += 1
                continue
            if cs_idx < 24 and not (cs_idx < num_active and s2 == 9):
                idx += 1
                continue

        # Clean active & unused audio/aux AuCO channel strips while preserving project words, key-flag layout, and UUIDs
        if tag == "AuCO" and hdr24[6:10] == b"\x24\x00\x00\x00" and len(payload) >= 80:
            cs_idx = struct.unpack_from("<I", hdr24, 10)[0]
            buf = bytearray(payload)
            is_active = 0 <= cs_idx < num_active
            if len(buf) >= 132 and (cs_idx < 24 or cs_idx in (288, 289)):
                # Active tracks are marked in-use (01 01) and stereo (215/0/2); unused stubs are 00 00 and mono (211/0/1)
                buf[24] = 1 if is_active else 0
                buf[25] = 1 if is_active else 0
                buf[78] = 215 if is_active else 211
                buf[80:84] = b"\x00\x00\x00\x00"  # Clear R/I arming & input monitoring flags
                buf[85] = 90  # Unity fader position (0.0 dB)
                buf[86] = 0
                buf[88] = 0   # Clear solo
                buf[89] = 64  # Center pan
                buf[90] = 0   # Clear mute
                struct.pack_into("<HH", buf, 92, 0, 0xFFFF)  # Output 1-2 (0), No Input (0xFFFF)
                buf[112:114] = b"\x00\x00"  # Clear template channel flags while preserving +116..122 fader/trim
                buf[123] = 2 if is_active else 1

                flag_words = struct.unpack_from("<H", buf, 26)[0]
                if 132 + 4 * flag_words <= len(buf) - 69:
                    for k in range(flag_words):
                        kept_flag = 1 if (is_active and k == 9) else 0
                        struct.pack_into("<I", buf, 132 + 4 * k, kept_flag)
            if is_active:
                pair = copied_stems[cs_idx][0]
                buf[61:76] = pair.name.encode("utf-8")[:14].ljust(15, b"\x00")
            out_chunks.append(_pack_chunk(tag, hdr24, bytes(buf)))
            idx += 1
            continue

        # Rename active audio channel strips in AuCU custom track name record (192 bytes)
        if (
            tag == "AuCU"
            and hdr24[6:10] == b"\x24\x00\x00\x00"
            and len(payload) == 192
            and payload[:8] == b"\xc4\x00\x00\x00\x05\x00\x00\x00"
        ):
            cs_idx = struct.unpack_from("<I", hdr24, 10)[0]
            if 0 <= cs_idx < num_active:
                pair = copied_stems[cs_idx][0]
                buf = bytearray(payload)
                buf[16:80] = pair.name.encode("utf-8")[:63].ljust(64, b"\x00")
                short_label = f"Ch {pair.left_channel}-{pair.right_channel}"
                buf[80:96] = short_label.encode("utf-8")[:15].ljust(16, b"\x00")
                payload = bytes(buf)
            out_chunks.append(_pack_chunk(tag, hdr24, payload))
            idx += 1
            continue

        # Rename active audio channel strips in Envi (Environment mixer objects) while keeping trailing instance UUID
        if tag == "Envi" and len(payload) >= 200:
            cs_id = struct.unpack_from("<I", hdr24, 6)[0]
            if cs_id in cs_id_to_stem_idx:
                s_idx = cs_id_to_stem_idx[cs_id]
                pair = copied_stems[s_idx][0]
                old_name_len = struct.unpack_from("<H", payload, 158)[0]
                old_padded_len = old_name_len + (1 if old_name_len % 2 == 1 else 0)
                if 160 + old_padded_len <= len(payload):
                    new_name_bytes = pair.name.encode("utf-8")
                    new_padded = new_name_bytes + (
                        b"\x00" if len(new_name_bytes) % 2 == 1 else b""
                    )
                    payload = (
                        payload[:158]
                        + struct.pack("<H", len(new_name_bytes))
                        + new_padded
                        + payload[160 + old_padded_len :]
                    )
                ebuf = bytearray(payload)
                ebuf[2:4] = b"\x00\x00"
                ebuf[45] |= 0x01  # NAMED_BIT: show track name instead of .cst setting name
                ebuf[155] = track_colors[s_idx] & 0xFF
                payload = bytes(ebuf)
            out_chunks.append(_pack_chunk(tag, hdr24, payload))
            idx += 1
            continue

        # Trim Main Arrangement MSeq (section 0x17, id=4) to ONLY active stereo tracks
        if tag == "MSeq" and pg == 0x17 and hdr24[6:10] == b"\x04\x00\x00\x00":
            mseq_buf = bytearray(payload)
            idx += 1

            # Filter following Trak chunks belonging to Main MSeq
            kept_traks: list[tuple[bytes, bytes]] = []
            sentinel_trak: tuple[bytes, bytes] | None = None
            while idx < total_chunks and raw_chunks[idx][0] == "Trak":
                _, thdr, tpay = raw_chunks[idx]
                if len(tpay) == 0:
                    sentinel_trak = (thdr, tpay)
                    idx += 1
                    break
                if len(tpay) >= 12:
                    t_cs_id = struct.unpack_from("<I", tpay, 8)[0]
                    # Keep ONLY active audio tracks (do NOT expose Master or Stereo Out in arrangement)
                    if t_cs_id in active_cs_ids:
                        kept_traks.append((thdr, tpay))
                idx += 1

            # Find the 0x4000 marker after the sequence name and update (len(kept_traks) * 60)
            name_len = struct.unpack_from("<H", mseq_buf, 16)[0]
            padded_name_len = name_len + (1 if name_len % 2 == 1 else 0)
            marker_off = 18 + padded_name_len + 8
            mseq_buf[0:3] = b"\x00\x04\x01"
            if (
                marker_off + 4 <= len(mseq_buf)
                and mseq_buf[marker_off : marker_off + 2] == b"\x40\x00"
            ):
                struct.pack_into("<HH", mseq_buf, marker_off, 0, len(kept_traks) * 60)
            if marker_off + 56 <= len(mseq_buf):
                struct.pack_into("<I", mseq_buf, marker_off + 52, end_tick)
            out_chunks.append(_pack_chunk(tag, hdr24, bytes(mseq_buf)))

            for new_t_idx, (thdr, tpay) in enumerate(kept_traks):
                thdr_buf = bytearray(thdr)
                struct.pack_into("<I", thdr_buf, 14, new_t_idx)
                tpay_buf = bytearray(tpay)
                # Ensure track flag at byte 2 is 0x00 (standard audio track)
                if new_t_idx < num_active:
                    tpay_buf[2] = 0x00
                out_chunks.append(_pack_chunk("Trak", bytes(thdr_buf), bytes(tpay_buf)))

            if sentinel_trak is not None:
                out_chunks.append(_pack_chunk("Trak", sentinel_trak[0], sentinel_trak[1]))

            # Replace the Arrangement EvSq with 0x24 Audio Region events at Bar 1 Beat 1
            if idx < total_chunks and raw_chunks[idx][0] == "EvSq":
                _, ehdr, _ = raw_chunks[idx]
                ev_records = bytearray()
                for s_idx in range(num_active):
                    ev_records.extend(
                        _build_audio_region_event(
                            track_index_0based=s_idx,
                            channel_strip_id=active_cs_ids[s_idx],
                            file_index=s_idx,
                            start_tick=0x00008700,
                        )
                    )
                ev_records.extend(
                    b"\xf1\x00\x00\x00\xff\xff\xff\x3f\x00\x00\x00\x00\x00\x00\x00\x00"
                )
                out_chunks.append(_pack_chunk("EvSq", ehdr, bytes(ev_records)))
                idx += 1
            continue

        out_chunks.append(_pack_chunk(tag, hdr24, payload))
        idx += 1

    body = b"".join(out_chunks)
    new_data = file_hdr_prefix + struct.pack("<Q", len(body)) + body
    project_data_path.write_bytes(new_data)


def generate_logic_opentl(
    tl_path: Path,
    project_name: str,
    analysis: WavAnalysis,
    stem_files: Sequence[tuple[StereoPairInfo, Path]],
    offset_frames: int = 0,
) -> Path:
    """Generate an OpenTL (.tl) project file supported by Logic Pro for multi-track import."""
    clamped_offset = max(0, min(max(0, analysis.num_frames - 1), offset_frames))
    region_frames = max(1, analysis.num_frames - clamped_offset)
    lines: list[str] = [
        "OpenTL Version=1.2",
        f'ProjectName="{_opentl_escape(project_name)}"',
        f"SampleRate={analysis.sample_rate}",
        f"BitDepth={analysis.bit_depth}",
        "FrameRate=25",
        f"NumberOfTracks={len(stem_files) * 2}",
        "",
    ]
    for idx, (pair, abs_wav_path) in enumerate(stem_files, start=1):
        lines.extend(
            [
                f"[Track {idx}]",
                f'TrackName="{_opentl_escape(pair.name)}"',
                "ChannelMode=Stereo",
                f"SourceChannels={pair.left_channel}-{pair.right_channel}",
                f'AudioFile="{_opentl_escape(abs_wav_path.name)}"',
                f'AudioFilePath="{_opentl_escape(str(abs_wav_path))}"',
                f"StartSample={clamped_offset}",
                f"LengthSamples={region_frames}",
                f"PeakdBFS={pair.peak_dbfs:.2f}",
                "",
            ]
        )
    tl_path.write_text("\n".join(lines), encoding="utf-8")
    return tl_path


def generate_logic_project(
    project_name: str,
    output_dir: str | Path,
    analysis: WavAnalysis,
    active_stems: Sequence[StereoPairInfo],
    bpm: float = 120.0,
    root_note: str = "C",
    scale_mode: str = "major",
    time_sig_numerator: int = 4,
    time_sig_denominator: int = 4,
    grid_offset_seconds: float = 0.0,
) -> tuple[Path, Path, Path, Path]:
    """Generate an Apple Logic Pro project directory containing:
      - `<ProjectName>.logicx` bundle with only active stereo stems in `Media/Audio Files/`
        and updated `MetaData.plist` / `ProjectInformation.plist`
      - `<ProjectName>.fcpxml` timeline with only active stereo tracks lined up at Bar 1
      - `<ProjectName>.tl` OpenTL multi-track descriptor

    Returns:
        (logic_project_dir, logicx_bundle_path, fcpxml_path, opentl_path)
    """
    base_out = Path(output_dir).expanduser().resolve()
    safe_name = sanitize_path_component(project_name)
    folder_name = (
        safe_name
        if safe_name.endswith(" Logic Project")
        else f"{safe_name} Logic Project"
    )
    logic_project_dir = (base_out / folder_name).resolve()
    if not logic_project_dir.is_relative_to(base_out):
        raise ValueError(f"Unsafe Logic project output path: {logic_project_dir}")
    logic_project_dir.mkdir(parents=True, exist_ok=True)

    bundle_name = safe_name if safe_name.endswith(".logicx") else f"{safe_name}.logicx"
    bundle_path = (logic_project_dir / bundle_name).resolve()
    if bundle_path.parent != logic_project_dir:
        raise ValueError(f"Unsafe .logicx bundle path: {bundle_path}")

    # If a template .logicx exists on macOS, copy its base structure first
    template_bundle = _find_logic_template_bundle()
    if bundle_path.exists():
        shutil.rmtree(bundle_path)

    if template_bundle is not None:
        shutil.copytree(template_bundle, bundle_path)
        # Clean up any backup folders inside the template
        backups_dir = bundle_path / "Alternatives" / "000" / "Project File Backups"
        if backups_dir.exists():
            shutil.rmtree(backups_dir)
    else:
        # Create minimal .logicx bundle directory structure
        (bundle_path / "Alternatives" / "000").mkdir(parents=True, exist_ok=True)
        (bundle_path / "Contents").mkdir(parents=True, exist_ok=True)
        (bundle_path / "Resources").mkdir(parents=True, exist_ok=True)
        (bundle_path / "Contents" / "PkgInfo").write_bytes(b"BNDLemal")

    media_audio_dir = bundle_path / "Media" / "Audio Files"
    media_audio_dir.mkdir(parents=True, exist_ok=True)

    # Copy/clone ONLY the active stereo stems into .logicx/Media/Audio Files/
    relative_audio_files: list[str] = []
    copied_stems: list[tuple[StereoPairInfo, Path]] = []
    for pair in active_stems:
        if pair.stem_path is None or not pair.stem_path.is_file():
            raise FileNotFoundError(f"Missing extracted stereo stem for {pair.name}")
        stem_leaf = sanitize_path_component(Path(pair.stem_filename).name, fallback=f"Track_{pair.pair_index:02d}.wav")
        dest_wav = media_audio_dir / stem_leaf
        fast_copy_or_clone(pair.stem_path, dest_wav)
        relative_audio_files.append(f"Audio Files/{stem_leaf}")
        copied_stems.append((pair, dest_wav))

    # Update Resources/ProjectInformation.plist
    proj_info_path = bundle_path / "Resources" / "ProjectInformation.plist"
    proj_info = {
        "BundleVersion": 2.0,
        "HasProjectFolder": False,
        "LastSavedFrom": "Logic Pro Creator Studio (StlipSeven)",
        "VariantNames": {"0": project_name},
        "VariantNamesV2": {"0": project_name},
        "WasOnceSavedFromLPX": True,
        "projectAssetFlags": 65,
    }
    with open(proj_info_path, "wb") as fp:
        plistlib.dump(proj_info, fp)

    # Update Alternatives/000/MetaData.plist with exact active track count, sample rate, BPM, and AudioFiles
    alt_dir = bundle_path / "Alternatives" / "000"
    alt_dir.mkdir(parents=True, exist_ok=True)
    metadata_plist_path = alt_dir / "MetaData.plist"
    meta_dict: dict = {}
    if metadata_plist_path.is_file():
        try:
            with open(metadata_plist_path, "rb") as fp:
                meta_dict = plistlib.load(fp)
        except Exception:
            meta_dict = {}

    root_norm = ROOT_NOTE_ALIASES.get(root_note.upper(), "C")
    is_minor = scale_mode.lower() == "minor"
    sig_key = (
        LOGIC_SIGNATURE_KEYS_MINOR.get(root_norm.upper(), 23)
        if is_minor
        else LOGIC_SIGNATURE_KEYS_MAJOR.get(root_norm.upper(), 7)
    )

    meta_dict.update(
        {
            "AudioFiles": relative_audio_files,
            "BeatsPerMinute": float(bpm),
            "FrameRateIndex": 1,
            "HasARAPlugins": False,
            "HasGrid": True,
            "ImpulsResponsesFiles": [],
            "NumberOfTracks": len(copied_stems),
            "PlaybackFiles": [],
            "QuicksamplerFiles": [],
            "SampleRate": int(analysis.sample_rate),
            "SamplerInstrumentsFiles": [],
            "SignatureKey": sig_key,
            "SongGenderKey": "minor" if is_minor else "major",
            "SongKey": root_note,
            "SongSignatureDenominator": int(time_sig_denominator),
            "SongSignatureNumerator": int(time_sig_numerator),
            "SurroundFormatIndex": 5,
            "SurroundModeIndex": 0,
            "UltrabeatFiles": [],
            "UnusedAudioFiles": [],
            "Version": 3,
            "isTimeCodeBased": False,
        }
    )
    with open(metadata_plist_path, "wb") as fp:
        plistlib.dump(meta_dict, fp)

    # Patch Alternatives/000/ProjectData binary so opening .logicx directly in Logic Pro
    # displays ONLY the active stereo audio tracks with their audio regions at Bar 1 Beat 1
    root_semitone = ROOT_TO_MIDI_PITCH.get(root_norm, 0)
    offset_frames = (
        max(0, min(max(0, analysis.num_frames - 1), int(round(grid_offset_seconds * analysis.sample_rate))))
        if grid_offset_seconds > 0.0 and analysis.sample_rate > 0
        else 0
    )
    project_data_path = alt_dir / "ProjectData"
    if project_data_path.is_file():
        _patch_logic_project_data(
            project_data_path=project_data_path,
            analysis=analysis,
            copied_stems=copied_stems,
            bpm=bpm,
            root_semitone=root_semitone,
            sig_key=sig_key,
            offset_frames=offset_frames,
        )

    # Write a StlipSeven track manifest plist inside Resources/ for inspection/tooling
    manifest_plist_path = bundle_path / "Resources" / "StlipSevenTracks.plist"
    manifest_data = {
        "ProjectName": project_name,
        "SourceWav": str(analysis.source_path),
        "SampleRate": analysis.sample_rate,
        "BitDepth": analysis.bit_depth,
        "DurationSeconds": analysis.duration_seconds,
        "ThresholddBFS": analysis.threshold_db,
        "ActiveStereoTracks": [
            {
                "PairIndex": p.pair_index,
                "TrackName": strip_xml_control_chars(p.name),
                "Channels": f"{p.left_channel}-{p.right_channel}",
                "PeakdBFS": round(p.peak_dbfs, 2),
                "RMSdBFS": round(p.rms_dbfs, 2),
                "AudioFile": f"Media/Audio Files/{sanitize_path_component(Path(p.stem_filename).name, fallback=f'Track_{p.pair_index:02d}.wav')}",
            }
            for p, _ in copied_stems
        ],
    }
    with open(manifest_plist_path, "wb") as fp:
        plistlib.dump(manifest_data, fp)

    # Generate .fcpxml and .tl timelines alongside the .logicx bundle
    fcpxml_path = logic_project_dir / f"{safe_name}.fcpxml"
    generate_logic_fcpxml(
        fcpxml_path=fcpxml_path,
        project_name=safe_name,
        analysis=analysis,
        stem_files=copied_stems,
        bpm=bpm,
        offset_frames=offset_frames,
    )

    opentl_path = logic_project_dir / f"{safe_name}.tl"
    generate_logic_opentl(
        tl_path=opentl_path,
        project_name=safe_name,
        analysis=analysis,
        stem_files=copied_stems,
        offset_frames=offset_frames,
    )

    return logic_project_dir, bundle_path, fcpxml_path, opentl_path
