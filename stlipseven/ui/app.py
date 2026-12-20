# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""PyQt6 Field desktop application for StlipSeven."""

from __future__ import annotations

import shutil
import signal
import subprocess
import sys
import threading
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QEvent, QItemSelectionModel, QObject, Qt, QThread, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QAction, QDesktopServices, QFileOpenEvent, QKeySequence
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QBoxLayout,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLayout,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .. import __version__
from ..backup import (
    is_mka_supported,
    resolve_backup_path,
    resolve_repack_source,
)
from ..config import StlipSevenConfig, load_config, save_config
from .controller import UIController, _parse_tp7_filename_datetime
from .icons import build_app_qicon, build_header_badge_pixmap
from .theme import (
    COMPACT_WINDOW_SIZE,
    CONSOLE_WINDOW_SIZE,
    FieldPalette,
    build_stylesheet,
    get_palette,
)
from .widgets import (
    FieldButton,
    MiniTP7ReelWidget,
    OLEDStatusWidget,
    TX6StereoMeterStrip,
    _mono_font,
    ensure_field_fonts_loaded,
    format_duration_ms,
    get_active_mono_font_family,
    make_hairline,
    set_active_mono_font_family,
)


def _format_tp7_recording_stem(raw_path: str, folder_path: str = "") -> tuple[str, str]:
    """Split a TP-7 recording path into (folder, filename stem without .wav)."""
    normalized = str(raw_path or "").replace("\\", "/").strip("/")
    parts = [p for p in normalized.split("/") if p]
    leaf = parts[-1] if parts else str(raw_path or "")
    folder = str(folder_path or "").replace("\\", "/").strip("/")
    if not folder and len(parts) > 1:
        folder = "/".join(parts[:-1])
    stem = leaf[:-4] if leaf.lower().endswith(".wav") else leaf
    return (folder or "/", stem)


def _format_friendly_error(code: str, message: str) -> tuple[str, str]:
    """Return a clean single-line OLED summary and a full multi-line banner message."""
    raw = str(message or "").strip()
    if "powered off or in standby" in raw.lower():
        return (
            "TP-7 POWERED OFF // TURN ON TP-7 & CLICK SCAN TP-7",
            "TP-7 DETECTED ON USB IN STANDBY (POWERED OFF)\n"
            "Turn on the TP-7 power switch (or hold STOP + POWER for MTP), then click SCAN TP-7.",
        )
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    single = " — ".join(lines) if lines else "Operation failed"
    oled_line = f"{code}: {single}" if code else single
    banner = raw or oled_line
    return oled_line, banner


class _BackupDropPanel(QFrame):
    """Drop zone panel accepting `.tp7/` bundles, `manifest.json`, or `.wv` archives."""

    backup_dropped = pyqtSignal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("FieldSubPanel")
        self.setAcceptDrops(True)

    @staticmethod
    def _extract_backup_path(urls: Any) -> str | None:
        for url in urls:
            if url.isLocalFile():
                resolved = resolve_repack_source(url.toLocalFile())
                if resolved is not None:
                    return str(resolved[0])
        return None

    def dragEnterEvent(self, event: Any) -> None:
        if event is not None:
            mime = event.mimeData()
            if mime is not None and mime.hasUrls() and self._extract_backup_path(mime.urls()):
                event.acceptProposedAction()
                return
            event.ignore()

    def dropEvent(self, event: Any) -> None:
        if event is None:
            return
        mime = event.mimeData()
        if mime is not None and mime.hasUrls():
            path = self._extract_backup_path(mime.urls())
            if path:
                event.acceptProposedAction()
                self.backup_dropped.emit(path)
                return
        event.ignore()


class ControllerWorker(QThread):
    """Background worker executing UIController.dispatch without blocking the Qt UI thread."""

    event_emitted = pyqtSignal(dict)

    def __init__(
        self,
        controller: UIController,
        command: Mapping[str, Any],
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._controller = controller
        self._command = dict(command)

    def run(self) -> None:
        try:
            self._controller.dispatch(self._command, on_event=self._emit_event)
        except Exception as exc:  # noqa: BLE001
            self.event_emitted.emit(
                {
                    "event": "error",
                    "operation": str(self._command.get("operation", "inspect_wav")),
                    "code": "INTERNAL_ERROR",
                    "message": str(exc),
                    "request_id": str(self._command.get("request_id", "")),
                }
            )

    def _emit_event(self, payload: Mapping[str, Any]) -> None:
        self.event_emitted.emit(dict(payload))


_LINGERING_WORKERS: list[ControllerWorker] = []


class _SortableTableItem(QTableWidgetItem):
    """QTableWidgetItem comparing an explicit typed sort key instead of formatted display text."""

    def __init__(self, text: str, sort_key: Any = None) -> None:
        super().__init__(text)
        self._sort_key = text.lower() if sort_key is None else sort_key

    def __lt__(self, other: object) -> bool:
        if isinstance(other, _SortableTableItem):
            try:
                return bool(self._sort_key < other._sort_key)
            except TypeError:
                pass
        if isinstance(other, QTableWidgetItem):
            return super().__lt__(other)
        return NotImplemented


class _LegacyDawExportDialog(QDialog):
    """Compact modal dialog for Ableton Live / Logic Pro DAW project export."""

    def __init__(self, parent_window: StlipSevenFieldWindow) -> None:
        super().__init__(parent_window)
        self._win = parent_window
        self.setObjectName("FieldRoot")
        self.setWindowTitle("DAW Exporter")
        self.setModal(True)
        self.setMinimumWidth(460)
        p = parent_window.current_palette

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)

        title = QLabel("DAW EXPORTER // ABLETON LIVE & LOGIC PRO", self)
        title.setObjectName("FieldSectionLabel")
        root.addWidget(title)
        root.addWidget(make_hairline(Qt.Orientation.Horizontal, self))

        form = QGridLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(8)
        form.setVerticalSpacing(8)
        label_w = 56

        # Row 0: DAW target pills
        daw_lbl = QLabel("DAW", self)
        daw_lbl.setObjectName("FieldSectionLabel")
        daw_lbl.setFixedWidth(label_w)
        daw_row = QHBoxLayout()
        daw_row.setContentsMargins(0, 0, 0, 0)
        daw_row.setSpacing(6)

        self.daw_ableton_btn = FieldButton("ABLETON", variant="pill", parent=self, palette=p)
        self.daw_ableton_btn.setCheckable(True)
        self.daw_ableton_btn.clicked.connect(lambda: self._set_daw("ableton"))

        self.daw_logic_btn = FieldButton("LOGIC", variant="pill", parent=self, palette=p)
        self.daw_logic_btn.setCheckable(True)
        self.daw_logic_btn.clicked.connect(lambda: self._set_daw("logic"))

        self.daw_both_btn = FieldButton("BOTH", variant="pill", parent=self, palette=p)
        self.daw_both_btn.setCheckable(True)
        self.daw_both_btn.clicked.connect(lambda: self._set_daw("both"))

        daw_row.addWidget(self.daw_ableton_btn)
        daw_row.addWidget(self.daw_logic_btn)
        daw_row.addWidget(self.daw_both_btn)
        daw_row.addStretch(1)
        form.addWidget(daw_lbl, 0, 0, Qt.AlignmentFlag.AlignVCenter)
        form.addLayout(daw_row, 0, 1)

        # Row 1: Options pills
        opts_lbl = QLabel("OPTIONS", self)
        opts_lbl.setObjectName("FieldSectionLabel")
        opts_lbl.setFixedWidth(label_w)
        opts_row = QHBoxLayout()
        opts_row.setContentsMargins(0, 0, 0, 0)
        opts_row.setSpacing(6)
        self.align_grid_btn = FieldButton("ALIGN GRID", variant="pill", parent=self, palette=p)
        self.align_grid_btn.setCheckable(True)
        self.align_grid_btn.setChecked(bool(parent_window._align_grid))
        self.align_grid_btn.clicked.connect(self._sync_opts)

        self.warp_btn = FieldButton("WARP", variant="pill", parent=self, palette=p)
        self.warp_btn.setCheckable(True)
        self.warp_btn.setChecked(bool(parent_window._warp_clips))
        self.warp_btn.clicked.connect(self._sync_opts)

        opts_row.addWidget(self.align_grid_btn)
        opts_row.addWidget(self.warp_btn)
        opts_row.addStretch(1)
        form.addWidget(opts_lbl, 1, 0, Qt.AlignmentFlag.AlignVCenter)
        form.addLayout(opts_row, 1, 1)

        # Row 2: Output dir
        out_lbl = QLabel("OUT DIR", self)
        out_lbl.setObjectName("FieldSectionLabel")
        out_lbl.setFixedWidth(label_w)
        out_row = QHBoxLayout()
        out_row.setContentsMargins(0, 0, 0, 0)
        out_row.setSpacing(6)
        self.output_dir_edit = QLineEdit(str(parent_window._output_dir), self)
        self.output_dir_edit.setMinimumWidth(40)
        self.output_dir_edit.editingFinished.connect(self._sync_opts)
        side_btn_w = 68
        self.choose_out_btn = FieldButton("OUT...", variant="default", parent=self, palette=p)
        self.choose_out_btn.setFixedWidth(side_btn_w)
        self.choose_out_btn.clicked.connect(self._choose_dir)
        out_row.addWidget(self.output_dir_edit, 1)
        out_row.addWidget(self.choose_out_btn, 0)
        form.addWidget(out_lbl, 2, 0, Qt.AlignmentFlag.AlignVCenter)
        form.addLayout(out_row, 2, 1)
        form.setColumnStretch(1, 1)
        root.addLayout(form)

        root.addWidget(make_hairline(Qt.Orientation.Horizontal, self))

        # Primary export & close row
        act_row = QHBoxLayout()
        act_row.setSpacing(6)
        self.export_btn = FieldButton("EXPORT DAW PROJECT", variant="orange", parent=self, palette=p)
        self.export_btn.clicked.connect(self._trigger_export)
        self.close_btn = FieldButton("CLOSE", variant="default", parent=self, palette=p)
        self.close_btn.setFixedWidth(side_btn_w)
        self.close_btn.clicked.connect(self.close)
        act_row.addWidget(self.export_btn, 1)
        act_row.addWidget(self.close_btn, 0)
        root.addLayout(act_row)

        # Post-export open/reveal row
        post_row = QHBoxLayout()
        post_row.setSpacing(6)
        self.open_als_btn = FieldButton("OPEN .ALS", variant="blue", parent=self, palette=p)
        self.open_als_btn.clicked.connect(parent_window._open_als)
        self.open_logicx_btn = FieldButton("OPEN .LOGICX", variant="blue", parent=self, palette=p)
        self.open_logicx_btn.clicked.connect(parent_window._open_logicx)
        self.reveal_daw_btn = FieldButton("REVEAL", variant="default", parent=self, palette=p)
        self.reveal_daw_btn.setFixedWidth(side_btn_w)
        self.reveal_daw_btn.clicked.connect(parent_window._reveal_daw_in_finder)
        post_row.addWidget(self.open_als_btn, 1)
        post_row.addWidget(self.open_logicx_btn, 1)
        post_row.addWidget(self.reveal_daw_btn, 0)
        root.addLayout(post_row)

        self.sync_from_window()

    def _set_daw(self, daw: str) -> None:
        self._win._set_daw(daw)
        self.sync_from_window()

    def _sync_opts(self) -> None:
        self._win._align_grid = self.align_grid_btn.isChecked()
        self._win._warp_clips = self.warp_btn.isChecked()
        raw = self.output_dir_edit.text().strip()
        if raw:
            self._win._output_dir = Path(raw)
        self._win._save_preferences()

    def _choose_dir(self) -> None:
        start = self.output_dir_edit.text().strip() or str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, "Choose Legacy DAW Output Directory", start)
        if chosen:
            self.output_dir_edit.setText(chosen)
            self._sync_opts()

    def _trigger_export(self) -> None:
        self._sync_opts()
        self._win.convert_current_wav()

    def sync_from_window(self) -> None:
        p = self._win.current_palette
        self.setStyleSheet(build_stylesheet(p, font_family=get_active_mono_font_family()))
        for btn in (
            self.daw_ableton_btn,
            self.daw_logic_btn,
            self.daw_both_btn,
            self.align_grid_btn,
            self.warp_btn,
            self.choose_out_btn,
            self.export_btn,
            self.close_btn,
            self.open_als_btn,
            self.open_logicx_btn,
            self.reveal_daw_btn,
        ):
            btn.set_palette(p)
        self.daw_ableton_btn.setChecked(self._win._daw == "ableton")
        self.daw_logic_btn.setChecked(self._win._daw == "logic")
        self.daw_both_btn.setChecked(self._win._daw == "both")
        self.align_grid_btn.setChecked(bool(self._win._align_grid))
        self.warp_btn.setChecked(bool(self._win._warp_clips))
        self.output_dir_edit.setText(str(self._win._output_dir))
        self.export_btn.setEnabled((not self._win._busy) and (self._win._current_wav_path is not None))
        res = self._win._last_daw_result or {}
        als = res.get("ableton_als_path")
        logicx = res.get("logic_bundle_path")
        has_als = bool(als and Path(str(als)).exists())
        has_logicx = bool(logicx and Path(str(logicx)).exists())
        self.open_als_btn.setEnabled(has_als)
        self.open_logicx_btn.setEnabled(has_logicx)
        self.reveal_daw_btn.setEnabled(
            has_als or has_logicx or bool(res.get("ableton_project_dir") or res.get("logic_project_dir"))
        )


def _format_size_compact(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes}B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024.0:.0f}K"
    return f"{num_bytes / (1024.0 * 1024.0):.1f}M"


