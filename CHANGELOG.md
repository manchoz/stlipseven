# Changelog

All notable changes to **StlipSeven** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.3.0] - 2026-12-20

### Added
- Standalone macOS `StlipSeven.app` bundle and compressed `.dmg` build pipeline (`packaging/build_macos.py`, `packaging/stlipseven.spec`, `packaging/entitlements.plist`) bundling Python, `PyQt6`, `libmtp.dylib`, `mkvmerge`/`mkvextract`, `wavpack`/`wvunpack`, and `flac`, with unified launcher (`stlipseven/launcher.py`), frozen runtime discovery (`stlipseven/runtime.py`), update checker (`stlipseven/updates.py`), Homebrew Cask (`Casks/stlipseven.rb`), and GitHub Actions release workflow (`.github/workflows/release.yml`).
- `.tp7` UTI export (`UTExportedTypeDeclarations`) and CLI symlink installer (`install_cli_symlink()`).
- Lossless multitrack archiving & bit-exact restoration (`stlipseven backup`, `stlipseven tp7 backup`, `stlipseven restore`) supporting `.tp7/` per-pair FLAC bundles (`afconvert` / `flac` / `.wav.xz` fallback) and single-file `.wv` WavPack (`-h -x1`) archives, plus direct `inspect` and `convert` from `.tp7/` and `.wv` archives.
- Optional `PyQt6` Field desktop application (`stlipseven ui` / `stlipseven-ui`, `stlipseven[ui]`) with Field White & Field Black themes, Console & Compact layouts, unified `LIBRARY` / `TP-7 USB` views, stereo Peak/RMS meters, motorized TP-7 reels, Standard & `EXT` recording tables, and bundled SIL OFL 1.1 `Source Code Pro` + macOS `SF Mono` fonts.
- macOS `StlipSeven.app` bundle generator & installer (`stlipseven install-app`) with compiled Mach-O launcher (`dlopen` + `Py_BytesMain`), `.wav`/`.tp7`/`.wv`/`.mka` Dock drop support, and native macOS menu bar.
- Persistent stdlib JSON configuration (`stlipseven/config.py`, `stlipseven config show|path|reset`, `--no-config`, `STLIPSEVEN_CONFIG`) shared by CLI and Field UI, with `Path.home()` default output and browse directories.

### Fixed
- Frozen CoreMIDI subprocess dispatch (`_STLIPSEVEN_COREMIDI_SUBPROC=1 -c ...`) in `stlipseven/launcher.py`.
- macOS Dock Quit / `Cmd+Tab`+`Q` / Logout termination handling (`QEvent.Type.Quit` in `_MacOSAppEventFilter`).
- Safe, idempotent `install_cli_symlink()` and resolved `cli_executable_path()` preventing circular self-symlinks and real-file overwrites.
- Dylib isolation and deduplication (`libbrew_*.dylib` prefixing, realpath dedupe, `LC_RPATH` stripping, and zero-leak checks) in `packaging/build_macos.py`, eliminating PyQt6 `QtCore` / OpenSSL / `libusb` collisions and duplicate ICU libraries.
- Post-staple `.dmg.sha256` computation and CI tag-to-`__version__` verification in `.github/workflows/release.yml`.
- Safe `Ctrl-C` MTP transfer cancellation via 1 MiB `LIBMTP_GetPartialObject` chunking (avoiding `libmtp` `ptp_usb_event` `0x8` segfault on non-zero `LIBMTP_progressfunc_t` return).
- Fallback Ableton `.als` `<ScaleInformation>` parity and Logic `ProjectData` CI guards when DAW templates are not installed locally.

## [0.1.0] - 2026-11-13

### Added
- 12-channel (48 kHz = 6 stereo pairs) and 6-channel (96 kHz = 3 stereo pairs) WAV/RF64/BW64 analysis and active-track stereo stem extraction (zero external Python dependencies).
- Multi-window onset tempo detection, non-destructive `--align-grid` beat-phase alignment, and Goertzel + Krumhansl-Schmuckler musical key/scale detection.
- Ableton Live (`.als`) and Apple Logic Pro (`.logicx`, `.fcpxml`, `.tl`) project generators with distinct track/clip colors, tempo/key metadata, and cue markers.
- Direct TP-7 USB MTP support (`tp7 status`, `tp7 list -l`, `tp7 inspect --peak`, `tp7 pull`, `--from-tp7`) with automatic macOS CoreMIDI SysEx Audio/MIDI → MTP mode switching and single-session uncached `libmtp.dylib` access.
- CLI ergonomics: `completions` (`bash`, `zsh`, `fish`), recursive `help`, and curated `examples` subcommands.
