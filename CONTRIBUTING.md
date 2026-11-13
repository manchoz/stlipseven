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

# Create .venv/ and install dev dependencies (pytest, ruff)
uv sync

# Optional: install `stlipseven` globally in editable mode
uv tool install -e .

# Optional: enable the repo pre-commit hook (blocks .wav/.als/.logicx commits & runs ruff)
git config core.hooksPath .githooks
```

## Daily Workflow

`uv run` automatically uses the project's `.venv/` without manual activation.

```zsh
# Run the full test suite (stdlib unittest)
uv run python -m unittest discover -s tests -v

# Or via pytest
uv run pytest

# Lint (rules configured in pyproject.toml)
uv run ruff check .

# Smoke-test the CLI directly
uv run stlipseven examples
uv run stlipseven demo-wav /tmp/demo.wav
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

1. **Zero external runtime dependencies**: `dependencies = []` in `pyproject.toml`. All runtime features must use only the Python standard library (plus optional macOS system frameworks/`libmtp` via `ctypes`).
2. **Never commit generated audio or DAW projects**: Keep `.wav`, `.als`, `.logicx/`, `* Project/`, and `* Logic Project/` untracked (enforced by `.gitignore`).
3. **Verify before committing**: Both `uv run ruff check .` and `uv run python -m unittest discover -s tests -v` must pass.

## macOS-Specific Implementation

StlipSeven runs anywhere with Python 3.10+, and uses optional macOS system integrations (loaded via `ctypes` or standard macOS paths, each with a safe fallback when unavailable):

- **SIMD Audio Stats (`Accelerate.framework`)** — [`stlipseven/audio.py`](stlipseven/audio.py): On `darwin` little-endian, loads `/System/Library/Frameworks/Accelerate.framework/Accelerate` (`vDSP`) for fast Peak/RMS calculation; falls back to pure-Python `array` math elsewhere.
- **APFS Copy-on-Write Cloning (`clonefile(2)`)** — [`stlipseven/audio.py`](stlipseven/audio.py): Uses `libSystem` `clonefile` for instant zero-copy stem cloning on APFS volumes, falling back to `shutil.copy2`.
- **TP-7 USB & CoreMIDI SysEx Switching** — [`stlipseven/mtp.py`](stlipseven/mtp.py): Uses `ioreg` for USB device detection and `CoreMIDI.framework` / `CoreFoundation.framework` via `ctypes` to query TE SysEx `greet` metadata and switch a TP-7 from USB Audio/MIDI mode to MTP mode. *(Note: macOS system frameworks live in the dyld shared cache, so load them directly with `ctypes.CDLL(...)` without `os.path.exists` checks.)*
- **Single-Session MTP (`libmtp.dylib`)** — [`stlipseven/mtp.py`](stlipseven/mtp.py): Prefers Homebrew's `libmtp.dylib` (`brew install libmtp`) via `ctypes` for uncached folder traversal and partial WAV header/audio reads, with `mtp-files` / `mtp-getfile` CLI fallback.
- **DAW Templates & `--open`** — [`stlipseven/ableton.py`](stlipseven/ableton.py), [`stlipseven/logic.py`](stlipseven/logic.py), [`stlipseven/cli.py`](stlipseven/cli.py): Searches `/Applications/Ableton Live*.app` (`DefaultLiveSet.als`) and `/Applications/Logic Pro*.app` (`05 Multi-Track Stereo Production.logicx`) when installed on macOS (falling back to built-in generators/XML), and launches projects via `/usr/bin/open` when `--open` is passed.

## Recommended Dev Environment (Humans & Agents)

- **CLI & Python Tooling**: `uv` (env/build/publish), `ruff` (linting via `[tool.ruff]` in [`pyproject.toml`](pyproject.toml)), `pytest` (optional test runner alongside `unittest`), and `libmtp` (`brew install libmtp`) for live TP-7 MTP testing.
- **Editor / IDE Plugins**:
  - **VS Code / Cursor / Antigravity IDE**: Install the **Python** and **Ruff** (`charliermarsh.ruff`) extensions and select `.venv/bin/python` (created by `uv sync`) as the interpreter so in-editor diagnostics match `uv run ruff check .`.
  - **Zed**: Select `.venv/bin/python` as the Python toolchain and install the **Ruff** extension (Zed picks up `[tool.ruff]` from [`pyproject.toml`](pyproject.toml) automatically).
- **Hardware & DAW Rig (optional, for end-to-end verification)**:
  - **TP-7**: Connect directly via USB-C (avoid unpowered hubs) and close Teenage Engineering Field Kit or Android File Transfer so nothing else claims the USB MTP interface.
  - **DAWs**: Ableton Live 11/12 and/or Apple Logic Pro in `/Applications/` to verify template discovery (`DefaultLiveSet.als`, `05 Multi-Track Stereo Production.logicx`) and real DAW loading.
- **AI Coding Agents & Harnesses (Pi.dev, Codex, Claude Code, etc.)**:
  - [`AGENTS.md`](AGENTS.md) at the repo root and `.agents/skills/` ([`logicx-binary-editing`](.agents/skills/logicx-binary-editing/SKILL.md), [`tp7-mtp-protocol`](.agents/skills/tp7-mtp-protocol/SKILL.md)) are the single source of truth — avoid duplicating instructions into harness-specific files.
  - **Recommended harness workflow (e.g. Pi.dev)**: Start in the repo root so [`AGENTS.md`](AGENTS.md) is loaded, have the agent read the relevant `.agents/skills/*/SKILL.md` before editing `logic.py` or `mtp.py`, write scratch `.wav`/DAW outputs to `/tmp` (never commit them), and verify every change with `uv run ruff check .` and `python3 -m unittest discover -s tests -v`.
  - **Context & token efficiency**: Scope each agent session to one milestone (use `/compact` or a new session after committing), use `rg -n` (or `ast-grep` / IDE LSP go-to-references for structural Python queries) before reading large modules ([`stlipseven/audio.py`](stlipseven/audio.py), [`stlipseven/mtp.py`](stlipseven/mtp.py)), and run targeted `unittest` cases while iterating before running the full suite.

## Hardware & DAW Smoke-Test Checklist

Unit tests mock USB/CoreMIDI; run this quick live check before tagging a release or after touching [`stlipseven/midi.py`](stlipseven/midi.py), [`stlipseven/mtp.py`](stlipseven/mtp.py), [`stlipseven/ableton.py`](stlipseven/ableton.py), or [`stlipseven/logic.py`](stlipseven/logic.py):

```zsh
stlipseven tp7 status
stlipseven tp7 list -l --sort date --desc
stlipseven tp7 inspect latest --peak
stlipseven convert --from-tp7 --align-grid -o /tmp/tp7_smoke
```
Open the generated `.als` in Ableton Live and `.logicx` in Apple Logic Pro to confirm track names, colors, BPM, key, and Bar 1 Beat 1 alignment.

## Release Checklist (PyPI)

1. Bump `__version__` in `stlipseven/__init__.py` (read dynamically by `pyproject.toml`) and update [`CHANGELOG.md`](CHANGELOG.md).
2. Verify lint and tests:
   ```zsh
   uv run ruff check .
   uv run python -m unittest discover -s tests -v
   ```
3. Tag, build, and publish:
   ```zsh
   git tag -a "v$(python3 -c 'import stlipseven; print(stlipseven.__version__)')" -m "Release v..."
   rm -rf dist/
   uv build
   uv publish
   ```
