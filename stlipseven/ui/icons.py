"""Pure-Python SVG and lazy PyQt6 QPainter icons and logos for StlipSeven Field.

Provides four Teenage Engineering TP-7 motorized reel + side rocker visual concepts
across both Field White and Field Black palettes:

- ``tp7_chassis``: Top-down TP-7 hardware silhouette with protruding left side
  rocker, ``S // 07`` OLED + 6-channel bars, and lower brushed-metal reel.
- ``reel_rocker_split``: Macro mechanical lockup pairing a sculpted vertical scrub
  rocker, motorized reel, and 6 stereo stem output tracks.
- ``reel_s7_hybrid``: Left articulated rocker and 60-tick TP-7 reel enclosing the
  geometric Swiss ``S // 7`` emblem inside a dark OLED hub.
- ``tp7_blueprint``: Teenage Engineering manual/packaging CAD technical elevation
  with orange rocker scrub motion arc and 6 stereo output traces.

PyQt6 is imported lazily inside the Qt rendering helpers so pure-Python callers and
SVG asset generators work with zero optional UI dependencies installed.
"""

from __future__ import annotations

import math
from html import escape as xml_escape
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .theme import FieldPalette

ICON_CONCEPTS: tuple[str, ...] = (
    "reel_rocker_split",
    "tp7_chassis",
    "reel_s7_hybrid",
    "tp7_blueprint",
)
DEFAULT_ICON_CONCEPT: str = "reel_rocker_split"

_STEM_LABELS: tuple[str, ...] = ("01", "02", "03", "04", "05", "06")
# Pair 04 muted/dimmed to illustrate StlipSeven active stem selection.
_STEM_LEVELS: tuple[float, ...] = (0.86, 0.72, 0.94, 0.0, 0.64, 0.79)

_WHITE_TOKENS: dict[str, str] = {
    "bg_plate": "#ECECE8",
    "plate_hi": "#F5F5F2",
    "plate_border": "#C5C7C1",
    "body_top": "#F8F8F5",
    "body_bot": "#DDDCD7",
    "body_border": "#8F928C",
    "ink": "#16181B",
    "ink_muted": "#64686E",
    "key_face": "#E4E4DF",
    "key_border": "#A5A8A1",
    "oled_bg": "#0C0E12",
    "oled_border": "#2D3138",
    "oled_text": "#F2F2ED",
    "oled_dim": "#3B4049",
    "orange": "#FF5500",
    "green": "#2AD468",
    "amber": "#FFB020",
    "reel_well": "#15171B",
    "reel_metal_hi": "#F4F5F2",
    "reel_metal_mid": "#CFD2CD",
    "reel_metal_lo": "#A6AAA4",
    "reel_groove": "#8E928C",
    "rocker_hi": "#EBECE7",
    "rocker_lo": "#BCBFBA",
    "rocker_slot": "#1B1E23",
    "screw": "#9A9D96",
    "grid": "#D7D8D2",
}

_BLACK_TOKENS: dict[str, str] = {
    "bg_plate": "#14161A",
    "plate_hi": "#1D2026",
    "plate_border": "#2E333C",
    "body_top": "#252930",
    "body_bot": "#181B20",
    "body_border": "#484E5A",
    "ink": "#ECECE7",
    "ink_muted": "#8C929C",
    "key_face": "#2C3038",
    "key_border": "#505663",
    "oled_bg": "#08090C",
    "oled_border": "#363B45",
    "oled_text": "#F3F3EE",
    "oled_dim": "#2B3038",
    "orange": "#FF5500",
    "green": "#2ED86C",
    "amber": "#FFB524",
    "reel_well": "#0A0B0E",
    "reel_metal_hi": "#5A606B",
    "reel_metal_mid": "#3D424B",
    "reel_metal_lo": "#25282E",
    "reel_groove": "#6B7280",
    "rocker_hi": "#484E58",
    "rocker_lo": "#262A31",
    "rocker_slot": "#0B0C0F",
    "screw": "#525864",
    "grid": "#21252C",
}


def _resolve_theme_key(theme: str | FieldPalette) -> str:
    """Resolve a theme name or FieldPalette instance to ``'white'`` or ``'black'``."""
    if isinstance(theme, str):
        norm = theme.strip().lower().replace("field", "").replace("_", "").strip()
    else:
        raw_name = str(getattr(theme, "name", "")).strip().lower()
        norm = raw_name.replace("field", "").replace("_", "").strip()
        if norm not in {"white", "light", "black", "dark"}:
            return "black" if bool(getattr(theme, "is_dark", False)) else "white"

    if norm in {"white", "light"}:
        return "white"
    if norm in {"black", "dark"}:
        return "black"
    raise ValueError(f"Unsupported icon theme: {theme!r} (expected 'white' or 'black')")


def _normalize_concept(concept: str) -> str:
    """Validate and return one of ``ICON_CONCEPTS``."""
    norm = concept.strip().lower()
    if norm not in ICON_CONCEPTS:
        raise ValueError(
            f"Unsupported icon concept: {concept!r} (expected one of {ICON_CONCEPTS})"
        )
    return norm


def _tokens_for(theme: str | FieldPalette) -> tuple[str, dict[str, str]]:
    """Return ``(theme_key, palette_tokens)`` for SVG and Qt renderers."""
    key = _resolve_theme_key(theme)
    return key, (_BLACK_TOKENS if key == "black" else _WHITE_TOKENS)


def _polar(cx: float, cy: float, radius: float, deg: float) -> tuple[float, float]:
    """Convert polar coords (screen degrees, 0=right, +90=down) to Cartesian."""
    rad = math.radians(deg)
    return cx + radius * math.cos(rad), cy + radius * math.sin(rad)


def _svg_annular_sector(
    cx: float,
    cy: float,
    r_in: float,
    r_out: float,
    start_deg: float,
    end_deg: float,
) -> str:
    """Return an SVG path string for a clockwise annular sector wedge."""
    span = (end_deg - start_deg) % 360.0
    large_arc = 1 if span > 180.0 else 0
    x1, y1 = _polar(cx, cy, r_out, start_deg)
    x2, y2 = _polar(cx, cy, r_out, end_deg)
    x3, y3 = _polar(cx, cy, r_in, end_deg)
    x4, y4 = _polar(cx, cy, r_in, start_deg)
    return (
        f"M {x1:.2f} {y1:.2f} "
        f"A {r_out:.2f} {r_out:.2f} 0 {large_arc} 1 {x2:.2f} {y2:.2f} "
        f"L {x3:.2f} {y3:.2f} "
        f"A {r_in:.2f} {r_in:.2f} 0 {large_arc} 0 {x4:.2f} {y4:.2f} Z"
    )


def _mono_svg_font_attr() -> str:
    """Return XML-safe monospace font-family attribute value for SVG text."""
    return "'SF Mono', 'JetBrains Mono', 'Menlo', 'Monaco', 'DejaVu Sans Mono', monospace"


# ---------------------------------------------------------------------------
# Shared SVG hardware primitives (512x512 coordinate system)
# ---------------------------------------------------------------------------


def _svg_outer_plate(t: dict[str, str], pfx: str, add_screws: bool = False) -> list[str]:
    """Render the outer Field app-icon squircle plate (`24..488`)."""
    lines = [
        (
            f'<rect x="24" y="24" width="464" height="464" rx="104" '
            f'fill="url(#{pfx}plate_grad)" stroke="{t["plate_border"]}" stroke-width="3" />'
        ),
        (
            f'<rect x="30" y="30" width="452" height="452" rx="98" fill="none" '
            f'stroke="{t["plate_hi"]}" stroke-opacity="0.6" stroke-width="1.5" />'
        ),
    ]
    if add_screws:
        for sx, sy in ((76, 76), (436, 76), (76, 436), (436, 436)):
            lines.append(
                f'<circle cx="{sx}" cy="{sy}" r="6" fill="none" '
                f'stroke="{t["screw"]}" stroke-width="2" />'
            )
            lines.append(
                f'<line x1="{sx - 3}" y1="{sy - 3}" x2="{sx + 3}" y2="{sy + 3}" '
                f'stroke="{t["screw"]}" stroke-width="1.6" stroke-linecap="round" />'
            )
    return lines


def _svg_tp7_reel(
    t: dict[str, str],
    pfx: str,
    cx: float,
    cy: float,
    radius: float,
    cutout_fill: str | None = None,
) -> list[str]:
    """Render a realistic machined TP-7 brushed-metal reel with 3 cutouts and -30deg stripe."""
    well_color = cutout_fill or t["reel_well"]
    lines: list[str] = []
    # Dark recessed well
    lines.append(
        f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{radius + 7:.1f}" fill="{well_color}" '
        f'stroke="{t["body_border"]}" stroke-width="1.8" />'
    )
    # Brushed metal disc
    lines.append(
        f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{radius:.1f}" '
        f'fill="url(#{pfx}reel_grad)" stroke="{t["body_border"]}" stroke-width="1.6" />'
    )
    # Subtle conical sheen wedges at 0 and 180 deg to evoke turned metal
    for s_deg, e_deg, col, op in (
        (-75.0, -25.0, "#FFFFFF", "0.24"),
        (105.0, 155.0, "#FFFFFF", "0.18"),
        (15.0, 65.0, "#000000", "0.10"),
        (195.0, 245.0, "#000000", "0.10"),
    ):
        wedge = _svg_annular_sector(cx, cy, radius * 0.25, radius * 0.99, s_deg, e_deg)
        lines.append(f'<path d="{wedge}" fill="{col}" fill-opacity="{op}" />')

    # Concentric turning grooves
    for frac in (0.91, 0.83, 0.34):
        lines.append(
            f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{radius * frac:.1f}" fill="none" '
            f'stroke="{t["reel_groove"]}" stroke-opacity="0.45" stroke-width="1.3" />'
        )

    # 3 annular sector cutouts at -90, +30, +150 deg (leaving spokes at -30, +90, -150)
    r_in = radius * 0.38
    r_out = radius * 0.77
    for center_deg in (-90.0, 30.0, 150.0):
        d = _svg_annular_sector(cx, cy, r_in, r_out, center_deg - 26.0, center_deg + 26.0)
        lines.append(
            f'<path d="{d}" fill="{well_color}" stroke="{t["body_border"]}" '
            f'stroke-width="1.5" stroke-linejoin="round" />'
        )

    # Signature International Orange radial index stripe along -30 deg spoke
    ix1, iy1 = _polar(cx, cy, radius * 0.40, -30.0)
    ix2, iy2 = _polar(cx, cy, radius * 0.89, -30.0)
    stripe_w = max(7.0, radius * 0.13)
    lines.append(
        f'<line x1="{ix1:.2f}" y1="{iy1:.2f}" x2="{ix2:.2f}" y2="{iy2:.2f}" '
        f'stroke="{t["orange"]}" stroke-width="{stripe_w:.1f}" stroke-linecap="round" />'
    )

    # Central machined spindle hub
    lines.append(
        f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{radius * 0.23:.1f}" '
        f'fill="url(#{pfx}rocker_grad)" stroke="{t["body_border"]}" stroke-width="1.8" />'
    )
    lines.append(
        f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{radius * 0.085:.1f}" fill="{well_color}" />'
    )
    return lines


