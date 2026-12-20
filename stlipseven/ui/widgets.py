# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""Custom PyQt6 Teenage Engineering Field hardware widgets for StlipSeven."""

from __future__ import annotations

import math
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QConicalGradient,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDropEvent,
    QFont,
    QFontDatabase,
    QFontMetrics,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
)
from PyQt6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QWidget,
)

from .theme import FIELD_FONT_CANDIDATES, FIELD_WHITE, FieldPalette, db_to_meter_fraction

_VALID_BUTTON_VARIANTS = ("default", "orange", "blue", "pill")

_ACTIVE_MONO_FAMILY: str = "Menlo"
_LOADED_FONT_CHOICES: list[tuple[str, str]] | None = None
_FONT_EXPLICITLY_SET: bool = False


def ensure_field_fonts_loaded() -> list[tuple[str, str]]:
    """Register bundled & system Field monospace fonts and return available (family, badge) pairs."""
    global _ACTIVE_MONO_FAMILY, _LOADED_FONT_CHOICES
    if _LOADED_FONT_CHOICES:
        return list(_LOADED_FONT_CHOICES)

    fonts_dir = Path(__file__).resolve().parent / "fonts"
    if fonts_dir.is_dir():
        for font_file in sorted(fonts_dir.iterdir()):
            if font_file.is_file() and font_file.suffix.lower() in (".ttf", ".otf"):
                QFontDatabase.addApplicationFont(str(font_file))

    if sys.platform == "darwin":
        macos_font_paths = (
            "/System/Applications/Utilities/Terminal.app/Contents/Resources/Fonts/SF-Mono-Regular.otf",
            "/System/Applications/Utilities/Terminal.app/Contents/Resources/Fonts/SF-Mono-Medium.otf",
            "/System/Applications/Utilities/Terminal.app/Contents/Resources/Fonts/SF-Mono-Semibold.otf",
            "/System/Applications/Utilities/Terminal.app/Contents/Resources/Fonts/SF-Mono-Bold.otf",
            "/System/Library/Fonts/Supplemental/PTMono.ttc",
        )
        for raw_path in macos_font_paths:
            font_path = Path(raw_path)
            if font_path.is_file():
                QFontDatabase.addApplicationFont(str(font_path))

    available = set(QFontDatabase.families())
    choices: list[tuple[str, str]] = []
    seen_families: set[str] = set()
    for family, badge in FIELD_FONT_CANDIDATES:
        if family in available and family not in seen_families:
            choices.append((family, badge))
            seen_families.add(family)
    if not choices:
        choices = [("Menlo", "MENLO")]

    if (not _FONT_EXPLICITLY_SET) or (_ACTIVE_MONO_FAMILY not in {f for f, _ in choices}):
        _ACTIVE_MONO_FAMILY = choices[0][0]
    _LOADED_FONT_CHOICES = list(choices)
    return list(choices)


def get_active_mono_font_family() -> str:
    """Return the currently active Field UI monospace font family."""
    return _ACTIVE_MONO_FAMILY


def set_active_mono_font_family(family: str) -> None:
    """Set the active Field UI monospace font family for custom-painted widgets."""
    global _ACTIVE_MONO_FAMILY, _FONT_EXPLICITLY_SET
    cleaned = str(family).strip()
    if cleaned:
        _ACTIVE_MONO_FAMILY = cleaned
        _FONT_EXPLICITLY_SET = True


def _mono_font(point_size: float, bold: bool = False) -> QFont:
    font = QFont(_ACTIVE_MONO_FAMILY)
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setPointSizeF(point_size)
    font.setWeight(QFont.Weight.Bold if bold else QFont.Weight.Normal)
    return font


def _collapse_single_line(text: str) -> str:
    """Collapse newlines and repeated whitespace into a single line for OLED labels."""
    return " ".join(str(text).split())


def format_duration_ms(seconds: float) -> str:
    """Format seconds as MM:SS.ms (e.g. '03:42.150')."""
    if not math.isfinite(seconds) or seconds < 0.0:
        return "--:--.---"
    total_ms = int(round(seconds * 1000.0))
    mins, rem_ms = divmod(total_ms, 60_000)
    secs, ms = divmod(rem_ms, 1000)
    return f"{mins:02d}:{secs:02d}.{ms:03d}"


class FieldButton(QPushButton):
    """Chamfered Teenage Engineering Field hardware key with variant & theme support."""

    def __init__(
        self,
        text: str = "",
        variant: str = "default",
        parent: QWidget | None = None,
        palette: FieldPalette | None = None,
    ) -> None:
        super().__init__(text, parent)
        self._palette: FieldPalette = palette or FIELD_WHITE
        self._variant: str = "default"
        self._custom_accent: str | None = None
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.set_variant(variant)

    @property
    def variant(self) -> str:
        return self._variant

    def set_variant(self, variant: str) -> None:
        if variant not in _VALID_BUTTON_VARIANTS:
            raise ValueError(
                f"Unsupported button variant {variant!r}; expected one of {_VALID_BUTTON_VARIANTS}."
            )
        self._variant = variant
        self.setProperty("fieldVariant", variant)
        self._reapply_style()

    def set_palette(self, palette: FieldPalette) -> None:
        self._palette = palette
        self._reapply_style()

    def set_active_accent(self, color_hex: str | None) -> None:
        """Apply or clear an explicit hardware LED accent override (used by active pills)."""
        self._custom_accent = color_hex
        self._reapply_style()

    def _reapply_style(self) -> None:
        if self._custom_accent:
            self.setStyleSheet(
                f"background-color: {self._custom_accent}; color: #FFFFFF; "
                f"border: 1px solid {self._custom_accent}; border-radius: 9px; "
                "padding: 2px 7px; font-size: 9px; font-weight: 700;"
            )
        else:
            self.setStyleSheet("")
        style = self.style()
        if style is not None:
            style.unpolish(self)
            style.polish(self)
        self.update()


