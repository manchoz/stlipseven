"""Allow running StlipSeven via `python3 -m stlipseven`."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