def _svg_side_rocker(
    t: dict[str, str],
    pfx: str,
    chassis_x: float,
    y_top: float,
    y_bot: float,
    protrude_w: float,
    with_arrows: bool = False,
) -> list[str]:
    """Render minimalist machined TP-7 left side rocker lever."""
    del with_arrows
    mid_y = (y_top + y_bot) * 0.5
    eff_protrude = min(protrude_w, 32.0)
    gap = 6.0
    bar_w = max(18.0, eff_protrude - gap)
    outer_x = chassis_x - eff_protrude
    return [
        # Recessed dark pivot neck bridging chassis wall to lever
        (
            f'<rect x="{chassis_x - gap - 2.0:.1f}" y="{mid_y - 24.0:.1f}" '
            f'width="{gap + 4.0:.1f}" height="48.0" rx="3" fill="{t["rocker_slot"]}" />'
        ),
        # Sleek straight-sided machined aluminum lever bar
        (
            f'<rect x="{outer_x:.1f}" y="{y_top:.1f}" width="{bar_w:.1f}" '
            f'height="{y_bot - y_top:.1f}" rx="6" fill="url(#{pfx}lever_grad)" '
            f'stroke="{t["body_border"]}" stroke-width="1.8" />'
        ),
        # Subtle two-plane fulcrum inflection hairline across lever center
        (
            f'<line x1="{outer_x + 2.5:.1f}" y1="{mid_y:.1f}" '
            f'x2="{outer_x + bar_w - 2.5:.1f}" y2="{mid_y:.1f}" '
            f'stroke="{t["reel_groove"]}" stroke-opacity="0.65" '
            f'stroke-width="1.2" stroke-linecap="round" />'
        ),
        # Thin outer edge catchlight bevel
        (
            f'<line x1="{outer_x + 3.0:.1f}" y1="{y_top + 6.0:.1f}" '
            f'x2="{outer_x + 3.0:.1f}" y2="{y_bot - 6.0:.1f}" '
            f'stroke="{t["plate_hi"]}" stroke-opacity="0.55" '
            f'stroke-width="1.2" stroke-linecap="round" />'
        ),
    ]


# ---------------------------------------------------------------------------
# Concept 1: tp7_chassis — Top-Down TP-7 Silhouette
# ---------------------------------------------------------------------------


def _svg_tp7_chassis(t: dict[str, str], pfx: str) -> list[str]:
    lines = _svg_outer_plate(t, pfx, add_screws=False)
    font = _mono_svg_font_attr()

    # Soft body shadow
    lines.append(
        '<rect x="132" y="72" width="286" height="390" rx="24" '
        'fill="#000000" fill-opacity="0.16" />'
    )

    # Top-edge 3.5mm jack collars (iconic TP-7 top jacks)
    for jx in (322, 354, 386):
        lines.append(
            f'<rect x="{jx}" y="53" width="16" height="12" rx="3" '
            f'fill="{t["rocker_lo"]}" stroke="{t["body_border"]}" stroke-width="1.6" />'
        )

    # Protruding left spring-loaded side rocker lever
    lines.extend(
        _svg_side_rocker(
            t,
            pfx,
            chassis_x=130.0,
            y_top=144.0,
            y_bot=332.0,
            protrude_w=46.0,
            with_arrows=True,
        )
    )

    # TP-7 anodized body (286x388)
    lines.append(
        f'<rect x="130" y="64" width="286" height="388" rx="22" '
        f'fill="url(#{pfx}body_grad)" stroke="{t["body_border"]}" stroke-width="2.6" />'
    )
    # 4 corner micro hex screws on TP-7 chassis
    for sx, sy in ((146, 80), (400, 80), (146, 436), (400, 436)):
        lines.append(f'<circle cx="{sx}" cy="{sy}" r="3.5" fill="{t["screw"]}" />')

    # Left transport keys (REC / PLAY / STOP)
    lines.append(
        f'<rect x="150" y="88" width="44" height="30" rx="8" fill="{t["key_face"]}" '
        f'stroke="{t["key_border"]}" stroke-width="1.6" />'
    )
    lines.append(f'<circle cx="172" cy="103" r="8" fill="{t["orange"]}" />')

    lines.append(
        f'<rect x="150" y="124" width="44" height="26" rx="7" fill="{t["key_face"]}" '
        f'stroke="{t["key_border"]}" stroke-width="1.6" />'
    )
    lines.append(f'<polygon points="168,131 180,137 168,143" fill="{t["ink"]}" />')

    lines.append(
        f'<rect x="150" y="156" width="44" height="24" rx="7" fill="{t["key_face"]}" '
        f'stroke="{t["key_border"]}" stroke-width="1.6" />'
    )
    lines.append(f'<rect x="167" y="163" width="10" height="10" rx="2" fill="{t["ink"]}" />')

    # Dark OLED readout bay (top-right of TP-7)
    lines.append(
        f'<rect x="204" y="86" width="194" height="96" rx="10" fill="{t["oled_bg"]}" '
        f'stroke="{t["oled_border"]}" stroke-width="2" />'
    )
    lines.append(
        f'<text x="218" y="112" fill="{t["oled_text"]}" font-family="{font}" '
        f'font-size="21" font-weight="700" letter-spacing="1">S // 07</text>'
    )
    lines.append(
        f'<rect x="328" y="94" width="56" height="20" rx="5" fill="{t["orange"]}" />'
    )
    lines.append(
        f'<text x="356" y="109" text-anchor="middle" fill="#FFFFFF" font-family="{font}" '
        f'font-size="13" font-weight="800">12&#x2192;6</text>'
    )
    # 6 stereo track meters inside OLED
    for idx, lvl in enumerate(_STEM_LEVELS):
        bx = 218 + idx * 28
        lines.append(
            f'<rect x="{bx}" y="126" width="20" height="44" rx="4" fill="{t["oled_dim"]}" />'
        )
        if lvl > 0:
            fh = round(38 * lvl)
            fy = 167 - fh
            bar_col = t["orange"] if idx == 0 else (t["amber"] if lvl > 0.9 else t["green"])
            lines.append(
                f'<rect x="{bx + 3}" y="{fy}" width="14" height="{fh}" rx="2.5" '
                f'fill="{bar_col}" />'
            )
        else:
            lines.append(
                f'<line x1="{bx + 4}" y1="148" x2="{bx + 16}" y2="148" '
                f'stroke="#6A707C" stroke-width="2" stroke-linecap="round" />'
            )

    # Giant motorized TP-7 reel in lower chassis
    lines.extend(_svg_tp7_reel(t, pfx, cx=273.0, cy=318.0, radius=112.0))
    return lines


# ---------------------------------------------------------------------------
# Concept 2: reel_rocker_split — Macro Rocker + Reel + 6 Stem Channels
# ---------------------------------------------------------------------------


def _svg_reel_rocker_split(t: dict[str, str], pfx: str) -> list[str]:
    lines = _svg_outer_plate(t, pfx, add_screws=True)
    font = _mono_svg_font_attr()

    # Right 6 stereo stem output channels (centered horizontally at x=65..447)
    for idx, lvl in enumerate(_STEM_LEVELS):
        ry = 114 + idx * 48
        # Slot tray
        lines.append(
            f'<rect x="257" y="{ry}" width="190" height="36" rx="10" fill="{t["oled_bg"]}" '
            f'stroke="{t["oled_border"]}" stroke-width="1.6" />'
        )
        if lvl > 0:
            fill_w = round(102 * lvl)
            bar_col = t["orange"] if idx == 0 else (t["amber"] if lvl > 0.9 else t["green"])
            lines.append(
                f'<rect x="323" y="{ry + 9}" width="{fill_w}" height="8" rx="4" '
                f'fill="{bar_col}" />'
            )
            lines.append(
                f'<rect x="323" y="{ry + 20}" width="{max(28, fill_w - 8)}" height="7" '
                f'rx="3.5" fill="{bar_col}" fill-opacity="0.82" />'
            )
            lines.append(
                f'<circle cx="432" cy="{ry + 18}" r="4.5" '
                f'fill="{t["orange"] if idx == 0 else t["green"]}" />'
            )
        else:
            lines.append(
                f'<rect x="323" y="{ry + 11}" width="92" height="14" rx="5" fill="none" '
                f'stroke="{t["oled_dim"]}" stroke-width="2" stroke-dasharray="6 4" />'
            )
            lines.append(
                f'<circle cx="432" cy="{ry + 18}" r="4" fill="none" '
                f'stroke="{t["ink_muted"]}" stroke-width="1.8" />'
            )

    # Top-right compact badge (clear of corner screw at 436, 76)
    lines.append(
        f'<text x="418" y="98" text-anchor="end" fill="{t["ink"]}" font-family="{font}" '
        f'font-size="20" font-weight="800" letter-spacing="1">S // 07</text>'
    )

    # Subtle aluminum vertical bridge between rocker and reel
    lines.append(
        f'<rect x="97" y="96" width="142" height="320" rx="28" '
        f'fill="url(#{pfx}body_grad)" stroke="{t["body_border"]}" stroke-width="2.2" />'
    )

    # Minimalist TP-7 machined scrub rocker lever on left
    lines.extend(
        _svg_side_rocker(
            t,
            pfx,
            chassis_x=97.0,
            y_top=124.0,
            y_bot=388.0,
            protrude_w=32.0,
        )
    )

    # Oversized hero TP-7 reel overlapping the stem bus cleanly
    lines.extend(_svg_tp7_reel(t, pfx, cx=231.0, cy=256.0, radius=132.0))
    return lines