class TP7ReelWidget(QWidget):
    """Custom QPainter motorized brushed-metal TP-7 tape reel with drag-and-drop."""

    file_dropped = pyqtSignal(str)
    clicked = pyqtSignal()

    def __init__(
        self,
        parent: QWidget | None = None,
        palette: FieldPalette | None = None,
        compact: bool = False,
    ) -> None:
        super().__init__(parent)
        self._palette: FieldPalette = palette or FIELD_WHITE
        self._compact: bool = compact
        self._progress: float = 0.0
        self._spinning: bool = False
        self._angle_deg: float = 0.0
        self._cues: list[dict[str, Any]] = []
        self._duration_seconds: float = 0.0
        self._label: str = "DROP .WAV OR CLICK"
        self._drag_hover: bool = False
        self._pressed: bool = False

        self.setAcceptDrops(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self._timer = QTimer(self)
        self._timer.setInterval(30)
        self._timer.timeout.connect(self._on_tick)
        self._update_size_constraints()

    def _update_size_constraints(self) -> None:
        if self._compact:
            self.setMinimumSize(148, 148)
        else:
            self.setMinimumSize(208, 208)
        self.updateGeometry()

    def sizeHint(self) -> QSize:
        return QSize(166, 166) if self._compact else QSize(236, 236)

    def set_compact(self, compact: bool) -> None:
        self._compact = bool(compact)
        self._update_size_constraints()
        self.update()

    def set_palette(self, palette: FieldPalette) -> None:
        self._palette = palette
        self.update()

    def set_progress(self, progress: float) -> None:
        if math.isfinite(progress):
            self._progress = max(0.0, min(1.0, float(progress)))
        else:
            self._progress = 0.0
        self.update()

    def set_spinning(self, spinning: bool) -> None:
        self._spinning = bool(spinning)
        if self._spinning:
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()
        self.update()

    def set_cues(self, cues: Sequence[Mapping[str, Any]] | None) -> None:
        self._cues = [dict(c) for c in cues] if cues else []
        self.update()

    def set_duration(self, duration_seconds: float) -> None:
        self._duration_seconds = max(0.0, float(duration_seconds)) if math.isfinite(duration_seconds) else 0.0
        self.update()

    def set_label(self, label: str) -> None:
        self._label = label.strip() if label else "DROP .WAV OR CLICK"
        self.update()

    def _on_tick(self) -> None:
        self._angle_deg = (self._angle_deg + 2.6) % 360.0
        self.update()

    @staticmethod
    def _extract_wav_path_from_drop(urls: Sequence[Any]) -> str | None:
        for url in urls:
            if url.isLocalFile():
                local = url.toLocalFile()
                p = Path(local)
                low_name = p.name.lower()
                if p.suffix.lower() in (".wav", ".wv", ".mka"):
                    return local
                if p.is_dir() and (p / "manifest.json").is_file():
                    return local
                if low_name == "manifest.json" and p.parent.name.lower().endswith(".tp7"):
                    return str(p.parent)
        return None

    def dragEnterEvent(self, event: QDragEnterEvent | None) -> None:
        if event is None:
            return
        mime = event.mimeData()
        if mime is not None and mime.hasUrls() and self._extract_wav_path_from_drop(mime.urls()):
            self._drag_hover = True
            event.acceptProposedAction()
            self.update()
            return
        event.ignore()

    def dragLeaveEvent(self, event: QDragLeaveEvent | None) -> None:
        self._drag_hover = False
        self.update()
        if event is not None:
            event.accept()

    def dropEvent(self, event: QDropEvent | None) -> None:
        self._drag_hover = False
        if event is None:
            return
        mime = event.mimeData()
        if mime is not None and mime.hasUrls():
            wav_path = self._extract_wav_path_from_drop(mime.urls())
            if wav_path:
                event.acceptProposedAction()
                self.update()
                self.file_dropped.emit(wav_path)
                return
        self.update()
        event.ignore()

    def mousePressEvent(self, event: QMouseEvent | None) -> None:
        if event is not None and event.button() == Qt.MouseButton.LeftButton:
            self._pressed = True
            self.update()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent | None) -> None:
        if event is not None and event.button() == Qt.MouseButton.LeftButton:
            was_pressed = self._pressed
            self._pressed = False
            self.update()
            if was_pressed and self.rect().contains(event.pos()):
                self.clicked.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event: Any) -> None:
        p = self._palette
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        w = float(self.width())
        h = float(self.height())
        footer_reserve = 18.0
        usable_h = max(60.0, h - footer_reserve)
        side = min(w, usable_h)
        cx = w / 2.0
        cy = usable_h / 2.0 + 2.0
        outer_r = max(44.0, side * 0.44)

        # 1. Recessed chassis frame & 1px technical grid crosshairs
        chassis_rect = QRectF(1.0, 1.0, w - 2.0, h - 2.0)
        painter.setPen(QPen(QColor(p.hairline), 1.0))
        painter.setBrush(QColor(p.surface))
        painter.drawRoundedRect(chassis_rect, 3.0, 3.0)

        grid_pen = QPen(QColor(p.hairline), 1.0)
        painter.setPen(grid_pen)
        painter.drawLine(QPointF(8.0, cy), QPointF(w - 8.0, cy))
        painter.drawLine(QPointF(cx, 8.0), QPointF(cx, usable_h - 4.0))

        # Corner technical registration brackets
        br = 7.0
        for bx, by, sx, sy in (
            (7.0, 7.0, 1.0, 1.0),
            (w - 7.0, 7.0, -1.0, 1.0),
            (7.0, h - 7.0, 1.0, -1.0),
            (w - 7.0, h - 7.0, -1.0, -1.0),
        ):
            painter.drawLine(QPointF(bx, by), QPointF(bx + sx * br, by))
            painter.drawLine(QPointF(bx, by), QPointF(bx, by + sy * br))

        # 2. Outer calibrated tick ring & cue-point markers
        tick_outer_r = outer_r * 1.02
        tick_inner_minor = outer_r * 0.96
        tick_inner_major = outer_r * 0.92
        for idx in range(60):
            deg = idx * 6.0 - 90.0
            rad = math.radians(deg)
            is_major = (idx % 5) == 0
            r_in = tick_inner_major if is_major else tick_inner_minor
            pen = QPen(QColor(p.muted_ink if is_major else p.hairline), 1.2 if is_major else 0.8)
            painter.setPen(pen)
            painter.drawLine(
                QPointF(cx + math.cos(rad) * r_in, cy + math.sin(rad) * r_in),
                QPointF(cx + math.cos(rad) * tick_outer_r, cy + math.sin(rad) * tick_outer_r),
            )

        # Progress track ring + animated progress arc
        arc_r = outer_r * 0.88
        arc_rect = QRectF(cx - arc_r, cy - arc_r, arc_r * 2.0, arc_r * 2.0)
        painter.setPen(QPen(QColor(p.hairline), 2.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(arc_rect)

        if self._progress > 0.0:
            prog_pen = QPen(QColor(p.orange), 2.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap)
            painter.setPen(prog_pen)
            painter.drawArc(arc_rect, 90 * 16, -int(round(self._progress * 360.0 * 16.0)))

        # Cue-point ticks on the outer cue ring
        if self._cues:
            cue_r_in = outer_r * 0.90
            cue_r_out = outer_r * 1.05
            count = len(self._cues)
            for idx, cue in enumerate(self._cues):
                cue_sec = float(cue.get("time_seconds", cue.get("seconds", 0.0)) or 0.0)
                if self._duration_seconds > 0.0:
                    frac = max(0.0, min(1.0, cue_sec / self._duration_seconds))
                else:
                    frac = idx / max(1, count)
                rad = math.radians(frac * 360.0 - 90.0)
                painter.setPen(QPen(QColor(p.blue), 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                painter.drawLine(
                    QPointF(cx + math.cos(rad) * cue_r_in, cy + math.sin(rad) * cue_r_in),
                    QPointF(cx + math.cos(rad) * cue_r_out, cy + math.sin(rad) * cue_r_out),
                )

        # Drag-hover highlight ring
        if self._drag_hover:
            hover_pen = QPen(QColor(p.orange), 2.0, Qt.PenStyle.DashLine)
            painter.setPen(hover_pen)
            painter.drawEllipse(QPointF(cx, cy), outer_r * 1.04, outer_r * 1.04)

        # 3. Motorized brushed-metal TP-7 spool (rotated by _angle_deg)
        spool_r = outer_r * 0.81
        painter.save()
        painter.translate(cx, cy)
        painter.rotate(self._angle_deg)

        conical = QConicalGradient(QPointF(0.0, 0.0), 45.0)
        c_light = QColor(p.reel_metal_light)
        c_dark = QColor(p.reel_metal_dark)
        conical.setColorAt(0.00, c_light)
        conical.setColorAt(0.24, c_dark)
        conical.setColorAt(0.50, c_light)
        conical.setColorAt(0.76, c_dark)
        conical.setColorAt(1.00, c_light)

        painter.setBrush(QBrush(conical))
        rim_color = QColor(p.orange if self._drag_hover else (p.ink if self._pressed else p.muted_ink))
        painter.setPen(QPen(rim_color, 1.3))
        painter.drawEllipse(QPointF(0.0, 0.0), spool_r, spool_r)

        # Subtle concentric brushed lathe groove rings
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(p.hairline), 0.7))
        for ring_frac in (0.90, 0.72, 0.42):
            rr = spool_r * ring_frac
            painter.drawEllipse(QPointF(0.0, 0.0), rr, rr)

        # Three geometric TP-7 spool cutouts at 120-degree spacing
        cut_inner = spool_r * 0.40
        cut_outer = spool_r * 0.78
        half_span_deg = 22.0
        for idx in range(3):
            base_deg = idx * 120.0 - 90.0
            a1 = base_deg - half_span_deg
            a2 = base_deg + half_span_deg
            path = QPainterPath()
            outer_rect = QRectF(-cut_outer, -cut_outer, cut_outer * 2.0, cut_outer * 2.0)
            inner_rect = QRectF(-cut_inner, -cut_inner, cut_inner * 2.0, cut_inner * 2.0)
            start_rad = math.radians(a1)
            path.moveTo(math.cos(start_rad) * cut_inner, -math.sin(start_rad) * cut_inner)
            path.lineTo(math.cos(start_rad) * cut_outer, -math.sin(start_rad) * cut_outer)
            path.arcTo(outer_rect, a1, half_span_deg * 2.0)
            end_rad = math.radians(a2)
            path.lineTo(math.cos(end_rad) * cut_inner, -math.sin(end_rad) * cut_inner)
            path.arcTo(inner_rect, a2, -half_span_deg * 2.0)
            path.closeSubpath()

            painter.setBrush(QColor(p.reel_cutout))
            painter.setPen(QPen(QColor(p.hairline), 1.0))
            painter.drawPath(path)

        # Signature TE International Orange index marker line on spoke between cutouts
        marker_rad = math.radians(-30.0)
        m_in = spool_r * 0.34
        m_out = spool_r * 0.94
        painter.setPen(QPen(QColor(p.orange), 2.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawLine(
            QPointF(math.cos(marker_rad) * m_in, math.sin(marker_rad) * m_in),
            QPointF(math.cos(marker_rad) * m_out, math.sin(marker_rad) * m_out),
        )

        # Center metal hub + recessed spindle hole
        hub_r = spool_r * 0.27
        hub_grad = QRadialGradient(QPointF(-hub_r * 0.2, -hub_r * 0.2), hub_r * 1.4)
        hub_grad.setColorAt(0.0, c_light)
        hub_grad.setColorAt(1.0, c_dark)
        painter.setBrush(QBrush(hub_grad))
        painter.setPen(QPen(QColor(p.muted_ink), 1.1))
        painter.drawEllipse(QPointF(0.0, 0.0), hub_r, hub_r)

        spindle_r = spool_r * 0.10
        painter.setBrush(QColor(p.reel_cutout))
        painter.setPen(QPen(QColor(p.hairline), 0.9))
        painter.drawEllipse(QPointF(0.0, 0.0), spindle_r, spindle_r)

        pin_r = max(2.0, spool_r * 0.03)
        painter.setBrush(c_light)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(QPointF(0.0, 0.0), pin_r, pin_r)

        painter.restore()

        # 4. Bottom caption / drop prompt
        caption_rect = QRectF(10.0, h - 19.0, w - 20.0, 15.0)
        painter.setFont(_mono_font(8.5 if self._compact else 9.0, bold=self._drag_hover))
        fm = QFontMetrics(painter.font())
        caption_text = "DROP .WAV FILE" if self._drag_hover else self._label
        elided = fm.elidedText(caption_text, Qt.TextElideMode.ElideMiddle, int(caption_rect.width()))
        painter.setPen(QColor(p.orange if self._drag_hover else p.muted_ink))
        painter.drawText(caption_rect, Qt.AlignmentFlag.AlignCenter, elided)


class MiniTP7ReelWidget(QWidget):
    """Compact 22x22 motorized brushed-metal TP-7 reel activity indicator."""

    def __init__(
        self,
        parent: QWidget | None = None,
        palette: FieldPalette | None = None,
    ) -> None:
        super().__init__(parent)
        self._palette: FieldPalette = palette or FIELD_WHITE
        self._spinning: bool = False
        self._progress: float = 0.0
        self._angle_deg: float = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(30)
        self._timer.timeout.connect(self._on_tick)
        self.setFixedSize(22, 22)
        self.setToolTip("TP-7 Transfer Activity")

    def sizeHint(self) -> QSize:
        return QSize(22, 22)

    def is_spinning(self) -> bool:
        return self._spinning

    def set_palette(self, palette: FieldPalette) -> None:
        self._palette = palette
        self.update()

    def set_progress(self, progress: float) -> None:
        if math.isfinite(progress):
            self._progress = max(0.0, min(1.0, float(progress)))
        else:
            self._progress = 0.0
        self.update()

    def set_spinning(self, spinning: bool) -> None:
        want = bool(spinning)
        if want == self._spinning:
            if not want and self._timer.isActive():
                self._timer.stop()
            return
        self._spinning = want
        if self._spinning:
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()
        self.update()

    def set_label(self, _label: str) -> None:
        """Compatibility shim for TP7ReelWidget callers."""

    def set_duration(self, _seconds: float) -> None:
        """Compatibility shim for TP7ReelWidget callers."""

    def set_cues(self, _cues: Sequence[Any]) -> None:
        """Compatibility shim for TP7ReelWidget callers."""

    def set_compact(self, _compact: bool) -> None:
        """Compatibility shim for TP7ReelWidget callers."""

    def _on_tick(self) -> None:
        self._angle_deg = (self._angle_deg + 6.0) % 360.0
        self.update()

    def paintEvent(self, _event: Any) -> None:
        p = self._palette
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        cx = self.width() / 2.0
        cy = self.height() / 2.0
        arc_r = 9.2
        arc_rect = QRectF(cx - arc_r, cy - arc_r, arc_r * 2.0, arc_r * 2.0)

        painter.setPen(QPen(QColor(p.hairline), 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(arc_rect)

        if (self._spinning and self._progress > 0.0) or (0.0 < self._progress < 1.0):
            prog_col = QColor(p.orange if self._spinning else p.blue)
            painter.setPen(QPen(prog_col, 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap))
            painter.drawArc(arc_rect, 90 * 16, -int(round(self._progress * 360.0 * 16.0)))
        elif self._spinning:
            painter.setPen(QPen(QColor(p.blue), 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            start_deg = int(round((90.0 - self._angle_deg * 2.0) * 16.0))
            painter.drawArc(arc_rect, start_deg, -110 * 16)

        spool_r = 7.1
        painter.save()
        painter.translate(cx, cy)
        painter.rotate(self._angle_deg)

        c_light = QColor(p.reel_metal_light)
        c_dark = QColor(p.reel_metal_dark)
        conical = QConicalGradient(QPointF(0.0, 0.0), 45.0)
        conical.setColorAt(0.00, c_light)
        conical.setColorAt(0.25, c_dark)
        conical.setColorAt(0.50, c_light)
        conical.setColorAt(0.75, c_dark)
        conical.setColorAt(1.00, c_light)

        painter.setBrush(QBrush(conical))
        rim_col = QColor(p.orange if self._spinning else p.muted_ink)
        painter.setPen(QPen(rim_col, 0.9))
        painter.drawEllipse(QPointF(0.0, 0.0), spool_r, spool_r)

        painter.setBrush(QColor(p.reel_cutout))
        painter.setPen(Qt.PenStyle.NoPen)
        for idx in range(3):
            rad = math.radians(idx * 120.0 - 90.0)
            hole_x = math.cos(rad) * (spool_r * 0.54)
            hole_y = math.sin(rad) * (spool_r * 0.54)
            painter.drawEllipse(QPointF(hole_x, hole_y), 1.65, 1.65)

        painter.setBrush(QColor(p.reel_cutout))
        painter.setPen(QPen(QColor(p.muted_ink), 0.7))
        painter.drawEllipse(QPointF(0.0, 0.0), 1.8, 1.8)
        painter.restore()


class OLEDStatusWidget(QWidget):
    """Recessed high-contrast dark OLED readout bar with segmented progress bar."""

    def __init__(
        self,
        parent: QWidget | None = None,
        palette: FieldPalette | None = None,
        compact: bool = False,
    ) -> None:
        super().__init__(parent)
        self._palette: FieldPalette = palette or FIELD_WHITE
        self._compact: bool = compact
        self._header: str = "TP-7 FIELD CONSOLE"
        self._format_badge: str = "NO WAV LOADED"
        self._duration_text: str = "--:--.---"
        self._active_text: str = "--/-- ACTIVE"
        self._stage_text: str = "IDLE // DROP OR SCAN TP-7"
        self._progress: float = 0.0
        self._accent_kind: str = "orange"  # "orange", "blue", "green", "red"
        self._indeterminate: bool = False
        self._busy: bool = False
        self._pulse_phase: int = 0
        self._pulse_timer = QTimer(self)
        self._pulse_timer.setInterval(60)
        self._pulse_timer.timeout.connect(self._advance_pulse)

        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setToolTip(self._stage_text)
        self._update_size_constraints()

    def _update_size_constraints(self) -> None:
        h = 74 if self._compact else 62
        self.setMinimumHeight(h)
        self.setMaximumHeight(h)
        self.updateGeometry()

    def sizeHint(self) -> QSize:
        return QSize(346, 74) if self._compact else QSize(900, 62)

    def set_compact(self, compact: bool) -> None:
        self._compact = bool(compact)
        self._update_size_constraints()
        self.update()

    def set_palette(self, palette: FieldPalette) -> None:
        self._palette = palette
        self.update()

    def set_status(
        self,
        header: str,
        format_badge: str = "",
        duration_text: str = "--:--.---",
        active_text: str = "--/-- ACTIVE",
        stage_text: str = "IDLE",
        progress: float = 0.0,
        accent: str = "orange",
    ) -> None:
        raw_stage = str(stage_text)
        self._header = _collapse_single_line(header)
        self._format_badge = _collapse_single_line(format_badge)
        self._duration_text = duration_text
        self._active_text = active_text
        self._stage_text = _collapse_single_line(raw_stage)
        self._accent_kind = accent
        self.setToolTip(raw_stage)
        self.set_progress(progress)

    def set_stage(self, stage_text: str, progress: float | None = None, accent: str | None = None) -> None:
        raw_stage = str(stage_text)
        self._stage_text = _collapse_single_line(raw_stage)
        self.setToolTip(raw_stage)
        if accent is not None:
            self._accent_kind = accent
        if progress is not None:
            self.set_progress(progress)
        else:
            self.update()

    def _advance_pulse(self) -> None:
        self._pulse_phase = (self._pulse_phase + 1) % 32
        self.update()

    def _sync_pulse_timer(self) -> None:
        if self._indeterminate or self._busy:
            if not self._pulse_timer.isActive():
                self._pulse_timer.start()
        elif self._pulse_timer.isActive():
            self._pulse_timer.stop()

    def set_busy(self, busy: bool) -> None:
        want = bool(busy)
        if want == self._busy:
            return
        self._busy = want
        self._sync_pulse_timer()
        self.update()

    def set_indeterminate(self, active: bool) -> None:
        want = bool(active)
        if want == self._indeterminate:
            self._sync_pulse_timer()
            return
        self._indeterminate = want
        self._pulse_phase = 0
        self._sync_pulse_timer()
        self.update()

    def set_progress(self, progress: float) -> None:
        self._progress = max(0.0, min(1.0, float(progress))) if math.isfinite(progress) else 0.0
        if self._progress > 0.05 and self._indeterminate:
            self._indeterminate = False
        self._sync_pulse_timer()
        self.update()

    def set_from_analysis(
        self,
        analysis: Mapping[str, Any],
        stage_text: str = "READY",
        progress: float = 1.0,
        accent: str = "green",
    ) -> None:
        self.set_indeterminate(False)
        src = str(analysis.get("source_path") or "TP-7 WAV")
        filename = src.replace("\\", "/").split("/")[-1] or src
        sr = int(analysis.get("sample_rate") or 0)
        bd = int(analysis.get("bit_depth") or 0)
        ch = int(analysis.get("num_channels") or 0)
        sr_str = f"{sr // 1000}kHz" if sr >= 1000 and sr % 1000 == 0 else (f"{sr / 1000:.1f}kHz" if sr > 0 else "--kHz")
        fmt_badge = f"{sr_str} {bd}-BIT {ch}CH" if sr > 0 else "WAV"
        dur = format_duration_ms(float(analysis.get("duration_seconds") or 0.0))
        active_n = int(analysis.get("active_pair_count") or 0)
        total_n = int(analysis.get("total_pair_count") or 0)
        self.set_status(
            header=filename,
            format_badge=fmt_badge,
            duration_text=dur,
            active_text=f"{active_n}/{total_n} ACTIVE",
            stage_text=stage_text,
            progress=progress,
            accent=accent,
        )

    def _accent_color(self) -> QColor:
        p = self._palette
        mapping = {
            "orange": p.orange,
            "blue": p.blue,
            "green": p.green,
            "red": p.red,
            "amber": p.amber,
        }
        return QColor(mapping.get(self._accent_kind, p.orange))

    def paintEvent(self, _event: Any) -> None:
        p = self._palette
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        w = float(self.width())
        h = float(self.height())
        rect = QRectF(0.5, 0.5, w - 1.0, h - 1.0)

        # Recessed OLED bezel
        painter.setPen(QPen(QColor(p.hairline), 1.0))
        painter.setBrush(QColor(p.oled_bg))
        painter.drawRoundedRect(rect, 3.0, 3.0)

        # Inner subtle glass edge
        painter.setPen(QPen(QColor("#26282E"), 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(QRectF(1.5, 1.5, w - 3.0, h - 3.0), 2.0, 2.0)

        accent = self._accent_color()
        pad_x = 10.0

        if self._compact:
            # Row 1: Header (left) + Active count (right)
            painter.setFont(_mono_font(10.0, bold=True))
            fm_top = QFontMetrics(painter.font())
            act_w = fm_top.horizontalAdvance(self._active_text) + 8.0
            hdr_rect = QRectF(pad_x, 5.0, max(40.0, w - pad_x * 2.0 - act_w), 17.0)
            hdr_elided = fm_top.elidedText(self._header, Qt.TextElideMode.ElideMiddle, int(hdr_rect.width()))
            painter.setPen(QColor(p.oled_fg))
            painter.drawText(hdr_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, hdr_elided)

            painter.setPen(accent)
            painter.drawText(
                QRectF(w - pad_x - act_w, 5.0, act_w, 17.0),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                self._active_text,
            )

            # Row 2: Format badge (left) + Duration (right)
            painter.setFont(_mono_font(9.0, bold=False))
            painter.setPen(QColor(p.oled_muted))
            painter.drawText(
                QRectF(pad_x, 23.0, w * 0.62, 16.0),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                self._format_badge,
            )
            painter.setPen(QColor(p.oled_fg))
            painter.drawText(
                QRectF(w * 0.55, 23.0, w * 0.45 - pad_x, 16.0),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                self._duration_text,
            )

            # Row 3: Stage text + Segmented progress bar
            painter.setFont(_mono_font(8.5, bold=False))
            fm_bot = QFontMetrics(painter.font())
            is_pulsing = self._indeterminate and self._progress <= 0.05
            pct_str = "SCAN" if is_pulsing else f"{int(round(self._progress * 100.0)):3d}%"
            pct_w = 36.0
            stage_rect = QRectF(pad_x, 41.0, max(40.0, w - pad_x * 2.0 - pct_w), 14.0)
            stage_elided = fm_bot.elidedText(self._stage_text, Qt.TextElideMode.ElideRight, int(stage_rect.width()))
            painter.setPen(QColor(p.oled_muted))
            painter.drawText(stage_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, stage_elided)
            painter.setPen(accent)
            painter.drawText(
                QRectF(w - pad_x - pct_w, 41.0, pct_w, 14.0),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                pct_str,
            )
            bar_y = 59.0
        else:
            # Console Mode Row 1: Header (left) | Format badge + Duration + Active count (right)
            painter.setFont(_mono_font(10.0, bold=True))
            fm_bold = QFontMetrics(painter.font())
            painter.setFont(_mono_font(9.5, bold=False))
            fm_reg = QFontMetrics(painter.font())

            badge_text = f" {self._format_badge} " if self._format_badge else ""
            badge_w = float(fm_reg.horizontalAdvance(badge_text) + 8) if badge_text else 0.0
            dur_w = float(fm_reg.horizontalAdvance(self._duration_text) + 12)
            act_w = float(fm_bold.horizontalAdvance(self._active_text) + 10)
            right_total = badge_w + dur_w + act_w + (16.0 if badge_text else 8.0)

            hdr_rect = QRectF(pad_x, 7.0, max(80.0, w - pad_x * 2.0 - right_total), 20.0)
            painter.setFont(_mono_font(11.0, bold=True))
            hdr_elided = QFontMetrics(painter.font()).elidedText(
                self._header, Qt.TextElideMode.ElideMiddle, int(hdr_rect.width())
            )
            painter.setPen(QColor(p.oled_fg))
            painter.drawText(hdr_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, hdr_elided)

            cur_x = w - pad_x
            # Active count
            painter.setFont(_mono_font(10.0, bold=True))
            painter.setPen(accent)
            painter.drawText(
                QRectF(cur_x - act_w, 7.0, act_w, 20.0),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                self._active_text,
            )
            cur_x -= act_w + 8.0

            # Duration
            painter.setFont(_mono_font(10.0, bold=False))
            painter.setPen(QColor(p.oled_fg))
            painter.drawText(
                QRectF(cur_x - dur_w, 7.0, dur_w, 20.0),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                self._duration_text,
            )
            cur_x -= dur_w + 8.0

            # Format badge
            if badge_text:
                badge_rect = QRectF(cur_x - badge_w, 8.0, badge_w, 18.0)
                painter.setPen(QPen(QColor("#34373E"), 1.0))
                painter.setBrush(QColor("#1A1C20"))
                painter.drawRoundedRect(badge_rect, 2.0, 2.0)
                painter.setFont(_mono_font(9.0, bold=False))
                painter.setPen(QColor(p.oled_muted))
                painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, badge_text.strip())

            # Row 2: Stage label + percentage + segmented progress bar
            painter.setFont(_mono_font(9.5, bold=False))
            fm_stage = QFontMetrics(painter.font())
            is_pulsing = self._indeterminate and self._progress <= 0.05
            pct_str = "SCAN" if is_pulsing else f"{int(round(self._progress * 100.0)):3d}%"
            pct_w = 40.0
            stage_rect = QRectF(pad_x, 30.0, max(80.0, w - pad_x * 2.0 - pct_w), 17.0)
            stage_elided = fm_stage.elidedText(self._stage_text, Qt.TextElideMode.ElideRight, int(stage_rect.width()))
            painter.setPen(QColor(p.oled_muted))
            painter.drawText(stage_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, stage_elided)
            painter.setPen(accent)
            painter.drawText(
                QRectF(w - pad_x - pct_w, 30.0, pct_w, 17.0),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                pct_str,
            )
            bar_y = 49.0

        # Segmented LED progress bar
        segments = 28 if self._compact else 48
        bar_w = max(40.0, w - pad_x * 2.0)
        gap = 2.0
        seg_w = max(2.0, (bar_w - gap * (segments - 1)) / segments)
        seg_h = 6.0
        lit_count = int(round(self._progress * segments))
        is_pulsing = self._indeterminate and self._progress <= 0.05
        pulse_width = max(3, segments // 7)
        pulse_pos = ((self._pulse_phase * segments) // 32) % segments
        unlit_color = QColor("#1E2126")
        shimmer_color = QColor(p.oled_fg)
        shimmer_on = self._busy and (self._pulse_phase // 4) % 2 == 1
        leading_idx = min(segments - 1, max(0, lit_count - 1))
        for idx in range(segments):
            sx = pad_x + idx * (seg_w + gap)
            is_lit = (((idx - pulse_pos) % segments) < pulse_width) if is_pulsing else (idx < lit_count)
            if (not is_pulsing) and is_lit and shimmer_on and idx == leading_idx:
                seg_color = shimmer_color
            else:
                seg_color = accent if is_lit else unlit_color
            painter.fillRect(
                QRectF(sx, bar_y, seg_w, seg_h),
                seg_color,
            )


class _LEDMeterCanvas(QWidget):
    """28-segment stereo L/R dBFS LED meter bar canvas with dashed threshold line."""

    NUM_SEGMENTS = 28

    def __init__(self, parent: QWidget | None = None, palette: FieldPalette | None = None) -> None:
        super().__init__(parent)
        self._palette: FieldPalette = palette or FIELD_WHITE
        self._compact: bool = False
        self._left_peak_db: float | None = None
        self._right_peak_db: float | None = None
        self._threshold_db: float = -70.0
        self._available: bool = True
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def set_palette(self, palette: FieldPalette) -> None:
        self._palette = palette
        self.update()

    def set_compact(self, compact: bool) -> None:
        self._compact = bool(compact)
        self.updateGeometry()
        self.update()

    def set_levels(
        self,
        left_peak_db: float | None,
        right_peak_db: float | None,
        threshold_db: float,
        available: bool = True,
    ) -> None:
        self._left_peak_db = left_peak_db
        self._right_peak_db = right_peak_db
        self._threshold_db = float(threshold_db)
        self._available = available
        self.update()

    def sizeHint(self) -> QSize:
        return QSize(112, 24) if self._compact else QSize(64, 150)

    def minimumSizeHint(self) -> QSize:
        return QSize(82, 20) if self._compact else QSize(48, 108)

    def _segment_color(self, seg_index: int) -> QColor:
        p = self._palette
        # 28 segments from -90 dBFS (0) to 0 dBFS (27):
        # 0..18 green (up to ~-29 dB), 19..23 amber (~-29..-12 dB), 24..27 red (>-12 dB)
        if seg_index >= 24:
            return QColor(p.red)
        if seg_index >= 19:
            return QColor(p.amber)
        return QColor(p.green)

    def paintEvent(self, _event: Any) -> None:
        p = self._palette
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)

        w = float(self.width())
        h = float(self.height())
        well_bg = QColor("#101214") if p.name == "black" else QColor("#DCDCD7")
        unlit_color = QColor("#24262B") if p.name == "black" else QColor("#C8C8C2")

        painter.fillRect(QRectF(0.0, 0.0, w, h), well_bg)
        painter.setPen(QPen(QColor(p.hairline), 1.0))
        painter.drawRect(QRectF(0.5, 0.5, w - 1.0, h - 1.0))

        l_frac = db_to_meter_fraction(self._left_peak_db) if self._available else 0.0
        r_frac = db_to_meter_fraction(self._right_peak_db) if self._available else 0.0
        l_lit = int(round(l_frac * self.NUM_SEGMENTS)) if l_frac > 0.0 else 0
        r_lit = int(round(r_frac * self.NUM_SEGMENTS)) if r_frac > 0.0 else 0
        if l_frac > 0.0 and l_lit == 0:
            l_lit = 1
        if r_frac > 0.0 and r_lit == 0:
            r_lit = 1
        thr_frac = db_to_meter_fraction(self._threshold_db)

        pad = 4.0
        gap = 1.5
        if self._compact:
            # Horizontal stacked L (top) and R (bottom) rows
            inner_w = max(20.0, w - pad * 2.0)
            inner_h = max(10.0, h - pad * 2.0)
            row_gap = 2.0
            row_h = max(3.0, (inner_h - row_gap) / 2.0)
            seg_w = max(1.5, (inner_w - gap * (self.NUM_SEGMENTS - 1)) / self.NUM_SEGMENTS)
            for idx in range(self.NUM_SEGMENTS):
                sx = pad + idx * (seg_w + gap)
                col_on = self._segment_color(idx)
                painter.fillRect(QRectF(sx, pad, seg_w, row_h), col_on if idx < l_lit else unlit_color)
                painter.fillRect(QRectF(sx, pad + row_h + row_gap, seg_w, row_h), col_on if idx < r_lit else unlit_color)

            # Vertical dashed live threshold marker line
            thr_x = pad + thr_frac * inner_w
            thr_pen = QPen(QColor(p.orange), 1.2, Qt.PenStyle.DashLine)
            painter.setPen(thr_pen)
            painter.drawLine(QPointF(thr_x, 2.0), QPointF(thr_x, h - 2.0))
        else:
            # Vertical L (left) and R (right) columns from bottom (-90 dBFS) to top (0 dBFS)
            inner_w = max(14.0, w - pad * 2.0)
            inner_h = max(28.0, h - pad * 2.0)
            col_gap = 4.0
            col_w = max(5.0, (inner_w - col_gap) / 2.0)
            seg_h = max(1.5, (inner_h - gap * (self.NUM_SEGMENTS - 1)) / self.NUM_SEGMENTS)
            for idx in range(self.NUM_SEGMENTS):
                sy = pad + inner_h - (idx + 1) * seg_h - idx * gap
                col_on = self._segment_color(idx)
                painter.fillRect(QRectF(pad, sy, col_w, seg_h), col_on if idx < l_lit else unlit_color)
                painter.fillRect(QRectF(pad + col_w + col_gap, sy, col_w, seg_h), col_on if idx < r_lit else unlit_color)

            # Horizontal dashed live threshold marker line
            thr_y = pad + inner_h * (1.0 - thr_frac)
            thr_pen = QPen(QColor(p.orange), 1.2, Qt.PenStyle.DashLine)
            painter.setPen(thr_pen)
            painter.drawLine(QPointF(2.0, thr_y), QPointF(w - 2.0, thr_y))


def _build_metronome_qicon(color_hex: str, size: int = 12) -> Any:
    """Render a crisp HiDPI geometric metronome icon for the tempo-anchor pill."""
    from PyQt6.QtGui import QIcon, QPixmap, QPolygonF

    dpr = 2.0
    px = int(round(size * dpr))
    pix = QPixmap(px, px)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.scale(px / 16.0, px / 16.0)

    col = QColor(color_hex)
    pen = QPen(col, 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)

    # Geometric metronome trapezoid body
    body = QPolygonF(
        [
            QPointF(6.0, 2.2),
            QPointF(10.0, 2.2),
            QPointF(13.0, 13.8),
            QPointF(3.0, 13.8),
        ]
    )
    painter.drawPolygon(body)

    # Swinging pendulum arm + counterweight dot
    painter.drawLine(QPointF(8.0, 12.2), QPointF(12.2, 4.4))
    painter.setBrush(col)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawEllipse(QPointF(10.7, 7.2), 1.35, 1.35)
    painter.end()

    pix.setDevicePixelRatio(dpr)
    return QIcon(pix)


class TX6StereoMeterStrip(QFrame):
    """TX-6 style stereo pair meter strip supporting vertical Console & horizontal Compact layouts."""

    name_changed = pyqtSignal(int, str)
    tempo_anchor_clicked = pyqtSignal(int)

    def __init__(
        self,
        pair_index: int,
        parent: QWidget | None = None,
        palette: FieldPalette | None = None,
        compact: bool = False,
    ) -> None:
        super().__init__(parent)
        self.pair_index: int = pair_index
        self._palette: FieldPalette = palette or FIELD_WHITE
        self._compact: bool = compact
        self._left_channel: int = (pair_index - 1) * 2 + 1
        self._right_channel: int = self._left_channel + 1
        self._peak_dbfs: float | None = None
        self._left_peak_dbfs: float | None = None
        self._right_peak_dbfs: float | None = None
        self._threshold_db: float = -70.0
        self._has_audio: bool = False
        self._is_digital_zero: bool = True
        self._is_tempo_anchor: bool = False
        self._available: bool = True

        self.setObjectName("FieldSurfaceBox")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)

        # Persistent child widgets (re-arranged seamlessly between Console and Compact layouts)
        self._header_box = QWidget(self)
        hdr_layout = QHBoxLayout(self._header_box)
        hdr_layout.setContentsMargins(0, 0, 0, 0)
        hdr_layout.setSpacing(4)

        self.pair_label = QLabel(f"CH {self._left_channel}-{self._right_channel}", self._header_box)
        self.pair_label.setFont(_mono_font(9.0, bold=True))
        self.pair_label.setToolTip(f"Stereo Pair {pair_index} (Channels {self._left_channel} & {self._right_channel})")
        hdr_layout.addWidget(self.pair_label, 1)

        self.tempo_button = FieldButton("", variant="pill", parent=self._header_box, palette=self._palette)
        self.tempo_button.setCheckable(True)
        self.tempo_button.setFixedSize(26, 18)
        self.tempo_button.setIconSize(QSize(12, 12))
        self.tempo_button.setToolTip(
            f"Tempo anchor (metronome): click to detect BPM from Track {pair_index} (Ch {self._left_channel}-{self._right_channel})"
        )
        self.tempo_button.clicked.connect(lambda: self.tempo_anchor_clicked.emit(self.pair_index))
        hdr_layout.addWidget(self.tempo_button, 0)

        self.meter_canvas = _LEDMeterCanvas(self, palette=self._palette)

        self.peak_label = QLabel("-inf dB", self)
        self.peak_label.setFont(_mono_font(9.0, bold=False))
        self.peak_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.status_pill = QLabel("SILENT", self)
        self.status_pill.setFont(_mono_font(8.5, bold=True))
        self.status_pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.status_pill.setFixedHeight(17)

        self.name_edit = QLineEdit(f"Track {pair_index}", self)
        self.name_edit.setFont(_mono_font(8.5, bold=False))
        self.name_edit.setStyleSheet("padding: 2px 4px;")
        self.name_edit.setPlaceholderText(f"Rename Trk {pair_index}...")
        self.name_edit.setToolTip(
            f"Stem name for Track {pair_index} (Ch {self._left_channel}-{self._right_channel}) — "
            "click to rename and press Enter; used for extracted WAV & stems.json"
        )
        self.name_edit.setCursorPosition(0)
        self.name_edit.returnPressed.connect(self.name_edit.clearFocus)
        self.name_edit.editingFinished.connect(self._on_name_edited)

        self._grid = QGridLayout(self)
        self._rebuild_layout()
        self._refresh_visuals()

    def _on_name_edited(self) -> None:
        self.name_changed.emit(self.pair_index, self.name_edit.text().strip())

    @staticmethod
    def _normalize_db(val: Any) -> float | None:
        if val is None:
            return None
        fval = float(val)
        if not math.isfinite(fval):
            return None
        return fval

    def _rebuild_layout(self) -> None:
        while self._grid.count():
            self._grid.takeAt(0)

        if self._compact:
            self._grid.setContentsMargins(6, 2, 6, 2)
            self._grid.setHorizontalSpacing(6)
            self._grid.setVerticalSpacing(1)
            self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            self.setMinimumHeight(38)
            self.setMaximumHeight(40)

            self.meter_canvas.set_compact(True)
            self.meter_canvas.setMinimumWidth(86)
            self.meter_canvas.setMaximumWidth(130)
            self.name_edit.setMinimumWidth(78)
            self.name_edit.setMaximumWidth(124)
            self.peak_label.setFixedWidth(54)
            self.peak_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.status_pill.setFixedWidth(44)

            self._grid.addWidget(self._header_box, 0, 0)
            self._grid.addWidget(self.name_edit, 1, 0)
            self._grid.addWidget(self.meter_canvas, 0, 1, 2, 1)
            self._grid.addWidget(self.peak_label, 0, 2)
            self._grid.addWidget(self.status_pill, 1, 2)
            self._grid.setColumnStretch(0, 2)
            self._grid.setColumnStretch(1, 3)
            self._grid.setColumnStretch(2, 0)
        else:
            self._grid.setContentsMargins(6, 6, 6, 6)
            self._grid.setHorizontalSpacing(4)
            self._grid.setVerticalSpacing(5)
            self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
            self.setMinimumWidth(0)
            self.setMaximumWidth(16777215)
            self.setMinimumHeight(210)
            self.setMaximumHeight(16777215)

            self.meter_canvas.set_compact(False)
            self.meter_canvas.setMinimumWidth(0)
            self.meter_canvas.setMaximumWidth(16777215)
            self.name_edit.setMinimumWidth(0)
            self.name_edit.setMaximumWidth(16777215)
            self.peak_label.setMinimumWidth(0)
            self.peak_label.setMaximumWidth(16777215)
            self.peak_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.status_pill.setMinimumWidth(0)
            self.status_pill.setMaximumWidth(16777215)

            self._grid.addWidget(self._header_box, 0, 0)
            self._grid.addWidget(self.meter_canvas, 1, 0)
            self._grid.addWidget(self.peak_label, 2, 0)
            self._grid.addWidget(self.status_pill, 3, 0)
            self._grid.addWidget(self.name_edit, 4, 0)
            self._grid.setRowStretch(1, 1)
            self._grid.setColumnStretch(0, 1)
            self._grid.setColumnStretch(1, 0)
            self._grid.setColumnStretch(2, 0)

        self.updateGeometry()

    def set_compact(self, compact: bool) -> None:
        self._compact = bool(compact)
        self._rebuild_layout()
        self._refresh_visuals()

    def set_palette(self, palette: FieldPalette) -> None:
        self._palette = palette
        self.meter_canvas.set_palette(palette)
        self.tempo_button.set_palette(palette)
        self._refresh_visuals()

    def refresh_fonts(self) -> None:
        """Refresh widget fonts after switching the active monospace family."""
        self.pair_label.setFont(_mono_font(9.0, bold=True))
        self.peak_label.setFont(_mono_font(9.0, bold=False))
        self.status_pill.setFont(_mono_font(8.5, bold=True))
        self.name_edit.setFont(_mono_font(8.5, bold=False))
        self.tempo_button.update()
        self.update()

    def set_available(self, available: bool) -> None:
        self._available = bool(available)
        self.setVisible(self._available)
        self._refresh_visuals()

    def set_track_name(self, name: str, emit_signal: bool = False) -> None:
        cleaned = str(name or "").strip()
        suffix = f" (Ch {self._left_channel}-{self._right_channel})"
        if cleaned.endswith(suffix) and cleaned != suffix.strip():
            cleaned = cleaned[: -len(suffix)].strip()
        was_blocked = self.name_edit.blockSignals(not emit_signal)
        try:
            self.name_edit.setText(cleaned)
            self.name_edit.setCursorPosition(0)
        finally:
            self.name_edit.blockSignals(was_blocked)

    def set_tempo_anchor(self, is_anchor: bool) -> None:
        self._is_tempo_anchor = bool(is_anchor)
        self._refresh_visuals()

    def set_threshold_db(self, threshold_db: float) -> None:
        self._threshold_db = float(threshold_db)
        if not self._is_digital_zero and self._peak_dbfs is not None:
            self._has_audio = self._peak_dbfs > self._threshold_db
        else:
            self._has_audio = False
        self._refresh_visuals()

    def set_pair_data(
        self,
        pair_data: Mapping[str, Any] | Any,
        threshold_db: float,
        is_tempo_anchor: bool = False,
    ) -> None:
        if isinstance(pair_data, Mapping):
            self._left_channel = int(pair_data.get("left_channel", self._left_channel))
            self._right_channel = int(pair_data.get("right_channel", self._right_channel))
            name = str(pair_data.get("name", f"Track {self.pair_index}"))
            peak_db = self._normalize_db(pair_data.get("peak_dbfs"))
            l_db = self._normalize_db(pair_data.get("left_peak_dbfs"))
            r_db = self._normalize_db(pair_data.get("right_peak_dbfs"))
            is_zero = bool(pair_data.get("is_digital_zero", peak_db is None))
            has_audio = bool(pair_data.get("has_audio", (not is_zero) and (peak_db is not None) and (peak_db > threshold_db)))
        else:
            self._left_channel = int(getattr(pair_data, "left_channel", self._left_channel))
            self._right_channel = int(getattr(pair_data, "right_channel", self._right_channel))
            name = str(getattr(pair_data, "name", f"Track {self.pair_index}"))
            peak_db = self._normalize_db(getattr(pair_data, "peak_dbfs", None))
            l_db = self._normalize_db(getattr(pair_data, "left_peak_dbfs", None))
            r_db = self._normalize_db(getattr(pair_data, "right_peak_dbfs", None))
            is_zero = bool(getattr(pair_data, "is_digital_zero", peak_db is None))
            has_audio = bool(getattr(pair_data, "has_audio", False))

        self._peak_dbfs = peak_db
        self._left_peak_dbfs = l_db if l_db is not None else peak_db
        self._right_peak_dbfs = r_db if r_db is not None else peak_db
        self._threshold_db = float(threshold_db)
        self._is_digital_zero = is_zero
        self._has_audio = has_audio
        self._is_tempo_anchor = bool(is_tempo_anchor)
        self._available = True
        self.setVisible(True)
        if not self.name_edit.hasFocus():
            self.set_track_name(name, emit_signal=False)
        self._refresh_visuals()

    def clear_levels(self) -> None:
        self._peak_dbfs = None
        self._left_peak_dbfs = None
        self._right_peak_dbfs = None
        self._has_audio = False
        self._is_digital_zero = True
        self._is_tempo_anchor = False
        self._available = True
        self.setVisible(True)
        self._refresh_visuals()

    def _refresh_visuals(self) -> None:
        p = self._palette
        self.pair_label.setText(f"CH {self._left_channel}-{self._right_channel}")
        self.pair_label.setStyleSheet(f"color: {p.ink if self._has_audio else p.muted_ink};")

        self.meter_canvas.set_levels(
            self._left_peak_dbfs,
            self._right_peak_dbfs,
            self._threshold_db,
            available=self._available,
        )

        if self._peak_dbfs is None:
            self.peak_label.setText("-inf dB")
        else:
            self.peak_label.setText(f"{self._peak_dbfs:+.1f}dB" if self._compact else f"{self._peak_dbfs:.1f} dB")
        self.peak_label.setStyleSheet(f"color: {p.ink if self._has_audio else p.muted_ink};")

        if self._has_audio:
            self.status_pill.setText("ACT" if self._compact else "ACTIVE")
            self.status_pill.setStyleSheet(
                f"background-color: {p.green}; color: #FFFFFF; border-radius: 8px; padding: 1px 5px;"
            )
        elif not self._is_digital_zero and self._peak_dbfs is not None:
            self.status_pill.setText("LOW" if self._compact else "NOISE")
            self.status_pill.setStyleSheet(
                f"background-color: {p.surface}; color: {p.amber}; "
                f"border: 1px solid {p.amber}; border-radius: 8px; padding: 1px 5px;"
            )
        else:
            self.status_pill.setText("SIL" if self._compact else "SILENT")
            self.status_pill.setStyleSheet(
                f"background-color: {p.surface}; color: {p.muted_ink}; "
                f"border: 1px solid {p.hairline}; border-radius: 8px; padding: 1px 5px;"
            )

        was_blocked = self.tempo_button.blockSignals(True)
        try:
            self.tempo_button.setChecked(self._is_tempo_anchor)
        finally:
            self.tempo_button.blockSignals(was_blocked)
        self.tempo_button.set_active_accent(p.blue if self._is_tempo_anchor else None)
        icon_color = "#FFFFFF" if self._is_tempo_anchor else p.muted_ink
        self.tempo_button.setIcon(_build_metronome_qicon(icon_color, size=12))

        # Subtle highlight on active tempo anchor strip or active audio strip
        border_col = p.blue if self._is_tempo_anchor else p.hairline
        self.setStyleSheet(
            f"QFrame#FieldSurfaceBox {{ background-color: {p.surface}; "
            f"border: 1px solid {border_col}; border-radius: 2px; }}"
        )


def make_hairline(orientation: Qt.Orientation = Qt.Orientation.Horizontal, parent: QWidget | None = None) -> QFrame:
    """Create a crisp 1px Field technical grid hairline divider."""
    line = QFrame(parent)
    if orientation == Qt.Orientation.Horizontal:
        line.setObjectName("FieldHairlineH")
        line.setFrameShape(QFrame.Shape.HLine)
        line.setFixedHeight(1)
    else:
        line.setObjectName("FieldHairlineV")
        line.setFrameShape(QFrame.Shape.VLine)
        line.setFixedWidth(1)
    return line


def draw_chamfer_gradient_bar(
    painter: QPainter,
    rect: QRectF,
    palette: FieldPalette,
) -> None:
    """Draw a subtle brushed metallic highlight rule inside custom Field headers."""
    grad = QLinearGradient(rect.topLeft(), rect.topRight())
    grad.setColorAt(0.0, QColor(palette.hairline))
    grad.setColorAt(0.5, QColor(palette.muted_ink))
    grad.setColorAt(1.0, QColor(palette.hairline))
    painter.fillRect(rect, grad)
