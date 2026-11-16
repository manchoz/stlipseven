# Upstream `libmtp` Bug Report: `SIGSEGV` in `ptp_usb_event` on Transfer Cancel

**Target:** `https://github.com/libmtp/libmtp/issues/new`  
**Title:** `SIGSEGV in ptp_usb_event (0x8) when LIBMTP_progressfunc_t returns non-zero to cancel LIBMTP_Get_File_To_File`

---

### Environment
- **libmtp version:** 1.1.23 (Homebrew `libmtp.9.dylib`)
- **OS / Arch:** macOS (Apple Silicon / arm64)
- **Device:** Teenage Engineering TP-7 (`VID=0x2367`, `PID=0x0019`)

### Description
Returning non-zero (`1`) from a `LIBMTP_progressfunc_t` callback during `LIBMTP_Get_File_To_File` causes a segmentation fault (`KERN_INVALID_ADDRESS at 0x0000000000000008`) inside `ptp_usb_event` called from `ptp_read_cancel_func`.

### Minimal Reproducer
```c
#include <libmtp.h>
#include <stdint.h>
#include <stdio.h>

static int cancel_after_start(uint64_t const sent, uint64_t const total, void const * const data) {
    (void)total;
    (void)data;
    return sent > 0 ? 1 : 0; /* Request cancel */
}

int main(void) {
    LIBMTP_Init();

    LIBMTP_raw_device_t *raw = NULL;
    int num = 0;
    if (LIBMTP_Detect_Raw_Devices(&raw, &num) != LIBMTP_ERROR_NONE || num == 0) {
        fprintf(stderr, "No raw MTP devices found\n");
        return 1;
    }

    LIBMTP_mtpdevice_t *dev = LIBMTP_Open_Raw_Device_Uncached(&raw[0]);
    if (!dev) {
        fprintf(stderr, "Failed to open raw device\n");
        return 1;
    }

    /* Replace 33 with a valid large file object ID on the device */
    uint32_t object_id = 33;
    int rc = LIBMTP_Get_File_To_File(dev, object_id, "/tmp/test_cancel.bin", cancel_after_start, NULL);
    fprintf(stderr, "LIBMTP_Get_File_To_File rc=%d\n", rc);

    LIBMTP_Release_Device(dev);
    return 0;
}
```

Compile & run (with `LIBMTP_DEBUG=0x05` if logs are needed):
```bash
cc repro.c $(pkg-config --cflags --libs libmtp) -o repro && ./repro
```

### Crash Backtrace
```
Exception Type:    EXC_BAD_ACCESS (SIGSEGV)
Exception Subtype: KERN_INVALID_ADDRESS at 0x0000000000000008

0   libmtp.9.dylib   ptp_usb_event + 52
1   libmtp.9.dylib   ptp_read_cancel_func + 160
2   libmtp.9.dylib   ptp_usb_getdata + 948
3   libmtp.9.dylib   ptp_transaction_new + 184
4   libmtp.9.dylib   ptp_getobject_tofd + 108
5   libmtp.9.dylib   LIBMTP_Get_File_To_File_Descriptor + 116
6   libmtp.9.dylib   LIBMTP_Get_File_To_File + 104
```
