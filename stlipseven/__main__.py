# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""Allow running StlipSeven via `python3 -m stlipseven`."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
