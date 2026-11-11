# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""Ableton Live (.als) multitrack project generator for TP-7 recordings."""

from __future__ import annotations

import copy
import glob
import gzip
import os
import random
import shutil
import time
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path
from typing import Sequence

from .audio import fast_copy_or_clone
from .models import (
    ROOT_NOTE_ALIASES,
    ROOT_TO_MIDI_PITCH,
    CueMarker,
    StereoPairInfo,
    WavAnalysis,
    sanitize_path_component,
    sanitize_xml_text,
)

# Distinct Ableton Live track palette colors for the 6 TP-7 stereo pairs
TP7_PAIR_COLORS: dict[int, int] = {
    1: 9,   # Warm Orange (Track 1 / Ch 1-2)
    2: 14,  # Yellow-Gold (Track 2 / Ch 3-4)
    3: 24,  # Cyan-Teal   (Track 3 / Ch 5-6)
    4: 41,  # Cobalt Blue (Track 4 / Ch 7-8)
    5: 52,  # Violet      (Track 5 / Ch 9-10)
    6: 60,  # Crimson Red (Track 6 / Ch 11-12)
}


def _find_ableton_default_template() -> Path | None:
    """Locate an installed Ableton Live DefaultLiveSet.als or Recording Audio.als template on macOS."""
    candidates = [
        "/Applications/Ableton Live 12 Suite.app/Contents/App-Resources/Builtin/Templates/DefaultLiveSet.als",
        "/Applications/Ableton Live 12 Standard.app/Contents/App-Resources/Builtin/Templates/DefaultLiveSet.als",
        "/Applications/Ableton Live 12 Intro.app/Contents/App-Resources/Builtin/Templates/DefaultLiveSet.als",
        "/Applications/Ableton Live 12 Lite.app/Contents/App-Resources/Builtin/Templates/DefaultLiveSet.als",
        "/Applications/Ableton Live 11 Suite.app/Contents/App-Resources/Builtin/Templates/DefaultLiveSet.als",
        "/Applications/Ableton Live 11 Standard.app/Contents/App-Resources/Builtin/Templates/DefaultLiveSet.als",
    ]
    for c in candidates:
        p = Path(c)
        if p.is_file():
            return p

    for match in sorted(
        glob.glob(
            "/Applications/Ableton Live*.app/Contents/App-Resources/Builtin/Templates/DefaultLiveSet.als"
        ),
        reverse=True,
    ):
        return Path(match)
    return None


def _compute_ableton_crc(file_path: Path, max_bytes: int = 65536) -> int:
    """Compute a 16-bit checksum used in Ableton FileRef OriginalCrc."""
    try:
        with open(file_path, "rb") as fp:
            chunk = fp.read(max_bytes)
        return zlib.crc32(chunk) & 0xFFFF
    except Exception:
        return 0


