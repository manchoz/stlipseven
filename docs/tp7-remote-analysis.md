# TP-7 remote pre-download analysis (research ticket #43)

- **Ticket:** [manchoz/stlipseven#43](https://github.com/manchoz/stlipseven/issues/43) — "Research TP-7 analysis available before download"
- **Question (verbatim):** "What recording analysis can StlipSeven perform on a TP-7 file over USB/MTP before downloading the complete WAV, and what requires a local pull? Establish from TP-7/Teenage Engineering and libmtp/CoreMIDI documentation plus current code the limits of remote metadata and partial reads for duration, channel layout, peaks, tempo/beat phase, key, BWF time reference, and track names. Distinguish documented facts from hardware-dependent unknowns and state implications for a remote primary recording. The current UI inspection reads about one second for peak display; do not assume full analysis is possible."
- **Date:** 2027-01-01 (UTC). **Branch:** `research/tp7-remote-analysis`.

## Labeling convention

- **[Documented]** — fact verified against a primary source (official TE pages, libmtp project source, EBU/Microsoft/Apple/USB-IF specifications). Source cited next to the claim.
- **[Code]** — what the current StlipSeven code does. Cited as `file:line`.
- **[Unknown / hardware-dependent]** — cannot be confirmed from primary sources; only a physical TP-7 can settle it. Not guessed.

## 1. Primary sources

| Source | URL / location | Used for |
|---|---|---|
| Teenage Engineering TP-7 product page | https://teenage.engineering/products/tp-7 | Official spec list ("24-bit/96 kHz usb audio interface", "128 GB internal storage", …), cue/multitrack marketing text |
| Teenage Engineering TP-7 guide | https://teenage.engineering/guides/tp-7 | Section inventory (file transfer, external drive, multitrack recorder, technical specifications, MIDI reference); MIDI reference documents CC/note/pitch-bend messages only |
| libmtp project source (master) | https://github.com/libmtp/libmtp (`src/libmtp.h.in`, `src/libmtp.c`, `src/ptp.h`, `src/ptp.c`) | `LIBMTP_file_t`/`LIBMTP_track_t` fields, `LIBMTP_Get_Filemetadata`, `LIBMTP_GetPartialObject` constraints, PTP/MTP operation & property codes |
| USB-IF MTP v1.1 specification | https://www.usb.org/document-library/media-transfer-protocol-v11-spec-and-mtp-v11-adopters-agreement | Owning spec for MTP object properties (operation/property codes verified via libmtp source) |
| EBU Tech 3285 v2 (Broadcast Wave Format) | https://tech.ebu.ch/docs/tech/tech3285.pdf | `bext` chunk layout incl. TimeReference byte offsets and semantics |
| Microsoft Learn — WAVEFORMATEX / WAVEFORMATEXTENSIBLE | https://learn.microsoft.com/en-us/windows/win32/api/mmreg/ns-mmreg-waveformatex , https://learn.microsoft.com/en-us/windows/win32/api/mmreg/ns-mmreg-waveformatextensible | RIFF `fmt ` chunk fields (channels, sample rate, byte rate, block align, bit depth, channel mask, subformat) |
| Apple CoreMIDI documentation | https://developer.apple.com/documentation/coremidi (e.g. `MIDISend`, `MIDIInputPortCreate`, `MIDISendSysex`) | CoreMIDI is generic MIDI transport; no TE-specific protocol |

## 2. Transport constraints that bound all remote analysis

1. **Listing-time metadata is generic file metadata only.** `LIBMTP_file_t` carries exactly `item_id`, `parent_id`, `storage_id`, `filename`, `filesize`, `modificationdate`, `filetype` — no duration, sample rate, channel count, or any audio field **[Documented: libmtp `src/libmtp.h.in:694-703`]**. `LIBMTP_Get_Filemetadata` loads the PTP ObjectInfo (+MTP prop list) and maps it to those fields via `obj2file` **[Documented: libmtp `src/libmtp.c:4453-4468`, `obj2file` at `src/libmtp.c:4335+`]**. Current code builds `TP7DeviceFile(file_id, filename, size_bytes, parent_id, folder_path, modified_timestamp)` from exactly these fields **[Code: `stlipseven/mtp.py:668-728` (construction at `:714`), `stlipseven/models.py:284-305`]**.
2. **MTP *could* expose audio properties, but only if the device populates them.** The MTP property codes exist — `Duration` `0xDC89`, `SampleRate` `0xDE93`, `NumberOfChannels` `0xDE94`, `AudioWAVECodec` `0xDE99`, `AudioBitRate` `0xDE9A` **[Documented: libmtp `src/ptp.h:4093`, `src/ptp.h:4205-4212`; owning spec: USB-IF MTP v1.1]**. libmtp surfaces them only through the *tracklisting* API (`LIBMTP_track_t` has `duration`/`samplerate`/`nochannels`/… **[Documented: `src/libmtp.h.in:708-732`]**; read per object only when the device lists them via `GetObjectPropsSupported` **[Documented: `src/libmtp.c:4900-4960`]**). Current code never queries object properties, and whether the TP-7 populates any of them is **[Unknown / hardware-dependent]**.
3. **Partial reads exist but are constrained.** `LIBMTP_GetPartialObject` maps to PTP operation `GetPartialObject` (`0x101B`; `GetObject` is `0x1009`) **[Documented: libmtp `src/ptp.h:252`, `src/ptp.h:234`]** with semantics "start from offset, read at most maxbytes" **[Documented: libmtp `src/ptp.c:2489-2497`]**. Constraints verified in libmtp source:
   - The wrapper first calls `LIBMTP_Get_Filemetadata`, so the object must already be in libmtp's internal object list — hence the mandatory `LIBMTP_Get_Children` + `LIBMTP_Get_Filemetadata` traversal **[Documented: `src/libmtp.c:9246-9252`; Code: `stlipseven/mtp.py:668-728`]**.
   - The classic operation supports **32-bit offsets only**: `offset >> 32 != 0` fails unless the device supports the Android vendor extension `GetPartialObject64` **[Documented: `src/libmtp.c:9287-9297`]**. At the TP-7's byte rate (1,728,000 B/s in both repo-observed 24-bit modes — 48 kHz×12 ch×3 B and 96 kHz×6 ch×3 B **[Code: `stlipseven/audio.py:1538-1541`, `stlipseven/audio.py:622-624`]**), 4 GiB ≈ **41.4 minutes** of recording. Whether the TP-7 supports 64-bit partial reads is **[Unknown / hardware-dependent]**; the code falls back to `LIBMTP_Get_File_To_File` when `GetPartialObject` is unsupported **[Code: `stlipseven/mtp.py:1455`, fallback call at `:1520`; skill `tp7-mtp-protocol` §5]**.
   - Each partial read is one complete MTP transaction; the repo observes ~25–35 ms per 1 MiB transaction on TP-7 **[Code: comment at `stlipseven/mtp.py:1456`]** — repo-observed, not re-benchmarked here.
4. **One session only.** The TP-7 returns to USB Audio/MIDI mode when the MTP session closes, so discovery + metadata + partial reads must happen in a single open libmtp session **[Code/invariant: `stlipseven/mtp.py` session lifecycle, `.agents/skills/tp7-mtp-protocol/SKILL.md` §1; AGENTS.md §4]**.
5. **The CoreMIDI SysEx greet is device-level and mode-exclusive.** `query_tp7_midi_greet()` returns semicolon-delimited device fields (`mode`, `product`, `sw_version`, `os_version`, `serial`, `sku`, `base_sku`) — nothing per-recording **[Code: `stlipseven/midi.py:120-133`, `stlipseven/midi.py:392`, `stlipseven/midi.py:571-574`; displayed at `stlipseven/cli.py:1483-1492`]**. It requires the Audio/MIDI mode CoreMIDI endpoints, which do not exist while the device is in MTP mode, so greet and MTP listing cannot run simultaneously **[Code/invariant: `.agents/skills/tp7-mtp-protocol/SKILL.md` §1-2]**. Apple documents only the generic transport (`MIDISend`, `MIDIInputPortCreate`, `MIDISendSysex`) **[Documented: developer.apple.com/documentation/coremidi]**; TE's official MIDI reference documents CC/note/pitch-bend messages only, not this SysEx greet/mode-switch protocol **[Documented: teenage.engineering/guides/tp-7, "MIDI reference" section]** — the greet protocol itself is vendor-proprietary and officially undocumented **[Unknown / hardware-dependent beyond observed code behavior]**.

## 3. Analysis dimensions

### 3.1 Duration

- **Listing time:** nothing — `LIBMTP_file_t` has no duration field **[Documented: `src/libmtp.h.in:694-703`]**. (MTP `Duration` property exists but is not queried and TP-7 support is **[Unknown / hardware-dependent]**, see §2.2.)
- **Partial read:** duration is derivable from the WAV header alone — `data` chunk size ÷ byte rate — with **no audio data transfer**. `fmt ` provides `nAvgBytesPerSec`/`nBlockAlign` **[Documented: Microsoft WAVEFORMATEX]**. Current code computes `duration = eff_data_size / eff_byte_rate` from a header read, with a fallback to `total_file_size − data_offset` (MTP-reported size) when the data-size field is 0 or the file is > 4 GiB, and handles RF64/BW64 `ds64` 64-bit sizes **[Code: `stlipseven/mtp.py:842-944`, esp. `:872-873`, `:921-926`]**. Reads: 4096 B head at inspect **[Code: `stlipseven/mtp.py:1229`]**; 512 B per file at listing when headers are requested **[Code: `stlipseven/mtp.py:1105`; triggered by `--details` or duration/channels sort at `stlipseven/cli.py:1505-1506` and `stlipseven/ui/controller.py:1471`]**.
- **Caveats:** (a) the `data` chunk header must lie inside the read window, otherwise duration parses as 0 **[Code: `stlipseven/mtp.py:909-926`]** — actual TP-7 chunk order is **[Unknown / hardware-dependent]**; (b) for files > 4 GiB, `obj2file` uses the 32-bit ObjectInfo size unless the device supports the 64-bit `ObjectSize` property **[Documented: `src/libmtp.c:4389-4398`]** — TP-7 behavior **[Unknown / hardware-dependent]**, and a wrong size propagates into the fallback duration.
- **Requires full local pull?** No — header + MTP size suffice. Local analysis computes frames as `data_size // block_align` from the same header **[Code: `stlipseven/audio.py:1121`]**.
- **Verdict:** the one dimension fully available remotely at near-zero cost, subject to the chunk-layout and 64-bit-size unknowns above.

### 3.2 Channel layout

- **Listing time:** nothing **[Documented: `src/libmtp.h.in:694-703`]**. MTP `NumberOfChannels`/`SampleRate` properties exist but are not queried; TP-7 support **[Unknown / hardware-dependent]** (§2.2).
- **Partial read:** the `fmt ` chunk yields channel count, sample rate, bit depth, and PCM-vs-float (format tag 3, or extensible subformat GUID) **[Documented: Microsoft WAVEFORMATEX / WAVEFORMATEXTENSIBLE; Code: `stlipseven/mtp.py:874-890`]** — same head read as duration, near-zero cost. `WAVE_FORMAT_EXTENSIBLE` also carries `dwChannelMask` **[Documented: Microsoft WAVEFORMATEXTENSIBLE]**, but neither the remote parser nor the local parser extracts it (local reads it into an unused `_channel_mask`) **[Code: `stlipseven/mtp.py:884-890`; `stlipseven/audio.py:280-283`]**.
- **Channel→input/track mapping:** the repo assumes adjacent stereo pairs (Ch 1-2 … Ch 11-12) **[Code: `stlipseven/audio.py:616-642` (`_build_pair_definitions`); AGENTS.md §1]**. Which physical TP-7 input maps to which channel is not stated on the TE product page spec list **[Documented: teenage.engineering/products/tp-7]** and is otherwise **[Unknown / hardware-dependent]**.
- **Recording modes:** TE officially documents "24-bit/96 kHz usb audio interface" (the USB audio-interface mode) and "128 GB internal storage" **[Documented: teenage.engineering/products/tp-7]**. The repo observes recording modes of 48 kHz/24-bit → 12 channels (6 stereo pairs) and 96 kHz/24-bit → 6 channels (3 stereo pairs) **[Code/observed: `stlipseven/audio.py:1538-1541` docstring "Matches real TP-7 hardware modes"; `stlipseven/audio.py:622-624`; AGENTS.md §1]** — these recording-mode specifics are not stated on the fetched TE product page and should be treated as hardware-observed, not TE-documented.
- **Requires full local pull?** No for count/rate/depth; yes for verifying actual per-channel content.
- **Verdict:** format label (e.g. "12ch 48k/24b") is remotely available at near-zero cost; physical channel mapping is a convention, not a remote fact.

### 3.3 Peaks (and active/silent classification)

- **Listing time:** nothing (§2.1).
- **Partial read (current implementation):** a **spot sample only** — default `peak_seconds = 1.0` **[Code: `stlipseven/mtp.py:1198`; UI default `stlipseven/ui/controller.py:1567`]** read from the **middle** of the `data` chunk, capped at 2 MiB **[Code: `stlipseven/mtp.py:1252-1263`]**, reduced to per-pair peak/RMS dBFS for that window by `_analyze_raw_pcm_peak` **[Code: `stlipseven/mtp.py:974-1067`]**. Cost ≈ 1.65 MiB (1 s at 1,728,000 B/s) in a single `GetPartialObject` call. This is **not** a whole-file peak: a pair silent in the middle window but active elsewhere is misclassified, so remote `has_audio` is indicative only.
- **Partial read (in principle):** multiple spot windows at different offsets (e.g. 15/35/55/75 %) would be feasible via partial reads at linear cost; **not implemented**. Note the 32-bit offset limit (§2.3): for files > 8 GiB (≈ 83 min at TP-7 byte rate) even the mid-file offset exceeds 4 GiB.
- **Requires full local pull?** Yes for true peaks: `analyze_wav_file` streams the **entire** data chunk (mmap `ACCESS_COPY` or chunked reads) accumulating per-pair peak/RMS and digital-zero state over all frames **[Code: `stlipseven/audio.py:1096-1235`, loop at `:1153`]**.
- **Verdict:** remote peaks = one ~1 s mid-file spot sample (current code, matching the ticket's "about one second"); whole-file peaks, RMS, and active/silent classification require a full pull.

### 3.4 Tempo / beat phase

- **Listing time:** nothing; MTP has no tempo property (§2.1-2.2).
- **Partial read (metadata):** the proprietary `acid` chunk can carry tempo, root note, and meter; the remote parser extracts them **if the chunk lies inside the head read window** **[Code: `stlipseven/mtp.py:884-893` — tempo accepted in 10–500; note the local parser accepts 20–300 at `stlipseven/audio.py:313-326`, an inconsistency]**. `acid` is a Sonic Foundry/Sony proprietary chunk with no official specification in the primary source set — layout above is the code's assumption **[de-facto/proprietary]**, and whether the TP-7 writes `acid` chunks at all is **[Unknown / hardware-dependent]** (the repo's synthetic demo writer emits one, `stlipseven/audio.py:1640-1652`, which is not evidence of hardware behavior).
- **Partial read (detected):** onset-based tempo detection needs ≥ 4 s of audio and reads up to 25 s windows at 15 % (plus 35 % when > 60 s) of the file **[Code: `stlipseven/audio.py:643-757`, esp. `:669-673`]** ≈ up to 43 MB per window, ≤ ~86 MB total at TP-7 byte rate; beat-phase detection scans up to 60 s from the data start and needs a BPM **[Code: `stlipseven/audio.py:759-881`, esp. `:787`]** ≈ 104 MB. Feasible in principle over partial reads (tens of 1 MiB transactions) but **not implemented remotely** — current remote inspect reads only head + optional tail + the 1 s peak sample.
- **Requires full local pull?** Current path: yes — `analyze_wav_file` runs `detect_audio_tempo` / `detect_beat_offset` on the local file **[Code: `stlipseven/audio.py:1285-1320`]**.
- **Verdict:** metadata tempo only if TP-7 writes `acid` in the head (unknown); detected tempo/beat phase require tens of MB of partial reads (unimplemented) or a full pull.

### 3.5 Key

- **Listing time:** nothing (§2.1-2.2).
- **Partial read (metadata):** `acid` root note — same caveats as tempo (§3.4).
- **Partial read (detected):** Goertzel chroma over 3 windows × 15 s at 15/35/55 % of the file **[Code: `stlipseven/audio.py:910-1029`, defaults at `:918-919`]** ≈ 78 MB total, then Krumhansl major/minor profile matching **[Code: `stlipseven/audio.py:1031-1060`]** — feasible in principle via partial reads, **not implemented remotely**.
- **Requires full local pull?** Current path: yes — `detect_audio_key` runs on the local file inside `analyze_wav_file` **[Code: `stlipseven/audio.py:1324-1332`]**.
- **Verdict:** same as tempo — detected key needs tens of MB of partial reads (unimplemented) or a full pull; metadata root only if `acid` is present (unknown).

### 3.6 BWF time reference (`bext`)

- **Documented layout:** EBU Tech 3285 v2 defines the `bext` payload as `Description[256]` @0, `Originator[32]` @256, `OriginatorReference[32]` @288, `OriginationDate[10]` @320, `OriginationTime[8]` @330, **`TimeReferenceLow` (DWORD) @338, `TimeReferenceHigh` (DWORD) @342**, `Version` (WORD) @346, then UMID/loudness/reserved (v2 fixed part = 602 B) **[Documented: https://tech.ebu.ch/docs/tech/tech3285.pdf]**. TimeReference is the 64-bit "first sample count since midnight"; samples-per-second comes from the `fmt ` chunk sample rate **[Documented: EBU Tech 3285 v2, TimeReference section]**.
- **Listing time:** nothing (§2.1).
- **Partial read:** the time reference sits at fixed bytes 338–345 of the `bext` payload — inside any head read that reaches the `bext` chunk (within the 4096 B inspect read for any `bext` starting in the first ~3.5 KiB; within the 512 B list read only if `bext` follows `fmt ` almost immediately). **Current remote parser does not extract it**: `_parse_wav_header_bytes` reads `bext` description/originator/date/time but stops at payload+338, before TimeReference **[Code: `stlipseven/mtp.py:894-908`]** — a small parser extension would make it available at zero extra transfer cost when `bext` is in the head window. The local parser extracts it (`<II` at offset 338 → 64-bit) **[Code: `stlipseven/audio.py:163-182`, esp. `:172-173`; `stlipseven/models.py:123-131`]**.
- **Requires full local pull?** Robustly, yes: local `_read_wav_headers` walks the whole chunk chain (seeking past `data`) and parses `bext` wherever it sits, with a 16 MiB per-chunk metadata cap **[Code: `stlipseven/audio.py:224-371`]**; remote code inspects only the 4096 B head plus a ≤ 16 KiB tail (and the tail is currently searched only for `cue `) **[Code: `stlipseven/mtp.py:1236-1242`]**.
- **Unknowns:** whether the TP-7 writes `bext` at all, which BWF version, where the chunk sits (head vs tail), and what TimeReference value it records are all **[Unknown / hardware-dependent]**. Repo semantics note: a time reference of 0 means "unset" for session alignment, not a timestamp **[Code/convention: AGENTS.md §4]**.
- **Verdict:** physically remote-readable at ~zero cost **if** TP-7 writes `bext` in the head; not currently extracted; existence and value on TP-7 hardware are unknown.

### 3.7 Track names

- **Listing time:** filename only — `LIBMTP_file_t.filename` **[Documented: `src/libmtp.h.in:698`]** plus folder path from the parent traversal **[Code: `stlipseven/mtp.py:668-728`]**. The repo parses recording date/time out of TP-7 filenames (e.g. `2026-01-29_232837_solo.wav`) **[Code: `stlipseven/cli.py:83-95`]**.
- **Partial read:** cue **positions** are extracted remotely — from the 4096 B head, else from a ≤ 16 KiB tail read **[Code: `stlipseven/mtp.py:1236-1242`, parser at `stlipseven/mtp.py:946-972`]** — but **without labels**: `_parse_cue_positions_from_bytes` ignores `LIST`/`adtl` `labl` sub-chunks. The local parser attaches cue labels from `LIST`/`adtl` **[Code: `stlipseven/audio.py:209-224` (`_parse_adtl_list`), chunk reads at `:325-330`, attach at `:351-353`]**. So remote cue-based track names are not currently available; they would need a parser extension **and** the `LIST` chunk to fall inside the read window (layout **[Unknown / hardware-dependent]**). `bext` Description is file-level, not per-track **[Documented: EBU Tech 3285 v2]**.
- **Requires full local pull?** For labeled cue names, yes with current code. Filename-derived names (session.py's "Track N (Name)" convention from filename number prefixes, AGENTS.md §3) work remotely too, because the filename is listing metadata.
- **Verdict:** remote track names = filename-derived only, plus unlabeled cue positions when the `cue ` chunk is in the head/tail window; labeled names require a local pull (or parser + layout luck).

### 3.8 Cost summary (24-bit TP-7 modes, byte rate 1,728,000 B/s **[Code: `stlipseven/audio.py:1538-1541`]**)

| Remote operation | Bytes transferred | MTP transactions (1 MiB each) | Current code |
|---|---|---|---|
| Listing metadata (per file) | 0 (ObjectInfo only) | 0 | Yes — `stlipseven/mtp.py:668-728` |
| Header read at listing | 512 B | 1 | Yes, optional — `stlipseven/mtp.py:1105` |
| Header read at inspect | 4096 B | 1 | Yes — `stlipseven/mtp.py:1229` |
| Tail read for cue | ≤ 16 KiB | 1 | Yes, conditional — `stlipseven/mtp.py:1236-1242` |
| 1 s mid-file peak sample | ≈ 1.65 MiB (cap 2 MiB) | 1 call | Yes — `stlipseven/mtp.py:1252-1263` |
| Detected tempo (≤ 2 × 25 s windows) | ≤ ~86 MB | ~86 | No |
| Beat phase (≤ 60 s from start) | ≤ ~104 MB | ~104 | No |
| Detected key (3 × 15 s windows) | ≤ ~78 MB | ~78 | No |
| Whole-file peaks/RMS | = full file (1 h ≈ 6.2 GB) | ~6,000 | No (local only) |

Per-transaction cost ~25–35 ms per 1 MiB on TP-7 is repo-observed **[Code: `stlipseven/mtp.py:1456` comment]**, not re-benchmarked for this ticket.

## 4. Implications for a remote Primary recording

What the right pane can show for a TP-7 row **without a pull**:

1. **Identity (per ticket #42):** filename + size from listing, corroborated by `folder_path` and `modified_timestamp`; `file_id` is session-scoped and never identity **[Code: `stlipseven/mtp.py:668-728`; `stlipseven/models.py:284-305`]**. Recording date/time parsed from the filename **[Code: `stlipseven/cli.py:83-95`]**.
2. **Format label** — channels / sample rate / bit depth / PCM-vs-float from the header read (e.g. "12ch 48k/24b") **[Code: `stlipseven/mtp.py:154-200`, `:1229`]** — near-zero cost, subject to chunk-layout unknowns (§3.1-3.2).
3. **Duration** — from header data size ÷ byte rate, with MTP-filesize fallback **[Code: `stlipseven/mtp.py:921-926`]** — near-zero cost (§3.1).
4. **Device context** — storage total/free **[Code: `stlipseven/mtp.py:774-808`]**; greet device info (firmware/OS/mode/SKU) only when the device is in Audio/MIDI mode, i.e. not simultaneously with an MTP session **[Code: `stlipseven/midi.py:571-574`; `stlipseven/cli.py:1483-1492`; §2.5]**.
5. **A spot peak sample** — ~1 s from the middle of the file, per-pair peak/RMS, which must be labeled as a spot sample, not whole-file activity **[Code: `stlipseven/mtp.py:1198`, `:1252-1280`; §3.3]**.
6. **Cue positions (unlabeled)** when the `cue ` chunk falls in the head/tail read window **[Code: `stlipseven/mtp.py:1236-1242`; §3.7]**.

What it **cannot** show without a pull (with current code): whole-file peaks/RMS and active/silent classification, detected tempo and beat phase, detected key, BWF time reference (bytes exist in `bext` but are not parsed remotely), cue labels / track names beyond the filename, and any per-channel content verification (§3.3-3.7).

**Refinement of ticket #41's action matrix:** remote TP-7 "Inspect" is header-level **plus** an optional ~1 s mid-file spot-peak sample and unlabeled cue positions — i.e. "header-level + spot sample", labeled "full analysis requires Pull". **Feed to ticket #42:** duration and channel count *are* obtainable at listing time via the optional 512 B per-file header reads (`include_headers`) **[Code: `stlipseven/mtp.py:1105`; `stlipseven/cli.py:1505-1506`; `stlipseven/ui/controller.py:1471`]**, so remote header-level fields (duration, channels, format) can be treated as listing-time fields **when the header-map entry exists**, falling back to annotated-cross-source-only (filename + size + folder/mtime) when it does not; all other remote fields (spot peak, cue positions) come only from an explicit inspect, not from listing. **Feed to ticket #45:** the inspect/pull/primary-context workflow should treat Pull as the gate for every analytical dimension (whole-file peaks, tempo, beat phase, key, time reference, labeled names), and may treat duration/format as remote-available with the caveats in §3.1-3.2; extending remote inspect to also parse `bext` TimeReference (bytes 338-345 of the `bext` payload, EBU Tech 3285 v2) and `LIST`/`adtl` cue labels would be zero-extra-transfer parser changes, gated on the hardware unknowns flagged above.
