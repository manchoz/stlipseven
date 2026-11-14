# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""StlipSeven: TP-7 12-Track WAV to Ableton Live & Apple Logic Pro Project Generator."""

__version__ = "0.1.0"

from .core import (
    BackupError,
    analyze_tp7_wav,
    backup_tp7_recordings,
    backup_wav_file,
    create_projects_from_tp7,
    create_projects_from_wav,
    extract_active_stereo_pairs,
    restore_backup,
)
from .models import (
    BackupFormat,
    BackupResult,
    BwfMetadata,
    CueMarker,
    ProjectConfig,
    ProjectResult,
    RestoreResult,
    StereoPairInfo,
    TP7DeviceFile,
    TP7UsbDevice,
    WavAnalysis,
)

__all__ = [
    "__version__",
    "BackupError",
    "BackupFormat",
    "BackupResult",
    "BwfMetadata",
    "CueMarker",
    "ProjectConfig",
    "ProjectResult",
    "RestoreResult",
    "StereoPairInfo",
    "TP7DeviceFile",
    "TP7UsbDevice",
    "WavAnalysis",
    "analyze_tp7_wav",
    "backup_tp7_recordings",
    "backup_wav_file",
    "create_projects_from_tp7",
    "create_projects_from_wav",
    "extract_active_stereo_pairs",
    "restore_backup",
]