def _build_audio_clip_element(
    clip_id: int,
    clip_name: str,
    color_index: int,
    relative_sample_path: str,
    absolute_sample_path: Path,
    num_frames: int,
    sample_rate: int,
    duration_seconds: float,
    bpm: float,
    warp: bool,
    time_sig_num: int = 4,
    time_sig_den: int = 4,
    root_note: int = 0,
    scale_name: int = 0,
    in_key: bool = True,
    grid_offset_seconds: float = 0.0,
) -> ET.Element:
    """Construct an Ableton Live 12 <AudioClip> XML element."""
    offset_sec = max(0.0, min(max(0.0, duration_seconds - 0.05), grid_offset_seconds))
    remaining_seconds = max(0.05, duration_seconds - offset_sec)
    duration_beats = max(0.25, remaining_seconds * (bpm / 60.0))
    file_size = absolute_sample_path.stat().st_size if absolute_sample_path.is_file() else 0
    mtime = int(absolute_sample_path.stat().st_mtime) if absolute_sample_path.is_file() else int(time.time())
    crc = _compute_ableton_crc(absolute_sample_path)
    warp_str = "true" if warp else "false"
    end_val = f"{duration_beats:.6f}".rstrip("0").rstrip(".") or "0"
    offset_sec_str = f"{offset_sec:.6f}".rstrip("0").rstrip(".") or "0"
    if offset_sec > 0.0 and not warp:
        loop_start_str = offset_sec_str
        loop_end_str = f"{duration_seconds:.6f}".rstrip("0").rstrip(".") or "0"
    else:
        loop_start_str = "0"
        loop_end_str = end_val
    in_key_str = "true" if in_key else "false"

    xml_str = f"""
    <AudioClip Id="{clip_id}" Time="0">
        <LomId Value="0" />
        <LomIdView Value="0" />
        <CurrentStart Value="0" />
        <CurrentEnd Value="{end_val}" />
        <Loop>
            <LoopStart Value="{loop_start_str}" />
            <LoopEnd Value="{loop_end_str}" />
            <StartRelative Value="0" />
            <LoopOn Value="false" />
            <OutMarker Value="{loop_end_str}" />
            <HiddenLoopStart Value="{loop_start_str}" />
            <HiddenLoopEnd Value="{loop_end_str}" />
        </Loop>
        <Name Value="{_xml_escape(clip_name)}" />
        <Annotation Value="Imported from TP-7 by StlipSeven" />
        <Color Value="{color_index}" />
        <LaunchMode Value="0" />
        <LaunchQuantisation Value="0" />
        <TimeSignature>
            <TimeSignatures>
                <RemoteableTimeSignature Id="0">
                    <Numerator Value="{time_sig_num}" />
                    <Denominator Value="{time_sig_den}" />
                    <Time Value="0" />
                </RemoteableTimeSignature>
            </TimeSignatures>
        </TimeSignature>
        <Envelopes>
            <Envelopes />
        </Envelopes>
        <ScrollerTimePreserver>
            <LeftTime Value="0" />
            <RightTime Value="{end_val}" />
        </ScrollerTimePreserver>
        <TimeSelection>
            <AnchorTime Value="0" />
            <OtherTime Value="0" />
        </TimeSelection>
        <Legato Value="false" />
        <Ram Value="false" />
        <GrooveSettings>
            <GrooveId Value="-1" />
        </GrooveSettings>
        <Disabled Value="false" />
        <VelocityAmount Value="0" />
        <FollowAction>
            <FollowTime Value="4" />
            <IsLinked Value="true" />
            <LoopIterations Value="1" />
            <FollowActionA Value="4" />
            <FollowActionB Value="0" />
            <FollowChanceA Value="100" />
            <FollowChanceB Value="0" />
            <JumpIndexA Value="1" />
            <JumpIndexB Value="1" />
            <FollowActionEnabled Value="false" />
        </FollowAction>
        <Grid>
            <FixedNumerator Value="1" />
            <FixedDenominator Value="16" />
            <GridIntervalPixel Value="20" />
            <Ntoles Value="2" />
            <SnapToGrid Value="true" />
            <Fixed Value="false" />
        </Grid>
        <FreezeStart Value="0" />
        <FreezeEnd Value="0" />
        <IsWarped Value="{warp_str}" />
        <TakeId Value="1" />
        <IsInKey Value="{in_key_str}" />
        <ScaleInformation>
            <Root Value="{root_note}" />
            <Name Value="{scale_name}" />
        </ScaleInformation>
        <AutomationEnvelopesListWrapper LomId="0" />
        <SampleRef>
            <FileRef>
                <RelativePathType Value="3" />
                <RelativePath Value="{_xml_escape(relative_sample_path)}" />
                <Path Value="{_xml_escape(str(absolute_sample_path))}" />
                <Type Value="2" />
                <LivePackName Value="" />
                <LivePackId Value="" />
                <OriginalFileSize Value="{file_size}" />
                <OriginalCrc Value="{crc}" />
                <SourceHint Value="" />
            </FileRef>
            <LastModDate Value="{mtime}" />
            <SourceContext />
            <SampleUsageHint Value="0" />
            <DefaultDuration Value="{num_frames}" />
            <DefaultSampleRate Value="{sample_rate}" />
            <SamplesToAutoWarp Value="0" />
        </SampleRef>
        <Onsets>
            <UserOnsets />
            <HasUserOnsets Value="false" />
        </Onsets>
        <WarpMode Value="4" />
        <GranularityTones Value="30" />
        <GranularityTexture Value="65" />
        <FluctuationTexture Value="25" />
        <TransientResolution Value="6" />
        <TransientLoopMode Value="2" />
        <TransientEnvelope Value="100" />
        <ComplexProFormants Value="100" />
        <ComplexProEnvelope Value="128" />
        <Sync Value="true" />
        <HiQ Value="true" />
        <Fade Value="true" />
        <Fades>
            <FadeInLength Value="0" />
            <FadeOutLength Value="0" />
            <ClipFadesAreInitialized Value="true" />
            <CrossfadeInState Value="0" />
            <FadeInCurveSkew Value="0" />
            <FadeInCurveSlope Value="0" />
            <FadeOutCurveSkew Value="0" />
            <FadeOutCurveSlope Value="0" />
            <IsDefaultFadeIn Value="true" />
            <IsDefaultFadeOut Value="true" />
        </Fades>
        <PitchCoarse Value="0" />
        <PitchFine Value="0" />
        <SampleVolume Value="1" />
        <WarpMarkers>
            <WarpMarker Id="0" SecTime="{offset_sec_str}" BeatTime="0" />
            <WarpMarker Id="1" SecTime="{duration_seconds:.6f}" BeatTime="{duration_beats:.6f}" />
        </WarpMarkers>
        <SavedWarpMarkersForStretched />
        <MarkersGenerated Value="true" />
        <IsSongTempoLeader Value="false" />
    </AudioClip>
    """
    return ET.fromstring(xml_str.strip())


