# Changelog

All notable changes to **StlipSeven** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-11-13

### Added
- 12-channel (48 kHz = 6 stereo pairs) and 6-channel (96 kHz = 3 stereo pairs) WAV/RF64/BW64 analysis and active-track stereo stem extraction (zero external Python dependencies).
- Multi-window onset tempo detection, non-destructive `--align-grid` beat-phase alignment, and Goertzel + Krumhansl-Schmuckler musical key/scale detection.
- Ableton Live (`.als`) and Apple Logic Pro (`.logicx`, `.fcpxml`, `.tl`) project generators with distinct track/clip colors, tempo/key metadata, and cue markers.
- Direct TP-7 USB MTP support (`tp7 status`, `tp7 list -l`, `tp7 inspect --peak`, `tp7 pull`, `--from-tp7`) with automatic macOS CoreMIDI SysEx Audio/MIDI → MTP mode switching and single-session uncached `libmtp.dylib` access.
- CLI ergonomics: `completions` (`bash`, `zsh`, `fish`), recursive `help`, and curated `examples` subcommands.
