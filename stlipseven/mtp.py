# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""Teenage Engineering TP-7 USB & MTP (Media Transfer Protocol) integration."""

from __future__ import annotations

import ctypes
import ctypes.util
import math
import os
import platform
import queue
import re
import shutil
import struct
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .models import TP7DeviceFile, TP7UsbDevice, sanitize_path_component

# Teenage Engineering USB Vendor ID (0x2367 = 9063)
TE_USB_VENDOR_ID = 0x2367


class TP7MtpError(RuntimeError):
    """Raised when communicating with the TP-7 via USB/MTP fails."""


def find_mtp_binary(name: str) -> str | None:
    """Locate a libmtp CLI binary (e.g. mtp-files, mtp-getfile) on PATH or Homebrew paths."""
    found = shutil.which(name)
    if found:
        return found
    for prefix in ("/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin"):
        candidate = os.path.join(prefix, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def is_libmtp_available() -> bool:
    """Return True if libmtp shared library or CLI utilities are installed."""
    return bool(_load_libmtp() is not None or (find_mtp_binary("mtp-files") and find_mtp_binary("mtp-getfile")))


class _LIBMTPFile(ctypes.Structure):
    pass


_LIBMTPFile._fields_ = [
    ("item_id", ctypes.c_uint32),
    ("parent_id", ctypes.c_uint32),
    ("storage_id", ctypes.c_uint32),
    ("filename", ctypes.c_char_p),
    ("filesize", ctypes.c_uint64),
    ("modificationdate", ctypes.c_long),
    ("filetype", ctypes.c_int),
    ("next", ctypes.POINTER(_LIBMTPFile)),
]


class _LIBMTPFolder(ctypes.Structure):
    pass


_LIBMTPFolder._fields_ = [
    ("folder_id", ctypes.c_uint32),
    ("parent_id", ctypes.c_uint32),
    ("storage_id", ctypes.c_uint32),
    ("name", ctypes.c_char_p),
    ("sibling", ctypes.POINTER(_LIBMTPFolder)),
    ("child", ctypes.POINTER(_LIBMTPFolder)),
]


class _LIBMTPDeviceStorage(ctypes.Structure):
    pass


_LIBMTPDeviceStorage._fields_ = [
    ("id", ctypes.c_uint32),
    ("StorageType", ctypes.c_uint16),
    ("FilesystemType", ctypes.c_uint16),
    ("AccessCapability", ctypes.c_uint16),
    ("MaxCapacity", ctypes.c_uint64),
    ("FreeSpaceInBytes", ctypes.c_uint64),
    ("FreeSpaceInObjects", ctypes.c_uint64),
    ("StorageDescription", ctypes.c_char_p),
    ("VolumeIdentifier", ctypes.c_char_p),
    ("next", ctypes.POINTER(_LIBMTPDeviceStorage)),
    ("prev", ctypes.POINTER(_LIBMTPDeviceStorage)),
]


class _LIBMTPDeviceHead(ctypes.Structure):
    _fields_ = [
        ("object_bitsize", ctypes.c_uint8),
        ("params", ctypes.c_void_p),
        ("usbinfo", ctypes.c_void_p),
        ("storage", ctypes.POINTER(_LIBMTPDeviceStorage)),
    ]


@dataclass(frozen=True)
class TP7StorageInfo:
    """Storage capacity and free space reported by the TP-7 over MTP."""

    total_bytes: int
    free_bytes: int

    @property
    def free_percent(self) -> float:
        if self.total_bytes <= 0:
            return 0.0
        return (self.free_bytes / self.total_bytes) * 100.0


@dataclass(frozen=True)
class TP7WavHeaderInfo:
    """Lightweight WAV metadata parsed from a partial MTP header read."""

    channels: int
    sample_rate: int
    bit_depth: int
    sample_format: str
    duration_seconds: float
    bpm: float | None = None
    root_note: int | None = None
    meter_num: int | None = None
    meter_den: int | None = None
    data_offset: int = 0
    data_size: int = 0
    bext_description: str | None = None
    bext_originator: str | None = None
    bext_orig_date: str | None = None
    bext_orig_time: str | None = None

    @property
    def format_label(self) -> str:
        sr_khz = f"{self.sample_rate / 1000:g}k"
        return f"{self.channels}ch {sr_khz}/{self.bit_depth}b"

    def to_dict(self) -> dict[str, object]:
        return {
            "channels": self.channels,
            "sample_rate": self.sample_rate,
            "bit_depth": self.bit_depth,
            "sample_format": self.sample_format,
            "duration_seconds": round(self.duration_seconds, 3),
            "bpm": round(self.bpm, 2) if self.bpm is not None else None,
            "root_note": self.root_note,
            "meter": (
                f"{self.meter_num}/{self.meter_den}"
                if self.meter_num and self.meter_den
                else None
            ),
            "data_offset": self.data_offset,
            "data_size": self.data_size,
            "bext_description": self.bext_description,
            "bext_originator": self.bext_originator,
            "bext_orig_date": self.bext_orig_date,
            "bext_orig_time": self.bext_orig_time,
        }


_LIBMTP_CACHE: ctypes.CDLL | None = None
_LIBMTP_INITIALIZED: bool = False


def _load_libmtp() -> ctypes.CDLL | None:
    """Load libmtp shared library via ctypes for single-session MTP operations."""
    global _LIBMTP_CACHE, _LIBMTP_INITIALIZED
    if _LIBMTP_CACHE is not None:
        return _LIBMTP_CACHE

    candidates: list[str] = []
    found = ctypes.util.find_library("mtp")
    if found:
        candidates.append(found)
    candidates.extend(
        [
            "/opt/homebrew/lib/libmtp.dylib",
            "/usr/local/lib/libmtp.dylib",
            "/opt/local/lib/libmtp.dylib",
            "/usr/lib/libmtp.so",
            "/usr/lib/x86_64-linux-gnu/libmtp.so.9",
        ]
    )

    for path in candidates:
        if not path:
            continue
        if os.path.isabs(path) and not os.path.isfile(path):
            continue
        try:
            lib = ctypes.CDLL(path)
            lib.LIBMTP_Init.argtypes = []
            lib.LIBMTP_Init.restype = None
            lib.LIBMTP_Get_First_Device.argtypes = []
            lib.LIBMTP_Get_First_Device.restype = ctypes.c_void_p
            lib.LIBMTP_Release_Device.argtypes = [ctypes.c_void_p]
            lib.LIBMTP_Release_Device.restype = None
            lib.LIBMTP_Get_Folder_List.argtypes = [ctypes.c_void_p]
            lib.LIBMTP_Get_Folder_List.restype = ctypes.POINTER(_LIBMTPFolder)
            lib.LIBMTP_destroy_folder_t.argtypes = [ctypes.POINTER(_LIBMTPFolder)]
            lib.LIBMTP_destroy_folder_t.restype = None
            lib.LIBMTP_Get_Filelisting_With_Callback.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_void_p,
            ]
            lib.LIBMTP_Get_Filelisting_With_Callback.restype = ctypes.POINTER(_LIBMTPFile)
            lib.LIBMTP_destroy_file_t.argtypes = [ctypes.POINTER(_LIBMTPFile)]
            lib.LIBMTP_destroy_file_t.restype = None
            lib.LIBMTP_Get_File_To_File.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.c_char_p,
                ctypes.c_void_p,
                ctypes.c_void_p,
            ]
            lib.LIBMTP_Get_File_To_File.restype = ctypes.c_int
            lib.LIBMTP_Detect_Raw_Devices.argtypes = [
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_int),
            ]
            lib.LIBMTP_Detect_Raw_Devices.restype = ctypes.c_int
            lib.LIBMTP_Open_Raw_Device_Uncached.argtypes = [ctypes.c_void_p]
            lib.LIBMTP_Open_Raw_Device_Uncached.restype = ctypes.c_void_p
            lib.LIBMTP_Get_Children.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.POINTER(ctypes.POINTER(ctypes.c_uint32)),
            ]
            lib.LIBMTP_Get_Children.restype = ctypes.c_int
            lib.LIBMTP_Get_Filemetadata.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            lib.LIBMTP_Get_Filemetadata.restype = ctypes.POINTER(_LIBMTPFile)
            lib.LIBMTP_Get_Storage.argtypes = [ctypes.c_void_p, ctypes.c_int]
            lib.LIBMTP_Get_Storage.restype = ctypes.c_int
            lib.LIBMTP_GetPartialObject.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.c_uint64,
                ctypes.c_uint32,
                ctypes.POINTER(ctypes.POINTER(ctypes.c_ubyte)),
                ctypes.POINTER(ctypes.c_uint32),
            ]
            lib.LIBMTP_GetPartialObject.restype = ctypes.c_int
            if not _LIBMTP_INITIALIZED:
                lib.LIBMTP_Init()
                _LIBMTP_INITIALIZED = True
            _LIBMTP_CACHE = lib
            return lib
        except OSError:
            continue
    return None


