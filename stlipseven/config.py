# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""Persistent JSON configuration for StlipSeven CLI and Field desktop UI."""

from __future__ import annotations

import json
import math
import os
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from .models import BackupFormat, DawTarget

_VALID_DAWS: frozenset[str] = frozenset({"ableton", "logic", "both"})
_VALID_PROFILES: frozenset[str] = frozenset({"default", "opxy"})
_VALID_BACKUP_FORMATS: frozenset[str] = frozenset({"flac", "wv", "mka"})
_VALID_THEMES: frozenset[str] = frozenset({"system", "white", "black"})
_VALID_SOURCE_MODES: frozenset[str] = frozenset({"library", "tp7"})
_VALID_TEXT_SCALES: frozenset[float] = frozenset({1.0, 1.25, 1.5, 2.0})


def _coerce_source_mode(value: Any, default: str = "library") -> str:
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in _VALID_SOURCE_MODES:
            return cleaned
        if cleaned in ("local", "backup"):
            return "library"
    return default


def _default_backup_format() -> BackupFormat:
    from .backup import default_backup_format

    return default_backup_format()


def _home_str() -> str:
    return str(Path.home())


def is_config_disabled() -> bool:
    """Return True when `STLIPSEVEN_NO_CONFIG` disables reading/writing config."""
    return os.environ.get("STLIPSEVEN_NO_CONFIG", "").strip().lower() in ("1", "true", "yes")


def get_config_path() -> Path:
    """Resolve platform-standard JSON configuration path (or `STLIPSEVEN_CONFIG`)."""
    env_override = os.environ.get("STLIPSEVEN_CONFIG", "").strip()
    if env_override:
        return Path(env_override).expanduser()

    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "StlipSeven" / "config.json"
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA", "").strip()
        base = Path(appdata).expanduser() if appdata else (home / "AppData" / "Roaming")
        return base / "StlipSeven" / "config.json"
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (home / ".config")
    return base / "stlipseven" / "config.json"


def _coerce_dir_str(value: Any, *, default: str) -> str:
    if isinstance(value, Path):
        raw = str(value).strip()
        return raw if raw else default
    if isinstance(value, str):
        raw = value.strip()
        return raw if raw else default
    return default


def _coerce_choice(value: Any, allowed: frozenset[str], default: str) -> str:
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in allowed:
            return cleaned
    return default


def _coerce_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    return default


def _coerce_threshold_db(value: Any, default: float = -70.0) -> float:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        fval = float(value)
        if math.isfinite(fval):
            return fval
    return default


