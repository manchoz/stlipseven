---
name: StlipSeven Field
description: An anodized field console for multitrack archive management and rough-cut preparation.
colors:
  field-orange: "#FF3B00"
  field-orange-black: "#FF4500"
  field-blue: "#1A5CFF"
  field-blue-black: "#3B82F6"
  field-ink: "#141414"
  field-ink-black: "#F2F2F0"
  field-panel: "#F4F4F1"
  field-panel-black: "#1A1A1D"
  field-success: "#067A38"
  field-success-black: "#10B981"
  field-warning: "#92400E"
  field-warning-black: "#F59E0B"
  field-info: "#1449D6"
  field-info-black: "#60A5FA"
  field-error: "#B91C1C"
  field-error-black: "#F87171"
  field-oled: "#0E1012"
  field-meter-well: "#DCDCD7"
  field-meter-well-black: "#101214"
typography:
  body:
    fontFamily: "Menlo, Monaco, Consolas, DejaVu Sans Mono, monospace"
    fontSize: "11px"
    fontWeight: 400
    lineHeight: 1.2
  label:
    fontFamily: "Menlo, Monaco, Consolas, DejaVu Sans Mono, monospace"
    fontSize: "10px"
    fontWeight: 600
    letterSpacing: "0.4px"
  micro:
    fontFamily: "Menlo, Monaco, Consolas, DejaVu Sans Mono, monospace"
    fontSize: "9px"
    fontWeight: 700
    letterSpacing: "0.5px"
rounded:
  sm: "2px"
  md: "3px"
  pill: "9px"
spacing:
  xs: "4px"
  sm: "6px"
  md: "8px"
  lg: "14px"
components:
  button-primary:
    backgroundColor: "{colors.field-orange}"
    textColor: "#141414"
    rounded: "{rounded.sm}"
    padding: "4px 11px"
  button-primary-black:
    backgroundColor: "{colors.field-orange-black}"
    textColor: "#141414"
    rounded: "{rounded.sm}"
    padding: "4px 11px"
  button-info:
    backgroundColor: "{colors.field-blue}"
    textColor: "#FFFFFF"
    rounded: "{rounded.sm}"
    padding: "4px 10px"
  button-info-black:
    backgroundColor: "{colors.field-blue-black}"
    textColor: "#141414"
    rounded: "{rounded.sm}"
    padding: "4px 10px"
  button-secondary:
    backgroundColor: "{colors.field-panel}"
    textColor: "{colors.field-ink}"
    rounded: "{rounded.sm}"
    padding: "4px 9px"
  button-secondary-black:
    backgroundColor: "{colors.field-panel-black}"
    textColor: "{colors.field-ink-black}"
    rounded: "{rounded.sm}"
    padding: "4px 9px"
  input:
    backgroundColor: "#EAEAE6"
    textColor: "{colors.field-ink}"
    rounded: "{rounded.sm}"
    padding: "3px 6px"
  input-black:
    backgroundColor: "#232327"
    textColor: "{colors.field-ink-black}"
    rounded: "{rounded.sm}"
    padding: "3px 6px"
  pill:
    backgroundColor: "#EAEAE6"
    textColor: "#5C5C58"
    rounded: "{rounded.pill}"
    padding: "2px 8px"
  pill-black:
    backgroundColor: "#232327"
    textColor: "#8E8E93"
    rounded: "{rounded.pill}"
    padding: "2px 8px"
---

# Design System: StlipSeven Field

## Overview
**Creative North Star: "Anodized Field Console"**

StlipSeven Field is a precision instrument for multitrack archives, not a generic dashboard. Anodized chassis panels, recessed readouts, hardware keys, and signal colors make recording state legible at a glance.

The interface favors flat hardware construction and explicit measurement over decoration. It rejects soft lifted cards, glass effects, decorative gradients, and web-style navigation.

**Key Characteristics:**
- Flat anodized panels with hairline separation.
- Recessed OLED status and segmented LED meters.
- Monospace measurement typography and compact hardware keys.
- Field White and Field Black as composed themes, not simple inversions, with a System Appearance option.

## Colors
Neutral chassis and panels carry deliberate orange, blue, green, amber, and red operational roles.

