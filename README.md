# StlipSeven

**StlipSeven** is a command-line tool and Python library (designed with a clean backend API for an upcoming GUI frontend) that converts **Teenage Engineering TP-7** 12-track WAV recordings into **Ableton Live (`.als`)** and **Apple Logic Pro (`.logicx` / `.fcpxml`)** projects.

## Key Features

- **12 Tracks (48 kHz) or 6 Tracks (96 kHz)**: Maps 12 interleaved channels (`Ch 1–2` .. `Ch 11–12`) into 6 stereo pairs (or 6 channels at 96 kHz into 3 stereo pairs).
- **Only Tracks With Audio**: Analyzes Peak and RMS levels in `dBFS` across each stereo pair and filters out both pure digital silence (`0`) and faint analog noise on unconnected jacks (configurable threshold, default `-70.0 dBFS`). Only active stereo pairs are extracted as stereo `.wav` stems and added to the DAW project.
- **Automatic Tempo, Beat-Phase & Key Detection**:
  - Detects project BPM (`--bpm` to override) using onset autocorrelation anchored on **Track 1 (`Ch 1–2`)** by default or any chosen stereo pair (`--tempo-track 1..6`), falling back to TP-7 `acid` metadata BPM when needed.
  - Detects the beat-grid start offset (`--align-grid`) on the anchor track and aligns all active stems sample-accurately to **Bar 1 Beat 1** without modifying the extracted WAV files.
  - Detects the musical root note and major/minor scale (`-k` / `--key` to override, e.g. `C#m`, `F minor`) using a multi-window Goertzel chromagram + Krumhansl-Schmuckler key profiles.
- **Direct TP-7 USB MTP Support**: Pull recordings directly from a connected TP-7 over USB-C via Media Transfer Protocol (`--from-tp7` / `stlipseven tp7`) or pass a local `.wav` file path.
- **Native DAW Project Generation**:
  - **Ableton Live**: Generates `<Name> Project/<Name>.als` (gzipped XML) with extracted stereo stems in `Samples/Imported/`, detected BPM (including Tempo automation envelope & Scene tempos), key (`ScaleInformation` + `InKey`), clips aligned at `1.1.1` in Arrangement View and Scene 1 of Session View, distinct randomized track/clip colors, stereo input routings (`1/2`..`11/12`), and `<Locator>` markers from TP-7 cue points.
  - **Apple Logic Pro**: Generates `<Name> Logic Project/<Name>.logicx` with clean stereo audio channel strips, distinct randomized track/region colors, detected BPM & key (`MetaData.plist` + binary `ProjectData`), aligned audio regions at Bar 1 Beat 1, plus `<Name>.fcpxml` (Final Cut Pro XML v1.8) and `<Name>.tl` (OpenTL) multi-lane timelines.
- **Zero External Python Dependencies**: Works out of the box with standard library Python 3.10+ (`GPL-3.0-or-later`), supporting 16/24/32-bit PCM, 32-bit IEEE Float, `WAVE_FORMAT_EXTENSIBLE`, RF64/BW64, BWF `bext`, `acid`, and RIFF `cue ` chunks.

---

## Quick Start

### 1. Convert a Local TP-7 Multitrack WAV File

```bash
# Generate both Ableton Live and Logic Pro projects (shorthand)
python3 -m stlipseven path/to/TP7_Recording.wav -o ./Projects

# Generate only an Ableton Live project with custom stereo pair names and open it
python3 -m stlipseven convert path/to/TP7_Recording.wav \
  --daw ableton \
  --bpm 124 \
  --track-name "1=OP-XY" \
  --track-name "2=TX-6 Synth" \
  --track-name "3=TP-7 Mic" \
  --open
```

### 2. Fetch Directly from TP-7 over USB (MTP)

1. Connect the TP-7 via USB-C and put it into **MTP mode** by holding **Stop** while turning **Power** on (**Power + Stop**).
2. Requires `libmtp` (`brew install libmtp` on macOS). Close Teenage Engineering Field Kit or Android File Transfer so another app isn't claiming the USB session (on macOS, StlipSeven will automatically warn and stop `ptpcamerad` if it is holding the USB MTP lock).

```bash
# Check USB & MTP status
python3 -m stlipseven tp7 status

# List WAV recordings on the TP-7 (optionally sort by id, size, date, or path)
python3 -m stlipseven tp7 list
python3 -m stlipseven tp7 list --sort date --desc

# Pull the latest WAV recording from the TP-7 and generate Ableton + Logic projects
python3 -m stlipseven convert --from-tp7 -o ./Projects

# Pull a specific recording by MTP File ID or filename substring
python3 -m stlipseven convert --from-tp7 --tp7-file 105 --daw logic -o ./Projects
```

