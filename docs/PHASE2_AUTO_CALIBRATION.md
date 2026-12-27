# Phase 2 Technical Design: Vision Auto-Flow & Pressure Advance Calibration

> **Target:** `vibe-printing` Phase 2 — stock-printer-friendly **Vision Auto-Flow Ratio & Pressure Advance (`K`) Calibration** designed for the Bambu Lab **P1S** (which lacks Micro LiDAR and eddy-current nozzle sensors) and compatible with X1 / A1 and future printers.

---

## 1. Goals & Design Constraints

1. **Zero extra hardware required (progressive sensor fidelity):** Works out of the box with the built-in Bambu Lab P1S LAN camera (`port 6000`) or an angled phone photo (`image_path`), and seamlessly accepts an external HTTP(S) still/MJPEG snapshot camera (`VIBE_PRINTING_CAMERA_URL`) or USB macro camera (`usb`) via a shared `CameraSource` abstraction (`camera.py`) with redirect/link-local SSRF guards and credential redaction.
2. **Real Bambu Lab P1S G-code safety:**
   - Primary generation path builds a single rigid `<components>` assembly `.3mf` plate with exact bed coordinates (`arrange=False`), slices it through OrcaSlicer (or Bambu Studio fallback) using the user's real machine, process, and filament presets (preserving full P1S homing, nozzle wipe, purge, AMS loading, bed leveling, temps, cooling, and retractions; disabling arc fitting and only sending Orca-specific `enable_pressure_advance` to OrcaSlicer), then applies a deterministic G-code post-processor (`apply_calibration_gcode`):
     - Parses executable code stripped of inline `;` comments, tracking `G90`/`G91`, `M82`/`M83`, and `G0`/`G1`/`G2`/`G3` moves.
     - **Flow Ratio chips (YOLO / Fine):** Scales positive relative extrusion (`M83`) `E` values on `layer >= 2` inside each chip's bounding region by `1.0 + delta_i` (keeping Layer 1 at nominal `1.0x` for consistent PEI adhesion).
     - **Pressure Advance (`K`) chevrons:** Injects Bambu Lab's native linear-model Pressure Advance command `M900 K{k:.4f} L1000 M10` before each chevron's extrusion moves on `layer >= 2` (even when `k == baseline_k`), restoring baseline `M900` before `; EXECUTABLE_BLOCK_END`.
     - Rewrites `Metadata/plate_1.gcode`, recomputes `Metadata/plate_1.gcode.md5`, embeds `Metadata/vibe_calibration.json` inside the `.gcode.3mf`, and writes a sibling `<stem>.calibration.json`.
   - Direct parametric G-code fallback (`direct_gcode=True`) emits standalone relative-extrusion (`M83`) Bambu-compatible G-code (with conservative Layer 1 speeds, retractions, part fan on Layer >= 2, and exact nozzle metadata) packaged via `package_gcode_to_3mf` for headless testing or environments without a local slicer binary (with an explicit note that full machine start/end wipe/AMS routines are omitted).
3. **Deterministic local CV + VLM visual verification:**
   - Rectifies perspective-distorted camera frames or phone photos into a top-down orthographic plate view using pure-NumPy 8-DOF homography (with rank/condition-number checks and strict convex CW quad validation) + Pillow bicubic perspective transform (no OpenCV requirement).
   - Auto-detection uses denoised outer-fiducial tip extraction with background noise-floor rejection (falling back to `fallback_roi` on empty/noisy beds rather than emitting false confidence).
   - Scores every Flow chip (surface roughness, cross-line directional striping, dark inter-line gap ratio, perimeter lip buildup, highlight glare fraction, dark-filament low-contrast check) and every PA chevron apex (with local straight-leg symmetry refinement, corner bulge, apex pinch/void, and width uniformity, using non-overlapping `1.4 mm` crop padding).
   - Generates a compact labeled diagnostic contact sheet (`calibration_contact_sheet.jpg`) with full-plate overlay + zoomed chip/chevron crops so the user or an ephemeral VLM subagent can verify CV scores and reject glare/lighting artifacts.
4. **Safe closed-loop preset & inventory updates:**
   - `apply_calibration_result` pre-validates `nozzle_diameter`, `spool_id`, and clone target uniqueness before `dry_run` return or any disk mutation; enforces explicit confirmation (`user_confirmed=True` unless `dry_run=True`); validates physical safety bounds (`flow_ratio` in `[0.70, 1.30]`, `pressure_advance` in `[0.0, 0.25]`); refuses to mutate read-only system presets unless a distinct `new_preset_name` is given to clone them into user `profiles/`; deep-merges per-nozzle provenance into `inventory/spools.json` (`calibration.by_nozzle[nozzle]`); and appends an audit record to `ledger/calibrations.jsonl`.

---

## 2. Calibration Plate Geometry & Coordinates (0.4 mm Nozzle, 0.20 mm Layer Height Reference)