class StlipSevenFieldWindow(QMainWindow):
    """Field console window (Console 1120x650 & Compact 500x780)."""

    _update_check_done = pyqtSignal(object, str)

    def __init__(
        self,
        controller: UIController | None = None,
        theme: str | None = None,
        compact: bool | None = None,
        from_tp7: bool | None = None,
        profile: str | None = None,
        threshold_db: float | None = None,
        daw: str | None = None,
        output_dir: str | Path | None = None,
        wav_path: str | Path | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._ui_ready: bool = False
        cfg = load_config()
        self._init_cfg: StlipSevenConfig = cfg
        self._controller = controller or UIController()
        resolved_theme = theme if theme in ("white", "black") else cfg.theme
        self._palette: FieldPalette = get_palette(resolved_theme)
        self._compact: bool = cfg.compact if compact is None else bool(compact)
        if from_tp7 is True:
            self._source_mode: str = "tp7"
        elif wav_path or from_tp7 is False:
            self._source_mode = "library"
        else:
            raw_mode = str(cfg.source_mode or "library").strip().lower()
            self._source_mode = "tp7" if raw_mode == "tp7" else "library"
        if profile is not None:
            self._profile: str = "opxy" if str(profile).strip().lower() == "opxy" else "default"
        else:
            self._profile = cfg.profile
        self._threshold_db: float = float(threshold_db) if threshold_db is not None else float(cfg.threshold_db)
        if daw in ("ableton", "logic", "both"):
            self._daw: str = str(daw)
        elif daw is None:
            self._daw = cfg.daw
        else:
            self._daw = "both"
        self._align_grid: bool = bool(cfg.align_grid)
        self._warp_clips: bool = bool(cfg.warp_clips)
        self._backup_format: str = (
            "flac" if cfg.backup_format == "mka" and not is_mka_supported() else cfg.backup_format
        )
        has_explicit_out = output_dir is not None and bool(str(output_dir).strip())
        self._output_dir: Path = (
            Path(output_dir).expanduser() if has_explicit_out else Path(cfg.output_dir).expanduser()  # type: ignore[arg-type]
        )
        self._stems_output_dir: Path = (
            Path(output_dir).expanduser() if has_explicit_out else Path(cfg.stems_output_dir).expanduser()  # type: ignore[arg-type]
        )
        self._backup_output_dir: Path = (
            Path(output_dir).expanduser() if has_explicit_out else Path(cfg.backup_output_dir).expanduser()  # type: ignore[arg-type]
        )
        self._library_dir: Path = Path(cfg.library_dir).expanduser() if cfg.library_dir else Path.home()
        self._last_browse_dir: Path = Path(cfg.last_browse_dir).expanduser() if cfg.last_browse_dir else Path.home()
        self._restore_output_dir: str = cfg.restore_output_dir
        self._open_after: bool = bool(cfg.open_after)
        self._controller.state.open_after = self._open_after
        self._controller.state.library_dir = str(self._library_dir)
        self._controller.state.stems_output_dir = str(self._stems_output_dir)
        self._current_wav_path: Path | None = Path(wav_path).expanduser() if wav_path else None
        self._repack_format: str = "mka" if is_mka_supported() else "flac"
        self._delete_source: bool = False
        self._library_items: list[dict[str, Any]] = []
        self._reveal_target: tuple[Path, bool] | None = (
            (self._current_wav_path, True) if self._current_wav_path is not None else None
        )
        self._post_scan_oled_override: tuple[str, str] | None = None
        self._last_sidecar_path: Path | None = None
        self._last_daw_result: dict[str, Any] | None = None
        self._legacy_dialog: _LegacyDawExportDialog | None = None
        self._tempo_track: int | None = None
        self._track_names: dict[int, str] = {}
        self._analysis_data: dict[str, Any] | None = None
        self._last_result: dict[str, Any] | None = None
        self._tp7_files: list[dict[str, Any]] = []
        self._tp7_headers: dict[int, dict[str, Any]] = {}
        self._worker: ControllerWorker | None = None
        self._busy: bool = False
        self._active_operation: str | None = None
        self._queued_command: tuple[str, dict[str, Any]] | None = None
        self._quiet_status_poll: bool = False
        self._led_blink_phase: bool = False
        self._last_stage_message: str = ""
        self._tp7_notice_kind: str = "amber"
        self._tp7_extended_view: bool = bool(cfg.tp7_extended_view)
        self._font_choices: list[tuple[str, str]] = ensure_field_fonts_loaded()
        active_font = get_active_mono_font_family()
        self._font_index: int = 0
        for idx, (fam, _badge) in enumerate(self._font_choices):
            if fam == active_font:
                self._font_index = idx
                break
        self._pending_initial_wav: Path | None = self._current_wav_path
        self._pending_initial_tp7: bool = bool(from_tp7)
        self._quitting: bool = False
        self._stay_alive_on_close: bool = False
        self._update_check_in_flight: bool = False
        self._update_check_done.connect(self._on_update_check_done)

        self.setWindowTitle("StlipSeven // Field — Archive Manager")
        self._build_ui()
        if sys.platform == "darwin":
            self._setup_macos_menubar()
        self.apply_theme(self._palette.name)
        self.set_compact(self._compact)
        self._set_source_mode(self._source_mode, trigger_scan=False)
        self._sync_profile_button()
        self._sync_repack_format_buttons()
        self._sync_backup_format_button()
        self._update_post_export_buttons()
        self._ui_ready = True

        self._usb_poll_timer = QTimer(self)
        self._usb_poll_timer.setInterval(3000)
        self._usb_poll_timer.timeout.connect(self._poll_tp7_status_if_idle)
        self._usb_poll_timer.start()

        self._led_blink_timer = QTimer(self)
        self._led_blink_timer.setInterval(180)
        self._led_blink_timer.timeout.connect(self._on_led_blink_tick)

        QTimer.singleShot(0, self._run_startup_tasks)

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        root = QWidget(self)
        root.setObjectName("FieldRoot")
        self.setCentralWidget(root)

        self._root_layout = QVBoxLayout(root)
        self._root_layout.setContentsMargins(8, 8, 8, 8)
        self._root_layout.setSpacing(6)

        # 1. Top Header Bar
        self._header_frame = QFrame(root)
        self._header_frame.setObjectName("FieldHeaderBar")
        self._header_grid = QGridLayout(self._header_frame)
        self._header_grid.setContentsMargins(8, 5, 8, 5)
        self._header_grid.setHorizontalSpacing(6)
        self._header_grid.setVerticalSpacing(4)

        self._brand_box = QWidget(self._header_frame)
        brand_layout = QHBoxLayout(self._brand_box)
        brand_layout.setContentsMargins(0, 0, 0, 0)
        brand_layout.setSpacing(6)

        self.brand_icon_label = QLabel(self._brand_box)
        self.brand_icon_label.setFixedSize(18, 18)
        self.brand_icon_label.setPixmap(build_header_badge_pixmap(self._palette, size=18))
        brand_layout.addWidget(self.brand_icon_label)

        self.brand_label = QLabel("STLIPSEVEN // FIELD — ARCHIVE MANAGER", self._brand_box)
        self.brand_label.setObjectName("FieldBrandLabel")
        brand_layout.addWidget(self.brand_label)
        brand_layout.addStretch(1)

        usb_pill = QHBoxLayout()
        usb_pill.setContentsMargins(0, 0, 0, 0)
        usb_pill.setSpacing(4)
        self.usb_led = QLabel("●", self._brand_box)
        self.usb_led.setFont(_mono_font(10.0, bold=True))
        self.usb_status_label = QLabel("USB: IDLE", self._brand_box)
        self.usb_status_label.setObjectName("FieldMutedLabel")
        usb_pill.addWidget(self.usb_led)
        usb_pill.addWidget(self.usb_status_label)
        brand_layout.addLayout(usb_pill)

        self._source_switch_box = QWidget(self._header_frame)
        src_sw_layout = QHBoxLayout(self._source_switch_box)
        src_sw_layout.setContentsMargins(0, 0, 0, 0)
        src_sw_layout.setSpacing(4)

        self.library_mode_btn = FieldButton("LIBRARY", variant="pill", parent=self._source_switch_box, palette=self._palette)
        self.library_mode_btn.setCheckable(True)
        self.library_mode_btn.clicked.connect(lambda: self._set_source_mode("library"))

        self.tp7_mode_btn = FieldButton("TP-7 USB", variant="pill", parent=self._source_switch_box, palette=self._palette)
        self.tp7_mode_btn.setCheckable(True)
        self.tp7_mode_btn.clicked.connect(lambda: self._set_source_mode("tp7"))

        src_sw_layout.addWidget(self.library_mode_btn)
        src_sw_layout.addWidget(self.tp7_mode_btn)

        self._chrome_box = QWidget(self._header_frame)
        chrome_layout = QHBoxLayout(self._chrome_box)
        chrome_layout.setContentsMargins(0, 0, 0, 0)
        chrome_layout.setSpacing(4)

        cur_family, cur_badge = self._font_choices[self._font_index]
        self.font_cycle_btn = FieldButton(
            f"Aa {cur_badge}",
            variant="default",
            parent=self._chrome_box,
            palette=self._palette,
        )
        self.font_cycle_btn.setToolTip(f"UI Font: {cur_family} (click to cycle)")
        self.font_cycle_btn.clicked.connect(self.cycle_font)

        self.layout_toggle_btn = FieldButton("⊟ COMPACT", variant="default", parent=self._chrome_box, palette=self._palette)
        self.layout_toggle_btn.clicked.connect(self.toggle_compact)

        self.theme_toggle_btn = FieldButton("◐ WHITE / BLACK", variant="default", parent=self._chrome_box, palette=self._palette)
        self.theme_toggle_btn.clicked.connect(self.toggle_theme)

        chrome_layout.addWidget(self.font_cycle_btn)
        chrome_layout.addWidget(self.layout_toggle_btn)
        chrome_layout.addWidget(self.theme_toggle_btn)

        self._root_layout.addWidget(self._header_frame)

        # 2. Recessed OLED Readout Bar
        self.oled = OLEDStatusWidget(root, palette=self._palette, compact=self._compact)
        self._root_layout.addWidget(self.oled)

        # 3. Main Body (Two-Deck Console vs Single-Column Compact Strip)
        self._body_widget = QWidget(root)
        self._body_grid = QGridLayout(self._body_widget)
        self._body_grid.setContentsMargins(0, 0, 0, 0)
        self._body_grid.setSpacing(6)
        self._root_layout.addWidget(self._body_widget, 1)

        # 3A. Left Browser Deck (Unified LIBRARY | TP-7 USB Table)
        self._source_deck = _BackupDropPanel(self._body_widget)
        self._source_deck.setObjectName("FieldDeck")
        self._source_deck.backup_dropped.connect(self.load_wav)
        source_deck_layout = QVBoxLayout(self._source_deck)
        source_deck_layout.setContentsMargins(8, 8, 8, 8)
        source_deck_layout.setSpacing(6)

        # Toolbar stack switches between LIBRARY and TP-7 USB headers
        self._source_stack = QStackedWidget(self._source_deck)
        self._source_stack.setMaximumHeight(96)
        source_deck_layout.addWidget(self._source_stack, 0)

        # Toolbar Page 0: LIBRARY
        lib_hdr = QWidget(self._source_stack)
        lib_hdr_layout = QVBoxLayout(lib_hdr)
        lib_hdr_layout.setContentsMargins(0, 0, 0, 0)
        lib_hdr_layout.setSpacing(4)

        lib_dir_row = QHBoxLayout()
        lib_dir_row.setSpacing(4)
        self.library_dir_edit = QLineEdit(str(self._library_dir), lib_hdr)
        self.library_dir_edit.setMinimumWidth(40)
        self.library_dir_edit.setPlaceholderText("Library folder...")
        self.library_dir_edit.setToolTip(str(self._library_dir))
        self.library_dir_edit.editingFinished.connect(self._on_library_dir_edited)
        self.library_browse_btn = FieldButton("FOLDER...", variant="default", parent=lib_hdr, palette=self._palette)
        self.library_browse_btn.clicked.connect(self._choose_library_dir)
        self.library_scan_btn = FieldButton("SCAN", variant="blue", parent=lib_hdr, palette=self._palette)
        self.library_scan_btn.setToolTip("Scan or rescan the selected library folder (click STOP while scanning)")
        self.library_scan_btn.clicked.connect(self._on_library_scan_or_stop_clicked)
        self.browse_wav_btn = FieldButton("OPEN...", variant="default", parent=lib_hdr, palette=self._palette)
        self.browse_wav_btn.setToolTip("Open a single .wav, .mka, .tp7/, or .wv file")
        self.browse_wav_btn.clicked.connect(self._browse_wav_file)
        lib_dir_row.addWidget(self.library_dir_edit, 1)
        lib_dir_row.addWidget(self.library_browse_btn, 0)
        lib_dir_row.addWidget(self.library_scan_btn, 0)
        lib_dir_row.addWidget(self.browse_wav_btn, 0)
        lib_hdr_layout.addLayout(lib_dir_row)

        lib_filter_row = QHBoxLayout()
        lib_filter_row.setSpacing(4)
        self.library_filter_edit = QLineEdit(lib_hdr)
        self.library_filter_edit.setMinimumWidth(40)
        self.library_filter_edit.setPlaceholderText("Filter recordings & archives...")
        self.library_filter_edit.textChanged.connect(self._populate_library_table)
        self.library_count_label = QLabel("0 ITEMS", lib_hdr)
        self.library_count_label.setObjectName("FieldMutedLabel")
        self.library_view_btn = FieldButton("EXT", variant="pill", parent=lib_hdr, palette=self._palette)
        self.library_view_btn.setCheckable(True)
        self.library_view_btn.setChecked(self._tp7_extended_view)
        self.library_view_btn.setToolTip("Toggle Extended Columns (Active, BPM, Key, Duration)")
        self.library_view_btn.clicked.connect(lambda _checked=False: self.toggle_tp7_extended_view())
        lib_filter_row.addWidget(self.library_filter_edit, 1)
        lib_filter_row.addWidget(self.library_count_label, 0)
        lib_filter_row.addWidget(self.library_view_btn, 0)
        lib_hdr_layout.addLayout(lib_filter_row)
        self._source_stack.addWidget(lib_hdr)

        # Toolbar Page 1: TP-7 USB
        tp7_hdr = QWidget(self._source_stack)
        tp7_hdr_layout = QVBoxLayout(tp7_hdr)
        tp7_hdr_layout.setContentsMargins(0, 0, 0, 0)
        tp7_hdr_layout.setSpacing(4)

        tp7_top = QHBoxLayout()
        tp7_top.setSpacing(4)
        self.tp7_device_label = QLabel("TP-7 USB // NOT SCANNED", tp7_hdr)
        self.tp7_device_label.setObjectName("FieldSectionLabel")
        self.tp7_mini_reel = MiniTP7ReelWidget(tp7_hdr, palette=self._palette)
        self.tp7_view_btn = FieldButton("EXT", variant="pill", parent=tp7_hdr, palette=self._palette)
        self.tp7_view_btn.setCheckable(True)
        self.tp7_view_btn.setChecked(self._tp7_extended_view)
        self.tp7_view_btn.setToolTip("Toggle Extended TP-7 Recording List View")
        self.tp7_view_btn.clicked.connect(lambda _checked=False: self.toggle_tp7_extended_view())
        self.scan_tp7_btn = FieldButton("SCAN TP-7", variant="blue", parent=tp7_hdr, palette=self._palette)
        self.scan_tp7_btn.clicked.connect(self.scan_tp7)
        tp7_top.addWidget(self.tp7_device_label, 1)
        tp7_top.addWidget(self.tp7_mini_reel, 0)
        tp7_top.addWidget(self.tp7_view_btn, 0)
        tp7_top.addWidget(self.scan_tp7_btn, 0)
        tp7_hdr_layout.addLayout(tp7_top)

        self.tp7_notice_label = QLabel("", tp7_hdr)
        self.tp7_notice_label.setWordWrap(True)
        self.tp7_notice_label.setVisible(False)
        tp7_hdr_layout.addWidget(self.tp7_notice_label)
        self._source_stack.addWidget(tp7_hdr)

        # Unified browser table shared by both LIBRARY and TP-7 USB
        self.browser_table = QTableWidget(0, 4, self._source_deck)
        self._configure_tp7_table(self.browser_table, multi_select=True)
        self.browser_table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.browser_table.itemSelectionChanged.connect(self._on_browser_selection_changed)
        self.tp7_table = self.browser_table
        source_deck_layout.addWidget(self.browser_table, 1)

        # Bottom action stack switches between LIBRARY batch bar and TP-7 USB action bar
        self._browser_actions_stack = QStackedWidget(self._source_deck)
        self._browser_actions_stack.setMaximumHeight(38)
        source_deck_layout.addWidget(self._browser_actions_stack, 0)

        lib_actions_w = QWidget(self._browser_actions_stack)
        lib_actions = QHBoxLayout(lib_actions_w)
        lib_actions.setContentsMargins(0, 0, 0, 0)
        lib_actions.setSpacing(4)
        self.batch_repack_fmt_btn = FieldButton("REPACK TO: MKA", variant="blue", parent=lib_actions_w, palette=self._palette)
        self.batch_repack_fmt_btn.setMinimumWidth(116)
        self.batch_repack_fmt_btn.setToolTip("Cycle target archive format: MKA, TP7 (FLAC), WV, or WAV")
        self.batch_repack_fmt_btn.clicked.connect(self._cycle_repack_format)
        self.batch_repack_btn = FieldButton("REPACK", variant="default", parent=lib_actions_w, palette=self._palette)
        self.batch_repack_btn.clicked.connect(self.repack_selected_library_items)
        self.batch_extract_btn = FieldButton("EXTRACT STEMS", variant="orange", parent=lib_actions_w, palette=self._palette)
        self.batch_extract_btn.clicked.connect(self.extract_selected_library_items)
        self.library_reveal_btn = FieldButton("REVEAL", variant="default", parent=lib_actions_w, palette=self._palette)
        self.library_reveal_btn.clicked.connect(self._reveal_selected_library_item)
        lib_actions.addWidget(self.batch_repack_fmt_btn, 0)
        lib_actions.addWidget(self.batch_repack_btn, 1)
        lib_actions.addWidget(self.batch_extract_btn, 1)
        lib_actions.addWidget(self.library_reveal_btn, 0)
        self._browser_actions_stack.addWidget(lib_actions_w)

        tp7_actions_w = QWidget(self._browser_actions_stack)
        tp7_actions = QHBoxLayout(tp7_actions_w)
        tp7_actions.setContentsMargins(0, 0, 0, 0)
        tp7_actions.setSpacing(4)
        self.tp7_inspect_btn = FieldButton("INSPECT", variant="default", parent=tp7_actions_w, palette=self._palette)
        self.tp7_inspect_btn.clicked.connect(self.inspect_selected_tp7)
        self.tp7_inspect_btn.setEnabled(False)
        self.tp7_backup_fmt_btn = FieldButton("PACK: MKA", variant="blue", parent=tp7_actions_w, palette=self._palette)
        self.tp7_backup_fmt_btn.setToolTip("Cycle backup pack format: MKA, TP7 (FLAC), or WV")
        self.tp7_backup_fmt_btn.clicked.connect(self._cycle_backup_format)
        self.tp7_backup_btn = FieldButton("BACKUP SELECTED", variant="default", parent=tp7_actions_w, palette=self._palette)
        self.tp7_backup_btn.clicked.connect(self.backup_selected_tp7)
        self.tp7_backup_btn.setEnabled(False)
        self.tp7_backup_all_btn = FieldButton("BACKUP ALL", variant="blue", parent=tp7_actions_w, palette=self._palette)
        self.tp7_backup_all_btn.clicked.connect(self.backup_all_tp7)
        self.tp7_backup_all_btn.setEnabled(False)
        self.tp7_pull_btn = FieldButton("PULL", variant="orange", parent=tp7_actions_w, palette=self._palette)
        self.tp7_pull_btn.clicked.connect(self.pull_selected_tp7)
        self.tp7_pull_btn.setEnabled(False)
        tp7_actions.addWidget(self.tp7_inspect_btn, 0)
        tp7_actions.addWidget(self.tp7_backup_fmt_btn, 0)
        tp7_actions.addWidget(self.tp7_backup_btn, 1)
        tp7_actions.addWidget(self.tp7_backup_all_btn, 1)
        tp7_actions.addWidget(self.tp7_pull_btn, 0)
        self._browser_actions_stack.addWidget(tp7_actions_w)

        # 3B. Right Inspector Deck: TRACK ANALYZER & ROUGH/CUT PREP
        self._mixer_deck = QFrame(self._body_widget)
        self._mixer_deck.setObjectName("FieldDeck")
        mixer_layout = QVBoxLayout(self._mixer_deck)
        mixer_layout.setContentsMargins(8, 8, 8, 8)
        mixer_layout.setSpacing(6)

        inspector_top = QHBoxLayout()
        inspector_top.setSpacing(6)
        self.inspector_title_label = QLabel("TRACK ANALYZER & ROUGH/CUT PREP", self._mixer_deck)
        self.inspector_title_label.setObjectName("FieldSectionLabel")
        self.wav_path_edit = QLineEdit(self._mixer_deck)
        self.wav_path_edit.setMinimumWidth(40)
        self.wav_path_edit.setReadOnly(True)
        self.wav_path_edit.setPlaceholderText("Select a recording or archive from LIBRARY...")
        if self._current_wav_path is not None:
            self.wav_path_edit.setText(self._current_wav_path.name)
            self.wav_path_edit.setToolTip(str(self._current_wav_path))
            self.wav_path_edit.setCursorPosition(0)
        self.reel = MiniTP7ReelWidget(self._mixer_deck, palette=self._palette)
        inspector_top.addWidget(self.inspector_title_label, 0)
        inspector_top.addWidget(self.wav_path_edit, 1)
        inspector_top.addWidget(self.reel, 0)
        mixer_layout.addLayout(inspector_top)

        # Meter Bay (switches LeftToRight <-> TopToBottom via QBoxLayout)
        self._meters_scroll = QScrollArea(self._mixer_deck)
        self._meters_scroll.setWidgetResizable(True)
        self._meters_scroll.setFrameShape(QFrame.Shape.NoFrame)

        self._meters_container = QWidget(self._meters_scroll)
        self._meters_box = QBoxLayout(QBoxLayout.Direction.LeftToRight, self._meters_container)
        self._meters_box.setContentsMargins(0, 0, 0, 0)
        self._meters_box.setSpacing(5)

        self.meter_strips: list[TX6StereoMeterStrip] = []
        for idx in range(1, 7):
            strip = TX6StereoMeterStrip(idx, parent=self._meters_container, palette=self._palette, compact=self._compact)
            strip.name_changed.connect(self._on_strip_name_changed)
            strip.tempo_anchor_clicked.connect(self._on_tempo_anchor_clicked)
            self.meter_strips.append(strip)
            self._meters_box.addWidget(strip, 1)

        self._meters_scroll.setWidget(self._meters_container)
        mixer_layout.addWidget(self._meters_scroll, 1)

        mixer_layout.addWidget(make_hairline(Qt.Orientation.Horizontal, self._mixer_deck))

        # Parameters & Export Panel
        self._params_panel = QWidget(self._mixer_deck)
        self._params_grid = QGridLayout(self._params_panel)
        self._params_grid.setContentsMargins(0, 0, 0, 0)
        self._params_grid.setHorizontalSpacing(6)
        self._params_grid.setVerticalSpacing(5)

        # Silence gate threshold row
        self._thr_box = QWidget(self._params_panel)
        thr_layout = QHBoxLayout(self._thr_box)
        thr_layout.setContentsMargins(0, 0, 0, 0)
        thr_layout.setSpacing(6)

        thr_tip = (
            "Silence gate threshold (dBFS): tracks peaking below the dashed red line on the meters "
            "are marked SILENT and omitted from extracted stems."
        )
        self.threshold_title = QLabel("SILENCE GATE", self._thr_box)
        self.threshold_title.setObjectName("FieldSectionLabel")
        self.threshold_title.setToolTip(thr_tip)
        self.threshold_slider = QSlider(Qt.Orientation.Horizontal, self._thr_box)
        self.threshold_slider.setRange(-90, -20)
        self.threshold_slider.setToolTip(thr_tip)
        slider_init = int(round(max(-90.0, min(-20.0, self._threshold_db))))
        self.threshold_slider.setValue(slider_init)
        self.threshold_slider.valueChanged.connect(self._on_threshold_changed)

        self.threshold_value_label = QLabel(f"{self._threshold_db:.0f} dB", self._thr_box)
        self.threshold_value_label.setObjectName("FieldValueLabel")
        self.threshold_value_label.setMinimumWidth(46)
        self.threshold_value_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.threshold_value_label.setToolTip(thr_tip)

        thr_layout.addWidget(self.threshold_title)
        thr_layout.addWidget(self.threshold_slider, 1)
        thr_layout.addWidget(self.threshold_value_label)

        # BPM / Key / Name overrides
        self._meta_box = QWidget(self._params_panel)
        meta_layout = QHBoxLayout(self._meta_box)
        meta_layout.setContentsMargins(0, 0, 0, 0)
        meta_layout.setSpacing(6)

        self.bpm_label = QLabel("BPM", self._meta_box)
        self.bpm_label.setObjectName("FieldSectionLabel")
        self.bpm_edit = QLineEdit(self._meta_box)
        self.bpm_edit.setPlaceholderText("AUTO")
        self.bpm_edit.editingFinished.connect(self._reapply_in_memory)

        self.key_label = QLabel("KEY", self._meta_box)
        self.key_label.setObjectName("FieldSectionLabel")
        self.key_edit = QLineEdit(self._meta_box)
        self.key_edit.setPlaceholderText("AUTO")
        self.key_edit.editingFinished.connect(self._reapply_in_memory)

        self.name_label = QLabel("NAME", self._meta_box)
        self.name_label.setObjectName("FieldSectionLabel")
        self.project_name_edit = QLineEdit(self._meta_box)
        self.project_name_edit.setMinimumWidth(40)
        self.project_name_edit.setPlaceholderText("AUTO (WAV STEM)")

        meta_layout.addWidget(self.bpm_label)
        meta_layout.addWidget(self.bpm_edit)
        meta_layout.addWidget(self.key_label)
        meta_layout.addWidget(self.key_edit)
        meta_layout.addWidget(self.name_label)
        meta_layout.addWidget(self.project_name_edit, 1)

        # Option pills centered on one row (PROFILE, INCLUDE SILENT, DELETE SOURCE)
        self._options_box = QWidget(self._params_panel)
        opts_layout = QHBoxLayout(self._options_box)
        opts_layout.setContentsMargins(0, 0, 0, 0)
        opts_layout.setSpacing(6)

        self.profile_btn = FieldButton("PROFILE: DEFAULT", variant="pill", parent=self._options_box, palette=self._palette)
        self.profile_btn.setToolTip("Toggle track naming preset: DEFAULT vs OP-XY (maps Ch 1-2 to OP-XY Submix)")
        self.profile_btn.clicked.connect(self.toggle_profile)

        self.include_silent_btn = FieldButton("INCLUDE SILENT", variant="pill", parent=self._options_box, palette=self._palette)
        self.include_silent_btn.setCheckable(True)
        self.include_silent_btn.setChecked(bool(self._init_cfg.include_silent))
        self.include_silent_btn.setToolTip("Include silent stereo pairs when extracting stems")
        self.include_silent_btn.clicked.connect(lambda _c=False: self._save_preferences())

        self.delete_source_btn = FieldButton("DELETE SOURCE", variant="pill", parent=self._options_box, palette=self._palette)
        self.delete_source_btn.setCheckable(True)
        self.delete_source_btn.setChecked(False)
        self.delete_source_btn.setToolTip("Delete original source after verified repack (never persisted)")
        self.delete_source_btn.clicked.connect(self._on_delete_source_toggled)

        opts_layout.addStretch(1)
        opts_layout.addWidget(self.profile_btn)
        opts_layout.addWidget(self.include_silent_btn)
        opts_layout.addWidget(self.delete_source_btn)
        opts_layout.addStretch(1)

        # Output directory (stems_output_dir) + primary Extract button
        self._output_box = QWidget(self._params_panel)
        out_layout = QHBoxLayout(self._output_box)
        out_layout.setContentsMargins(0, 0, 0, 0)
        out_layout.setSpacing(4)

        out_lbl = QLabel("OUT DIR", self._output_box)
        out_lbl.setObjectName("FieldSectionLabel")
        self.output_dir_edit = QLineEdit(str(self._stems_output_dir), self._output_box)
        self.output_dir_edit.setMinimumWidth(40)
        self.output_dir_edit.setPlaceholderText("Stems output directory...")
        self.output_dir_edit.editingFinished.connect(self._save_preferences)
        self.output_choose_btn = FieldButton("OUT...", variant="default", parent=self._output_box, palette=self._palette)
        self.output_choose_btn.clicked.connect(self._choose_output_dir)

        self.extract_btn = FieldButton("EXTRACT STEMS", variant="orange", parent=self._output_box, palette=self._palette)
        self.extract_btn.setToolTip("Extract active 2-ch WAV stems + stems.json sidecar for roughcut")
        self.extract_btn.clicked.connect(self.extract_current_stems)

        out_layout.addWidget(out_lbl)
        out_layout.addWidget(self.output_dir_edit, 1)
        out_layout.addWidget(self.output_choose_btn, 0)
        out_layout.addWidget(self.extract_btn, 0)

        # Secondary actions + subtle DAW Exporter link
        self._post_box = QWidget(self._params_panel)
        post_layout = QHBoxLayout(self._post_box)
        post_layout.setContentsMargins(0, 0, 0, 0)
        post_layout.setSpacing(4)

        self.reveal_finder_btn = FieldButton("SHOW IN FINDER", variant="default", parent=self._post_box, palette=self._palette)
        self.reveal_finder_btn.clicked.connect(self._reveal_in_finder)

        self.legacy_daw_link_btn = FieldButton("DAW Exporter", variant="default", parent=self._post_box, palette=self._palette)
        self.legacy_daw_link_btn.setFlat(True)
        self.legacy_daw_link_btn.setToolTip("Open Ableton Live / Logic Pro DAW Exporter dialog")
        self.legacy_daw_link_btn.clicked.connect(self.open_legacy_daw_dialog)

        post_layout.addWidget(self.reveal_finder_btn)
        post_layout.addStretch(1)
        post_layout.addWidget(self.legacy_daw_link_btn)

        mixer_layout.addWidget(self._params_panel, 0)

    @staticmethod
    def _configure_tp7_table(table: QTableWidget, *, multi_select: bool = False) -> None:
        table.setFont(_mono_font(10.0, bold=False))
        table.setWordWrap(False)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection
            if multi_select
            else QAbstractItemView.SelectionMode.SingleSelection
        )
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setAlternatingRowColors(True)
        v_hdr = table.verticalHeader()
        if v_hdr is not None:
            v_hdr.setVisible(False)
            v_hdr.setDefaultSectionSize(22)
        h_hdr = table.horizontalHeader()
        if h_hdr is not None:
            h_hdr.setFont(_mono_font(9.0, bold=True))
            h_hdr.setSectionsClickable(True)
            h_hdr.setSortIndicatorShown(True)
            h_hdr.setSortIndicator(-1, Qt.SortOrder.AscendingOrder)

    def _arrange_body_decks(self) -> None:
        compact = self._compact

        while self._body_grid.count():
            self._body_grid.takeAt(0)

        self._source_deck.setVisible(True)
        self._mixer_deck.setVisible(True)

        if compact:
            self._source_deck.setMinimumWidth(0)
            self._source_deck.setMaximumWidth(16777215)
            self._source_deck.setMinimumHeight(180)
            self._source_deck.setMaximumHeight(16777215)
            self._mixer_deck.setMinimumWidth(0)
            self._mixer_deck.setMaximumWidth(16777215)
            self._mixer_deck.setSizePolicy(
                QSizePolicy.Policy.Expanding,
                QSizePolicy.Policy.Fixed,
            )
            self._meters_box.setDirection(QBoxLayout.Direction.TopToBottom)
            self._meters_box.setSpacing(3)
            self._meters_scroll.setFixedHeight(254)

            self._body_grid.addWidget(self._source_deck, 0, 0)
            self._body_grid.addWidget(self._mixer_deck, 1, 0)
            self._body_grid.setColumnStretch(0, 1)
            self._body_grid.setColumnStretch(1, 0)
            self._body_grid.setRowStretch(0, 1)
            self._body_grid.setRowStretch(1, 0)
        else:
            self._source_deck.setMinimumHeight(0)
            self._source_deck.setMaximumHeight(16777215)
            self._update_source_deck_width()
            self._mixer_deck.setFixedWidth(576)
            self._mixer_deck.setSizePolicy(
                QSizePolicy.Policy.Fixed,
                QSizePolicy.Policy.Expanding,
            )
            self._meters_box.setDirection(QBoxLayout.Direction.LeftToRight)
            self._meters_box.setSpacing(5)
            self._meters_scroll.setMinimumHeight(216)
            self._meters_scroll.setMaximumHeight(16777215)

            self._body_grid.addWidget(self._source_deck, 0, 0)
            self._body_grid.addWidget(self._mixer_deck, 0, 1)
            self._body_grid.setColumnStretch(0, 1)
            self._body_grid.setColumnStretch(1, 0)
            self._body_grid.setRowStretch(0, 1)
            self._body_grid.setRowStretch(1, 0)

    def _arrange_layout(self) -> None:
        compact = self._compact

        while self._header_grid.count():
            self._header_grid.takeAt(0)
        if compact:
            self.brand_label.setText("STLIPSEVEN")
            self.layout_toggle_btn.setText("⊞ CONSOLE")
            self._header_grid.addWidget(self._brand_box, 0, 0)
            self._header_grid.addWidget(self._chrome_box, 0, 1, Qt.AlignmentFlag.AlignRight)
            self._header_grid.addWidget(self._source_switch_box, 1, 0, 1, 2)
            self._header_grid.setColumnStretch(0, 1)
            self._header_grid.setColumnStretch(1, 0)
        else:
            self.brand_label.setText("STLIPSEVEN // FIELD — ARCHIVE MANAGER")
            self.layout_toggle_btn.setText("⊟ COMPACT")
            self._header_grid.addWidget(self._brand_box, 0, 0)
            self._header_grid.addWidget(self._source_switch_box, 0, 1)
            self._header_grid.addWidget(self._chrome_box, 0, 2, Qt.AlignmentFlag.AlignRight)
            self._header_grid.setColumnStretch(0, 1)
            self._header_grid.setColumnStretch(1, 0)
            self._header_grid.setColumnStretch(2, 1)

        self._arrange_body_decks()

        while self._params_grid.count():
            self._params_grid.takeAt(0)

        if compact:
            self.name_label.setVisible(False)
            self.bpm_edit.setMaximumWidth(86)
            self.key_edit.setMaximumWidth(96)
            self._params_grid.addWidget(self._thr_box, 0, 0)
            self._params_grid.addWidget(self._meta_box, 1, 0)
            self._params_grid.addWidget(self._options_box, 2, 0)
            self._params_grid.addWidget(self._output_box, 3, 0)
            self._params_grid.addWidget(self._post_box, 4, 0)
            self._params_grid.setColumnStretch(0, 1)
            self._params_grid.setColumnStretch(1, 0)
        else:
            self.name_label.setVisible(True)
            self.bpm_edit.setMaximumWidth(118)
            self.key_edit.setMaximumWidth(140)
            self._params_grid.addWidget(self._thr_box, 0, 0, 1, 2)
            self._params_grid.addWidget(self._meta_box, 1, 0, 1, 2)
            self._params_grid.addWidget(self._options_box, 2, 0, 1, 2)
            self._params_grid.addWidget(self._output_box, 3, 0, 1, 2)
            self._params_grid.addWidget(self._post_box, 4, 0, 1, 2)
            self._params_grid.setColumnStretch(0, 1)
            self._params_grid.setColumnStretch(1, 1)

        self.oled.set_compact(compact)
        for strip in self.meter_strips:
            strip.set_compact(compact)

    # ------------------------------------------------------------------
    # Theme & Layout Modes
    # ------------------------------------------------------------------

    @property
    def current_palette(self) -> FieldPalette:
        return self._palette

    def _update_source_deck_width(self) -> None:
        self._source_deck.setMaximumWidth(16777215)
        if self._compact:
            self._source_deck.setMinimumWidth(0)
            return
        min_w = 480 if self._tp7_extended_view else 380
        self._source_deck.setMinimumWidth(min_w)

    def _target_window_size(self) -> tuple[int, int]:
        ext_wide = bool(self._tp7_extended_view)
        if self._compact:
            return (740, COMPACT_WINDOW_SIZE[1]) if ext_wide else COMPACT_WINDOW_SIZE
        return (1400, CONSOLE_WINDOW_SIZE[1]) if ext_wide else CONSOLE_WINDOW_SIZE

    def _is_fullscreen_or_maximized(self) -> bool:
        full_or_max = Qt.WindowState.WindowFullScreen | Qt.WindowState.WindowMaximized
        return bool(self.isFullScreen() or self.isMaximized() or (self.windowState() & full_or_max))

    def _activate_body_layouts(self) -> None:
        if (main_l := self.layout()) is not None:
            main_l.invalidate()
        for layout in (
            self._header_grid,
            self._params_grid,
            self._body_grid,
            self._root_layout,
        ):
            layout.invalidate()

        for widget in (
            self._source_deck,
            self._mixer_deck,
            self._source_stack.currentWidget(),
            self._browser_actions_stack.currentWidget(),
        ):
            if widget is not None and (wl := widget.layout()) is not None:
                wl.invalidate()

        cw = self.centralWidget()
        if cw is not None and self.isVisible() and cw.size() != self.size():
            cw.setGeometry(self.rect())

        if (main_l := self.layout()) is not None:
            main_l.activate()
        if cw is not None and (root_l := cw.layout()) is not None:
            root_l.activate()
        if (body_l := self._body_widget.layout()) is not None:
            body_l.activate()
        for deck in (self._source_deck, self._mixer_deck):
            if deck.isVisible() and (dl := deck.layout()) is not None:
                dl.activate()
        if (stack_cur := self._source_stack.currentWidget()) is not None and (sl := stack_cur.layout()) is not None:
            sl.activate()

        self._body_widget.updateGeometry()
        self._body_widget.update()
        if cw is not None:
            cw.updateGeometry()
            cw.update()
        self._resize_browser_table_columns()

    def _sync_window_size(self) -> None:
        main_l = self.layout()
        if self._is_fullscreen_or_maximized():
            if main_l is not None:
                main_l.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
            self._root_layout.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
            self.setMinimumSize(0, 0)
        else:
            if main_l is not None:
                main_l.setSizeConstraint(QLayout.SizeConstraint.SetDefaultConstraint)
            self._root_layout.setSizeConstraint(QLayout.SizeConstraint.SetDefaultConstraint)
            if self._compact:
                self.setMinimumSize(488, 680)
            elif self._tp7_extended_view:
                self.setMinimumSize(1100, 600)
            else:
                self.setMinimumSize(1000, 600)
            self.resize(*self._target_window_size())
        self._activate_body_layouts()
        if self._is_fullscreen_or_maximized() and self.isVisible():
            QTimer.singleShot(0, self._activate_body_layouts)

    @property
    def is_compact(self) -> bool:
        return self._compact

    def apply_theme(self, theme: str) -> None:
        self._palette = get_palette(theme)
        self.setStyleSheet(build_stylesheet(self._palette, font_family=get_active_mono_font_family()))
        app_icon = build_app_qicon(self._palette)
        self.setWindowIcon(app_icon)
        qapp = QApplication.instance()
        if isinstance(qapp, QApplication):
            qapp.setWindowIcon(app_icon)
        self.brand_icon_label.setPixmap(build_header_badge_pixmap(self._palette, size=18))
        self.oled.set_palette(self._palette)
        self.reel.set_palette(self._palette)
        if hasattr(self, "tp7_mini_reel"):
            self.tp7_mini_reel.set_palette(self._palette)
        for strip in self.meter_strips:
            strip.set_palette(self._palette)
        for btn in (
            self.library_mode_btn,
            self.tp7_mode_btn,
            self.font_cycle_btn,
            self.layout_toggle_btn,
            self.theme_toggle_btn,
            self.library_browse_btn,
            self.library_scan_btn,
            self.library_view_btn,
            self.browse_wav_btn,
            self.batch_repack_fmt_btn,
            self.batch_repack_btn,
            self.batch_extract_btn,
            self.library_reveal_btn,
            self.tp7_view_btn,
            self.scan_tp7_btn,
            self.tp7_inspect_btn,
            self.tp7_backup_fmt_btn,
            self.tp7_backup_btn,
            self.tp7_backup_all_btn,
            self.tp7_pull_btn,
            self.profile_btn,
            self.include_silent_btn,
            self.delete_source_btn,
            self.output_choose_btn,
            self.extract_btn,
            self.reveal_finder_btn,
            self.legacy_daw_link_btn,
        ):
            btn.set_palette(self._palette)
        self.theme_toggle_btn.setText("◐ BLACK" if self._palette.name == "white" else "◐ WHITE")
        self._sync_repack_format_buttons()
        self._sync_backup_format_button()
        self._style_tp7_notice()
        if self._source_mode == "library" and self._library_items:
            self._populate_library_table()
        if self._legacy_dialog is not None and self._legacy_dialog.isVisible():
            self._legacy_dialog.sync_from_window()
        if self._busy and not self._quiet_status_poll:
            self._update_led_blink_state()
        else:
            self._refresh_usb_led_color()

    def toggle_theme(self) -> None:
        next_theme = "black" if self._palette.name == "white" else "white"
        self.apply_theme(next_theme)
        self._save_preferences()

    def cycle_font(self) -> None:
        if not self._font_choices:
            return
        self._font_index = (self._font_index + 1) % len(self._font_choices)
        family, badge = self._font_choices[self._font_index]
        self.apply_font_family(family, label=badge)

    def apply_font_family(self, family: str, label: str | None = None) -> None:
        cleaned = str(family).strip()
        if not cleaned:
            return
        set_active_mono_font_family(cleaned)
        badge = label
        for idx, (fam, lbl) in enumerate(self._font_choices):
            if fam.lower() == cleaned.lower():
                self._font_index = idx
                if badge is None:
                    badge = lbl
                break
        if badge is None:
            badge = cleaned.split()[0][:5].upper()
        self.font_cycle_btn.setText(f"Aa {badge}")
        self.font_cycle_btn.setToolTip(f"UI Font: {cleaned} (click to cycle)")
        self.setStyleSheet(build_stylesheet(self._palette, font_family=cleaned))
        self.usb_led.setFont(_mono_font(10.0, bold=True))
        for strip in self.meter_strips:
            strip.refresh_fonts()
        self.browser_table.setFont(_mono_font(10.0, bold=False))
        h_hdr = self.browser_table.horizontalHeader()
        if h_hdr is not None:
            h_hdr.setFont(_mono_font(9.0, bold=True))
        self.oled.update()
        self.reel.update()
        self._resize_browser_table_columns()

    def set_compact(self, compact: bool) -> None:
        self._compact = bool(compact)
        self._arrange_layout()
        self._sync_window_size()
        self._save_preferences()

    def toggle_compact(self) -> None:
        self.set_compact(not self._compact)

    # ------------------------------------------------------------------
    # State Helpers
    # ------------------------------------------------------------------

    def _set_source_mode(self, mode: str, trigger_scan: bool = True) -> None:
        prev_mode = getattr(self, "_source_mode", None)
        raw = str(mode or "library").strip().lower()
        if raw == "tp7":
            self._source_mode = "tp7"
        else:
            self._source_mode = "library"
        is_tp7 = self._source_mode == "tp7"
        self._source_stack.setCurrentIndex(1 if is_tp7 else 0)
        self._browser_actions_stack.setCurrentIndex(1 if is_tp7 else 0)
        self.library_mode_btn.setChecked(not is_tp7)
        self.tp7_mode_btn.setChecked(is_tp7)
        h_hdr = self.browser_table.horizontalHeader()
        if h_hdr is not None:
            h_hdr.setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        if prev_mode is not None and prev_mode != self._source_mode:
            was_blocked = self.browser_table.blockSignals(True)
            try:
                self.browser_table.clearSelection()
                self.browser_table.setRowCount(0)
            finally:
                self.browser_table.blockSignals(was_blocked)
        self._arrange_body_decks()
        self._sync_window_size()
        if is_tp7:
            self._populate_tp7_table()
            if trigger_scan and not self._tp7_files and not self._busy:
                self.refresh_tp7_status()
        else:
            self._populate_library_table()
        self._save_preferences()

    def toggle_profile(self) -> None:
        self._profile = "opxy" if self._profile == "default" else "default"
        self._sync_profile_button()
        self._reapply_in_memory()
        self._save_preferences()

    def _sync_profile_button(self) -> None:
        label = "PROFILE: OP-XY" if self._profile == "opxy" else "PROFILE: DEFAULT"
        self.profile_btn.setText(label)
        self.profile_btn.setChecked(self._profile == "opxy")

    def _sync_format_button(self, btn: FieldButton | None, prefix: str, fmt: str) -> None:
        if btn is None:
            return
        tag, variant, green_fill = {
            "wv": ("WV", "orange", False),
            "mka": ("MKA", "blue", False),
            "wav": ("WAV", "default", False),
        }.get(fmt, ("TP7", "default", True))
        btn.setText(f"{prefix}: {tag}")
        btn.set_active_accent(None)
        btn.set_variant(variant)
        if green_fill:
            g = self._palette.green
            btn.setStyleSheet(
                f"background-color: {g}; color: #FFFFFF; border: 1px solid {g}; "
                "border-radius: 2px; padding: 4px 10px; font-size: 10px; font-weight: 700; letter-spacing: 0.4px;"
            )

    def _sync_repack_format_buttons(self) -> None:
        self._sync_format_button(getattr(self, "batch_repack_fmt_btn", None), "REPACK TO", self._repack_format)

    def _sync_backup_format_button(self) -> None:
        self._sync_format_button(getattr(self, "tp7_backup_fmt_btn", None), "PACK", self._backup_format)

    def _cycle_backup_format(self) -> None:
        cycle = ["mka", "flac", "wv"] if is_mka_supported() else ["flac", "wv"]
        if self._backup_format not in cycle:
            self._backup_format = cycle[0]
        else:
            self._backup_format = cycle[(cycle.index(self._backup_format) + 1) % len(cycle)]
        self._sync_backup_format_button()
        self._save_preferences()

    def _on_delete_source_toggled(self) -> None:
        self._delete_source = bool(self.delete_source_btn.isChecked())

    def _set_daw(self, daw: str) -> None:
        if daw in ("ableton", "logic", "both"):
            self._daw = daw
            self._save_preferences()

    def _parse_bpm_override(self) -> float | str | None:
        raw = self.bpm_edit.text().strip()
        if not raw:
            return None
        try:
            return float(raw)
        except ValueError:
            return raw

    def _parse_key_override(self) -> str | None:
        raw = self.key_edit.text().strip()
        return raw if raw else None

    def _resolved_output_dir(self) -> str:
        raw = self.output_dir_edit.text().strip()
        return raw if raw else str(Path.home())

    def _resolved_library_dir(self) -> str:
        if hasattr(self, "library_dir_edit"):
            raw = self.library_dir_edit.text().strip()
            if raw:
                return raw
        return str(getattr(self, "_library_dir", Path.home()))

    def _on_threshold_changed(self, value: int) -> None:
        self._threshold_db = float(value)
        self.threshold_value_label.setText(f"{value} dB")
        for strip in self.meter_strips:
            strip.set_threshold_db(self._threshold_db)
        self._reapply_in_memory()
        self._save_preferences()

    def _collect_config(self) -> StlipSevenConfig:
        last_browse = getattr(self, "_last_browse_dir", None)
        last_browse_str = str(last_browse) if isinstance(last_browse, Path) else str(Path.home())
        open_after = bool(getattr(self._controller.state, "open_after", getattr(self, "_open_after", False)))
        return StlipSevenConfig(
            library_dir=self._resolved_library_dir(),
            stems_output_dir=self._resolved_output_dir(),
            output_dir=str(getattr(self, "_output_dir", Path.home())),
            backup_output_dir=str(getattr(self, "_backup_output_dir", Path.home())),
            daw=self._daw,  # type: ignore[arg-type]
            profile=self._profile,
            threshold_db=float(self._threshold_db),
            backup_format=self._backup_format,  # type: ignore[arg-type]
            last_browse_dir=last_browse_str,
            restore_output_dir=getattr(self, "_restore_output_dir", ""),
            theme=self._palette.name,
            compact=bool(self._compact),
            source_mode=self._source_mode,
            tp7_extended_view=bool(self._tp7_extended_view),
            align_grid=bool(getattr(self, "_align_grid", True)),
            warp_clips=bool(getattr(self, "_warp_clips", False)),
            include_silent=bool(self.include_silent_btn.isChecked()) if hasattr(self, "include_silent_btn") else False,
            open_after=open_after,
            bkp_include_silent=bool(getattr(self._init_cfg, "bkp_include_silent", False)),
            bkp_flat=bool(getattr(self._init_cfg, "bkp_flat", False)),
        )

    def _save_preferences(self) -> None:
        if not getattr(self, "_ui_ready", False):
            return
        try:
            save_config(self._collect_config())
        except OSError:
            pass

    def _resolve_browse_start_dir(self, current_path: Path | None) -> str:
        if current_path is not None:
            return str(current_path.parent)
        last_dir = getattr(self, "_last_browse_dir", None)
        if isinstance(last_dir, Path) and last_dir.is_dir():
            return str(last_dir)
        return str(Path.home())

    def _on_strip_name_changed(self, pair_index: int, name: str) -> None:
        if name:
            self._track_names[pair_index] = name
        else:
            self._track_names.pop(pair_index, None)
        self._reapply_in_memory()
        if name:
            self.oled.set_stage(f"STEM NAME TRK {pair_index} -> {name}", accent="blue")
        else:
            self.oled.set_stage(f"STEM NAME TRK {pair_index} RESET TO DEFAULT", accent="blue")

    def _on_tempo_anchor_clicked(self, pair_index: int) -> None:
        next_tempo = None if self._tempo_track == pair_index else pair_index
        if next_tempo is None and pair_index == 1 and self._tempo_track == 1:
            for strip in self.meter_strips:
                strip.set_tempo_anchor(strip.pair_index == self._tempo_track)
            return
        self._tempo_track = next_tempo
        for strip in self.meter_strips:
            strip.set_tempo_anchor(strip.pair_index == self._tempo_track)
        if self._tempo_track is not None:
            left_ch = (self._tempo_track - 1) * 2 + 1
            self.oled.set_stage(f"BPM ANCHOR -> CH {left_ch}-{left_ch + 1}", accent="blue")
        if self._analysis_data is not None and self._current_wav_path is not None:
            if self._tempo_track is None:
                self.load_wav(self._current_wav_path)
            else:
                self._dispatch_async(
                    "reapply_analysis",
                    {
                        "threshold_db": self._threshold_db,
                        "profile": self._profile,
                        "track_names": dict(self._track_names),
                        "bpm": self._parse_bpm_override(),
                        "key": self._parse_key_override(),
                        "tempo_track": self._tempo_track,
                    },
                )

    def _reapply_in_memory(self) -> None:
        if self._analysis_data is None:
            return
        resp = self._controller.dispatch(
            {
                "operation": "reapply_analysis",
                "params": {
                    "threshold_db": self._threshold_db,
                    "profile": self._profile,
                    "track_names": dict(self._track_names),
                    "bpm": self._parse_bpm_override(),
                    "key": self._parse_key_override(),
                    "tempo_track": self._tempo_track,
                },
            }
        )
        if resp.get("event") == "result":
            data = resp.get("data")
            if isinstance(data, dict):
                self._apply_analysis_dict(
                    data,
                    stage_text=self._stage_hint_from_analysis(data),
                    progress=1.0,
                    accent="green",
                )
        elif resp.get("event") == "error":
            code = str(resp.get("code", "INVALID_ARGUMENT"))
            msg = str(resp.get("message", "Invalid parameter"))
            self.oled.set_stage(f"{code}: {msg}", accent="red")

    # ------------------------------------------------------------------
    # Actions & Worker Dispatch
    # ------------------------------------------------------------------

    def _run_startup_tasks(self) -> None:
        if self._pending_initial_wav is not None:
            wav = self._pending_initial_wav
            self._pending_initial_wav = None
            self.load_wav(str(wav))
        elif self._pending_initial_tp7:
            self._pending_initial_tp7 = False
            self.scan_tp7()
        else:
            if self._source_mode == "library" and not self._library_items:
                self.oled.set_stage("LIBRARY READY // CHOOSE FOLDER OR CLICK SCAN", progress=0.0, accent="blue")
            self.refresh_tp7_status()

    def _set_busy(self, busy: bool) -> None:
        self._busy = bool(busy)
        if self._busy and self._quiet_status_poll:
            return
        active_fg = self._busy and not self._quiet_status_poll
        self.reel.set_spinning(self._busy)
        if hasattr(self, "tp7_mini_reel"):
            self.tp7_mini_reel.set_spinning(active_fg)
        if hasattr(self.oled, "set_busy"):
            self.oled.set_busy(active_fg)
        if hasattr(self, "_update_led_blink_state"):
            self._update_led_blink_state()
        self.browse_wav_btn.setEnabled(not self._busy)
        if hasattr(self, "library_browse_btn"):
            self.library_browse_btn.setEnabled(not self._busy)
        if hasattr(self, "library_scan_btn"):
            is_lib_scan = self._busy and (self._active_operation == "scan_library")
            self.library_scan_btn.setEnabled((not self._busy) or is_lib_scan or (self._active_operation == "tp7_status"))
            if hasattr(self.library_scan_btn, "setText"):
                if is_lib_scan:
                    self.library_scan_btn.setText("STOP")
                else:
                    self.library_scan_btn.setText("RESCAN" if getattr(self, "_library_items", None) else "SCAN")
            if hasattr(self.library_scan_btn, "set_variant"):
                self.library_scan_btn.set_variant("orange" if is_lib_scan else "blue")
        self.scan_tp7_btn.setEnabled((not self._busy) or (self._active_operation == "tp7_status"))
        has_cur = self._current_wav_path is not None
        if hasattr(self, "extract_btn"):
            self.extract_btn.setEnabled((not self._busy) and has_cur)
        has_lib_sel = bool(self._selected_library_paths()) if hasattr(self, "_selected_library_paths") else False
        if hasattr(self, "batch_repack_btn"):
            self.batch_repack_btn.setEnabled((not self._busy) and has_lib_sel)
        if hasattr(self, "batch_extract_btn"):
            self.batch_extract_btn.setEnabled((not self._busy) and has_lib_sel)
        if hasattr(self, "library_reveal_btn"):
            self.library_reveal_btn.setEnabled((not self._busy) and has_lib_sel)
        has_tp7_sel = self._selected_tp7_file_id() is not None
        self.tp7_inspect_btn.setEnabled((not self._busy) and has_tp7_sel)
        if hasattr(self, "tp7_pull_btn"):
            self.tp7_pull_btn.setEnabled((not self._busy) and has_tp7_sel)
        if hasattr(self, "tp7_backup_fmt_btn"):
            self.tp7_backup_fmt_btn.setEnabled(not self._busy)
        if hasattr(self, "tp7_backup_btn"):
            self.tp7_backup_btn.setEnabled((not self._busy) and has_tp7_sel)
        if hasattr(self, "tp7_backup_all_btn"):
            self.tp7_backup_all_btn.setEnabled((not self._busy) and bool(self._tp7_files))
        if getattr(self, "_legacy_dialog", None) is not None and self._legacy_dialog.isVisible():
            self._legacy_dialog.sync_from_window()

    def _poll_tp7_status_if_idle(self) -> None:
        if not self.isVisible() or self._busy:
            return
        usb_text = self.usb_status_label.text()
        if (
            self._source_mode == "tp7"
            or "OFF" in usb_text
            or "NO TP-7" in usb_text
        ):
            self._dispatch_async("tp7_status", {"switch_to_mtp": False}, quiet=True)

    def _dispatch_async(self, operation: str, params: dict[str, Any], *, quiet: bool = False) -> None:
        if self._busy:
            if self._active_operation == "tp7_status" and operation != "tp7_status":
                self._queued_command = (operation, dict(params))
            return
        self._active_operation = operation
        self._quiet_status_poll = bool(quiet and operation == "tp7_status")
        self._set_busy(True)
        cmd = {
            "operation": operation,
            "params": params,
            "request_id": uuid.uuid4().hex[:8],
        }
        worker = ControllerWorker(self._controller, cmd, parent=self)
        worker.event_emitted.connect(self._on_worker_event)
        worker.finished.connect(self._on_worker_finished)
        self._worker = worker
        worker.start()

    def _on_worker_finished(self) -> None:
        self._active_operation = None
        self._quiet_status_poll = False
        self._last_stage_message = ""
        worker = self._worker
        self._worker = None
        if worker is not None:
            if hasattr(worker, "wait"):
                worker.wait(500)
            worker.deleteLater()
        if self._queued_command is not None:
            queued = self._queued_command
            self._queued_command = None
            self._set_busy(False)
            if queued[0] != "tp7_list":
                if hasattr(self.oled, "set_indeterminate"):
                    self.oled.set_indeterminate(False)
                if hasattr(self.scan_tp7_btn, "setText"):
                    self.scan_tp7_btn.setText("SCAN TP-7")
            self._dispatch_async(queued[0], queued[1])
            return
        self._set_busy(False)
        if hasattr(self.oled, "set_indeterminate"):
            self.oled.set_indeterminate(False)
        if hasattr(self.scan_tp7_btn, "setText"):
            self.scan_tp7_btn.setText("SCAN TP-7")

    def _on_worker_event(self, payload: dict[str, Any]) -> None:
        kind = payload.get("event")
        op = str(payload.get("operation", ""))
        if self._quiet_status_poll and op == "tp7_status" and kind in ("stage", "progress", "error"):
            return
        if kind == "stage":
            msg = str(payload.get("message", op.upper()))
            self._last_stage_message = msg
            self.oled.set_stage(msg, accent="blue" if op.startswith("tp7") else "orange")
            if op == "tp7_list":
                low = msg.lower()
                if any(tok in low for tok in ("header", "reading", "connecting", "listing")):
                    self._show_tp7_notice(f"SCANNING TP-7 OVER USB MTP...\n{msg}", kind="amber")
            return
        if kind == "progress":
            overall = float(payload.get("overall_fraction", payload.get("fraction", 0.0)) or 0.0)
            self.oled.set_progress(overall)
            self.reel.set_progress(overall)
            if hasattr(self, "tp7_mini_reel"):
                self.tp7_mini_reel.set_progress(overall)
            if payload.get("bytes_done") is not None and hasattr(self, "_format_progress_stage_with_bytes"):
                stage_text = self._format_progress_stage_with_bytes(payload)
                if stage_text:
                    self.oled.set_stage(stage_text)
            return
        if kind == "error":
            msg = str(payload.get("message", "Operation failed"))
            code = str(payload.get("code", "ERROR"))
            oled_line, banner_text = self._format_friendly_error(code, msg)
            is_standby = "powered off or in standby" in msg.lower()
            self.oled.set_stage(oled_line, progress=0.0, accent="amber" if is_standby else "red")
            self.reel.set_progress(0.0)
            if is_standby:
                self.usb_status_label.setText("TP-7 OFF / STANDBY")
                self.tp7_device_label.setText("TP-7 // POWERED OFF")
                self._refresh_usb_led_color()
                self._show_tp7_notice(banner_text, kind="amber")
            elif op.startswith("tp7"):
                self._show_tp7_notice(banner_text, kind="red")
            elif op == "inspect_wav":
                self._current_wav_path = None
                self._analysis_data = None
                self._reveal_target = None
                if hasattr(self, "wav_path_edit"):
                    self.wav_path_edit.clear()
                    self.wav_path_edit.setToolTip("")
                if hasattr(self, "extract_btn"):
                    self.extract_btn.setEnabled(False)
                if hasattr(self, "_update_post_export_buttons"):
                    self._update_post_export_buttons()
            if hasattr(self, "_maybe_notify_completion") and op in (
                "tp7_backup",
                "tp7_pull",
                "batch_repack",
                "batch_extract",
            ):
                self._maybe_notify_completion(op, None, error=oled_line)
            return
        if kind == "result":
            data = payload.get("data")
            if isinstance(data, dict):
                self._handle_operation_result(op, data)
                if hasattr(self, "_maybe_notify_completion") and op in (
                    "tp7_backup",
                    "tp7_pull",
                    "batch_repack",
                    "batch_extract",
                ):
                    self._maybe_notify_completion(op, data, error=None)

    def _handle_operation_result(self, op: str, data: dict[str, Any]) -> None:
        if op == "scan_library":
            items = data.get("items") or []
            self._library_items = list(items)
            lib_dir = data.get("library_dir")
            if lib_dir:
                self._library_dir = Path(str(lib_dir))
                if hasattr(self, "library_dir_edit"):
                    self.library_dir_edit.setText(str(lib_dir))
            if self._source_mode == "library":
                self._populate_library_table()
            cancelled = bool(data.get("cancelled"))
            override = getattr(self, "_post_scan_oled_override", None)
            self._post_scan_oled_override = None
            if override is not None and not cancelled:
                self.oled.set_stage(override[0], progress=1.0, accent=override[1])
            else:
                self.oled.set_stage(
                    (
                        f"LIBRARY SCAN STOPPED // {len(self._library_items)} ITEM(S)"
                        if cancelled
                        else f"LIBRARY // {len(self._library_items)} ITEM(S)"
                    ),
                    progress=1.0 if self._library_items else 0.0,
                    accent="amber" if cancelled else "green",
                )
            if hasattr(self, "library_scan_btn"):
                self.library_scan_btn.setText("RESCAN" if self._library_items else "SCAN")
                self.library_scan_btn.set_variant("blue")
        elif op == "extract_stems":
            self._last_result = data
            out_dir = data.get("output_dir")
            sidecar = data.get("sidecar_path")
            if out_dir:
                self._reveal_target = (Path(str(out_dir)), False)
            if sidecar:
                self._last_sidecar_path = Path(str(sidecar))
            stems = data.get("extracted_stems") or []
            self.oled.set_stage(
                f"EXTRACTED {len(stems)} STEM(S) + STEMS.JSON",
                progress=1.0,
                accent="green",
            )
            self.reel.set_progress(1.0)
            self._update_post_export_buttons()
        elif op == "batch_repack":
            ok = int(data.get("completed_count") or 0)
            err = int(data.get("error_count") or 0)
            fmt = str(data.get("to_format") or "").upper()
            accent = "green" if err == 0 else "amber"
            stage_msg = f"BATCH REPACK {fmt} // {ok} OK, {err} FAILED"
            self.oled.set_stage(stage_msg, progress=1.0, accent=accent)
            batch_results = data.get("results") or []
            if isinstance(batch_results, list):
                cur_resolved = self._current_wav_path.resolve() if self._current_wav_path is not None else None
                for entry in batch_results:
                    if not isinstance(entry, dict):
                        continue
                    tgt_raw = str(entry.get("target_path") or "")
                    if tgt_raw:
                        self._reveal_target = (Path(tgt_raw), True)
                    src_raw = str(entry.get("source_path") or "")
                    if (
                        cur_resolved is not None
                        and src_raw
                        and Path(src_raw).resolve() == cur_resolved
                        and (bool(entry.get("deleted_source")) or not cur_resolved.exists())
                    ):
                        if tgt_raw and Path(tgt_raw).exists():
                            self._current_wav_path = Path(tgt_raw)
                            self.wav_path_edit.setText(self._current_wav_path.name)
                            self.wav_path_edit.setToolTip(tgt_raw)
                            self.wav_path_edit.setCursorPosition(0)
                        else:
                            self._current_wav_path = None
                            self.wav_path_edit.clear()
                            self.wav_path_edit.setToolTip("")
                        cur_resolved = None
            self._update_post_export_buttons()
            if self._source_mode == "library":
                if err > 0:
                    self._post_scan_oled_override = (stage_msg, accent)
                self._queued_command = ("scan_library", {"library_dir": self._resolved_library_dir()})
        elif op == "batch_extract":
            ok = int(data.get("completed_count") or 0)
            err = int(data.get("error_count") or 0)
            accent = "green" if err == 0 else "amber"
            self.oled.set_stage(f"BATCH EXTRACT // {ok} OK, {err} FAILED", progress=1.0, accent=accent)
            out_dir = data.get("output_dir")
            if out_dir:
                self._reveal_target = (Path(str(out_dir)), False)
            self._update_post_export_buttons()
        elif op in ("inspect_wav", "reapply_analysis"):
            analysis = data.get("analysis") if isinstance(data.get("analysis"), dict) else data
            self._apply_analysis_dict(
                analysis,
                stage_text=self._stage_hint_from_analysis(analysis),
                progress=1.0,
                accent="green",
            )
        elif op in ("convert_wav", "tp7_convert"):
            if op == "tp7_convert":
                self._clear_tp7_notice()
            self._last_result = data
            self._last_daw_result = data
            analysis = data.get("analysis")
            if isinstance(analysis, dict):
                enriched = dict(analysis)
                if data.get("resolved_bpm") is not None:
                    enriched["resolved_bpm"] = data["resolved_bpm"]
                if data.get("resolved_key"):
                    enriched["resolved_key"] = data["resolved_key"]
                src = enriched.get("source_path")
                if src:
                    self._current_wav_path = Path(str(src))
                    self.wav_path_edit.setText(str(src))
                self._apply_analysis_dict(
                    enriched,
                    stage_text=self._stage_hint_from_result(data),
                    progress=1.0,
                    accent="green",
                )
            else:
                self.oled.set_stage(self._stage_hint_from_result(data), progress=1.0, accent="green")
            self.reel.set_progress(1.0)
            self._update_post_export_buttons()
            if self._legacy_dialog is not None and self._legacy_dialog.isVisible():
                self._legacy_dialog.sync_from_window()
        elif op == "tp7_status":
            self._apply_tp7_status(data)
        elif op == "tp7_list":
            self._clear_tp7_notice()
            self._apply_tp7_list(data)
        elif op == "tp7_inspect":
            self._clear_tp7_notice()
            self._apply_tp7_inspect(data)
        elif op == "tp7_pull":
            self._clear_tp7_notice()
            local_path = data.get("local_path")
            if local_path:
                self.load_wav(str(local_path))
        elif op == "backup_wav":
            bkp_raw = str(data.get("backup_path") or "")
            bkp_name = Path(bkp_raw or "backup").name
            pct = float(data.get("savings_percent") or 0.0)
            skipped = bool(data.get("skipped"))
            prefix = "BACKUP SKIPPED (UP TO DATE)" if skipped else f"BACKUP OK (-{pct:.1f}%)"
            self.oled.set_stage(f"{prefix} // {bkp_name}", progress=1.0, accent="green")
            self.reel.set_progress(1.0)
            if bkp_raw:
                self._reveal_target = (Path(bkp_raw), True)
            self._update_post_export_buttons()
        elif op == "repack_backup":
            tgt_raw = str(data.get("target_path") or "")
            out_name = Path(tgt_raw or "repacked").name
            if tgt_raw:
                self._reveal_target = (Path(tgt_raw), True)
                self._current_wav_path = Path(tgt_raw)
                self.wav_path_edit.setText(self._current_wav_path.name)
                self.wav_path_edit.setToolTip(tgt_raw)
                self.wav_path_edit.setCursorPosition(0)
            self.oled.set_stage(f"REPACK OK // {out_name}", progress=1.0, accent="green")
            self.reel.set_progress(1.0)
            self._update_post_export_buttons()
            if self._source_mode == "library":
                self._queued_command = ("scan_library", {"library_dir": self._resolved_library_dir()})
        elif op == "tp7_backup":
            self._clear_tp7_notice()
            backed = int(data.get("backed_up") or 0)
            skipped = int(data.get("skipped") or 0)
            pct = float(data.get("savings_percent") or 0.0)
            backups = data.get("backups") or []
            if isinstance(backups, list) and backups:
                chosen = next((b for b in backups if isinstance(b, dict) and not b.get("skipped")), backups[0])
                if isinstance(chosen, dict) and chosen.get("backup_path"):
                    self._reveal_target = (Path(str(chosen["backup_path"])), True)
            self.oled.set_stage(
                f"TP-7 BACKUP // {backed} BACKED UP, {skipped} SKIPPED (-{pct:.1f}%)",
                progress=1.0,
                accent="green",
            )
            self.reel.set_progress(1.0)
            self._update_post_export_buttons()

    # ------------------------------------------------------------------
    # Analysis & Result Rendering
    # ------------------------------------------------------------------

    @staticmethod
    def _stage_hint_from_analysis(analysis: Mapping[str, Any]) -> str:
        bpm = analysis.get("resolved_bpm") or analysis.get("estimated_bpm")
        key = analysis.get("resolved_key") or analysis.get("estimated_key")
        bpm_str = f"{float(bpm):.1f} BPM" if bpm else "-- BPM"
        key_str = str(key or "C major")
        return f"READY // {bpm_str} // {key_str.upper()}"

    @staticmethod
    def _stage_hint_from_result(result: Mapping[str, Any]) -> str:
        name = str(result.get("project_name") or "PROJECT")
        targets: list[str] = []
        if result.get("ableton_als_path"):
            targets.append(".ALS")
        if result.get("logic_bundle_path"):
            targets.append(".LOGICX")
        joined = " + ".join(targets) if targets else "DONE"
        return f"EXPORTED {name} ({joined})"

    def _apply_analysis_dict(
        self,
        analysis: dict[str, Any],
        stage_text: str,
        progress: float,
        accent: str,
    ) -> None:
        self._analysis_data = analysis
        self.oled.set_from_analysis(analysis, stage_text=stage_text, progress=progress, accent=accent)

        src = str(analysis.get("source_path") or "")
        if src:
            self._current_wav_path = Path(src)
            self.wav_path_edit.setText(self._current_wav_path.name)
            self.wav_path_edit.setToolTip(src)
            self.wav_path_edit.setCursorPosition(0)
        self.reel.set_progress(progress)

        tempo_idx = analysis.get("tempo_pair_index")
        self._tempo_track = int(tempo_idx) if tempo_idx is not None else None
        pairs = analysis.get("stereo_pairs") or []
        threshold = float(analysis.get("threshold_db", self._threshold_db))
        for idx, strip in enumerate(self.meter_strips):
            if idx < len(pairs):
                pair = pairs[idx]
                p_idx = int(pair.get("pair_index", idx + 1))
                strip.set_pair_data(pair, threshold_db=threshold, is_tempo_anchor=(self._tempo_track == p_idx))
            else:
                strip.set_available(False)

        est_bpm = analysis.get("estimated_bpm")
        if est_bpm:
            self.bpm_edit.setPlaceholderText(f"AUTO ({float(est_bpm):.1f})")
        est_key = analysis.get("estimated_key")
        if est_key:
            self.key_edit.setPlaceholderText(f"AUTO ({est_key})")
        if self._current_wav_path is not None:
            self.project_name_edit.setPlaceholderText(f"AUTO ({self._current_wav_path.stem})")
            self._backfill_library_item_from_analysis(self._current_wav_path, analysis)
        if hasattr(self, "extract_btn"):
            self.extract_btn.setEnabled(not self._busy and self._current_wav_path is not None)

    def _browse_wav_file(self) -> None:
        if self._busy:
            return
        start_dir = self._resolve_browse_start_dir(self._current_wav_path)
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Select Recording or Archive",
            start_dir,
            "Field Recordings & Archives (*.wav *.WAV *.wv *.WV *.mka *.MKA manifest.json);;WAV Audio (*.wav *.WAV);;Matroska (*.mka *.MKA);;WavPack (*.wv *.WV);;All Files (*)",
        )
        if path:
            resolved = resolve_backup_path(path)
            target = resolved[0] if resolved is not None else Path(path).expanduser()
            self._last_browse_dir = target.parent
            self._save_preferences()
            self.load_wav(target)

    def load_wav(self, wav_path: str | Path) -> None:
        resolved = resolve_backup_path(wav_path)
        path_obj = resolved[0] if resolved is not None else Path(wav_path).expanduser()
        self._current_wav_path = path_obj
        self._reveal_target = (path_obj, True)
        self.wav_path_edit.setText(path_obj.name)
        self.wav_path_edit.setToolTip(str(path_obj))
        self.wav_path_edit.setCursorPosition(0)
        self._update_post_export_buttons()
        self._dispatch_async(
            "inspect_wav",
            {
                "wav_path": str(path_obj),
                "threshold_db": self._threshold_db,
                "profile": self._profile,
                "tempo_track": self._tempo_track,
                "track_names": dict(self._track_names),
            },
        )

    def _choose_library_dir(self) -> None:
        if self._busy:
            return
        chosen = QFileDialog.getExistingDirectory(self, "Choose Library Folder", self._resolved_library_dir())
        if chosen:
            self._library_dir = Path(chosen)
            self.library_dir_edit.setText(chosen)
            self.library_dir_edit.setToolTip(chosen)
            self._save_preferences()
            self.scan_library()

    def _on_library_dir_edited(self) -> None:
        raw = self.library_dir_edit.text().strip()
        if raw:
            self._library_dir = Path(raw)
            self._save_preferences()

    def _on_library_scan_or_stop_clicked(self) -> None:
        if self._busy and self._active_operation == "scan_library":
            self.stop_library_scan()
        else:
            self.scan_library()

    def stop_library_scan(self) -> None:
        if not (self._busy and self._active_operation == "scan_library"):
            return
        if hasattr(self._controller, "cancel_current"):
            self._controller.cancel_current()
        self.oled.set_stage("STOPPING LIBRARY SCAN...", accent="amber")

    def scan_library(self) -> None:
        if self._busy and self._active_operation != "tp7_status":
            return
        lib_dir = self._resolved_library_dir()
        self._library_dir = Path(lib_dir)
        self.oled.set_stage(f"SCANNING {self._library_dir.name or self._library_dir}...", progress=0.0, accent="blue")
        self.oled.set_indeterminate(True)
        self._dispatch_async("scan_library", {"library_dir": lib_dir})

    def _selected_library_paths(self) -> list[str]:
        if self._source_mode != "library":
            return []
        paths: list[str] = []
        seen: set[str] = set()
        sel_model = self.browser_table.selectionModel()
        rows = sorted({idx.row() for idx in sel_model.selectedRows()}) if sel_model is not None else []
        for row in rows:
            item = self.browser_table.item(row, 0)
            if item is None:
                continue
            raw = item.data(Qt.ItemDataRole.UserRole)
            if isinstance(raw, str) and raw and raw not in seen:
                seen.add(raw)
                paths.append(raw)
        return paths

    def _format_pill_colors(self, fmt: str) -> tuple[str, str]:
        p = self._palette
        low = fmt.lower()
        if low == "mka":
            return ("MKA", p.blue)
        if low == "flac":
            return ("TP7", p.green)
        if low == "wv":
            return ("WV", p.orange)
        return ("WAV", p.muted_ink)

    def _backfill_library_item_from_analysis(self, source_path: Path, analysis: Mapping[str, Any]) -> None:
        """Update cached library row metadata once a recording is analyzed in the inspector."""
        if not self._library_items:
            return
        target = str(source_path.resolve())
        updated = False
        for item in self._library_items:
            if str(Path(str(item.get("path", ""))).resolve()) != target:
                continue
            if analysis.get("active_pair_count") is not None:
                item["active_pairs"] = int(analysis["active_pair_count"])
            if analysis.get("total_pair_count") is not None:
                item["total_pairs"] = int(analysis["total_pair_count"])
            bpm = analysis.get("resolved_bpm") or analysis.get("estimated_bpm")
            if isinstance(bpm, (int, float)) and bpm > 0:
                item["bpm"] = round(float(bpm), 2)
            key = analysis.get("resolved_key") or analysis.get("estimated_key")
            if isinstance(key, str) and key.strip():
                item["key"] = key.strip()
            dur = analysis.get("duration_seconds")
            if isinstance(dur, (int, float)) and dur > 0:
                item["duration_seconds"] = round(float(dur), 4)
            updated = True
            break
        if updated and self._source_mode == "library" and self._tp7_extended_view:
            self._populate_library_table()

    def _populate_library_table(self) -> None:
        if self._source_mode != "library":
            return
        table = self.browser_table
        filter_q = self.library_filter_edit.text().strip().lower() if hasattr(self, "library_filter_edit") else ""
        filtered = [
            it
            for it in self._library_items
            if not filter_q
            or filter_q in str(it.get("name", "")).lower()
            or filter_q in str(it.get("format", "")).lower()
            or filter_q in str(it.get("key") or "").lower()
        ]
        if hasattr(self, "library_count_label"):
            self.library_count_label.setText(f"{len(filtered)} ITEMS")

        was_blocked = table.blockSignals(True)
        h_hdr = table.horizontalHeader()
        prev_sort_col = h_hdr.sortIndicatorSection() if (h_hdr is not None and table.isSortingEnabled()) else -1
        prev_sort_order = h_hdr.sortIndicatorOrder() if h_hdr is not None else Qt.SortOrder.AscendingOrder
        prev_sort_name: str | None = None
        if 0 <= prev_sort_col < table.columnCount():
            hdr_item = table.horizontalHeaderItem(prev_sort_col)
            if hdr_item is not None:
                prev_sort_name = hdr_item.text()

        table.setSortingEnabled(False)
        extended = bool(self._tp7_extended_view)
        try:
            table.clearContents()
            headers = (
                ["FMT", "RECORDING", "DATE", "SIZE", "ACTIVE", "BPM", "KEY", "DUR"]
                if extended
                else ["FMT", "RECORDING", "DATE", "SIZE"]
            )
            table.setColumnCount(len(headers))
            table.setHorizontalHeaderLabels(headers)
            table.setRowCount(len(filtered))

            for row, entry in enumerate(filtered):
                path_str = str(entry.get("path", ""))
                name = str(entry.get("name") or Path(path_str).name)
                fmt = str(entry.get("format") or "wav")
                badge_txt, badge_color = self._format_pill_colors(fmt)
                mtime = float(entry.get("mtime") or 0.0)
                date_str = _parse_tp7_filename_datetime(name)
                if not date_str and mtime > 0:
                    date_str = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M")
                date_disp = date_str[:16] if date_str else "-"
                act = entry.get("active_pairs")
                tot = entry.get("total_pairs")
                act_str = f"{act}/{tot}" if (act is not None and tot is not None) else (f"-/{tot}" if tot else "-")
                size_bytes = int(entry.get("size_bytes") or 0)
                bpm_val = entry.get("bpm")
                bpm_str = f"{float(bpm_val):.0f}" if isinstance(bpm_val, (int, float)) else "-"
                key_str = str(entry.get("key") or "-")
                dur_val = entry.get("duration_seconds")
                dur_str = format_duration_ms(float(dur_val))[:-4] if isinstance(dur_val, (int, float)) else "-"

                from PyQt6.QtGui import QBrush, QColor

                fmt_item = _SortableTableItem(badge_txt, sort_key=(badge_txt, name.lower()))
                fmt_item.setData(Qt.ItemDataRole.UserRole, path_str)
                fmt_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                fmt_item.setForeground(QBrush(QColor(badge_color)))
                fmt_item.setFont(_mono_font(9.0, bold=True))

                act_key = (
                    int(act) if act is not None else -1,
                    int(tot) if tot is not None else -1,
                    name.lower(),
                )
                cells = [
                    fmt_item,
                    _SortableTableItem(name, sort_key=name.lower()),
                    _SortableTableItem(date_disp, sort_key=(date_str or "", mtime, name.lower())),
                    _SortableTableItem(_format_size_compact(size_bytes), sort_key=(size_bytes, name.lower())),
                ]
                if extended:
                    cells.extend(
                        [
                            _SortableTableItem(act_str, sort_key=act_key),
                            _SortableTableItem(bpm_str, sort_key=(float(bpm_val) if isinstance(bpm_val, (int, float)) else -1.0, name.lower())),
                            _SortableTableItem(key_str, sort_key=(key_str.lower(), name.lower())),
                            _SortableTableItem(dur_str, sort_key=(float(dur_val) if isinstance(dur_val, (int, float)) else -1.0, name.lower())),
                        ]
                    )
                for col, item in enumerate(cells):
                    item.setToolTip(path_str)
                    table.setItem(row, col, item)

            target_sort_col = headers.index(prev_sort_name) if (prev_sort_name and prev_sort_name in headers) else -1
            if h_hdr is not None:
                h_hdr.setSortIndicator(target_sort_col, prev_sort_order)
            table.setSortingEnabled(True)
            if target_sort_col >= 0:
                table.sortItems(target_sort_col, prev_sort_order)
            self._resize_browser_table_columns()
        finally:
            table.blockSignals(was_blocked)
        self._update_library_action_buttons()

    def _update_library_action_buttons(self) -> None:
        has_sel = bool(self._selected_library_paths())
        for btn in (
            getattr(self, "batch_repack_btn", None),
            getattr(self, "batch_extract_btn", None),
            getattr(self, "library_reveal_btn", None),
        ):
            if btn is not None:
                btn.setEnabled((not self._busy) and has_sel)

    def _on_browser_selection_changed(self) -> None:
        if self._source_mode == "tp7":
            self._on_tp7_selection_changed()
            return
        self._update_library_action_buttons()
        paths = self._selected_library_paths()
        if len(paths) == 1 and not self._busy:
            self.load_wav(paths[0])

    def repack_selected_library_items(self) -> None:
        paths = self._selected_library_paths()
        if not paths or self._busy:
            return
        self._dispatch_async(
            "batch_repack",
            {
                "paths": paths,
                "to_format": self._repack_format,
                "delete_source": bool(self.delete_source_btn.isChecked()),
                "include_silent": bool(self.include_silent_btn.isChecked()),
                "threshold_db": self._threshold_db,
                "profile": self._profile,
            },
        )

    def extract_selected_library_items(self) -> None:
        paths = self._selected_library_paths()
        if not paths or self._busy:
            return
        self._dispatch_async(
            "batch_extract",
            {
                "paths": paths,
                "output_dir": self._resolved_output_dir(),
                "threshold_db": self._threshold_db,
                "profile": self._profile,
                "include_silent": bool(self.include_silent_btn.isChecked()),
            },
        )

    def _reveal_selected_library_item(self) -> None:
        paths = self._selected_library_paths()
        if not paths:
            return
        self._reveal_path_in_finder(paths[0], reveal_item=True)

    def _cycle_repack_format(self) -> None:
        cycle = ["mka", "flac", "wv", "wav"] if is_mka_supported() else ["flac", "wv", "wav"]
        if self._repack_format not in cycle:
            self._repack_format = cycle[0]
        else:
            self._repack_format = cycle[(cycle.index(self._repack_format) + 1) % len(cycle)]
        self._sync_repack_format_buttons()

    def extract_current_stems(self) -> None:
        if self._current_wav_path is None or self._busy:
            return
        self._dispatch_async(
            "extract_stems",
            {
                "source_path": str(self._current_wav_path),
                "output_dir": self._resolved_output_dir(),
                "project_name": self.project_name_edit.text().strip() or None,
                "threshold_db": self._threshold_db,
                "bpm": self._parse_bpm_override(),
                "key": self._parse_key_override(),
                "tempo_track": self._tempo_track,
                "include_silent": self.include_silent_btn.isChecked(),
                "profile": self._profile,
                "track_names": dict(self._track_names),
            },
        )

    def open_legacy_daw_dialog(self) -> None:
        if self._legacy_dialog is None:
            self._legacy_dialog = _LegacyDawExportDialog(self)
        self._legacy_dialog.sync_from_window()
        self._legacy_dialog.show()
        self._legacy_dialog.raise_()
        self._legacy_dialog.activateWindow()

    def convert_current_wav(self) -> None:
        if self._current_wav_path is None or self._busy:
            return
        self._dispatch_async(
            "convert_wav",
            {
                "wav_path": str(self._current_wav_path),
                "output_dir": str(self._output_dir),
                "project_name": self.project_name_edit.text().strip() or None,
                "daw": self._daw,
                "threshold_db": self._threshold_db,
                "bpm": self._parse_bpm_override(),
                "key": self._parse_key_override(),
                "warp_clips": bool(self._warp_clips),
                "align_grid": bool(self._align_grid),
                "tempo_track": self._tempo_track,
                "include_silent_tracks": self.include_silent_btn.isChecked(),
                "profile": self._profile,
                "track_names": dict(self._track_names),
            },
        )

    # ------------------------------------------------------------------
    # TP-7 USB Browser & Remote Operations
    # ------------------------------------------------------------------

    def refresh_tp7_status(self) -> None:
        if not self._busy:
            self._dispatch_async("tp7_status", {"switch_to_mtp": False})

    def scan_tp7(self, *, switch_mode: bool = True) -> None:
        if switch_mode:
            self._set_source_mode("tp7", trigger_scan=False)
        if self._busy and self._active_operation != "tp7_status":
            return
        self.scan_tp7_btn.setText("SCANNING...")
        self._set_tp7_device_text("TP-7 // SCANNING RECORDINGS...")
        self.oled.set_stage("CONNECTING TO TP-7 & SCANNING RECORDINGS...", progress=0.0, accent="blue")
        self.oled.set_indeterminate(True)
        self._show_tp7_notice(
            "SCANNING TP-7 OVER USB MTP...\nSwitching interface and reading recording headers...",
            kind="amber",
        )
        self._dispatch_async("tp7_list", {"include_headers": True})

    def toggle_tp7_extended_view(self) -> None:
        self._tp7_extended_view = not self._tp7_extended_view
        for btn in (self.tp7_view_btn, getattr(self, "library_view_btn", None)):
            if btn is None:
                continue
            was_blocked = btn.blockSignals(True)
            try:
                btn.setChecked(self._tp7_extended_view)
            finally:
                btn.blockSignals(was_blocked)
        self._arrange_body_decks()
        self._sync_window_size()
        if self._source_mode == "tp7":
            self._populate_tp7_table()
        else:
            self._populate_library_table()
        self._save_preferences()

    @staticmethod
    def _find_row_for_file_id(table: QTableWidget, fid: int) -> int:
        for row in range(table.rowCount()):
            item = table.item(row, 0)
            if item is not None and item.data(Qt.ItemDataRole.UserRole) == fid:
                return row
        return -1

    @staticmethod
    def _table_selected_file_ids(table: QTableWidget) -> list[int]:
        fids: list[int] = []
        seen: set[int] = set()
        sel_model = table.selectionModel()
        rows = sorted({idx.row() for idx in sel_model.selectedRows()}) if sel_model is not None else []
        if not rows:
            cur = table.currentRow()
            if cur >= 0:
                rows = [cur]
        for row in rows:
            item = table.item(row, 0)
            if item is None:
                continue
            raw = item.data(Qt.ItemDataRole.UserRole)
            if isinstance(raw, int) and not isinstance(raw, bool):
                if raw not in seen:
                    seen.add(raw)
                    fids.append(raw)
        return fids

    def _selected_tp7_file_ids(self) -> list[int]:
        if self._source_mode != "tp7":
            return []
        return self._table_selected_file_ids(self.browser_table)

    def _selected_tp7_file_id(self) -> int | None:
        fids = self._selected_tp7_file_ids()
        return fids[0] if fids else None

    def _on_tp7_selection_changed(self) -> None:
        has_sel = self._selected_tp7_file_id() is not None
        fids = self._selected_tp7_file_ids()
        self.tp7_inspect_btn.setEnabled((not self._busy) and has_sel)
        if hasattr(self, "tp7_pull_btn"):
            self.tp7_pull_btn.setEnabled((not self._busy) and has_sel)
        if hasattr(self, "tp7_backup_fmt_btn"):
            self.tp7_backup_fmt_btn.setEnabled(not self._busy)
        if hasattr(self, "tp7_backup_btn"):
            self.tp7_backup_btn.setText(
                f"BACKUP ({len(fids)})" if len(fids) > 1 else "BACKUP SELECTED"
            )
            self.tp7_backup_btn.setEnabled((not self._busy) and has_sel)
        if hasattr(self, "tp7_backup_all_btn"):
            self.tp7_backup_all_btn.setEnabled((not self._busy) and bool(self._tp7_files))

    def inspect_selected_tp7(self) -> None:
        fid = self._selected_tp7_file_id()
        selector = str(fid) if fid is not None else "latest"
        self._dispatch_async(
            "tp7_inspect",
            {
                "selector": selector,
                "peak": True,
                "peak_seconds": 1.0,
                "threshold_db": self._threshold_db,
            },
        )

    def pull_selected_tp7(self) -> None:
        fid = self._selected_tp7_file_id()
        if fid is None or self._busy:
            return
        self._dispatch_async(
            "tp7_pull",
            {
                "selector": str(fid),
                "output_dir": self._resolved_library_dir(),
            },
        )

    def backup_selected_tp7(self) -> None:
        if self._busy:
            return
        fids = self._selected_tp7_file_ids()
        selector = ",".join(str(fid) for fid in fids) if fids else "latest"
        self._dispatch_async(
            "tp7_backup",
            {
                "selector": selector,
                "output_dir": self._resolved_library_dir(),
                "backup_format": self._backup_format,
                "threshold_db": self._threshold_db,
                "include_silent": bool(self.include_silent_btn.isChecked()),
                "preserve_subfolders": True,
                "force": False,
                "profile": self._profile,
                "track_names": dict(self._track_names),
            },
        )

    def backup_all_tp7(self) -> None:
        if self._busy:
            return
        self._dispatch_async(
            "tp7_backup",
            {
                "selector": "all",
                "output_dir": self._resolved_library_dir(),
                "backup_format": self._backup_format,
                "threshold_db": self._threshold_db,
                "include_silent": bool(self.include_silent_btn.isChecked()),
                "preserve_subfolders": True,
                "force": False,
                "profile": self._profile,
                "track_names": dict(self._track_names),
            },
        )

    _format_friendly_error = staticmethod(_format_friendly_error)

    def _set_tp7_device_text(self, text: str) -> None:
        self.tp7_device_label.setText(text)

    def _style_tp7_notice(self) -> None:
        p = self._palette
        is_amber = self._tp7_notice_kind == "amber"
        border = p.amber if is_amber else p.red
        if p.name == "black":
            bg = "#2B2418" if is_amber else "#2A181A"
        else:
            bg = "#FDF4DF" if is_amber else "#FCEAE8"
        qss = (
            f"background-color: {bg}; color: {p.ink}; border: 1px solid {border}; "
            "border-radius: 2px; padding: 5px 7px; font-size: 10px;"
        )
        self.tp7_notice_label.setStyleSheet(qss)
        if hasattr(self, "bkp_tp7_notice_label"):
            self.bkp_tp7_notice_label.setStyleSheet(qss)

    def _show_tp7_notice(self, text: str, kind: str = "amber") -> None:
        self._tp7_notice_kind = kind
        self._style_tp7_notice()
        for lbl in (self.tp7_notice_label, getattr(self, "bkp_tp7_notice_label", None)):
            if lbl is not None:
                lbl.setText(text)
                lbl.setVisible(True)

    def _clear_tp7_notice(self) -> None:
        for lbl in (self.tp7_notice_label, getattr(self, "bkp_tp7_notice_label", None)):
            if lbl is not None:
                lbl.clear()
                lbl.setVisible(False)

    def _format_progress_stage_with_bytes(self, payload: Mapping[str, Any]) -> str:
        raw_done = payload.get("bytes_done")
        if raw_done is None:
            return ""
        done_b = max(0, int(raw_done))
        if done_b <= 0:
            return ""
        raw_total = payload.get("bytes_total")
        total_b = int(raw_total) if raw_total is not None else 0
        done_mb = done_b / (1024.0 * 1024.0)
        if total_b > 0:
            size_part = f"{done_mb:.1f} / {total_b / (1024.0 * 1024.0):.1f} MB"
        else:
            size_part = f"{done_mb:.1f} MB"
        base = self._last_stage_message.strip() or "TRANSFERRING TP-7 AUDIO..."
        return f"{base} ({size_part})"

    def _on_led_blink_tick(self) -> None:
        if not (self._busy and not self._quiet_status_poll):
            self._led_blink_timer.stop()
            self.usb_led.setText("●")
            self._refresh_usb_led_color()
            return
        self._led_blink_phase = not self._led_blink_phase
        p = self._palette
        active_op = str(self._active_operation or "")
        active_col = p.blue if active_op.startswith("tp7") else p.orange
        if self._led_blink_phase:
            self.usb_led.setText("●")
            self.usb_led.setStyleSheet(f"color: {active_col};")
        else:
            self.usb_led.setText("◎")
            self.usb_led.setStyleSheet(f"color: {p.muted_ink};")

    def _update_led_blink_state(self) -> None:
        if self._busy and not self._quiet_status_poll:
            self._led_blink_phase = True
            p = self._palette
            active_op = str(self._active_operation or "")
            active_col = p.blue if active_op.startswith("tp7") else p.orange
            self.usb_led.setText("●")
            self.usb_led.setStyleSheet(f"color: {active_col};")
            if not self._led_blink_timer.isActive():
                self._led_blink_timer.start()
        else:
            if self._led_blink_timer.isActive():
                self._led_blink_timer.stop()
            self._led_blink_phase = False
            self.usb_led.setText("●")
            self._refresh_usb_led_color()

    def _refresh_usb_led_color(self) -> None:
        if self._busy and not self._quiet_status_poll and hasattr(self, "_led_blink_timer") and self._led_blink_timer.isActive():
            return
        self.usb_led.setText("●")
        text = self.usb_status_label.text()
        p = self._palette
        if "OFF" in text or "STANDBY" in text:
            col = p.amber
        elif "MTP" in text:
            col = p.green
        elif "MIDI" in text or "TP-7" in text:
            col = p.blue
        else:
            col = p.muted_ink
        self.usb_led.setStyleSheet(f"color: {col};")

    def _apply_tp7_status(self, data: dict[str, Any]) -> None:
        devices = data.get("usb_devices") or []
        greet = data.get("midi_greet") or {}
        libmtp_ok = bool(data.get("libmtp_installed", True))
        prev_usb_text = self.usb_status_label.text()
        was_standby = (
            "OFF" in prev_usb_text
            or "STANDBY" in prev_usb_text
            or "NO TP-7" in prev_usb_text
        )
        scanning_queued = self._queued_command is not None and self._queued_command[0] == "tp7_list"
        if devices:
            dev = devices[0]
            name = str(dev.get("product_name") or "TP-7")
            is_mtp = bool(dev.get("mtp_ready", data.get("mtp_ready", "mtp" in name.lower())))
            powered_off = bool(data.get("powered_off")) or (bool(devices) and not is_mtp and not greet)
            if powered_off:
                self.usb_status_label.setText("TP-7 OFF / STANDBY")
                if not scanning_queued:
                    self._set_tp7_device_text(f"{name.upper()} // POWERED OFF (TURN ON TP-7)")
                    if (not self._quiet_status_poll) or (self._analysis_data is None and not self._tp7_files):
                        self.oled.set_stage(
                            "TP-7 USB STANDBY // TURN ON TP-7 TO SCAN RECORDINGS",
                            progress=0.0,
                            accent="amber",
                        )
                    self._show_tp7_notice(
                        "TP-7 DETECTED ON USB IN STANDBY (POWERED OFF)\n"
                        "Turn on the TP-7 power switch (or hold STOP + POWER for MTP), then click SCAN TP-7.",
                        kind="amber",
                    )
            else:
                fw = greet.get("sw_version")
                fw_suffix = f" v{fw}" if fw else ""
                mode_tag = "MTP" if is_mtp else "MIDI"
                self.usb_status_label.setText(f"TP-7 {mode_tag}{fw_suffix}")
                lib_note = "" if libmtp_ok else " (NO LIBMTP)"
                if not scanning_queued:
                    self._set_tp7_device_text(f"{name.upper()} // {mode_tag}{lib_note}")
                    self._clear_tp7_notice()
                    if was_standby and (self._source_mode in ("tp7", "backup") or self._analysis_data is None):
                        self.oled.set_stage(
                            f"TP-7 {mode_tag} READY // CLICK SCAN TP-7",
                            progress=0.0,
                            accent="green" if is_mtp else "blue",
                        )
        else:
            self.usb_status_label.setText("USB: NO TP-7")
            lib_note = "" if libmtp_ok else " // INSTALL LIBMTP"
            if not scanning_queued:
                self._set_tp7_device_text(f"TP-7 USB // NOT DETECTED{lib_note}")
                self._clear_tp7_notice()
        self._refresh_usb_led_color()

    @staticmethod
    def _resize_single_tp7_table(table: QTableWidget, *, extended: bool) -> None:
        h_hdr = table.horizontalHeader()
        sample_stem_w = table.fontMetrics().horizontalAdvance("2026-01-29_232837_XXX") + 22
        rec_col = 2 if extended else 1
        fixed_cols = (0, 1, 3, 4, 5, 6) if extended else (0, 2, 3)
        if h_hdr is not None:
            h_hdr.setMinimumSectionSize(24)
            h_hdr.setStretchLastSection(False)
            for col in fixed_cols:
                h_hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
            h_hdr.setSectionResizeMode(rec_col, QHeaderView.ResizeMode.Stretch)
        table.resizeColumnsToContents()
        if h_hdr is not None:
            fixed_w = sum(table.columnWidth(c) for c in fixed_cols)
            vp = table.viewport()
            vp_w = vp.width() if (vp is not None and table.isVisible()) else 0
            if table.isVisible() and vp_w > 0 and (vp_w - fixed_w) < sample_stem_w:
                h_hdr.setSectionResizeMode(rec_col, QHeaderView.ResizeMode.Interactive)
                table.setColumnWidth(rec_col, sample_stem_w)
            else:
                h_hdr.setSectionResizeMode(rec_col, QHeaderView.ResizeMode.Stretch)
            h_hdr.update()
        table.updateGeometry()
        if (vp := table.viewport()) is not None:
            vp.update()

    def _resize_browser_table_columns(self) -> None:
        if self._source_mode == "tp7":
            self._resize_single_tp7_table(self.browser_table, extended=self._tp7_extended_view)
            return
        table = self.browser_table
        h_hdr = table.horizontalHeader()
        col_count = table.columnCount()
        if h_hdr is not None and col_count in (4, 8):
            h_hdr.setMinimumSectionSize(28)
            h_hdr.setStretchLastSection(False)
            fixed_cols = (0, 2, 3, 4, 5, 6, 7) if col_count == 8 else (0, 2, 3)
            for col in fixed_cols:
                h_hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
                table.resizeColumnToContents(col)
            h_hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        table.updateGeometry()
        if (vp := table.viewport()) is not None:
            vp.update()

    def _resize_tp7_table_columns(self) -> None:
        self._resize_browser_table_columns()

    def _fill_tp7_table(
        self,
        table: QTableWidget,
        *,
        extended: bool,
        prev_fids: Sequence[int] | None,
    ) -> None:
        was_blocked = table.blockSignals(True)
        h_hdr = table.horizontalHeader()
        prev_sort_col = h_hdr.sortIndicatorSection() if (h_hdr is not None and table.isSortingEnabled()) else -1
        prev_sort_order = h_hdr.sortIndicatorOrder() if h_hdr is not None else Qt.SortOrder.AscendingOrder
        prev_sort_name: str | None = None
        if prev_sort_col >= 0:
            hdr_item = table.horizontalHeaderItem(prev_sort_col)
            if hdr_item is not None:
                prev_sort_name = hdr_item.text()

        table.setSortingEnabled(False)
        try:
            table.clearContents()
            if extended:
                headers = ["ID", "FOLDER", "RECORDING", "DATE", "DUR", "FORMAT", "SIZE"]
            else:
                headers = ["ID", "RECORDING", "SIZE", "FORMAT"]
            table.setColumnCount(len(headers))
            table.setHorizontalHeaderLabels(headers)
            table.setRowCount(len(self._tp7_files))

            for row, entry in enumerate(self._tp7_files):
                fid = int(entry.get("file_id", 0))
                disp = str(entry.get("display_path") or entry.get("filename") or f"file_{fid}.wav")
                folder, stem = _format_tp7_recording_stem(disp, str(entry.get("folder_path") or ""))
                size_bytes = int(entry.get("size_bytes", 0))
                mb = size_bytes / (1024.0 * 1024.0)
                hdr = entry.get("header") or self._tp7_headers.get(fid)
                fmt_str = str(hdr.get("format_label", "")) if isinstance(hdr, dict) else ""
                dur_raw = hdr.get("duration_seconds") if isinstance(hdr, dict) else None
                dur_sec = float(dur_raw) if dur_raw is not None else -1.0
                dur_str = format_duration_ms(dur_sec)[:-4] if dur_raw is not None else ""
                date_str = str(entry.get("date_time") or "")

                full_rel = f"{folder}/{stem}.wav" if folder != "/" else f"{stem}.wav"
                meta_parts = [part for part in (date_str, dur_str, f"{mb:.1f} MB") if part]
                tooltip = f"{full_rel}\n" + " · ".join(meta_parts)

                fmt_disp = fmt_str or "WAV"
                if extended:
                    cell_specs: list[tuple[str, Any]] = [
                        (str(fid), fid),
                        (folder, (folder.lower(), fid)),
                        (stem, (stem.lower(), fid)),
                        (date_str, (date_str, fid)),
                        (dur_str, (dur_sec, fid)),
                        (fmt_disp, (fmt_disp.lower(), fid)),
                        (f"{mb:.1f} MB", (size_bytes, fid)),
                    ]
                else:
                    cell_specs = [
                        (str(fid), fid),
                        (stem, (stem.lower(), fid)),
                        (f"{mb:.1f}M", (size_bytes, fid)),
                        (fmt_disp, (fmt_disp.lower(), fid)),
                    ]
                for col, (text, sort_key) in enumerate(cell_specs):
                    item = _SortableTableItem(text, sort_key=sort_key)
                    if col == 0:
                        item.setData(Qt.ItemDataRole.UserRole, fid)
                    item.setToolTip(tooltip)
                    table.setItem(row, col, item)

            target_sort_col = headers.index(prev_sort_name) if (prev_sort_name and prev_sort_name in headers) else -1
            if h_hdr is not None:
                h_hdr.setSortIndicator(target_sort_col, prev_sort_order)
            table.setSortingEnabled(True)
            if target_sort_col >= 0:
                table.sortItems(target_sort_col, prev_sort_order)

            self._resize_single_tp7_table(table, extended=extended)
            if self._tp7_files:
                wanted = [int(x) for x in (prev_fids or [])]
                matched_rows = [
                    r for fid in wanted if (r := self._find_row_for_file_id(table, fid)) >= 0
                ]
                table.clearSelection()
                if matched_rows:
                    if table.selectionMode() == QAbstractItemView.SelectionMode.ExtendedSelection:
                        sel_model = table.selectionModel()
                        model = table.model()
                        if sel_model is not None and model is not None:
                            for r in matched_rows:
                                sel_model.select(
                                    model.index(r, 0),
                                    QItemSelectionModel.SelectionFlag.Select
                                    | QItemSelectionModel.SelectionFlag.Rows,
                                )
                        table.setCurrentCell(matched_rows[0], 0, QItemSelectionModel.SelectionFlag.NoUpdate)
                    else:
                        table.selectRow(matched_rows[0])
                else:
                    table.selectRow(table.rowCount() - 1)
        finally:
            table.blockSignals(was_blocked)

    def _populate_tp7_table(self) -> None:
        if self._source_mode != "tp7":
            return
        usb_ids = self._selected_tp7_file_ids()
        self._fill_tp7_table(self.browser_table, extended=self._tp7_extended_view, prev_fids=usb_ids)
        self._on_tp7_selection_changed()

    def _apply_tp7_list(self, data: dict[str, Any]) -> None:
        files = data.get("files") or []
        headers_raw = data.get("headers") or {}
        self._tp7_files = list(files)
        self._tp7_headers = {int(k): v for k, v in headers_raw.items()}

        self._populate_tp7_table()
        if self._tp7_files:
            self.usb_status_label.setText("TP-7 MTP")
            self._refresh_usb_led_color()

        storage = data.get("storage")
        if isinstance(storage, dict) and storage.get("total_bytes"):
            free_gb = float(storage.get("free_bytes", 0)) / (1024.0 ** 3)
            self._set_tp7_device_text(f"TP-7 // {len(self._tp7_files)} WAV ({free_gb:.1f} GB FREE)")
        else:
            self._set_tp7_device_text(f"TP-7 // {len(self._tp7_files)} WAV")

        self.oled.set_stage(
            f"TP-7 SCAN COMPLETE // {len(self._tp7_files)} WAV FILE(S)",
            progress=1.0 if self._tp7_files else 0.0,
            accent="blue",
        )
        self._on_tp7_selection_changed()

    def _apply_tp7_inspect(self, data: dict[str, Any]) -> None:
        self._current_wav_path = None
        self._analysis_data = None
        self._reveal_target = None
        f_info = data.get("file") or {}
        h_info = data.get("header") or {}
        peak_info = data.get("peak") or {}
        pairs = peak_info.get("pairs") or []

        sr = int(h_info.get("sample_rate") or 0)
        bd = int(h_info.get("bit_depth") or 0)
        ch = int(h_info.get("channels") or 0)
        sr_str = f"{sr // 1000}kHz" if sr >= 1000 and sr % 1000 == 0 else (f"{sr / 1000:.1f}kHz" if sr else "--kHz")
        fmt_badge = f"{sr_str} {bd}-BIT {ch}CH" if sr else "TP-7 WAV"
        dur = format_duration_ms(float(h_info.get("duration_seconds") or 0.0))
        active_n = sum(1 for p in pairs if p.get("has_audio"))
        total_n = len(pairs) if pairs else max(1, ch // 2)
        bpm = h_info.get("bpm")
        stage = f"REMOTE INSPECT // {bpm:.1f} BPM" if bpm else "REMOTE INSPECT // COMPLETE"
        header_name = str(f_info.get("filename") or f_info.get("display_path") or "TP-7 WAV")
        self.oled.set_status(
            header=header_name,
            format_badge=fmt_badge,
            duration_text=dur,
            active_text=f"{active_n}/{total_n} ACTIVE",
            stage_text=stage,
            progress=1.0,
            accent="blue",
        )
        if hasattr(self, "wav_path_edit"):
            self.wav_path_edit.setText(header_name)
            self.wav_path_edit.setToolTip(str(f_info.get("display_path") or header_name))
            self.wav_path_edit.setCursorPosition(0)
        if hasattr(self, "bpm_edit"):
            self.bpm_edit.setPlaceholderText(f"AUTO ({float(bpm):.1f})" if bpm else "AUTO")
        if hasattr(self, "key_edit"):
            self.key_edit.setPlaceholderText("AUTO")
        if hasattr(self, "project_name_edit"):
            self.project_name_edit.setPlaceholderText(f"AUTO ({Path(header_name).stem})")
        if hasattr(self, "extract_btn"):
            self.extract_btn.setEnabled(False)
        self._update_post_export_buttons()

        if pairs:
            for idx, strip in enumerate(self.meter_strips):
                if idx < len(pairs):
                    pair = dict(pairs[idx])
                    p_idx = int(pair.get("pair_index", idx + 1))
                    pair.setdefault("left_channel", (p_idx - 1) * 2 + 1)
                    pair.setdefault("right_channel", p_idx * 2)
                    pair.setdefault("name", f"Track {p_idx} (Ch {pair['left_channel']}-{pair['right_channel']})")
                    strip.set_pair_data(pair, threshold_db=self._threshold_db, is_tempo_anchor=(self._tempo_track == p_idx))
                else:
                    strip.set_available(False)
        else:
            pair_count = max(1, min(6, ch // 2)) if ch > 0 else 6
            for idx, strip in enumerate(self.meter_strips):
                if idx < pair_count:
                    strip.clear_levels()
                else:
                    strip.set_available(False)

    # ------------------------------------------------------------------
    # Output Folder & Post-Export Launchers
    # ------------------------------------------------------------------

    def _choose_output_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Choose Stems Output Directory", self._resolved_output_dir())
        if chosen:
            self._stems_output_dir = Path(chosen)
            self.output_dir_edit.setText(chosen)
            self._save_preferences()

    def _update_post_export_buttons(self) -> None:
        has_reveal = bool(
            (self._reveal_target is not None and self._reveal_target[0].exists())
            or (self._current_wav_path is not None and self._current_wav_path.exists())
        )
        if hasattr(self, "reveal_finder_btn"):
            self.reveal_finder_btn.setEnabled(has_reveal)
        if self._legacy_dialog is not None and self._legacy_dialog.isVisible():
            self._legacy_dialog.sync_from_window()

    def _open_path_on_desktop(self, target: str) -> None:
        open_bin = shutil.which("open") or ("/usr/bin/open" if Path("/usr/bin/open").is_file() else None)
        if open_bin:
            subprocess.run([open_bin, target], check=False)
        else:
            QDesktopServices.openUrl(QUrl.fromLocalFile(target))

    def _open_als(self) -> None:
        res = self._last_daw_result or {}
        als = res.get("ableton_als_path")
        if als and Path(str(als)).exists():
            self._open_path_on_desktop(str(als))

    def _open_logicx(self) -> None:
        res = self._last_daw_result or {}
        logicx = res.get("logic_bundle_path")
        if logicx and Path(str(logicx)).exists():
            self._open_path_on_desktop(str(logicx))

    def _reveal_path_in_finder(self, target: str | Path, *, reveal_item: bool = True) -> None:
        open_bin = shutil.which("open") or ("/usr/bin/open" if Path("/usr/bin/open").is_file() else None)
        if sys.platform == "darwin" and open_bin:
            cmd = [open_bin, "-R", str(target)] if reveal_item else [open_bin, str(target)]
            subprocess.run(cmd, check=False)
        else:
            dest = Path(str(target)).parent if reveal_item else Path(str(target))
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(dest)))

    def _reveal_in_finder(self) -> None:
        candidates: list[tuple[Path, bool]] = []
        if self._reveal_target is not None:
            candidates.append(self._reveal_target)
        if self._current_wav_path is not None:
            candidates.append((self._current_wav_path, True))
        for cand, is_file in candidates:
            if cand.exists():
                self._reveal_path_in_finder(cand, reveal_item=is_file)
                return

    def _reveal_daw_in_finder(self) -> None:
        res = self._last_daw_result or {}
        target = (
            res.get("ableton_als_path")
            or res.get("logic_bundle_path")
            or res.get("ableton_project_dir")
            or res.get("logic_project_dir")
        )
        if not target:
            return
        self._reveal_path_in_finder(target, reveal_item=True)

    def _shutdown_worker(self, timeout_ms: int = 5000) -> None:
        self._save_preferences()
        if hasattr(self._controller, "cancel_current"):
            self._controller.cancel_current()
        self._usb_poll_timer.stop()
        if hasattr(self, "_led_blink_timer"):
            self._led_blink_timer.stop()
        self._queued_command = None
        worker = self._worker
        self._worker = None
        if worker is None:
            return
        for sig_name in ("event_emitted", "finished"):
            sig = getattr(worker, sig_name, None)
            if sig is not None:
                try:
                    sig.disconnect()
                except (TypeError, RuntimeError):
                    pass
        if hasattr(worker, "isRunning") and worker.isRunning():
            finished = worker.wait(timeout_ms) if hasattr(worker, "wait") else True
            if not finished:
                if hasattr(worker, "setParent"):
                    worker.setParent(None)
                _LINGERING_WORKERS.append(worker)

                def _cleanup_lingering(w: ControllerWorker = worker) -> None:
                    try:
                        _LINGERING_WORKERS.remove(w)
                    except ValueError:
                        pass
                    w.deleteLater()

                sig_finished = getattr(worker, "finished", None)
                if sig_finished is not None:
                    sig_finished.connect(_cleanup_lingering)
                if hasattr(worker, "isFinished") and worker.isFinished():
                    _cleanup_lingering()
                return
        worker.deleteLater()

    def resizeEvent(self, event: Any) -> None:
        super().resizeEvent(event)
        if getattr(self, "_tp7_files", None):
            self._resize_tp7_table_columns()

    def changeEvent(self, event: Any) -> None:
        super().changeEvent(event)
        if event is not None and event.type() == QEvent.Type.WindowStateChange:
            full_or_max = Qt.WindowState.WindowFullScreen | Qt.WindowState.WindowMaximized
            old_state = event.oldState() if hasattr(event, "oldState") else Qt.WindowState.WindowNoState
            if self._is_fullscreen_or_maximized() or bool(old_state & full_or_max):
                QTimer.singleShot(0, self._sync_window_size)

    def _setup_macos_menubar(self, *, force: bool = False) -> None:
        """Install a native macOS menu bar with File, View, and Window shortcuts."""
        qapp = QApplication.instance()
        if not force and isinstance(qapp, QApplication) and qapp.platformName() != "cocoa":
            return
        menu_bar = self.menuBar()
        if menu_bar is None:
            return
        menu_bar.setNativeMenuBar(True)

        file_menu = menu_bar.addMenu("File")
        open_act = QAction("Open Recording...", self)
        open_act.setShortcut(QKeySequence("Ctrl+O"))
        open_act.triggered.connect(self._browse_wav_file)
        file_menu.addAction(open_act)

        scan_act = QAction("Scan TP-7 USB", self)
        scan_act.setShortcut(QKeySequence("Ctrl+R"))
        scan_act.triggered.connect(lambda: self.scan_tp7())
        file_menu.addAction(scan_act)

        legacy_act = QAction("DAW Exporter...", self)
        legacy_act.triggered.connect(self.open_legacy_daw_dialog)
        file_menu.addAction(legacy_act)

        file_menu.addSeparator()
        close_act = QAction("Close Window", self)
        close_act.setShortcut(QKeySequence("Ctrl+W"))
        close_act.triggered.connect(self.close)
        file_menu.addAction(close_act)

        about_act = QAction("About StlipSeven Field", self)
        about_act.setMenuRole(QAction.MenuRole.AboutRole)
        about_act.triggered.connect(
            lambda: QMessageBox.about(
                self,
                "About StlipSeven Field",
                f"StlipSeven Field v{__version__}\n\n"
                "Field-recorder multitrack archive manager and roughcut stem extractor.",
            )
        )
        file_menu.addAction(about_act)

        updates_act = QAction("Check for Updates...", self)
        updates_act.setMenuRole(QAction.MenuRole.ApplicationSpecificRole)
        updates_act.triggered.connect(self._check_for_updates)
        file_menu.addAction(updates_act)

        cli_act = QAction("Install 'stlipseven' Command Line Tool...", self)
        cli_act.setMenuRole(QAction.MenuRole.ApplicationSpecificRole)
        cli_act.triggered.connect(self._install_cli_tool)
        file_menu.addAction(cli_act)

        quit_act = QAction("Quit StlipSeven Field", self)
        quit_act.setMenuRole(QAction.MenuRole.QuitRole)
        quit_act.setShortcut(QKeySequence("Ctrl+Q"))
        quit_act.triggered.connect(self._request_quit)
        file_menu.addAction(quit_act)

        view_menu = menu_bar.addMenu("View")
        compact_act = QAction("Toggle Compact / Console Layout", self)
        compact_act.setShortcut(QKeySequence("Ctrl+1"))
        compact_act.triggered.connect(self.toggle_compact)
        view_menu.addAction(compact_act)

        theme_act = QAction("Toggle White / Black Theme", self)
        theme_act.setShortcut(QKeySequence("Ctrl+T"))
        theme_act.triggered.connect(self.toggle_theme)
        view_menu.addAction(theme_act)

        ext_act = QAction("Toggle Extended TP-7 Columns", self)
        ext_act.setShortcut(QKeySequence("Ctrl+E"))
        ext_act.triggered.connect(lambda: self.toggle_tp7_extended_view())
        view_menu.addAction(ext_act)

        window_menu = menu_bar.addMenu("Window")
        min_act = QAction("Minimize", self)
        min_act.setShortcut(QKeySequence("Ctrl+M"))
        min_act.triggered.connect(self.showMinimized)
        window_menu.addAction(min_act)

        front_act = QAction("Bring to Front", self)
        front_act.triggered.connect(self._bring_to_front)
        window_menu.addAction(front_act)

    def _maybe_notify_completion(
        self,
        op: str,
        data: dict[str, Any] | None,
        *,
        error: str | None = None,
    ) -> None:
        if self.isActiveWindow():
            return
        from ..runtime import notify_desktop

        if error:
            notify_desktop("StlipSeven Field", error)
            return
        if not data:
            return
        if op == "tp7_backup":
            backed = int(data.get("backed_up") or 0)
            skipped = int(data.get("skipped") or 0)
            notify_desktop("TP-7 Backup Complete", f"{backed} backed up, {skipped} skipped.")
        elif op == "tp7_pull":
            name = Path(str(data.get("local_path") or "recording.wav")).name
            notify_desktop("TP-7 Download Complete", f"Downloaded {name}.")
        elif op == "batch_repack":
            ok = int(data.get("completed_count") or 0)
            err = int(data.get("error_count") or 0)
            fmt = str(data.get("to_format") or "").upper()
            notify_desktop("Batch Repack Complete", f"{ok} ok, {err} failed ({fmt}).")
        elif op == "batch_extract":
            ok = int(data.get("completed_count") or 0)
            err = int(data.get("error_count") or 0)
            notify_desktop("Batch Extract Complete", f"{ok} ok, {err} failed.")

    def _check_for_updates(self) -> None:
        if self._update_check_in_flight:
            return
        self._update_check_in_flight = True
        self.oled.set_stage("CHECKING FOR UPDATES...", accent="blue")

        def _worker() -> None:
            try:
                from ..updates import check_for_updates

                info = check_for_updates(__version__)
                self._update_check_done.emit(info, "")
            except Exception as exc:  # noqa: BLE001
                self._update_check_done.emit(None, str(exc))

        threading.Thread(target=_worker, name="stlipseven-update-check", daemon=True).start()

    def _on_update_check_done(self, info: Any, error: str) -> None:
        self._update_check_in_flight = False
        if error:
            self.oled.set_stage("UPDATE CHECK FAILED", accent="amber")
            QMessageBox.warning(self, "Check for Updates", error)
            return
        if info is None:
            return
        if getattr(info, "has_update", False):
            latest = getattr(info, "latest_version", "")
            url = getattr(info, "dmg_url", None) or getattr(info, "release_url", "")
            self.oled.set_stage(f"UPDATE AVAILABLE // v{latest}", accent="green")
            reply = QMessageBox.question(
                self,
                "Update Available",
                f"StlipSeven v{latest} is available (you have v{__version__}).\n\n"
                "Open the release page to download it?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            if reply == QMessageBox.StandardButton.Yes and url:
                QDesktopServices.openUrl(QUrl(str(url)))
        else:
            self.oled.set_stage(f"UP TO DATE // v{__version__}", accent="green")
            QMessageBox.information(
                self,
                "Check for Updates",
                f"You are running the latest version (v{__version__}).",
            )

    def _install_cli_tool(self) -> None:
        from ..macos_app import install_cli_symlink

        try:
            link_path, in_path = install_cli_symlink()
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(
                self,
                "Install Command Line Tool",
                f"Could not install the `stlipseven` CLI tool:\n\n{exc}",
            )
            return

        note = (
            "You can now run `stlipseven` from any Terminal window."
            if in_path
            else f"Add `{link_path.parent}` to your PATH to run `stlipseven` by name."
        )
        QMessageBox.information(
            self,
            "Command Line Tool Installed",
            f"Installed symlink:\n{link_path}\n\n{note}",
        )

    def _request_quit(self) -> None:
        self._quitting = True
        app = QApplication.instance()
        if isinstance(app, QApplication):
            app.quit()
        else:
            self.close()

    def _bring_to_front(self) -> None:
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, event: Any) -> None:
        if self._stay_alive_on_close and not self._quitting:
            self._save_preferences()
            self.hide()
            if event is not None and hasattr(event, "ignore"):
                event.ignore()
            return
        self._shutdown_worker()
        super().closeEvent(event)


class _MacOSAppEventFilter(QObject):
    """Handle macOS Dock `FileOpen` and `ApplicationActivate` events."""

    def __init__(self, window: StlipSevenFieldWindow) -> None:
        super().__init__(window)
        self._window = window

    def eventFilter(self, watched: QObject | None, event: QEvent | None) -> bool:
        if event is None:
            return False
        etype = event.type()
        if etype == QEvent.Type.Quit:
            self._window._quitting = True
        elif etype == QEvent.Type.FileOpen and isinstance(event, QFileOpenEvent):
            local_file = event.file() or event.url().toLocalFile()
            if local_file:
                self._window._bring_to_front()
                self._window.load_wav(local_file)
                return True
        elif etype == QEvent.Type.ApplicationActivate:
            if not self._window.isVisible():
                self._window._bring_to_front()
        return super().eventFilter(watched, event)


def run_ui_app(
    wav_path: str | Path | None = None,
    theme: str | None = None,
    compact: bool | None = None,
    from_tp7: bool | None = None,
    profile: str | None = None,
    threshold_db: float | None = None,
    daw: str | None = None,
    output_dir: str | Path | None = None,
) -> int:
    """Launch the StlipSeven Field desktop application and enter the Qt event loop."""
    existing = QApplication.instance()
    app = existing if isinstance(existing, QApplication) else QApplication(sys.argv[:1])
    app.setApplicationName("StlipSeven Field")
    app.setApplicationDisplayName("StlipSeven Field")
    app.setOrganizationName("StlipSeven")
    app.setOrganizationDomain("stlipseven.com")
    app.setStyle("Fusion")
    cfg = load_config()
    effective_theme = theme if theme in ("white", "black") else cfg.theme
    app.setWindowIcon(build_app_qicon(effective_theme))

    window = StlipSevenFieldWindow(
        theme=theme,
        compact=compact,
        from_tp7=from_tp7,
        profile=profile,
        threshold_db=threshold_db,
        daw=daw,
        output_dir=output_dir,
        wav_path=wav_path,
    )
    is_macos_cocoa = sys.platform == "darwin" and app.platformName() == "cocoa"
    if is_macos_cocoa:
        app.setQuitOnLastWindowClosed(False)
        window._stay_alive_on_close = True

    app_event_filter = _MacOSAppEventFilter(window)
    app.installEventFilter(app_event_filter)

    interrupted = False
    prev_sigint_handler: Any = None
    installed_sigint_handler = False

    def _on_about_to_quit() -> None:
        window._quitting = True
        window._shutdown_worker()

    app.aboutToQuit.connect(_on_about_to_quit)

    sigint_timer = QTimer(window)
    sigint_timer.setInterval(200)
    sigint_timer.timeout.connect(lambda: None)
    sigint_timer.start()

    def _on_sigint(_signum: int, _frame: Any) -> None:
        nonlocal interrupted
        interrupted = True
        window._quitting = True
        sigint_timer.stop()
        window._shutdown_worker()
        window.close()
        app.quit()

    try:
        prev_sigint_handler = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, _on_sigint)
        installed_sigint_handler = True
    except (ValueError, OSError):
        installed_sigint_handler = False

    rc = 0
    try:
        window.show()
        rc = int(app.exec())
    except KeyboardInterrupt:
        interrupted = True
        window._quitting = True
        window._shutdown_worker()
        window.close()
    finally:
        sigint_timer.stop()
        app.removeEventFilter(app_event_filter)
        window._quitting = True
        window._shutdown_worker()
        try:
            app.aboutToQuit.disconnect(_on_about_to_quit)
        except (TypeError, RuntimeError):
            pass
        if installed_sigint_handler:
            try:
                signal.signal(signal.SIGINT, prev_sigint_handler)
            except (ValueError, OSError):
                pass

    return 130 if interrupted else rc
