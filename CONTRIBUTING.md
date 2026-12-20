# Contributing & Development Guide

Guide for setting up, testing, linting, and releasing **StlipSeven**.

For user documentation, see [`README.md`](README.md). For architecture and inner workings, see [`ARCHITECTURE.md`](ARCHITECTURE.md). For AI agent context and low-level `.als`, `.logicx`, and TP-7 SysEx/MTP binary invariants, see [`AGENTS.md`](AGENTS.md).

## Prerequisites

- **Python**: `>= 3.10`
- **uv**: Fast Python package, environment, and build manager:
  ```zsh
  brew install uv
  ```
- **libmtp** *(optional, only for live TP-7 USB MTP testing on macOS)*:
  ```zsh
  brew install libmtp
  ```
- **mkvtoolnix** *(optional, only for single-file `.mka` Matroska backup testing; the `.mka` round-trip tests skip without `mkvmerge`/`mkvextract`)*:
  ```zsh
  brew install mkvtoolnix
  ```
- **wavpack** *(optional, only for single-file `.wv` lossless archive testing)*:
  ```zsh
  brew install wavpack
  ```
- **flac** *(optional, used for 32-bit PCM `.tp7/` fallback and bundled by `packaging/build_macos.py`)*:
  ```zsh
  brew install flac
  ```
- **ripgrep (`rg`)** *(optional, fast `.gitignore`-aware code search for humans and agents)*:
  ```zsh
  brew install ripgrep
  ```
- **ast-grep (`sg`)** *(optional, AST-aware structural Python search)*:
  ```zsh
  brew install ast-grep
  ```

## Setup

```zsh
git clone <repo-url> && cd StlipSeven

# Create .venv/ and install dev dependencies + PyQt6 UI extra (recommended so offscreen UI tests run)
uv sync --extra ui
# Add standalone macOS packaging tools (PyInstaller) when building StlipSeven.app / .dmg:
# uv sync --extra ui --group packaging
# Or CLI/dev-only without PyQt6:
# uv sync

# Optional: install `stlipseven` + `stlipseven-ui` globally in editable mode
uv tool install -e ".[ui]"
# Or CLI-only:
# uv tool install -e .

# Optional: enable the repo pre-commit hook (blocks .wav/.als/.logicx commits & runs ruff)
git config core.hooksPath .githooks
```

## Daily Workflow

`uv run` automatically uses the project's `.venv/` without manual activation.

```zsh
# Run the full test suite (stdlib unittest, including headless QT_QPA_PLATFORM=offscreen PyQt6 tests)
uv run --no-sync python3 -m unittest discover -s tests -v

# Or via pytest
uv run --no-sync pytest

# Lint (rules configured in pyproject.toml)
uv run --no-sync ruff check .

# Smoke-test the CLI and Field Desktop UI directly
uv run stlipseven examples
uv run stlipseven config show
uv run stlipseven demo-wav /tmp/demo.wav
uv run stlipseven-ui --help
uv run stlipseven ui
uv run stlipseven install-app --help
```

### Shell Completions (bash, zsh, fish)

- **Bash** (current session, or add to `~/.bashrc` / `~/.bash_profile`, or save to `~/.local/share/bash-completion/completions/stlipseven`):
  ```bash
  source <(stlipseven completions bash)
  ```
- **Zsh** (save to a directory in `$fpath` before `compinit`):
  ```zsh
  mkdir -p ~/.zsh/completions
  stlipseven completions zsh > ~/.zsh/completions/_stlipseven
  ```
  Ensure `fpath=(~/.zsh/completions $fpath)` appears before `autoload -Uz compinit && compinit` in `~/.zshrc`, then run `exec zsh`.
- **Fish**:
  ```fish
  mkdir -p ~/.config/fish/completions
  stlipseven completions fish > ~/.config/fish/completions/stlipseven.fish
  ```

## Project Rules