# ---------------------------------------------------------------------------
# Concept 3: reel_s7_hybrid — Articulated Rocker + 60-Tick Reel + S // 7 Core
# ---------------------------------------------------------------------------


def _svg_reel_s7_hybrid(t: dict[str, str], pfx: str) -> list[str]:
    lines = _svg_outer_plate(t, pfx, add_screws=True)

    # Left-side bezel flange holding the articulated rocker
    lines.append(
        f'<rect x="102" y="114" width="120" height="284" rx="30" '
        f'fill="url(#{pfx}body_grad)" stroke="{t["body_border"]}" stroke-width="2.4" />'
    )
    lines.extend(
        _svg_side_rocker(
            t,
            pfx,
            chassis_x=104.0,
            y_top=144.0,
            y_bot=368.0,
            protrude_w=48.0,
            with_arrows=True,
        )
    )

    # Main circular encoder/reel housing (cx=284, cy=256, r=182)
    cx, cy = 284.0, 256.0
    lines.append(
        f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="182" fill="url(#{pfx}body_grad)" '
        f'stroke="{t["body_border"]}" stroke-width="2.6" />'
    )

    # 60 precision TE encoder tick marks around outer perimeter
    for deg in range(0, 360, 6):
        is_major = deg % 30 == 0
        is_index = deg in (270, 330)
        r_a = 156.0 if is_major else 162.0
        r_b = 171.0
        x1, y1 = _polar(cx, cy, r_a, float(deg))
        x2, y2 = _polar(cx, cy, r_b, float(deg))
        col = t["orange"] if is_index else t["ink_muted"]
        sw = 3.0 if is_index else (2.2 if is_major else 1.2)
        lines.append(
            f'<line x1="{x1:.2f}" y1="{y1:.2f}" x2="{x2:.2f}" y2="{y2:.2f}" '
            f'stroke="{col}" stroke-width="{sw:.1f}" stroke-linecap="round" />'
        )

    # Dark well + brushed outer reel rim
    lines.append(
        f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="150" fill="{t["reel_well"]}" />'
    )
    lines.append(
        f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="144" fill="url(#{pfx}reel_grad)" '
        f'stroke="{t["body_border"]}" stroke-width="1.6" />'
    )

    # 3 outer reel ring cutouts between r=108 and r=138 (leaving solid spokes at -30,+90,-150)
    for center_deg in (-90.0, 30.0, 150.0):
        d = _svg_annular_sector(cx, cy, 108.0, 138.0, center_deg - 24.0, center_deg + 24.0)
        lines.append(
            f'<path d="{d}" fill="{t["reel_well"]}" stroke="{t["body_border"]}" '
            f'stroke-width="1.4" />'
        )

    # -30 deg International Orange radial index wedge on the machined reel rim
    ix1, iy1 = _polar(cx, cy, 104.0, -30.0)
    ix2, iy2 = _polar(cx, cy, 141.0, -30.0)
    lines.append(
        f'<line x1="{ix1:.2f}" y1="{iy1:.2f}" x2="{ix2:.2f}" y2="{iy2:.2f}" '
        f'stroke="{t["orange"]}" stroke-width="12" stroke-linecap="round" />'
    )

    # Dark OLED hub enclosing geometric Swiss S // 7 (cx=284, cy=256, r=96)
    lines.append(
        f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="98" fill="{t["oled_bg"]}" '
        f'stroke="{t["oled_border"]}" stroke-width="3" />'
    )
    lines.append(
        f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="91" fill="none" '
        f'stroke="{t["oled_dim"]}" stroke-width="1.2" />'
    )

    # Unmistakable curved Swiss geometric "S" (zero square "5" corners!)
    s_path = (
        "M 262 227 "
        "C 262 213, 224 213, 224 231 "
        "C 224 251, 264 255, 264 277 "
        "C 264 297, 222 297, 222 281"
    )
    lines.append(
        f'<path d="{s_path}" fill="none" stroke="{t["oled_text"]}" '
        f'stroke-width="13" stroke-linecap="round" stroke-linejoin="round" />'
    )

    # Tilted TE Orange "//" divider slashes
    for dx in (-5.0, 5.0):
        lines.append(
            f'<line x1="{280 + dx:.1f}" y1="296" x2="{292 + dx:.1f}" y2="216" '
            f'stroke="{t["orange"]}" stroke-width="5.2" stroke-linecap="round" />'
        )

    # Bold segmented 6-bar "7" (orange top bar + 5 stepped track bars)
    lines.append(
        f'<rect x="303" y="216" width="48" height="12" rx="5" fill="{t["orange"]}" />'
    )
    stem_bars = (
        (331, 232, 18, 9, True),
        (325, 245, 18, 9, True),
        (319, 258, 18, 9, True),
        (313, 271, 18, 9, False),
        (307, 284, 18, 9, True),
    )
    for bx, by, bw, bh, active in stem_bars:
        fill = t["oled_text"] if active else t["oled_dim"]
        lines.append(
            f'<rect x="{bx}" y="{by}" width="{bw}" height="{bh}" rx="4" fill="{fill}" />'
        )
    return lines


# ---------------------------------------------------------------------------
# Concept 4: tp7_blueprint — TE Packaging / CAD Spec Diagram
# ---------------------------------------------------------------------------


def _svg_tp7_blueprint(t: dict[str, str], pfx: str) -> list[str]:
    lines = _svg_outer_plate(t, pfx, add_screws=False)
    font = _mono_svg_font_attr()

    # Subtle CAD dot grid inside squircle
    for gx in range(72, 456, 36):
        for gy in range(72, 456, 36):
            lines.append(f'<circle cx="{gx}" cy="{gy}" r="1.5" fill="{t["grid"]}" />')

    # Top-right TE spec callout (clear of chassis top jacks)
    lines.append(
        f'<rect x="378" y="68" width="76" height="28" rx="6" fill="{t["key_face"]}" '
        f'stroke="{t["key_border"]}" stroke-width="1.6" />'
    )
    lines.append(
        f'<text x="416" y="87" text-anchor="middle" fill="{t["ink"]}" font-family="{font}" '
        f'font-size="16" font-weight="800" letter-spacing="1">S-07</text>'
    )

    # Left orange bidirectional scrub motion arc + arrowheads next to rocker
    arc_d = "M 64 166 Q 42 238 64 310"
    lines.append(
        f'<path d="{arc_d}" fill="none" stroke="{t["orange"]}" '
        f'stroke-width="3.6" stroke-linecap="round" />'
    )
    lines.append(f'<polygon points="68,158 55,168 69,174" fill="{t["orange"]}" />')
    lines.append(f'<polygon points="68,318 55,308 69,302" fill="{t["orange"]}" />')

    # Wireframe protruding left rocker paddle
    rocker_d = "M 118 156 L 80 170 L 76 238 L 80 306 L 118 320"
    lines.append(
        f'<path d="{rocker_d}" fill="none" stroke="{t["ink"]}" '
        f'stroke-width="4.5" stroke-linejoin="round" stroke-linecap="round" />'
    )
    lines.append(
        f'<line x1="78" y1="238" x2="116" y2="238" stroke="{t["orange"]}" '
        f'stroke-width="3.2" stroke-linecap="round" />'
    )

    # Main TP-7 CAD wireframe chassis (x=118, y=72, w=224, h=368, rx=20)
    lines.append(
        f'<rect x="118" y="72" width="224" height="368" rx="20" fill="none" '
        f'stroke="{t["ink"]}" stroke-width="5" />'
    )
    # Top 3.5mm jack pins
    for jx in (272, 298, 322):
        lines.append(
            f'<rect x="{jx}" y="61" width="12" height="11" rx="2" fill="none" '
            f'stroke="{t["ink"]}" stroke-width="3" />'
        )

    # Transport buttons wireframe (solid orange REC, outline PLAY, outline STOP)
    lines.append(f'<circle cx="152" cy="112" r="11" fill="{t["orange"]}" />')
    lines.append(
        f'<rect x="138" y="132" width="28" height="20" rx="5" fill="none" '
        f'stroke="{t["ink"]}" stroke-width="3" />'
    )
    lines.append(f'<polygon points="148,137 158,142 148,147" fill="{t["ink"]}" />')
    lines.append(
        f'<rect x="138" y="158" width="28" height="18" rx="5" fill="none" '
        f'stroke="{t["ink"]}" stroke-width="3" />'
    )

    # Compact CAD OLED badge (top-right inside chassis)
    lines.append(
        f'<rect x="178" y="96" width="144" height="80" rx="8" fill="{t["oled_bg"]}" '
        f'stroke="{t["ink"]}" stroke-width="3" />'
    )
    lines.append(
        f'<text x="250" y="132" text-anchor="middle" fill="{t["oled_text"]}" '
        f'font-family="{font}" font-size="22" font-weight="800">12 &#x2192; 6</text>'
    )
    # Micro 6 dots inside CAD OLED
    for idx, lvl in enumerate(_STEM_LEVELS):
        dx = 196 + idx * 21
        if lvl > 0:
            col = t["orange"] if idx == 0 else t["green"]
            lines.append(f'<circle cx="{dx}" cy="154" r="5" fill="{col}" />')
        else:
            lines.append(
                f'<circle cx="{dx}" cy="154" r="4.5" fill="none" '
                f'stroke="{t["oled_dim"]}" stroke-width="2" />'
            )

    # Calibrated CAD motorized reel (cx=230, cy=318, r=92)
    rcx, rcy, rr = 230.0, 318.0, 92.0
    lines.append(
        f'<circle cx="{rcx}" cy="{rcy}" r="{rr}" fill="none" '
        f'stroke="{t["ink"]}" stroke-width="4.5" />'
    )
    for center_deg in (-90.0, 30.0, 150.0):
        d = _svg_annular_sector(rcx, rcy, 34.0, 70.0, center_deg - 24.0, center_deg + 24.0)
        lines.append(
            f'<path d="{d}" fill="none" stroke="{t["ink"]}" stroke-width="3.2" '
            f'stroke-linejoin="round" />'
        )
    ix1, iy1 = _polar(rcx, rcy, 36.0, -30.0)
    ix2, iy2 = _polar(rcx, rcy, 83.0, -30.0)
    lines.append(
        f'<line x1="{ix1:.2f}" y1="{iy1:.2f}" x2="{ix2:.2f}" y2="{iy2:.2f}" '
        f'stroke="{t["orange"]}" stroke-width="9" stroke-linecap="round" />'
    )
    lines.append(
        f'<circle cx="{rcx}" cy="{rcy}" r="22" fill="none" '
        f'stroke="{t["ink"]}" stroke-width="3.5" />'
    )
    lines.append(f'<circle cx="{rcx}" cy="{rcy}" r="6" fill="{t["ink"]}" />')

    # Right 6 stereo trace outputs from TP-7 bus
    lines.append(
        f'<line x1="342" y1="158" x2="366" y2="158" stroke="{t["ink"]}" stroke-width="3.5" />'
    )
    lines.append(
        f'<line x1="366" y1="138" x2="366" y2="398" stroke="{t["ink"]}" stroke-width="3.5" />'
    )
    for idx, lvl in enumerate(_STEM_LEVELS):
        ty = 138 + idx * 52
        active = lvl > 0
        col = t["orange"] if idx == 0 else (t["ink"] if active else t["ink_muted"])
        dash = "" if active else ' stroke-dasharray="5 5"'
        lines.append(
            f'<line x1="366" y1="{ty}" x2="404" y2="{ty}" stroke="{col}" '
            f'stroke-width="3.2"{dash} />'
        )
        fill_col = col if active else "none"
        lines.append(
            f'<rect x="404" y="{ty - 11}" width="46" height="22" rx="6" fill="{fill_col}" '
            f'stroke="{col}" stroke-width="2.5"{dash} />'
        )
        txt_col = "#FFFFFF" if idx == 0 else (t["bg_plate"] if active else t["ink_muted"])
        lines.append(
            f'<text x="427" y="{ty + 4}" text-anchor="middle" fill="{txt_col}" '
            f'font-family="{font}" font-size="12" font-weight="800">'
            f'{_STEM_LABELS[idx]}</text>'
        )
    return lines


