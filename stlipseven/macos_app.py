# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""macOS `.app` bundle builder and installer for StlipSeven Field."""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path

from . import __version__

APP_NAME = "StlipSeven"
APP_DISPLAY_NAME = "StlipSeven Field"
APP_BUNDLE_NAME = "StlipSeven.app"
DEFAULT_BUNDLE_ID = "com.stlipseven.field"
TP7_BUNDLE_UTI = "com.stlipseven.tp7-bundle"


def default_applications_dir() -> Path:
    """Return the default user Applications directory (`~/Applications`)."""
    return Path.home() / "Applications"


def resolve_icns_path() -> Path:
    """Locate the bundled `stlipseven.icns` asset."""
    path = Path(__file__).resolve().parent / "ui" / "assets" / "stlipseven.icns"
    if not path.is_file():
        raise FileNotFoundError(f"Bundled app icon not found: {path}")
    return path


def _resolve_libpython_path() -> Path | None:
    """Locate the shared `libpython` / `Python.framework` binary for in-process embedding."""
    ldlib = sysconfig.get_config_var("LDLIBRARY")
    libdir = sysconfig.get_config_var("LIBDIR")
    candidates: list[Path] = []
    if ldlib:
        candidates.append(Path(sys.base_prefix) / ldlib)
        # On macOS framework builds, LDLIBRARY is often "Python.framework/Versions/X.Y/Python"
        # while sys.base_prefix is ".../Python.framework/Versions/X.Y"
        candidates.append(Path(sys.base_prefix) / Path(ldlib).name)
        if libdir:
            candidates.append(Path(libdir) / ldlib)
            candidates.append(Path(libdir) / Path(ldlib).name)
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    return None


def build_info_plist_dict(
    version: str = __version__,
    *,
    bundle_id: str = DEFAULT_BUNDLE_ID,
) -> dict[str, object]:
    """Build the ``Info.plist`` dictionary for ``StlipSeven.app`` (shared by dev & PyInstaller builds)."""
    return {
        "CFBundleDevelopmentRegion": "en",
        "CFBundleDisplayName": APP_DISPLAY_NAME,
        "CFBundleExecutable": APP_NAME,
        "CFBundleIconFile": "stlipseven.icns",
        "CFBundleIdentifier": bundle_id,
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleName": APP_NAME,
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": version,
        "CFBundleSignature": "????",
        "CFBundleVersion": version,
        "LSApplicationCategoryType": "public.app-category.music",
        "LSMinimumSystemVersion": "12.0",
        "NSHighResolutionCapable": True,
        "NSSupportsAutomaticGraphicsSwitching": True,
        "UTExportedTypeDeclarations": [
            {
                "UTTypeIdentifier": TP7_BUNDLE_UTI,
                "UTTypeDescription": "StlipSeven TP-7 Backup Bundle",
                "UTTypeConformsTo": ["com.apple.package", "public.composite-content"],
                "UTTypeIconFile": "stlipseven.icns",
                "UTTypeTagSpecification": {
                    "public.filename-extension": ["tp7"],
                },
            }
        ],
        "CFBundleDocumentTypes": [
            {
                "CFBundleTypeName": "WAV Audio Recording",
                "CFBundleTypeRole": "Viewer",
                "LSHandlerRank": "Alternate",
                "LSItemContentTypes": ["com.microsoft.waveform-audio", "public.wav"],
                "CFBundleTypeExtensions": ["wav", "WAV"],
            },
            {
                "CFBundleTypeName": "StlipSeven TP-7 Backup Bundle",
                "CFBundleTypeRole": "Viewer",
                "LSHandlerRank": "Owner",
                "LSTypeIsPackage": True,
                "LSItemContentTypes": [TP7_BUNDLE_UTI],
                "CFBundleTypeExtensions": ["tp7"],
            },
            {
                "CFBundleTypeName": "WavPack Lossless Archive",
                "CFBundleTypeRole": "Viewer",
                "LSHandlerRank": "Alternate",
                "CFBundleTypeExtensions": ["wv"],
            },
            {
                "CFBundleTypeName": "Matroska Audio Backup",
                "CFBundleTypeRole": "Viewer",
                "LSHandlerRank": "Alternate",
                "CFBundleTypeExtensions": ["mka"],
            },
        ],
    }


def build_info_plist(
    version: str = __version__,
    *,
    bundle_id: str = DEFAULT_BUNDLE_ID,
) -> bytes:
    """Build XML `Info.plist` bytes for `StlipSeven.app`."""
    return plistlib.dumps(
        build_info_plist_dict(version=version, bundle_id=bundle_id),
        fmt=plistlib.FMT_XML,
        sort_keys=True,
    )