def _coerce_text_scale(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 1.0
    scaled = float(value)
    return scaled if scaled in _VALID_TEXT_SCALES else 1.0


def _coerce_window_dimension(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value if 0 < value <= 16384 else 0


def _coerce_font_family(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:128]


@dataclass
class StlipSevenConfig:
    """Validated user preferences shared across CLI and Field desktop UI."""

    # Shared CLI + UI settings
    library_dir: str = field(default_factory=_home_str)
    stems_output_dir: str = field(default_factory=_home_str)
    output_dir: str = field(default_factory=_home_str)
    backup_output_dir: str = field(default_factory=_home_str)
    daw: DawTarget = "both"
    profile: str = "default"
    threshold_db: float = -70.0
    backup_format: BackupFormat = field(default_factory=_default_backup_format)

    # Field UI settings
    last_browse_dir: str = field(default_factory=_home_str)
    restore_output_dir: str = ""
    theme: str = "system"
    compact: bool = False
    text_scale: float = 1.0
    font_family: str = ""
    window_width: int = 0
    window_height: int = 0
    source_mode: str = "library"
    tp7_extended_view: bool = False
    align_grid: bool = True
    warp_clips: bool = False
    include_silent: bool = False
    open_after: bool = False
    bkp_include_silent: bool = False
    bkp_flat: bool = False

    def __post_init__(self) -> None:
        home = _home_str()
        self.library_dir = _coerce_dir_str(self.library_dir, default=home)
        self.stems_output_dir = _coerce_dir_str(self.stems_output_dir, default=home)
        self.output_dir = _coerce_dir_str(self.output_dir, default=home)
        self.backup_output_dir = _coerce_dir_str(self.backup_output_dir, default=home)
        self.daw = cast(DawTarget, _coerce_choice(self.daw, _VALID_DAWS, "both"))
        self.profile = _coerce_choice(self.profile, _VALID_PROFILES, "default")
        self.threshold_db = _coerce_threshold_db(self.threshold_db, -70.0)
        self.backup_format = cast(
            BackupFormat, _coerce_choice(self.backup_format, _VALID_BACKUP_FORMATS, _default_backup_format())
        )
        self.last_browse_dir = _coerce_dir_str(self.last_browse_dir, default=home)
        self.restore_output_dir = (
            str(self.restore_output_dir).strip()
            if isinstance(self.restore_output_dir, (str, Path))
            else ""
        )
        self.theme = _coerce_choice(self.theme, _VALID_THEMES, "system")
        self.compact = _coerce_bool(self.compact, False)
        self.text_scale = _coerce_text_scale(self.text_scale)
        self.font_family = _coerce_font_family(self.font_family)
        self.window_width = _coerce_window_dimension(self.window_width)
        self.window_height = _coerce_window_dimension(self.window_height)
        self.source_mode = _coerce_source_mode(self.source_mode, "library")
        self.tp7_extended_view = _coerce_bool(self.tp7_extended_view, False)
        self.align_grid = _coerce_bool(self.align_grid, True)
        self.warp_clips = _coerce_bool(self.warp_clips, False)
        self.include_silent = _coerce_bool(self.include_silent, False)
        self.open_after = _coerce_bool(self.open_after, False)
        self.bkp_include_silent = _coerce_bool(self.bkp_include_silent, False)
        self.bkp_flat = _coerce_bool(self.bkp_flat, False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "library_dir": self.library_dir,
            "stems_output_dir": self.stems_output_dir,
            "output_dir": self.output_dir,
            "backup_output_dir": self.backup_output_dir,
            "daw": self.daw,
            "profile": self.profile,
            "threshold_db": float(self.threshold_db),
            "backup_format": self.backup_format,
            "last_browse_dir": self.last_browse_dir,
            "restore_output_dir": self.restore_output_dir,
            "theme": self.theme,
            "compact": bool(self.compact),
            "text_scale": float(self.text_scale),
            "font_family": self.font_family,
            "window_width": int(self.window_width),
            "window_height": int(self.window_height),
            "source_mode": self.source_mode,
            "tp7_extended_view": bool(self.tp7_extended_view),
            "align_grid": bool(self.align_grid),
            "warp_clips": bool(self.warp_clips),
            "include_silent": bool(self.include_silent),
            "open_after": bool(self.open_after),
            "bkp_include_silent": bool(self.bkp_include_silent),
            "bkp_flat": bool(self.bkp_flat),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> StlipSevenConfig:
        if not isinstance(data, Mapping):
            return cls()
        home = _home_str()
        return cls(
            library_dir=_coerce_dir_str(data.get("library_dir"), default=home),
            stems_output_dir=_coerce_dir_str(data.get("stems_output_dir"), default=home),
            output_dir=_coerce_dir_str(data.get("output_dir"), default=home),
            backup_output_dir=_coerce_dir_str(data.get("backup_output_dir"), default=home),
            daw=cast(DawTarget, _coerce_choice(data.get("daw"), _VALID_DAWS, "both")),
            profile=_coerce_choice(data.get("profile"), _VALID_PROFILES, "default"),
            threshold_db=_coerce_threshold_db(data.get("threshold_db"), -70.0),
            backup_format=cast(
                BackupFormat,
                _coerce_choice(data.get("backup_format"), _VALID_BACKUP_FORMATS, _default_backup_format()),
            ),
            last_browse_dir=_coerce_dir_str(data.get("last_browse_dir"), default=home),
            restore_output_dir=(
                str(data["restore_output_dir"]).strip()
                if isinstance(data.get("restore_output_dir"), (str, Path))
                else ""
            ),
            theme=_coerce_choice(data.get("theme"), _VALID_THEMES, "system"),
            compact=_coerce_bool(data.get("compact"), False),
            text_scale=_coerce_text_scale(data.get("text_scale")),
            font_family=_coerce_font_family(data.get("font_family")),
            window_width=_coerce_window_dimension(data.get("window_width")),
            window_height=_coerce_window_dimension(data.get("window_height")),
            source_mode=_coerce_source_mode(data.get("source_mode"), "library"),
            tp7_extended_view=_coerce_bool(data.get("tp7_extended_view"), False),
            align_grid=_coerce_bool(data.get("align_grid"), True),
            warp_clips=_coerce_bool(data.get("warp_clips"), False),
            include_silent=_coerce_bool(data.get("include_silent"), False),
            open_after=_coerce_bool(data.get("open_after"), False),
            bkp_include_silent=_coerce_bool(data.get("bkp_include_silent"), False),
            bkp_flat=_coerce_bool(data.get("bkp_flat"), False),
        )


def load_config(path: Path | None = None) -> StlipSevenConfig:
    """Load `StlipSevenConfig` from disk, falling back to defaults if missing or corrupt."""
    if path is None and is_config_disabled():
        return StlipSevenConfig()
    target = Path(path).expanduser() if path is not None else get_config_path()
    try:
        raw_text = target.read_text(encoding="utf-8")
        parsed = json.loads(raw_text)
    except (OSError, ValueError, TypeError):
        return StlipSevenConfig()
    if not isinstance(parsed, Mapping):
        return StlipSevenConfig()
    return StlipSevenConfig.from_dict(parsed)


def save_config(cfg: StlipSevenConfig, path: Path | None = None) -> Path:
    """Atomically write `cfg` as formatted JSON via temp file + `os.replace`."""
    target = Path(path).expanduser() if path is not None else get_config_path()
    if path is None and is_config_disabled():
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(cfg.to_dict(), indent=2) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(payload)
            fh.flush()
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise
    return target


def reset_config(path: Path | None = None) -> StlipSevenConfig:
    """Delete the saved configuration file if present and return fresh defaults."""
    target = Path(path).expanduser() if path is not None else get_config_path()
    try:
        target.unlink(missing_ok=True)
    except OSError:
        pass
    return StlipSevenConfig()
