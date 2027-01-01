# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""Field design tokens, color palettes, and Qt stylesheet builder.

This module is intentionally pure Python (zero PyQt6 imports) so tests and
headless tools can import and validate palettes, meter math, and stylesheets
without requiring PyQt6 to be installed.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

CONSOLE_WINDOW_SIZE: tuple[int, int] = (1120, 650)
COMPACT_WINDOW_SIZE: tuple[int, int] = (500, 780)

MONO_FONT_STACK: str = '"Menlo", "Monaco", "Consolas", "DejaVu Sans Mono", monospace'

FIELD_FONT_CANDIDATES: tuple[tuple[str, str], ...] = (
    ("SF Mono", "SF"),
    ("Source Code Pro", "SCP"),
    ("FiraMono Nerd Font Mono", "FIRA"),
    ("Fira Mono", "FIRA"),
    ("JetBrains Mono", "JB"),
    ("IBM Plex Mono", "PLEX"),
    ("Menlo", "MENLO"),
    ("PT Mono", "PT"),
    ("Monaco", "MONACO"),
)


def build_font_stack(primary_family: str | None = None) -> str:
    """Build a CSS monospace font-family stack prioritizing *primary_family*."""
    cleaned = (primary_family or "").strip().strip('"').strip("'")
    if not cleaned:
        return MONO_FONT_STACK
    parts = [f'"{cleaned}"']
    seen = {cleaned.lower()}
    for token in MONO_FONT_STACK.split(","):
        item = token.strip()
        bare = item.strip('"').strip("'").lower()
        if bare and bare not in seen:
            parts.append(item)
            seen.add(bare)
    return ", ".join(parts)


@dataclass(frozen=True)
class FieldPalette:
    """Anodized Field hardware color palette (Field White or Field Black)."""

    chassis: str
    panel: str
    surface: str
    ink: str
    muted_ink: str
    hairline: str
    orange: str
    blue: str
    green: str
    amber: str
    red: str
    oled_bg: str
    oled_fg: str
    oled_muted: str
    reel_metal_light: str
    reel_metal_dark: str
    reel_cutout: str
    on_orange: str
    on_green: str
    on_blue: str
    orange_button_hover: str
    orange_button_pressed: str
    blue_button_hover: str
    blue_button_pressed: str
    info_ink: str
    success_ink: str
    warning_ink: str
    archive_ink: str
    error_ink: str
    oled_info: str
    oled_error: str
    oled_edge: str
    oled_badge_border: str
    oled_badge_bg: str
    oled_unlit: str
    meter_well: str
    meter_unlit: str
    notice_amber_bg: str
    notice_error_bg: str
    name: str = "white"


FIELD_WHITE = FieldPalette(
    name="white",
    chassis="#E6E6E3",
    panel="#F4F4F1",
    surface="#EAEAE6",
    ink="#141414",
    muted_ink="#5C5C58",
    hairline="#C4C4BF",
    orange="#FF3B00",
    blue="#1A5CFF",
    green="#00A846",
    amber="#F59E0B",
    red="#DC2626",
    oled_bg="#0E1012",
    oled_fg="#F4F4F0",
    oled_muted="#8E9299",
    reel_metal_light="#EAEAE7",
    reel_metal_dark="#B8B8B3",
    reel_cutout="#1E1F22",
    on_orange="#141414",
    on_green="#141414",
    on_blue="#FFFFFF",
    orange_button_hover="#FF521A",
    orange_button_pressed="#F03700",
    blue_button_hover="#1449D6",
    blue_button_pressed="#103A9E",
    info_ink="#1449D6",
    success_ink="#067A38",
    warning_ink="#92400E",
    archive_ink="#B83200",
    error_ink="#B91C1C",
    oled_info="#60A5FA",
    oled_error="#EF4444",
    oled_edge="#26282E",
    oled_badge_border="#34373E",
    oled_badge_bg="#1A1C20",
    oled_unlit="#1E2126",
    meter_well="#DCDCD7",
    meter_unlit="#C8C8C2",
    notice_amber_bg="#FDF4DF",
    notice_error_bg="#FCEAE8",
)

