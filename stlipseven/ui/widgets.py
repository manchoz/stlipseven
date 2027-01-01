# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""Custom PyQt6 Field hardware-inspired widgets for StlipSeven."""

from __future__ import annotations

import math
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QConicalGradient,
    QFont,
    QFontDatabase,
    QFontMetrics,
    QLinearGradient,
    QPainter,
    QPen,
)
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QWidget,
)

from .theme import (
    FIELD_FONT_CANDIDATES,
    FIELD_WHITE,
    FieldPalette,
    db_to_meter_fraction,
    readable_text_color,
)

_VALID_BUTTON_VARIANTS = ("default", "orange", "blue", "pill")

_ACTIVE_MONO_FAMILY: str = "Menlo"
_LOADED_FONT_CHOICES: list[tuple[str, str]] | None = None
_FONT_EXPLICITLY_SET: bool = False
_FIELD_TEXT_SCALE: float = 1.0
_FIELD_TEXT_SCALES: tuple[float, ...] = (1.0, 1.25, 1.5, 2.0)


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


def set_field_font_scale(scale: float) -> None:
    """Set the shared scale used by custom-painted Field widgets."""
    global _FIELD_TEXT_SCALE
    value = float(scale)
    if value not in _FIELD_TEXT_SCALES:
        raise ValueError(f"Unsupported Field text scale {scale!r}")
    _FIELD_TEXT_SCALE = value


def get_field_font_scale() -> float:
    """Return the shared scale used by custom-painted Field widgets."""
    return _FIELD_TEXT_SCALE


def get_motion_preference_hints() -> Any | None:
    """Return Qt's motion-preference hints when the running Qt version provides them."""
    app = QApplication.instance()
    hints = app.styleHints() if app is not None else None
    if hints is None or not hasattr(hints, "accessibility"):
        return None
    return hints.accessibility()


def reduce_motion_enabled() -> bool:
    """Return whether Qt reports the user's Reduce Motion preference."""
    accessibility = get_motion_preference_hints()
    motion_preference = getattr(accessibility, "motionPreference", None)
    motion_enum = getattr(Qt, "MotionPreference", None)
    if motion_preference is None or motion_enum is None:
        return False
    return bool(motion_preference() == motion_enum.ReducedMotion)


