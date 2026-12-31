# vibe-printing

**English** | [简体中文](README.zh-CN.md)

**Open-source, agent-first 3D printing platform:** filament profile & spool management, headless OrcaSlicer slicing with pre-flight geometry analysis, adaptive camera print monitoring, and sensor-extensible auto-calibration — built with Bambu Lab (P1S / X1 / A1) as the primary reference printer and designed to scale to other printers and DIY sensors.

See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for the full system architecture, pluggable **Printer Driver / Sensor HAL** design (starting with camera-only Vision Auto-Flow & Pressure Advance), and phased roadmap.

## Why vibe-printing

* **Agent-friendly, portable presets:** Manage `machine`, `process`, and `filament` presets in clean JSON (`presets/` or `profiles/`), with inheritance inspection, diffing, setting search across 722 OrcaSlicer keys, and full create/update/clone CRUD. No cloud-sync preset deletion, no AppData splits, no GUI restarts.
* **Filament spool inventory & moisture health (`inventory/spools.json` + optional Spoolman):** Track spools with cross-process locked atomic JSON, scale weigh-ins, two-pass Bambu AMS RFID/slot reconciliation & humidity logging, exposure-banking hygroscopic drying advisories inside `analyze_model` and `slice_model`, pre-print filament sufficiency guards (`start_print` & `send_to_bambu_connect`), idempotent monitor auto-deduction, and optional zero-dependency Spoolman pull/push sync. See [`docs/PHASE1_FILAMENT_INVENTORY.md`](docs/PHASE1_FILAMENT_INVENTORY.md).
* **Headless OrcaSlicer CLI (+ Bambu Studio fallback):** Runs `orca-slicer` headlessly with an isolated `--datadir`, resolves inheritance chains automatically, patches `different_settings_to_system`, remaps single-filament 3MFs to slot 1, and verifies every requested override against the generated G-code.
* **Pre-slice geometry + material inspection (`analyze_model` & `geometry_auto`):** Pure-Python STL/3MF geometry sensors inspect bottom/top contact areas, overhangs, convex-hull circularity, slot/loop complexity, bed/exclusion-zone margins, and multi-body overlaps in <200 ms. Surfaces structured, preset-delta-aware advisories (and post-slice Layer-1 short-stroke G-code diagnostics) by default (`advisory_mode="suggest"`), with optional auto-application of safe parameter tuning via `algorithms=["geometry_auto"]` or `advisory_mode="auto"` (never silently mutating upside-down/multi-body geometry or clobbering `ManufacturingIntent` / explicit overrides).
* **Advanced slicing algorithms out of the box:**
  * **Adaptive geometry-aware:** `geometry_auto` (context-aware preflight overrides for circular bases, large flat PETG first layers, near-bed `no_brim`, slotted flow comp, and tall/thin stability).
  * **Native OrcaSlicer bundles:** `scarf_seam`, `scarf_seam_all`, `z_anti_aliasing`, `small_area_flow_comp`, `overhang_printable`, `adaptive_gyroid`, `arachne_structural`, `high_impact`, `lightweight_lightning`, `fuzzy_skin`, `fuzzy_skin_grip`, `spiral_vase`, `top_ironing`.
  * **G-code post-processors (applied inside `.gcode.3mf` with MD5 updates):** `bricklayers` (staggered interlocking wall loops), `nonplanar_infill` (bounded sinusoidal Z-wave infill), and `external_script` hooks.
  * **Programmatic G-code packaging:** Wrap raw or FullControl G-code into a Bambu-ready `.gcode.3mf` via `package_gcode`.
* **Adaptive print monitoring:** Tiered MQTT telemetry + LAN camera + local CV pre-filtering + ephemeral vision inspection with safe auto-pause guardrails.
* **Vision Auto-Flow & Pressure Advance calibration (P1S / X1 / A1):** Generates compact rigid-assembly `.gcode.3mf` calibration plates with 4 corner L-fiducials, YOLO/Fine Flow Ratio chips (exact per-chip relative-E scaling), and 90° Pressure Advance chevrons (per-chevron Bambu `M900 K... L1000 M10` injection), captures via P1S LAN port-6000 camera, phone photo, HTTP/MJPEG snapshot, or USB macro cam (`camera.py`), perspective-rectifies & scores tiles with a diagnostic contact sheet (`analyze_calibration_capture`), and safely updates presets + per-nozzle spool provenance + `ledger/calibrations.jsonl` upon confirmation (`apply_calibration_result`). See [`docs/PHASE2_AUTO_CALIBRATION.md`](docs/PHASE2_AUTO_CALIBRATION.md).
* **`vibe-cading` & `vibe-cading-platform` contract (`*.print.json` & `ManufacturingIntent` v1.0):** Models carry manufacturing intent and CAD-applied tolerance metadata (`schemas/print_intent.schema.json`) so the slicer automatically avoids double-compensating XY clearances and modeled elephant-foot relief (while emitting structured `elefant_foot_compensation` advisories when `elephant_foot_relief_modeled: false`), applies per-body `structural.reinforced_regions` via temporary `Metadata/model_settings.config` modifiers (including `<components>` assemblies), translates per-region `features[*].constraints` (such as `fine_layers` prefer/forbid Z-bands) into `Metadata/layer_config_ranges.xml` height-range modifiers (with explicit warnings for any constraint that cannot be auto-applied), and supports `include_bodies` / `exclude_bodies` filtering and native `copies` duplication across `.3mf` and `.stl` plates.
* **Built-in Slicer UI & Desktop Slicer Handoff:** Opens an interactive MCP App (`open_slicer_ui`) in Antigravity with a 3D plate & G-code layer viewer (including Bricklayers staggered walls and non-planar Z toolpaths), preset/algorithm controls, `open_in_slicer` desktop handoff to **OrcaSlicer GUI** (for seam/support painting) or **Bambu Studio**, and **Bambu Connect** / **LAN** printer delivery (`start_print` requires `user_confirmed=True` and checks cooperative MCP cancellation before/during FTPS upload and prior to MQTT dispatch).

