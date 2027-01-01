# StlipSeven — Developer & Agent Context (`AGENTS.md`)

**StlipSeven** is a Python CLI, library, and optional PyQt6 Field desktop UI for managing **field-recorder multitrack archives** (12-channel 48 kHz = 6 stereo pairs, or 6-channel 96 kHz = 3 stereo pairs): track analysis, lossless format repacking (`.mka`, `.tp7/`, `.wv`, `.wav`), and active stereo stem extraction + `stems.json` sidecar for `roughcut`. Ableton Live (`.als`) and Apple Logic Pro (`.logicx`, `.fcpxml`, `.tl`) export remain isolated as legacy (`legacy daw` / deprecated `convert`).

## 1. Operational & Token-Efficiency Rules

### Scope & File Reading Discipline
- **Search before reading:** Always locate symbols/patterns first via `rg -n` or `ast-grep -l python -p '<pattern>'` (never `sg`) before opening files.
- **Targeted & line-range reads:** Read ONLY files explicitly referenced in the prompt, traceback, or relevant Codebase Map entry. For files > 250 lines, read targeted line ranges around symbols instead of dumping the entire file.
- **Plan before editing:** For multi-file changes, output a 3-bullet action plan first. Never reformat or rewrite untouched functions outside the target diff.

### Lazy-Loaded Context & Skills (Progressive Disclosure)
Do NOT preload `ARCHITECTURE.md`, `CONTRIBUTING.md`, `docs/*`, or `.agents/skills/*/SKILL.md` at session start. Load a file ONLY when the task touches its trigger:

| File / Skill Path | Load Trigger (Read ONLY when...) |
|---|---|
| `ARCHITECTURE.md` | Adding modules, changing cross-module boundaries, or inspecting internal UI layout/widget specs. |
| `.agents/skills/logicx-binary-editing/SKILL.md` | Editing `stlipseven/logic.py` or binary `ProjectData` chunks. |
| `.agents/skills/tp7-mtp-protocol/SKILL.md` | Editing `stlipseven/mtp.py`, `stlipseven/midi.py`, or CoreMIDI/libmtp sessions. |
| `.agents/skills/mka-backup-format/SKILL.md` (and `docs/mka-format-spec.md`) | Editing `.mka` muxing/EBML scanning/restore in `stlipseven/backup.py` or `stlipseven/session_archive.py`. |
| `.agents/skills/macos-native-packaging/SKILL.md` | Editing `packaging/*`, `stlipseven/launcher.py`, `stlipseven/runtime.py`, `Casks/stlipseven.rb`, or `.github/workflows/release.yml`. |

- **Section-level reads:** When a doc exceeds 150 lines, run `rg -n "^## "` first and read only the matching section.

### Silent Lint, Test & Log Discipline
Always suppress verbose logs when iterating; run full verification only before finishing:
- **Targeted Test:** `uv run --no-sync python3 -m unittest tests.test_stlipseven.TestStlipSeven.<test_name>`
- **Final Lint & Full Suite** (requires `uv sync --extra ui` so headless `QT_QPA_PLATFORM=offscreen` `PyQt6` tests run):
  ```bash
  STLIPSEVEN_REQUIRE_UI_TESTS=1 sh scripts/check.sh all
  ```
- **Log truncation:** Pipe verbose outputs through `| tail -n 30` so long tracebacks do not flood the context window.

### Loop & Retry Circuit Breaker
- **Max 2 auto-fix retries:** If lint or tests fail after applying a fix, attempt at most **2** corrective iterations.
- **Stop & report:** If the error persists after the 2nd attempt, STOP immediately, output the exact error (max 15 lines), and ask for guidance.

### Communication Style
- Be terse. Skip filler and recaps; report completion with modified files, verification command, and pass/fail status.

### Post-Implementation `/learn` & Documentation Hygiene
When executing `/learn` or updating docs at task completion, obey strict token-budget routing:
- **Keep `AGENTS.md` under 180 lines (budget cap):** Only add cross-cutting invariants or recurring failure traps. Compress or merge with existing bullets instead of appending indefinitely.
- **Route deep details out of `AGENTS.md`:**
  - Byte layouts, protocol specs, or platform quirks -> `.agents/skills/<domain>/SKILL.md` or `docs/*.md` (add at most a 1-line trigger row in `AGENTS.md` if a new doc/skill is created).
  - User-facing CLI flags, workflows, and prerequisites -> `README.md` (never internal widget names, pixel sizes, or test workarounds).
  - Module topology and internal UI/architecture details -> `ARCHITECTURE.md`.
