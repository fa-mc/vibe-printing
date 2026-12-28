# vibe-printing Architecture & Roadmap

> **Scope:** An open-source, agent-first 3D printing platform covering **filament management** (profiles, spool inventory, and drying/health), **headless slicing & pre-flight geometry analysis**, **adaptive print monitoring**, and **sensor-extensible closed-loop calibration** (auto flow rate, pressure advance, and dimensional accuracy).

## Design Principles

1. **Bambu-first reference, hardware-agnostic core:** Bambu Lab **P1S / X1 / A1** series are the primary reference printers tested end-to-end, while every printer, camera, slicer, and sensor integration sits behind a clean Python protocol so contributors can add Klipper/Moonraker, OctoPrint, PrusaLink, or DIY hardware modules without rewriting core workflows.
2. **Zero personal data in the code repo:** The open-source repository ships code, schemas, algorithms, and examples only. User presets, spool inventories, calibration provenance, and print notes live in a separate user data directory—with optional **GitHub Gist sync** (or any private Git repo).
3. **Safe autonomy by default:** Destructive or hardware-moving actions (`start_print`, `stop_print`, preset overwrites from calibration) require explicit confirmation or high-confidence guardrails. Autonomous intervention is strictly limited to verified `pause_print` during active monitoring.
4. **Progressive sensor fidelity:** Auto-calibration works out of the box with **zero extra hardware** (existing chamber camera or phone photo), gets faster and sharper with a low-cost (~$10) USB macro camera + grazing LED, and scales seamlessly to DIY laser triangulation, eddy-current/load-cell pressure sensors, inline filament diameter sensors, or moisture sensors via a pluggable **Sensor HAL**.

---

## System Architecture

```mermaid
flowchart TD
    User["User / AI Agent (MCP, CLI, Slicer UI)"] --> Core

    subgraph Core["vibe-printing Core Engine"]
        Presets["Preset & Profile Manager"]
        Inventory["Spool Inventory & Health"]
        Advisor["Geometry + Material Preflight"]
        Slicer["Headless Slicer & Post-Processors"]
        Monitor["Adaptive Tiered Monitor"]
        Calib["Auto-Calibration Engine"]
        Ledger["Print Ledger & Feedback Memory"]
    end

    Presets --> Store["Personal Data Dir (local / opt-in Gist Sync)"]
    Inventory --> Store
    Ledger --> Store
    Inventory -. "optional sync" .-> Spoolman["Spoolman API"]

    Slicer --> Orca["OrcaSlicer CLI (+ Bambu Studio fallback)"]

    Core --> PrinterHAL["PrinterDriver Protocol"]
    PrinterHAL --> Bambu["Bambu LAN + Connect (Reference: P1S/X1/A1)"]
    PrinterHAL -. "extensible" .-> Klipper["Klipper / Moonraker (Planned)"]
    PrinterHAL -. "extensible" .-> OtherPrinters["OctoPrint / PrusaLink (Community)"]

    Monitor --> SensorHAL["Sensor HAL (Capability Registry)"]
    Calib --> SensorHAL
    SensorHAL --> CamBuiltIn["Bambu Port-6000 Camera"]
    SensorHAL --> CamExt["USB / RTSP / ESP32-CAM / Phone Photo"]
    SensorHAL -. "extensible" .-> DiySensors["Laser Triangulation / Eddy / Load Cell / Width / RF Moisture"]
```

---

## Subsystem Specifications

### 1. Personal Data Decoupling & Opt-In GitHub Gist Sync

To keep `vibe-printing` cleanly open-source while giving users portable, versioned personal setups:

* **What stays in the open-source repo:** Python package (`src/`), MCP App UI (`ui/`), JSON schemas (`schemas/`), calibration test generators, documentation (`docs/`), and generic examples (`examples/`).
* **What lives in the user's personal data directory** (`VIBE_PRINTING_DATA_DIR`, defaulting to workspace `profiles/` + `notes/` or `~/.vibe-printing/`):
  * `profiles/{machine,process,filament}/*.json` — tuned slicer presets
  * `inventory/spools.json` — filament spool weights, AMS/NFC bindings, open dates, drying logs
  * `notes/*.md` — qualitative print/calibration notes
  * `ledger/runs.jsonl` — structured print & calibration outcomes
* **What NEVER leaves local disk (hard-excluded from sync):**
  * `.env`, printer LAN IP, serial number, access codes, API tokens, `SPOOLMAN_URL` (and any local service credentials)
  * Large binary artifacts in `.runtime/` (`.gcode.3mf` jobs, camera JPEGs, contact sheets)

#### Opt-In GitHub Gist Sync Design
Users can opt in to backing up and syncing their personal profiles, spool inventory, and notes via a **private (secret) GitHub Gist**:

