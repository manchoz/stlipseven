# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""Unified GUI/CLI entry point for the frozen StlipSeven native app bundle."""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence
from pathlib import Path


def _strip_psn_args(args: Sequence[str]) -> list[str]:
    """Strip macOS LaunchServices ``-psn_*`` arguments passed on Finder launch."""
    return [arg for arg in args if not arg.startswith("-psn_")]


def should_dispatch_cli(argv0: str) -> bool:
    """Return True if ``argv[0]`` invokes the ``stlipseven`` CLI rather than the GUI app.

    Matches case-sensitively so ``StlipSeven`` (GUI bundle executable) is distinguished
    from ``stlipseven`` / ``stlipseven-cli`` on case-insensitive filesystems (APFS/NTFS).
    """
    name = Path(argv0 or "").name
    return name in ("stlipseven", "stlipseven-cli", "stlipseven-cli.exe")


def main(argv: Sequence[str] | None = None, *, prog: str | None = None) -> int:
    """Dispatch to CoreMIDI helper, ``stlipseven.cli``, or ``stlipseven.ui``."""
    raw_argv0 = prog if prog is not None else (sys.argv[0] if sys.argv else "")
    raw_args = list(sys.argv[1:] if argv is None else argv)
    clean_args = _strip_psn_args(raw_args)
    env_cli_mode = os.environ.pop("STLIPSEVEN_CLI_MODE", None) == "1"

    if (
        os.environ.get("_STLIPSEVEN_COREMIDI_SUBPROC") == "1"
        and len(clean_args) >= 2
        and clean_args[0] == "-c"
    ):
        prev_argv = sys.argv[:]
        try:
            sys.argv = ["-c", *clean_args[2:]]
            exec(clean_args[1], {"__name__": "__main__"})
        finally:
            sys.argv = prev_argv
        return 0

    if env_cli_mode or should_dispatch_cli(raw_argv0):
        from stlipseven.cli import main as cli_main

        return int(cli_main(clean_args))

    from stlipseven.ui import main as ui_main

    return int(ui_main(clean_args))


if __name__ == "__main__":
    raise SystemExit(main())