def detect_te_usb_devices() -> list[TP7UsbDevice]:
    """Detect connected Teenage Engineering USB devices via macOS ioreg."""
    devices: list[TP7UsbDevice] = []
    ioreg_bin = shutil.which("ioreg") or "/usr/sbin/ioreg"
    if not os.path.exists(ioreg_bin):
        return devices

    try:
        proc = subprocess.run(
            [ioreg_bin, "-p", "IOUSB", "-l", "-w", "0"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception:
        return devices

    if proc.returncode != 0 or not proc.stdout:
        return devices

    # Parse blocks in ioreg output looking for idVendor == 9063 (0x2367)
    current_block: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if "+-o " in line:
            if current_block.get("idVendor") == str(TE_USB_VENDOR_ID):
                devices.append(
                    TP7UsbDevice(
                        vendor_id=TE_USB_VENDOR_ID,
                        product_id=int(current_block.get("idProduct", "0")),
                        product_name=current_block.get("USB Product Name", "TP-7"),
                        serial_number=current_block.get("USB Serial Number", ""),
                        manufacturer=current_block.get(
                            "USB Vendor Name", "Teenage Engineering"
                        ),
                    )
                )
            current_block = {}
            continue

        m_int = re.search(r'"(idVendor|idProduct)"\s*=\s*(\d+)', line)
        if m_int:
            current_block[m_int.group(1)] = m_int.group(2)
            continue

        m_str = re.search(
            r'"(USB Product Name|USB Vendor Name|USB Serial Number|kUSBProductString)"\s*=\s*"([^"]*)"',
            line,
        )
        if m_str:
            key = m_str.group(1)
            if key == "kUSBProductString" and "USB Product Name" not in current_block:
                current_block["USB Product Name"] = m_str.group(2)
            else:
                current_block[key] = m_str.group(2)

    if current_block.get("idVendor") == str(TE_USB_VENDOR_ID):
        devices.append(
            TP7UsbDevice(
                vendor_id=TE_USB_VENDOR_ID,
                product_id=int(current_block.get("idProduct", "0")),
                product_name=current_block.get("USB Product Name", "TP-7"),
                serial_number=current_block.get("USB Serial Number", ""),
                manufacturer=current_block.get("USB Vendor Name", "Teenage Engineering"),
            )
        )

    # Deduplicate by (product_id, serial_number)
    seen: set[tuple[int, str]] = set()
    unique: list[TP7UsbDevice] = []
    for dev in devices:
        key = (dev.product_id, dev.serial_number)
        if key not in seen:
            seen.add(key)
            unique.append(dev)
    return unique


def parse_mtp_folders_output(output: str) -> dict[int, str]:
    """Parse the output of `mtp-folders` into a mapping of folder_id -> folder_path."""
    folders: dict[int, str] = {}
    stack: list[tuple[int, str]] = []

    for line in output.splitlines():
        # Format from libmtp `mtp-folders`:
        # "100\trecordings" or "  101\t2026-11"
        m = re.match(r"^(\s*)(\d+)\s+(.+?)\s*$", line)
        if not m:
            continue
        indent = len(m.group(1).expandtabs(2))
        folder_id = int(m.group(2))
        name = m.group(3).strip()

        while stack and stack[-1][0] >= indent:
            stack.pop()
        stack.append((indent, name))
        full_path = "/".join(part for _, part in stack)
        folders[folder_id] = full_path

    return folders


def parse_mtp_files_output(
    output: str,
    folders: dict[int, str] | None = None,
    wav_only: bool = True,
) -> list[TP7DeviceFile]:
    """Parse the output of `mtp-files` into TP7DeviceFile entries."""
    folder_map = folders or {}
    files: list[TP7DeviceFile] = []

    current_id: int | None = None
    current_filename: str = ""
    current_size: int = 0
    current_parent: int = 0
    current_mtime: int = 0

    def _flush() -> None:
        nonlocal current_id, current_filename, current_size, current_parent, current_mtime
        if current_id is not None and current_filename:
            if not wav_only or current_filename.lower().endswith(".wav"):
                folder_path = folder_map.get(current_parent, "")
                files.append(
                    TP7DeviceFile(
                        file_id=current_id,
                        filename=current_filename,
                        size_bytes=current_size,
                        parent_id=current_parent,
                        folder_path=folder_path,
                        modified_timestamp=current_mtime,
                    )
                )
        current_id = None
        current_filename = ""
        current_size = 0
        current_parent = 0
        current_mtime = 0

    for raw_line in output.splitlines():
        line = raw_line.strip()
        m_id = re.match(r"^File ID\s*:\s*(\d+)", line, re.IGNORECASE)
        if m_id:
            _flush()
            current_id = int(m_id.group(1))
            continue

        m_name = re.match(r"^Filename\s*:\s*(.+)$", line, re.IGNORECASE)
        if m_name:
            current_filename = m_name.group(1).strip()
            continue

        m_size = re.match(r"^File size\s*:?\s*(\d+)", line, re.IGNORECASE)
        if m_size:
            current_size = int(m_size.group(1))
            continue

        m_parent = re.match(r"^Parent ID\s*:\s*(\d+)", line, re.IGNORECASE)
        if m_parent:
            current_parent = int(m_parent.group(1))
            continue

        m_mtime = re.match(r"^(?:Modification date|Last modified)\s*:\s*(\d+)", line, re.IGNORECASE)
        if m_mtime:
            current_mtime = int(m_mtime.group(1))
            continue

    _flush()
    return files


def _release_macos_ptpcamerad() -> bool:
    """Stop macOS `ptpcamerad` if running so `libmtp` can claim the TP-7 USB MTP interface."""
    if sys.platform != "darwin":
        return False
    pgrep_bin = shutil.which("pgrep") or ("/usr/bin/pgrep" if Path("/usr/bin/pgrep").is_file() else None)
    killall_bin = shutil.which("killall") or ("/usr/bin/killall" if Path("/usr/bin/killall").is_file() else None)
    if not pgrep_bin or not killall_bin:
        return False
    try:
        chk = subprocess.run([pgrep_bin, "-x", "ptpcamerad"], capture_output=True, timeout=5, check=False)
        if chk.returncode != 0:
            return False
        print(
            "Warning: macOS `ptpcamerad` is holding the USB MTP lock; stopping `ptpcamerad` to access TP-7...",
            file=sys.stderr,
        )
        subprocess.run([killall_bin, "-9", "ptpcamerad"], capture_output=True, timeout=5, check=False)
        return True
    except Exception:
        return False


def _read_mtp_folders(mtp_folders_bin: str | None) -> dict[int, str]:
    if not mtp_folders_bin:
        return {}
    try:
        f_proc = subprocess.run(
            [mtp_folders_bin],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if f_proc.returncode == 0 and f_proc.stdout:
            return parse_mtp_folders_output(f_proc.stdout)
    except Exception:
        pass
    return {}


_TE_MIDI_ID = b"\x00\x20\x76"
_TE_SYSEX_MARKER = 0x40
_TE_FLAG_REQUEST = 0x40
_TE_FLAG_REQUEST_ID = 0x20
_TE_CMD_GREET = 0x01
_TE_CMD_MODE = 0x04
_TE_STATUS_OK = 0x00
_TE_STATUS_BAD_REQUEST = 0x03
_TE_MODE_MTP_NEW = b"\x01\x03"
_TE_MODE_MTP_LEGACY = b"\x01\x02"


def _pack_te_7bit(data: bytes) -> bytes:
    """Pack 8-bit payload bytes into 7-bit-safe Teenage Engineering SysEx format."""
    if not data:
        return b""
    out = bytearray(len(data) + (len(data) + 6) // 7)
    high_idx = 0
    data_idx = 1
    for idx, byte in enumerate(data):
        bit = idx % 7
        out[high_idx] |= (byte >> 7) << bit
        out[data_idx] = byte & 0x7F
        data_idx += 1
        if bit == 6 and idx < len(data) - 1:
            high_idx += 8
            data_idx += 1
    return bytes(out)


def _unpack_te_7bit(data: bytes) -> bytes:
    """Unpack 7-bit-safe Teenage Engineering SysEx payload bytes back to 8-bit."""
    out = bytearray()
    idx = 0
    while idx < len(data):
        high_bits = data[idx]
        idx += 1
        for bit in range(7):
            if idx >= len(data):
                break
            out.append((data[idx] & 0x7F) | (((high_bits >> bit) & 0x01) << 7))
            idx += 1
    return bytes(out)


def _build_te_sysex_request(
    device_id: int,
    request_id: int,
    command: int,
    payload: bytes = b"",
) -> bytes:
    """Build a Teenage Engineering SysEx request frame."""
    header = bytes(
        [
            0xF0,
            _TE_MIDI_ID[0],
            _TE_MIDI_ID[1],
            _TE_MIDI_ID[2],
            device_id & 0x7F,
            _TE_SYSEX_MARKER,
            _TE_FLAG_REQUEST | _TE_FLAG_REQUEST_ID | ((request_id >> 7) & 0x1F),
            request_id & 0x7F,
            command & 0x7F,
        ]
    )
    return header + _pack_te_7bit(payload) + b"\xF7"


def _parse_midi_identity_response(message: bytes) -> int | None:
    """Extract the MIDI device ID from a Teenage Engineering Universal Identity Reply."""
    if (
        len(message) != 17
        or message[0] != 0xF0
        or message[1] != 0x7E
        or message[3] != 0x06
        or message[4] != 0x02
        or message[5:8] != _TE_MIDI_ID
        or message[-1] != 0xF7
    ):
        return None
    return int(message[2])


def _parse_te_sysex_response(message: bytes) -> tuple[int, int, int, bytes] | None:
    """Parse a Teenage Engineering SysEx response into (request_id, command, status, data)."""
    if (
        len(message) < 11
        or message[0] != 0xF0
        or message[1:4] != _TE_MIDI_ID
        or message[5] != _TE_SYSEX_MARKER
        or message[-1] != 0xF7
        or (message[6] & _TE_FLAG_REQUEST) != 0
        or (message[6] & _TE_FLAG_REQUEST_ID) == 0
    ):
        return None
    request_id = ((message[6] & 0x1F) << 7) | (message[7] & 0x7F)
    command = message[8]
    status = message[9]
    data = _unpack_te_7bit(message[10:-1])
    return request_id, command, status, data


def _is_mtp_usb_device(dev: TP7UsbDevice) -> bool:
    """Return True if a detected TE USB device is currently exposing MTP."""
    return dev.product_id != 0x8019 and "mtp" in dev.product_name.lower()


def parse_te_greet_info(data: bytes) -> dict[str, str]:
    """Parse semicolon-delimited key:value metadata from a TE SysEx greet response."""
    text = data.decode("utf-8", errors="replace").strip("\x00 \r\n")
    info: dict[str, str] = {}
    for field in text.split(";"):
        if ":" not in field:
            continue
        k, v = field.split(":", 1)
        k = k.strip()
        v = v.strip()
        if k:
            info[k] = v
    return info


def _run_te_midi_handshake(
    *,
    switch_to_mtp: bool,
    timeout_seconds: float = 12.0,
) -> tuple[bool, dict[str, str] | None]:
    """Run CoreMIDI Identity + TE SysEx greet (and optional MTP mode switch)."""
    if sys.platform != "darwin":
        return False, None

    cm_path = "/System/Library/Frameworks/CoreMIDI.framework/CoreMIDI"
    cf_path = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
    try:
        cm = ctypes.CDLL(cm_path)
        cf = ctypes.CDLL(cf_path)
    except OSError:
        return False, None

    k_cf_utf8 = 0x08000100
    cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
    cf.CFStringCreateWithCString.restype = ctypes.c_void_p
    cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
    cf.CFStringGetCString.restype = ctypes.c_bool
    cf.CFRelease.argtypes = [ctypes.c_void_p]
    cf.CFRelease.restype = None

    cm.MIDIGetNumberOfSources.argtypes = []
    cm.MIDIGetNumberOfSources.restype = ctypes.c_ulong
    cm.MIDIGetSource.argtypes = [ctypes.c_ulong]
    cm.MIDIGetSource.restype = ctypes.c_uint32
    cm.MIDIGetNumberOfDestinations.argtypes = []
    cm.MIDIGetNumberOfDestinations.restype = ctypes.c_ulong
    cm.MIDIGetDestination.argtypes = [ctypes.c_ulong]
    cm.MIDIGetDestination.restype = ctypes.c_uint32
    cm.MIDIObjectGetStringProperty.argtypes = [
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    cm.MIDIObjectGetStringProperty.restype = ctypes.c_int32
    cm.MIDIClientCreate.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    cm.MIDIClientCreate.restype = ctypes.c_int32
    cm.MIDIClientDispose.argtypes = [ctypes.c_uint32]
    cm.MIDIClientDispose.restype = ctypes.c_int32

    midi_read_proc_type = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
    cm.MIDIInputPortCreate.argtypes = [
        ctypes.c_uint32,
        ctypes.c_void_p,
        midi_read_proc_type,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    cm.MIDIInputPortCreate.restype = ctypes.c_int32
    cm.MIDIOutputPortCreate.argtypes = [
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    cm.MIDIOutputPortCreate.restype = ctypes.c_int32
    cm.MIDIPortDispose.argtypes = [ctypes.c_uint32]
    cm.MIDIPortDispose.restype = ctypes.c_int32
    cm.MIDIPortConnectSource.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    cm.MIDIPortConnectSource.restype = ctypes.c_int32
    cm.MIDIPortDisconnectSource.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    cm.MIDIPortDisconnectSource.restype = ctypes.c_int32
    cm.MIDIPacketListInit.argtypes = [ctypes.c_void_p]
    cm.MIDIPacketListInit.restype = ctypes.c_void_p
    cm.MIDIPacketListAdd.argtypes = [
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_uint64,
        ctypes.c_size_t,
        ctypes.c_void_p,
    ]
    cm.MIDIPacketListAdd.restype = ctypes.c_void_p
    cm.MIDISend.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    cm.MIDISend.restype = ctypes.c_int32

    prop_display = ctypes.c_void_p.in_dll(cm, "kMIDIPropertyDisplayName")
    prop_name = ctypes.c_void_p.in_dll(cm, "kMIDIPropertyName")

    def _endpoint_name(obj: int) -> str:
        for prop in (prop_display, prop_name):
            s_ref = ctypes.c_void_p()
            if cm.MIDIObjectGetStringProperty(obj, prop, ctypes.byref(s_ref)) == 0 and s_ref.value:
                buf = ctypes.create_string_buffer(256)
                ok = cf.CFStringGetCString(s_ref.value, buf, 256, k_cf_utf8)
                cf.CFRelease(s_ref.value)
                if ok:
                    return buf.value.decode("utf-8", errors="replace")
        return ""

    src_ep = 0
    for idx in range(cm.MIDIGetNumberOfSources()):
        ep = cm.MIDIGetSource(idx)
        if "TP-7" in _endpoint_name(ep):
            src_ep = ep
            break

    dst_ep = 0
    for idx in range(cm.MIDIGetNumberOfDestinations()):
        ep = cm.MIDIGetDestination(idx)
        if "TP-7" in _endpoint_name(ep):
            dst_ep = ep
            break

    if not src_ep or not dst_ep:
        return False, None

    rx_queue: queue.Queue[bytes] = queue.Queue()
    sysex_buf = bytearray()
    is_arm64 = platform.machine().lower() in ("arm64", "aarch64")

    @midi_read_proc_type
    def _on_midi_read(pktlist_ptr: int, _refcon: int, _src_refcon: int) -> None:
        if not pktlist_ptr:
            return
        num_packets = ctypes.c_uint32.from_address(pktlist_ptr).value
        addr = pktlist_ptr + 4
        for _ in range(num_packets):
            length = ctypes.c_uint16.from_address(addr + 8).value
            chunk = ctypes.string_at(addr + 10, length)
            for b in chunk:
                if b == 0xF0:
                    sysex_buf.clear()
                    sysex_buf.append(b)
                elif sysex_buf:
                    sysex_buf.append(b)
                    if b == 0xF7:
                        rx_queue.put(bytes(sysex_buf))
                        sysex_buf.clear()
            nxt = addr + 10 + length
            addr = (nxt + 3) & ~3 if is_arm64 else nxt

    cf_client = cf.CFStringCreateWithCString(None, b"stlipseven", k_cf_utf8)
    cf_in = cf.CFStringCreateWithCString(None, b"stlipseven-in", k_cf_utf8)
    cf_out = cf.CFStringCreateWithCString(None, b"stlipseven-out", k_cf_utf8)
    client = ctypes.c_uint32(0)
    in_port = ctypes.c_uint32(0)
    out_port = ctypes.c_uint32(0)

    def _send_sysex(payload: bytes) -> bool:
        pkt_buf = (ctypes.c_ubyte * (64 + len(payload)))()
        pkt = cm.MIDIPacketListInit(pkt_buf)
        if not pkt:
            return False
        data_buf = (ctypes.c_ubyte * len(payload))(*payload)
        pkt = cm.MIDIPacketListAdd(pkt_buf, len(pkt_buf), pkt, 0, len(payload), data_buf)
        if not pkt:
            return False
        return cm.MIDISend(out_port.value, dst_ep, pkt_buf) == 0

    def _recv_until(deadline: float) -> bytes | None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            return rx_queue.get(timeout=remaining)
        except queue.Empty:
            return None

    greet_info: dict[str, str] | None = None
    try:
        if cm.MIDIClientCreate(cf_client, None, None, ctypes.byref(client)) != 0:
            return False, None
        if cm.MIDIInputPortCreate(client.value, cf_in, _on_midi_read, None, ctypes.byref(in_port)) != 0:
            return False, None
        if cm.MIDIOutputPortCreate(client.value, cf_out, ctypes.byref(out_port)) != 0:
            return False, None
        if cm.MIDIPortConnectSource(in_port.value, src_ep, None) != 0:
            return False, None

        # 1. Universal MIDI Identity Request -> device_id (0x19 for TP-7)
        if not _send_sysex(b"\xF0\x7E\x7F\x06\x01\xF7"):
            return False, None
        device_id: int | None = None
        id_deadline = time.monotonic() + 2.0
        while time.monotonic() < id_deadline:
            msg = _recv_until(id_deadline)
            if msg is None:
                break
            parsed_id = _parse_midi_identity_response(msg)
            if parsed_id is not None:
                device_id = parsed_id
                break
        if device_id is None:
            return False, None

        # 2. TE SysEx greet (0x01) -> product, firmware, OS, serial, SKU
        req_id = 1
        if _send_sysex(_build_te_sysex_request(device_id, req_id, _TE_CMD_GREET)):
            greet_deadline = time.monotonic() + 1.5
            while time.monotonic() < greet_deadline:
                msg = _recv_until(greet_deadline)
                if msg is None:
                    break
                parsed = _parse_te_sysex_response(msg)
                if parsed and parsed[0] == req_id and parsed[1] == _TE_CMD_GREET:
                    if parsed[2] == _TE_STATUS_OK:
                        greet_info = parse_te_greet_info(parsed[3])
                    break

        if not switch_to_mtp:
            return greet_info is not None, greet_info

        # 3. TE SysEx mode command (0x04) -> MTP [0x01, 0x03], fallback [0x01, 0x02]
        switched = False
        for mode_payload in (_TE_MODE_MTP_NEW, _TE_MODE_MTP_LEGACY):
            req_id += 1
            if not _send_sysex(_build_te_sysex_request(device_id, req_id, _TE_CMD_MODE, mode_payload)):
                return False, greet_info
            mode_deadline = time.monotonic() + 2.0
            retry_legacy = False
            while time.monotonic() < mode_deadline:
                msg = _recv_until(mode_deadline)
                if msg is None:
                    break
                parsed = _parse_te_sysex_response(msg)
                if not parsed or parsed[0] != req_id or parsed[1] != _TE_CMD_MODE:
                    continue
                if parsed[2] == _TE_STATUS_OK:
                    switched = True
                    break
                if parsed[2] == _TE_STATUS_BAD_REQUEST and mode_payload == _TE_MODE_MTP_NEW:
                    retry_legacy = True
                    break
                return False, greet_info
            if switched or not retry_legacy:
                break

        if not switched:
            return False, greet_info
    finally:
        if in_port.value and src_ep:
            cm.MIDIPortDisconnectSource(in_port.value, src_ep)
        if in_port.value:
            cm.MIDIPortDispose(in_port.value)
        if out_port.value:
            cm.MIDIPortDispose(out_port.value)
        if client.value:
            cm.MIDIClientDispose(client.value)
        for ref in (cf_client, cf_in, cf_out):
            if ref:
                cf.CFRelease(ref)

    # 4. Wait for TP-7 to disconnect Audio/MIDI and re-enumerate as TP-7 MTP Device
    usb_deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < usb_deadline:
        if any(_is_mtp_usb_device(d) for d in detect_te_usb_devices()):
            return True, greet_info
        time.sleep(0.25)
    return False, greet_info


def query_tp7_midi_greet() -> dict[str, str] | None:
    """Query TP-7 metadata (firmware, OS, SKU, mode) via TE SysEx greet without switching mode."""
    _ok, info = _run_te_midi_handshake(switch_to_mtp=False)
    return info


def switch_tp7_to_mtp_via_midi(timeout_seconds: float = 12.0) -> bool:
    """Switch a connected TP-7 from USB Audio/MIDI mode to MTP via macOS CoreMIDI SysEx.

    Returns True if the device re-enumerated as a TP-7 MTP device within ``timeout_seconds``.
    """
    ok, _info = _run_te_midi_handshake(switch_to_mtp=True, timeout_seconds=timeout_seconds)
    return ok


def _ensure_tp7_mtp_mode() -> bool:
    """If a TP-7 is attached in USB Audio/MIDI mode, switch it to MTP via CoreMIDI SysEx."""
    te_devs = detect_te_usb_devices()
    if not te_devs or any(_is_mtp_usb_device(d) for d in te_devs):
        return False
    print(
        "Switching TP-7 from USB Audio/MIDI mode to MTP mode via MIDI...",
        file=sys.stderr,
    )
    return switch_tp7_to_mtp_via_midi()


def _raise_no_mtp_device_error() -> None:
    """Raise an actionable TP7MtpError based on currently attached USB devices."""
    te_devs = detect_te_usb_devices()
    if te_devs:
        dev = te_devs[0]
        if not _is_mtp_usb_device(dev):
            raise TP7MtpError(
                f"Detected {dev.product_name} on USB [0x{dev.vendor_id:04x}:0x{dev.product_id:04x}], "
                "but it is not in MTP mode and automatic MIDI switching did not complete.\n"
                "Hold Stop while turning Power on (Power + Stop) to enter MTP mode on the TP-7."
            )
        raise TP7MtpError(
            f"Detected {dev.product_name} on USB, but could not open MTP session.\n"
            "Make sure the TP-7 is turned on, unlocked, and that Teenage Engineering Field Kit, "
            "Android File Transfer, or macOS `ptpcamerad` (`killall -9 ptpcamerad`) is not holding the USB lock."
        )
    raise TP7MtpError(
        "No TP-7 MTP device found. Connect your TP-7 via USB-C (it will switch to MTP automatically on macOS, "
        "or hold Stop while turning Power on (Power + Stop))."
    )


_LIBC_FREE = None


def _libc_free(ptr: object) -> None:
    """Free a C heap pointer allocated by libmtp (e.g. Detect_Raw_Devices / Get_Children)."""
    global _LIBC_FREE
    if not ptr:
        return
    try:
        if _LIBC_FREE is None:
            libc_path = ctypes.util.find_library("c") or "/usr/lib/libSystem.B.dylib"
            libc = ctypes.CDLL(libc_path)
            libc.free.argtypes = [ctypes.c_void_p]
            libc.free.restype = None
            _LIBC_FREE = libc.free
        _LIBC_FREE(ptr)
    except Exception:
        pass


def _open_uncached_raw_device(lib: ctypes.CDLL) -> ctypes.c_void_p | None:
    """Open the first detected MTP device in uncached mode so Get_Children works reliably."""
    raw_ptr = ctypes.c_void_p()
    num = ctypes.c_int(0)
    try:
        err = lib.LIBMTP_Detect_Raw_Devices(ctypes.byref(raw_ptr), ctypes.byref(num))
    except Exception:
        return None
    if err != 0 or not isinstance(num.value, int) or num.value <= 0 or not raw_ptr.value:
        if raw_ptr.value:
            _libc_free(raw_ptr)
        return None
    try:
        return lib.LIBMTP_Open_Raw_Device_Uncached(raw_ptr)
    finally:
        _libc_free(raw_ptr)


def _open_libmtp_device(lib: ctypes.CDLL) -> ctypes.c_void_p:
    """Open the first MTP device via libmtp, auto-switching via MIDI and releasing `ptpcamerad` if needed."""
    _ensure_tp7_mtp_mode()
    dev = _open_uncached_raw_device(lib) or lib.LIBMTP_Get_First_Device()
    if not dev:
        te_devs = detect_te_usb_devices()
        if te_devs and _is_mtp_usb_device(te_devs[0]) and _release_macos_ptpcamerad():
            dev = _open_uncached_raw_device(lib) or lib.LIBMTP_Get_First_Device()
    if not dev:
        _raise_no_mtp_device_error()
    return dev


def _collect_libmtp_folders(
    lib: ctypes.CDLL,
    dev: ctypes.c_void_p,
) -> dict[int, str]:
    """Read folder tree from an open libmtp device session."""
    folder_map: dict[int, str] = {}
    root_ptr = lib.LIBMTP_Get_Folder_List(dev)
    if not root_ptr:
        return folder_map

    def _walk(node_ptr: ctypes.POINTER(_LIBMTPFolder), prefix: str) -> None:
        cur = node_ptr
        while bool(cur):
            node = cur.contents
            raw_name = node.name.decode("utf-8", errors="replace") if node.name else ""
            full_path = f"{prefix}/{raw_name}".strip("/") if prefix else raw_name
            folder_map[int(node.folder_id)] = full_path
            if bool(node.child):
                _walk(node.child, full_path)
            cur = node.sibling

    try:
        _walk(root_ptr, "")
    finally:
        lib.LIBMTP_destroy_folder_t(root_ptr)
    return folder_map


def _list_wav_files_uncached_via_children(
    lib: ctypes.CDLL,
    dev: ctypes.c_void_p,
) -> list[TP7DeviceFile] | None:
    """Recursively traverse MTP folders via LIBMTP_Get_Children + LIBMTP_Get_Filemetadata.

    Returns None if Get_Children is unsupported (e.g., cached device or mocked lib).
    """
    files: list[TP7DeviceFile] = []
    seen_folders: set[int] = set()

    def _walk(parent_id: int, folder_path: str) -> bool:
        children_ptr = ctypes.POINTER(ctypes.c_uint32)()
        count = lib.LIBMTP_Get_Children(dev, 0, parent_id, ctypes.byref(children_ptr))
        if not isinstance(count, int) or count < 0:
            return False
        try:
            child_ids = [int(children_ptr[i]) for i in range(count)] if count > 0 and bool(children_ptr) else []
        finally:
            if bool(children_ptr):
                _libc_free(children_ptr)

        for oid in child_ids:
            meta = lib.LIBMTP_Get_Filemetadata(dev, oid)
            if not bool(meta):
                continue
            try:
                raw_name = (
                    meta.contents.filename.decode("utf-8", errors="replace")
                    if meta.contents.filename
                    else ""
                )
                ftype = int(meta.contents.filetype)
                size_bytes = int(meta.contents.filesize)
                mtime = int(meta.contents.modificationdate)
                pid = int(meta.contents.parent_id)
            finally:
                lib.LIBMTP_destroy_file_t(meta)

            if ftype == 0:  # LIBMTP_FILETYPE_FOLDER
                if oid not in seen_folders:
                    seen_folders.add(oid)
                    sub_path = f"{folder_path}/{raw_name}".strip("/") if folder_path else raw_name
                    _walk(oid, sub_path)
            elif raw_name.lower().endswith(".wav"):
                files.append(
                    TP7DeviceFile(
                        file_id=oid,
                        filename=raw_name,
                        size_bytes=size_bytes,
                        parent_id=pid,
                        folder_path=folder_path,
                        modified_timestamp=mtime,
                    )
                )
        return True

    if not _walk(0xFFFFFFFF, ""):
        return None
    return files


def _list_wav_files_via_lib(lib: ctypes.CDLL, dev: ctypes.c_void_p) -> list[TP7DeviceFile]:
    """List and sort WAV files using an already-open libmtp device session."""
    uncached_files = _list_wav_files_uncached_via_children(lib, dev)
    if uncached_files is not None:
        files = uncached_files
    else:
        folders = _collect_libmtp_folders(lib, dev)
        files = []
        cur = lib.LIBMTP_Get_Filelisting_With_Callback(dev, None, None)
        while bool(cur):
            nxt = cur.contents.next
            try:
                raw_name = (
                    cur.contents.filename.decode("utf-8", errors="replace")
                    if cur.contents.filename
                    else ""
                )
                if raw_name.lower().endswith(".wav"):
                    parent_id = int(cur.contents.parent_id)
                    files.append(
                        TP7DeviceFile(
                            file_id=int(cur.contents.item_id),
                            filename=raw_name,
                            size_bytes=int(cur.contents.filesize),
                            parent_id=parent_id,
                            folder_path=folders.get(parent_id, ""),
                            modified_timestamp=int(cur.contents.modificationdate),
                        )
                    )
            finally:
                lib.LIBMTP_destroy_file_t(cur)
            cur = nxt

    files.sort(
        key=lambda f: (
            1 if "recording" in f.folder_path.lower() else 0,
            f.modified_timestamp,
            f.filename,
            f.file_id,
        )
    )
    return files


def _read_libmtp_storage_info(lib: ctypes.CDLL, dev: ctypes.c_void_p) -> TP7StorageInfo | None:
    """Read total and free storage bytes from an already-open libmtp device session."""
    try:
        head = ctypes.cast(dev, ctypes.POINTER(_LIBMTPDeviceHead)).contents
        if not bool(head.storage):
            if lib.LIBMTP_Get_Storage(dev, 0) != 0:
                return None
            head = ctypes.cast(dev, ctypes.POINTER(_LIBMTPDeviceHead)).contents
        cur = head.storage
        total_bytes = 0
        free_bytes = 0
        while bool(cur):
            st = cur.contents
            total_bytes += int(st.MaxCapacity)
            free_bytes += int(st.FreeSpaceInBytes)
            cur = st.next
        if total_bytes <= 0:
            return None
        return TP7StorageInfo(total_bytes=total_bytes, free_bytes=free_bytes)
    except Exception:
        return None


_LAST_STORAGE_INFO: TP7StorageInfo | None = None
_LAST_HEADER_MAP: dict[int, TP7WavHeaderInfo] = {}


def get_last_tp7_storage_info() -> TP7StorageInfo | None:
    """Return storage info captured during the most recent list_tp7_wav_files() call."""
    return _LAST_STORAGE_INFO


def get_last_tp7_header_map() -> dict[int, TP7WavHeaderInfo]:
    """Return header metadata captured during the most recent list_tp7_wav_files(include_headers=True) call."""
    return dict(_LAST_HEADER_MAP)


def _read_mtp_partial_bytes(
    lib: ctypes.CDLL,
    dev: ctypes.c_void_p,
    file_id: int,
    offset: int,
    length: int,
) -> bytes | None:
    """Read up to ``length`` bytes from an MTP object starting at ``offset``."""
    if length <= 0 or not hasattr(lib, "LIBMTP_GetPartialObject"):
        return None
    buf_ptr = ctypes.POINTER(ctypes.c_ubyte)()
    got = ctypes.c_uint32(0)
    try:
        rc = lib.LIBMTP_GetPartialObject(
            dev,
            int(file_id),
            int(offset),
            int(length),
            ctypes.byref(buf_ptr),
            ctypes.byref(got),
        )
        if rc != 0 or not isinstance(got.value, int) or got.value <= 0 or not bool(buf_ptr):
            return None
        return ctypes.string_at(buf_ptr, got.value)
    except Exception:
        return None
    finally:
        if bool(buf_ptr):
            _libc_free(buf_ptr)


def _parse_wav_header_bytes(hdr: bytes, total_file_size: int = 0) -> TP7WavHeaderInfo | None:
    """Parse fmt/acid/bext/ds64/data metadata from a partial WAV header buffer."""
    if len(hdr) < 12:
        return None
    riff_id, _riff_size, wave_id = struct.unpack_from("<4sI4s", hdr, 0)
    if riff_id not in (b"RIFF", b"RF64", b"BW64") or wave_id != b"WAVE":
        return None

    channels = 0
    sample_rate = 0
    byte_rate = 0
    bit_depth = 0
    sample_format = "pcm"
    data_offset = 0
    data_size = 0
    ds64_data_size = 0
    bpm: float | None = None
    root_note: int | None = None
    meter_num: int | None = None
    meter_den: int | None = None
    bext_desc: str | None = None
    bext_orig: str | None = None
    bext_date: str | None = None
    bext_time: str | None = None

    pos = 12
    while pos + 8 <= len(hdr):
        cid, csz = struct.unpack_from("<4sI", hdr, pos)
        payload_start = pos + 8
        payload_end = min(len(hdr), payload_start + csz)
        if cid == b"ds64" and payload_start + 16 <= len(hdr):
            _riff64, ds64_data_size = struct.unpack_from("<QQ", hdr, payload_start)
        elif cid == b"fmt " and payload_start + 16 <= len(hdr):
            fmt_tag, channels, sample_rate, byte_rate, _ba, bit_depth = struct.unpack_from(
                "<HHIIHH", hdr, payload_start
            )
            if fmt_tag == 3:
                sample_format = "float"
            elif fmt_tag == 0xFFFE and payload_start + 40 <= len(hdr):
                sub_fmt = struct.unpack_from("<H", hdr, payload_start + 24)[0]
                if sub_fmt == 3:
                    sample_format = "float"
        elif cid == b"acid" and payload_start + 24 <= len(hdr):
            _flags, r_note, _u1, _u2, _beats, m_den, m_num, tempo = struct.unpack_from(
                "<IHHfIHhf", hdr, payload_start
            )
            root_note = int(r_note)
            if m_num > 0 and m_den > 0:
                meter_num = int(m_num)
                meter_den = int(m_den)
            if math.isfinite(tempo) and 10.0 <= tempo <= 500.0:
                bpm = float(tempo)
        elif cid == b"bext" and payload_start + 348 <= len(hdr):
            bext_desc = hdr[payload_start : payload_start + 256].split(b"\x00", 1)[0].decode(
                "utf-8", errors="replace"
            ).strip() or None
            bext_orig = hdr[payload_start + 256 : payload_start + 288].split(b"\x00", 1)[0].decode(
                "utf-8", errors="replace"
            ).strip() or None
            d_raw = hdr[payload_start + 320 : payload_start + 330].split(b"\x00", 1)[0].decode(
                "ascii", errors="replace"
            ).strip()
            t_raw = hdr[payload_start + 330 : payload_start + 338].split(b"\x00", 1)[0].decode(
                "ascii", errors="replace"
            ).strip()
            bext_date = d_raw or None
            bext_time = t_raw or None
        elif cid == b"data":
            data_offset = payload_start
            data_size = ds64_data_size if (csz == 0xFFFFFFFF and ds64_data_size > 0) else csz
            break
        if csz == 0xFFFFFFFF and cid != b"ds64":
            break
        pos = payload_start + csz + (csz & 1)
        if payload_end < payload_start + csz:
            break

    if channels <= 0 or sample_rate <= 0 or bit_depth <= 0:
        return None
    eff_byte_rate = byte_rate or (sample_rate * channels * (bit_depth // 8))
    if total_file_size > 0 and data_offset > 0 and (data_size == 0 or total_file_size > 0xFFFFFFFF):
        eff_data_size = max(0, total_file_size - data_offset)
    else:
        eff_data_size = data_size
    duration = (eff_data_size / eff_byte_rate) if eff_byte_rate > 0 else 0.0
    return TP7WavHeaderInfo(
        channels=channels,
        sample_rate=sample_rate,
        bit_depth=bit_depth,
        sample_format=sample_format,
        duration_seconds=duration,
        bpm=bpm,
        root_note=root_note,
        meter_num=meter_num,
        meter_den=meter_den,
        data_offset=data_offset,
        data_size=eff_data_size,
        bext_description=bext_desc,
        bext_originator=bext_orig,
        bext_orig_date=bext_date,
        bext_orig_time=bext_time,
    )


def _parse_cue_positions_from_bytes(buf: bytes, sample_rate: int) -> list[dict[str, object]]:
    """Scan a buffer for a WAV 'cue ' chunk and return marker positions in seconds."""
    markers: list[dict[str, object]] = []
    idx = buf.find(b"cue ")
    if idx < 0 or idx + 12 > len(buf):
        return markers
    csz = struct.unpack_from("<I", buf, idx + 4)[0]
    num_cues = struct.unpack_from("<I", buf, idx + 8)[0]
    if csz < 4 + num_cues * 24 or num_cues > 4096:
        return markers
    pos = idx + 12
    for _ in range(num_cues):
        if pos + 24 > len(buf):
            break
        cue_id, _position, _fcc, _cstart, _bstart, sample_offset = struct.unpack_from(
            "<II4sIII", buf, pos
        )
        markers.append(
            {
                "cue_id": int(cue_id),
                "sample_offset": int(sample_offset),
                "seconds": round(sample_offset / sample_rate, 3) if sample_rate > 0 else 0.0,
            }
        )
        pos += 24
    return markers


def _analyze_raw_pcm_peak(
    raw: bytes,
    channels: int,
    bit_depth: int,
    sample_format: str,
    threshold_db: float = -70.0,
) -> list[dict[str, object]]:
    """Compute per-track/stereo-pair peak & RMS dBFS from a raw interleaved audio slice."""
    sampwidth = bit_depth // 8
    block_align = channels * sampwidth
    if block_align <= 0 or len(raw) < block_align:
        return []
    num_frames = len(raw) // block_align
    usable = num_frames * block_align
    mv = memoryview(raw)[:usable]

    ch_peaks = [0.0] * channels
    ch_sum_sq = [0.0] * channels
    scale = float(1 << (bit_depth - 1)) if sample_format == "pcm" else 1.0

    if sample_format == "float" and bit_depth == 32:
        floats = struct.unpack_from(f"<{num_frames * channels}f", mv)
        for ch in range(channels):
            vals = floats[ch::channels]
            pk = max((abs(v) for v in vals), default=0.0)
            ch_peaks[ch] = pk
            ch_sum_sq[ch] = sum(v * v for v in vals)
    elif sample_format == "pcm" and bit_depth == 16:
        ints = struct.unpack_from(f"<{num_frames * channels}h", mv)
        for ch in range(channels):
            vals = ints[ch::channels]
            pk = max((abs(v) for v in vals), default=0) / scale
            ch_peaks[ch] = pk
            ch_sum_sq[ch] = sum((v / scale) ** 2 for v in vals)
    elif sample_format == "pcm" and bit_depth == 24:
        for ch in range(channels):
            b0_s = mv[ch * 3 :: block_align]
            b1_s = mv[ch * 3 + 1 :: block_align]
            b2_s = mv[ch * 3 + 2 :: block_align]
            pk_i = 0
            ssq = 0.0
            for b0, b1, b2 in zip(b0_s, b1_s, b2_s):
                v = b0 | (b1 << 8) | (b2 << 16)
                if v & 0x800000:
                    v -= 0x1000000
                av = -v if v < 0 else v
                if av > pk_i:
                    pk_i = av
                nv = v / scale
                ssq += nv * nv
            ch_peaks[ch] = pk_i / scale
            ch_sum_sq[ch] = ssq
    elif sample_format == "pcm" and bit_depth == 32:
        ints = struct.unpack_from(f"<{num_frames * channels}i", mv)
        for ch in range(channels):
            vals = ints[ch::channels]
            pk = max((abs(v) for v in vals), default=0) / scale
            ch_peaks[ch] = pk
            ch_sum_sq[ch] = sum((v / scale) ** 2 for v in vals)

    def _to_db(amp: float) -> float | None:
        return round(20.0 * math.log10(amp), 2) if amp > 0.0 else None

    pairs: list[dict[str, object]] = []
    if channels == 1:
        pk_db = _to_db(ch_peaks[0])
        rms_db = _to_db(math.sqrt(ch_sum_sq[0] / num_frames)) if ch_sum_sq[0] > 0.0 else None
        pairs.append(
            {
                "pair_index": 1,
                "channels": "Ch 1 (Mono)",
                "peak_dbfs": pk_db,
                "rms_dbfs": rms_db,
                "has_audio": pk_db is not None and pk_db >= threshold_db,
            }
        )
        return pairs

    for idx in range(0, channels, 2):
        r_idx = idx + 1 if idx + 1 < channels else idx
        pk = max(ch_peaks[idx], ch_peaks[r_idx])
        rms = math.sqrt((ch_sum_sq[idx] + ch_sum_sq[r_idx]) / (2.0 * num_frames))
        pk_db = _to_db(pk)
        rms_db = _to_db(rms)
        pairs.append(
            {
                "pair_index": (idx // 2) + 1,
                "channels": f"Ch {idx + 1}-{r_idx + 1}",
                "peak_dbfs": pk_db,
                "rms_dbfs": rms_db,
                "has_audio": pk_db is not None and pk_db >= threshold_db,
            }
        )
    return pairs


def list_tp7_wav_files_with_storage(
    include_headers: bool = False,
) -> tuple[list[TP7DeviceFile], TP7StorageInfo | None]:
    """List all .wav recordings and device storage stats in a single MTP session."""
    global _LAST_STORAGE_INFO, _LAST_HEADER_MAP
    _LAST_STORAGE_INFO = None
    _LAST_HEADER_MAP = {}
    lib = _load_libmtp()
    if lib is not None:
        dev = _open_libmtp_device(lib)
        try:
            storage = _read_libmtp_storage_info(lib, dev)
            _LAST_STORAGE_INFO = storage
            files = _list_wav_files_via_lib(lib, dev)
            if include_headers:
                hdr_map: dict[int, TP7WavHeaderInfo] = {}
                for f in files:
                    hdr_bytes = _read_mtp_partial_bytes(lib, dev, f.file_id, 0, 512)
                    if hdr_bytes:
                        parsed = _parse_wav_header_bytes(hdr_bytes, f.size_bytes)
                        if parsed is not None:
                            hdr_map[f.file_id] = parsed
                _LAST_HEADER_MAP = hdr_map
            return files, storage
        finally:
            lib.LIBMTP_Release_Device(dev)

    mtp_files_bin = find_mtp_binary("mtp-files")
    if not mtp_files_bin:
        raise TP7MtpError(
            "MTP command-line tools (`libmtp`) are not installed.\n"
            "Install them via Homebrew with:\n"
            "  brew install libmtp"
        )

    def _run_mtp_files() -> tuple[subprocess.CompletedProcess[str], str]:
        try:
            proc = subprocess.run(
                [mtp_files_bin],
                capture_output=True,
                text=True,
                timeout=25,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise TP7MtpError("Timed out while listing files on TP-7 via MTP.") from exc
        return proc, (proc.stdout or "") + "\n" + (proc.stderr or "")

    _ensure_tp7_mtp_mode()
    proc, combined_out = _run_mtp_files()
    if "Unable to open raw device" in combined_out:
        te_devs = detect_te_usb_devices()
        if te_devs and _is_mtp_usb_device(te_devs[0]) and _release_macos_ptpcamerad():
            proc, combined_out = _run_mtp_files()

    if "No Devices" in combined_out or "Unable to open raw device" in combined_out:
        _raise_no_mtp_device_error()

    wav_files = parse_mtp_files_output(proc.stdout or "", folders=None, wav_only=True)
    # Sort so recordings/ folder comes first and newest/highest file_id comes last
    wav_files.sort(
        key=lambda f: (
            1 if "recording" in f.folder_path.lower() else 0,
            f.modified_timestamp,
            f.filename,
            f.file_id,
        )
    )
    return wav_files, None


def list_tp7_wav_files(include_headers: bool = False) -> list[TP7DeviceFile]:
    """List all .wav recordings on a connected TP-7 device over MTP."""
    files, _storage = list_tp7_wav_files_with_storage(include_headers=include_headers)
    return files


def inspect_tp7_wav_remote(
    selector: str | None = None,
    *,
    peak: bool = False,
    peak_seconds: float = 1.0,
    threshold_db: float = -70.0,
) -> dict[str, object]:
    """Inspect a TP-7 WAV recording's header (and optional audio peak check) without full download."""
    lib = _load_libmtp()
    if lib is None:
        raise TP7MtpError(
            "Remote partial inspection requires `libmtp` shared library (`brew install libmtp`)."
        )
    dev = _open_libmtp_device(lib)
    try:
        files = _list_wav_files_via_lib(lib, dev)
        target = select_tp7_file(files, selector)
        hdr_bytes = _read_mtp_partial_bytes(lib, dev, target.file_id, 0, 4096)
        if not hdr_bytes:
            raise TP7MtpError(f"Could not read WAV header from TP-7 for {target.display_path}.")
        header = _parse_wav_header_bytes(hdr_bytes, target.size_bytes)
        if header is None:
            raise TP7MtpError(f"Unrecognized WAV header in {target.display_path}.")

        cue_markers = _parse_cue_positions_from_bytes(hdr_bytes, header.sample_rate)
        data_end = header.data_offset + header.data_size
        if not cue_markers and target.size_bytes > data_end + 12:
            tail_start = max(data_end, target.size_bytes - 16384)
            tail_len = target.size_bytes - tail_start
            tail_bytes = _read_mtp_partial_bytes(lib, dev, target.file_id, tail_start, tail_len)
            if tail_bytes:
                cue_markers = _parse_cue_positions_from_bytes(tail_bytes, header.sample_rate)

        peak_result: dict[str, object] | None = None
        if peak and header.data_offset > 0 and header.data_size > 0:
            block_align = header.channels * (header.bit_depth // 8)
            if block_align > 0:
                target_frames = max(1, int(header.sample_rate * max(0.05, peak_seconds)))
                # Cap peak transfer at 2 MB so multi-GB 12ch files remain sub-second
                max_bytes = 2 * 1024 * 1024
                want_bytes = min(header.data_size, target_frames * block_align, max_bytes)
                want_bytes = (want_bytes // block_align) * block_align
                if want_bytes >= block_align:
                    mid_offset = ((header.data_size - want_bytes) // 2 // block_align) * block_align
                    peak_offset = header.data_offset + mid_offset
                    raw_pcm = _read_mtp_partial_bytes(lib, dev, target.file_id, peak_offset, want_bytes)
                    if raw_pcm:
                        actual_frames = len(raw_pcm) // block_align
                        peak_result = {
                            "offset_seconds": round(mid_offset / (header.sample_rate * block_align), 3),
                            "sampled_seconds": round(actual_frames / header.sample_rate, 3),
                            "threshold_db": threshold_db,
                            "pairs": _analyze_raw_pcm_peak(
                                raw_pcm,
                                channels=header.channels,
                                bit_depth=header.bit_depth,
                                sample_format=header.sample_format,
                                threshold_db=threshold_db,
                            ),
                        }

        return {
            "file": target.to_dict(),
            "header": header.to_dict(),
            "cue_markers": cue_markers,
            "peak": peak_result,
        }
    finally:
        lib.LIBMTP_Release_Device(dev)


def select_tp7_file(
    files: Sequence[TP7DeviceFile],
    selector: str | None = None,
) -> TP7DeviceFile:
    """Select a TP-7 WAV file by ID, filename, substring, or 'latest' (default)."""
    if not files:
        raise TP7MtpError("No WAV files were found on the connected TP-7.")

    if not selector or selector.strip().lower() == "latest":
        return files[-1]

    query = selector.strip()
    # 1. Exact file_id match
    if query.isdigit():
        fid = int(query)
        for f in files:
            if f.file_id == fid:
                return f

    # 2. Exact filename or display_path match (case-insensitive)
    q_lower = query.lower()
    for f in files:
        if f.filename.lower() == q_lower or f.display_path.lower() == q_lower:
            return f

    # 3. Substring match
    matches = [
        f
        for f in files
        if q_lower in f.filename.lower() or q_lower in f.display_path.lower()
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        # Return most recent match
        return matches[-1]

    available = ", ".join(f"{f.filename} (id={f.file_id})" for f in files[-10:])
    raise TP7MtpError(
        f"No WAV file matching '{selector}' found on TP-7. Available: {available}"
    )


def _prepare_safe_dest_path(destination_dir: str | Path, target_file: TP7DeviceFile) -> Path:
    if target_file.file_id < 0:
        raise TP7MtpError(f"Invalid MTP file ID: {target_file.file_id}")

    raw_leaf = os.path.basename(target_file.filename.replace("\\", "/")).strip()
    safe_name = sanitize_path_component(raw_leaf, fallback="tp7_recording.wav")
    if not safe_name.lower().endswith(".wav"):
        safe_name = f"{safe_name}.wav"

    dest_folder = Path(destination_dir).expanduser().resolve()
    dest_folder.mkdir(parents=True, exist_ok=True)
    local_path = (dest_folder / safe_name).resolve()
    if local_path.parent != dest_folder:
        raise TP7MtpError(f"Unsafe target filename from MTP device: {target_file.filename!r}")
    return local_path


def download_tp7_wav(
    destination_dir: str | Path,
    selector: str | None = None,
    device_file: TP7DeviceFile | None = None,
) -> tuple[Path, TP7DeviceFile]:
    """Download a multitrack WAV file from the TP-7 over MTP into destination_dir."""
    lib = _load_libmtp()
    if lib is not None:
        dev = _open_libmtp_device(lib)
        try:
            target_file = device_file
            if target_file is None:
                all_files = _list_wav_files_via_lib(lib, dev)
                target_file = select_tp7_file(all_files, selector=selector)
            local_path = _prepare_safe_dest_path(destination_dir, target_file)
            rc = lib.LIBMTP_Get_File_To_File(
                dev,
                ctypes.c_uint32(target_file.file_id),
                os.fsencode(str(local_path)),
                None,
                None,
            )
            if rc != 0 or not local_path.is_file():
                raise TP7MtpError(
                    f"Failed to download '{target_file.display_path}' (ID {target_file.file_id}) from TP-7 via libmtp (rc={rc})."
                )
            return local_path, target_file
        finally:
            lib.LIBMTP_Release_Device(dev)

    mtp_getfile_bin = find_mtp_binary("mtp-getfile")
    if not mtp_getfile_bin:
        raise TP7MtpError(
            "MTP file transfer utility (`mtp-getfile`) is not installed.\n"
            "Install `libmtp` via Homebrew with:\n"
            "  brew install libmtp"
        )

    target_file = device_file
    if target_file is None:
        all_files = list_tp7_wav_files()
        target_file = select_tp7_file(all_files, selector=selector)

    local_path = _prepare_safe_dest_path(destination_dir, target_file)

    def _run_getfile() -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                [mtp_getfile_bin, str(target_file.file_id), str(local_path)],
                capture_output=True,
                text=True,
                timeout=600,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise TP7MtpError(
                f"Timed out while downloading '{target_file.display_path}' (ID {target_file.file_id}) from TP-7 via MTP."
            ) from exc

    proc = _run_getfile()
    if (proc.returncode != 0 or not local_path.is_file()):
        err_msg = (proc.stderr or proc.stdout or "Unknown MTP transfer error").strip()
        if ("Unable to open raw device" in err_msg or "libusb_claim_interface" in err_msg) and _release_macos_ptpcamerad():
            proc = _run_getfile()
            err_msg = (proc.stderr or proc.stdout or "Unknown MTP transfer error").strip()
        if proc.returncode != 0 or not local_path.is_file():
            raise TP7MtpError(
                f"Failed to download '{target_file.display_path}' (ID {target_file.file_id}) from TP-7: {err_msg}"
            )

    return local_path, target_file