1. **Zero external core dependencies**: `dependencies = []` in `pyproject.toml`. All core CLI/library runtime features must use only the Python standard library (plus optional macOS system frameworks/`libmtp` via `ctypes`). Desktop UI dependencies stay strictly isolated under `[project.optional-dependencies] ui = ["PyQt6>=6.6"]` with bundled SIL OFL 1.1 fonts under `[tool.setuptools.package-data]`.
2. **Never commit generated audio or DAW projects**: Keep `.wav`, `.als`, `.logicx/`, `* Project/`, and `* Logic Project/` untracked (enforced by `.gitignore`).
3. **Verify before committing**: Inside the `uv sync --extra ui` environment, both `uv run --no-sync ruff check .` and `uv run --no-sync python3 -m unittest discover -s tests -v` must pass (with live offscreen `PyQt6` tests running unskipped; `TestStlipSeven.setUp` isolates `STLIPSEVEN_CONFIG` to a temp file per test so host preferences never affect test runs).

## macOS-Specific Implementation

StlipSeven runs anywhere with Python 3.10+, and uses optional macOS system integrations (loaded via `ctypes` or standard macOS paths, each with a safe fallback when unavailable):

- **SIMD Audio Stats (`Accelerate.framework`)** — [`stlipseven/audio.py`](stlipseven/audio.py): On `darwin` little-endian, loads `/System/Library/Frameworks/Accelerate.framework/Accelerate` (`vDSP`) for fast Peak/RMS calculation; falls back to pure-Python `array` math elsewhere.
- **APFS Copy-on-Write Cloning (`clonefile(2)`)** — [`stlipseven/audio.py`](stlipseven/audio.py): Uses `libSystem` `clonefile` for instant zero-copy stem cloning on APFS volumes, falling back to `shutil.copy2`.
- **TP-7 USB & CoreMIDI SysEx Switching** — [`stlipseven/midi.py`](stlipseven/midi.py), [`stlipseven/mtp.py`](stlipseven/mtp.py): Uses `ioreg` for USB device detection and `CoreMIDI.framework` / `CoreFoundation.framework` via `ctypes` to query TE SysEx `greet` metadata and switch a TP-7 from USB Audio/MIDI mode to MTP mode. CoreMIDI endpoint probing and handshakes run in a short-lived subprocess (`_run_coremidi_subprocess` with `_STLIPSEVEN_COREMIDI_SUBPROC=1`) so hot-plugged / newly powered-on TP-7 units are detected without stale per-process CoreMIDI caches, and powered-off/standby USB attachments (`0x2367:0x0019` `"TP-7"` with no active MIDI or MTP interface) surface `powered_off=True` cleanly. *(Note: macOS system frameworks live in the dyld shared cache, so load them directly with `ctypes.CDLL(...)` without `os.path.exists` checks.)*
- **Single-Session MTP (`libmtp.dylib`)** — [`stlipseven/mtp.py`](stlipseven/mtp.py): Prefers Homebrew's `libmtp.dylib` (`brew install libmtp`) via `ctypes` for uncached folder traversal and partial WAV header/audio reads (with `mtp-files` / `mtp-getfile` CLI fallback), retries `_open_libmtp_device` up to `6` times (`0.3s` sleep) with `_release_macos_ptpcamerad()` to settle USB re-enumeration races, supports single/multi-recording selection (`select_tp7_files` with comma-separated tokens) and `backup_tp7_recordings` in one open session, and emits granular `on_stage` / `on_progress` / `on_file_progress` callbacks for UI scan/inspect/transfer feedback.
- **DAW Templates & `--open`** — [`stlipseven/ableton.py`](stlipseven/ableton.py), [`stlipseven/logic.py`](stlipseven/logic.py), [`stlipseven/cli.py`](stlipseven/cli.py): Searches `/Applications/Ableton Live*.app` (`DefaultLiveSet.als`) and `/Applications/Logic Pro*.app` (`05 Multi-Track Stereo Production.logicx`) when installed on macOS (falling back to built-in generators/XML), and launches projects via `/usr/bin/open` when `--open` is passed.
- **Field Desktop UI Fonts** — [`stlipseven/ui/widgets.py`](stlipseven/ui/widgets.py), `stlipseven/ui/fonts/`: Registers bundled `SourceCodePro-Regular.ttf` / `SourceCodePro-Bold.ttf` plus macOS `Terminal.app` `SF-Mono-{Regular,Medium,Semibold,Bold}.otf` and `/System/Library/Fonts/Supplemental/PTMono.ttc` via `QFontDatabase.addApplicationFont`, and filters `FIELD_FONT_CANDIDATES` strictly against `set(QFontDatabase.families())` so Qt does not waste startup time aliasing missing font families.
- **Field Desktop UI Lifecycle & Layout Invariants** — [`stlipseven/ui/app.py`](stlipseven/ui/app.py), [`stlipseven/ui/theme.py`](stlipseven/ui/theme.py): Detaches still-running `ControllerWorker(QThread)` instances into `_LINGERING_WORKERS` until `finished` and invokes `_shutdown_worker()` on `closeEvent` / `app.aboutToQuit` (preventing `QThread: Destroyed while thread '' is still running` aborts on re-conversion or exit); pairs a periodic `QTimer` with `signal.SIGINT` (`_on_sigint`) so `Ctrl-C` exits cleanly with code `130`; applies `QHeaderView.ResizeMode.Stretch` to the `RECORDING` column (`col 1` standard, `col 2` `EXT`) plus `QHeaderView` / `QTableCornerButton::section` panel background styling without calling protected C++ `QHeaderView` methods (`resizeSections()`, `updateGeometries()`); and uses `QLayout.SizeConstraint.SetNoConstraint` + `_activate_body_layouts()` when fullscreen or maximized (`_is_fullscreen_or_maximized()`) so mode switches resize content properly on macOS and headless `offscreen` (`800x800` virtual `QScreen`).

