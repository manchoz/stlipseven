# Contributing & Development Guide

Guide for setting up, testing, linting, and releasing **StlipSeven**.

For user documentation, see [`README.md`](README.md). For architecture details and low-level `.als`, `.logicx`, and TP-7 SysEx/MTP binary invariants, see [`AGENTS.md`](AGENTS.md).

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

## Setup

```zsh
git clone <repo-url> && cd StlipSeven

# Create .venv/ and install dev dependencies (pytest, ruff)
uv sync

# Optional: install `stlipseven` globally in editable mode
uv tool install -e .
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

### Shell Completions (zsh)

```zsh
mkdir -p ~/.zsh/completions
stlipseven completions zsh > ~/.zsh/completions/_stlipseven
```
Ensure `fpath=(~/.zsh/completions $fpath)` appears before `autoload -Uz compinit && compinit` in `~/.zshrc`, then run `exec zsh`.

## Project Rules

1. **Zero external runtime dependencies**: `dependencies = []` in `pyproject.toml`. All runtime features must use only the Python standard library (plus optional macOS system frameworks/`libmtp` via `ctypes`).
2. **Never commit generated audio or DAW projects**: Keep `.wav`, `.als`, `.logicx/`, `* Project/`, and `* Logic Project/` untracked (enforced by `.gitignore`).
3. **Verify before committing**: Both `uv run ruff check .` and `uv run python -m unittest discover -s tests -v` must pass.

## Release Checklist (PyPI)

1. Bump `__version__` in `stlipseven/__init__.py` (read dynamically by `pyproject.toml`).
2. Verify lint and tests:
   ```zsh
   uv run ruff check .
   uv run python -m unittest discover -s tests -v
   ```
3. Build and publish:
   ```zsh
   rm -rf dist/
   uv build
   uv publish
   ```