* **Flat-file mapping:** Because GitHub Gists do not support nested directories, the sync module maps relative paths to flat Gist filenames (e.g., `profiles__filament__PolyLite_PETG.json`, `notes__petg-adhesion.md`, `inventory__spools.json`) alongside a `vibe-printing-gist-manifest.json` index so nested paths and filenames with spaces round-trip losslessly.
* **Authentication & CLI:** Uses existing `gh` CLI authentication or an explicit `GITHUB_TOKEN` + `VIBE_PRINTING_GIST_ID` (completely opt-in; disabled unless configured).
* **Commands (planned):** `vibe-printing sync init --gist`, `vibe-printing sync push`, `vibe-printing sync pull`, `vibe-printing sync status` (with conflict preview before overwriting local presets).
* **Alternative backend:** Any standard private Git repository works identically for users who prefer git branches over Gists.

---

### 2. Filament Profiles, Spool Inventory & Health

Builds on the existing [`presets.py`](../src/vibe_printing/presets.py) inheritance & CRUD engine:

* **Spool Registry (`inventory/spools.json` + optional Spoolman backend):**
  * Tracks `spool_id`, brand, material, color, net/remaining grams, measured average diameter, linked `filament_preset`, physical slot (`ams_unit`/`ams_slot` or `external`), optional RFID/NFC/QR tag ID, and `last_calibrated_at`.
  * **Pre-print sufficiency check:** Compares `remaining_g` against sliced total mass (which already includes purge/flush and prime tower waste) plus a configurable safety margin before handing off to the printer.
  * **Auto-deduction:** When monitoring or status detects `FINISH` (or calculates partial grams on `FAILED`/`STOP`), deducts used mass from the active spool.
* **Hygroscopic & Drying Lifecycle:**
  * Tracks open date, drybox vs. ambient exposure hours, and optional chamber/drybox RH% readings.
  * Surfaces pre-slice advisories when moisture-sensitive materials (PETG, TPU, PA/Nylon, PC, PVA) exceed safe exposure thresholds, recommending drying temperature/duration before printing.