- **Delta-only updates:** Inspect `git diff --stat` first and update only the sections affected by the current implementation. Never rewrite unrelated docs.

---

## 2. Hard Constraints

1. **Zero external core dependencies:** `pyproject.toml` `dependencies = []`. Use only Python stdlib (>= 3.10) plus optional macOS frameworks via `ctypes` (`Accelerate.framework`, `libSystem.dylib` `clonefile`, `CoreMIDI`/`CoreFoundation`) and `libmtp.dylib` (with `mtp-files`/`mtp-getfile` CLI fallback). UI deps live strictly under `[project.optional-dependencies] ui = ["PyQt6>=6.6"]` with bundled OFL fonts in `[tool.setuptools.package-data]`; build-time packaging deps live under `[dependency-groups] packaging = ["pyinstaller>=6.10"]`.
2. **Never commit audio or DAW artifacts:** Keep `.wav`, `.als`, `.logicx/`, `* Project/`, and `* Logic Project/` untracked (enforced by `.gitignore`).

---

## 3. Codebase Map

- `stlipseven/models.py` — Dataclasses (`WavAnalysis`, `StereoPairInfo`, `ExtractResult`, `LibraryItem`, `ProjectConfig`, `ProjectResult`, `CueMarker`, `BwfMetadata`, `TP7UsbDevice`, `TP7DeviceFile`), key tables, `parse_key_signature`, and the shared `CancellationToken` protocol / `cancellation_requested` predicate.
- `stlipseven/config.py` — Persistent JSON config (`StlipSevenConfig`, `load_config`, `save_config`, `reset_config`, `STLIPSEVEN_CONFIG` / `STLIPSEVEN_NO_CONFIG`) defaulting to `Path.home()`.
- `stlipseven/audio.py` — Streaming/`mmap` WAV parser (PCM/IEEE float/Extensible/RF64/BW64, `bext`, `cue `, `acid`), vDSP SIMD stats, onset tempo & beat-phase offset detection, Goertzel/Krumhansl key detection, stem extraction, `generate_demo_tp7_wav`.
- `stlipseven/core.py` — High-level orchestration (`analyze_tp7_wav`, `extract_active_stereo_pairs`, `extract_stems_with_sidecar`, `scan_library_folder`, lazy-DAW `create_projects_from_wav`, `create_projects_from_tp7`). Primary import path must NOT import `ableton.py` or `logic.py`.
- `stlipseven/backup.py` — Lossless `.mka` (Matroska + EBML manifest), `.tp7/` (FLAC/WAV.XZ + `manifest.json`), and `.wv` (WavPack `-h -x1`) archiving, `repack_backup`, `collect_repack_sources`, direct inspection/extraction, bit-exact restore, and `publish_no_clobber` (shared atomic no-clobber publish used by session create/restore/stems, CLI plan output, and legacy backup/restore publishes unless `--force`, issue #24). `find_audio_binary` honors `STLIPSEVEN_TOOL_PATH` (os.pathsep-separated dirs) as an exclusive controlled tool search path (packaging, CI, and CLI-boundary test injection). `repack_backup` refuses session archives (no v1 session repack target, writes nothing) and `collect_repack_sources` prunes them from directory scans (issue #10).
- `stlipseven/ableton.py` — Legacy Ableton Live `.als` (gzipped XML) generator (`generate_ableton_project`), cloning `DefaultLiveSet.als` when installed or `_build_fallback_liveset_root`.
- `stlipseven/logic.py` — Legacy Logic Pro `.logicx` bundle (`generate_logic_project`), `ProjectData` binary patcher (`_patch_logic_project_data`), `.fcpxml`, and OpenTL (`generate_logic_opentl`) generator.
- `stlipseven/midi.py` — macOS CoreMIDI SysEx handshake (`_run_te_midi_handshake`, `query_tp7_midi_greet`, TE 7-bit packing) used to query TP-7 metadata & switch Audio/MIDI → MTP mode.
- `stlipseven/mtp.py` — TP-7 USB detection & single-session uncached `libmtp.dylib` integration (`detect_te_usb_devices`, `switch_tp7_to_mtp_via_midi`, `list_tp7_wav_files`, `inspect_tp7_wav_remote`, `download_tp7_wav`, `backup_tp7_recordings`, `select_tp7_files`, with `mtp-files`/`mtp-getfile` CLI fallback).
- `stlipseven/session.py` — session-project discovery (X8 prefix layouts, or — in X8-free folders — one folder-level project named after the folder ingesting every WAV: a leading `<number>_` token claims that track number (any positive integer, no cap; signed/empty claims fail closed), numberless files append after the highest claimed number in sorted filename order; detected per folder, any X8 match keeps X8 mode; one number per file, mono/stereo from the file header, named `Track N (Name)`), topology/format/alignment validation, reviewable JSON session plan (issue #2; plan schema v3 carries a per-project `convention` field), and edited-plan revalidation with common-start/originator overrides (issue #6); writes nothing. Revalidation never trusts display-only plan fields (`valid`/`errors`/`validation`) and re-derives gates from fresh source reads — including the per-folder discovery convention, which plan edits cannot flip; recorder-state exclusions and output-dir/root-folder confinement survive edits; `convention` is required and verified against each source's real parent folder.
- `stlipseven/session_archive.py` — Approved-plan `.mka` session archive creation (two-pass mkvmerge, versioned `session.json` attachment — schema v2 records the reviewed common-start override (issue #6); schema v3 stores creation-time cached analysis: per-track `role` + threshold-independent peak/RMS/digital-zero, and session BPM/key labeled with their threshold/tempo-track settings (issue #8) — TrackUID-mapped read-back verification, raw bext/cue/LIST/acid base64 + parsed fields, 256 KiB/track metadata limit), batch preflight `preflight_session_projects` (issue #7: tools, output collisions/uniqueness, source freshness — any failure blocks all writes), read-only session `inspect` dispatch (issue #3; derives per-track active states under the current threshold from cached v3 measurements, never re-analyzing or rewriting), session restore as separate per-track WAVs (issue #4), and session stem extraction with an explicitly versioned, session-aware `stems.json` sidecar (issue #5). Schema version bumps are deliberate: readers accept exactly the integer versions v1..current and reject anything else (including bool/float lookalikes) with actionable errors; session archives never carry the legacy `manifest.json` (its presence invalidates the archive); logical identity is the persistent `track_id` bound to a container TrackUID — never names, order, or positions — and an unresolved UID mapping fails closed (issue #10).
- `stlipseven/cli.py` — `argparse` CLI (`extract`, `inspect`, `backup`, `restore`, `repack`, `tp7`, `session`, `demo-wav`, `config`, `install-app`, `completions`, `help`, `examples`, `ui`, `legacy daw`, deprecated `convert`; bare path defaults to `inspect`).
- `stlipseven/completions.py` — Zero-dependency `bash`, `zsh`, and `fish` completion generators introspecting `build_parser()`.
- `stlipseven/macos_app.py` — Local dev macOS `StlipSeven.app` bundle builder & installer (Mach-O `dlopen` + `Py_BytesMain` launcher, shared `build_info_plist_dict()` with `.tp7` UTI, `install_cli_symlink()`, `.icns`, ad-hoc `codesign`).
- `stlipseven/runtime.py` — OS-agnostic frozen bundle discovery (`find_bundled_binary`, `find_bundled_library`, `cli_executable_path`), macOS IOKit `prevent_idle_sleep()`, and `notify_desktop()`.
- `stlipseven/launcher.py` — Unified PyInstaller entry point (`should_dispatch_cli`, `_strip_psn_args`, `STLIPSEVEN_CLI_MODE=1` pop, `_STLIPSEVEN_COREMIDI_SUBPROC=1` `-c` dispatch, absolute imports only).
- `stlipseven/updates.py` — Stdlib-only GitHub Releases update checker (`check_for_updates`, `parse_release_payload`).
- `packaging/` — PyInstaller spec (`stlipseven.spec`), Hardened Runtime entitlements, and macOS build/relocate/sign/DMG pipeline (`build_macos.py`); paired with `Casks/stlipseven.rb` and `.github/workflows/release.yml`.
- `scripts/check.sh` — Shared tracked/cached artifact guard, Ruff lint, and unittest entry point used by CI, pre-commit, and developer docs.
- `stlipseven/ui/` — Optional PyQt6 Field desktop UI (`__init__.py`, `__main__.py`, `contract.py`, `controller.py`, `theme.py`, `icons.py`, `widgets.py`, `app.py`, `fonts/`, `assets/`).
- `tests/test_stlipseven.py` — Unit, CLI, binary invariant, and headless `PyQt6` test suite.
- `README.md` — User-facing quick start and system tool prerequisites (`libmtp`, `mkvtoolnix`, `wavpack`); keep internal UI pixel dimensions and widget class names strictly in `ARCHITECTURE.md`.

---

## 4. Key Engineering Invariants

### Audio & Multitrack Conventions
- Active track channels remain sample-aligned when stems are extracted or grid-aligned.
- **Session-plan timing (issues #2/#6):** BWF time reference 0 means "unset", not a timestamp — it fails alignment like a missing reference and is excusable only through the reviewed `common_start_override`; present references must agree with each other (conflicts are never excused), and a mix of unset+present is approvable under the override. The edited plan's `output_dir` must equal the invocation's `-o` value (directory changes only via `-o`; per-project `output_path` edits are the "output choices").
- **Session batch creation (issue #7):** after approval (and `--plan-out`), `preflight_session_projects` validates every selected project before the first archive write — required tools, batch-unique non-colliding output paths, and source freshness (payload SHA-256 + format fields vs the reviewed plan); any preflight failure writes no archives at all. Each archive then commits atomically and independently (staging + read-back verify + no-clobber publish): a later failure or a mid-write fingerprint change aborts only the affected archive, keeps earlier completed archives, and is reported as a partial failure naming the affected project — never a global rollback claim. Batch tests inject failures only via `STLIPSEVEN_TOOL_PATH`/fake executables and `cli_main([...])` (real file/stdio effects at the CLI boundary), never dependency mocks; pre-existing single-project seams (e.g. the PR #18 `os.link`/`os.replace` patching) are unchanged.
- `--profile opxy` maps Pair 1 (`Ch 1-2`) to `OP-XY Submix (Drums/Bass/Keys)`.
- Tempo and beat-phase detection default to Track 1 (`stereo_pairs[0]`) when active, or `--tempo-track N` (`1..6`; `session create` accepts any positive integer). Key detection uses Goertzel chroma across all active channels.
- `--align-grid` applies `beat_offset_seconds` non-destructively to all active clips (via XML markers in `.als` and `AuRg` start frames in `.logicx`), without trimming extracted `.wav` files on disk.

### Ableton Live (`.als`) Invariants (`stlipseven/ableton.py`)
- **Unique List & Pointee IDs:** Every sibling XML child element with `Id` must be unique within its parent; remap all `AutomationTarget` / `ModulationTarget` / `Pointee` IDs across cloned `<AudioTrack>` elements (`_remap_track_pointee_ids`) below `NextPointeeId` to prevent Live's `(Non-unique list ids)` error.
- **Tempo Updates:** Update `<Tempo/Manual>`, `<FloatEvent>` values inside `<MainTrack>` / `<MasterTrack>` Tempo `<AutomationEnvelope>` (matched via `AutomationTarget[@Id]` -> `EnvelopeTarget/PointeeId`), and `<Scenes/Scene/Tempo>`.
- **Key & Colors:** Set `<ScaleInformation>` (`Root` `0..11`, `Name` `0=major`/`1=minor`) and `<InKey Value="true" />` globally and per `<AudioClip>`. Apply distinct randomized palette indices (`0..69`) symmetrically to `<AudioTrack>/<Color>` and `<AudioClip>/<Color>`.
- **Fallback Template Parity:** `_build_fallback_liveset_root()` (used when Ableton Live is not installed) must include all global `<LiveSet>` nodes (including `<ScaleInformation>`) updated by `generate_ableton_project()`.

### Logic Pro (`.logicx`) Binary `ProjectData` Invariants (`stlipseven/logic.py`)
- 24-byte header: bytes `16..24` (`<Q`) must equal `len(body)` (`len(data) - 24`).
- Chunk tags are reversed (`gnoS`->`Song`, `OCuA`->`AuCO`, `UCuA`->`AuCU`, `ivnE`->`Envi`, `qeSM`->`MSeq`, `karT`->`Trak`, `qSvE`->`EvSq`, `lFuA`->`AuFl`, `gRuA`->`AuRg`).
- Preserve trailing 16-byte instance UUID in `Envi` (`payload[-16:]`) and UUID trailer (`[-48:]`) in `AuCO` (`AuCO[-48:-32]` binds to `Envi[-16:]`; `AuCO[-32:-16]` routes to `Output 1-2`).
- Keep `AuCO` length equal to `201 + 4 * flag_words` (`+26`), sync flag words (`+132 + 4 * k`) with surviving `AuCU` keys, set `No Input` (`0xFFFF` at `+94`), stereo width `(215, 0, 2)` at `+78/+86/+123`, and unity fader (`90 << 24` at `+116..119`).
- Set `AuRg` UUID at `tail[86:102]`, `-1` sentinel at `tail[102:106]`, start frame at `head[6]` (`<Q`), frame length at `head[22]` (`<Q`), and zero `0x24` `CEvLaunchAudio` flags (`ev[12:16] = 0`, `ev[56:60] = 0`).
- **No-DAW CI Test Guard:** `Alternatives/000/ProjectData` is only generated when Logic Pro is installed; tests inspecting `ProjectData` must guard on `pdata_path.is_file()`.

### TP-7 CoreMIDI SysEx & MTP Invariants (`stlipseven/mtp.py`)
- TP-7 exits MTP mode when an MTP session closes; perform discovery + metadata + chunked download in **one open `libmtp` session**.
- Load macOS `CoreMIDI`/`CoreFoundation` directly via `ctypes.CDLL` without `os.path.exists` checks (dyld shared cache).
- Open `libmtp` uncached (`LIBMTP_Open_Raw_Device_Uncached`) and enumerate via `LIBMTP_Get_Children` + `LIBMTP_Get_Filemetadata`.
- Use 1 MiB `LIBMTP_GetPartialObject` reads and **never** return non-zero from `LIBMTP_progressfunc_t` (see `docs/libmtp-cancel-segfault-issue.md`). The session opener is the sole `Release`/`Reset` owner; fallback workers never release the device. Cooperative STOP waits for the fallback transaction and worker exit before staging cleanup and one release. A hard Ctrl-C with a live worker sets `_ACTIVE_CANCELLED_WORKER`, so the main thread neither releases the device nor unlinks its staging file; the worker defers cleanup, which the CLI’s immediate `os._exit(130)` may preempt. Staging preserves destination mode/umask and never truncates a completed destination. Protocol details live in `.agents/skills/tp7-mtp-protocol/SKILL.md`.

### Persistent Configuration (`stlipseven/config.py`)
- **Home-directory default (never CWD `"."` or `source.parent`):** `extract`, `backup`, `tp7 pull`, `tp7 backup`, legacy `convert`/`legacy daw`, `UIStateSnapshot`, `UIController`, and UI dialogs default to `Path.home()` so Finder-launched `StlipSeven.app` (`cwd == "/"`) targets a writable folder. CLI `restore` retains its next-to-archive default.
- **Precedence & atomic writes:** `Built-in Defaults < config.json < Explicit CLI Flags` (`--no-config` or `STLIPSEVEN_NO_CONFIG=1` bypasses `config.json`; `STLIPSEVEN_CONFIG` overrides path and is isolated in `TestStlipSeven.setUp`). Save via `NamedTemporaryFile` + `os.replace()`.
- **Persisted vs. transient:** Persist user preferences (`library_dir`, `stems_output_dir`, `output_dir`, `backup_output_dir`, `daw`, `profile`, `threshold_db`, `backup_format`, `last_browse_dir`, `restore_output_dir`, `theme` (`system`/white/black), `font_family`, `compact`, `text_scale`, `window_width`, `window_height`, `source_mode` `{"library","tp7"}` migrating `"local"`/`"backup"` -> `"library"`, `tp7_extended_view`, `align_grid`, `warp_clips`, `include_silent`, `open_after`, `bkp_include_silent`, `bkp_flat`); **never** persist session state (`wav_path`, `analysis`, `last_result`, `project_name`, `bpm_override`, `key_override`, `track_names`, `bkp_force`, `delete_source`). `_resolve_browse_start_dir` falls back `current.parent` -> `last_browse_dir` (if `.is_dir()`) -> `Path.home()`.

### Lossless Backup & Restore Invariants (`stlipseven/backup.py`)
- **Tri-format contract:** `.tp7/` bundles store `manifest.json` + base64 RIFF slices (`riff_header_b64`, `riff_trailer_b64`) + active stems (`.flac` or `.wav.xz`) for bit-exact WAV reconstruction; `.mka` (default when `mkvmerge`/`mkvextract` exist) muxes stems in `pair_index` order + `manifest.json` attachment (read via stdlib EBML `_read_mka_attachment`, unpacked via `_unpack_mka_stems`; all-silent recordings fall back to `.tp7/`); `.wv` uses `wavpack -y -q -h -x1` / `wvunpack`.
- **Safe FLAC bit-depth & fallback:** `encode_stem_lossless` checks `_flac_streaminfo_bit_depth(flac_out) == bit_depth` after `afconvert` (which truncates 32-bit PCM to 24-bit), falls back to `flac --best`, and uses streaming `1 MB` chunked `lzma` `.wav.xz` for 32-bit float or missing codecs.
- **Direct conversion & path safety:** `resolve_backup_path()` accepts `.tp7/`, `manifest.json`, `.mka`, or `.wv` for direct `inspect`/`convert`. Validate existing targets via `check_existing_backup()` and write atomically via temp staging paths. Existing targets that are not valid matching backups/repacks are refused unless `--force` (issue #24: skip-if-valid, refuse-if-invalid, force overrides; `restore` gained `--force`, session paths stay refuse-always), and non-forced legacy publishes go through `publish_no_clobber`. Confine `flac_filename` inside `.tp7/` via `_resolve_manifest_stem_path()` (rejecting `/`, `\`, `..`) and sanitize `source_filename` via `sanitize_path_component()`. `repack_backup(..., cancel_event=...)` checks cancellation both before and after target verification; a stop observed at either guard preserves the current original and keeps the completed target (cooperative cancellation is not atomic with the final unlink).

### Field Desktop UI Invariants (`stlipseven/ui/`)
- **Zero-PyQt6 `theme.py` & font loading:** `theme.py` must import with zero `PyQt6` dependency; `MONO_FONT_STACK` uses only installed fallback families (`"Menlo"`, `"Monaco"`, `"Consolas"`, `"DejaVu Sans Mono"`). Register bundled `fonts/*.ttf` and macOS `SF-Mono-*.otf` in `ensure_field_fonts_loaded()` and filter `FIELD_FONT_CANDIDATES` against `set(QFontDatabase.families())`.
- **Init order & thread/SIGINT safety:** Populate signals/tables only after dependent buttons exist. Never destroy a running `QThread` (`ControllerWorker`) inside `QWidget::~QWidget()` or worker replacement — detach (`setParent(None)`) and hold in `_LINGERING_WORKERS` until `finished`, wire `closeEvent` + `app.aboutToQuit` to `_shutdown_worker()`, and pair a periodic `QTimer` with `signal.SIGINT` (`_on_sigint` -> exit `130`).
- **Tables & layout:** Preserve sorting state, resize only fixed columns, protect header methods, and recompute the analyzer minimum after content is realized. Pixel metrics, splitter policies, and widget-specific resize rules live in `ARCHITECTURE.md` §6.
- **Field accessibility & adaptive metrics:** Semantic tokens must meet WCAG AA pairs in both themes; OLED text stays a real accessible `QLabel`. Guard Reduce Motion APIs for older Qt, read runtime text scale through `get_field_font_scale()`, and preserve manual geometry. Cocoa uses `View → Appearance`; non-Cocoa exposes equivalent header controls and shortcuts. Debounce/coalesce UI work and reanalyze through `ControllerWorker`; detailed metrics live in `ARCHITECTURE.md` §6.
- **Unified 2-mode workspace (`LIBRARY` | `TP-7 USB`), explicit scan & split-T branding:** One `browser_table` (`tp7_table` alias) keeps `str` path `UserRole` in LIBRARY and `int` file ID in TP-7; clear selection/rows with signals blocked on mode switch, check `isinstance(raw, int) and not isinstance(raw, bool)` in `_table_selected_file_ids`, and read `_backup_format` (never `_repack_format`) in TP-7 backup actions. Format selectors are labelled `QComboBox` controls (never cycle buttons, source-header controls, or command-styled selectors): repack `FORMAT` sits immediately beside `REPACK` in the library action grid, while `BACKUP FORMAT` stays in Output settings above the distinct `STEMS OUTPUT` row; only the active mode's relevant controls are visible. Console keeps the adjacent repack selector and commands on row 0 while Compact may wrap. `DETAILS` toggles extended columns, and library scan still requires explicit `SCAN`/`RESCAN`/`FOLDER...` with OS/bundle pruning. Single-click only selects; double-click, the selected-row inspect icon, and `Ctrl+Space` share the same mode-specific inspection path. The `NoFocus` icon key sits at the end of RECORDING, hides for zero/multiple/partial rows, and blocks only foreground work (quiet USB polls still queue); Library path/analysis commits only after successful inspection. Accepted `scan_library`/`inspect_wav` dispatches clear stale Library status after the busy guard; failed inspection still preserves the last valid context and shows the new error. Every foreground operation exposes orange `STOP`, cooperative through `UIController._cancel_event` at safe transfer boundaries (normally files/1 MiB chunks; fallback driver/process transactions may finish). Late STOP clicks ignore an already-finished worker, and the UI worker boundary clears cancellation before queued work. `DELETE ORIGINALS` sits beside `REPACK`, remains transient, requires confirmation naming affected files, and deletes only after verified targets with the cancellation guard. Batch failures offer `REVIEW FAILURES` with per-file reasons and retry-failed-only; completed jobs name their destination and offer Show in Finder. The inspector keeps `PROFILE | INCLUDE SILENT` and DAW selection in `_LegacyDawExportDialog` / **File** menu, never a delete pill. Always call `set_active_accent(None)` before changing a `FieldButton` variant; include `QDialog` in `theme.py`'s `FieldRoot` rule so dialogs match Field White/Black. Brand-icon construction and inspect-icon geometry live in `ARCHITECTURE.md` §6; interface icons use semantic FieldPalette tokens, never brand tokens.
- **AST & application lifecycle:** Preserve the `run_ui_app` interface and single-`QApplication` rule. Worker methods listed in `ARCHITECTURE.md` §6 must guard optional reads for `_DummyWin` and keep `_save_preferences()` gated on `_ui_ready`; parameters and test inventory live there.
- **macOS app & menubar:** Keep `python -m stlipseven.ui` intact, preserve the Cocoa/`force=True` test seam and confirmed-quit routing, and resolve paths before symlink `unlink()`. Native menu details and non-Cocoa fallback controls live in `ARCHITECTURE.md` §6.

### Standalone macOS Bundle & Launcher Invariants (`packaging/`, `stlipseven/launcher.py`, `stlipseven/runtime.py`)
- **APFS case-safe CLI shim:** Use `Contents/MacOS/stlipseven-cli` exporting `STLIPSEVEN_CLI_MODE=1` (popped immediately in `launcher.main()` so `stlipseven ui` does not recurse); `should_dispatch_cli()` matches case-sensitively.
- **PyInstaller absolute imports:** Entry-point `stlipseven/launcher.py` must use absolute imports (`from stlipseven.cli import main`, `from stlipseven.ui import main`), never relative imports.
- **Frozen precedence & sandboxed builds:** `find_audio_binary()`, `find_mtp_binary()`, and `_load_libmtp()` check `runtime.find_bundled_*` first — except when `STLIPSEVEN_TOOL_PATH` is set, which restricts `find_audio_binary` to those directories exclusively (deliberate: hermetic CLI-boundary test injection; see the backup.py map line). Pass `PYINSTALLER_CONFIG_DIR=/tmp/pyinstaller_cache` in sandboxed builds; run only `hdiutil create` outside the sandbox if needed.

## Agent skills

### Issue tracker

Issues and specs are tracked in `manchoz/stlipseven` GitHub Issues via `gh`. See `docs/agents/issue-tracker.md`.

### Triage labels

Uses `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, and `wontfix`. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context layout: root `GLOSSARY.md` and `docs/adr/`. See `docs/agents/domain.md`.
