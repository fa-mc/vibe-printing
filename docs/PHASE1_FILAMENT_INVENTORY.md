# Phase 1 Technical Design: Filament Inventory & Health

> **Target:** `vibe-printing` Phase 1 — local spool inventory (`inventory/spools.json`), Bambu AMS binding & humidity sync, pre-print filament sufficiency guards, idempotent post-print gram deduction, hygroscopic drying advisories inside `analyze_model` & `slice_model`, and an optional zero-dependency **Spoolman** sync adapter.
>
> *Status: Independently reviewed & revised — all 9 review blockers and future-compatibility refinements incorporated.*

---

## 1. Goals & Non-Goals

### Goals
1. **Zero-setup local spool inventory** stored as clean, diff-friendly (`sort_keys=True`), Gist-sync-compatible JSON (`inventory/spools.json`) with JSON Schema (`schemas/spools.schema.json`) and cross-process file locking (Windows + POSIX).
2. **Bambu AMS integration (P1S / X1 / A1 reference)** without breaking offline/non-AMS users:
   - Bind/unbind spools to `(ams_unit, ams_slot)` or `external` (`tray_index = 254`), enforcing at most one active spool per `(printer_id, tray_index)`.
   - Two-pass reconciliation against live AMS telemetry (`tray_uuid` RFID, `tray_type`, `tray_color`, `remain`, unit `humidity` index, `humidity_raw` RH%, `temp`).
3. **Pre-print sufficiency guard:**
   - Parse accurate single- and multi-filament grams from `.gcode.3mf` (`plate 1` XML + G-code multi-value fallback), never double-counting flush/purge waste.
   - Hard-block `start_print` *before FTPS upload* only when an explicitly matched or tray-bound spool lacks enough remaining grams (unless `allow_low_filament=True`); warn non-blockingly on preset fallbacks, tight margins, multi-filament unmapped jobs, or wet filament in both `start_print` and `send_to_bambu_connect`.
4. **Idempotent post-print auto-deduction:**
   - Lazily resolve active AMS tray during `monitor_check` (not just `start_monitor`, when `tray_now == 255`), guard against stale `FINISH`/`IDLE` false deductions via `saw_active_state`, use Bambu `task_id`/`subtask_id` when available for restart-safe deduplication, skip ambiguous multi-filament auto-deductions safely, and handle terminal teardown in both `monitor_check` and `stop_monitor`.
5. **Hygroscopic & drying lifecycle advisories:**
   - Exposure-banking moisture model (`accumulated_exposure_ratio`, reset only on drying) per material family (`PLA`, `PETG`, `TPU`, `ABS_ASA`, `NYLON`, `PC`, `PVA`) surfaced in **both** `advisor.analyze_model` and `slicer.slice_model`.
6. **Optional Spoolman adapter** built on Python stdlib `urllib.request` (no new mandatory dependencies), with URL scheme validation, nullable/inherited field handling, conflict-checked push/pull, and graceful offline fallback.

### Non-Goals (Deferred to Later Phases)
- GitHub Gist CLI sync engine (Phase 0 / standalone sync PR; Phase 1 keeps `inventory/spools.json` flat-sync friendly and secret-free).
- Automatic vision/sensor flow-rate calibration (Phase 2/3; Phase 1 reserves future-proof `calibration.by_nozzle` provenance).
- Multi-printer `PrinterDriver` refactor (Phase 3; Phase 1 reserves `location.printer_id` and extends `bambu_lan.summarize_ams` compatibly).

---

## 2. Configuration & Cross-Process Persistence (`config.py`, `inventory.py`)

### `Settings` Extensions (`config.py` — 100% backwards-compatible)
Append optional fields at the end of frozen dataclass `Settings` so direct `Settings(...)` constructors in existing tests keep working:
- `data_dir: Path | None = None`
- `inventory_path: Path | None = None`
- `spoolman_url: str = ""`

In `Settings.__post_init__` (using `object.__setattr__`):
- If `data_dir is None`: default to `workspace_root`.
- If `inventory_path is None`: default to `data_dir / "inventory" / "spools.json"`.