FIELD_BLACK = FieldPalette(
    name="black",
    chassis="#121214",
    panel="#1A1A1D",
    surface="#232327",
    ink="#F2F2F0",
    muted_ink="#8E8E93",
    hairline="#2E2E33",
    orange="#FF4500",
    blue="#3B82F6",
    green="#10B981",
    amber="#F59E0B",
    red="#EF4444",
    oled_bg="#090A0B",
    oled_fg="#F6F6F4",
    oled_muted="#7C8088",
    reel_metal_light="#35363B",
    reel_metal_dark="#1D1E22",
    reel_cutout="#0B0B0D",
    on_orange="#141414",
    on_green="#141414",
    on_blue="#141414",
    orange_button_hover="#FF5A24",
    orange_button_pressed="#F03D00",
    blue_button_hover="#5492FF",
    blue_button_pressed="#93B4FE",
    info_ink="#60A5FA",
    success_ink="#10B981",
    warning_ink="#F59E0B",
    archive_ink="#FF4500",
    error_ink="#F87171",
    oled_info="#3B82F6",
    oled_error="#EF4444",
    oled_edge="#26282E",
    oled_badge_border="#34373E",
    oled_badge_bg="#1A1C20",
    oled_unlit="#1E2126",
    meter_well="#101214",
    meter_unlit="#24262B",
    notice_amber_bg="#2B2418",
    notice_error_bg="#2A181A",
)


def get_palette(theme: str) -> FieldPalette:
    """Return the FieldPalette matching 'white' or 'black'."""
    normalized = theme.strip().lower()
    if normalized in ("white", "field_white", "field-white"):
        return FIELD_WHITE
    if normalized in ("black", "field_black", "field-black"):
        return FIELD_BLACK
    raise ValueError(f"Unsupported theme {theme!r}; expected 'white' or 'black'.")