def _mono_font(point_size: float, bold: bool = False) -> QFont:
    font = QFont(_ACTIVE_MONO_FAMILY)
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setPointSizeF(point_size * _FIELD_TEXT_SCALE)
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
    """Chamfered Field hardware-inspired key with variant & theme support."""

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
                f"background-color: {self._custom_accent}; color: {readable_text_color(self._custom_accent)}; "
                f"border: 1px solid {self._custom_accent}; border-radius: 9px; "
                f"padding: 2px 7px; font-size: {9 * get_field_font_scale():g}px; font-weight: 700;"
            )
        else:
            self.setStyleSheet("")
        style = self.style()
        if style is not None:
            style.unpolish(self)
            style.polish(self)
        self.update()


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
        self.setAccessibleName("TP-7 transfer activity")
        self.setAccessibleDescription("Idle; 0%")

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
        state = "active" if self._spinning else "idle"
        self.setAccessibleDescription(f"{state}; {round(self._progress * 100)}%")
        self.update()

    def set_spinning(self, spinning: bool) -> None:
        want = bool(spinning)
        if want == self._spinning:
            should_animate = want and not reduce_motion_enabled()
            if should_animate and not self._timer.isActive():
                self._timer.start()
            elif not should_animate and self._timer.isActive():
                self._timer.stop()
            return
        self._spinning = want
        if self._spinning and not reduce_motion_enabled():
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()
        state = "active" if self._spinning else "idle"
        self.setAccessibleDescription(f"{state}; {round(self._progress * 100)}%")
        self.update()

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

        self.stage_label = QLabel(self)
        self.stage_label.setObjectName("FieldOperationStatus")
        self.stage_label.setAccessibleName("Operation status")
        self.stage_label.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.stage_label.setFont(_mono_font(9.5 if not compact else 8.5))
        self.stage_label.setText(self._stage_text)
        self._sync_stage_label_style()
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAccessibleName("Field operation status")
        self.setToolTip(self._stage_text)
        self._sync_accessible_description()
        self._update_size_constraints()
        self._sync_stage_label()

    def _update_size_constraints(self) -> None:
        scale = get_field_font_scale()
        h = round((74 if self._compact else 62) * scale)
        self.setMinimumHeight(h)
        self.setMaximumHeight(h)
        self.updateGeometry()

    def sizeHint(self) -> QSize:
        scale = get_field_font_scale()
        return QSize(346, round(74 * scale)) if self._compact else QSize(900, round(62 * scale))

    def _sync_accessible_description(self) -> None:
        description = " | ".join(
            part
            for part in (
                self._header,
                self._format_badge,
                self._duration_text,
                self._active_text,
                self._stage_text,
                f"{round(self._progress * 100)}%",
            )
            if part
        )
        self.setAccessibleDescription(description)
        self.stage_label.setAccessibleDescription(self._stage_text)

    def _stage_layout(self) -> tuple[QRectF, float]:
        scale = get_field_font_scale()
        width = float(self.width()) / scale
        pad_x = 10.0
        pct_w = 36.0 if self._compact else 40.0
        stage_y = 41.0 if self._compact else 30.0
        stage_h = 14.0 if self._compact else 17.0
        min_stage_w = 40.0 if self._compact else 80.0
        stage_rect = QRectF(
            pad_x,
            stage_y,
            max(min_stage_w, width - pad_x * 2.0 - pct_w),
            stage_h,
        )
        return stage_rect, pct_w

    def _sync_stage_label_style(self) -> None:
        self.stage_label.setStyleSheet(
            f"background: transparent; color: {self._palette.oled_muted};"
        )

    def _sync_stage_label(self) -> None:
        rect, _ = self._stage_layout()
        scale = get_field_font_scale()
        scaled = QRectF(
            rect.x() * scale,
            rect.y() * scale,
            rect.width() * scale,
            rect.height() * scale,
        )
        geometry = scaled.toAlignedRect()
        if self.stage_label.geometry() != geometry:
            self.stage_label.setGeometry(geometry)
        metrics = QFontMetrics(self.stage_label.font())
        visible_text = metrics.elidedText(
            self._stage_text,
            Qt.TextElideMode.ElideRight,
            max(0, geometry.width()),
        )
        if self.stage_label.text() != visible_text:
            self.stage_label.setText(visible_text)
        if self.stage_label.toolTip() != self._stage_text:
            self.stage_label.setToolTip(self._stage_text)

    def resizeEvent(self, event: Any) -> None:
        super().resizeEvent(event)
        self._sync_stage_label()

    def refresh_fonts(self) -> None:
        self.stage_label.setFont(_mono_font(8.5 if self._compact else 9.5))
        self._update_size_constraints()
        self._sync_stage_label()
        self.update()

    def set_compact(self, compact: bool) -> None:
        self._compact = bool(compact)
        self.refresh_fonts()

    def set_palette(self, palette: FieldPalette) -> None:
        self._palette = palette
        self._sync_stage_label_style()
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
        self._sync_accessible_description()
        self._sync_stage_label()
        self.set_progress(progress)

    def set_stage(self, stage_text: str, progress: float | None = None, accent: str | None = None) -> None:
        raw_stage = str(stage_text)
        self._stage_text = _collapse_single_line(raw_stage)
        self.setToolTip(raw_stage)
        self._sync_accessible_description()
        self._sync_stage_label()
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
        should_pulse = (self._indeterminate or self._busy) and not reduce_motion_enabled()
        if should_pulse and not self._pulse_timer.isActive():
            self._pulse_timer.start()
        elif not should_pulse and self._pulse_timer.isActive():
            self._pulse_timer.stop()

    def set_busy(self, busy: bool) -> None:
        want = bool(busy)
        if want == self._busy:
            self._sync_pulse_timer()
            self.update()
            return
        self._busy = want
        self._sync_pulse_timer()
        self.update()

    def set_indeterminate(self, active: bool) -> None:
        want = bool(active)
        if want == self._indeterminate:
            self._sync_pulse_timer()
            self.update()
            return
        self._indeterminate = want
        self._pulse_phase = 0
        self._sync_pulse_timer()
        self.update()

    def set_progress(self, progress: float) -> None:
        self._progress = max(0.0, min(1.0, float(progress))) if math.isfinite(progress) else 0.0
        if self._progress > 0.05 and self._indeterminate:
            self._indeterminate = False
        self._sync_accessible_description()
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
            "blue": p.oled_info,
            "green": p.green,
            "red": p.oled_error,
            "amber": p.amber,
        }
        return QColor(mapping.get(self._accent_kind, p.orange))

    def paintEvent(self, _event: Any) -> None:
        p = self._palette
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        scale = get_field_font_scale()
        painter.scale(scale, scale)

        def scaled_font(point_size: float, bold: bool = False) -> QFont:
            return _mono_font(point_size / scale, bold)

        w = float(self.width()) / scale
        h = float(self.height()) / scale
        rect = QRectF(0.5, 0.5, w - 1.0, h - 1.0)

        # Recessed OLED bezel
        painter.setPen(QPen(QColor(p.hairline), 1.0))
        painter.setBrush(QColor(p.oled_bg))
        painter.drawRoundedRect(rect, 3.0, 3.0)

        # Inner subtle glass edge
        painter.setPen(QPen(QColor(p.oled_edge), 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(QRectF(1.5, 1.5, w - 3.0, h - 3.0), 2.0, 2.0)

        accent = self._accent_color()
        reduced_motion = reduce_motion_enabled()
        pad_x = 10.0

        if self._compact:
            # Row 1: Header (left) + Active count (right)
            painter.setFont(scaled_font(10.0, bold=True))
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
            painter.setFont(scaled_font(9.0, bold=False))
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
            painter.setFont(scaled_font(8.5, bold=False))
            indeterminate = self._indeterminate and self._progress <= 0.05
            is_pulsing = indeterminate and not reduced_motion
            pct_str = "SCAN" if indeterminate else f"{int(round(self._progress * 100.0)):3d}%"
            stage_rect, pct_w = self._stage_layout()
            painter.setPen(accent)
            painter.drawText(
                QRectF(w - pad_x - pct_w, stage_rect.y(), pct_w, stage_rect.height()),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                pct_str,
            )
            bar_y = 59.0
        else:
            # Console Mode Row 1: Header (left) | Format badge + Duration + Active count (right)
            painter.setFont(scaled_font(10.0, bold=True))
            fm_bold = QFontMetrics(painter.font())
            painter.setFont(scaled_font(9.5, bold=False))
            fm_reg = QFontMetrics(painter.font())

            badge_text = f" {self._format_badge} " if self._format_badge else ""
            badge_w = float(fm_reg.horizontalAdvance(badge_text) + 8) if badge_text else 0.0
            dur_w = float(fm_reg.horizontalAdvance(self._duration_text) + 12)
            act_w = float(fm_bold.horizontalAdvance(self._active_text) + 10)
            right_total = badge_w + dur_w + act_w + (16.0 if badge_text else 8.0)

            hdr_rect = QRectF(pad_x, 7.0, max(80.0, w - pad_x * 2.0 - right_total), 20.0)
            painter.setFont(scaled_font(11.0, bold=True))
            hdr_elided = QFontMetrics(painter.font()).elidedText(
                self._header, Qt.TextElideMode.ElideMiddle, int(hdr_rect.width())
            )
            painter.setPen(QColor(p.oled_fg))
            painter.drawText(hdr_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, hdr_elided)

            cur_x = w - pad_x
            # Active count
            painter.setFont(scaled_font(10.0, bold=True))
            painter.setPen(accent)
            painter.drawText(
                QRectF(cur_x - act_w, 7.0, act_w, 20.0),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                self._active_text,
            )
            cur_x -= act_w + 8.0

            # Duration
            painter.setFont(scaled_font(10.0, bold=False))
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
                painter.setPen(QPen(QColor(p.oled_badge_border), 1.0))
                painter.setBrush(QColor(p.oled_badge_bg))
                painter.drawRoundedRect(badge_rect, 2.0, 2.0)
                painter.setFont(scaled_font(9.0, bold=False))
                painter.setPen(QColor(p.oled_muted))
                painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, badge_text.strip())

            # Row 2: Stage label + percentage + segmented progress bar
            painter.setFont(scaled_font(9.5, bold=False))
            indeterminate = self._indeterminate and self._progress <= 0.05
            is_pulsing = indeterminate and not reduced_motion
            pct_str = "SCAN" if indeterminate else f"{int(round(self._progress * 100.0)):3d}%"
            stage_rect, pct_w = self._stage_layout()
            painter.setPen(accent)
            painter.drawText(
                QRectF(w - pad_x - pct_w, stage_rect.y(), pct_w, stage_rect.height()),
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
        indeterminate = self._indeterminate and self._progress <= 0.05
        is_pulsing = indeterminate and not reduced_motion
        pulse_width = max(3, segments // 7)
        pulse_pos = ((self._pulse_phase * segments) // 32) % segments
        unlit_color = QColor(p.oled_unlit)
        shimmer_color = QColor(p.oled_fg)
        shimmer_on = self._busy and not reduced_motion and (self._pulse_phase // 4) % 2 == 1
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
        left = "no signal" if self._left_peak_db is None else f"{self._left_peak_db:.1f} dBFS"
        right = "no signal" if self._right_peak_db is None else f"{self._right_peak_db:.1f} dBFS"
        self.setAccessibleDescription(f"Left {left}; right {right}; threshold {self._threshold_db:.1f} dBFS")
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
            return QColor(p.error_ink)
        if seg_index >= 19:
            return QColor(p.warning_ink)
        return QColor(p.success_ink)

    def paintEvent(self, _event: Any) -> None:
        p = self._palette
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)

        w = float(self.width())
        h = float(self.height())
        well_bg = QColor(p.meter_well)
        unlit_color = QColor(p.meter_unlit)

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
            thr_pen = QPen(QColor(p.archive_ink), 1.2, Qt.PenStyle.DashLine)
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
            thr_pen = QPen(QColor(p.archive_ink), 1.2, Qt.PenStyle.DashLine)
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
    """Stereo pair meter strip supporting vertical Console & horizontal Compact layouts."""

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
        self.tempo_button.setFixedSize(28, 24)
        self.tempo_button.setAccessibleName(f"Tempo anchor Track {pair_index}")
        self.tempo_button.setIconSize(QSize(12, 12))
        self.tempo_button.setToolTip(
            f"Tempo anchor (metronome): click to detect BPM from Track {pair_index} (Ch {self._left_channel}-{self._right_channel})"
        )
        self.tempo_button.clicked.connect(lambda: self.tempo_anchor_clicked.emit(self.pair_index))
        hdr_layout.addWidget(self.tempo_button, 0)

        self.meter_canvas = _LEDMeterCanvas(self, palette=self._palette)
        self.meter_canvas.setAccessibleName(f"Channels {self._left_channel}-{self._right_channel} level meters")

        self.peak_label = QLabel("-inf dB", self)
        self.peak_label.setAccessibleName(f"Track {pair_index} peak level")
        self.peak_label.setFont(_mono_font(9.0, bold=False))
        self.peak_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.status_pill = QLabel("SILENT", self)
        self.status_pill.setAccessibleName(f"Track {pair_index} activity")
        self.status_pill.setFont(_mono_font(8.5, bold=True))
        self.status_pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.status_pill.setFixedHeight(17)

        self.name_edit = QLineEdit(f"Track {pair_index}", self)
        self.name_edit.setFont(_mono_font(8.5, bold=False))
        self.name_edit.setStyleSheet("padding: 2px 4px;")
        self.name_edit.setPlaceholderText(f"Rename Trk {pair_index}...")
        self.name_edit.setAccessibleName(f"Track {pair_index} stem name")
        self.pair_label.setBuddy(self.name_edit)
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
        scale = get_field_font_scale()
        self.tempo_button.setFixedSize(round(28 * scale), round(24 * scale))
        self.status_pill.setFixedHeight(round(17 * scale))

        if self._compact:
            self._grid.setContentsMargins(6, 2, 6, 2)
            self._grid.setHorizontalSpacing(6)
            self._grid.setVerticalSpacing(1)
            self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            self.setMinimumHeight(round(38 * scale))
            self.setMaximumHeight(round(40 * scale))

            self.meter_canvas.set_compact(True)
            self.meter_canvas.setMinimumWidth(round(86 * scale))
            self.meter_canvas.setMaximumWidth(16777215)
            self.name_edit.setMinimumWidth(round(78 * scale))
            self.name_edit.setMaximumWidth(16777215)
            self.peak_label.setFixedWidth(round(54 * scale))
            self.peak_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.status_pill.setFixedWidth(round(44 * scale))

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
            self.setMinimumHeight(round(210 * scale))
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

    def set_threshold_marker(self, threshold_db: float) -> None:
        """Move only the threshold marker during an active slider drag."""
        self._threshold_db = float(threshold_db)
        self.meter_canvas.set_levels(
            self._left_peak_dbfs,
            self._right_peak_dbfs,
            self._threshold_db,
            available=self._available,
        )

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
                f"background-color: {p.green}; color: {p.on_green}; border-radius: 8px; padding: 1px 5px;"
            )
        elif not self._is_digital_zero and self._peak_dbfs is not None:
            self.status_pill.setText("LOW" if self._compact else "NOISE")
            self.status_pill.setStyleSheet(
                f"background-color: {p.surface}; color: {p.warning_ink}; "
                f"border: 1px solid {p.warning_ink}; border-radius: 8px; padding: 1px 5px;"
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
