#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""Build, bundle native tools, sign, smoke-test, and package StlipSeven.app as a macOS DMG."""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from stlipseven import __version__  # noqa: E402
from stlipseven.macos_app import APP_BUNDLE_NAME, APP_NAME  # noqa: E402

SPEC_PATH = REPO_ROOT / "packaging" / "stlipseven.spec"
ENTITLEMENTS_PATH = REPO_ROOT / "packaging" / "entitlements.plist"
ICNS_PATH = REPO_ROOT / "stlipseven" / "ui" / "assets" / "stlipseven.icns"

NATIVE_BINARIES = ("mkvmerge", "mkvextract", "wavpack", "wvunpack", "flac")
NATIVE_DYLIB_CANDIDATES = (
    "/opt/homebrew/lib/libmtp.dylib",
    "/usr/local/lib/libmtp.dylib",
    "/opt/local/lib/libmtp.dylib",
)
EXTERNAL_LIB_PREFIXES = ("/opt/homebrew/", "/usr/local/", "/opt/local/")


def _run(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    check: bool = True,
    capture: bool = False,
) -> subprocess.CompletedProcess[str]:
    print(f"  $ {' '.join(cmd)}")
    return subprocess.run(
        cmd,
        env=env,
        check=check,
        capture_output=capture,
        text=True,
    )


def _find_tool(name: str) -> Path:
    found = shutil.which(name)
    if found:
        return Path(found).resolve()
    for prefix in ("/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin"):
        cand = Path(prefix) / name
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand.resolve()
    raise FileNotFoundError(
        f"Required native tool `{name}` not found. Install via:\n"
        "  brew install libmtp mkvtoolnix wavpack flac"
    )


def _find_libmtp() -> Path:
    for raw in NATIVE_DYLIB_CANDIDATES:
        cand = Path(raw)
        if cand.is_file():
            return cand.resolve()
    raise FileNotFoundError(
        "Required `libmtp.dylib` not found. Install via:\n  brew install libmtp"
    )


