# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""Pure-Python SVG and lazy PyQt6 QPainter icons and logos for StlipSeven Field.

Provides the geometric **split-T** emblem (solid top-left bar, diagonal cut,
outlined stem) across both Field White and Field Black palettes, the
``STLIPSEVEN // FIELD — ARCHIVE MANAGER`` banner lockup, and the semantic
five-bar spectrum inspect icon used by browser rows.

PyQt6 is imported lazily inside the Qt rendering helpers so pure-Python callers and
SVG asset generators work with zero optional UI dependencies installed.
"""

from __future__ import annotations

import sys
from html import escape as xml_escape
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .theme import FieldPalette

ICON_CONCEPTS: tuple[str, ...] = ("split_t",)
DEFAULT_ICON_CONCEPT: str = "split_t"
# Scale the 484x484 stroked outer plate (968px @ 1024) down to the macOS 824x824 Dock grid.
_MACOS_DOCK_ICON_SCALE: float = 824.0 / 968.0

# Brand-asset tokens are intentionally independent of FieldPalette; see DESIGN.md, "The Two Palette Rule".
_WHITE_TOKENS: dict[str, str] = {
    "bg_plate": "#ECECE8",
    "plate_hi": "#F6F6F2",
    "plate_border": "#C5C7C1",
    "ink": "#16181B",
    "ink_muted": "#64686E",
    "oled_bg": "#0C0E12",
    "oled_border": "#2D3138",
    "oled_text": "#F2F2ED",
    "orange": "#FF5500",
    "green": "#2AD468",
    "grid": "#D8D9D3",
}

_BLACK_TOKENS: dict[str, str] = {
    "bg_plate": "#14161A",
    "plate_hi": "#1E2128",
    "plate_border": "#303640",
    "ink": "#F0F0EB",
    "ink_muted": "#8C929C",
    "oled_bg": "#08090C",
    "oled_border": "#363B45",
    "oled_text": "#F3F3EE",
    "orange": "#FF5500",
    "green": "#2ED86C",
    "grid": "#23272F",
}

# Exact geometric split-T monogram coordinates (1024x1024 canvas, evenodd fill-rule).
_SPLIT_T_OUTER_1024: tuple[tuple[float, float], ...] = (
    (256.0, 256.0),
    (768.0, 256.0),
    (768.0, 416.0),
    (592.0, 416.0),
    (592.0, 768.0),
    (431.0, 768.0),
    (431.0, 512.0),
    (560.0, 384.0),
    (742.0, 384.0),
    (742.0, 282.0),
    (599.0, 282.0),
    (457.0, 416.0),
    (256.0, 416.0),
)
_SPLIT_T_INNER_1024: tuple[tuple[float, float], ...] = (
    (458.0, 520.0),
    (566.0, 418.0),
    (566.0, 741.0),
    (458.0, 741.0),
)
_SPLIT_T_SVG_PATH_1024: str = (
    "M 256 256 H 768 V 416 H 592 V 768 H 431 V 512 L 560 384 H 742 V 282 H 599 "
    "L 457 416 H 256 Z M 458 520 L 566 418 V 741 H 458 Z"
)


def _resolve_theme_key(theme: str | FieldPalette) -> str:
    """Resolve a theme name or FieldPalette instance to ``'white'`` or ``'black'``."""
    if isinstance(theme, str):
        norm = theme.strip().lower().replace("field", "").replace("_", "").strip()
    else:
        norm = str(getattr(theme, "name", "white")).strip().lower()
    return "black" if norm in ("black", "dark") else "white"


def _normalize_concept(concept: str) -> str:
    """Validate and normalize an icon concept name."""
    norm = str(concept or DEFAULT_ICON_CONCEPT).strip().lower()
    if norm not in ICON_CONCEPTS:
        raise ValueError(f"Unknown icon concept: {concept!r}. Expected one of {ICON_CONCEPTS}.")
    return norm


def _tokens_for(theme: str | FieldPalette) -> tuple[str, dict[str, str]]:
    key = _resolve_theme_key(theme)
    return key, (_BLACK_TOKENS if key == "black" else _WHITE_TOKENS)


def _mono_svg_font_attr() -> str:
    return "Menlo, Monaco, Consolas, DejaVu Sans Mono, monospace"


def _svg_outer_plate(t: dict[str, str], pfx: str) -> list[str]:
    return [
        f'<rect x="16" y="16" width="480" height="480" rx="102" fill="url(#{pfx}plate_grad)" stroke="{t["plate_border"]}" stroke-width="4" />',
        f'<rect x="30" y="30" width="452" height="452" rx="90" fill="none" stroke="{t["grid"]}" stroke-width="2" />',
    ]


def _svg_split_t(t: dict[str, str]) -> list[str]:
    return [
        f'<path transform="scale(0.5)" d="{_SPLIT_T_SVG_PATH_1024}" fill="{t["ink"]}" fill-rule="evenodd" />',
    ]


def _svg_shared_defs(t: dict[str, str], pfx: str) -> str:
    return (
        "<defs>"
        f'<linearGradient id="{pfx}plate_grad" x1="0" y1="0" x2="0" y2="1">'
        f'<stop offset="0%" stop-color="{t["plate_hi"]}" />'
        f'<stop offset="100%" stop-color="{t["bg_plate"]}" />'
        "</linearGradient>"
        "</defs>"
    )


def build_app_icon_svg(
    theme: str | FieldPalette = "white",
    concept: str = DEFAULT_ICON_CONCEPT,
    size: int = 512,
) -> str:
    """Build a crisp standalone SVG document for the geometric split-T app icon."""
    key, t = _tokens_for(theme)
    _normalize_concept(concept)
    pfx = f"s7_{key}_"
    elems = [
        *_svg_outer_plate(t, pfx),
        *_svg_split_t(t),
    ]
    body = "\n  ".join(elems)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" viewBox="0 0 512 512">\n'
        f"  {_svg_shared_defs(t, pfx)}\n"
        f"  {body}\n"
        "</svg>\n"
    )


def build_logo_svg(
    theme: str | FieldPalette = "white",
    concept: str = DEFAULT_ICON_CONCEPT,
    width: int = 920,
    height: int = 220,
) -> str:
    """Build the horizontal ``STLIPSEVEN // FIELD — ARCHIVE MANAGER`` banner SVG."""
    key, t = _tokens_for(theme)
    _normalize_concept(concept)
    pfx = f"s7logo_{key}_"
    font = xml_escape(_mono_svg_font_attr())
    icon_group = "\n    ".join([*_svg_outer_plate(t, pfx), *_svg_split_t(t)])
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 920 220">\n'
        f"  {_svg_shared_defs(t, pfx)}\n"
        f'  <rect x="6" y="6" width="908" height="208" rx="18" fill="url(#{pfx}plate_grad)" stroke="{t["plate_border"]}" stroke-width="2" />\n'
        '  <g transform="translate(26, 22) scale(0.34375)">\n'
        f"    {icon_group}\n"
        "  </g>\n"
        f'  <text x="234" y="92" font-family="{font}" font-size="38" font-weight="700" fill="{t["ink"]}" letter-spacing="2">STLIPSEVEN // FIELD</text>\n'
        f'  <rect x="234" y="108" width="648" height="3" fill="{t["orange"]}" />\n'
        f'  <text x="234" y="138" font-family="{font}" font-size="16" font-weight="700" fill="{t["ink_muted"]}" letter-spacing="2.2">ARCHIVE MANAGER</text>\n'
        f'  <rect x="234" y="154" width="648" height="34" rx="5" fill="{t["oled_bg"]}" stroke="{t["oled_border"]}" stroke-width="1.5" />\n'
        f'  <text x="252" y="176" font-family="{font}" font-size="12.5" font-weight="700" fill="{t["green"]}" letter-spacing="1.0">.MKA // .TP7 // .WV // .WAV  ·  ROUGHCUT STEMS</text>\n'
        "</svg>\n"
    )