### 3. Inspect a TP-7 WAV File (Meters, Tempo, Beat Offset & Key)

```bash
# Default inspection (Track 1 prioritized for tempo & beat offset)
python3 -m stlipseven inspect path/to/TP7_Recording.wav

# OP-XY profile and custom tempo anchor track (e.g. drums on stereo pair 3)
python3 -m stlipseven inspect path/to/TP7_Recording.wav --profile opxy --tempo-track 3
```

---

## Tempo Tracking, Grid Alignment & Key Detection

### Tempo Tracking (`--tempo-track`, `--bpm`, `--profile`)
* By default, StlipSeven prioritizes **Track 1 (`Ch 1–2`)** when active (ideal for an OP-XY master/drum/bass submix with `--profile opxy`), and automatically detects BPM using multi-window onset novelty + comb autocorrelation. If Track 1 is silent or audio onset detection is inconclusive, it falls back to the first active pair or the WAV's embedded TP-7 `acid` tempo tag.
* Use **`--tempo-track N`** (`1..6`) if your rhythmic reference (e.g. drum machine or click) is recorded on a different stereo pair.
* Use **`--bpm VALUE`** (`5.0..990.0`) to override the project tempo manually.

### Beat-Grid Alignment (`--align-grid`)
* TP-7 recordings often include pre-roll silence or start slightly between beats before a sequencer begins playing.
* Passing **`--align-grid`** analyzes the anchor track (`--tempo-track`, default Track 1) with a 128-sample hop RMS onset envelope, folds onsets across `60.0 / BPM` to lock beat phase, and finds the beat start offset (`t0`).
* That single shared offset is applied **non-destructively** and identically to every active track so multi-track phase stays sample-locked:
  * **Ableton Live (`.als`)**: Sets `<WarpMarker Id="0" SecTime="<t0>" BeatTime="0" />` and `<LoopStart>` / `<HiddenLoopStart>` on every `<AudioClip>`.
  * **Logic Pro (`.logicx` & `.tl`)**: Sets each `AuRg` region's start frame (`round(t0 * sample_rate)`) and adjusted frame length while leaving the extracted `.wav` files in `Media/Audio Files/` untouched.

### Root Note & Musical Scale Detection (`-k` / `--key`)
* StlipSeven analyzes harmonic content across all active tracks using multi-window downsampled (~6 kHz) Goertzel chromagrams (`A1`–`C6`) matched against Krumhansl-Schmuckler major/minor profiles, reporting both key and confidence (e.g. `C# minor (85%)`).
* The resolved key is written to **Ableton Live** (`<ScaleInformation>` + `<InKey Value="true" />` globally and per clip) and **Apple Logic Pro** (`SongKey`, `SongGenderKey`, `SignatureKey` in `MetaData.plist`, plus `Song` `+179/+879` and Signature `EvSq` in `ProjectData`).
* Use **`-k` / `--key`** (e.g. `-k "C#m"`, `--key "F minor"`, `--key "G major"`) to override auto-detection.

### Relevant Examples

```bash
# Auto-detect tempo & key, use OP-XY Track 1 naming, align all tracks to Bar 1 Beat 1, and open
python3 -m stlipseven convert 2026-10-15_212214_000.wav \
  --profile opxy \
  --tempo-track 1 \
  --align-grid \
  --open

# Use Pair 3 (Ch 5-6) as the drum anchor for tempo/grid detection and override key to C# minor
python3 -m stlipseven convert session.wav \
  --tempo-track 3 \
  --align-grid \
  --key "C#m" \
  --daw both

# Override tempo to 118 BPM, recompute beat phase at 118 BPM, and enable Ableton Clip Warping
python3 -m stlipseven convert session.wav \
  --daw ableton \
  --bpm 118 \
  --align-grid \
  --warp
```

### 4. Generate a Demo 12-Channel TP-7 WAV File for Testing

```bash
python3 -m stlipseven demo-wav ./TP7_Demo_12ch.wav --duration 4.0 --active-pairs 1,3,5
python3 -m stlipseven ./TP7_Demo_12ch.wav -o ./DemoOutput
```

---

## Installing the `stlipseven` CLI Binary

```bash
pip install -e .
stlipseven --help
```

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

StlipSeven is free software released under the **GNU General Public License v3.0 or later** (`GPL-3.0-or-later`). See [LICENSE](LICENSE) for the full license text.
