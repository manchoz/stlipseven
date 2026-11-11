# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""StlipSeven: TP-7 12-Track WAV to Ableton Live & Apple Logic Pro Project Generator."""

__version__ = "0.1.0"

from .models import (
    BwfMetadata,
    CueMarker,
    ProjectConfig,
    ProjectResult,
    StereoPairInfo,
    TP7DeviceFile,
    TP7UsbDevice,
    WavAnalysis,
)
from .core import (
    analyze_tp7_wav,
    create_projects_from_tp7,
    create_projects_from_wav,
    extract_active_stereo_pairs,
)

__all__ = [
    "__version__",
    "BwfMetadata",
    "CueMarker",
    "ProjectConfig",
    "ProjectResult",
    "StereoPairInfo",
    "TP7DeviceFile",
    "TP7UsbDevice",
    "WavAnalysis",
    "analyze_tp7_wav",
    "create_projects_from_tp7",
    "create_projects_from_wav",
    "extract_active_stereo_pairs",
]