def _qt_mods() -> tuple[Any, Any]:
    from PyQt6 import QtCore, QtGui

    return QtCore, QtGui


def _qt_poly(QtCore: Any, QtGui: Any, pts: tuple[tuple[float, float], ...]) -> Any:
    return QtGui.QPolygonF([QtCore.QPointF(x, y) for x, y in pts])


def _qt_mono_font(point_size: float, bold: bool = True) -> Any:
    _, QtGui = _qt_mods()
    font = QtGui.QFont("Menlo")
    font.setStyleHint(QtGui.QFont.StyleHint.Monospace)
    font.setPointSizeF(point_size)
    font.setBold(bold)
    return font


def _qt_paint_outer_plate(painter: Any, t: dict[str, str]) -> None:
    QtCore, QtGui = _qt_mods()
    grad = QtGui.QLinearGradient(0.0, 16.0, 0.0, 496.0)
    grad.setColorAt(0.0, QtGui.QColor(t["plate_hi"]))
    grad.setColorAt(1.0, QtGui.QColor(t["bg_plate"]))
    painter.setBrush(grad)
    painter.setPen(QtGui.QPen(QtGui.QColor(t["plate_border"]), 4.0))
    painter.drawRoundedRect(QtCore.QRectF(16.0, 16.0, 480.0, 480.0), 102.0, 102.0)

    painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
    painter.setPen(QtGui.QPen(QtGui.QColor(t["grid"]), 2.0))
    painter.drawRoundedRect(QtCore.QRectF(30.0, 30.0, 452.0, 452.0), 90.0, 90.0)