In `load_settings(workspace_root=None)`:
- When an explicit `workspace_root` is passed, do **not** load `Path.cwd() / ".env"` (prevents test suites from leaking developer `.env` paths/URLs into `tmp_path` tests).
- `data_dir`: `VIBE_PRINTING_DATA_DIR` if set, else `ws`.
- `presets_dir`: if `VIBE_PRINTING_PRESETS_DIR` is set use it; else if `VIBE_PRINTING_DATA_DIR` is set prefer `data_dir / "presets"` if it exists else `data_dir / "profiles"` (never silently falling back into the code repo); else `ws / "presets"` if it exists else `ws / "profiles"`.
- `inventory_path`: `VIBE_PRINTING_INVENTORY_PATH` if set, else `data_dir / "inventory" / "spools.json"`.
- `spoolman_url`: `SPOOLMAN_URL` env var (default `""`).

### Cross-Process Safe File I/O
- Missing `inventory/spools.json` returns an empty document in memory on read — **never creates directories or files on read-only calls** (`list_spools`, `analyze_model`, `slice_model`).
- All read-modify-write mutations run under:
  1. In-process `threading.RLock()` + cross-process lock file (`.spools.lock` in `inventory_path.parent`, locked via `msvcrt.locking` on Windows / `fcntl.flock` on POSIX with bounded retry).
  2. Unique temporary file in `inventory_path.parent` (`tempfile.NamedTemporaryFile(dir=..., prefix=".spools.", suffix=".tmp", delete=False)`), written with `json.dumps(..., indent=2, sort_keys=True) + "\n"`, flushed & `fsync`ed, then swapped via `os.replace` with short retry on Windows `PermissionError`.

---

## 3. Data Schema (`schemas/spools.schema.json`)

Top-level document:
```json
{
  "schema_version": "1.0",
  "spools": [
    {
      "brand": "Polymaker",
      "calibration": {
        "by_nozzle": {
          "0.4": {
            "calibrated_at": null,
            "confidence": null,
            "filament_shrink": null,
            "flow_ratio": null,
            "max_volumetric_speed": null,
            "pressure_advance": null,
            "sensor": null
          }
        }
      },
      "color_hex": "#1B5EBF",
      "color_name": "Blue",
      "created_at": "2026-12-10T00:00:00Z",
      "density_g_cm3": 1.27,
      "diameter_mm": 1.75,
      "empty_spool_weight_g": 140.0,
      "external_refs": {
        "spoolman_id": null,
        "spoolman_last_synced_remaining_g": null
      },
      "filament_preset": "PolyLite PETG - Blue",
      "initial_weight_g": 1000.0,
      "location": {
        "ams_slot": 1,
        "ams_unit": 1,
        "kind": "ams",
        "label": "AMS 1 Slot 1",
        "printer_id": null,
        "tray_index": 0
      },
      "lot_number": null,
      "material_family": "PETG",
      "material_type": "PETG",
      "moisture": {
        "accumulated_exposure_ratio": 0.0,
        "drying_history": [],
        "last_dried_at": "2026-12-12T06:00:00Z",
        "last_dried_hours": 6.0,
        "last_dried_temp_c": 65.0,
        "last_observed_ams_index": 5,
        "last_observed_at": "2026-12-25T18:00:00Z",
        "last_observed_rh_pct": 18.0,
        "last_observed_source": "bambu_ams",
        "last_observed_temp_c": 26.5,
        "last_state_change_at": "2026-12-12T06:00:00Z",
        "opened_at": "2026-12-10T00:00:00Z",
        "storage_env": "ams"
      },
      "name": "PolyLite PETG - Blue #1",
      "notes": "",
      "remaining_g": 642.5,
      "rfid_uid": null,
      "spool_id": "polylite-petg-blue-01",
      "status": "active",
      "updated_at": "2026-12-25T18:00:00Z",
      "usage_log": []
    }
  ],
  "updated_at": "2026-12-25T19:00:00Z"
}
```