def _xml_escape(text: str) -> str:
    return sanitize_xml_text(text)


def _build_fallback_liveset_root() -> ET.Element:
    """Build a self-contained Ableton Live 12 XML tree when Ableton.app is not installed locally."""
    xml_template = """<?xml version="1.0" encoding="UTF-8"?>
<Ableton MajorVersion="5" MinorVersion="12.0_12117" SchemaChangeCount="10" Creator="Ableton Live 12.1 (StlipSeven)" Revision="c1e99e0795ba8301ad7f0960f58e3c0744069a44">
    <LiveSet>
        <NextPointeeId Value="25000" />
        <OverwriteProtectionNumber Value="3077" />
        <LomId Value="0" />
        <LomIdView Value="0" />
        <Tracks>
            <AudioTrack Id="1" SelectedToolPanel="7" SelectedTransformationName="" SelectedGeneratorName="">
                <LomId Value="0" />
                <LomIdView Value="0" />
                <IsContentSelectedInDocument Value="false" />
                <PreferredContentViewMode Value="0" />
                <TrackDelay>
                    <Value Value="0" />
                    <IsValueSampleBased Value="false" />
                </TrackDelay>
                <Name>
                    <EffectiveName Value="Track 1" />
                    <UserName Value="Track 1" />
                    <Annotation Value="" />
                    <MemorizedFirstClipName Value="" />
                </Name>
                <Color Value="9" />
                <AutomationEnvelopes>
                    <Envelopes />
                </AutomationEnvelopes>
                <TrackGroupId Value="-1" />
                <TrackUnfolded Value="true" />
                <DevicesListWrapper LomId="0" />
                <ClipSlotsListWrapper LomId="0" />
                <ArrangementClipsListWrapper LomId="0" />
                <TakeLanesListWrapper LomId="0" />
                <ViewData Value="{}" />
                <TakeLanes>
                    <TakeLanes />
                    <AreTakeLanesFolded Value="true" />
                </TakeLanes>
                <LinkedTrackGroupId Value="-1" />
                <SavedPlayingSlot Value="-1" />
                <SavedPlayingOffset Value="0" />
                <Freeze Value="false" />
                <PostProcessFreezeClips Value="0" />
                <DeviceChain>
                    <AutomationLanes>
                        <AutomationLanes>
                            <AutomationLane Id="0">
                                <SelectedDevice Value="1" />
                                <SelectedEnvelope Value="0" />
                                <IsContentSelectedInDocument Value="false" />
                                <LaneHeight Value="68" />
                            </AutomationLane>
                        </AutomationLanes>
                        <AreAdditionalAutomationLanesFolded Value="false" />
                    </AutomationLanes>
                    <ClipEnvelopeChooserViewState>
                        <SelectedDevice Value="1" />
                        <SelectedEnvelope Value="0" />
                        <PreferModulationVisible Value="false" />
                    </ClipEnvelopeChooserViewState>
                    <AudioInputRouting>
                        <Target Value="AudioIn/External/S0" />
                        <UpperDisplayString Value="Ext. In" />
                        <LowerDisplayString Value="1/2" />
                    </AudioInputRouting>
                    <MidiInputRouting>
                        <Target Value="MidiIn/External.All/-1" />
                        <UpperDisplayString Value="Ext: All Ins" />
                        <LowerDisplayString Value="" />
                    </MidiInputRouting>
                    <AudioOutputRouting>
                        <Target Value="AudioOut/Main" />
                        <UpperDisplayString Value="Master" />
                        <LowerDisplayString Value="" />
                    </AudioOutputRouting>
                    <MidiOutputRouting>
                        <Target Value="MidiOut/None" />
                        <UpperDisplayString Value="None" />
                        <LowerDisplayString Value="" />
                    </MidiOutputRouting>
                    <Mixer>
                        <LomId Value="0" />
                        <LomIdView Value="0" />
                        <IsExpanded Value="true" />
                        <On>
                            <LomId Value="0" />
                            <Manual Value="true" />
                            <AutomationTarget Id="1001">
                                <LockEnvelope Value="0" />
                            </AutomationTarget>
                        </On>
                        <Pointee Id="1002" />
                        <Sends />
                        <Speaker>
                            <LomId Value="0" />
                            <Manual Value="true" />
                            <AutomationTarget Id="1003">
                                <LockEnvelope Value="0" />
                            </AutomationTarget>
                        </Speaker>
                        <SoloSink Value="false" />
                        <PanMode Value="0" />
                        <Pan>
                            <LomId Value="0" />
                            <Manual Value="0" />
                            <AutomationTarget Id="1004">
                                <LockEnvelope Value="0" />
                            </AutomationTarget>
                            <ModulationTarget Id="1005">
                                <LockEnvelope Value="0" />
                            </ModulationTarget>
                        </Pan>
                        <Volume>
                            <LomId Value="0" />
                            <Manual Value="1" />
                            <AutomationTarget Id="1006">
                                <LockEnvelope Value="0" />
                            </AutomationTarget>
                            <ModulationTarget Id="1007">
                                <LockEnvelope Value="0" />
                            </ModulationTarget>
                        </Volume>
                        <ViewStateSesstionTrackWidth Value="93" />
                        <CrossFadeState>
                            <LomId Value="0" />
                            <Manual Value="1" />
                            <AutomationTarget Id="1008">
                                <LockEnvelope Value="0" />
                            </AutomationTarget>
                        </CrossFadeState>
                    </Mixer>
                    <MainSequencer>
                        <LomId Value="0" />
                        <LomIdView Value="0" />
                        <IsExpanded Value="true" />
                        <On>
                            <LomId Value="0" />
                            <Manual Value="true" />
                            <AutomationTarget Id="1009">
                                <LockEnvelope Value="0" />
                            </AutomationTarget>
                        </On>
                        <Pointee Id="1010" />
                        <ClipSlotList>
                            <ClipSlot Id="0">
                                <LomId Value="0" />
                                <ClipSlot>
                                    <Value />
                                </ClipSlot>
                                <HasStop Value="true" />
                            </ClipSlot>
                            <ClipSlot Id="1">
                                <LomId Value="0" />
                                <ClipSlot>
                                    <Value />
                                </ClipSlot>
                                <HasStop Value="true" />
                            </ClipSlot>
                        </ClipSlotList>
                        <MonitoringEnum Value="1" />
                        <Sample>
                            <ArrangerAutomation>
                                <Events />
                                <AutomationTransformViewState>
                                    <IsTransformPending Value="false" />
                                    <TimeAndValueTransforms />
                                </AutomationTransformViewState>
                            </ArrangerAutomation>
                        </Sample>
                        <VolumeModulationTarget Id="1011">
                            <LockEnvelope Value="0" />
                        </VolumeModulationTarget>
                        <TranspositionModulationTarget Id="1012">
                            <LockEnvelope Value="0" />
                        </TranspositionModulationTarget>
                        <TransientEnvelopeModulationTarget Id="1013">
                            <LockEnvelope Value="0" />
                        </TransientEnvelopeModulationTarget>
                        <GrainSizeModulationTarget Id="1014">
                            <LockEnvelope Value="0" />
                        </GrainSizeModulationTarget>
                        <FluxModulationTarget Id="1015">
                            <LockEnvelope Value="0" />
                        </FluxModulationTarget>
                        <SampleOffsetModulationTarget Id="1016">
                            <LockEnvelope Value="0" />
                        </SampleOffsetModulationTarget>
                        <ComplexProFormantsModulationTarget Id="1017">
                            <LockEnvelope Value="0" />
                        </ComplexProFormantsModulationTarget>
                        <ComplexProEnvelopeModulationTarget Id="1018">
                            <LockEnvelope Value="0" />
                        </ComplexProEnvelopeModulationTarget>
                        <Recorder>
                            <IsArmed Value="false" />
                            <TakeCounter Value="1" />
                        </Recorder>
                    </MainSequencer>
                    <DeviceChain>
                        <Devices />
                        <SignalModulations />
                    </DeviceChain>
                </DeviceChain>
                <IsTuned Value="true" />
            </AudioTrack>
        </Tracks>
        <MainTrack SelectedToolPanel="7" SelectedTransformationName="" SelectedGeneratorName="">
            <Name>
                <EffectiveName Value="Main" />
                <UserName Value="" />
            </Name>
            <DeviceChain>
                <Mixer>
                    <Tempo>
                        <Manual Value="120" />
                    </Tempo>
                </Mixer>
            </DeviceChain>
        </MainTrack>
        <Locators>
            <Locators />
        </Locators>
        <SelectedDocumentViewInMainWindow Value="1" />
    </LiveSet>
</Ableton>"""
    return ET.fromstring(xml_template)