def _qt_paint_split_t(painter: Any, t: dict[str, str]) -> None:
    QtCore, QtGui = _qt_mods()
    path = QtGui.QPainterPath()
    path.setFillRule(QtCore.Qt.FillRule.OddEvenFill)
    path.addPolygon(_qt_poly(QtCore, QtGui, _SPLIT_T_OUTER_1024))
    path.closeSubpath()
    path.addPolygon(_qt_poly(QtCore, QtGui, _SPLIT_T_INNER_1024))
    path.closeSubpath()

    painter.save()
    painter.scale(0.5, 0.5)
    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    painter.setBrush(QtGui.QColor(t["ink"]))
    painter.drawPath(path)
    painter.restore()


def render_app_icon_qimage(
    theme: str | FieldPalette = "white",
    concept: str = DEFAULT_ICON_CONCEPT,
    size: int = 512,
    *,
    macos_inset: bool = False,
) -> Any:
    """Render the geometric split-T app icon into a transparent ARGB32 ``QImage``."""
    QtCore, QtGui = _qt_mods()
    _, t = _tokens_for(theme)
    _normalize_concept(concept)
    img = QtGui.QImage(size, size, QtGui.QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(QtCore.Qt.GlobalColor.transparent)
    painter = QtGui.QPainter(img)
    painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
    scale = float(size) / 512.0
    painter.scale(scale, scale)
    if macos_inset:
        painter.translate(256.0, 256.0)
        painter.scale(_MACOS_DOCK_ICON_SCALE, _MACOS_DOCK_ICON_SCALE)
        painter.translate(-256.0, -256.0)
    _qt_paint_outer_plate(painter, t)
    _qt_paint_split_t(painter, t)
    painter.end()
    return img


def render_logo_qimage(
    theme: str | FieldPalette = "white",
    concept: str = DEFAULT_ICON_CONCEPT,
    width: int = 920,
    height: int = 220,
) -> Any:
    """Render the ``STLIPSEVEN // FIELD — ARCHIVE MANAGER`` banner into a ``QImage``."""
    QtCore, QtGui = _qt_mods()
    _, t = _tokens_for(theme)
    _normalize_concept(concept)
    img = QtGui.QImage(width, height, QtGui.QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(QtCore.Qt.GlobalColor.transparent)
    painter = QtGui.QPainter(img)
    painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
    painter.scale(float(width) / 920.0, float(height) / 220.0)

    grad = QtGui.QLinearGradient(0.0, 6.0, 0.0, 214.0)
    grad.setColorAt(0.0, QtGui.QColor(t["plate_hi"]))
    grad.setColorAt(1.0, QtGui.QColor(t["bg_plate"]))
    painter.setBrush(grad)
    painter.setPen(QtGui.QPen(QtGui.QColor(t["plate_border"]), 2.0))
    painter.drawRoundedRect(QtCore.QRectF(6.0, 6.0, 908.0, 208.0), 18.0, 18.0)

    painter.save()
    painter.translate(26.0, 22.0)
    painter.scale(176.0 / 512.0, 176.0 / 512.0)
    _qt_paint_outer_plate(painter, t)
    _qt_paint_split_t(painter, t)
    painter.restore()

    painter.setPen(QtGui.QColor(t["ink"]))
    painter.setFont(_qt_mono_font(30.0, bold=True))
    painter.drawText(
        QtCore.QRectF(234.0, 48.0, 650.0, 50.0),
        QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
        "STLIPSEVEN // FIELD",
    )

    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    painter.setBrush(QtGui.QColor(t["orange"]))
    painter.drawRect(QtCore.QRectF(234.0, 108.0, 648.0, 3.0))

    painter.setPen(QtGui.QColor(t["ink_muted"]))
    painter.setFont(_qt_mono_font(12.5, bold=True))
    painter.drawText(
        QtCore.QRectF(234.0, 118.0, 650.0, 26.0),
        QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
        "ARCHIVE MANAGER",
    )

    painter.setBrush(QtGui.QColor(t["oled_bg"]))
    painter.setPen(QtGui.QPen(QtGui.QColor(t["oled_border"]), 1.5))
    painter.drawRoundedRect(QtCore.QRectF(234.0, 154.0, 648.0, 34.0), 5.0, 5.0)

    painter.setPen(QtGui.QColor(t["green"]))
    painter.setFont(_qt_mono_font(10.5, bold=True))
    painter.drawText(
        QtCore.QRectF(252.0, 154.0, 616.0, 34.0),
        QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
        ".MKA // .TP7 // .WV // .WAV  ·  ROUGHCUT STEMS",
    )

    painter.end()
    return img


def build_app_qicon(
    theme: str | FieldPalette = "white",
    concept: str = DEFAULT_ICON_CONCEPT,
) -> Any:
    """Build a multi-resolution PyQt6 ``QIcon`` for window/dock branding."""
    _, QtGui = _qt_mods()
    icon = QtGui.QIcon()
    for sz in (16, 32, 64, 128, 256, 512):
        qimg = render_app_icon_qimage(
            theme=theme,
            concept=concept,
            size=sz,
            macos_inset=(sys.platform == "darwin"),
        )
        icon.addPixmap(QtGui.QPixmap.fromImage(qimg))
    return icon


def build_header_badge_pixmap(
    theme: str | FieldPalette = "white",
    concept: str = DEFAULT_ICON_CONCEPT,
    size: int = 18,
    device_pixel_ratio: float = 2.0,
) -> Any:
    """Build a crisp HiDPI ``QPixmap`` badge for the desktop header bar."""
    _, QtGui = _qt_mods()
    dpr = max(1.0, float(device_pixel_ratio))
    px = max(size, int(round(size * dpr)))
    qimg = render_app_icon_qimage(theme=theme, concept=concept, size=px)
    pix = QtGui.QPixmap.fromImage(qimg)
    pix.setDevicePixelRatio(dpr)
    return pix


_INSPECT_SPECTRUM = (
    (4.0, 9.0, 15.0),
    (8.0, 6.0, 18.0),
    (12.0, 3.0, 21.0),
    (16.0, 6.0, 18.0),
    (20.0, 9.0, 15.0),
)
_INSPECT_BAR_WIDTH = 2.2
_INSPECT_ACCENT_BAR_INDICES = (1, 2, 3)


def build_inspect_icon_svg(
    palette: FieldPalette,
    *,
    ink: str | None = None,
    accent: str | None = None,
) -> str:
    """Return the five-bar spectrum UI icon as an authored SVG."""
    ink_color = xml_escape(str(ink or palette.ink))
    accent_color = xml_escape(str(accent or palette.blue))
    bars = "".join(
        f'    <path d="M{x:g} {y1:g} V{y2:g}" stroke="'
        f'{accent_color if index in _INSPECT_ACCENT_BAR_INDICES else ink_color}" '
        f'stroke-width="{_INSPECT_BAR_WIDTH:g}" />\n'
        for index, (x, y1, y2) in enumerate(_INSPECT_SPECTRUM)
    )
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24">\n'
        '  <g fill="none" stroke-linecap="square">\n'
        f"{bars}"
        "  </g>\n"
        "</svg>\n"
    )


def _render_inspect_qimage(
    palette: FieldPalette,
    size: int,
    *,
    ink: str | None = None,
    accent: str | None = None,
) -> Any:
    from PyQt6 import QtCore, QtGui

    ink_color = str(ink or palette.ink)
    accent_color = str(accent or palette.blue)
    image = QtGui.QImage(size, size, QtGui.QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QtCore.Qt.GlobalColor.transparent)
    painter = QtGui.QPainter(image)
    painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
    painter.scale(float(size) / 24.0, float(size) / 24.0)
    painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)

    ink_pen = QtGui.QPen(QtGui.QColor(ink_color), _INSPECT_BAR_WIDTH)
    ink_pen.setCapStyle(QtCore.Qt.PenCapStyle.SquareCap)
    accent_pen = QtGui.QPen(QtGui.QColor(accent_color), _INSPECT_BAR_WIDTH)
    accent_pen.setCapStyle(QtCore.Qt.PenCapStyle.SquareCap)
    for index, (x, y1, y2) in enumerate(_INSPECT_SPECTRUM):
        painter.setPen(accent_pen if index in _INSPECT_ACCENT_BAR_INDICES else ink_pen)
        painter.drawLine(QtCore.QPointF(x, y1), QtCore.QPointF(x, y2))
    painter.end()
    return image


def build_inspect_qicon(palette: FieldPalette) -> Any:
    """Build normal, active, selected, and disabled five-bar spectrum icons."""
    from PyQt6 import QtGui

    icon = QtGui.QIcon()
    modes = (
        (QtGui.QIcon.Mode.Normal, palette.ink, palette.blue),
        (QtGui.QIcon.Mode.Active, palette.ink, palette.blue),
        (QtGui.QIcon.Mode.Selected, palette.on_blue, palette.on_blue),
        (QtGui.QIcon.Mode.Disabled, palette.muted_ink, palette.muted_ink),
    )
    for mode, ink, accent in modes:
        for size in (18, 36, 72):
            image = _render_inspect_qimage(palette, size, ink=ink, accent=accent)
            icon.addPixmap(QtGui.QPixmap.fromImage(image), mode)
    return icon