### Key Invariants & Validation
1. **Unique `spool_id`:** Auto-generated URL-safe slug (`<brand>-<material>-<color>-NN` or `<name>-NN`) if omitted; validated unique.
2. **Status enum:** `"active" | "empty" | "archived"`. Reaching `0.0 g` via `record_spool_usage` sets `status = "empty"` (updating `remaining_g > 0` restores `"active"` unless explicitly archived).
3. **Unique active tray binding:** Binding a spool to `tray_index` (scoped by `location.printer_id`) automatically displaces any prior active spool on the same `(printer_id, tray_index)` to `location.kind = "shelf"`, `tray_index = None`, `ams_unit = None`, `ams_slot = None`, and transitions its `storage_env` to `"ambient"` (banking accumulated exposure first!). Returns `displaced_spool_id`.
4. **Scale weigh-in validation:**
   - Reject calling `add_spool` / `update_spool` with **both** `gross_weight_g` and `remaining_g`.
   - Reject `gross_weight_g` when `empty_spool_weight_g` is `None`.
   - Compute `remaining_g = max(0.0, round(gross_weight_g - empty_spool_weight_g, 2))` and log a `source="weigh_in"` entry.
   - Explicitly **allow** `remaining_g > initial_weight_g` (e.g., 1015 g manufacturer overfill).
5. **Color & RFID normalization:**
   - Reuse `#RRGGBB` hex normalization across local inputs, Bambu `RRGGBBAA`, and Spoolman `RRGGBB`.
   - All-zero Bambu `tray_uuid` (`"00000000000000000000000000000000"`) or blank strings normalize to `None`.
6. **UTC timestamps:** Shared `_parse_utc(ts)` coerces naive timestamps to UTC and clamps computed `elapsed_hours >= 0.0`.
7. **Single idempotency source:** Scan bounded `usage_log` (capped at 200 entries; preserve `job_id` entries when pruning) — no duplicate `recorded_job_ids` field. `record_spool_usage` validates `grams_used > 0` and finite (`math.isfinite`); `job_id=None` records a non-deduplicated manual entry.

---

## 4. Hygroscopic & Moisture Health Model

### Bambu AMS Polarity (Verified from Real Firmware Payloads)
- `humidity_raw` (`1..100`) = direct Relative Humidity `%` (lower is drier).
- `humidity` (`1..5`) = Bambu dryness/humidity index where **`5` = driest (optimal, ~<20% RH)** and **`1` = wettest (critical, >50% RH)**.

### Material Risk Table
Add `PVA` / `BVOH` mapping to `advisor.normalize_material_family` (`if "PVA" in s or "BVOH" in s: return "PVA"` before `"PA"`):

| Material Family | Risk Tier | Safe Ambient Hours | Safe Dry/AMS Hours | Recommended Drying |
| :--- | :--- | ---: | ---: | :--- |
| `NYLON`, `PVA` | `very_high` | 12 h | 336 h (14 d) | 75 °C for 8 h |
| `TPU` | `high` | 24 h | 504 h (21 d) | 55 °C for 6 h |
| `PC` | `high` | 24 h | 504 h (21 d) | 80 °C for 8 h |
| `PETG` | `moderate_high` | 72 h (3 d) | 1080 h (45 d) | 65 °C for 6 h |
| `ABS_ASA` | `moderate` | 120 h (5 d) | 1440 h (60 d) | 65 °C for 4 h |
| `PLA` | `low` | 336 h (14 d) | 2880 h (120 d) | 50 °C for 4 h |

### Exposure-Banking Evaluation (`evaluate_spool_health(spool, now=...)`)
1. **Sealed spools pause exposure:** If `storage_env == "sealed"`, incremental exposure is `0.0`; total exposure equals `accumulated_exposure_ratio` (which is `0.0` if sealed unopened or freshly dried and vacuum-sealed!).
2. **Budget resolution precedence** (for active exposure since `last_state_change_at`, falling back to latest of `last_dried_at` / `opened_at` / `created_at`):
   - `drybox`: `safe_dry_hours` unless fresh `rh_pct >= 45%` (degrades to `safe_ambient_hours`).
   - `ams` (enclosed): precedence is fresh `rh_pct` (observed within 7 days) → fresh `ams_index` → conservative fallback `0.5 * safe_dry_hours`:
     - `rh_pct <= 30%` or `ams_index in {4, 5}` → `safe_dry_hours`
     - `30% < rh_pct < 45%` or `ams_index == 3` → `0.5 * safe_dry_hours`
     - `rh_pct >= 45%` or `ams_index in {1, 2}` → `safe_ambient_hours`
   - `ams_lite` / `ambient` / `external` / `shelf`: `safe_ambient_hours` (open air!).
