---
name: macos-native-packaging
description: Build, dylib-relocation, signing, DMG, Homebrew Cask, and GitHub Actions invariants for StlipSeven's standalone PyInstaller macOS app (`packaging/`, `stlipseven/launcher.py`, `stlipseven/runtime.py`, `.github/workflows/release.yml`).
---

# StlipSeven Standalone macOS Packaging (`packaging/`)

Read this before modifying `packaging/build_macos.py`, `packaging/stlipseven.spec`, `packaging/entitlements.plist`, `stlipseven/launcher.py`, `stlipseven/runtime.py`, `Casks/stlipseven.rb`, or `.github/workflows/release.yml`.

## 1. Two App Build Paths (Do Not Confuse)
- **Local dev install (`stlipseven install-app`, `stlipseven/macos_app.py`)**: Lightweight `.app` with a Mach-O launcher invoking the local Python environment. Requires Python + `PyQt6` on the host.
- **Standalone public release (`packaging/build_macos.py`)**: Self-contained PyInstaller `--onedir` `.app` bundling Python, `PyQt6`, `libmtp.dylib`, `mkvmerge`, `mkvextract`, `wavpack`, `wvunpack`, and `flac`, packaged into a compressed `.dmg`. Build deps live in `[dependency-groups] packaging` (runtime `pyproject.toml` `dependencies = []` stays empty).

## 2. Launcher & Case-Insensitive Filesystem Invariants
- **APFS/NTFS case collision**: `StlipSeven` (GUI) and `stlipseven` (CLI) cannot coexist in `Contents/MacOS/`. Bundle the CLI shim as `Contents/MacOS/stlipseven-cli` (POSIX symlink-resolving script exporting `STLIPSEVEN_CLI_MODE=1`) and expose it as `stlipseven` via `install_cli_symlink()` and Homebrew Cask `binary ..., target: "stlipseven"`.
- **Case-sensitive dispatch & env pop**: `should_dispatch_cli()` matches `("stlipseven", "stlipseven-cli", "stlipseven-cli.exe")` case-sensitively. `launcher.main()` pops `STLIPSEVEN_CLI_MODE` immediately on read so `stlipseven ui` launches the GUI instead of recursing.
- **Absolute imports only in `stlipseven/launcher.py`**: PyInstaller executes entry-point scripts top-level with no parent package; relative imports (`from .cli import main`) crash inside the frozen bundle with `ImportError`. Always use `from stlipseven.cli import main` / `from stlipseven.ui import main`.
- **Strip LaunchServices `-psn_*` args** before handing args to `argparse` or UI code.
- **Frozen CoreMIDI subprocess**: `launcher.main()` must honor `_STLIPSEVEN_COREMIDI_SUBPROC=1` with `-c <script> <root>` (restoring `sys.argv`) so `stlipseven/midi.py` subprocess probes work when `sys.executable` is the frozen bundle binary.

## 3. Build, Relocation & Signing Pipeline
```bash
uv sync --extra ui --group packaging
PYINSTALLER_CONFIG_DIR=/tmp/pyinstaller_cache uv run --no-sync python3 packaging/build_macos.py
```
- **PyInstaller sandbox cache**: Set `PYINSTALLER_CONFIG_DIR=/tmp/pyinstaller_cache` when `~/Library/Application Support/pyinstaller` is not writable.
- **DMG creation (`hdiutil create`)**: Fails inside restricted sandboxes with `Device not configured`. Keep build/relocation/smoke steps sandboxed and run only DMG creation outside the sandbox if needed.
- **Do not `import packaging.build_macos`**: The repo's `packaging/` dir collides with PyPA's `packaging` package in `.venv`. Invoke `packaging/build_macos.py` as a script or load it via `importlib.util.spec_from_file_location("build_macos", "packaging/build_macos.py")`.
- **Dylib relocation & zero-leak check**: Relocate every non-system dylib via `otool -L` / `install_name_tool` into `Contents/Frameworks/`, prefix colliding or extensionless Homebrew dylibs as `libbrew_*.dylib`, deduplicate by resolved source path, strip external `LC_RPATH` entries, and assert zero `/opt/homebrew`, `/usr/local`, or `/opt/local` references remain in deps or `LC_RPATH` on `Contents/Resources/bin/*` and `Contents/Frameworks/lib*.dylib`.
- **DMG checksum ordering**: Always write `.dmg.sha256` *after* `maybe_notarize_dmg()` (`xcrun stapler staple` mutates the `.dmg`).
- **Signing**: Sign bottom-up (nested dylibs/binaries/frameworks before `.app`). Ad-hoc (`-`) is default; Developer ID signing uses `packaging/entitlements.plist` (`allow-unsigned-executable-memory`, `disable-library-validation`, `device.usb`) plus optional `notarytool` + `stapler`.
- **Stripped-`PATH` smoke tests**: Always verify the built bundle with `PATH=/usr/bin:/bin` (`--version`, `demo-wav`, `.mka` & `.wv` round-trips, offscreen GUI launch).

## 4. Verification Checklist
- `otool -L dist/StlipSeven.app/Contents/Resources/bin/* dist/StlipSeven.app/Contents/Frameworks/lib*.dylib` shows zero Homebrew/MacPorts paths.
- `otool -l dist/StlipSeven.app/Contents/Resources/bin/* dist/StlipSeven.app/Contents/Frameworks/lib*.dylib | rg -A2 "LC_RPATH"` shows zero Homebrew/MacPorts paths.
- `codesign --verify --deep --strict dist/StlipSeven.app` exits `0`.
- `dist/StlipSeven-<version>-macos-<arch>.dmg.sha256` matches the built DMG.

## 5. GitHub Actions Gotcha (`.github/workflows/release.yml`)
- Step-level `env:` is not populated when evaluating that same step's `if:` expression. Guard optional Developer ID secrets inside the shell step (`if [ -z "$APPLE_CERTIFICATE_BASE64" ]; then ...`).
- Tag pushes (`refs/tags/v*`) fail fast unless `GITHUB_REF_NAME == "v" + stlipseven.__version__`.
- Required secrets for notarized builds: `APPLE_CERTIFICATE_BASE64`, `APPLE_CERTIFICATE_PASSWORD`, `APPLE_SIGNING_IDENTITY`, `APPLE_NOTARY_KEY_BASE64`, `APPLE_NOTARY_KEY_ID`, `APPLE_NOTARY_ISSUER_ID`.
- After a `v*` tag release finishes, replace `REPLACE_WITH_ARM64_SHA256` in `Casks/stlipseven.rb` with the published `arm64` `.sha256` value (Apple Silicon only; Intel macOS builds were dropped because Homebrew retired Intel binary bottles).