* **Calibration Provenance on Presets:**
  * Stores non-slicer provenance metadata alongside (not inside Orca's strict preset JSON, or in a sidecar/inventory record) linking tuned `flow_ratio`, `pressure_advance`, and `filament_shrink` to the exact spool lot, nozzle size, sensor used, and confidence score.

---

### 3. Extensible Printer Driver Interface (`PrinterDriver`)

Currently, printer communication lives directly in [`bambu_lan.py`](../src/vibe_printing/bambu_lan.py) and [`bambu_connect.py`](../src/vibe_printing/bambu_connect.py). Refactoring into a thin driver protocol preserves 100% of current P1S functionality while unlocking future printer families:

* **Core `PrinterDriver` protocol:**
  * `capabilities() -> PrinterCapabilities` (declares `supports_local_write`, `supports_ams`, `supports_live_flow`, `supports_live_pa`, `supports_exclude_object`, `supports_chamber_light`, `camera_source`)
  * `get_telemetry() -> NormalizedTelemetry` (state, stage, temps, fans, layer/total layers, progress, normalized fault codes)
  * `list_loaded_filaments() -> list[LoadedSlot]`
  * `upload_and_start(job_path, slot, *, user_confirmed, options)` / `handoff(job_path)`
  * `pause()`, `resume()`, `stop(*, user_confirmed)`
  * Optional open-firmware hooks: `set_live_flow_pct(pct)`, `set_pressure_advance(k)`, `set_z_offset(delta_mm)`, `exclude_object(name)`
* **Reference Driver (Tier 1 — Maintained & Hardware-Tested):**
  * `BambuLanDriver` + `BambuConnectHandoff` covering **P1S / P1P / X1C / X1E / A1 / A1 Mini** (accounting for per-model differences such as X1 RTSP vs. P1/A1 port-6000 JPEG stream, and Cloud vs. LAN-Only Developer Mode auth).
* **Expansion Drivers (Community / Future):**
  * `KlipperMoonrakerDriver` (HTTP + WebSocket; unlocks live `M221` flow adjustment, `SET_PRESSURE_ADVANCE`, `EXCLUDE_OBJECT`, and MCU sensor telemetry)
  * `OctoPrintDriver` / `PrusaLinkDriver`

---

### 4. Pluggable Sensor HAL & Auto-Calibration Engine

#### Capability-Based Sensor Abstraction (`SensorAdapter`)
Rather than hardcoding one proprietary sensor, external or built-in hardware registers under a `SensorRegistry` and declares standardized capabilities:

| Capability | Payload / Units | Example Hardware Adapters |
| :--- | :--- | :--- |
| `surface_image` | RGB JPEG/PNG + optional lens/ROI calibration | Bambu chamber cam, USB/UVC macro endoscope, RTSP/MJPEG, ESP32-CAM, user-uploaded phone photo |
| `height_profile` | 1D/2D `Z(x, y)` profile in `mm` | DIY Open Micro-Lidar (toolhead macro cam + line laser), eddy/inductive bed scanner |
| `extrusion_pressure` | Force/pressure/current vs. flow rate time-series | Toolhead eddy-current sensor, nozzle load cell / strain gauge, Klipper TMC driver current |
| `filament_diameter` | Continuous diameter `mm` + feed encoder slip | Inline optical/Hall diameter sensor (e.g., Infidel-style) + motion encoder |
| `filament_moisture` | Dielectric / RF moisture index or drybox RH% | Near-field microwave/RF dielectric sensor, capacitive filament sensor, BME280/SHT45 in drybox/AMS |
| `chamber_env` | Chamber temp `°C`, RH%, VOC/particulate | ESP32/MQTT chamber sensor, Bambu X1/P1 telemetry |
| `vibration` | Frequency spectrum / peak resonance `Hz` | ADXL345 / LIS2DW accelerometer, 60 GHz phase-interferometry radar |

> **Hardware physics note on mmWave (24/60 GHz) radar:** Standard FMCW mmWave modules have `5–12.5 mm` wavelengths and multi-centimeter range bins, so they cannot directly profile `0.4 mm` extrusion bead roughness on a metallic PEI plate. Within the Sensor HAL, RF/microwave hardware is best leveraged for **filament moisture sensing** (near-field dielectric permittivity) and **phase-based micro-vibration / enclosure presence**, while **optical vision**, **laser triangulation**, **extrusion back-pressure**, and **inline diameter sensors** handle micron-scale flow tuning.

#### Phase A (MVP): Camera-Only Vision Auto-Flow & Pressure Advance
Works on a stock Bambu P1S/X1/A1 today with zero printer modifications—and scales up when users clip on an inexpensive USB macro camera and/or a low-angle grazing LED:

1. **Generate Calibration Plate (`generate_calibration_job`):**
   * Produces a fast (~10–15 min, `<8 g` filament) parametric `.gcode.3mf` containing:
     * **Flow Ratio chips** (Orca-style YOLO sweep, e.g., `-6%` to `+6%` in `2%` steps, or fine pass `±1%` steps) arranged with high-contrast fiducial markers / known bed coordinates so vision maps every chip unambiguously to its exact flow delta.
     * **Pressure Advance (`K`) pattern** (line-speed transition or chevron array spanning `0.00–0.08` for direct drive).
   * Respects current filament temps, bed type, and nozzle diameter.
2. **Capture Evidence:**
   * Auto-captures from the best registered `surface_image` sensor (USB macro cam near bed → Bambu chamber cam with chamber light / optional grazing LED), or accepts a user-provided phone photo path taken under angled lighting.
3. **Hybrid CV + VLM Analysis (`analyze_calibration_capture`):**
   * **Classical CV (deterministic, local):** Detects/rectifies fiducials, crops each chip/chevron ROI, computes directional ridge/valley contrast, grazing-light shadow roughness, inter-line gap ratio (under-extrusion), edge lip/plowing buildup (over-extrusion), and corner overshoot/pinch profile (PA `K`).
   * **VLM Verification (ephemeral subagent):** Reviews a labeled side-by-side contact sheet of top candidates + CV scores to reject lighting artifacts (glossy silk/black glare) and output a structured verdict `{best_flow_delta, best_pa_k, confidence, evidence}`.
4. **Closed-Loop Preset Update:**
   * Computes `new_flow = current_flow * (1 + delta)` clamped to safe bounds, shows the user the annotated contact sheet and exact diff, and—upon confirmation—applies `update_preset` and records provenance in `inventory/spools.json` + `ledger/runs.jsonl`.

#### Phase B: Hardware Sensor Auto-Tuning Loops
Once the Sensor HAL is live, additional calibration recipes plug into the exact same workflow:
* **Open Micro-Lidar (`height_profile`):** Sweeps macro cam + line laser across a single calibration patch to measure absolute bead height & top-surface flatness directly (dark/matte-filament safe).
* **Extrusion Back-Pressure (`extrusion_pressure`):** Runs quick purge pulses at stepped volumetric speeds to fit **Pressure Advance `K`** and **Max Volumetric Speed (MVS)** without printing on the build plate.
* **Continuous Width Compensation (`filament_diameter`):** Logs true spool mean diameter into `filament_diameter` on Bambu presets (or emits live `M221` corrections on Klipper) and triggers instant tangle/under-extrusion alerts.
* **Dimensional Fit (`calipers` or `ChArUco + vision`):** Separates material `filament_shrink` from `xy_hole_compensation` / `xy_contour_compensation` without clobbering `ManufacturingIntent` CAD tolerances.

---

### 5. Print Ledger, Recovery & Fleet Health

* **Structured Print Ledger (`ledger/runs.jsonl`):** Every completed or aborted print records geometry metrics, presets/overrides, ambient/chamber conditions, monitor verdicts, and optional user outcome rating (`great` / `cosmetic_issue` / `failed` + notes).
* **Failure-to-Rule Feedback:** Recurring failures for a `(material, geometry_archetype)` pair prompt the user to promote a verified override into the filament/process preset or pre-slice advisory rules.
* **Smart Recovery Re-Slicing:** When a multi-part plate fails partway on printers without live `EXCLUDE_OBJECT`, regenerate a recovery `.gcode.3mf` containing only the unprinted/failed bodies with boosted adhesion (outer brim, slower Layer 1).
* **Nozzle Wear & Maintenance Tracking:** Accumulates print hours weighted by filament abrasiveness (PLA/PETG vs. CF/GF/glow/matte) to flag nozzle-wear flow drift and scheduled lubrication.

---

## Phased Roadmap

### Phase 0 — Open-Source Extraction & Personal Data Separation
* Split standalone `vibe-printing` package cleanly from personal `profiles/`, `models/`, and `notes/`.
* Add `VIBE_PRINTING_DATA_DIR` support (keeping backward compatibility with repo-local `profiles/`).
* Implement opt-in **GitHub Gist Sync** (`vibe-printing sync init|status|push|pull`) with flat-filename manifest mapping and strict secret/binary exclusion.
* Add contributor docs (`CONTRIBUTING.md`, driver/sensor extension templates) and clean MIT release metadata.

### Phase 1 — Filament Inventory & Health
* Implement local `inventory/spools.json` CRUD + MCP tools (`list_spools`, `add_spool`, `update_spool`, `bind_ams_spool`, `log_drying`).
* Add pre-print filament-remaining check and post-print automatic gram deduction.
* Add optional **Spoolman** sync adapter and hygroscopic drying advisories inside `analyze_model`.

### Phase 2 — Vision Auto-Flow & Pressure Advance (MVP Calibration)
* Add parametric Flow Ratio (YOLO chip) & Pressure Advance calibration G-code/3MF generators for Bambu P1S/X1/A1 (0.4 mm / 0.2 mm / 0.6 mm / 0.8 mm nozzles).
* Build `analyze_calibration_capture`: fiducial/grid ROI cropping + local CV roughness/corner metrics + ephemeral VLM confirmation contact sheet.
* Add MCP tools (`generate_calibration_job`, `analyze_calibration_capture`, `apply_calibration_result`) and interactive calibration review inside the Slicer UI.
* Add pluggable `CameraSource` (Bambu port-6000, USB/UVC, RTSP/MJPEG, local image/phone upload) shared by both Monitoring and Calibration.

### Phase 3 — Extensible Driver & Sensor HAL
* Refactor [`bambu_lan.py`](../src/vibe_printing/bambu_lan.py) behind the `PrinterDriver` protocol (`BambuLanDriver` supporting P1S, X1 series RTSP/LAN, and A1 series).
* Introduce `SensorRegistry` + reference HTTP/MQTT/Serial `SensorAdapter` SDK (see [`docs/VIBE_EYE_SENSOR_POD.md`](VIBE_EYE_SENSOR_POD.md) for the universal Pi Zero 2 WH / IMX708 & ESP32-S3 reference pod BOM, wiring, and `/v1/*` API).
* Add calibration recipes consuming `height_profile`, `extrusion_pressure`, `filament_diameter`, and `filament_moisture` capabilities.

### Phase 4 — Print Ledger, Maintenance & Smart Recovery
* Ship `ledger/runs.jsonl` automatic run logging + nozzle abrasiveness wear counter.
* Add failure-to-preset learning recommendations and multi-part recovery re-slicing.
* Add dimensional fit calibration (caliper input or ChArUco vision → `filament_shrink` vs. XY compensation).

### Phase 5 — Multi-Printer Ecosystem & Community Profiles
* Community-contributed `KlipperMoonrakerDriver` (unlocking live `M221`, `SET_PRESSURE_ADVANCE`, `EXCLUDE_OBJECT`), `OctoPrintDriver`, and `PrusaLinkDriver`.
* Opt-in anonymized calibration profile export/import schema so users can share verified `(printer, nozzle, filament_lot → tuned_overrides)` presets.