3. **No magical drying on relocation:** Whenever `storage_env` changes (e.g., shelf → AMS, AMS → displaced shelf, sealed → loaded) or AMS humidity tier changes, **bank** the elapsed fraction `elapsed_h / old_budget_h` into `accumulated_exposure_ratio` and advance `last_state_change_at = now`. Moving a sealed spool into `ams`/`external` auto-sets `opened_at = now` if `None`. **Only `log_spool_drying`** resets `accumulated_exposure_ratio = 0.0` and sets `last_dried_at = last_state_change_at = now`.
4. **Status thresholds** on `total_ratio = accumulated_exposure_ratio + current_segment_ratio`:
   - `< 0.7` → `"dry"`
   - `0.7 .. < 1.0` → `"watch"`
   - `1.0 .. < 1.5` → `"dry_recommended"`
   - `>= 1.5` → `"wet"`
5. **Immediate wet-environment alert:** For `very_high`/`high`/`moderate_high` families, if fresh (`<= 7 d`) `last_observed_ams_index <= 2` or `last_observed_rh_pct >= 50%` (and spool is not `"sealed"`), floor status at `"dry_recommended"` (or `"wet"` if `>= 60%` or `ams_index == 1`) with an explicit desiccant/environment warning.

### Integration in **Both** `advisor.analyze_model` and `slicer.slice_model`
- Keep `advisor.evaluate_advisories(...)` pure (no disk I/O).
- Add `advisor.evaluate_inventory_advisories(settings, filament_name=..., material_family=...) -> list[Advisory]`, called from **both** `advisor.analyze_model` and `slicer.slice_model`.
- Matching rule: match active spools whose `filament_preset` equals `filament_name` (case-insensitive). Prefer loaded spools (`ams` / `ams_lite` / `external`); if multiple loaded spools share the preset (e.g., AMS auto-refill pair), evaluate the **wettest** loaded match and note how many matching spools exist.
- Emit non-blocking `Advisory(id="filament_moisture_risk", category="material", severity="warning", auto_applicable=False, ...)` when status is `"dry_recommended"` or `"wet"` (`severity="info"` for `PLA` `"dry_recommended"`).
- Silent zero-overhead no-op when `inventory_path` does not exist.

---

## 5. Slicer, Bambu LAN, Start-Print & Monitor Integrations

### 5.1 Multi-Filament Safe `.gcode.3mf` Parsing (`slicer.py` & `monitor_profile.py`)
- Upgrade `slicer._used_filaments(zf)` to parse `<plate>` #1 with `xml.etree.ElementTree` (filtering `used_g > 0`), keeping regex fallback only if XML is malformed.
- Fix G-code weight fallback to sum all comma-separated numbers across `; total filament weight [g] : ...` and `; filament used [g] = ...`.
- `slicer.read_sliced_summary(sliced_file)` adds:
  - `filament_grams`: total grams (already **includes** flush/purge and prime tower waste — never add `flushed_grams` on top!).
  - `per_slot_grams`: dict `{int(slicer_filament_id): float(used_g)}` (1-based slicer IDs, distinct from 0-based Bambu `tray_index`).
  - `is_multi_filament`: `bool(len(per_slot_grams) > 1)`.
  - `flushed_grams`: informational subset parsed from `slice_info.config` / G-code if present, else `0.0`.
- Extend `monitor_profile.extract_job_profile(...)` to also populate `filament_preset` (from `filament_settings_id`), `per_slot_grams`, `is_multi_filament`, and fallback `weight_g` to sum of `<filament used_g>` / G-code header when `<metadata key="weight"/>` is absent.