_C_LAUNCHER_SOURCE = r"""
#include <dlfcn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#ifndef PYTHON_EXE
#error "PYTHON_EXE must be defined"
#endif

#ifndef LIBPYTHON_PATH
#define LIBPYTHON_PATH ""
#endif

typedef int (*py_bytes_main_fn)(int argc, char **argv);

int main(int argc, char **argv) {
    const char *python_exe = PYTHON_EXE;
    const char *libpython_path = LIBPYTHON_PATH;

    /* Build [python_exe, "-m", "stlipseven.ui", ...original_args] */
    int new_argc = 3 + (argc > 1 ? argc - 1 : 0);
    char **new_argv = (char **)calloc((size_t)(new_argc + 1), sizeof(char *));
    if (!new_argv) {
        return 1;
    }
    new_argv[0] = (char *)python_exe;
    new_argv[1] = (char *)"-m";
    new_argv[2] = (char *)"stlipseven.ui";
    for (int i = 1; i < argc; i++) {
        /* macOS LaunchServices passes -psn_... on first launch; skip it for argparse */
        if (strncmp(argv[i], "-psn_", 5) == 0) {
            continue;
        }
        new_argv[i + 2] = argv[i];
    }

    /* Compact any skipped -psn_ slots */
    int compact_argc = 0;
    for (int i = 0; i < new_argc; i++) {
        if (new_argv[i] != NULL) {
            new_argv[compact_argc++] = new_argv[i];
        }
    }
    new_argv[compact_argc] = NULL;

    /* Prefer in-process libpython so macOS keeps StlipSeven.app as NSBundle.mainBundle */
    if (libpython_path[0] != '\0') {
        void *handle = dlopen(libpython_path, RTLD_NOW | RTLD_GLOBAL);
        if (handle) {
            py_bytes_main_fn py_main = (py_bytes_main_fn)dlsym(handle, "Py_BytesMain");
            if (py_main) {
                int rc = py_main(compact_argc, new_argv);
                free(new_argv);
                return rc;
            }
        }
    }

    /* Fallback: execv the configured Python interpreter */
    execv(python_exe, new_argv);
    perror("execv");
    free(new_argv);
    return 1;
}
"""


def _write_shell_launcher(target_path: Path, python_exe: Path) -> None:
    """Write a POSIX shell fallback launcher when `clang` is unavailable."""
    quoted_py = str(python_exe).replace("'", "'\"'\"'")
    script = (
        "#!/bin/zsh\n"
        f"exec '{quoted_py}' -m stlipseven.ui \"$@\"\n"
    )
    target_path.write_text(script, encoding="utf-8")
    target_path.chmod(0o755)