def _svg_concept_elements(
    t: dict[str, str], concept: str, id_prefix: str
) -> list[str]:
    """Dispatch SVG element creation for a validated concept name."""
    if concept == "tp7_chassis":
        return _svg_tp7_chassis(t, id_prefix)
    if concept == "reel_rocker_split":
        return _svg_reel_rocker_split(t, id_prefix)
    if concept == "reel_s7_hybrid":
        return _svg_reel_s7_hybrid(t, id_prefix)
    return _svg_tp7_blueprint(t, id_prefix)


def _svg_shared_defs(t: dict[str, str], pfx: str) -> str:
    """Return reusable linear gradients scoped by ``pfx``."""
    return (
        f'<linearGradient id="{pfx}plate_grad" x1="0%" y1="0%" x2="0%" y2="100%">'
        f'<stop offset="0%" stop-color="{t["plate_hi"]}" />'
        f'<stop offset="100%" stop-color="{t["bg_plate"]}" />'
        f"</linearGradient>"
        f'<linearGradient id="{pfx}body_grad" x1="0%" y1="0%" x2="0%" y2="100%">'
        f'<stop offset="0%" stop-color="{t["body_top"]}" />'
        f'<stop offset="100%" stop-color="{t["body_bot"]}" />'
        f"</linearGradient>"
        f'<linearGradient id="{pfx}reel_grad" x1="15%" y1="10%" x2="85%" y2="90%">'
        f'<stop offset="0%" stop-color="{t["reel_metal_hi"]}" />'
        f'<stop offset="50%" stop-color="{t["reel_metal_mid"]}" />'
        f'<stop offset="100%" stop-color="{t["reel_metal_lo"]}" />'
        f"</linearGradient>"
        f'<linearGradient id="{pfx}rocker_grad" x1="0%" y1="0%" x2="100%" y2="100%">'
        f'<stop offset="0%" stop-color="{t["rocker_hi"]}" />'
        f'<stop offset="100%" stop-color="{t["rocker_lo"]}" />'
        f"</linearGradient>"
        f'<linearGradient id="{pfx}lever_grad" x1="0%" y1="0%" x2="0%" y2="100%">'
        f'<stop offset="0%" stop-color="{t["rocker_hi"]}" />'
        f'<stop offset="48%" stop-color="{t["reel_metal_mid"]}" />'
        f'<stop offset="52%" stop-color="{t["rocker_lo"]}" />'
        f'<stop offset="100%" stop-color="{t["reel_metal_lo"]}" />'
        f"</linearGradient>"
    )


def build_app_icon_svg(
    theme: str | FieldPalette = "white",
    concept: str = DEFAULT_ICON_CONCEPT,
    size: int = 512,
) -> str:
    """Build a standalone square SVG app icon for the requested Field theme and concept."""
    _, t = _tokens_for(theme)
    c = _normalize_concept(concept)
    body = "\n  ".join(_svg_concept_elements(t, c, "ic_"))
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" '
        f'viewBox="0 0 512 512" role="img" '
        f'aria-label="StlipSeven {xml_escape(c)} app icon">\n'
        f"  <defs>\n    {_svg_shared_defs(t, 'ic_')}\n  </defs>\n"
        f"  {body}\n"
        f"</svg>\n"
    )


def build_logo_svg(
    theme: str | FieldPalette = "white",
    concept: str = DEFAULT_ICON_CONCEPT,
    width: int = 920,
    height: int = 220,
) -> str:
    """Build a horizontal StlipSeven Field logo banner SVG adapted to the chosen concept."""
    _, t = _tokens_for(theme)
    c = _normalize_concept(concept)
    font = _mono_svg_font_attr()
    use_lowercase = c in {"reel_rocker_split", "tp7_blueprint"}
    brand = "stlipseven" if use_lowercase else "STLIPSEVEN"
    field_tag = "field" if use_lowercase else "FIELD"

    icon_scale = 164.0 / 512.0
    icon_elements = "\n    ".join(_svg_concept_elements(t, c, "lg_"))

    # 6 stereo bars inside OLED box (x=250..338, y=124..170)
    bars_svg: list[str] = []
    for idx, lvl in enumerate(_STEM_LEVELS):
        bx = 250 + idx * 14
        bars_svg.append(
            f'<rect x="{bx}" y="124" width="10" height="46" rx="2.5" fill="{t["oled_dim"]}" />'
        )
        if lvl > 0:
            fh = round(40 * lvl)
            fy = 167 - fh
            col = t["orange"] if idx == 0 else (t["amber"] if lvl > 0.9 else t["green"])
            bars_svg.append(
                f'<rect x="{bx + 2}" y="{fy}" width="6" height="{fh}" rx="1.5" '
                f'fill="{col}" />'
            )

    screws = []
    for sx, sy in ((32, 32), (888, 32), (32, 188), (888, 188)):
        screws.append(f'<circle cx="{sx}" cy="{sy}" r="3.5" fill="{t["screw"]}" />')

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 920 220" role="img" '
        f'aria-label="StlipSeven Field horizontal banner ({xml_escape(c)})">\n'
        f"  <defs>\n    {_svg_shared_defs(t, 'lg_')}\n  </defs>\n"
        f'  <rect x="6" y="6" width="908" height="208" rx="28" '
        f'fill="url(#lg_plate_grad)" stroke="{t["plate_border"]}" stroke-width="2.5" />\n'
        f'  <rect x="12" y="12" width="896" height="196" rx="23" fill="none" '
        f'stroke="{t["plate_hi"]}" stroke-opacity="0.55" stroke-width="1.2" />\n'
        f"  {'  '.join(screws)}\n"
        f'  <g transform="translate(44, 28) scale({icon_scale:.6f})">\n'
        f"    {icon_elements}\n"
        f"  </g>\n"
        f'  <text x="232" y="80" fill="{t["ink"]}" font-family="{font}" '
        f'font-size="36" font-weight="800" letter-spacing="1">'
        f"{brand}"
        f'<tspan fill="{t["orange"]}"> // </tspan>'
        f'<tspan font-size="22" font-weight="700" fill="{t["ink_muted"]}">'
        f"{field_tag}</tspan></text>\n"
        f'  <rect x="740" y="48" width="136" height="32" rx="8" fill="{t["key_face"]}" '
        f'stroke="{t["key_border"]}" stroke-width="1.4" />\n'
        f'  <text x="808" y="69" text-anchor="middle" fill="{t["ink"]}" font-family="{font}" '
        f'font-size="13" font-weight="800" letter-spacing="1">TP-7 &#x2192; DAW</text>\n'
        f'  <rect x="232" y="106" width="644" height="84" rx="14" fill="{t["oled_bg"]}" '
        f'stroke="{t["oled_border"]}" stroke-width="2" />\n'
        f"  {'  '.join(bars_svg)}\n"
        f'  <text x="352" y="140" fill="{t["oled_text"]}" font-family="{font}" '
        f'font-size="15" font-weight="700" letter-spacing="0.8">'
        f"12CH/6CH TP-7 WAV &#x2192; ACTIVE STEREO STEMS</text>\n"
        f'  <text x="352" y="166" fill="{t["green"]}" font-family="{font}" '
        f'font-size="12.5" font-weight="700" letter-spacing="0.6">'
        f"ABLETON LIVE .ALS // APPLE LOGIC PRO .LOGICX</text>\n"
        f"</svg>\n"
    )


# ---------------------------------------------------------------------------
# Lazy PyQt6 QPainter renderers (0 top-level PyQt6 imports)
# ---------------------------------------------------------------------------


def _qt_mods() -> tuple[Any, Any]:
    from PyQt6 import QtCore, QtGui

    return QtCore, QtGui


