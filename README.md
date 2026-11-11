# StlipSeven

**StlipSeven** is a command-line tool and Python library (designed with a clean backend API for an upcoming GUI frontend) that converts **Teenage Engineering TP-7** 12-track WAV recordings into **Ableton Live (`.als`)** and **Apple Logic Pro (`.logicx` / `.fcpxml`)** projects.

## Key Features

- **12 Tracks → 6 Stereo Pairs**: Maps the 12 interleaved channels of a TP-7 recording (`Ch 1–2`, `Ch 3–4`, `Ch 5–6`, `Ch 7–8`, `Ch 9–10`, `Ch 11–12`) into 6 stereo pairs.
- **Only Tracks With Audio**: Analyzes Peak and RMS levels in `dBFS` across each stereo pair and filters out both pure digital silence (`0`) and faint analog noise on unconnected jacks (configurable threshold, default `-70.0 dBFS`). Only active stereo pairs are extracted as stereo `.wav` stems and added to the DAW project.
- **Direct TP-7 USB MTP Support**: Pull recordings directly from a connected TP-7 over USB-C via Media Transfer Protocol (`--from-tp7` / `stlipseven tp7`) or pass a local `.wav` file path.
- **Native DAW Project Generation**:
  - **Ableton Live**: Generates `<Name> Project/<Name>.als` (gzipped XML) with extracted stereo stems in `Samples/Imported/`, clips placed at `1.1.1` in Arrangement View and Scene 1 of Session View, distinct TP-7 track colors, stereo input routings (`1/2`..`11/12`), and `<Locator>` markers from TP-7 cue points.
  - **Apple Logic Pro**: Generates `<Name> Logic Project/<Name>.logicx` with stereo stems in `Media/Audio Files/`, configured `MetaData.plist` & `ProjectInformation.plist`, plus `<Name>.fcpxml` (Final Cut Pro XML v1.10) and `<Name>.tl` (OpenTL) multi-lane timelines with only the active stereo tracks aligned at Bar 1.
- **Zero External Python Dependencies**: Works out of the box with standard library Python 3.10+ (supports 16/24/32-bit PCM, 32-bit IEEE Float, `WAVE_FORMAT_EXTENSIBLE`, RF64/BW64, BWF `bext`, and RIFF `cue ` chunks).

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

Requires `libmtp` on macOS (`brew install libmtp`). Close Teenage Engineering Field Kit or Android File Transfer first so MTP isn't locked by another process.

```bash
# Check USB & MTP status
python3 -m stlipseven tp7 status

# List WAV recordings on the TP-7
python3 -m stlipseven tp7 list

# Pull the latest WAV recording from the TP-7 and generate Ableton + Logic projects
python3 -m stlipseven convert --from-tp7 -o ./Projects

# Pull a specific recording by MTP File ID or filename substring
python3 -m stlipseven convert --from-tp7 --tp7-file 105 --daw logic -o ./Projects
```

### 3. Inspect a TP-7 WAV File (6 Stereo Pair Meters)

```bash
python3 -m stlipseven inspect path/to/TP7_Recording.wav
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