## Recommended Dev Environment (Humans & Agents)

- **CLI & Python Tooling**: `uv` (env/build/publish), `ruff` (linting via `[tool.ruff]` in [`pyproject.toml`](pyproject.toml)), `pytest` (optional test runner alongside `unittest`), and `libmtp` (`brew install libmtp`) for live TP-7 MTP testing.
- **Editor / IDE Plugins**:
  - **VS Code / Cursor / Antigravity IDE**: Install the **Python** and **Ruff** (`charliermarsh.ruff`) extensions and select `.venv/bin/python` (created by `uv sync`) as the interpreter so in-editor diagnostics match `uv run ruff check .`.
  - **Zed**: Select `.venv/bin/python` as the Python toolchain and install the **Ruff** extension (Zed picks up `[tool.ruff]` from [`pyproject.toml`](pyproject.toml) automatically).
- **Hardware & DAW Rig (optional, for end-to-end verification)**:
  - **TP-7**: Connect directly via USB-C (avoid unpowered hubs) and close Field Kit or Android File Transfer so nothing else claims the USB MTP interface.
  - **DAWs**: Ableton Live 11/12 and/or Apple Logic Pro in `/Applications/` to verify template discovery (`DefaultLiveSet.als`, `05 Multi-Track Stereo Production.logicx`) and real DAW loading.
- **AI Coding Agents & Harnesses (Pi.dev, Codex, Claude Code, etc.)**:
  - [`AGENTS.md`](AGENTS.md) at the repo root and `.agents/skills/` ([`logicx-binary-editing`](.agents/skills/logicx-binary-editing/SKILL.md), [`tp7-mtp-protocol`](.agents/skills/tp7-mtp-protocol/SKILL.md), [`mka-backup-format`](.agents/skills/mka-backup-format/SKILL.md), [`macos-native-packaging`](.agents/skills/macos-native-packaging/SKILL.md)) are the single source of truth — avoid duplicating instructions into harness-specific files.
  - **Recommended harness workflow (e.g. Pi.dev)**: Start in the repo root so [`AGENTS.md`](AGENTS.md) is loaded, have the agent read the relevant `.agents/skills/*/SKILL.md` before editing `logic.py`, `mtp.py`, `backup.py`, or `packaging/`, sync `uv sync --extra ui` once, write scratch `.wav`/DAW outputs to `/tmp` (never commit them), and verify every change with `uv run --no-sync ruff check .` and `uv run --no-sync python3 -m unittest discover -s tests -v`.
  - **Context & token efficiency**: Scope each agent session to one milestone (use `/compact` or a new session after committing), use `rg -n` (or `ast-grep` / IDE LSP go-to-references for structural Python queries) before reading large modules ([`stlipseven/audio.py`](stlipseven/audio.py), [`stlipseven/mtp.py`](stlipseven/mtp.py)), and run targeted `unittest` cases while iterating before running the full suite.