def _qt_paint_tp7_reel(
    painter: Any,
    t: dict[str, str],
    cx: float,
    cy: float,
    radius: float,
    cutout_fill: str | None = None,
) -> None:
    QtCore, QtGui = _qt_mods()
    well_col = QtGui.QColor(cutout_fill or t["reel_well"])
    border_col = QtGui.QColor(t["body_border"])
    orange_col = QtGui.QColor(t["orange"])

    # Recessed well
    painter.setPen(QtGui.QPen(border_col, 1.8))
    painter.setBrush(well_col)
    painter.drawEllipse(QtCore.QPointF(cx, cy), radius + 7.0, radius + 7.0)

    # Brushed metal conical gradient
    conical = QtGui.QConicalGradient(cx, cy, 35.0)
    conical.setColorAt(0.0, QtGui.QColor(t["reel_metal_hi"]))
    conical.setColorAt(0.25, QtGui.QColor(t["reel_metal_mid"]))
    conical.setColorAt(0.50, QtGui.QColor(t["reel_metal_lo"]))
    conical.setColorAt(0.75, QtGui.QColor(t["reel_metal_hi"]))
    conical.setColorAt(1.0, QtGui.QColor(t["reel_metal_mid"]))
    painter.setPen(QtGui.QPen(border_col, 1.6))
    painter.setBrush(QtGui.QBrush(conical))
    painter.drawEllipse(QtCore.QPointF(cx, cy), radius, radius)

    # Turning grooves
    groove_col = QtGui.QColor(t["reel_groove"])
    groove_col.setAlpha(115)
    painter.setPen(QtGui.QPen(groove_col, 1.3))
    painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
    for frac in (0.91, 0.83, 0.34):
        painter.drawEllipse(QtCore.QPointF(cx, cy), radius * frac, radius * frac)

    # 3 annular sector cutouts (-90, +30, +150 deg)
    r_in = radius * 0.38
    r_out = radius * 0.77
    out_rect = QtCore.QRectF(cx - r_out, cy - r_out, 2.0 * r_out, 2.0 * r_out)
    in_rect = QtCore.QRectF(cx - r_in, cy - r_in, 2.0 * r_in, 2.0 * r_in)
    painter.setPen(QtGui.QPen(border_col, 1.5))
    painter.setBrush(well_col)
    for center_deg in (-90.0, 30.0, 150.0):
        start_deg = center_deg - 26.0
        end_deg = center_deg + 26.0
        span = end_deg - start_deg
        sx, sy = _polar(cx, cy, r_out, start_deg)
        ex_in, ey_in = _polar(cx, cy, r_in, end_deg)
        path = QtGui.QPainterPath()
        path.moveTo(sx, sy)
        path.arcTo(out_rect, -start_deg, -span)
        path.lineTo(ex_in, ey_in)
        path.arcTo(in_rect, -end_deg, span)
        path.closeSubpath()
        painter.drawPath(path)

    # -30 deg International Orange spoke stripe
    ix1, iy1 = _polar(cx, cy, radius * 0.40, -30.0)
    ix2, iy2 = _polar(cx, cy, radius * 0.89, -30.0)
    stripe_pen = QtGui.QPen(orange_col, max(7.0, radius * 0.13))
    stripe_pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
    painter.setPen(stripe_pen)
    painter.drawLine(QtCore.QPointF(ix1, iy1), QtCore.QPointF(ix2, iy2))

    # Central spindle hub
    hub_grad = QtGui.QLinearGradient(cx - 20, cy - 20, cx + 20, cy + 20)
    hub_grad.setColorAt(0.0, QtGui.QColor(t["rocker_hi"]))
    hub_grad.setColorAt(1.0, QtGui.QColor(t["rocker_lo"]))
    painter.setPen(QtGui.QPen(border_col, 1.8))
    painter.setBrush(QtGui.QBrush(hub_grad))
    painter.drawEllipse(QtCore.QPointF(cx, cy), radius * 0.23, radius * 0.23)
    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    painter.setBrush(well_col)
    painter.drawEllipse(QtCore.QPointF(cx, cy), radius * 0.085, radius * 0.085)


def _qt_paint_rocker(
    painter: Any,
    t: dict[str, str],
    chassis_x: float,
    y_top: float,
    y_bot: float,
    protrude_w: float,
    with_arrows: bool = False,
) -> None:
    del with_arrows
    QtCore, QtGui = _qt_mods()
    mid_y = (y_top + y_bot) * 0.5
    eff_protrude = min(protrude_w, 32.0)
    gap = 6.0
    bar_w = max(18.0, eff_protrude - gap)
    outer_x = chassis_x - eff_protrude

    # Compact dark pivot neck bridging chassis wall to lever
    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    painter.setBrush(QtGui.QColor(t["rocker_slot"]))
    painter.drawRoundedRect(
        QtCore.QRectF(chassis_x - gap - 2.0, mid_y - 24.0, gap + 4.0, 48.0), 3.0, 3.0
    )

    # Straight-sided machined aluminum lever with subtle two-plane vertical shading
    l_grad = QtGui.QLinearGradient(outer_x, y_top, outer_x, y_bot)
    l_grad.setColorAt(0.0, QtGui.QColor(t["rocker_hi"]))
    l_grad.setColorAt(0.48, QtGui.QColor(t["reel_metal_mid"]))
    l_grad.setColorAt(0.52, QtGui.QColor(t["rocker_lo"]))
    l_grad.setColorAt(1.0, QtGui.QColor(t["reel_metal_lo"]))
    painter.setPen(QtGui.QPen(QtGui.QColor(t["body_border"]), 1.8))
    painter.setBrush(QtGui.QBrush(l_grad))
    painter.drawRoundedRect(
        QtCore.QRectF(outer_x, y_top, bar_w, y_bot - y_top), 6.0, 6.0
    )

    # Understated fulcrum inflection hairline at mid_y
    groove_col = QtGui.QColor(t["reel_groove"])
    groove_col.setAlpha(165)
    h_pen = QtGui.QPen(groove_col, 1.2)
    h_pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
    painter.setPen(h_pen)
    painter.drawLine(
        QtCore.QPointF(outer_x + 2.5, mid_y),
        QtCore.QPointF(outer_x + bar_w - 2.5, mid_y),
    )

    # Thin outer edge catchlight bevel
    edge_col = QtGui.QColor(t["plate_hi"])
    edge_col.setAlpha(140)
    e_pen = QtGui.QPen(edge_col, 1.2)
    e_pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
    painter.setPen(e_pen)
    painter.drawLine(
        QtCore.QPointF(outer_x + 3.0, y_top + 6.0),
        QtCore.QPointF(outer_x + 3.0, y_bot - 6.0),
    )


def _qt_paint_outer_plate(painter: Any, t: dict[str, str], add_screws: bool = False) -> None:
    QtCore, QtGui = _qt_mods()
    p_grad = QtGui.QLinearGradient(0, 24, 0, 488)
    p_grad.setColorAt(0.0, QtGui.QColor(t["plate_hi"]))
    p_grad.setColorAt(1.0, QtGui.QColor(t["bg_plate"]))
    painter.setPen(QtGui.QPen(QtGui.QColor(t["plate_border"]), 3.0))
    painter.setBrush(QtGui.QBrush(p_grad))
    painter.drawRoundedRect(QtCore.QRectF(24.0, 24.0, 464.0, 464.0), 104.0, 104.0)

    hi_col = QtGui.QColor(t["plate_hi"])
    hi_col.setAlpha(150)
    painter.setPen(QtGui.QPen(hi_col, 1.5))
    painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
    painter.drawRoundedRect(QtCore.QRectF(30.0, 30.0, 452.0, 452.0), 98.0, 98.0)

    if add_screws:
        s_pen = QtGui.QPen(QtGui.QColor(t["screw"]), 2.0)
        s_pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
        painter.setPen(s_pen)
        for sx, sy in ((76.0, 76.0), (436.0, 76.0), (76.0, 436.0), (436.0, 436.0)):
            painter.drawEllipse(QtCore.QPointF(sx, sy), 6.0, 6.0)
            painter.drawLine(QtCore.QPointF(sx - 3.0, sy - 3.0), QtCore.QPointF(sx + 3.0, sy + 3.0))


def _qt_mono_font(point_size: float, bold: bool = True) -> Any:
    _, QtGui = _qt_mods()
    from .widgets import ensure_field_fonts_loaded

    ensure_field_fonts_loaded()
    available = set(QtGui.QFontDatabase.families())
    candidates = (
        "SF Mono",
        "Space Mono",
        "DM Mono",
        "IBM Plex Mono",
        "Roboto Mono",
        "Menlo",
        "Monaco",
        "Consolas",
        "DejaVu Sans Mono",
        "Courier New",
    )
    chosen = next((name for name in candidates if name in available), None)
    if chosen:
        f = QtGui.QFont(chosen)
    else:
        f = QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont)
    f.setFixedPitch(True)
    f.setPixelSize(max(1, int(round(point_size))))
    f.setWeight(
        QtGui.QFont.Weight.Bold if bold else QtGui.QFont.Weight.Medium
    )
    return f