### 5.2 Enriched `bambu_lan.summarize_ams(state)` & `sync_ams_spools`
- Fix `(p.get("ams") or {}).get("ams") or []` null safety.
- Safely parse stringified numbers (`""`, `"0"`, `"0.0"`), guard AMS HT unit IDs (`>= 128`, reporting `ams_unit = None` and `tray_index = unit_id * 4 + tid` or explicit HT index without colliding with AMS units `1..4`).
- Uniform keys on every AMS and `vt_tray` row: existing keys plus `tray_uuid`, `tray_weight_g`, `tray_diameter_mm`, `ams_humidity_index` (1..5 or `None`), `ams_humidity_rh_pct` (1..100 or `None`), `ams_temp_c` (`float | None`), `ams_dry_time_min` (`int | None`).
- Also expose `task_id` and `subtask_id` on `bambu_lan.summarize_monitor_telemetry` for restart-safe job deduplication!
- **`sync_ams_spools(settings, *, sync_remain=False, unbind_empty=False, dry_run=False)` two-pass reconciliation:**
  1. **Pass 1 (RFID):** Match all trays with non-null `tray_uuid` against tracked spools by `rfid_uid`. If an RFID spool moved to a different tray, re-bind it cleanly and clear its previous slot before Pass 2 runs.
  2. **Pass 2 (Bound slots):** Match remaining non-empty trays by `(printer_id, tray_index)`. Compare materials via `normalize_material_family(...)` and record `mismatched_trays` if families differ (e.g., PLA vs. PETG) rather than silently clobbering.
  3. **Empty trays:** For bound spools whose tray now reads `"(empty)"`, report in `empty_bound_slots` (unbind only if `unbind_empty=True`).
  4. **Untracked trays:** Non-empty trays with no matching spool return in `untracked_trays` with ready-to-add metadata.
  5. **Humidity & Remain updates:** Update `last_observed_ams_index` / `last_observed_rh_pct` / `last_observed_temp_c` (banking exposure if humidity tier changed). Skip rewriting `spools.json` when no meaningful delta occurred (RH delta `< 2%`, same index, `< 1 h` since last write) to keep Gist/git diffs clean. Never overwrite `remaining_g` when `remain_percent in (None, -1)`; only sync RFID `0..100%` when `sync_remain=True` (still reporting `ams_remain_percent` + delta!).

### 5.3 Pre-Print Check (`inventory.check_filament_for_job`)
- Resolve `sliced_file` cleanly (absolute, CWD, or `settings.workspace_root`-relative).
- Resolution priority with explicit provenance:
  - `match_source = "spool_id"` (explicit `spool_id`)
  - `match_source = "tray_binding"` (explicit `tray_index` / `(ams_unit, ams_slot)` bound spool)
  - `match_source = "preset_fallback"` (only when no `tray_index` was specified, or flagged separately; returns `ambiguous_spool_ids` if >1 active spool shares the preset)
  - `match_source = None` (untracked)
- Multi-filament awareness: if `summary["is_multi_filament"]` and only one spool is being checked without `slot_grams_override`, return `is_multi_filament=True` and a clear warning instead of charging 100% of multi-color mass to one spool.
- Safety math: `required_g = filament_grams` (already includes flush/prime waste), `buffered_required_g = required_g + max(min_buffer_g, required_g * buffer_pct)` (default `5%` / `5.0 g` margin).
- **`server.start_print(..., allow_low_filament: bool = False)`:**
  - Runs check **before** FTPS upload (`bambu_lan.start_print`).
  - Hard-blocks (`ValueError`) **only** when `match_source in {"spool_id", "tray_binding"}` and `not is_multi_filament` and `not sufficient` and `not allow_low_filament`.
  - Attaches `"inventory_check"` to the return payload.
- **`server.send_to_bambu_connect(..., spool_id=None, ams_slot=None, ams_unit=1)`:**
  - Attaches non-blocking `"inventory_check"` (never blocks handoff when inventory is empty).

### 5.4 Lifecycle-Safe Auto-Deduction in `monitor.py`
- On `start_monitor(..., spool_id=None, ams_slot=None, ams_unit=1)`:
  - Store `initial_gcode_state`, `saw_active_state = (gstate in ACTIVE_STATES)`, `saw_active_printing = bool(telemetry["is_actively_printing"])`, `max_progress_pct = progress or 0`, `expected_filament_g` (from profile `weight_g` / `read_sliced_summary`), `is_multi_filament`, `tracked_spool_id` (explicit `spool_id` → bound tray → unique matching `filament_preset` if unambiguous), `observed_tray_indices = []`, `bambu_task_id = telemetry.get("task_id")`, `inventory_deducted = False`.
