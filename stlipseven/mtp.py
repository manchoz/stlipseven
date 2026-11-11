# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""Teenage Engineering TP-7 USB & MTP (Media Transfer Protocol) integration."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Sequence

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
    """Return True if libmtp CLI utilities (mtp-files and mtp-getfile) are installed."""
    return bool(find_mtp_binary("mtp-files") and find_mtp_binary("mtp-getfile"))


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

        m_size = re.match(r"^File size\s*:\s*(\d+)", line, re.IGNORECASE)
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


def list_tp7_wav_files() -> list[TP7DeviceFile]:
    """List all .wav recordings on a connected TP-7 device over MTP."""
    mtp_files_bin = find_mtp_binary("mtp-files")
    if not mtp_files_bin:
        raise TP7MtpError(
            "MTP command-line tools (`libmtp`) are not installed.\n"
            "Install them via Homebrew with:\n"
            "  brew install libmtp"
        )

    folders: dict[int, str] = {}
    mtp_folders_bin = find_mtp_binary("mtp-folders")
    if mtp_folders_bin:
        try:
            f_proc = subprocess.run(
                [mtp_folders_bin],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if f_proc.returncode == 0 and f_proc.stdout:
                folders = parse_mtp_folders_output(f_proc.stdout)
        except Exception:
            pass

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

    combined_out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    if "No Devices" in combined_out or "Unable to open raw device" in combined_out:
        te_devs = detect_te_usb_devices()
        if te_devs:
            raise TP7MtpError(
                f"Detected {te_devs[0].product_name} on USB, but could not open MTP session.\n"
                "Make sure the TP-7 is turned on, unlocked, and that Teenage Engineering Field Kit "
                "or Android File Transfer is closed (only one app can claim MTP over USB at a time)."
            )
        raise TP7MtpError(
            "No TP-7 MTP device found. Connect your TP-7 via USB-C and make sure it is powered on."
        )

    wav_files = parse_mtp_files_output(proc.stdout or "", folders=folders, wav_only=True)
    # Sort so recordings/ folder comes first and newest/highest file_id comes last
    wav_files.sort(
        key=lambda f: (
            1 if "recording" in f.folder_path.lower() else 0,
            f.modified_timestamp,
            f.filename,
            f.file_id,
        )
    )
    return wav_files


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


def download_tp7_wav(
    destination_dir: str | Path,
    selector: str | None = None,
    device_file: TP7DeviceFile | None = None,
) -> tuple[Path, TP7DeviceFile]:
    """Download a multitrack WAV file from the TP-7 over MTP into destination_dir."""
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

    proc = subprocess.run(
        [mtp_getfile_bin, str(target_file.file_id), str(local_path)],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    if proc.returncode != 0 or not local_path.is_file():
        err_msg = (proc.stderr or proc.stdout or "Unknown MTP transfer error").strip()
        raise TP7MtpError(
            f"Failed to download '{target_file.display_path}' (ID {target_file.file_id}) from TP-7: {err_msg}"
        )

    return local_path, target_file
