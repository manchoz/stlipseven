# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""Teenage Engineering TP-7 CoreMIDI SysEx greet and MTP mode-switching helpers (macOS)."""

from __future__ import annotations

import ctypes
import json
import os
import platform
import queue
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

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


def _find_tp7_midi_endpoints(cm: ctypes.CDLL, cf: ctypes.CDLL) -> tuple[int, int]:
    """Return ``(src_ep, dst_ep)`` for a live TP-7 CoreMIDI endpoint pair, or ``(0, 0)``."""
    k_cf_utf8 = 0x08000100
    cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
    cf.CFStringGetCString.restype = ctypes.c_bool
    cf.CFRelease.argtypes = [ctypes.c_void_p]
    cf.CFRelease.restype = None

    # Pump the thread's CFRunLoop briefly so pending CoreMIDI hotplug notifications are drained.
    try:
        if hasattr(cf, "CFRunLoopRunInMode"):
            k_default_mode = ctypes.c_void_p.in_dll(cf, "kCFRunLoopDefaultMode")
            if k_default_mode.value:
                cf.CFRunLoopRunInMode.argtypes = [ctypes.c_void_p, ctypes.c_double, ctypes.c_bool]
                cf.CFRunLoopRunInMode.restype = ctypes.c_int32
                cf.CFRunLoopRunInMode(k_default_mode, 0.01, False)
    except (AttributeError, ValueError, OSError, ctypes.ArgumentError):
        pass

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

    return src_ep, dst_ep


def _has_tp7_midi_endpoint_in_process() -> bool:
    """Return True if macOS CoreMIDI currently exposes both TP-7 source and destination endpoints."""
    if sys.platform != "darwin":
        return False
    try:
        cm = ctypes.CDLL("/System/Library/Frameworks/CoreMIDI.framework/CoreMIDI")
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    except OSError:
        return False
    src_ep, dst_ep = _find_tp7_midi_endpoints(cm, cf)
    return bool(src_ep and dst_ep)


def _run_te_midi_handshake_core_in_process(
    *,
    switch_to_mtp: bool,
    probe_timeout_seconds: float = 2.0,
) -> tuple[bool, dict[str, str] | None]:
    """Run CoreMIDI Identity + TE SysEx greet (and optional MTP mode switch, Steps 1-3)."""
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

    src_ep, dst_ep = _find_tp7_midi_endpoints(cm, cf)
    if switch_to_mtp and (not src_ep or not dst_ep):
        # Poll briefly if the TP-7 was just powered on and CoreMIDI endpoints are still registering.
        probe_deadline = time.monotonic() + min(max(0.0, float(probe_timeout_seconds)), 3.0)
        while (not src_ep or not dst_ep) and time.monotonic() < probe_deadline:
            time.sleep(0.25)
            src_ep, dst_ep = _find_tp7_midi_endpoints(cm, cf)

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
        # Retry every 0.4s in case early packets are dropped while the TP-7 MCU is booting.
        device_id: int | None = None
        id_deadline = time.monotonic() + (2.5 if switch_to_mtp else 1.2)
        next_send = 0.0
        while time.monotonic() < id_deadline:
            now = time.monotonic()
            if now >= next_send:
                if not _send_sysex(b"\xF0\x7E\x7F\x06\x01\xF7"):
                    return False, None
                next_send = now + 0.4
            msg = _recv_until(min(id_deadline, next_send))
            if msg is None:
                continue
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

    return True, greet_info


def _should_use_coremidi_subprocess() -> bool:
    """Return True when macOS CoreMIDI probes should run in a clean helper subprocess."""
    return (
        sys.platform == "darwin"
        and os.environ.get("_STLIPSEVEN_COREMIDI_SUBPROC") != "1"
        and getattr(ctypes.CDLL, "__module__", "") == "ctypes"
    )