def _qt_paint_tp7_chassis(painter: Any, t: dict[str, str]) -> None:
    QtCore, QtGui = _qt_mods()
    _qt_paint_outer_plate(painter, t, add_screws=False)

    # Drop shadow
    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    painter.setBrush(QtGui.QColor(0, 0, 0, 40))
    painter.drawRoundedRect(QtCore.QRectF(132.0, 72.0, 286.0, 390.0), 24.0, 24.0)

    # Top-edge 3.5mm jacks
    painter.setPen(QtGui.QPen(QtGui.QColor(t["body_border"]), 1.6))
    painter.setBrush(QtGui.QColor(t["rocker_lo"]))
    for jx in (322.0, 354.0, 386.0):
        painter.drawRoundedRect(QtCore.QRectF(jx, 53.0, 16.0, 12.0), 3.0, 3.0)

    # Left side rocker
    _qt_paint_rocker(painter, t, chassis_x=130.0, y_top=144.0, y_bot=332.0, protrude_w=46.0)

    # TP-7 anodized body
    b_grad = QtGui.QLinearGradient(130.0, 64.0, 130.0, 452.0)
    b_grad.setColorAt(0.0, QtGui.QColor(t["body_top"]))
    b_grad.setColorAt(1.0, QtGui.QColor(t["body_bot"]))
    painter.setPen(QtGui.QPen(QtGui.QColor(t["body_border"]), 2.6))
    painter.setBrush(QtGui.QBrush(b_grad))
    painter.drawRoundedRect(QtCore.QRectF(130.0, 64.0, 286.0, 388.0), 22.0, 22.0)

    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    painter.setBrush(QtGui.QColor(t["screw"]))
    for sx, sy in ((146.0, 80.0), (400.0, 80.0), (146.0, 436.0), (400.0, 436.0)):
        painter.drawEllipse(QtCore.QPointF(sx, sy), 3.5, 3.5)

    # REC / PLAY / STOP keys
    k_pen = QtGui.QPen(QtGui.QColor(t["key_border"]), 1.6)
    k_fill = QtGui.QColor(t["key_face"])
    ink_col = QtGui.QColor(t["ink"])
    orange_col = QtGui.QColor(t["orange"])

    painter.setPen(k_pen)
    painter.setBrush(k_fill)
    painter.drawRoundedRect(QtCore.QRectF(150.0, 88.0, 44.0, 30.0), 8.0, 8.0)
    painter.drawRoundedRect(QtCore.QRectF(150.0, 124.0, 44.0, 26.0), 7.0, 7.0)
    painter.drawRoundedRect(QtCore.QRectF(150.0, 156.0, 44.0, 24.0), 7.0, 7.0)

    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    painter.setBrush(orange_col)
    painter.drawEllipse(QtCore.QPointF(172.0, 103.0), 8.0, 8.0)
    painter.setBrush(ink_col)
    painter.drawPolygon(
        QtGui.QPolygonF(
            [
                QtCore.QPointF(168.0, 131.0),
                QtCore.QPointF(180.0, 137.0),
                QtCore.QPointF(168.0, 143.0),
            ]
        )
    )
    painter.drawRoundedRect(QtCore.QRectF(167.0, 163.0, 10.0, 10.0), 2.0, 2.0)

    # Dark OLED bay
    painter.setPen(QtGui.QPen(QtGui.QColor(t["oled_border"]), 2.0))
    painter.setBrush(QtGui.QColor(t["oled_bg"]))
    painter.drawRoundedRect(QtCore.QRectF(204.0, 86.0, 194.0, 96.0), 10.0, 10.0)

    painter.setPen(QtGui.QColor(t["oled_text"]))
    painter.setFont(_qt_mono_font(20.0, bold=True))
    painter.drawText(
        QtCore.QRectF(218.0, 92.0, 110.0, 28.0),
        QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
        "S // 07",
    )

    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    painter.setBrush(orange_col)
    painter.drawRoundedRect(QtCore.QRectF(328.0, 94.0, 56.0, 20.0), 5.0, 5.0)
    painter.setPen(QtGui.QColor("#FFFFFF"))
    painter.setFont(_qt_mono_font(12.5, bold=True))
    painter.drawText(
        QtCore.QRectF(328.0, 94.0, 56.0, 20.0),
        QtCore.Qt.AlignmentFlag.AlignCenter,
        "12→6",
    )

    # 6 stereo bars
    for idx, lvl in enumerate(_STEM_LEVELS):
        bx = 218.0 + idx * 28.0
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(QtGui.QColor(t["oled_dim"]))
        painter.drawRoundedRect(QtCore.QRectF(bx, 126.0, 20.0, 44.0), 4.0, 4.0)
        if lvl > 0:
            fh = round(38.0 * lvl)
            fy = 167.0 - fh
            col = t["orange"] if idx == 0 else (t["amber"] if lvl > 0.9 else t["green"])
            painter.setBrush(QtGui.QColor(col))
            painter.drawRoundedRect(QtCore.QRectF(bx + 3.0, fy, 14.0, fh), 2.5, 2.5)
        else:
            mute_pen = QtGui.QPen(QtGui.QColor("#6A707C"), 2.0)
            mute_pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
            painter.setPen(mute_pen)
            painter.drawLine(QtCore.QPointF(bx + 4.0, 148.0), QtCore.QPointF(bx + 16.0, 148.0))

    # Lower motorized TP-7 reel
    _qt_paint_tp7_reel(painter, t, cx=273.0, cy=318.0, radius=112.0)


def _qt_paint_reel_rocker_split(painter: Any, t: dict[str, str]) -> None:
    QtCore, QtGui = _qt_mods()
    _qt_paint_outer_plate(painter, t, add_screws=True)

    # Right 6 stereo output bays (centered horizontally at x=65..447)
    for idx, lvl in enumerate(_STEM_LEVELS):
        ry = 114.0 + idx * 48.0
        painter.setPen(QtGui.QPen(QtGui.QColor(t["oled_border"]), 1.6))
        painter.setBrush(QtGui.QColor(t["oled_bg"]))
        painter.drawRoundedRect(QtCore.QRectF(257.0, ry, 190.0, 36.0), 10.0, 10.0)
        if lvl > 0:
            fill_w = round(102.0 * lvl)
            col_hex = t["orange"] if idx == 0 else (t["amber"] if lvl > 0.9 else t["green"])
            col_main = QtGui.QColor(col_hex)
            col_sub = QtGui.QColor(col_hex)
            col_sub.setAlpha(210)
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(col_main)
            painter.drawRoundedRect(QtCore.QRectF(323.0, ry + 9.0, fill_w, 8.0), 4.0, 4.0)
            painter.setBrush(col_sub)
            painter.drawRoundedRect(
                QtCore.QRectF(323.0, ry + 20.0, max(28.0, fill_w - 8.0), 7.0), 3.5, 3.5
            )
            dot_col = QtGui.QColor(t["orange"] if idx == 0 else t["green"])
            painter.setBrush(dot_col)
            painter.drawEllipse(QtCore.QPointF(432.0, ry + 18.0), 4.5, 4.5)
        else:
            dash_pen = QtGui.QPen(QtGui.QColor(t["oled_dim"]), 2.0, QtCore.Qt.PenStyle.DashLine)
            painter.setPen(dash_pen)
            painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(QtCore.QRectF(323.0, ry + 11.0, 92.0, 14.0), 5.0, 5.0)
            painter.setPen(QtGui.QPen(QtGui.QColor(t["ink_muted"]), 1.8))
            painter.drawEllipse(QtCore.QPointF(432.0, ry + 18.0), 4.0, 4.0)

    painter.setPen(QtGui.QColor(t["ink"]))
    painter.setFont(_qt_mono_font(19.0, bold=True))
    painter.drawText(
        QtCore.QRectF(280.0, 76.0, 138.0, 28.0),
        QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter,
        "S // 07",
    )

    # Vertical rocker mount bridge
    b_grad = QtGui.QLinearGradient(97.0, 96.0, 97.0, 416.0)
    b_grad.setColorAt(0.0, QtGui.QColor(t["body_top"]))
    b_grad.setColorAt(1.0, QtGui.QColor(t["body_bot"]))
    painter.setPen(QtGui.QPen(QtGui.QColor(t["body_border"]), 2.2))
    painter.setBrush(QtGui.QBrush(b_grad))
    painter.drawRoundedRect(QtCore.QRectF(97.0, 96.0, 142.0, 320.0), 28.0, 28.0)

    _qt_paint_rocker(painter, t, chassis_x=97.0, y_top=124.0, y_bot=388.0, protrude_w=32.0)
    _qt_paint_tp7_reel(painter, t, cx=231.0, cy=256.0, radius=132.0)