def _parse_otool_deps(macho_path: Path) -> list[str]:
    """Return non-self dependent install names reported by `otool -L`."""
    proc = subprocess.run(
        ["otool", "-L", str(macho_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    deps: list[str] = []
    lines = proc.stdout.splitlines()
    for idx, line in enumerate(lines[1:]):
        stripped = line.strip()
        if not stripped:
            continue
        dep = stripped.split(" (compatibility version", 1)[0].strip()
        if not dep:
            continue
        # First entry on a dylib (including extensionless framework binaries) is its own LC_ID_DYLIB; skip it.
        if idx == 0 and (macho_path.suffix == ".dylib" or Path(dep).name == macho_path.name):
            continue
        deps.append(dep)
    return deps


def _parse_otool_rpaths(macho_path: Path) -> list[str]:
    """Return `LC_RPATH` paths reported by `otool -l` in order (deduplicated)."""
    proc = subprocess.run(
        ["otool", "-l", str(macho_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    rpaths: list[str] = []
    seen: set[str] = set()
    expect_path = False
    for line in proc.stdout.splitlines():
        stripped = line.strip()
        if stripped == "cmd LC_RPATH":
            expect_path = True
        elif expect_path and stripped.startswith("path "):
            rpath = stripped[len("path ") :].split(" (offset ", 1)[0].strip()
            if rpath and rpath not in seen:
                seen.add(rpath)
                rpaths.append(rpath)
            expect_path = False
    return rpaths


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _resolve_rpath_dep(dep: str, source_macho: Path) -> Path | None:
    if dep.startswith("@rpath/"):
        leaf = dep[len("@rpath/") :]
        for base in (source_macho.parent, Path("/opt/homebrew/lib"), Path("/usr/local/lib"), Path("/opt/local/lib")):
            cand = base / leaf
            if cand.is_file():
                return cand.resolve()
    if dep.startswith("@loader_path/"):
        leaf = dep[len("@loader_path/") :]
        cand = source_macho.parent / leaf
        if cand.is_file():
            return cand.resolve()
    return None


def _make_writable(path: Path) -> None:
    mode = path.stat().st_mode
    if not (mode & stat.S_IWUSR):
        path.chmod(mode | stat.S_IWUSR)


def bundle_and_relocate_native_tools(app_path: Path) -> None:
    """Copy native CLI binaries + libmtp into `StlipSeven.app` and relocate all dylibs."""
    contents = app_path / "Contents"
    bin_dir = contents / "Resources" / "bin"
    fw_dir = contents / "Frameworks"
    macos_dir = contents / "MacOS"
    bin_dir.mkdir(parents=True, exist_ok=True)
    fw_dir.mkdir(parents=True, exist_ok=True)

    # 1. Create distinct CLI shim (avoids case-insensitive APFS collision with `StlipSeven`)
    cli_shim = macos_dir / "stlipseven-cli"
    cli_shim.write_text(
        "#!/bin/sh\n"
        'SCRIPT="$0"\n'
        'while [ -L "$SCRIPT" ]; do\n'
        '  DIR="$(cd -P "$(dirname "$SCRIPT")" && pwd)"\n'
        '  TARGET="$(readlink "$SCRIPT")"\n'
        '  case "$TARGET" in\n'
        '    /*) SCRIPT="$TARGET" ;;\n'
        '    *) SCRIPT="$DIR/$TARGET" ;;\n'
        "  esac\n"
        "done\n"
        'MACOS_DIR="$(cd -P "$(dirname "$SCRIPT")" && pwd)"\n'
        f'STLIPSEVEN_CLI_MODE=1 exec "$MACOS_DIR/{APP_NAME}" "$@"\n',
        encoding="utf-8",
    )
    cli_shim.chmod(0o755)
    print(f"Created CLI shim: {cli_shim}")

    # Snapshot pre-existing PyInstaller/PyQt6 entries so we never mutate them in place.
    preexisting_fw: dict[str, Path] = {p.name: p for p in fw_dir.iterdir()}

    # Track copied Mach-O files and canonical flat names inside Contents/Frameworks.
    copied_bins: list[tuple[Path, Path]] = []
    copied_dylibs: dict[str, tuple[Path, Path]] = {}  # canonical_name -> (dest, orig_src)
    canonical_by_src: dict[Path, str] = {}  # resolved_src -> canonical_name

    # 2. Copy CLI binaries
    for tool_name in NATIVE_BINARIES:
        src = _find_tool(tool_name)
        dest = bin_dir / tool_name
        shutil.copy2(src, dest)
        _make_writable(dest)
        dest.chmod(dest.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        copied_bins.append((dest, src))
        print(f"Bundled binary: {tool_name} ({src})")

    # 3. Copy libmtp.dylib (and create libmtp.dylib / libmtp.9.dylib symlink pair)
    libmtp_src = _find_libmtp()
    libmtp_dest = fw_dir / libmtp_src.name
    shutil.copy2(libmtp_src, libmtp_dest)
    _make_writable(libmtp_dest)
    copied_dylibs[libmtp_dest.name] = (libmtp_dest, libmtp_src)
    canonical_by_src[libmtp_src] = libmtp_dest.name
    canonical_libmtp = fw_dir / "libmtp.dylib"
    if canonical_libmtp.name != libmtp_dest.name:
        if canonical_libmtp.is_symlink() or canonical_libmtp.exists():
            canonical_libmtp.unlink()
        canonical_libmtp.symlink_to(libmtp_dest.name)
    print(f"Bundled dylib: {libmtp_dest.name} ({libmtp_src})")

    # 4. Recursively discover and copy unique non-system dylib dependencies
    queue: list[tuple[Path, Path]] = list(copied_bins) + list(copied_dylibs.values())
    rewrites: list[tuple[Path, str, str]] = []  # (target_macho, old_dep, new_dep)

    while queue:
        dest_macho, orig_src = queue.pop(0)
        is_bin = dest_macho.parent == bin_dir
        rel_prefix = "@executable_path/../../Frameworks" if is_bin else "@loader_path"
        for dep in _parse_otool_deps(orig_src):
            if dep.startswith("/usr/lib/") or dep.startswith("/System/Library/"):
                continue
            resolved_src: Path | None = None
            if dep.startswith(EXTERNAL_LIB_PREFIXES):
                cand = Path(dep)
                if cand.is_file():
                    resolved_src = cand.resolve()
            elif dep.startswith(("@rpath/", "@loader_path/")):
                resolved_src = _resolve_rpath_dep(dep, orig_src)

            if resolved_src is None:
                continue

            canonical_name = canonical_by_src.get(resolved_src)
            if canonical_name is None:
                base_name = (
                    resolved_src.name
                    if resolved_src.suffix == ".dylib"
                    else f"libbrew_{resolved_src.name}.dylib"
                )
                preexisting = preexisting_fw.get(base_name)
                if preexisting is not None:
                    if (
                        preexisting.is_file()
                        and not preexisting.is_symlink()
                        and _sha256_file(preexisting) == _sha256_file(resolved_src)
                    ):
                        canonical_by_src[resolved_src] = base_name
                        rewrites.append((dest_macho, dep, f"{rel_prefix}/{base_name}"))
                        continue
                    canonical_name = f"libbrew_{base_name}"
                else:
                    canonical_name = base_name

                lib_dest = fw_dir / canonical_name
                shutil.copy2(resolved_src, lib_dest)
                _make_writable(lib_dest)
                canonical_by_src[resolved_src] = canonical_name
                copied_dylibs[canonical_name] = (lib_dest, resolved_src)
                queue.append((lib_dest, resolved_src))
                print(f"  + dep dylib: {canonical_name}")

            rewrites.append((dest_macho, dep, f"{rel_prefix}/{canonical_name}"))

    # 5. Rewrite LC_ID_DYLIB on copied dylibs
    for lib_name, (lib_dest, _orig_src) in copied_dylibs.items():
        _run(["install_name_tool", "-id", f"@loader_path/{lib_name}", str(lib_dest)])

    # 6. Rewrite dependent install names
    seen_rewrites: set[tuple[Path, str, str]] = set()
    for target_macho, old_dep, new_dep in rewrites:
        key = (target_macho, old_dep, new_dep)
        if key in seen_rewrites:
            continue
        seen_rewrites.add(key)
        _run(["install_name_tool", "-change", old_dep, new_dep, str(target_macho)])

    # 7. Strip external LC_RPATH entries from copied binaries and dylibs
    check_targets = [p for p, _ in copied_bins] + [p for p, _ in copied_dylibs.values()]
    for target in check_targets:
        for rpath in _parse_otool_rpaths(target):
            if rpath.startswith(EXTERNAL_LIB_PREFIXES):
                _run(["install_name_tool", "-delete_rpath", rpath, str(target)])

    # 8. Verify zero Homebrew / /usr/local / /opt/local references remain in deps or LC_RPATH
    leaks: list[str] = []
    for target in check_targets:
        for dep in _parse_otool_deps(target):
            if dep.startswith(EXTERNAL_LIB_PREFIXES):
                leaks.append(f"{target.name} -> {dep}")
        for rpath in _parse_otool_rpaths(target):
            if rpath.startswith(EXTERNAL_LIB_PREFIXES):
                leaks.append(f"{target.name} LC_RPATH -> {rpath}")
    if leaks:
        raise RuntimeError(
            "Unrelocated external dylib or LC_RPATH references remain:\n  " + "\n  ".join(leaks)
        )
    print(f"Relocation verified: 0 external dylib/LC_RPATH leaks across {len(check_targets)} Mach-O files.")


def write_third_party_licenses(app_path: Path) -> None:
    """Write bundled third-party license summary into `Contents/Resources/licenses/`."""
    lic_dir = app_path / "Contents" / "Resources" / "licenses"
    lic_dir.mkdir(parents=True, exist_ok=True)
    text = (
        "StlipSeven Field — Third-Party Software Notices\n"
        "================================================\n\n"
        "StlipSeven is licensed under the GNU General Public License v3.0 or later (GPL-3.0-or-later).\n"
        "The full GPL-3.0 text is distributed with the source repository at:\n"
        "  https://github.com/manchoz/stlipseven\n\n"
        "This bundle includes the following third-party components:\n"
        "- Python (PSF License v2): https://www.python.org/\n"
        "- PyQt6 / Qt 6 (GPL-3.0 / LGPL-3.0): https://www.riverbankcomputing.com/software/pyqt/\n"
        "- MKVToolNix (mkvmerge, mkvextract) (GPL-2.0): https://mkvtoolnix.download/\n"
        "- libmtp (LGPL-2.1) & libusb (LGPL-2.1): https://libmtp.sourceforge.net/\n"
        "- WavPack (wavpack, wvunpack) (BSD-3-Clause): https://www.wavpack.com/\n"
        "- FLAC (flac) (BSD-3-Clause / Xiph.org): https://xiph.org/flac/\n"
    )
    (lic_dir / "THIRD_PARTY_LICENSES.txt").write_text(text, encoding="utf-8")
    root_license = REPO_ROOT / "LICENSE"
    if root_license.is_file():
        shutil.copy2(root_license, lic_dir / "StlipSeven-LICENSE.txt")


def _sign_path(path: Path, identity: str, *, hardened: bool, entitlements: Path | None) -> None:
    cmd = ["codesign", "--force", "--sign", identity]
    if hardened:
        cmd.extend(["--options", "runtime", "--timestamp"])
        if entitlements is not None and entitlements.is_file():
            cmd.extend(["--entitlements", str(entitlements)])
    cmd.append(str(path))
    _run(cmd)


def sign_macos_app(app_path: Path) -> bool:
    """Sign bundled binaries, dylibs, frameworks, and `.app` bundle bottom-up.

    Uses Developer ID when `APPLE_SIGNING_IDENTITY` is set; otherwise ad-hoc (`-`).
    Returns True if Developer ID hardened signing was used.
    """
    identity = os.environ.get("APPLE_SIGNING_IDENTITY", "").strip()
    hardened = bool(identity)
    sign_id = identity or "-"
    entitlements = ENTITLEMENTS_PATH if hardened else None

    print(f"Signing {app_path.name} with identity: {'Developer ID' if hardened else 'ad-hoc (-)'}")
    contents = app_path / "Contents"
    fw_dir = contents / "Frameworks"
    bin_dir = contents / "Resources" / "bin"

    # 1. Bundled CLI binaries
    if bin_dir.is_dir():
        for entry in sorted(bin_dir.iterdir()):
            if entry.is_file() and not entry.is_symlink():
                _sign_path(entry, sign_id, hardened=hardened, entitlements=entitlements)

    # 2. All standalone .dylib and .so files inside Frameworks (deepest first)
    if fw_dir.is_dir():
        libs = sorted(
            (p for p in fw_dir.rglob("*") if p.is_file() and not p.is_symlink() and p.suffix in (".dylib", ".so")),
            key=lambda p: len(p.parts),
            reverse=True,
        )
        for lib in libs:
            _sign_path(lib, sign_id, hardened=hardened, entitlements=entitlements)

        # 3. Embedded .framework bundles (deepest first)
        frameworks = sorted(
            (p for p in fw_dir.rglob("*.framework") if p.is_dir()),
            key=lambda p: len(p.parts),
            reverse=True,
        )
        for fw in frameworks:
            _sign_path(fw, sign_id, hardened=hardened, entitlements=entitlements)

    # 4. Main executable, CLI shim & outer bundle
    cli_shim = contents / "MacOS" / "stlipseven-cli"
    if cli_shim.is_file():
        _sign_path(cli_shim, sign_id, hardened=hardened, entitlements=None)
    _sign_path(contents / "MacOS" / APP_NAME, sign_id, hardened=hardened, entitlements=entitlements)
    _sign_path(app_path, sign_id, hardened=hardened, entitlements=entitlements)
    _run(["codesign", "--verify", "--deep", "--strict", str(app_path)])
    return hardened


def maybe_notarize_dmg(dmg_path: Path) -> bool:
    """Submit and staple DMG via `notarytool` when Apple credentials are configured."""
    key_id = os.environ.get("APPLE_NOTARY_KEY_ID", "").strip()
    issuer_id = os.environ.get("APPLE_NOTARY_ISSUER_ID", "").strip()
    key_path = os.environ.get("APPLE_NOTARY_KEY_PATH", "").strip()
    if not (key_id and issuer_id and key_path):
        print("Skipping notarization (APPLE_NOTARY_* secrets not set).")
        return False
    _run(
        [
            "xcrun",
            "notarytool",
            "submit",
            str(dmg_path),
            "--key",
            key_path,
            "--key-id",
            key_id,
            "--issuer",
            issuer_id,
            "--wait",
        ]
    )
    _run(["xcrun", "stapler", "staple", str(dmg_path)])
    return True


def run_smoke_tests(app_path: Path) -> None:
    """Verify frozen CLI, bundled codecs (`.mka`, `.wv`, `.tp7/`), and headless GUI with stripped PATH."""
    cli_bin = app_path / "Contents" / "MacOS" / "stlipseven-cli"
    gui_bin = app_path / "Contents" / "MacOS" / APP_NAME
    clean_env = {
        "HOME": os.environ.get("HOME", str(Path.home())),
        "PATH": "/usr/bin:/bin",
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
        "STLIPSEVEN_NO_CONFIG": "1",
    }

    print("Running frozen smoke tests with PATH=/usr/bin:/bin (Homebrew hidden)...")
    ver_proc = _run([str(cli_bin), "--version"], env=clean_env, capture=True)
    if __version__ not in ver_proc.stdout:
        raise RuntimeError(f"Expected version {__version__} in CLI output, got: {ver_proc.stdout!r}")

    with tempfile.TemporaryDirectory(prefix="stlipseven_smoke_") as tmp_dir:
        tmp = Path(tmp_dir)
        wav = tmp / "smoke.wav"
        _run([str(cli_bin), "demo-wav", str(wav), "--duration", "1.0"], env=clean_env, capture=True)

        # Test MKA round-trip (proves bundled mkvmerge + mkvextract + flac/afconvert work)
        mka_dir = tmp / "mka_out"
        _run([str(cli_bin), "backup", str(wav), "--format", "mka", "--output-dir", str(mka_dir)], env=clean_env)
        mka_files = list(mka_dir.glob("*.mka"))
        if not mka_files:
            raise RuntimeError("Smoke test failed: no .mka archive produced (bundled mkvmerge missing?)")
        mka_restored = tmp / "mka_restored.wav"
        _run([str(cli_bin), "restore", str(mka_files[0]), "-o", str(mka_restored)], env=clean_env)
        if not mka_restored.is_file() or mka_restored.stat().st_size != wav.stat().st_size:
            raise RuntimeError("Smoke test failed: .mka restore did not match original WAV size")

        # Test WavPack round-trip (proves bundled wavpack + wvunpack work)
        wv_dir = tmp / "wv_out"
        _run([str(cli_bin), "backup", str(wav), "--format", "wv", "--output-dir", str(wv_dir)], env=clean_env)
        wv_files = list(wv_dir.glob("*.wv"))
        if not wv_files:
            raise RuntimeError("Smoke test failed: no .wv archive produced (bundled wavpack missing?)")
        wv_restored = tmp / "wv_restored.wav"
        _run([str(cli_bin), "restore", str(wv_files[0]), "-o", str(wv_restored)], env=clean_env)
        if not wv_restored.is_file() or wv_restored.stat().st_size != wav.stat().st_size:
            raise RuntimeError("Smoke test failed: .wv restore did not match original WAV size")

    # Verify frozen CoreMIDI subprocess dispatch (`_STLIPSEVEN_COREMIDI_SUBPROC=1 -c ...`)
    midi_env = dict(clean_env)
    midi_env["_STLIPSEVEN_COREMIDI_SUBPROC"] = "1"
    midi_proc = _run(
        [
            str(gui_bin),
            "-c",
            'import json, stlipseven.midi as m; print(json.dumps({"ok": isinstance(m._has_tp7_midi_endpoint_in_process(), bool)}))',
            "/tmp",
        ],
        env=midi_env,
        capture=True,
    )
    if '"ok": true' not in midi_proc.stdout:
        raise RuntimeError(f"Frozen CoreMIDI subprocess check failed: {midi_proc.stdout!r}")

    # Verify headless GUI launches cleanly under offscreen Qt platform plugin
    gui_env = dict(clean_env)
    gui_env["QT_QPA_PLATFORM"] = "offscreen"
    proc = subprocess.Popen([str(gui_bin)], env=gui_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        rc = proc.wait(timeout=3.0)
        if rc != 0:
            err = (proc.stderr.read() if proc.stderr else b"").decode("utf-8", errors="replace")
            raise RuntimeError(f"Frozen GUI exited prematurely with code {rc}: {err}")
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2.0)

    print("All frozen smoke tests passed!")


def write_dmg_sha256(dmg_path: Path) -> Path:
    """Compute and write `<dmg_path>.sha256` after optional notarization/stapling."""
    sha256 = _sha256_file(dmg_path)
    sha_file = dmg_path.with_suffix(dmg_path.suffix + ".sha256")
    sha_file.write_text(f"{sha256}  {dmg_path.name}\n", encoding="utf-8")
    print(f"SHA-256: {sha256}")
    return sha_file


def create_dmg(app_path: Path, dmg_path: Path) -> Path:
    """Create a compressed macOS `.dmg` with `/Applications` drag-install symlink."""
    dmg_path.parent.mkdir(parents=True, exist_ok=True)
    if dmg_path.exists():
        dmg_path.unlink()

    vol_name = f"StlipSeven {__version__}"
    with tempfile.TemporaryDirectory(prefix="stlipseven_dmg_") as stage_dir:
        stage = Path(stage_dir)
        shutil.copytree(app_path, stage / APP_BUNDLE_NAME, symlinks=True)
        (stage / "Applications").symlink_to("/Applications")
        if ICNS_PATH.is_file():
            shutil.copy2(ICNS_PATH, stage / ".VolumeIcon.icns")

        _run(
            [
                "hdiutil",
                "create",
                "-volname",
                vol_name,
                "-srcfolder",
                str(stage),
                "-ov",
                "-format",
                "UDZO",
                "-imagekey",
                "zlib-level=9",
                str(dmg_path),
            ]
        )

    print(f"Created DMG: {dmg_path} ({dmg_path.stat().st_size / (1024 * 1024):.1f} MB)")
    return dmg_path


def _normalize_arch(raw_arch: str | None = None) -> str:
    machine = (raw_arch or platform.machine()).lower()
    if machine in ("arm64", "aarch64"):
        return "arm64"
    return "x86_64"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build StlipSeven.app and macOS DMG installer.")
    parser.add_argument("--skip-dmg", action="store_true", help="Skip creating the .dmg installer.")
    parser.add_argument("--skip-smoke-tests", action="store_true", help="Skip stripped-PATH smoke tests.")
    parser.add_argument("--skip-sign", action="store_true", help="Skip codesign step.")
    parser.add_argument("--arch", default=None, help="Override arch label in DMG filename (arm64/x86_64).")
    parser.add_argument("--dist-dir", type=Path, default=REPO_ROOT / "dist", help="Output directory (default: dist/).")
    parser.add_argument("--work-dir", type=Path, default=REPO_ROOT / "build", help="PyInstaller work dir.")
    args = parser.parse_args(argv)

    if sys.platform != "darwin":
        print("Error: packaging/build_macos.py must be run on macOS.", file=sys.stderr)
        return 1

    dist_dir = args.dist_dir.resolve()
    work_dir = args.work_dir.resolve()
    dist_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    print(f"=== Building StlipSeven v{__version__} ({_normalize_arch(args.arch)}) ===")
    _run(
        [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--clean",
            "--distpath",
            str(dist_dir),
            "--workpath",
            str(work_dir),
            str(SPEC_PATH),
        ]
    )

    app_path = dist_dir / APP_BUNDLE_NAME
    if not app_path.is_dir():
        raise RuntimeError(f"PyInstaller did not produce {app_path}")

    bundle_and_relocate_native_tools(app_path)
    write_third_party_licenses(app_path)

    if not args.skip_sign:
        sign_macos_app(app_path)

    if not args.skip_smoke_tests:
        run_smoke_tests(app_path)

    if not args.skip_dmg:
        arch = _normalize_arch(args.arch)
        dmg_path = dist_dir / f"StlipSeven-{__version__}-macos-{arch}.dmg"
        create_dmg(app_path, dmg_path)
        maybe_notarize_dmg(dmg_path)
        write_dmg_sha256(dmg_path)

    print("=== Done ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