### Primary
- **Field Orange** (#FF3B00 / #FF4500): primary actions and hardware accents; pair with dark `#141414` text.
- **Field Blue** (#1A5CFF / #3B82F6): information, selection, and focus; use the theme-specific `on_blue` foreground.
- **Field Ink** (#141414 / #F2F2F0): primary text on the corresponding chassis.

### Neutral
- **Field Panel** (#F4F4F1 / #1A1A1D): raised deck surfaces.
- **Field OLED** (#0E1012): recessed status display background.
- **Meter Well** (#DCDCD7 / #101214): recessed stereo-meter background.

### Semantic Inks
- **Success** (#067A38 / #10B981): active and successful states.
- **Warning** (#92400E / #F59E0B): noise, standby, and caution states.
- **Info** (#1449D6 / #60A5FA): archive badges and information on surfaces.
- **Archive** (#B83200 / #FF4500): WV badges and threshold graphics.
- **Error** (#B91C1C / #F87171): errors and peak-meter segments.

### Named Rules
**The Two Palette Rule.** `FieldPalette` drives interface tokens. `icons.py` intentionally keeps separate brand-asset tokens for the split-T app icon; do not derive or replace them automatically.

**The Contrast Rule.** Normal text requires at least 4.5:1 and essential graphical objects at least 3:1 against their actual background in every state.

## Typography
**Display / Body / Label-Mono Fonts:** Menlo with Monaco, Consolas, DejaVu Sans Mono, and generic monospace fallbacks; bundled and system monospace families may be selected in the UI.

### Hierarchy
- **Display:** 12px bold with tracking for the Field brand lockup.
- **Body:** 11px regular for controls and primary content.
- **Label:** 10px semibold with 0.4px tracking for buttons and secondary labels.
- **Micro:** 9px bold with 0.5px tracking for table headers and dense hardware readouts.
- **Scale:** 100%, 125%, 150%, and 200% preserve the same hierarchy without fixed-text clipping.

## Layout
The Console workspace uses a 1120×650 base window with an expanding browser deck and a fixed 576px inspector in a horizontal split; its analyzer scrolls when space is constrained. Compact mode uses a 500×780 base window with a vertical, draggable split: the library comes first with an initial 68% share and 240px minimum height, and the analyzer follows in a scroll region with a 180px minimum. Extended views use 1400×650 Console or 740×780 Compact bases.

Format selection uses labelled native dropdowns, never command-styled buttons or input-action controls. Repack `FORMAT` sits immediately left of `REPACK` in the library action grid; `BACKUP FORMAT` remains in TP-7 Output settings above the separate `STEMS OUTPUT` row. Console keeps the adjacent selector and commands on one row; Compact wraps commands when needed. The analyzer deck retains its laid-out content minimum plus frame overhead, so a shortened scroll viewport never compresses or overlaps controls.

All byte counts, including transfer progress and TP-7 free space, use B/KB/MB/GB/TB with consistent precision.

The 100/125/150/200% UI scale scales type and fixed hardware metrics together. Manual window geometry is preserved across mode switches and relaunch unless the layout requires a larger minimum. Splitter positions reset to safe defaults when the layout mode changes; Compact always keeps the library first.

## Elevation & Depth
Flat tonal layering and hairline borders create separation; there are no drop shadows. The OLED and meter wells are recessed through darker or inset surfaces rather than elevation effects.

**Shadow Vocabulary:** none.

## Shapes
Inputs and buttons use a 2px radius, decks use 3px, and small hardware pills use 9px. Hairlines are 1px at the base scale.

## Components
- **Buttons:** chamfered hardware keys with default, orange, blue, and pill variants; hover, pressed, checked, disabled, busy, and keyboard-focus states are explicit. Foreground work changes the active scan button to `STOP`, then `STOPPING…`, rather than hiding cancellation.
- **Inspect Icon:** an authored five-bar spectrum SVG and matching QtGui renderer. Square-capped ink outer bars and blue inner bars use semantic Field tokens, with a muted disabled mode; the 18 px key at 100% and 36 px key at 200% preserve row height and minimize filename coverage. Accessible name, mode-specific tooltip, and `Ctrl+Space` carry the action when no text is visible.
- **Pills:** compact checkable controls for modes, profiles, detail columns, and the deliberately armed `DELETE ORIGINALS` state.
- **Format Selectors:** labelled `QComboBox` dropdowns show the current value and a native drop-down affordance. Repack `FORMAT` is immediately beside `REPACK` in the library action grid; `BACKUP FORMAT` is visible only with TP-7 Output settings. They contain no execute verb; activation changes only the selection, while separate command buttons perform work.
- **Inputs:** monospace fields with visible labels or accessible names, focus borders, clear-filter affordance, and selection colors from the active theme.
- **Tables:** sortable recording rows with semantic format badges, full-path tooltips, and accessible empty/filter/drag-over states. Single-click selects; a selected-row inspect icon, double-click, and `Ctrl+Space` share the same mode-specific preview/inspection path. The `NoFocus` icon key sits at the end of RECORDING, follows scroll/sort/column/viewport resize, hides for zero/multiple/partial rows, and blocks only foreground work.
- **OLED Status:** recessed header, format, duration, active count, operation status, safe-boundary cancellation feedback, percentage, and segmented progress.
- **Recovery:** inline status identifies batch failures; `REVIEW FAILURES (N)` exposes every path/reason and retries only failed files with their original settings.
- **Meter Strips:** channel labels, tempo-anchor key, stereo levels, peak readout, activity pill, and stem-name field.
- **Native Menus:** macOS File, Edit, Actions, View, Window, and Help menus expose primary workflows and shortcuts. View → Appearance consolidates System/White/Black theme, font family, and text size. Non-Cocoa platforms expose equivalent header controls and `Ctrl+Space` / `Ctrl+T` / `Ctrl+1` shortcuts; installing a native menubar disables those fallbacks.
- **Dialogs:** native confirmation, error, and help dialogs intentionally retain platform conventions for familiar destructive and recovery choices. The custom DAW Exporter dialog uses the Field chassis.

## Do's and Don'ts
### Do:
- **Do** use `FieldPalette` semantic roles for interface colors and verify actual foreground/background pairs.
- **Do** preserve flat recessed hardware construction and monospace measurement typography.
- **Do** honor Reduce Motion with static progress and status alternatives.
- **Do** keep the split-T icon's separate brand-asset tokens intentional and documented.

### Don't:
- **Don't** place small text on a brand accent without checking its semantic foreground token.
- **Don't** replace the hardware language with soft shadows, glass, decorative gradients, or generic dashboard cards.
- **Don't** treat `icons.py` brand tokens as automatic interface palette inputs.
