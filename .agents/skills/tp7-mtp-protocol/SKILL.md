---
name: tp7-mtp-protocol
description: Hardware and protocol invariants for Teenage Engineering TP-7 USB Audio/MIDI -> MTP switching via CoreMIDI SysEx and single-session uncached libmtp.dylib access in StlipSeven (stlipseven/mtp.py).
---

# TP-7 CoreMIDI SysEx & MTP Protocol Invariants (`stlipseven/mtp.py`)

Use this checklist before modifying `stlipseven/mtp.py` or `tp7` CLI subcommands.

## 1. USB Modes & Session Lifecycle
- **Default mode**: TP-7 enumerates as USB Audio/MIDI (`0x2367:0x8019` or `0x2367:0x0019` with product `"TP-7"`).
- **MTP mode**: Re-enumerates as `"TP-7 MTP Device"` (`0x2367:0x0019`).
- **Auto-exit on close**: TP-7 firmware returns to USB Audio/MIDI mode as soon as an MTP session closes (`LIBMTP_Release_Device`).
  - **Rule**: Never split `list` and `download`/`inspect` across separate MTP sessions or subprocesses. Always complete discovery + transfer/partial-read in **one open `libmtp` session**.

## 2. CoreMIDI SysEx Auto-Switch (`_run_te_midi_handshake`)
- **macOS dyld shared cache**: `CoreMIDI.framework` and `CoreFoundation.framework` do not exist as files on disk on modern macOS. Never gate `ctypes.CDLL(...)` on `os.path.exists(...)`; call `ctypes.CDLL` directly and catch `OSError`.
- **Handshake sequence** over `"TP-7"` CoreMIDI source/destination:
  1. Universal MIDI Identity Request: `F0 7E 7F 06 01 F7` → reads `device_id` (`0x19`).
  2. TE SysEx `greet` (`0x01`): `F0 00 20 76 <id> 40 60 01 01 F7` → returns `mode`, `product`, `sw_version`, `os_version`, `serial`, `sku`, `base_sku` (7-bit packed).
  3. TE SysEx `mode` (`0x04`): `F0 00 20 76 <id> 40 60 <req_lo> 04 <packed [0x01, 0x03]> F7` (fallback `[0x01, 0x02]` on `status == 0x03`).
  4. Poll `detect_te_usb_devices()` until `"mtp" in product_name.lower()` and `product_id != 0x8019`.

## 3. macOS `ptpcamerad` Lock
- macOS `ptpcamerad` claims exclusive USB access to `"TP-7 MTP Device"` and ignores `SIGTERM`.
- When opening MTP fails while an MTP-mode TP-7 is attached, warn on `stderr` and run `killall -9 ptpcamerad`, then retry once.

## 4. Uncached `libmtp.dylib` Traversal & Partial Reads
- **Do not rely on `LIBMTP_Get_First_Device()` + `LIBMTP_Get_Filelisting_With_Callback()`** as the primary path: on TP-7 it drops objects after the first file (`id=2`).
- **Required flow**:
  1. Open uncached via `LIBMTP_Detect_Raw_Devices` + `LIBMTP_Open_Raw_Device_Uncached`.
  2. Read storage stats from `dev->storage` (`LIBMTP_Get_Storage` is already populated on open; only call `LIBMTP_Get_Storage(dev, 0)` if `head.storage` is NULL).
  3. Recursively walk folders with `LIBMTP_Get_Children(dev, 0, parent_id, &arr)` + `LIBMTP_Get_Filemetadata(dev, oid)` — this populates `libmtp`'s internal `params->objects` entry for every file so both `LIBMTP_GetPartialObject` and `LIBMTP_Get_File_To_File` succeed.
  4. Free C allocations from `LIBMTP_Detect_Raw_Devices`, `LIBMTP_Get_Children`, and `LIBMTP_GetPartialObject` with `libc.free`.

## 5. Chunked Downloads & Safe Ctrl-C Cancellation (`download_tp7_wav`)
- **Prefer 1 MiB `LIBMTP_GetPartialObject` chunks (`_read_mtp_partial_bytes`)** over `LIBMTP_Get_File_To_File` when `size_bytes > 0`:
  - Each chunk is a completed MTP transaction, so `Ctrl-C` (`KeyboardInterrupt`) stops cleanly between chunks, deletes the partial file, and lets `LIBMTP_Release_Device(dev)` send `CloseSession` so TP-7 exits MTP mode cleanly without staying stuck blinking.
- **Never return non-zero from `LIBMTP_progressfunc_t`**:
  - Homebrew `libmtp.9.dylib` segfaults (`EXC_BAD_ACCESS` at `0x8` in `ptp_read_cancel_func` → `ptp_usb_event`) if the progress callback returns `1`.
- **In the `LIBMTP_Get_File_To_File` fallback** (only if `GetPartialObject` is unsupported):
  - Always return `0` from the `CFUNCTYPE` progress callback.
  - Run `LIBMTP_Get_File_To_File` on a `daemon=True` worker thread while the main thread polls `done.wait(0.1)` so `SIGINT` is never blocked in C.
  - Never call `LIBMTP_Reset_Device(dev)` followed by `LIBMTP_Release_Device(dev)` on the same `dev` handle, and never call `Release`/`Reset` from the main thread while the worker thread still owns `dev`.
