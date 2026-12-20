# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""PyInstaller spec for StlipSeven (macOS .app first; OS-agnostic for future Win/Linux)."""

from __future__ import annotations

import sys
from pathlib import Path

from PyInstaller.building.api import COLLECT, EXE, PYZ
from PyInstaller.building.build_main import Analysis
from PyInstaller.building.osx import BUNDLE

SPEC_DIR = Path(SPECPATH).resolve()  # noqa: F821
REPO_ROOT = SPEC_DIR.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from stlipseven import __version__  # noqa: E402
from stlipseven.macos_app import APP_BUNDLE_NAME, APP_NAME, DEFAULT_BUNDLE_ID, build_info_plist_dict  # noqa: E402

UI_DIR = REPO_ROOT / "stlipseven" / "ui"
FONTS_DIR = UI_DIR / "fonts"
ASSETS_DIR = UI_DIR / "assets"
ICNS_PATH = ASSETS_DIR / "stlipseven.icns"

datas: list[tuple[str, str]] = []
if FONTS_DIR.is_dir():
    for font_file in sorted(FONTS_DIR.iterdir()):
        if font_file.is_file() and font_file.suffix.lower() in (".ttf", ".otf"):
            datas.append((str(font_file), "stlipseven/ui/fonts"))
if ASSETS_DIR.is_dir():
    for asset_file in sorted(ASSETS_DIR.iterdir()):
        if asset_file.is_file() and asset_file.suffix.lower() in (".svg", ".icns", ".png"):
            datas.append((str(asset_file), "stlipseven/ui/assets"))

# Keep bundle lean by excluding unused Qt6 modules and heavy dev/test stacks.
excludes = [
    "tkinter",
    "pytest",
    "unittest",
    "PyQt6.Qt3DAnimation",
    "PyQt6.Qt3DCore",
    "PyQt6.Qt3DExtras",
    "PyQt6.Qt3DInput",
    "PyQt6.Qt3DLogic",
    "PyQt6.Qt3DRender",
    "PyQt6.QtBluetooth",
    "PyQt6.QtCharts",
    "PyQt6.QtDBus",
    "PyQt6.QtDataVisualization",
    "PyQt6.QtDesigner",
    "PyQt6.QtHelp",
    "PyQt6.QtLocation",
    "PyQt6.QtMultimedia",
    "PyQt6.QtMultimediaWidgets",
    "PyQt6.QtNetworkAuth",
    "PyQt6.QtNfc",
    "PyQt6.QtOpenGL",
    "PyQt6.QtOpenGLWidgets",
    "PyQt6.QtPdf",
    "PyQt6.QtPdfWidgets",
    "PyQt6.QtPositioning",
    "PyQt6.QtPrintSupport",
    "PyQt6.QtQml",
    "PyQt6.QtQuick",
    "PyQt6.QtQuick3D",
    "PyQt6.QtQuickWidgets",
    "PyQt6.QtRemoteObjects",
    "PyQt6.QtSensors",
    "PyQt6.QtSerialPort",
    "PyQt6.QtSpatialAudio",
    "PyQt6.QtSql",
    "PyQt6.QtStateMachine",
    "PyQt6.QtTest",
    "PyQt6.QtTextToSpeech",
    "PyQt6.QtWebChannel",
    "PyQt6.QtWebEngine",
    "PyQt6.QtWebEngineCore",
    "PyQt6.QtWebEngineWidgets",
    "PyQt6.QtWebSockets",
    "PyQt6.QtXml",
]

# Hidden imports for lazy-loaded modules dispatched via argv[0] or runtime hooks.
hiddenimports = [
    "stlipseven.cli",
    "stlipseven.ui",
    "stlipseven.ui.__main__",
    "stlipseven.ableton",
    "stlipseven.logic",
    "stlipseven.midi",
    "stlipseven.mtp",
    "stlipseven.runtime",
    "stlipseven.updates",
    "stlipseven.macos_app",
    "stlipseven.completions",
]

a = Analysis(
    [str(REPO_ROOT / "stlipseven" / "launcher.py")],
    pathex=[str(REPO_ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False if sys.platform == "darwin" else False,
    icon=str(ICNS_PATH) if (sys.platform == "darwin" and ICNS_PATH.is_file()) else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name=APP_NAME,
)

if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name=APP_BUNDLE_NAME,
        icon=str(ICNS_PATH) if ICNS_PATH.is_file() else None,
        bundle_identifier=DEFAULT_BUNDLE_ID,
        version=__version__,
        info_plist=build_info_plist_dict(version=__version__, bundle_id=DEFAULT_BUNDLE_ID),
    )
