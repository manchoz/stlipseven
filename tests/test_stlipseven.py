# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""Comprehensive unit and integration tests for StlipSeven."""

from __future__ import annotations

import gzip
import json
import math
import plistlib
import struct
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

from stlipseven.audio import (
    _write_stereo_wav_header,
    analyze_wav_file,
    extract_stereo_stems,
    generate_demo_tp7_wav,
)
from stlipseven.cli import main as cli_main
from stlipseven.core import (
    NoActiveAudioTracksError,
    create_projects_from_tp7,
    create_projects_from_wav,
)
from stlipseven.models import (
    ProjectConfig,
    TP7DeviceFile,
    sanitize_path_component,
    sanitize_xml_text,
)
from stlipseven.mtp import (
    TP7MtpError,
    download_tp7_wav,
    list_tp7_wav_files,
    parse_mtp_files_output,
    parse_mtp_folders_output,
    select_tp7_file,
)


class TestStlipSeven(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="stlipseven_test_")
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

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

        # Shorthand invocation: `stlipseven <wav_file> -o <out_dir> --json`
        out_dir = self.tmp_dir / "cli_projects"
        json_out = io.StringIO()
        with contextlib.redirect_stdout(json_out):
            rc2 = cli_main(
                [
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

        # Verify binary ProjectData also carries C# minor (Song +179/+879 = 1, EvSq 0x32 = 27)
        pdata_ov = (
            res_override.logic_bundle_path / "Alternatives" / "000" / "ProjectData"
        ).read_bytes()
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

        # Check Logic AuRg start frame (+6) and frame length (+22)
        pdata = (res.logic_bundle_path / "Alternatives" / "000" / "ProjectData").read_bytes()  # type: ignore[operator]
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

        def _fake_mtp_interrupt(*_args, **_kwargs):
            partial_file.parent.mkdir(parents=True, exist_ok=True)
            partial_file.write_bytes(b"RIFFPARTIAL")
            raise KeyboardInterrupt

        with (
            mock.patch("stlipseven.mtp._load_libmtp", return_value=None),
            mock.patch("stlipseven.mtp.find_mtp_binary", return_value="/usr/local/bin/mtp-getfile"),
            mock.patch("stlipseven.mtp.subprocess.run", side_effect=_fake_mtp_interrupt),
        ):
            with self.assertRaises(KeyboardInterrupt):
                download_tp7_wav(partial_file.parent, device_file=sample_files[0])
        self.assertFalse(partial_file.exists())

        # Invalid CLI BPM values must exit with status 2
        self.assertEqual(cli_main([str(wav_path), "--bpm", "-10"]), 2)
        self.assertEqual(cli_main([str(wav_path), "--bpm", "nan"]), 2)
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
        for heading in ("Local WAV Conversion (convert):", "TP-7 USB / MTP Workflow (tp7):", "Shell Completions & Extended Help (completions):"):
            self.assertIn(heading, out)

        buf_tp7 = io.StringIO()
        with contextlib.redirect_stdout(buf_tp7):
            rc_tp7 = cli_main(["examples", "tp7"])
        self.assertEqual(rc_tp7, 0)
        tp7_out = buf_tp7.getvalue()
        self.assertIn("stlipseven tp7 inspect latest --peak", tp7_out)
        self.assertNotIn("Local WAV Conversion (convert):", tp7_out)

        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                cli_main(["examples", "unknown-topic"])
        self.assertEqual(cm.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