- On every `monitor_check`:
  - Update `saw_active_state`, `saw_active_printing`, `max_progress_pct` (also updated while `PAUSE`d!), `bambu_task_id` (if newly non-zero), and latch `active_tray["tray_index"]` into `observed_tray_indices` whenever `is_actively_printing` is True.
  - Lazily resolve `tracked_spool_id` from the newly observed `tray_index` if `tracked_spool_id is None` and only 1 distinct tray was used!
  - If `len(observed_tray_indices) > 1`, mark `is_multi_filament = True`.
- On terminal deduction (`_maybe_deduct_inventory(settings, state, terminal_state)`):
  - Called on `FINISH`, `IDLE`, and `FAILED` inside `monitor_check`, AND inside `stop_monitor` **only** if live/latest printer state is already terminal (never while actively printing!).
  - Guards:
    1. If `state.get("inventory_deducted")` → no-op.
    2. If `not state.get("saw_active_state")` (e.g., stale `FINISH` or never-started `IDLE`) → skip (`reason="no_active_print_observed"`).
    3. If `state.get("is_multi_filament")` → skip (`reason="multi_filament_manual_deduction_required"`).
    4. If `not tracked_spool_id` or `expected_filament_g <= 0` → skip.
    5. Amount:
       - `FINISH` or (`IDLE` with `max_progress_pct >= 95`) → `expected_filament_g`, `source="monitor_finish"`.
       - `FAILED` with `max_progress_pct > 0` → `round(expected_filament_g * (max_progress_pct / 100.0), 2)`, `source="monitor_failed_partial"`.
       - Otherwise (`IDLE` with low progress) → skip.
    6. `job_id = f"bambu:{task_id}"` if non-zero `bambu_task_id` else `f"monitor:{session_id}"` — idempotent across both duplicate polls and restarted monitor sessions!
    7. Catch all inventory/Spoolman errors cleanly into `warning` so monitor teardown never crashes.

---

## 6. Optional Spoolman Adapter (`spoolman.py`)

Uses Python stdlib `urllib.request` + `json` (`timeout=5.0`, max response `10 MB`, zero extra dependencies):
- **Security & Error Handling:** Validate `urlparse(url).scheme in {"http", "https"}` with non-empty hostname; redact any embedded credentials in URLs before formatting error messages; raise typed `SpoolmanError`.
- **Nullable & Inherited Field Resolution (`GET /api/v1/spool`):**
  - `initial_weight_g`: `spool.initial_weight` → `filament.weight` → `1000.0`.
  - `empty_spool_weight_g`: `spool.spool_weight` → `filament.spool_weight` → `None`.
  - `remaining_g`: `spool.remaining_weight` → `max(0.0, initial - (spool.used_weight or 0.0))`.
  - `brand`: `(filament.vendor or {}).get("name", "")`.
  - `color_hex`: normalize with leading `#`.
- **Conflict-Safe Sync (`sync_with_spoolman(settings, direction="pull", force=False)`):**
  - `pull`: fetches remote spools, creates new local entries or updates weights/metadata on linked spools while **preserving** local `location`, `filament_preset`, `rfid_uid`, `moisture`, and `calibration`. If a linked spool has unsynced local usage entries (`spoolman_synced=False`) and `not force`, reports a conflict instead of silently clobbering!
  - `push`: fetches remote spool first; if remote `remaining_weight` drifted from `spoolman_last_synced_remaining_g` and `not force`, reports a conflict; otherwise sends `PUT /api/v1/spool/{id}/use` (`{"use_weight": grams}`) for unsynced consumption entries (marking `spoolman_synced=True`) or `PATCH /api/v1/spool/{id}` (`{"remaining_weight": remaining_g}`) for scale weigh-ins, and updates `spoolman_last_synced_remaining_g`.
- **Best-effort live write-through:** `record_spool_usage` marks new entries `spoolman_synced=False`, attempts `PUT /use` if `SPOOLMAN_URL` is configured and `spoolman_id` is set, and marks `spoolman_synced=True` on success (or returns a non-fatal warning on failure so `sync_spoolman(direction="push")` can retry later without double-deducting!).

