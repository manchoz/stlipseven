# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""Optional PyQt6 Teenage Engineering Field desktop UI entry points for StlipSeven."""

from __future__ import annotations

import argparse
import math
import sys
from collections.abc import Sequence
from pathlib import Path

from .. import __version__

_PYQT6_INSTALL_ERROR = (
    'Error: StlipSeven UI requires PyQt6. Install with: uv tool install "stlipseven[ui]" '
    '(or pip install "stlipseven[ui]")'
)


def add_ui_arguments(parser: argparse.ArgumentParser) -> None:
    """Register CLI options shared by `stlipseven ui` and `stlipseven-ui`."""
    parser.add_argument(
        "wav_file",
        nargs="?",
        default=None,
        help="Optional local TP-7 WAV file to open.",
    )
    parser.add_argument(
        "--theme",
        choices=["white", "black"],
        default=None,
        help="Field UI color theme: 'white' (Field White) or 'black' (Field Black) (default: saved config or white).",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        default=None,
        help="Start in Compact Vertical Field Strip mode.",
    )
    parser.add_argument(
        "--from-tp7",
        action="store_true",
        default=None,
        help="Start in TP-7 USB mode.",
    )
    parser.add_argument(
        "--profile",
        choices=["default", "opxy"],
        default=None,
        help="Preset track naming profile ('default' or 'opxy').",
    )
    parser.add_argument(
        "-t",
        "--threshold-db",
        type=float,
        default=None,
        help="Silence detection threshold in dBFS (default: saved config or -70.0).",
    )
    parser.add_argument(
        "-d",
        "--daw",
        choices=["ableton", "logic", "both"],
        default=None,
        help="Target DAW project format to generate: 'ableton', 'logic', or 'both' (default: saved config or both).",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        default=None,
        help="Directory where the DAW project folder(s) will be created (default: saved config or user's home directory).",
    )


def build_ui_parser() -> argparse.ArgumentParser:
    """Build the standalone argument parser for the `stlipseven-ui` entry point."""
    parser = argparse.ArgumentParser(
        prog="stlipseven-ui",
        description=(
            "StlipSeven UI: Teenage Engineering Field desktop archive manager for inspecting "
            "multitrack recordings, repacking .mka/.tp7/.wv/.wav, and extracting roughcut stems."
        ),
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"stlipseven-ui {__version__}",
    )
    add_ui_arguments(parser)
    return parser


def launch_from_namespace(args: argparse.Namespace) -> int:
    """Lazily import the PyQt6 UI application and launch it with parsed CLI arguments."""
    if args.threshold_db is not None and not math.isfinite(args.threshold_db):
        print(
            f"Error: --threshold-db must be finite (got {args.threshold_db}).",
            file=sys.stderr,
        )
        return 2

    try:
        cached_app = sys.modules.get(f"{__name__}.app")
        if cached_app is not None and isinstance(getattr(cached_app, "__file__", None), str):
            import PyQt6  # noqa: F401
        from .app import run_ui_app
    except ImportError:
        print(_PYQT6_INSTALL_ERROR, file=sys.stderr)
        return 2

    try:
        return int(
            run_ui_app(
                wav_path=args.wav_file,
                theme=args.theme,
                compact=args.compact,
                from_tp7=args.from_tp7,
                profile=args.profile,
                threshold_db=args.threshold_db,
                daw=args.daw,
                output_dir=args.output_dir,
            )
        )
    except ImportError as exc:
        missing_name = getattr(exc, "name", None) or ""
        if "PyQt6" in str(exc) or missing_name == "PyQt6" or missing_name.startswith("PyQt6."):
            print(_PYQT6_INSTALL_ERROR, file=sys.stderr)
            return 2
        raise
    except KeyboardInterrupt:
        return 130


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for `stlipseven-ui` and `python3 -m stlipseven.ui`."""
    try:
        parser = build_ui_parser()
        args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
        if args.wav_file == "ui" and not Path(args.wav_file).exists():
            args.wav_file = None
        return launch_from_namespace(args)
    except KeyboardInterrupt:
        return 130


__all__ = [
    "add_ui_arguments",
    "build_ui_parser",
    "launch_from_namespace",
    "main",
]


if __name__ == "__main__":
    raise SystemExit(main())