## Hardware & DAW Smoke-Test Checklist

Unit tests mock USB/CoreMIDI; run this quick live check before tagging a release or after touching [`stlipseven/midi.py`](stlipseven/midi.py), [`stlipseven/mtp.py`](stlipseven/mtp.py), [`stlipseven/ableton.py`](stlipseven/ableton.py), or [`stlipseven/logic.py`](stlipseven/logic.py):

```zsh
stlipseven tp7 status
stlipseven tp7 list -l --sort date --desc
stlipseven tp7 inspect latest --peak
stlipseven convert --from-tp7 --align-grid -o /tmp/tp7_smoke
stlipseven tp7 backup latest -o /tmp/tp7_smoke_backups
```
Open the generated `.als` in Ableton Live and `.logicx` in Apple Logic Pro to confirm track names, colors, BPM, key, and Bar 1 Beat 1 alignment.

## Building the Standalone macOS App & DMG

Unlike `stlipseven install-app` (which wraps your local Python environment for dev use), `packaging/build_macos.py` builds a self-contained `StlipSeven.app` bundling Python, `PyQt6`, `libmtp`, `mkvmerge`/`mkvextract`, `wavpack`/`wvunpack`, and `flac`, then packages a compressed `.dmg`:

```zsh
brew install libmtp mkvtoolnix wavpack flac
uv sync --extra ui --group packaging

# Build app, relocate dylibs, ad-hoc sign, run stripped-PATH smoke tests, and create DMG
PYINSTALLER_CONFIG_DIR=/tmp/pyinstaller_cache uv run --no-sync python3 packaging/build_macos.py
# Useful flags: --skip-dmg, --skip-sign, --skip-smoke-tests, --arch arm64|x86_64
```

Verify zero external dylib leaks and signature integrity:
```zsh
otool -L dist/StlipSeven.app/Contents/Resources/bin/* dist/StlipSeven.app/Contents/Frameworks/lib*.dylib | rg "/opt/homebrew|/usr/local|/opt/local" || echo "0 otool -L leaks"
otool -l dist/StlipSeven.app/Contents/Resources/bin/* dist/StlipSeven.app/Contents/Frameworks/lib*.dylib | rg -A2 "LC_RPATH" | rg "/opt/homebrew|/usr/local|/opt/local" || echo "0 LC_RPATH leaks"
codesign --verify --deep --strict dist/StlipSeven.app
```

## Release Checklist (macOS DMG, Homebrew Cask & PyPI)

1. Bump `__version__` in `stlipseven/__init__.py` (read dynamically by `pyproject.toml`) and update `version` in [`Casks/stlipseven.rb`](Casks/stlipseven.rb) and [`CHANGELOG.md`](CHANGELOG.md).
2. Verify lint and tests:
   ```zsh
   uv run --no-sync ruff check .
   uv run --no-sync python3 -m unittest discover -s tests -v
   ```
3. Tag and push to trigger [`.github/workflows/release.yml`](.github/workflows/release.yml) (verifies the tag matches `v<stlipseven.__version__>`, builds `arm64` and `x86_64` DMGs, computes post-staple `.sha256` files, and uploads them to GitHub Releases):
   ```zsh
   git tag -a "v$(python3 -c 'import stlipseven; print(stlipseven.__version__)')" -m "Release v..."
   git push origin main --tags
   ```
   *(Optional Developer ID signing/notarization uses GitHub secrets `APPLE_CERTIFICATE_BASE64`, `APPLE_CERTIFICATE_PASSWORD`, `APPLE_SIGNING_IDENTITY`, `APPLE_NOTARY_KEY_BASE64`, `APPLE_NOTARY_KEY_ID`, and `APPLE_NOTARY_ISSUER_ID`.)*
4. Update `sha256` (`arm:` and `intel:`) in [`Casks/stlipseven.rb`](Casks/stlipseven.rb) with the published checksums from the release job.
5. Optional PyPI publish:
   ```zsh
   rm -rf dist/
   uv build
   uv publish
   ```