def _run_coremidi_subprocess(body: str, *, timeout_seconds: float) -> dict[str, object] | None:
    """Execute a CoreMIDI probe snippet in a fresh subprocess and parse its JSON stdout."""
    pkg_root = str(Path(__file__).resolve().parent.parent)
    script = (
        "import json, sys\n"
        "root = sys.argv[1]\n"
        "if root not in sys.path:\n"
        "    sys.path.append(root)\n"
        "import stlipseven.midi as m\n"
        f"{body}\n"
    )
    try:
        proc = subprocess.run(
            [sys.executable, "-c", script, pkg_root],
            env={**os.environ, "_STLIPSEVEN_COREMIDI_SUBPROC": "1"},
            capture_output=True,
            text=True,
            check=False,
            timeout=max(1.0, float(timeout_seconds)),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        return None
    try:
        parsed = json.loads(lines[-1])
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _has_tp7_midi_endpoint_subprocess(timeout_seconds: float = 5.0) -> bool:
    """Query TP-7 CoreMIDI endpoint presence in an isolated macOS subprocess."""
    payload = _run_coremidi_subprocess(
        'print(json.dumps({"ok": m._has_tp7_midi_endpoint_in_process()}))',
        timeout_seconds=timeout_seconds,
    )
    return bool(payload.get("ok")) if payload is not None else False


def _run_te_midi_handshake_subprocess(
    *,
    switch_to_mtp: bool,
    probe_timeout_seconds: float = 3.0,
) -> tuple[bool, dict[str, str] | None]:
    """Run Steps 1-3 of the TP-7 CoreMIDI handshake in an isolated macOS subprocess."""
    probe_timeout = max(0.0, float(probe_timeout_seconds))
    exec_timeout = max(8.0, min(probe_timeout, 3.0) + 10.0) if switch_to_mtp else 5.0
    body = (
        f"ok, info = m._run_te_midi_handshake_core_in_process("
        f"switch_to_mtp={bool(switch_to_mtp)!r}, probe_timeout_seconds={probe_timeout!r})\n"
        'print(json.dumps({"ok": ok, "info": info}))'
    )
    payload = _run_coremidi_subprocess(body, timeout_seconds=exec_timeout)
    if payload is None:
        return False, None
    raw_info = payload.get("info")
    info = {str(k): str(v) for k, v in raw_info.items()} if isinstance(raw_info, dict) else None
    return bool(payload.get("ok")), info


def has_tp7_midi_endpoint() -> bool:
    """Return True if macOS CoreMIDI currently exposes both TP-7 source and destination endpoints."""
    if sys.platform != "darwin":
        return False
    if _should_use_coremidi_subprocess():
        return _has_tp7_midi_endpoint_subprocess()
    return _has_tp7_midi_endpoint_in_process()


def _run_te_midi_handshake(
    *,
    switch_to_mtp: bool,
    timeout_seconds: float = 12.0,
    is_mtp_ready: Callable[[], bool] | None = None,
) -> tuple[bool, dict[str, str] | None]:
    """Run CoreMIDI Identity + TE SysEx greet (and optional MTP mode switch)."""
    if sys.platform != "darwin":
        return False, None

    probe_timeout = min(max(0.0, float(timeout_seconds)), 3.0) if switch_to_mtp else 2.0
    if _should_use_coremidi_subprocess():
        ok, greet_info = _run_te_midi_handshake_subprocess(
            switch_to_mtp=switch_to_mtp,
            probe_timeout_seconds=probe_timeout,
        )
    else:
        ok, greet_info = _run_te_midi_handshake_core_in_process(
            switch_to_mtp=switch_to_mtp,
            probe_timeout_seconds=probe_timeout,
        )

    if not ok or not switch_to_mtp:
        return ok, greet_info

    if is_mtp_ready is None:
        return True, greet_info

    # 4. Wait for TP-7 to disconnect Audio/MIDI and re-enumerate as TP-7 MTP Device
    usb_deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < usb_deadline:
        if is_mtp_ready():
            return True, greet_info
        time.sleep(0.25)
    return False, greet_info


def query_tp7_midi_greet() -> dict[str, str] | None:
    """Query TP-7 metadata (firmware, OS, SKU, mode) via TE SysEx greet without switching mode."""
    _ok, info = _run_te_midi_handshake(switch_to_mtp=False)
    return info