def _qt_paint_reel_s7_hybrid(painter: Any, t: dict[str, str]) -> None:
    QtCore, QtGui = _qt_mods()
    _qt_paint_outer_plate(painter, t, add_screws=True)

    b_grad = QtGui.QLinearGradient(102.0, 114.0, 102.0, 398.0)
    b_grad.setColorAt(0.0, QtGui.QColor(t["body_top"]))
    b_grad.setColorAt(1.0, QtGui.QColor(t["body_bot"]))
    painter.setPen(QtGui.QPen(QtGui.QColor(t["body_border"]), 2.4))
    painter.setBrush(QtGui.QBrush(b_grad))
    painter.drawRoundedRect(QtCore.QRectF(102.0, 114.0, 120.0, 284.0), 30.0, 30.0)

    _qt_paint_rocker(painter, t, chassis_x=104.0, y_top=144.0, y_bot=368.0, protrude_w=48.0)

    cx, cy = 284.0, 256.0
    h_grad = QtGui.QLinearGradient(cx, cy - 182.0, cx, cy + 182.0)
    h_grad.setColorAt(0.0, QtGui.QColor(t["body_top"]))
    h_grad.setColorAt(1.0, QtGui.QColor(t["body_bot"]))
    painter.setPen(QtGui.QPen(QtGui.QColor(t["body_border"]), 2.6))
    painter.setBrush(QtGui.QBrush(h_grad))
    painter.drawEllipse(QtCore.QPointF(cx, cy), 182.0, 182.0)

    # 60 encoder ticks
    orange_col = QtGui.QColor(t["orange"])
    muted_col = QtGui.QColor(t["ink_muted"])
    for deg in range(0, 360, 6):
        is_major = deg % 30 == 0
        is_index = deg in (270, 330)
        r_a = 156.0 if is_major else 162.0
        x1, y1 = _polar(cx, cy, r_a, float(deg))
        x2, y2 = _polar(cx, cy, 171.0, float(deg))
        pen = QtGui.QPen(
            orange_col if is_index else muted_col,
            3.0 if is_index else (2.2 if is_major else 1.2),
        )
        pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.drawLine(QtCore.QPointF(x1, y1), QtCore.QPointF(x2, y2))

    # Brushed reel flange
    well_col = QtGui.QColor(t["reel_well"])
    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    painter.setBrush(well_col)
    painter.drawEllipse(QtCore.QPointF(cx, cy), 150.0, 150.0)

    conical = QtGui.QConicalGradient(cx, cy, 35.0)
    conical.setColorAt(0.0, QtGui.QColor(t["reel_metal_hi"]))
    conical.setColorAt(0.25, QtGui.QColor(t["reel_metal_mid"]))
    conical.setColorAt(0.50, QtGui.QColor(t["reel_metal_lo"]))
    conical.setColorAt(0.75, QtGui.QColor(t["reel_metal_hi"]))
    conical.setColorAt(1.0, QtGui.QColor(t["reel_metal_mid"]))
    painter.setPen(QtGui.QPen(QtGui.QColor(t["body_border"]), 1.6))
    painter.setBrush(QtGui.QBrush(conical))
    painter.drawEllipse(QtCore.QPointF(cx, cy), 144.0, 144.0)

    out_rect = QtCore.QRectF(cx - 138.0, cy - 138.0, 276.0, 276.0)
    in_rect = QtCore.QRectF(cx - 108.0, cy - 108.0, 216.0, 216.0)
    painter.setBrush(well_col)
    for center_deg in (-90.0, 30.0, 150.0):
        start_deg = center_deg - 24.0
        end_deg = center_deg + 24.0
        span = end_deg - start_deg
        sx, sy = _polar(cx, cy, 138.0, start_deg)
        ex_in, ey_in = _polar(cx, cy, 108.0, end_deg)
        p = QtGui.QPainterPath()
        p.moveTo(sx, sy)
        p.arcTo(out_rect, -start_deg, -span)
        p.lineTo(ex_in, ey_in)
        p.arcTo(in_rect, -end_deg, span)
        p.closeSubpath()
        painter.drawPath(p)

    # -30 deg orange stripe on rim
    ix1, iy1 = _polar(cx, cy, 104.0, -30.0)
    ix2, iy2 = _polar(cx, cy, 141.0, -30.0)
    sp = QtGui.QPen(orange_col, 12.0)
    sp.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
    painter.setPen(sp)
    painter.drawLine(QtCore.QPointF(ix1, iy1), QtCore.QPointF(ix2, iy2))

    # Dark OLED hub for S // 7
    painter.setPen(QtGui.QPen(QtGui.QColor(t["oled_border"]), 3.0))
    painter.setBrush(QtGui.QColor(t["oled_bg"]))
    painter.drawEllipse(QtCore.QPointF(cx, cy), 98.0, 98.0)

    painter.setPen(QtGui.QPen(QtGui.QColor(t["oled_dim"]), 1.2))
    painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
    painter.drawEllipse(QtCore.QPointF(cx, cy), 91.0, 91.0)

    # Pure curved Swiss S
    s_path = QtGui.QPainterPath()
    s_path.moveTo(262.0, 227.0)
    s_path.cubicTo(262.0, 213.0, 224.0, 213.0, 224.0, 231.0)
    s_path.cubicTo(224.0, 251.0, 264.0, 255.0, 264.0, 277.0)
    s_path.cubicTo(264.0, 297.0, 222.0, 297.0, 222.0, 281.0)
    s_pen = QtGui.QPen(QtGui.QColor(t["oled_text"]), 13.0)
    s_pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
    s_pen.setJoinStyle(QtCore.Qt.PenJoinStyle.RoundJoin)
    painter.setPen(s_pen)
    painter.drawPath(s_path)

    # Slanted //
    sl_pen = QtGui.QPen(orange_col, 5.2)
    sl_pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
    painter.setPen(sl_pen)
    for dx in (-5.0, 5.0):
        painter.drawLine(QtCore.QPointF(280.0 + dx, 296.0), QtCore.QPointF(292.0 + dx, 216.0))

    # Segmented 6-bar 7
    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    painter.setBrush(orange_col)
    painter.drawRoundedRect(QtCore.QRectF(303.0, 216.0, 48.0, 12.0), 5.0, 5.0)
    oled_txt = QtGui.QColor(t["oled_text"])
    oled_dim = QtGui.QColor(t["oled_dim"])
    for bx, by, active in (
        (331.0, 232.0, True),
        (325.0, 245.0, True),
        (319.0, 258.0, True),
        (313.0, 271.0, False),
        (307.0, 284.0, True),
    ):
        painter.setBrush(oled_txt if active else oled_dim)
        painter.drawRoundedRect(QtCore.QRectF(bx, by, 18.0, 9.0), 4.0, 4.0)


def _qt_paint_tp7_blueprint(painter: Any, t: dict[str, str]) -> None:
    QtCore, QtGui = _qt_mods()
    _qt_paint_outer_plate(painter, t, add_screws=False)

    ink_col = QtGui.QColor(t["ink"])
    ink_muted = QtGui.QColor(t["ink_muted"])
    orange_col = QtGui.QColor(t["orange"])

    # CAD dot grid
    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    painter.setBrush(QtGui.QColor(t["grid"]))
    for gx in range(72, 456, 36):
        for gy in range(72, 456, 36):
            painter.drawEllipse(QtCore.QPointF(float(gx), float(gy)), 1.5, 1.5)

    painter.setPen(QtGui.QPen(QtGui.QColor(t["key_border"]), 1.6))
    painter.setBrush(QtGui.QColor(t["key_face"]))
    tag_rect = QtCore.QRectF(378.0, 68.0, 76.0, 28.0)
    painter.drawRoundedRect(tag_rect, 6.0, 6.0)
    painter.setPen(ink_col)
    painter.setFont(_qt_mono_font(16.0, bold=True))
    painter.drawText(tag_rect, QtCore.Qt.AlignmentFlag.AlignCenter, "S-07")

    # Bidirectional scrub motion arc
    arc_p = QtGui.QPainterPath()
    arc_p.moveTo(64.0, 166.0)
    arc_p.quadTo(42.0, 238.0, 64.0, 310.0)
    a_pen = QtGui.QPen(orange_col, 3.6)
    a_pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
    painter.setPen(a_pen)
    painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
    painter.drawPath(arc_p)
    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    painter.setBrush(orange_col)
    painter.drawPolygon(
        QtGui.QPolygonF(
            [QtCore.QPointF(68.0, 158.0), QtCore.QPointF(55.0, 168.0), QtCore.QPointF(69.0, 174.0)]
        )
    )
    painter.drawPolygon(
        QtGui.QPolygonF(
            [QtCore.QPointF(68.0, 318.0), QtCore.QPointF(55.0, 308.0), QtCore.QPointF(69.0, 302.0)]
        )
    )

    # Wireframe rocker
    rk_p = QtGui.QPainterPath()
    rk_p.moveTo(118.0, 156.0)
    rk_p.lineTo(80.0, 170.0)
    rk_p.lineTo(76.0, 238.0)
    rk_p.lineTo(80.0, 306.0)
    rk_p.lineTo(118.0, 320.0)
    rk_pen = QtGui.QPen(ink_col, 4.5)
    rk_pen.setJoinStyle(QtCore.Qt.PenJoinStyle.RoundJoin)
    rk_pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
    painter.setPen(rk_pen)
    painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
    painter.drawPath(rk_p)

    o_pen = QtGui.QPen(orange_col, 3.2)
    o_pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
    painter.setPen(o_pen)
    painter.drawLine(QtCore.QPointF(78.0, 238.0), QtCore.QPointF(116.0, 238.0))

    # Main TP-7 CAD chassis
    painter.setPen(QtGui.QPen(ink_col, 5.0))
    painter.drawRoundedRect(QtCore.QRectF(118.0, 72.0, 224.0, 368.0), 20.0, 20.0)

    painter.setPen(QtGui.QPen(ink_col, 3.0))
    for jx in (272.0, 298.0, 322.0):
        painter.drawRoundedRect(QtCore.QRectF(jx, 61.0, 12.0, 11.0), 2.0, 2.0)

    # REC / PLAY / STOP
    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    painter.setBrush(orange_col)
    painter.drawEllipse(QtCore.QPointF(152.0, 112.0), 11.0, 11.0)
    painter.setPen(QtGui.QPen(ink_col, 3.0))
    painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
    painter.drawRoundedRect(QtCore.QRectF(138.0, 132.0, 28.0, 20.0), 5.0, 5.0)
    painter.drawRoundedRect(QtCore.QRectF(138.0, 158.0, 28.0, 18.0), 5.0, 5.0)
    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    painter.setBrush(ink_col)
    painter.drawPolygon(
        QtGui.QPolygonF(
            [QtCore.QPointF(148.0, 137.0), QtCore.QPointF(158.0, 142.0), QtCore.QPointF(148.0, 147.0)]
        )
    )

    # CAD OLED
    painter.setPen(QtGui.QPen(ink_col, 3.0))
    painter.setBrush(QtGui.QColor(t["oled_bg"]))
    painter.drawRoundedRect(QtCore.QRectF(178.0, 96.0, 144.0, 80.0), 8.0, 8.0)
    painter.setPen(QtGui.QColor(t["oled_text"]))
    painter.setFont(_qt_mono_font(21.0, bold=True))
    painter.drawText(
        QtCore.QRectF(178.0, 106.0, 144.0, 32.0),
        QtCore.Qt.AlignmentFlag.AlignCenter,
        "12 → 6",
    )
    for idx, lvl in enumerate(_STEM_LEVELS):
        dx = 196.0 + idx * 21.0
        if lvl > 0:
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(orange_col if idx == 0 else QtGui.QColor(t["green"]))
            painter.drawEllipse(QtCore.QPointF(dx, 154.0), 5.0, 5.0)
        else:
            painter.setPen(QtGui.QPen(QtGui.QColor(t["oled_dim"]), 2.0))
            painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            painter.drawEllipse(QtCore.QPointF(dx, 154.0), 4.5, 4.5)

    # CAD calibrated reel
    rcx, rcy, rr = 230.0, 318.0, 92.0
    painter.setPen(QtGui.QPen(ink_col, 4.5))
    painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
    painter.drawEllipse(QtCore.QPointF(rcx, rcy), rr, rr)

    out_rect = QtCore.QRectF(rcx - 70.0, rcy - 70.0, 140.0, 140.0)
    in_rect = QtCore.QRectF(rcx - 34.0, rcy - 34.0, 68.0, 68.0)
    w_pen = QtGui.QPen(ink_col, 3.2)
    w_pen.setJoinStyle(QtCore.Qt.PenJoinStyle.RoundJoin)
    painter.setPen(w_pen)
    for center_deg in (-90.0, 30.0, 150.0):
        start_deg = center_deg - 24.0
        end_deg = center_deg + 24.0
        span = end_deg - start_deg
        sx, sy = _polar(rcx, rcy, 70.0, start_deg)
        ex_in, ey_in = _polar(rcx, rcy, 34.0, end_deg)
        p = QtGui.QPainterPath()
        p.moveTo(sx, sy)
        p.arcTo(out_rect, -start_deg, -span)
        p.lineTo(ex_in, ey_in)
        p.arcTo(in_rect, -end_deg, span)
        p.closeSubpath()
        painter.drawPath(p)

    ix1, iy1 = _polar(rcx, rcy, 36.0, -30.0)
    ix2, iy2 = _polar(rcx, rcy, 83.0, -30.0)
    s_pen = QtGui.QPen(orange_col, 9.0)
    s_pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
    painter.setPen(s_pen)
    painter.drawLine(QtCore.QPointF(ix1, iy1), QtCore.QPointF(ix2, iy2))

    painter.setPen(QtGui.QPen(ink_col, 3.5))
    painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
    painter.drawEllipse(QtCore.QPointF(rcx, rcy), 22.0, 22.0)
    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    painter.setBrush(ink_col)
    painter.drawEllipse(QtCore.QPointF(rcx, rcy), 6.0, 6.0)

    # 6 stereo trace outputs
    bus_pen = QtGui.QPen(ink_col, 3.5)
    painter.setPen(bus_pen)
    painter.drawLine(QtCore.QPointF(342.0, 158.0), QtCore.QPointF(366.0, 158.0))
    painter.drawLine(QtCore.QPointF(366.0, 138.0), QtCore.QPointF(366.0, 398.0))

    bg_plate = QtGui.QColor(t["bg_plate"])
    painter.setFont(_qt_mono_font(12.0, bold=True))
    for idx, lvl in enumerate(_STEM_LEVELS):
        ty = 138.0 + idx * 52.0
        active = lvl > 0
        col = orange_col if idx == 0 else (ink_col if active else ink_muted)
        line_pen = QtGui.QPen(
            col,
            3.2 if active else 2.6,
            QtCore.Qt.PenStyle.SolidLine if active else QtCore.Qt.PenStyle.DashLine,
        )
        painter.setPen(line_pen)
        painter.drawLine(QtCore.QPointF(366.0, ty), QtCore.QPointF(404.0, ty))

        box_pen = QtGui.QPen(
            col,
            2.5,
            QtCore.Qt.PenStyle.SolidLine if active else QtCore.Qt.PenStyle.DashLine,
        )
        painter.setPen(box_pen)
        painter.setBrush(col if active else QtCore.Qt.BrushStyle.NoBrush)
        rect = QtCore.QRectF(404.0, ty - 11.0, 46.0, 22.0)
        painter.drawRoundedRect(rect, 6.0, 6.0)

        txt_col = QtGui.QColor("#FFFFFF") if idx == 0 else (bg_plate if active else ink_muted)
        painter.setPen(txt_col)
        painter.drawText(rect, QtCore.Qt.AlignmentFlag.AlignCenter, _STEM_LABELS[idx])