def _relative_luminance(color_hex: str) -> float:
    """Return WCAG relative luminance for a #RRGGBB color."""
    cleaned = color_hex.lstrip("#")
    if len(cleaned) != 6:
        raise ValueError(f"Expected a #RRGGBB color, got {color_hex!r}")
    channels = [int(cleaned[index : index + 2], 16) / 255.0 for index in (0, 2, 4)]
    linear = [value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4 for value in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def contrast_ratio(foreground: str, background: str) -> float:
    """Return the WCAG contrast ratio between two #RRGGBB colors."""
    high, low = sorted((_relative_luminance(foreground), _relative_luminance(background)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def readable_text_color(background: str) -> str:
    """Choose dark or white text, preferring one that meets WCAG AA normal text."""
    dark = "#141414"
    white = "#FFFFFF"
    if contrast_ratio(dark, background) >= 4.5:
        return dark
    if contrast_ratio(white, background) >= 4.5:
        return white
    return dark if contrast_ratio(dark, background) >= contrast_ratio(white, background) else white


def db_to_meter_fraction(db: float | None, floor_db: float = -90.0) -> float:
    """Map a dBFS value into [0.0, 1.0] where floor_db -> 0.0 and 0.0 dBFS -> 1.0."""
    if db is None or math.isnan(db) or db <= floor_db:
        return 0.0
    if db >= 0.0:
        return 1.0
    if floor_db >= 0.0:
        return 0.0
    fraction = (db - floor_db) / (0.0 - floor_db)
    return max(0.0, min(1.0, float(fraction)))


def build_stylesheet(
    palette: FieldPalette,
    font_family: str | None = None,
    font_scale: float = 1.0,
) -> str:
    """Generate the Qt stylesheet for a Field console surface."""
    p = palette
    font_stack = build_font_stack(font_family)
    scale = max(0.5, min(3.0, float(font_scale)))

    def fs(value: float) -> str:
        return f"{value * scale:g}px"

    is_dark = p.name == "black"
    pressed_surface = "#2C2C32" if is_dark else "#DCDCD7"
    hover_surface = "#2A2A2F" if is_dark else "#E2E2DD"
    selection_bg = p.blue
    selection_fg = p.on_blue
    slider_groove = "#26262B" if is_dark else "#D4D4CE"

    return f"""
QMainWindow, QDialog, QWidget#FieldRoot {{
    background-color: {p.chassis};
    color: {p.ink};
    font-family: {font_stack};
    font-size: {fs(11)};
}}

QWidget {{
    color: {p.ink};
    font-family: {font_stack};
}}

QFrame#FieldHeaderBar, QFrame#FieldDeck, QFrame#FieldSubPanel, QFrame#FieldFooterBar {{
    background-color: {p.panel};
    border: 1px solid {p.hairline};
    border-radius: 3px;
}}

QFrame#FieldSurfaceBox {{
    background-color: {p.surface};
    border: 1px solid {p.hairline};
    border-radius: 2px;
}}

QFrame#FieldDeck[dragActive="true"] {{
    background-color: {p.surface};
    border: 2px solid {p.blue};
}}

QSplitter#FieldBodySplitter::handle {{
    background-color: {p.hairline};
}}

QSplitter#FieldBodySplitter::handle:hover {{
    background-color: {p.blue};
}}

QScrollArea#FieldAnalyzerScroll {{
    background-color: {p.chassis};
    border: none;
}}

QFrame#FieldHairlineH {{
    background-color: {p.hairline};
    border: none;
    max-height: 1px;
    min-height: 1px;
}}

QFrame#FieldHairlineV {{
    background-color: {p.hairline};
    border: none;
    max-width: 1px;
    min-width: 1px;
}}

QLabel {{
    background: transparent;
    color: {p.ink};
}}

QLabel#FieldBrandLabel {{
    font-size: {fs(12)};
    font-weight: 700;
    letter-spacing: 1px;
    color: {p.ink};
}}

QLabel#FieldSectionLabel {{
    font-size: {fs(10)};
    font-weight: 700;
    letter-spacing: 0.8px;
    color: {p.muted_ink};
}}

QLabel#FieldMutedLabel {{
    font-size: {fs(10)};
    color: {p.muted_ink};
}}

QLabel#FieldValueLabel {{
    font-size: {fs(11)};
    font-weight: 600;
    color: {p.ink};
}}

QLabel#FieldStatusHint {{
    font-size: {fs(10)};
    color: {p.muted_ink};
}}

QLineEdit, QComboBox, QDoubleSpinBox, QSpinBox {{
    background-color: {p.surface};
    color: {p.ink};
    border: 1px solid {p.hairline};
    border-radius: 2px;
    padding: 3px 6px;
    font-family: {font_stack};
    font-size: {fs(11)};
    selection-background-color: {selection_bg};
    selection-color: {selection_fg};
}}

QLineEdit:focus, QComboBox:focus, QDoubleSpinBox:focus, QSpinBox:focus {{
    border: 1px solid {p.blue};
}}

QLineEdit:disabled, QComboBox:disabled {{
    color: {p.muted_ink};
}}

QLineEdit#FieldReadOnlyPath {{
    background-color: {p.panel};
    color: {p.muted_ink};
    border-style: dashed;
}}

QLineEdit#FieldReadOnlyPath:focus {{
    border: 1px solid {p.hairline};
}}

QComboBox::drop-down {{
    border: none;
    width: 18px;
}}

QComboBox QAbstractItemView {{
    background-color: {p.panel};
    color: {p.ink};
    border: 1px solid {p.hairline};
    selection-background-color: {p.blue};
    selection-color: {p.on_blue};
    outline: 0;
}}

QSlider:horizontal {{
    min-height: 20px;
}}

QSlider::groove:horizontal {{
    border: 1px solid {p.hairline};
    height: 6px;
    background: {slider_groove};
    border-radius: 2px;
}}

QSlider::sub-page:horizontal {{
    background: {p.orange};
    border: 1px solid {p.orange};
    height: 6px;
    border-radius: 2px;
}}

QSlider::handle:horizontal {{
    background: {p.panel};
    border: 1px solid {p.ink};
    width: 12px;
    height: 16px;
    margin: -6px 0;
    border-radius: 2px;
}}

QSlider::handle:horizontal:hover {{
    border: 1px solid {p.orange};
    background: {p.surface};
}}

QPushButton:focus {{
    outline-color: {p.blue};
    outline-style: solid;
    outline-width: {fs(2)};
    outline-offset: {fs(2)};
}}

QPushButton[fieldVariant="default"] {{
    background-color: {p.surface};
    color: {p.ink};
    border: 1px solid {p.hairline};
    border-radius: 2px;
    padding: 4px 9px;
    font-family: {font_stack};
    font-size: {fs(10)};
    font-weight: 600;
    letter-spacing: 0.4px;
}}

QPushButton[fieldVariant="default"]:hover {{
    background-color: {hover_surface};
    border-color: {p.muted_ink};
}}

QPushButton[fieldVariant="default"]:pressed, QPushButton[fieldVariant="default"]:checked {{
    background-color: {pressed_surface};
    border-color: {p.ink};
}}

QPushButton[fieldVariant="default"]:disabled {{
    color: {p.muted_ink};
    border-color: {p.hairline};
}}

QPushButton[fieldVariant="orange"] {{
    background-color: {p.orange};
    color: {p.on_orange};
    border: 1px solid {p.orange};
    border-radius: 2px;
    padding: 4px 11px;
    font-family: {font_stack};
    font-size: {fs(10)};
    font-weight: 700;
    letter-spacing: 0.5px;
}}

QPushButton[fieldVariant="orange"]:hover {{
    background-color: {p.orange_button_hover};
    border-color: {p.orange_button_hover};
}}

QPushButton[fieldVariant="orange"]:pressed {{
    background-color: {p.orange_button_pressed};
    border-color: {p.orange_button_pressed};
}}

QPushButton[fieldVariant="orange"]:disabled {{
    background-color: {p.surface};
    color: {p.muted_ink};
    border-color: {p.hairline};
}}

QPushButton[fieldVariant="blue"] {{
    background-color: {p.blue};
    color: {p.on_blue};
    border: 1px solid {p.blue};
    border-radius: 2px;
    padding: 4px 10px;
    font-family: {font_stack};
    font-size: {fs(10)};
    font-weight: 700;
    letter-spacing: 0.5px;
}}

QPushButton[fieldVariant="blue"]:hover {{
    background-color: {p.blue_button_hover};
    border-color: {p.blue_button_hover};
}}

QPushButton[fieldVariant="blue"]:pressed {{
    background-color: {p.blue_button_pressed};
    border-color: {p.blue_button_pressed};
}}

QPushButton[fieldVariant="blue"]:disabled {{
    background-color: {p.surface};
    color: {p.muted_ink};
    border-color: {p.hairline};
}}

QPushButton[fieldVariant="pill"] {{
    background-color: {p.surface};
    color: {p.muted_ink};
    border: 1px solid {p.hairline};
    border-radius: 9px;
    padding: 2px 8px;
    font-family: {font_stack};
    font-size: {fs(10)};
    font-weight: 600;
    letter-spacing: 0.4px;
}}

QPushButton[fieldVariant="pill"]:hover {{
    color: {p.ink};
    border-color: {p.muted_ink};
}}

QPushButton[fieldVariant="pill"]:checked {{
    background-color: {p.ink};
    color: {p.panel};
    border-color: {p.ink};
}}

QPushButton#FieldInlineInspect {{
    background-color: {p.surface};
    border: 1px solid {p.hairline};
    border-radius: 2px;
    padding: 1px;
}}

QPushButton#FieldInlineInspect:hover {{
    background-color: {hover_surface};
    border-color: {p.blue};
}}

QPushButton#FieldInlineInspect:pressed {{
    background-color: {pressed_surface};
    border-color: {p.ink};
}}

QPushButton#FieldInlineInspect:disabled {{
    background-color: {p.surface};
    border-color: {p.hairline};
}}

QTableWidget {{
    background-color: {p.surface};
    alternate-background-color: {p.panel};
    color: {p.ink};
    gridline-color: {p.hairline};
    border: 1px solid {p.hairline};
    border-radius: 2px;
    selection-background-color: {p.blue};
    selection-color: {p.on_blue};
    font-size: {fs(10)};
}}

QHeaderView {{
    background-color: {p.panel};
    border: none;
}}

QTableCornerButton::section {{
    background-color: {p.panel};
    border: none;
    border-right: 1px solid {p.hairline};
    border-bottom: 1px solid {p.hairline};
}}

QHeaderView::section {{
    background-color: {p.panel};
    color: {p.muted_ink};
    border: none;
    border-right: 1px solid {p.hairline};
    border-bottom: 1px solid {p.hairline};
    padding: 4px 6px;
    font-size: {fs(9)};
    font-weight: 700;
    letter-spacing: 0.5px;
}}

QScrollArea {{
    border: none;
    background: transparent;
}}

QScrollBar:vertical, QScrollBar:horizontal {{
    background: {p.chassis};
    border: none;
    width: {fs(12)};
    height: {fs(12)};
}}

QScrollBar::handle:vertical, QScrollBar::handle:horizontal {{
    background: {p.hairline};
    border-radius: 2px;
    min-height: {fs(24)};
    min-width: {fs(24)};
}}

QScrollBar::add-line, QScrollBar::sub-line {{
    width: 0px;
    height: 0px;
}}

QToolTip {{
    background-color: {p.oled_bg};
    color: {p.oled_fg};
    border: 1px solid {p.hairline};
    padding: 3px 6px;
    font-family: {font_stack};
    font-size: {fs(10)};
}}
"""
