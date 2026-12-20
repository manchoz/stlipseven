# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""OS-agnostic frozen runtime discovery, power assertions, and desktop notifications."""

from __future__ import annotations

import contextlib
import ctypes
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path


def is_frozen() -> bool:
    """Return True when running inside a PyInstaller / frozen bundle."""
    return bool(getattr(sys, "frozen", False))


def bundle_root() -> Path | None:
    """Return the root directory containing bundled assets, binaries, and libraries.

    - macOS `.app`: ``StlipSeven.app/Contents``
    - Windows / Linux `--onedir`: directory containing the frozen executable (or ``sys._MEIPASS``)
    """
    if not is_frozen():
        return None
    exe = Path(sys.executable).resolve()
    if sys.platform == "darwin" and exe.parent.name == "MacOS" and exe.parent.parent.name == "Contents":
        return exe.parent.parent
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(str(meipass)).resolve()
    return exe.parent


def app_bundle_path() -> Path | None:
    """Return the enclosing ``.app`` bundle path on macOS when running frozen."""
    if sys.platform != "darwin" or not is_frozen():
        return None
    root = bundle_root()
    if root is not None and root.name == "Contents" and root.parent.suffix == ".app":
        return root.parent
    return None


def bundled_bin_dir() -> Path | None:
    """Return the directory holding bundled CLI binaries (``mkvmerge``, ``wavpack``, etc.)."""
    root = bundle_root()
    if root is None:
        return None
    if sys.platform == "darwin" and root.name == "Contents":
        candidate = root / "Resources" / "bin"
    else:
        candidate = root / "bin"
    return candidate if candidate.is_dir() else None


def bundled_lib_dir() -> Path | None:
    """Return the directory holding bundled shared libraries (``libmtp.dylib``, etc.)."""
    root = bundle_root()
    if root is None:
        return None
    if sys.platform == "darwin" and root.name == "Contents":
        candidate = root / "Frameworks"
    else:
        candidate = root / "lib"
    return candidate if candidate.is_dir() else None


def find_bundled_binary(name: str) -> str | None:
    """Locate an executable inside the frozen bundle's ``bin`` directory, if present."""
    bin_dir = bundled_bin_dir()
    if bin_dir is None:
        return None
    candidates = [name]
    if os.name == "nt" and not name.lower().endswith(".exe"):
        candidates.insert(0, f"{name}.exe")
    for cand in candidates:
        path = bin_dir / cand
        if path.is_file() and (os.name == "nt" or os.access(path, os.X_OK)):
            return str(path)
    return None


def find_bundled_library(names: Sequence[str]) -> str | None:
    """Locate a shared library inside the frozen bundle's library directory, if present."""
    lib_dir = bundled_lib_dir()
    if lib_dir is None:
        return None
    for name in names:
        path = lib_dir / name
        if path.is_file():
            return str(path)
    return None


def cli_executable_path() -> Path | None:
    """Locate the ``stlipseven`` CLI executable for the current installation."""
    if is_frozen():
        exe = Path(sys.executable).resolve()
        names = (
            ("stlipseven-cli.exe", "stlipseven-cli", "stlipseven.exe", "stlipseven")
            if os.name == "nt"
            else ("stlipseven-cli", "stlipseven")
        )
        for name in names:
            cand = exe.parent / name
            if cand.exists() and (os.name == "nt" or os.access(cand, os.X_OK)):
                return cand
        return None
    found = shutil.which("stlipseven")
    return Path(found).resolve() if found else None


# ---------------------------------------------------------------------------
# macOS Power Assertion (Prevent Idle Sleep / App Nap during transfers)
# ---------------------------------------------------------------------------

_IOPM_ASSERTION_TYPE_NO_IDLE_SLEEP = "PreventUserIdleSystemSleep"
_IOPM_ASSERTION_LEVEL_ON = 255
_CF_STRING_ENCODING_UTF8 = 0x08000100


def _create_macos_idle_sleep_assertion(reason: str) -> tuple[ctypes.CDLL, ctypes.CDLL, int] | None:
    if sys.platform != "darwin":
        return None
    try:
        iokit = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")

        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        cf.CFRelease.restype = None

        iokit.IOPMAssertionCreateWithName.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        iokit.IOPMAssertionCreateWithName.restype = ctypes.c_int
        iokit.IOPMAssertionRelease.argtypes = [ctypes.c_uint32]
        iokit.IOPMAssertionRelease.restype = ctypes.c_int

        cf_type = cf.CFStringCreateWithCString(
            None,
            _IOPM_ASSERTION_TYPE_NO_IDLE_SLEEP.encode("utf-8"),
            _CF_STRING_ENCODING_UTF8,
        )
        cf_name = cf.CFStringCreateWithCString(
            None,
            reason.encode("utf-8"),
            _CF_STRING_ENCODING_UTF8,
        )
        if not cf_type or not cf_name:
            if cf_type:
                cf.CFRelease(cf_type)
            if cf_name:
                cf.CFRelease(cf_name)
            return None

        assertion_id = ctypes.c_uint32(0)
        rc = iokit.IOPMAssertionCreateWithName(
            cf_type,
            _IOPM_ASSERTION_LEVEL_ON,
            cf_name,
            ctypes.byref(assertion_id),
        )
        cf.CFRelease(cf_type)
        cf.CFRelease(cf_name)
        if rc != 0 or assertion_id.value == 0:
            return None
        return (iokit, cf, int(assertion_id.value))
    except Exception:
        return None


@contextlib.contextmanager
def prevent_idle_sleep(reason: str = "StlipSeven operation in progress") -> Iterator[bool]:
    """Prevent macOS idle sleep during long-running USB transfers or batch repacks.

    Yields True when a power assertion was acquired, False on unsupported platforms
    or if assertion creation failed.
    """
    handle = _create_macos_idle_sleep_assertion(reason)
    if handle is None:
        yield False
        return
    iokit, _cf, assertion_id = handle
    try:
        yield True
    finally:
        try:
            iokit.IOPMAssertionRelease(ctypes.c_uint32(assertion_id))
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Lightweight Native Desktop Notification
# ---------------------------------------------------------------------------


def _escape_applescript_string(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\r", " ").replace("\n", " ")


def notify_desktop(title: str, message: str) -> bool:
    """Post a native desktop notification on macOS using ``osascript``.

    Returns True if dispatched cleanly, False otherwise. Never raises.
    """
    if sys.platform != "darwin":
        return False
    osascript = shutil.which("osascript") or "/usr/bin/osascript"
    if not os.path.isfile(osascript):
        return False
    safe_title = _escape_applescript_string(title)
    safe_msg = _escape_applescript_string(message)
    script = f'display notification "{safe_msg}" with title "{safe_title}"'
    try:
        proc = subprocess.run(
            [osascript, "-e", script],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return proc.returncode == 0
    except Exception:
        return False