---

## 7. Public Surface (7 Clean MCP Tools + CLI)

To keep the MCP tool surface crisp and avoid tool bloat:

### MCP Tools (`server.py`)
1. `list_spools(material=None, preset=None, status="active", location_kind=None, include_health=True)`
2. `add_spool(...)` (supports `gross_weight_g` / `remaining_g`, `ams_slot` / `ams_unit`, `storage_env`, `rfid_uid`, `lot_number`, etc.)
3. `update_spool(spool_id, ...)` (handles metadata edits, scale weigh-in via `gross_weight_g`, AMS bind via `ams_slot`/`ams_unit`, unbind via `unbind=True` / `location_kind="shelf"|"drybox"`, `storage_env`, and archiving)
4. `sync_ams_spools(sync_remain=False, unbind_empty=False, dry_run=False)`
5. `log_spool_drying(spool_id, temp_c, duration_h, notes="")`
6. `record_spool_usage(spool_id, grams_used, job_name="", job_id=None)`
7. `check_filament_for_job(sliced_file, spool_id=None, ams_slot=None, ams_unit=1)`
8. `sync_spoolman(direction="pull", force=False)`

*(Plus `start_print` and `send_to_bambu_connect` gain automatic pre-print inventory checks, and `analyze_model` + `slice_model` gain automatic moisture advisories.)*

### CLI Subcommand (`vibe-printing spools ...`)
- `spools list`, `spools add`, `spools update`, `spools bind-ams`, `spools unbind`, `spools sync-ams`, `spools dry`, `spools use`, `spools check`, `spools sync-spoolman`.

---

## 8. Test Plan (`tests/test_inventory.py`)

1. **Settings & Isolation:** `Settings(...)` backward-compat constructors, `VIBE_PRINTING_DATA_DIR` precedence, `load_settings(workspace_root=...)` CWD `.env` isolation.
2. **CRUD, Locking & Weigh-In:** Atomic persistence (`sort_keys=True`), cross-process lock helper, slug uniqueness, scale `gross_weight_g` math & validation errors, overfill `remaining_g > initial_weight_g`, zero-side-effect on missing `spools.json`.
3. **AMS Binding & Two-Pass `sync_ams_spools`:** Slot exclusivity & displacement (`storage_env` sync + exposure banking), RFID moved between slots without false mismatch, `remain_percent == -1` safety, empty slot flagging vs. `unbind_empty`, material-family mismatch detection, AMS HT IDs & `ams=None` safety in `bambu_lan.summarize_ams`, no-op write skipping for clean Gist diffs.
4. **Exposure-Banking Moisture Model & Advisories:** Sealed/dried-and-sealed stays `"dry"`, moving wet shelf PETG into AMS does NOT magically dry it, AMS Lite vs. enclosed AMS vs. wet AMS index (`1..2`), `PVA`/`BVOH` mapping, and `filament_moisture_risk` appearing in **both** `advisor.analyze_model` and `slicer.slice_model` (wettest spool wins on duplicate loaded presets).
5. **Multi-Filament `.gcode.3mf` & Pre-Print Guard:** Multi-filament XML + G-code comma sum, flush not double-counted, `start_print` hard-blocking ONLY on `tray_binding`/`spool_id` before FTPS upload (not preset fallback) + `allow_low_filament=True` bypass, and non-blocking `send_to_bambu_connect` warning.
6. **Monitor Auto-Deduction:** Lazy tray resolution from `PRE_PRINT -> RUNNING`, stale `FINISH` zero-deduction guard, mid-print attach, `FINISH` full deduction, `FAILED` partial deduction (including `PAUSE -> FAILED` and `stop_monitor` terminal catch), `bambu:<task_id>` restart-safe idempotency, multi-filament safe skip, and I/O fault isolation.
7. **Spoolman Adapter:** URL scheme validation (rejects `file://`), credential redaction, nullable/inherited field mapping, `pull` preserving local AMS/moisture, drift conflict detection vs. `force=True`, `PUT /use` + `spoolman_synced` idempotency, and offline graceful degradation.