## Personal Data & Opt-In GitHub Gist Sync

Keep this repository free of personal printer setups, tuned filament profiles, spool inventories, and print notes. Point `VIBE_PRINTING_DATA_DIR` (or `VIBE_PRINTING_PRESETS_DIR` / `VIBE_PRINTING_WORKSPACE`) at your own personal data directory, and—if you want portable versioned backup across machines—**opt in to syncing your personal profiles, spool inventory, and notes with a private GitHub Gist** (never syncing `.env`, printer serials/access codes, or `.runtime/` binaries). See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md#1-personal-data-decoupling--opt-in-github-gist-sync) for the planned Gist sync workflow and flat-file manifest layout.

## Quickstart

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"
```

Run tests:

```bash
pytest
```

Use the CLI:

```bash
# Search OrcaSlicer setting keys
vibe-printing search-settings scarf

# Create a repo-managed filament preset
vibe-printing create-preset filament "My PETG - Tuned" --inherits "PolyLite PETG @BBL X1C" --set nozzle_temperature=245

# Inspect geometry + material advisories before slicing (<200ms)
vibe-printing analyze model.stl --filament "My PETG - Tuned" --process "0.20mm Standard @BBL X1C"

# Slice headlessly with geometry_auto + Scarf Seam + Z Anti-Aliasing + Bricklayers
vibe-printing slice model.stl --filament "My PETG - Tuned" --algo geometry_auto --algo scarf_seam --algo z_anti_aliasing --algo bricklayers --bambu-connect

# Slice 2 copies of a .3mf (preserving embedded ManufacturingIntent, reinforced_regions, and height-range modifiers)
vibe-printing slice part.3mf --filament "My PETG - Tuned" --copies 2

# Slice a multi-body .3mf kit while excluding a specific body (per-body reinforced_regions apply automatically)
vibe-printing slice kit.3mf --filament "My PETG - Tuned" --exclude-body shaft_coupler_d3175

# Track filament spools, sync with AMS, and check pre-print sufficiency
vibe-printing spools add --name "PolyLite PETG - Blue #1" --brand Polymaker --material PETG --color Blue --preset "My PETG - Tuned" --initial-weight 1000 --empty-weight 140 --ams-slot 1
vibe-printing spools sync-ams
vibe-printing spools dry polymaker-petg-blue-01 --temp 65 --hours 6
vibe-printing spools check .runtime/out/<job>/model.gcode.3mf --ams-slot 1

# Open a sliced .gcode.3mf (or model + presets) in OrcaSlicer GUI for seam/support painting
vibe-printing open model.3mf --filament "My PETG - Tuned" --algo scarf_seam

# Vision Auto-Flow & Pressure Advance calibration for P1S (generate -> print -> analyze -> apply)
vibe-printing calibrate generate --filament "My PETG - Tuned" --mode both --bambu-connect
vibe-printing calibrate analyze .runtime/out/<job>/<cal>.gcode.3mf --image plate_photo.jpg
vibe-printing calibrate apply --preset "My PETG - Tuned" --flow-ratio 0.96 --pa 0.032 --dry-run
vibe-printing calibrate apply --preset "My PETG - Tuned" --flow-ratio 0.96 --pa 0.032 --spool-id polymaker-petg-blue-01 --yes
```

## Slicer UI Development

The Antigravity MCP App frontend lives in `ui/` and compiles into `src/vibe_printing/ui/app.html` (`npm --prefix ui run build`). Set `VIBE_PRINTING_APP_HTML` when iterating on UI HTML without reinstalling.

## Environment Variables

* `ORCA_SLICER_EXE` — path to `orca-slicer` (auto-discovered from `.runtime/orcaslicer/`, standard OS install paths, or `PATH`)
* `ORCA_PROFILES_DIR` — path to OrcaSlicer `resources/profiles`
* `BAMBU_STUDIO_EXE` — optional fallback slicer path
* `VIBE_PRINTING_WORKSPACE` — workspace root containing `presets/` or `profiles/`
* `VIBE_PRINTING_DATA_DIR` — optional separate directory for personal `profiles/` and `inventory/spools.json`
* `VIBE_PRINTING_PRESETS_DIR` — override preset directory
* `VIBE_PRINTING_INVENTORY_PATH` — override `inventory/spools.json` path
* `SPOOLMAN_URL` — optional Spoolman base URL (e.g. `http://localhost:7912`) for opt-in pull/push sync
* `VIBE_PRINTING_CAMERA_URL` — optional HTTP(S) still or MJPEG camera snapshot URL for vision calibration
* `VIBE_PRINTING_DATADIR` — isolated `--datadir` passed to OrcaSlicer
* `BAMBU_PRINTER_IP`, `BAMBU_PRINTER_SERIAL`, `BAMBU_ACCESS_CODE` — optional LAN status / AMS / direct print credentials