Default combined plate (`mode="both"`) is centered on the P1S `256 × 256 mm` bed, validated to stay clear of the front-left filament-cutter exclusion zone (`x: 0..18, y: 0..28`) and inside the P1S corner camera's bed ROI:

- **4 L-shaped Corner Fiducials** (`fiducial_tl`, `fiducial_tr`, `fiducial_br`, `fiducial_bl`):
  - `9.0 × 9.0 mm` L-brackets (`2.0 mm` arm width for 0.4 mm nozzle, `max(0.8, 3 * layer_height)` mm tall) framing the exact outer plate bounds `(plate_x_min..plate_x_max, plate_y_min..plate_y_max)`.
- **Flow Ratio Chips (`mode in {"flow", "both"}`):**
  - Default `pass_type="yolo"`: 7 chips with relative deltas `[-0.06, -0.04, -0.02, 0.00, +0.02, +0.04, +0.06]` (effective flow = `baseline_flow_ratio * (1 + delta)`).
  - `pass_type="fine"`: 9 chips `[-0.04, -0.03, -0.02, -0.01, 0.00, +0.01, +0.02, +0.03, +0.04]`.
  - Each chip is `20.0 × 20.0 mm` (scaled for `0.2 / 0.4 / 0.6 / 0.8 mm` nozzles) and `max(1.2, 5 * layer_height)` mm tall, spaced with `6.0 mm` gaps so bounding boxes never overlap.
- **Pressure Advance (`K`) Chevrons (`mode in {"pressure_advance", "both"}`):**
  - Default direct-drive sweep: 9 chevrons spanning `K = 0.00 .. 0.08` in `0.01` steps (`k_start`, `k_end`, `k_step`, or explicit `k_values`).
  - Each chevron is a `90°` V-bar pointing `+Y` (`12.0 mm` legs, `2.0 mm` wall thickness for 0.4 mm nozzle, `max(1.0, 4 * layer_height)` mm tall) arranged in a clean column (`3.6 mm` clear Y-gap, ~`13.5 mm` pitch) so every apex faces consistently `+Y` with disjoint bounding boxes.

---

## 3. Shared Camera Source Abstraction (`camera.py`)

`capture_surface_image(settings, ...)` provides one consistent interface for calibration and future sensors:

| `source` | Behavior |
| :--- | :--- |
| `"file"` | Validates local photo path (phone photo, saved frame), applies EXIF orientation (`ImageOps.exif_transpose`), writes atomically into output directory. |
| `"bambu_lan"` | Captures via `bambu_cam.capture_to_files` (port 6000). Optional `ensure_light=True` turns chamber LED on via `bambu_lan.set_chamber_light` and restores prior state in a `finally` block. |
| `"http"` | Fetches JPEG/PNG still or first JPEG frame from an `multipart/x-mixed-replace` MJPEG stream via `camera_url` or `VIBE_PRINTING_CAMERA_URL` (with redirect re-validation, link-local/metadata SSRF blocking, credential/query redaction, and 20 MB cap). |
| `"usb"` | Optional UVC webcam capture via `cv2` when installed; raises actionable error otherwise. |
| `"auto"` | `image_path` → `file`, else `camera_url`/`VIBE_PRINTING_CAMERA_URL` → `http`, else configured Bambu LAN → `bambu_lan`. |

---

## 4. MCP Tools, CLI & Slicer UI

### MCP Tools (`server.py`)
- `list_camera_sources()` — List available `surface_image` camera sources (`bambu_lan`, `http` redacted, `usb`, `file`).
- `generate_calibration_job(...)` — Build & slice Flow Ratio, Pressure Advance, or combined `.gcode.3mf` + calibration layout manifest.
- `analyze_calibration_capture(...)` — Capture (or load `image_path`), perspective-rectify, compute CV scores for every chip/chevron, emit diagnostic contact sheet, and return ranked recommendations + VLM verification prompt.
- `apply_calibration_result(...)` — Preview (`dry_run=True`) or apply (`user_confirmed=True`) calibrated `filament_flow_ratio` and `pressure_advance` (+ `enable_pressure_advance`) to a user filament preset (or clone from system preset), merge spool `calibration.by_nozzle[nozzle]` provenance, and append `ledger/calibrations.jsonl`.

### CLI Commands (`cli.py`)
- `vibe-printing calibrate cameras`
- `vibe-printing calibrate generate ...`
- `vibe-printing calibrate analyze ...`
- `vibe-printing calibrate apply ...` (supports `--dry-run`, `--yes`, `--disable-pa`, `--new-preset`, `--spool-id`)

### Slicer UI (`ui/`)
- Dedicated **Calibrate** tab in the inspector pane allowing users to generate a Flow / PA / Combined calibration plate for the currently selected filament/machine/process, preview the 3D plate & toolpath immediately in the viewport, run capture + analysis, and review diff (`dry_run=True`) before confirming & applying calibrated `flow_ratio` & `pressure_advance` values.