def _remap_track_pointee_ids(track_el: ET.Element, next_id: int) -> int:
    """Assign unique sequential Pointee/Target IDs within a cloned <AudioTrack>."""
    remap_tags = {
        "AutomationTarget",
        "ModulationTarget",
        "Pointee",
        "VolumeModulationTarget",
        "TranspositionModulationTarget",
        "TransientEnvelopeModulationTarget",
        "GrainSizeModulationTarget",
        "FluxModulationTarget",
        "SampleOffsetModulationTarget",
        "ComplexProFormantsModulationTarget",
        "ComplexProEnvelopeModulationTarget",
    }
    for el in track_el.iter():
        if el.tag in remap_tags and "Id" in el.attrib:
            el.attrib["Id"] = str(next_id)
            next_id += 1
    return next_id


def generate_ableton_project(
    project_name: str,
    output_dir: str | Path,
    analysis: WavAnalysis,
    active_stems: Sequence[StereoPairInfo],
    bpm: float = 120.0,
    root_note: str = "C",
    scale_mode: str = "major",
    time_sig_numerator: int = 4,
    time_sig_denominator: int = 4,
    warp_clips: bool = False,
    grid_offset_seconds: float = 0.0,
) -> tuple[Path, Path]:
    """Generate an Ableton Live project folder and .als file containing only tracks with audio.

    Returns:
        (project_folder_path, als_file_path)
    """
    base_out = Path(output_dir).expanduser().resolve()
    safe_name = sanitize_path_component(project_name)
    project_folder_name = (
        safe_name if safe_name.endswith(" Project") else f"{safe_name} Project"
    )
    project_dir = (base_out / project_folder_name).resolve()
    if not project_dir.is_relative_to(base_out):
        raise ValueError(f"Unsafe project output path: {project_dir}")
    samples_imported_dir = project_dir / "Samples" / "Imported"
    project_info_dir = project_dir / "Ableton Project Info"

    samples_imported_dir.mkdir(parents=True, exist_ok=True)
    project_info_dir.mkdir(parents=True, exist_ok=True)

    root_norm = ROOT_NOTE_ALIASES.get(root_note.upper(), "C")
    root_val = ROOT_TO_MIDI_PITCH.get(root_norm, 0)
    scale_val = 1 if scale_mode.lower() == "minor" else 0

    # Copy/clone active stereo stems into Samples/Imported/
    project_stems: list[tuple[StereoPairInfo, str, Path]] = []
    for pair in active_stems:
        if pair.stem_path is None or not pair.stem_path.is_file():
            raise FileNotFoundError(f"Missing extracted stereo stem for {pair.name}")
        stem_leaf = sanitize_path_component(Path(pair.stem_filename).name, fallback=f"Track_{pair.pair_index:02d}.wav")
        dest_stem = samples_imported_dir / stem_leaf
        fast_copy_or_clone(pair.stem_path, dest_stem)
        rel_path = f"Samples/Imported/{stem_leaf}"
        project_stems.append((pair, rel_path, dest_stem))

    # Load base Ableton Live template (bounded size, falling back on parse/gzip error)
    _max_als_xml_bytes = 50 * 1024 * 1024
    template_path = _find_ableton_default_template()
    root: ET.Element | None = None
    if template_path is not None:
        try:
            with gzip.open(template_path, "rb") as fp:
                xml_bytes = fp.read(_max_als_xml_bytes + 1)
            if len(xml_bytes) <= _max_als_xml_bytes:
                root = ET.fromstring(xml_bytes)
        except (OSError, EOFError, zlib.error, ET.ParseError):
            root = None
    if root is None:
        root = _build_fallback_liveset_root()

    liveset = root.find("LiveSet")
    if liveset is None:
        raise RuntimeError("Invalid Ableton template: missing <LiveSet> element.")

    tracks_el = liveset.find("Tracks")
    if tracks_el is None:
        raise RuntimeError("Invalid Ableton template: missing <Tracks> element.")

    # Extract a prototype <AudioTrack> from the template, then remove all default MidiTracks/AudioTracks
    proto_audio_track = tracks_el.find("AudioTrack")
    if proto_audio_track is None:
        raise RuntimeError("Invalid Ableton template: missing prototype <AudioTrack>.")
    proto_audio_track = copy.deepcopy(proto_audio_track)

    return_tracks: list[ET.Element] = []
    used_track_ids: set[int] = set()
    for child in list(tracks_el):
        if child.tag == "ReturnTrack":
            if "Id" in child.attrib and child.attrib["Id"].isdigit():
                used_track_ids.add(int(child.attrib["Id"]))
            return_tracks.append(copy.deepcopy(child))
        tracks_el.remove(child)

    # Start AudioTrack IDs above any ReturnTrack IDs so <Tracks> list IDs never collide
    base_track_id = max(used_track_ids, default=0) + 10

    # Determine starting NextPointeeId
    next_pointee_el = liveset.find("NextPointeeId")
    next_id = int(next_pointee_el.attrib.get("Value", "25000")) if next_pointee_el is not None else 25000
    next_id = max(next_id, 30000)

    # Build one <AudioTrack> per active TP-7 stereo pair with distinct random palette colors
    ableton_palette = (1, 4, 9, 12, 14, 17, 20, 24, 27, 30, 35, 38, 41, 45, 49, 52, 56, 60, 64, 67)
    track_colors = (
        random.sample(ableton_palette, len(project_stems))
        if len(project_stems) <= len(ableton_palette)
        else [random.choice(ableton_palette) for _ in range(len(project_stems))]
    )
    for idx, (pair, rel_sample_path, abs_sample_path) in enumerate(project_stems):
        track_el = copy.deepcopy(proto_audio_track)
        track_el.attrib["Id"] = str(base_track_id + idx)
        next_id = _remap_track_pointee_ids(track_el, next_id)

        color_idx = track_colors[idx] if idx < len(track_colors) else TP7_PAIR_COLORS.get(pair.pair_index, 9)
        color_el = track_el.find("Color")
        if color_el is not None:
            color_el.attrib["Value"] = str(color_idx)

        name_el = track_el.find("Name")
        if name_el is not None:
            eff = name_el.find("EffectiveName")
            usr = name_el.find("UserName")
            ann = name_el.find("Annotation")
            if eff is not None:
                eff.attrib["Value"] = pair.name
            if usr is not None:
                usr.attrib["Value"] = pair.name
            if ann is not None:
                ann.attrib["Value"] = (
                    f"TP-7 Stereo Pair {pair.pair_index} (Ch {pair.left_channel}-{pair.right_channel}) | "
                    f"Peak {pair.peak_dbfs:.1f} dBFS | RMS {pair.rms_dbfs:.1f} dBFS"
                )

        # Configure external stereo input routing to match TP-7 / TX-6 stereo pair (S0..S5)
        in_routing = track_el.find("DeviceChain/AudioInputRouting")
        if in_routing is not None:
            target_el = in_routing.find("Target")
            lower_el = in_routing.find("LowerDisplayString")
            if target_el is not None:
                target_el.attrib["Value"] = f"AudioIn/External/S{pair.pair_index - 1}"
            if lower_el is not None:
                lower_el.attrib["Value"] = f"{pair.left_channel}/{pair.right_channel}"

        # Unfold track in Arrangement View
        unfolded_el = track_el.find("TrackUnfolded")
        if unfolded_el is not None:
            unfolded_el.attrib["Value"] = "true"

        # Build AudioClip for Arrangement View and Session View Slot 0
        arr_clip = _build_audio_clip_element(
            clip_id=next_id,
            clip_name=pair.name,
            color_index=color_idx,
            relative_sample_path=rel_sample_path,
            absolute_sample_path=abs_sample_path,
            num_frames=analysis.num_frames,
            sample_rate=analysis.sample_rate,
            duration_seconds=analysis.duration_seconds,
            bpm=bpm,
            warp=warp_clips,
            time_sig_num=time_sig_numerator,
            time_sig_den=time_sig_denominator,
            root_note=root_val,
            scale_name=scale_val,
            in_key=True,
            grid_offset_seconds=grid_offset_seconds,
        )
        next_id += 1

        sess_clip = _build_audio_clip_element(
            clip_id=next_id,
            clip_name=pair.name,
            color_index=color_idx,
            relative_sample_path=rel_sample_path,
            absolute_sample_path=abs_sample_path,
            num_frames=analysis.num_frames,
            sample_rate=analysis.sample_rate,
            duration_seconds=analysis.duration_seconds,
            bpm=bpm,
            warp=warp_clips,
            time_sig_num=time_sig_numerator,
            time_sig_den=time_sig_denominator,
            root_note=root_val,
            scale_name=scale_val,
            in_key=True,
            grid_offset_seconds=grid_offset_seconds,
        )
        next_id += 1

        # Insert into Arrangement View (<Sample><ArrangerAutomation><Events>)
        arr_events = track_el.find("DeviceChain/MainSequencer/Sample/ArrangerAutomation/Events")
        if arr_events is not None:
            arr_events.clear()
            arr_events.append(arr_clip)

        # Insert into Session View first slot (<ClipSlotList><ClipSlot Id="0"><ClipSlot><Value>)
        first_slot_val = track_el.find(
            "DeviceChain/MainSequencer/ClipSlotList/ClipSlot[@Id='0']/ClipSlot/Value"
        )
        if first_slot_val is not None:
            first_slot_val.clear()
            first_slot_val.append(sess_clip)

        tracks_el.append(track_el)

    # Re-append Return tracks after active AudioTracks
    for rt in return_tracks:
        tracks_el.append(rt)

    # Update Tempo on MainTrack / MasterTrack (Manual, Tempo AutomationEnvelope FloatEvents, and Scenes)
    bpm_str = f"{bpm:g}"
    for tempo_manual in liveset.findall(".//Tempo/Manual"):
        tempo_manual.attrib["Value"] = bpm_str

    for master_tag in ("MainTrack", "MasterTrack"):
        master_el = liveset.find(master_tag)
        if master_el is None:
            continue
        tempo_target = master_el.find("DeviceChain/Mixer/Tempo/AutomationTarget")
        if tempo_target is not None and "Id" in tempo_target.attrib:
            target_id = tempo_target.attrib["Id"]
            for env_el in master_el.findall("AutomationEnvelopes/Envelopes/AutomationEnvelope"):
                pid_el = env_el.find("EnvelopeTarget/PointeeId")
                if pid_el is not None and pid_el.attrib.get("Value") == target_id:
                    for fe in env_el.findall("Automation/Events/FloatEvent"):
                        fe.attrib["Value"] = bpm_str

    for scene_tempo in liveset.findall(".//Scenes/Scene/Tempo"):
        if "Value" in scene_tempo.attrib:
            scene_tempo.attrib["Value"] = bpm_str

    # Update global ScaleInformation and InKey in LiveSet
    for si in liveset.findall(".//ScaleInformation"):
        r_el = si.find("Root")
        n_el = si.find("Name")
        if r_el is not None:
            r_el.attrib["Value"] = str(root_val)
        if n_el is not None:
            n_el.attrib["Value"] = str(scale_val)

    for ik in liveset.findall(".//InKey"):
        ik.attrib["Value"] = "true"

    # Open directly in Arrangement View (Value="1") so linear TP-7 tracks are immediately visible
    doc_view = liveset.find("SelectedDocumentViewInMainWindow")
    if doc_view is not None:
        doc_view.attrib["Value"] = "1"

    # Populate <Locators> from TP-7 WAV cue points if present
    _populate_locators(liveset, analysis.cue_markers, bpm=bpm)

    if next_pointee_el is not None:
        next_pointee_el.attrib["Value"] = str(next_id + 100)

    als_filename = safe_name if safe_name.endswith(".als") else f"{safe_name}.als"
    als_path = project_dir / als_filename

    xml_bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    with gzip.open(als_path, "wb", compresslevel=6) as gz_fp:
        gz_fp.write(xml_bytes)

    return project_dir, als_path


def _populate_locators(
    liveset: ET.Element,
    cue_markers: Sequence[CueMarker],
    bpm: float,
) -> None:
    """Populate Ableton Live <Locators> from TP-7 cue points."""
    if not cue_markers:
        return
    outer_loc = liveset.find("Locators")
    if outer_loc is None:
        outer_loc = ET.SubElement(liveset, "Locators")
    inner_loc = outer_loc.find("Locators")
    if inner_loc is None:
        inner_loc = ET.SubElement(outer_loc, "Locators")
    else:
        inner_loc.clear()

    for idx, cue in enumerate(cue_markers):
        beat_time = max(0.0, cue.time_seconds * (bpm / 60.0))
        loc_el = ET.SubElement(inner_loc, "Locator", {"Id": str(idx)})
        ET.SubElement(loc_el, "LomId", {"Value": "0"})
        ET.SubElement(loc_el, "Time", {"Value": f"{beat_time:.6f}".rstrip("0").rstrip(".")})
        ET.SubElement(loc_el, "Name", {"Value": cue.label or f"Cue {cue.cue_id}"})
        ET.SubElement(loc_el, "Annotation", {"Value": "TP-7 Cue Marker"})
        ET.SubElement(loc_el, "IsSongStart", {"Value": "false"})