def _qt_paint_concept_512(painter: Any, t: dict[str, str], concept: str) -> None:
    if concept == "tp7_chassis":
        _qt_paint_tp7_chassis(painter, t)
    elif concept == "reel_rocker_split":
        _qt_paint_reel_rocker_split(painter, t)
    elif concept == "reel_s7_hybrid":
        _qt_paint_reel_s7_hybrid(painter, t)
    else:
        _qt_paint_tp7_blueprint(painter, t)


def render_app_icon_qimage(
    theme: str | FieldPalette = "white",
    concept: str = DEFAULT_ICON_CONCEPT,
    size: int = 512,
) -> Any:
    """Render the StlipSeven Field app icon into a transparent-corner ARGB32 QImage."""
    QtCore, QtGui = _qt_mods()
    _, t = _tokens_for(theme)
    c = _normalize_concept(concept)

    img = QtGui.QImage(size, size, QtGui.QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(QtCore.Qt.GlobalColor.transparent)
    painter = QtGui.QPainter(img)
    painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QtGui.QPainter.RenderHint.TextAntialiasing, True)
    painter.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform, True)
    if size != 512:
        scale = size / 512.0
        painter.scale(scale, scale)
    _qt_paint_concept_512(painter, t, c)
    painter.end()
    return img


def render_logo_qimage(
    theme: str | FieldPalette = "white",
    concept: str = DEFAULT_ICON_CONCEPT,
    width: int = 920,
    height: int = 220,
) -> Any:
    """Render the horizontal StlipSeven Field banner adapted to the requested concept."""
    QtCore, QtGui = _qt_mods()
    _, t = _tokens_for(theme)
    c = _normalize_concept(concept)
    use_lowercase = c in {"reel_rocker_split", "tp7_blueprint"}

    img = QtGui.QImage(width, height, QtGui.QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(QtCore.Qt.GlobalColor.transparent)
    painter = QtGui.QPainter(img)
    painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QtGui.QPainter.RenderHint.TextAntialiasing, True)
    if width != 920 or height != 220:
        painter.scale(width / 920.0, height / 220.0)

    # Outer Field plate
    p_grad = QtGui.QLinearGradient(0.0, 6.0, 0.0, 214.0)
    p_grad.setColorAt(0.0, QtGui.QColor(t["plate_hi"]))
    p_grad.setColorAt(1.0, QtGui.QColor(t["bg_plate"]))
    painter.setPen(QtGui.QPen(QtGui.QColor(t["plate_border"]), 2.5))
    painter.setBrush(QtGui.QBrush(p_grad))
    painter.drawRoundedRect(QtCore.QRectF(6.0, 6.0, 908.0, 208.0), 28.0, 28.0)

    hi_col = QtGui.QColor(t["plate_hi"])
    hi_col.setAlpha(140)
    painter.setPen(QtGui.QPen(hi_col, 1.2))
    painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
    painter.drawRoundedRect(QtCore.QRectF(12.0, 12.0, 896.0, 196.0), 23.0, 23.0)

    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    painter.setBrush(QtGui.QColor(t["screw"]))
    for sx, sy in ((32.0, 32.0), (888.0, 32.0), (32.0, 188.0), (888.0, 188.0)):
        painter.drawEllipse(QtCore.QPointF(sx, sy), 3.5, 3.5)

    # Left embedded icon tile (44, 28, 164x164 — lockup centered horizontally 44..876)
    painter.save()
    painter.translate(44.0, 28.0)
    scale = 164.0 / 512.0
    painter.scale(scale, scale)
    _qt_paint_concept_512(painter, t, c)
    painter.restore()

    # Top wordmark row
    brand = "stlipseven" if use_lowercase else "STLIPSEVEN"
    field_tag = "field" if use_lowercase else "FIELD"

    f_brand = _qt_mono_font(36.0, bold=True)
    f_field = _qt_mono_font(22.0, bold=True)
    fm_brand = QtGui.QFontMetricsF(f_brand)
    fm_field = QtGui.QFontMetricsF(f_field)

    x_cursor = 232.0
    painter.setFont(f_brand)
    painter.setPen(QtGui.QColor(t["ink"]))
    painter.drawText(
        QtCore.QRectF(x_cursor, 40.0, 340.0, 48.0),
        QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
        brand,
    )
    x_cursor += fm_brand.horizontalAdvance(brand)

    painter.setPen(QtGui.QColor(t["orange"]))
    slash = " // "
    painter.drawText(
        QtCore.QRectF(x_cursor, 40.0, 140.0, 48.0),
        QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
        slash,
    )
    x_cursor += fm_brand.horizontalAdvance(slash)

    painter.setFont(f_field)
    painter.setPen(QtGui.QColor(t["ink_muted"]))
    painter.drawText(
        QtCore.QRectF(x_cursor, 44.0, fm_field.horizontalAdvance(field_tag) + 40.0, 44.0),
        QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
        field_tag,
    )

    # Top-right TP-7 -> DAW pill
    painter.setPen(QtGui.QPen(QtGui.QColor(t["key_border"]), 1.4))
    painter.setBrush(QtGui.QColor(t["key_face"]))
    pill_rect = QtCore.QRectF(740.0, 48.0, 136.0, 32.0)
    painter.drawRoundedRect(pill_rect, 8.0, 8.0)
    painter.setPen(QtGui.QColor(t["ink"]))
    painter.setFont(_qt_mono_font(13.0, bold=True))
    painter.drawText(pill_rect, QtCore.Qt.AlignmentFlag.AlignCenter, "TP-7 → DAW")

    # Dark OLED readout panel
    painter.setPen(QtGui.QPen(QtGui.QColor(t["oled_border"]), 2.0))
    painter.setBrush(QtGui.QColor(t["oled_bg"]))
    painter.drawRoundedRect(QtCore.QRectF(232.0, 106.0, 644.0, 84.0), 14.0, 14.0)

    # 6 stereo track meters inside OLED
    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    for idx, lvl in enumerate(_STEM_LEVELS):
        bx = 250.0 + idx * 14.0
        painter.setBrush(QtGui.QColor(t["oled_dim"]))
        painter.drawRoundedRect(QtCore.QRectF(bx, 124.0, 10.0, 46.0), 2.5, 2.5)
        if lvl > 0:
            fh = round(40.0 * lvl)
            fy = 167.0 - fh
            col = t["orange"] if idx == 0 else (t["amber"] if lvl > 0.9 else t["green"])
            painter.setBrush(QtGui.QColor(col))
            painter.drawRoundedRect(QtCore.QRectF(bx + 2.0, fy, 6.0, fh), 1.5, 1.5)

    painter.setPen(QtGui.QColor(t["oled_text"]))
    painter.setFont(_qt_mono_font(15.0, bold=True))
    painter.drawText(
        QtCore.QRectF(352.0, 120.0, 506.0, 26.0),
        QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
        "12CH/6CH TP-7 WAV → ACTIVE STEREO STEMS",
    )

    painter.setPen(QtGui.QColor(t["green"]))
    painter.setFont(_qt_mono_font(12.5, bold=True))
    painter.drawText(
        QtCore.QRectF(352.0, 148.0, 506.0, 24.0),
        QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
        "ABLETON LIVE .ALS // APPLE LOGIC PRO .LOGICX",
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
        qimg = render_app_icon_qimage(theme=theme, concept=concept, size=sz)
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