def _build_launcher(
    target_path: Path,
    python_exe: Path,
    libpython_path: Path | None,
) -> bool:
    """Compile a native Mach-O launcher if `clang` is available; else write a shell script.

    Returns True if a compiled Mach-O binary was produced, False if shell fallback was used.
    """
    clang_bin = shutil.which("clang")
    if not clang_bin:
        _write_shell_launcher(target_path, python_exe)
        return False

    py_macro = str(python_exe).replace("\\", "\\\\").replace('"', '\\"')
    lib_macro = (str(libpython_path) if libpython_path else "").replace("\\", "\\\\").replace('"', '\\"')

    with tempfile.TemporaryDirectory(prefix="stlipseven_launcher_") as tmp_dir:
        c_path = Path(tmp_dir) / "launcher.c"
        c_path.write_text(_C_LAUNCHER_SOURCE, encoding="utf-8")
        proc = subprocess.run(
            [
                clang_bin,
                "-O2",
                "-Wall",
                f'-DPYTHON_EXE="{py_macro}"',
                f'-DLIBPYTHON_PATH="{lib_macro}"',
                str(c_path),
                "-o",
                str(target_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            _write_shell_launcher(target_path, python_exe)
            return False

    target_path.chmod(0o755)
    return True


def install_macos_app(
    dest_dir: str | Path | None = None,
    *,
    python_executable: str | Path | None = None,
    bundle_id: str = DEFAULT_BUNDLE_ID,
    sign: bool = True,
) -> Path:
    """Build and install `StlipSeven.app` into `dest_dir` (default: `~/Applications`)."""
    target_parent = Path(dest_dir).expanduser().resolve() if dest_dir else default_applications_dir().resolve()
    target_parent.mkdir(parents=True, exist_ok=True)
    bundle_path = target_parent / APP_BUNDLE_NAME

    py_exe = Path(python_executable).expanduser() if python_executable else Path(sys.executable)
    libpython = _resolve_libpython_path() if python_executable is None else None
    icns_src = resolve_icns_path()

    # Stage into a temporary bundle in the same parent directory, then swap cleanly.
    staging_dir = Path(tempfile.mkdtemp(prefix=".StlipSeven.app.tmp.", dir=str(target_parent)))
    try:
        contents_dir = staging_dir / "Contents"
        macos_dir = contents_dir / "MacOS"
        resources_dir = contents_dir / "Resources"
        macos_dir.mkdir(parents=True, exist_ok=True)
        resources_dir.mkdir(parents=True, exist_ok=True)

        (contents_dir / "PkgInfo").write_bytes(b"APPL????")
        (contents_dir / "Info.plist").write_bytes(build_info_plist(version=__version__, bundle_id=bundle_id))
        shutil.copy2(icns_src, resources_dir / "stlipseven.icns")
        _build_launcher(macos_dir / APP_NAME, py_exe, libpython)

        if sign and sys.platform == "darwin":
            codesign_bin = shutil.which("codesign")
            if codesign_bin:
                proc = subprocess.run(
                    [codesign_bin, "--force", "--deep", "--sign", "-", str(staging_dir)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode != 0:
                    detail = (proc.stderr or proc.stdout or "").strip()
                    raise OSError(f"codesign failed for {bundle_path}: {detail or f'exit {proc.returncode}'}")

        if bundle_path.exists():
            shutil.rmtree(bundle_path)
        os.replace(staging_dir, bundle_path)
    except Exception:
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
        raise

    return bundle_path


def uninstall_macos_app(dest_dir: str | Path | None = None) -> bool:
    """Remove `StlipSeven.app` from `dest_dir` (default: `~/Applications`). Returns True if removed."""
    target_parent = Path(dest_dir).expanduser().resolve() if dest_dir else default_applications_dir().resolve()
    bundle_path = target_parent / APP_BUNDLE_NAME
    if bundle_path.exists():
        shutil.rmtree(bundle_path)
        return True
    return False


def _dir_is_in_path(directory: Path) -> bool:
    resolved = str(directory.resolve())
    path_env = os.environ.get("PATH", "")
    for entry in path_env.split(os.pathsep):
        if not entry:
            continue
        try:
            if str(Path(entry).expanduser().resolve()) == resolved:
                return True
        except OSError:
            if entry.rstrip(os.sep) == str(directory).rstrip(os.sep):
                return True
    return False


def install_cli_symlink(
    target_dir: str | Path | None = None,
    *,
    cli_path: str | Path | None = None,
) -> tuple[Path, bool]:
    """Install a ``stlipseven`` symlink into ``target_dir`` (or ``/usr/local/bin`` / ``~/.local/bin``).

    Returns ``(symlink_path, dir_is_on_path)``.
    """
    from .runtime import cli_executable_path

    source = Path(cli_path).expanduser().resolve() if cli_path else cli_executable_path()
    if source is None or not source.exists():
        raise FileNotFoundError("Could not locate the `stlipseven` CLI executable to link.")

    candidates: list[Path]
    if target_dir is not None:
        candidates = [Path(target_dir).expanduser().resolve()]
    else:
        candidates = [Path("/usr/local/bin"), Path.home() / ".local" / "bin"]

    last_error: OSError | None = None
    for directory in candidates:
        try:
            directory.mkdir(parents=True, exist_ok=True)
            link_path = directory / "stlipseven"
            if link_path.is_symlink() or link_path.exists():
                if link_path.is_dir() and not link_path.is_symlink():
                    raise IsADirectoryError(f"Refusing to overwrite directory: {link_path}")
                link_path.unlink()
            link_path.symlink_to(source)
            return (link_path, _dir_is_in_path(directory))
        except OSError as exc:
            last_error = exc
            if target_dir is not None:
                raise
            continue

    raise OSError(f"Could not install `stlipseven` symlink: {last_error}")


def uninstall_cli_symlink(
    target_dir: str | Path | None = None,
    *,
    cli_path: str | Path | None = None,
) -> bool:
    """Remove a ``stlipseven`` symlink if it points to the current CLI executable."""
    from .runtime import cli_executable_path

    source = Path(cli_path).expanduser().resolve() if cli_path else cli_executable_path()
    dirs = (
        [Path(target_dir).expanduser().resolve()]
        if target_dir is not None
        else [Path("/usr/local/bin"), Path.home() / ".local" / "bin"]
    )
    removed = False
    for directory in dirs:
        link_path = directory / "stlipseven"
        if not link_path.is_symlink():
            continue
        try:
            points_to = link_path.resolve()
        except OSError:
            points_to = None
        if source is None or points_to == source:
            link_path.unlink()
            removed = True
    return removed
