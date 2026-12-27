"""Local filament spool inventory, AMS binding/sync, hygroscopic health, and pre-print guards."""

from __future__ import annotations

import copy
import json
import math
import os
import re
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from . import advisor, bambu_lan, slicer
from .config import Settings

if os.name == "nt":
    import msvcrt
else:
    import fcntl

SCHEMA_VERSION = "1.0"
MAX_USAGE_LOG_ENTRIES = 200
OBSERVATION_FRESH_HOURS = 168.0  # 7 days
NOISY_WRITE_RH_DELTA_PCT = 2.0
NOISY_WRITE_WINDOW_HOURS = 1.0

VALID_STATUSES = {"active", "empty", "archived"}
VALID_LOCATION_KINDS = {"ams", "ams_lite", "external", "drybox", "shelf", "sealed"}
VALID_STORAGE_ENVS = {"sealed", "drybox", "ams", "ams_lite", "ambient", "external", "shelf"}

HEALTH_STATUS_RANK = {"dry": 0, "watch": 1, "dry_recommended": 2, "wet": 3}

MATERIAL_MOISTURE_PROFILES: dict[str, dict[str, Any]] = {
    "NYLON":   {"risk_tier": "very_high",     "safe_ambient_h": 12.0,  "safe_dry_h": 336.0,  "dry_temp_c": 75, "dry_hours": 8},
    "PVA":     {"risk_tier": "very_high",     "safe_ambient_h": 12.0,  "safe_dry_h": 336.0,  "dry_temp_c": 75, "dry_hours": 8},
    "TPU":     {"risk_tier": "high",          "safe_ambient_h": 24.0,  "safe_dry_h": 504.0,  "dry_temp_c": 55, "dry_hours": 6},
    "PC":      {"risk_tier": "high",          "safe_ambient_h": 24.0,  "safe_dry_h": 504.0,  "dry_temp_c": 80, "dry_hours": 8},
    "PETG":    {"risk_tier": "moderate_high", "safe_ambient_h": 72.0,  "safe_dry_h": 1080.0, "dry_temp_c": 65, "dry_hours": 6},
    "ABS_ASA": {"risk_tier": "moderate",      "safe_ambient_h": 120.0, "safe_dry_h": 1440.0, "dry_temp_c": 65, "dry_hours": 4},
    "PLA":     {"risk_tier": "low",           "safe_ambient_h": 336.0, "safe_dry_h": 2880.0, "dry_temp_c": 50, "dry_hours": 4},
}
DEFAULT_MOISTURE_PROFILE: dict[str, Any] = {
    "risk_tier": "moderate",
    "safe_ambient_h": 120.0,
    "safe_dry_h": 1440.0,
    "dry_temp_c": 60,
    "dry_hours": 6,
}

_PROCESS_LOCK = threading.RLock()
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_VALID_SPOOL_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


# ---------------------------------------------------------------------------
# Timestamp, normalization, and validation helpers
# ---------------------------------------------------------------------------


def _utc_now(now: datetime | str | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        return now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    parsed = _parse_utc(now)
    if parsed is None:
        raise ValueError(f"Invalid UTC timestamp: {now!r}")
    return parsed


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(ts: str | datetime | None) -> datetime | None:
    """Parse an ISO-8601 timestamp, coercing naive timestamps to UTC."""
    if ts is None or ts == "":
        return None
    if isinstance(ts, datetime):
        return ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts.astimezone(timezone.utc)
    s = str(ts).strip()
    if not s:
        return None
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _elapsed_hours(start: datetime | str | None, end: datetime) -> float:
    start_dt = _parse_utc(start)
    if start_dt is None:
        return 0.0
    return max(0.0, (end - start_dt).total_seconds() / 3600.0)


def normalize_color_hex(raw: str | None, *, strict: bool = False) -> str | None:
    """Normalize local '#RRGGBB', Bambu 'RRGGBBAA', or Spoolman 'RRGGBB' into '#RRGGBB'."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    hex_body = s.lstrip("#")
    if len(hex_body) in (6, 8) and all(c in "0123456789abcdefABCDEF" for c in hex_body):
        return "#" + hex_body[:6].upper()
    if strict:
        raise ValueError(f"Invalid hex color {raw!r}; expected #RRGGBB (or RRGGBBAA).")
    return None


def normalize_rfid_uid(raw: str | None) -> str | None:
    """Normalize Bambu tray_uuid / RFID UID, mapping blank or all-zeros to None."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or set(s) == {"0"}:
        return None
    return s.upper()


def _slugify(text: str) -> str:
    return _SLUG_RE.sub("-", text.lower()).strip("-")


def generate_spool_id(
    existing_ids: set[str],
    *,
    brand: str = "",
    material_type: str = "",
    color_name: str = "",
    name: str = "",
) -> str:
    parts = [p for p in (_slugify(brand), _slugify(material_type), _slugify(color_name)) if p]
    if len(parts) >= 2:
        base = "-".join(parts)
    else:
        base = _slugify(name) or "-".join(parts) or "spool"
    base = base[:48].rstrip("-") or "spool"
    n = 1
    while True:
        cand = f"{base}-{n:02d}"
        if cand not in existing_ids:
            return cand
        n += 1


def _validate_finite_nonneg(val: float, field_name: str) -> float:
    f = float(val)
    if not math.isfinite(f) or f < 0.0:
        raise ValueError(f"{field_name} must be a finite number >= 0, got {val!r}")
    return f


def _validate_finite_pos(val: float, field_name: str) -> float:
    f = float(val)
    if not math.isfinite(f) or f <= 0.0:
        raise ValueError(f"{field_name} must be a finite number > 0, got {val!r}")
    return f


def resolve_tray_index(ams_slot: int | None, ams_unit: int = 1) -> int | None:
    if ams_slot is None:
        return None
    if ams_slot == 0:
        return 254
    if 1 <= ams_slot <= 4 and ams_unit >= 1:
        return (ams_unit - 1) * 4 + (ams_slot - 1)
    raise ValueError("ams_slot must be 1-4 (with ams_unit >= 1), or 0 for the external spool.")


def _inventory_path(settings: Settings) -> Path:
    if settings.inventory_path is not None:
        return settings.inventory_path
    dd = settings.data_dir if settings.data_dir is not None else settings.workspace_root
    return dd / "inventory" / "spools.json"


# ---------------------------------------------------------------------------
# Cross-process locking & atomic JSON persistence
# ---------------------------------------------------------------------------


def _empty_doc() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "spools": [],
        "updated_at": None,
    }


@contextmanager
def _inventory_lock(inv_path: Path, *, timeout_s: float = 10.0) -> Iterator[None]:
    """Acquire in-process RLock + cross-process advisory file lock (.spools.lock)."""
    with _PROCESS_LOCK:
        inv_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = inv_path.parent / ".spools.lock"
        fh = open(lock_path, "a+b")
        locked = False
        try:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"0")
                fh.flush()
            deadline = time.monotonic() + timeout_s
            while True:
                try:
                    if os.name == "nt":
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for inventory lock: {lock_path}")
                    time.sleep(0.02)
            yield
        finally:
            if locked:
                try:
                    if os.name == "nt":
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            fh.close()


def load_inventory_readonly(settings: Settings) -> dict[str, Any]:
    """Read spools.json without ever creating directories or files."""
    path = _inventory_path(settings)
    if not path.is_file():
        return _empty_doc()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return _empty_doc()
    data.setdefault("schema_version", SCHEMA_VERSION)
    if not isinstance(data.get("spools"), list):
        data["spools"] = []
    data.setdefault("updated_at", None)
    return data


def _read_doc_unlocked(inv_path: Path) -> dict[str, Any]:
    if not inv_path.is_file():
        return _empty_doc()
    data = json.loads(inv_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return _empty_doc()
    data.setdefault("schema_version", SCHEMA_VERSION)
    if not isinstance(data.get("spools"), list):
        data["spools"] = []
    data.setdefault("updated_at", None)
    return data


def _write_doc_atomic(inv_path: Path, doc: dict[str, Any]) -> None:
    inv_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(doc, indent=2, sort_keys=True) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=inv_path.parent,
            prefix=".spools.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = Path(tf.name)
            tf.write(payload)
            tf.flush()
            os.fsync(tf.fileno())
        last_err: OSError | None = None
        for attempt in range(10):
            try:
                os.replace(tmp_path, inv_path)
                tmp_path = None
                return
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.02 * (attempt + 1))
        if last_err is not None:
            raise last_err
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Exposure-banking hygroscopic health engine (Section 4)
# ---------------------------------------------------------------------------


def _material_profile(material_family: str) -> dict[str, Any]:
    fam = advisor.normalize_material_family(material_family)
    return MATERIAL_MOISTURE_PROFILES.get(fam, DEFAULT_MOISTURE_PROFILE)


def _fresh_observation(moisture: dict[str, Any], now_dt: datetime) -> tuple[bool, float | None, int | None]:
    obs_dt = _parse_utc(moisture.get("last_observed_at"))
    if obs_dt is None:
        return False, None, None
    if _elapsed_hours(obs_dt, now_dt) > OBSERVATION_FRESH_HOURS:
        return False, None, None
    rh_raw = moisture.get("last_observed_rh_pct")
    idx_raw = moisture.get("last_observed_ams_index")
    rh = float(rh_raw) if rh_raw is not None else None
    idx = int(idx_raw) if idx_raw is not None else None
    return True, rh, idx


def _effective_budget_hours(spool: dict[str, Any], now_dt: datetime) -> tuple[float | None, str]:
    mat_fam = advisor.normalize_material_family(spool.get("material_family") or spool.get("material_type"))
    prof = MATERIAL_MOISTURE_PROFILES.get(mat_fam, DEFAULT_MOISTURE_PROFILE)
    moisture = spool.get("moisture") or {}
    env = str(moisture.get("storage_env") or "ambient").lower()

    if env == "sealed":
        return None, "sealed"

    is_fresh, rh, ams_idx = _fresh_observation(moisture, now_dt)

    if env == "drybox":
        if is_fresh and rh is not None and rh >= 45.0:
            return float(prof["safe_ambient_h"]), "drybox_wet"
        return float(prof["safe_dry_h"]), "drybox_dry"

    if env == "ams":
        if is_fresh and rh is not None:
            if rh <= 30.0:
                return float(prof["safe_dry_h"]), "ams_dry"
            if rh < 45.0:
                return 0.5 * float(prof["safe_dry_h"]), "ams_moderate"
            return float(prof["safe_ambient_h"]), "ams_wet"
        if is_fresh and ams_idx is not None:
            if ams_idx in (4, 5):
                return float(prof["safe_dry_h"]), "ams_dry"
            if ams_idx == 3:
                return 0.5 * float(prof["safe_dry_h"]), "ams_moderate"
            return float(prof["safe_ambient_h"]), "ams_wet"
        return 0.5 * float(prof["safe_dry_h"]), "ams_unknown"

    # ams_lite, ambient, external, shelf -> open air!
    return float(prof["safe_ambient_h"]), "ambient"


def _exposure_start_dt(spool: dict[str, Any]) -> datetime | None:
    moisture = spool.get("moisture") or {}
    state_dt = _parse_utc(moisture.get("last_state_change_at"))
    if state_dt is not None:
        return state_dt
    candidates = [
        _parse_utc(moisture.get("last_dried_at")),
        _parse_utc(moisture.get("opened_at")),
        _parse_utc(spool.get("created_at")),
    ]
    valid = [dt for dt in candidates if dt is not None]
    return max(valid) if valid else None


def _bank_exposure(spool: dict[str, Any], now_dt: datetime) -> float:
    """Bank current segment exposure into accumulated_exposure_ratio before a state change."""
    moisture = spool.setdefault("moisture", {})
    budget_h, _ = _effective_budget_hours(spool, now_dt)
    acc = float(moisture.get("accumulated_exposure_ratio") or 0.0)
    if budget_h is not None and budget_h > 0.0:
        start_dt = _exposure_start_dt(spool)
        elapsed_h = _elapsed_hours(start_dt, now_dt)
        acc = round(acc + (elapsed_h / budget_h), 6)
    moisture["accumulated_exposure_ratio"] = acc
    moisture["last_state_change_at"] = _format_utc(now_dt)
    return acc


def evaluate_spool_health(spool: dict[str, Any], *, now: datetime | str | None = None) -> dict[str, Any]:
    """Evaluate hygroscopic moisture risk using the exposure-banking model."""
    now_dt = _utc_now(now)
    mat_fam = advisor.normalize_material_family(spool.get("material_family") or spool.get("material_type"))
    prof = MATERIAL_MOISTURE_PROFILES.get(mat_fam, DEFAULT_MOISTURE_PROFILE)
    moisture = spool.get("moisture") or {}
    env = str(moisture.get("storage_env") or "ambient").lower()

    acc = float(moisture.get("accumulated_exposure_ratio") or 0.0)
    budget_h, env_tier = _effective_budget_hours(spool, now_dt)
    if budget_h is None:
        segment_h = 0.0
        current_ratio = 0.0
    else:
        segment_h = _elapsed_hours(_exposure_start_dt(spool), now_dt)
        current_ratio = segment_h / budget_h if budget_h > 0 else 0.0

    total_ratio = round(acc + current_ratio, 4)
    if total_ratio < 0.7:
        status = "dry"
    elif total_ratio < 1.0:
        status = "watch"
    elif total_ratio < 1.5:
        status = "dry_recommended"
    else:
        status = "wet"

    # Immediate wet-environment override for hygroscopic materials when not sealed.
    wet_env_alert = False
    wet_env_warning: str | None = None
    is_fresh, rh, ams_idx = _fresh_observation(moisture, now_dt)
    if env != "sealed" and prof["risk_tier"] in {"very_high", "high", "moderate_high"} and is_fresh:
        if (ams_idx is not None and ams_idx <= 2) or (rh is not None and rh >= 50.0):
            wet_env_alert = True
            floor = "dry_recommended"
            if (rh is not None and rh >= 60.0) or (ams_idx is not None and ams_idx == 1):
                floor = "wet"
            if HEALTH_STATUS_RANK[floor] > HEALTH_STATUS_RANK[status]:
                status = floor
            parts = []
            if rh is not None:
                parts.append(f"RH {rh:.0f}%")
            if ams_idx is not None:
                parts.append(f"AMS humidity index {ams_idx}/5")
            wet_env_warning = (
                f"Wet storage environment detected ({', '.join(parts)}) for hygroscopic {mat_fam}; "
                "refresh desiccant and dry spool before printing."
            )

    return {
        "status": status,
        "material_family": mat_fam,
        "risk_tier": prof["risk_tier"],
        "storage_env": env,
        "env_tier": env_tier,
        "exposure_ratio": total_ratio,
        "accumulated_exposure_ratio": round(acc, 4),
        "current_segment_hours": round(segment_h, 2),
        "effective_budget_hours": budget_h,
        "wet_environment_alert": wet_env_alert,
        "environment_warning": wet_env_warning,
        "recommended_drying": {
            "temp_c": prof["dry_temp_c"],
            "hours": prof["dry_hours"],
        },
        "needs_drying": status in {"dry_recommended", "wet"},
    }


# ---------------------------------------------------------------------------
# Location, displacement & usage-log helpers
# ---------------------------------------------------------------------------


def _build_location(
    *,
    kind: str,
    ams_unit: int | None = None,
    ams_slot: int | None = None,
    tray_index: int | None = None,
    printer_id: str | None = None,
    label: str | None = None,
) -> dict[str, Any]:
    if kind not in VALID_LOCATION_KINDS:
        raise ValueError(f"location_kind must be one of {sorted(VALID_LOCATION_KINDS)}, got {kind!r}")
    if kind in ("ams", "ams_lite"):
        if tray_index is None:
            tray_index = resolve_tray_index(ams_slot, ams_unit or 1)
        default_lbl = f"{'AMS Lite' if kind == 'ams_lite' else 'AMS'} {ams_unit or 1} Slot {ams_slot}"
        return {
            "ams_slot": ams_slot,
            "ams_unit": ams_unit,
            "kind": kind,
            "label": label or default_lbl,
            "printer_id": printer_id,
            "tray_index": tray_index,
        }
    if kind == "external":
        return {
            "ams_slot": None,
            "ams_unit": None,
            "kind": "external",
            "label": label or "External Spool",
            "printer_id": printer_id,
            "tray_index": 254,
        }
    default_labels = {"shelf": "Shelf", "drybox": "Drybox", "sealed": "Sealed"}
    return {
        "ams_slot": None,
        "ams_unit": None,
        "kind": kind,
        "label": label or default_labels.get(kind, kind.title()),
        "printer_id": None,
        "tray_index": None,
    }


def _default_storage_env_for_location(kind: str) -> str:
    return {
        "ams": "ams",
        "ams_lite": "ams_lite",
        "external": "external",
        "drybox": "drybox",
        "shelf": "ambient",
        "sealed": "sealed",
    }.get(kind, "ambient")


def _clear_observed_environment(spool: dict[str, Any]) -> None:
    moisture = spool.setdefault("moisture", {})
    moisture["last_observed_ams_index"] = None
    moisture["last_observed_rh_pct"] = None
    moisture["last_observed_temp_c"] = None
    moisture["last_observed_at"] = None
    moisture["last_observed_source"] = None


def _transition_storage_env(spool: dict[str, Any], new_env: str, now_dt: datetime) -> None:
    if new_env not in VALID_STORAGE_ENVS:
        raise ValueError(f"storage_env must be one of {sorted(VALID_STORAGE_ENVS)}, got {new_env!r}")
    moisture = spool.setdefault("moisture", {})
    old_env = str(moisture.get("storage_env") or "ambient").lower()
    if old_env != new_env:
        _bank_exposure(spool, now_dt)
        _clear_observed_environment(spool)
        moisture["storage_env"] = new_env
        if old_env == "sealed" and new_env != "sealed" and moisture.get("opened_at") is None:
            moisture["opened_at"] = _format_utc(now_dt)


def _displace_tray(
    doc: dict[str, Any],
    *,
    tray_index: int,
    printer_id: str | None,
    exclude_spool_ids: set[str],
    now_dt: datetime,
) -> str | None:
    now_str = _format_utc(now_dt)
    displaced_id: str | None = None
    for other in doc["spools"]:
        sid = other.get("spool_id")
        if sid in exclude_spool_ids or other.get("status") == "archived":
            continue
        loc = other.get("location") or {}
        if loc.get("tray_index") == tray_index and _spool_printer_matches(loc.get("printer_id"), printer_id):
            _transition_storage_env(other, "ambient", now_dt)
            other["location"] = _build_location(kind="shelf")
            other["updated_at"] = now_str
            displaced_id = sid
    return displaced_id


def _append_usage_entry(spool: dict[str, Any], entry: dict[str, Any]) -> None:
    log = spool.setdefault("usage_log", [])
    log.append(entry)
    if len(log) <= MAX_USAGE_LOG_ENTRIES:
        return
    # Prune oldest non-job_id entries first to preserve job_id idempotency history.
    excess = len(log) - MAX_USAGE_LOG_ENTRIES
    kept: list[dict[str, Any]] = []
    dropped = 0
    for item in log:
        if dropped < excess and item.get("job_id") is None:
            dropped += 1
            continue
        kept.append(item)
    if len(kept) > MAX_USAGE_LOG_ENTRIES:
        kept = kept[-MAX_USAGE_LOG_ENTRIES:]
    spool["usage_log"] = kept


def _find_spool(doc: dict[str, Any], spool_id: str) -> dict[str, Any]:
    for sp in doc["spools"]:
        if sp.get("spool_id") == spool_id:
            return sp
    raise ValueError(f"Spool not found: {spool_id!r}")


def _spool_printer_matches(loc_printer_id: str | None, current_printer_id: str | None) -> bool:
    return loc_printer_id == current_printer_id or loc_printer_id is None or current_printer_id is None


def find_spool_by_tray(settings: Settings, tray_index: int) -> dict[str, Any] | None:
    """Read-only lookup for an active spool bound to *tray_index*."""
    doc = load_inventory_readonly(settings)
    cur_pid = settings.printer_serial or None
    exact: dict[str, Any] | None = None
    fallback: dict[str, Any] | None = None
    for sp in doc["spools"]:
        if sp.get("status") != "active":
            continue
        loc = sp.get("location") or {}
        if loc.get("tray_index") != tray_index:
            continue
        if loc.get("printer_id") == cur_pid:
            exact = sp
            break
        if _spool_printer_matches(loc.get("printer_id"), cur_pid) and fallback is None:
            fallback = sp
    hit = exact or fallback
    return copy.deepcopy(hit) if hit is not None else None


def find_spools_by_preset(settings: Settings, filament_preset: str) -> list[dict[str, Any]]:
    """Read-only lookup for active spools matching *filament_preset* (case-insensitive)."""
    target = (filament_preset or "").strip().lower()
    if not target:
        return []
    doc = load_inventory_readonly(settings)
    return [
        copy.deepcopy(sp)
        for sp in doc["spools"]
        if sp.get("status") == "active" and (sp.get("filament_preset") or "").strip().lower() == target
    ]


# ---------------------------------------------------------------------------
# Spool CRUD
# ---------------------------------------------------------------------------


def list_spools(
    settings: Settings,
    *,
    material: str | None = None,
    preset: str | None = None,
    status: str | None = "active",
    location_kind: str | None = None,
    include_health: bool = True,
    now: datetime | str | None = None,
) -> list[dict[str, Any]]:
    """List spools from local inventory without creating files if missing."""
    doc = load_inventory_readonly(settings)
    mat_filter = advisor.normalize_material_family(material) if material else None
    preset_filter = preset.strip().lower() if preset else None
    status_filter = status.strip().lower() if status and status.strip().lower() != "all" else None
    loc_filter = location_kind.strip().lower() if location_kind else None

    out: list[dict[str, Any]] = []
    for sp in doc["spools"]:
        if status_filter and str(sp.get("status") or "").lower() != status_filter:
            continue
        if mat_filter:
            sp_fam = advisor.normalize_material_family(sp.get("material_family") or sp.get("material_type"))
            if sp_fam != mat_filter and mat_filter not in str(sp.get("material_type") or "").upper():
                continue
        if preset_filter and (sp.get("filament_preset") or "").strip().lower() != preset_filter:
            continue
        if loc_filter and str((sp.get("location") or {}).get("kind") or "").lower() != loc_filter:
            continue
        item = copy.deepcopy(sp)
        if include_health:
            item["health"] = evaluate_spool_health(item, now=now)
        out.append(item)
    return out


def get_spool(
    settings: Settings,
    spool_id: str,
    *,
    include_health: bool = True,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """Fetch a single spool by spool_id (read-only)."""
    doc = load_inventory_readonly(settings)
    sp = copy.deepcopy(_find_spool(doc, spool_id))
    if include_health:
        sp["health"] = evaluate_spool_health(sp, now=now)
    return sp


def add_spool(
    settings: Settings,
    *,
    name: str,
    material_type: str,
    brand: str = "",
    color_name: str = "",
    color_hex: str | None = None,
    diameter_mm: float = 1.75,
    density_g_cm3: float | None = None,
    initial_weight_g: float = 1000.0,
    empty_spool_weight_g: float | None = None,
    remaining_g: float | None = None,
    gross_weight_g: float | None = None,
    filament_preset: str | None = None,
    ams_slot: int | None = None,
    ams_unit: int = 1,
    location_kind: str | None = None,
    location_label: str | None = None,
    storage_env: str | None = None,
    rfid_uid: str | None = None,
    lot_number: str | None = None,
    notes: str = "",
    spool_id: str | None = None,
    spoolman_id: int | None = None,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """Add a new filament spool to local inventory."""
    if not name or not name.strip():
        raise ValueError("name is required.")
    if not material_type or not material_type.strip():
        raise ValueError("material_type is required.")
    if gross_weight_g is not None and remaining_g is not None:
        raise ValueError("Specify either gross_weight_g or remaining_g, not both.")

    init_g = round(_validate_finite_nonneg(initial_weight_g, "initial_weight_g"), 2)
    diam = _validate_finite_pos(diameter_mm, "diameter_mm")
    dens = _validate_finite_pos(density_g_cm3, "density_g_cm3") if density_g_cm3 is not None else None
    tare_g = round(_validate_finite_nonneg(empty_spool_weight_g, "empty_spool_weight_g"), 2) if empty_spool_weight_g is not None else None

    weigh_in_entry: dict[str, Any] | None = None
    now_dt = _utc_now(now)
    now_str = _format_utc(now_dt)

    if gross_weight_g is not None:
        if tare_g is None:
            raise ValueError("empty_spool_weight_g is required when providing gross_weight_g.")
        gross_g = _validate_finite_nonneg(gross_weight_g, "gross_weight_g")
        rem_g = max(0.0, round(gross_g - tare_g, 2))
        weigh_in_entry = {
            "ts": now_str,
            "grams_used": 0.0,
            "source": "weigh_in",
            "job_name": "",
            "job_id": None,
            "remaining_after_g": rem_g,
            "spoolman_synced": False,
            "notes": f"Initial scale weigh-in (gross {gross_g}g - tare {tare_g}g)",
        }
    elif remaining_g is not None:
        rem_g = round(_validate_finite_nonneg(remaining_g, "remaining_g"), 2)
    else:
        rem_g = init_g

    norm_color = normalize_color_hex(color_hex, strict=True)
    norm_rfid = normalize_rfid_uid(rfid_uid)
    mat_fam = advisor.normalize_material_family(material_type)
    printer_id = settings.printer_serial or None

    if location_kind is not None and location_kind not in VALID_LOCATION_KINDS:
        raise ValueError(f"location_kind must be one of {sorted(VALID_LOCATION_KINDS)}, got {location_kind!r}")
    if location_kind == "external" and ams_slot is None:
        ams_slot = 0
    if location_kind in {"ams", "ams_lite"} and ams_slot is None:
        raise ValueError(f"ams_slot is required when location_kind={location_kind!r}.")

    # Resolve location and storage_env consistently.
    tray_idx = resolve_tray_index(ams_slot, ams_unit)
    if tray_idx is not None:
        if tray_idx == 254:
            loc_kind = "external"
            eff_env = storage_env or "external"
            loc = _build_location(kind="external", printer_id=printer_id, label=location_label)
        else:
            loc_kind = "ams_lite" if (location_kind == "ams_lite" or storage_env == "ams_lite") else "ams"
            eff_env = storage_env or loc_kind
            loc = _build_location(
                kind=loc_kind,
                ams_unit=ams_unit,
                ams_slot=ams_slot,
                tray_index=tray_idx,
                printer_id=printer_id,
                label=location_label,
            )
    else:
        if location_kind is not None:
            loc_kind = location_kind
        elif storage_env == "sealed":
            loc_kind = "sealed"
        elif storage_env == "drybox":
            loc_kind = "drybox"
        else:
            loc_kind = "shelf"
        eff_env = storage_env or _default_storage_env_for_location(loc_kind)
        loc = _build_location(kind=loc_kind, label=location_label)

    if eff_env not in VALID_STORAGE_ENVS:
        raise ValueError(f"storage_env must be one of {sorted(VALID_STORAGE_ENVS)}, got {eff_env!r}")

    status = "empty" if rem_g <= 0.0 else "active"
    opened_at = None if eff_env == "sealed" else now_str

    inv_path = _inventory_path(settings)
    with _inventory_lock(inv_path):
        doc = _read_doc_unlocked(inv_path)
        existing_ids = {str(s.get("spool_id")) for s in doc["spools"]}
        if spool_id is not None:
            sid = spool_id.strip().lower()
            if not _VALID_SPOOL_ID_RE.match(sid):
                raise ValueError(f"Invalid spool_id slug {spool_id!r}; use lowercase letters, digits, and hyphens.")
            if sid in existing_ids:
                raise ValueError(f"Spool with spool_id {sid!r} already exists.")
        else:
            sid = generate_spool_id(
                existing_ids,
                brand=brand,
                material_type=material_type,
                color_name=color_name,
                name=name,
            )

        displaced_id: str | None = None
        if tray_idx is not None and status != "archived":
            displaced_id = _displace_tray(
                doc,
                tray_index=tray_idx,
                printer_id=printer_id,
                exclude_spool_ids={sid},
                now_dt=now_dt,
            )

        spool: dict[str, Any] = {
            "brand": brand.strip(),
            "calibration": {"by_nozzle": {}},
            "color_hex": norm_color,
            "color_name": color_name.strip(),
            "created_at": now_str,
            "density_g_cm3": dens,
            "diameter_mm": diam,
            "empty_spool_weight_g": tare_g,
            "external_refs": {
                "spoolman_id": int(spoolman_id) if spoolman_id is not None else None,
                "spoolman_last_synced_remaining_g": None,
            },
            "filament_preset": filament_preset.strip() if (filament_preset and filament_preset.strip()) else None,
            "initial_weight_g": init_g,
            "location": loc,
            "lot_number": lot_number.strip() if (lot_number and lot_number.strip()) else None,
            "material_family": mat_fam,
            "material_type": material_type.strip(),
            "moisture": {
                "accumulated_exposure_ratio": 0.0,
                "drying_history": [],
                "last_dried_at": None,
                "last_dried_hours": None,
                "last_dried_temp_c": None,
                "last_observed_ams_index": None,
                "last_observed_at": None,
                "last_observed_rh_pct": None,
                "last_observed_source": None,
                "last_observed_temp_c": None,
                "last_state_change_at": now_str,
                "opened_at": opened_at,
                "storage_env": eff_env,
            },
            "name": name.strip(),
            "notes": notes,
            "remaining_g": rem_g,
            "rfid_uid": norm_rfid,
            "spool_id": sid,
            "status": status,
            "updated_at": now_str,
            "usage_log": [weigh_in_entry] if weigh_in_entry else [],
        }

        doc["spools"].append(spool)
        doc["updated_at"] = now_str
        _write_doc_atomic(inv_path, doc)

    spool_copy = copy.deepcopy(spool)
    return {
        "spool_id": sid,
        "spool": spool_copy,
        "health": evaluate_spool_health(spool_copy, now=now_dt),
        "displaced_spool_id": displaced_id,
    }


def update_spool(
    settings: Settings,
    spool_id: str,
    *,
    name: str | None = None,
    brand: str | None = None,
    material_type: str | None = None,
    color_name: str | None = None,
    color_hex: str | None = None,
    diameter_mm: float | None = None,
    density_g_cm3: float | None = None,
    initial_weight_g: float | None = None,
    empty_spool_weight_g: float | None = None,
    remaining_g: float | None = None,
    gross_weight_g: float | None = None,
    filament_preset: str | None = None,
    rfid_uid: str | None = None,
    lot_number: str | None = None,
    status: str | None = None,
    notes: str | None = None,
    ams_slot: int | None = None,
    ams_unit: int = 1,
    unbind: bool = False,
    location_kind: str | None = None,
    location_label: str | None = None,
    storage_env: str | None = None,
    calibration: dict[str, Any] | None = None,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """Update spool metadata, weigh-in remaining mass, bind/unbind AMS, or change storage environment."""
    if gross_weight_g is not None and remaining_g is not None:
        raise ValueError("Specify either gross_weight_g or remaining_g, not both.")
    if unbind and ams_slot is not None:
        raise ValueError("Specify either unbind=True or ams_slot, not both.")
    if status is not None and status not in VALID_STATUSES:
        raise ValueError(f"status must be one of {sorted(VALID_STATUSES)}, got {status!r}")
    if location_kind is not None and location_kind not in VALID_LOCATION_KINDS:
        raise ValueError(f"location_kind must be one of {sorted(VALID_LOCATION_KINDS)}, got {location_kind!r}")
    if location_kind == "external" and ams_slot is None and not unbind:
        ams_slot = 0

    now_dt = _utc_now(now)
    now_str = _format_utc(now_dt)
    printer_id = settings.printer_serial or None
    inv_path = _inventory_path(settings)

    with _inventory_lock(inv_path):
        doc = _read_doc_unlocked(inv_path)
        spool = _find_spool(doc, spool_id)

        if name is not None:
            if not name.strip():
                raise ValueError("name cannot be empty.")
            spool["name"] = name.strip()
        if brand is not None:
            spool["brand"] = brand.strip()
        if material_type is not None:
            if not material_type.strip():
                raise ValueError("material_type cannot be empty.")
            spool["material_type"] = material_type.strip()
            spool["material_family"] = advisor.normalize_material_family(material_type)
        if color_name is not None:
            spool["color_name"] = color_name.strip()
        if color_hex is not None:
            spool["color_hex"] = normalize_color_hex(color_hex, strict=bool(color_hex.strip()))
        if diameter_mm is not None:
            spool["diameter_mm"] = _validate_finite_pos(diameter_mm, "diameter_mm")
        if density_g_cm3 is not None:
            spool["density_g_cm3"] = _validate_finite_pos(density_g_cm3, "density_g_cm3")
        if initial_weight_g is not None:
            spool["initial_weight_g"] = round(_validate_finite_nonneg(initial_weight_g, "initial_weight_g"), 2)
        if empty_spool_weight_g is not None:
            spool["empty_spool_weight_g"] = round(_validate_finite_nonneg(empty_spool_weight_g, "empty_spool_weight_g"), 2)
        if filament_preset is not None:
            spool["filament_preset"] = filament_preset.strip() or None
        if rfid_uid is not None:
            spool["rfid_uid"] = normalize_rfid_uid(rfid_uid)
        if lot_number is not None:
            spool["lot_number"] = lot_number.strip() or None
        if notes is not None:
            spool["notes"] = notes
        if calibration is not None:
            if not isinstance(spool.get("calibration"), dict):
                spool["calibration"] = {"by_nozzle": {}}
            cal = spool["calibration"]
            for k, v in calibration.items():
                if k == "by_nozzle" and isinstance(v, dict):
                    if not isinstance(cal.get("by_nozzle"), dict):
                        cal["by_nozzle"] = {}
                    by_nozzle = cal["by_nozzle"]
                    for nozzle_key, entry in v.items():
                        if isinstance(entry, dict) and isinstance(by_nozzle.get(nozzle_key), dict):
                            by_nozzle[nozzle_key].update(copy.deepcopy(entry))
                        else:
                            by_nozzle[nozzle_key] = copy.deepcopy(entry)
                else:
                    cal[k] = copy.deepcopy(v)

        # Scale weigh-in or direct remaining_g update
        if gross_weight_g is not None:
            tare = spool.get("empty_spool_weight_g")
            if tare is None:
                raise ValueError("empty_spool_weight_g is required when updating with gross_weight_g.")
            gross_g = _validate_finite_nonneg(gross_weight_g, "gross_weight_g")
            old_rem = float(spool.get("remaining_g") or 0.0)
            new_rem = max(0.0, round(gross_g - float(tare), 2))
            spool["remaining_g"] = new_rem
            delta_used = round(max(0.0, old_rem - new_rem), 2)
            _append_usage_entry(
                spool,
                {
                    "ts": now_str,
                    "grams_used": delta_used,
                    "source": "weigh_in",
                    "job_name": "",
                    "job_id": None,
                    "remaining_after_g": new_rem,
                    "spoolman_synced": False,
                    "notes": f"Scale weigh-in (gross {gross_g}g - tare {tare}g)",
                },
            )
            if new_rem > 0.0 and spool.get("status") == "empty" and status is None:
                spool["status"] = "active"
        elif remaining_g is not None:
            new_rem = round(_validate_finite_nonneg(remaining_g, "remaining_g"), 2)
            spool["remaining_g"] = new_rem
            if new_rem > 0.0 and spool.get("status") == "empty" and status is None:
                spool["status"] = "active"

        if status is not None:
            spool["status"] = status

        displaced_id: str | None = None
        if ams_slot is not None:
            tray_idx = resolve_tray_index(ams_slot, ams_unit)
            assert tray_idx is not None
            old_loc = copy.deepcopy(spool.get("location") or {})
            if tray_idx == 254:
                new_loc_kind = "external"
                new_env = storage_env or "external"
                spool["location"] = _build_location(kind="external", printer_id=printer_id, label=location_label)
            else:
                new_loc_kind = "ams_lite" if (location_kind == "ams_lite" or storage_env == "ams_lite") else "ams"
                new_env = storage_env or new_loc_kind
                spool["location"] = _build_location(
                    kind=new_loc_kind,
                    ams_unit=ams_unit,
                    ams_slot=ams_slot,
                    tray_index=tray_idx,
                    printer_id=printer_id,
                    label=location_label,
                )
            old_env = str((spool.get("moisture") or {}).get("storage_env") or "ambient").lower()
            _transition_storage_env(spool, new_env, now_dt)
            if (
                old_env == new_env == "ams"
                and old_loc.get("ams_unit") is not None
                and old_loc.get("ams_unit") != ams_unit
            ):
                _bank_exposure(spool, now_dt)
                _clear_observed_environment(spool)
            if spool.get("status") != "archived":
                displaced_id = _displace_tray(
                    doc,
                    tray_index=tray_idx,
                    printer_id=printer_id,
                    exclude_spool_ids={spool_id},
                    now_dt=now_dt,
                )
        elif location_kind in {"ams", "ams_lite"}:
            cur_loc = spool.get("location") or {}
            cur_tray = cur_loc.get("tray_index")
            if cur_tray is None or cur_tray == 254:
                raise ValueError(f"ams_slot is required when binding spool to location_kind={location_kind!r}.")
            new_env = storage_env or location_kind
            _transition_storage_env(spool, new_env, now_dt)
            cur_loc["kind"] = location_kind
            if location_label is not None:
                cur_loc["label"] = location_label
        elif unbind or (location_kind in {"shelf", "drybox", "sealed"}):
            target_kind = location_kind or ("drybox" if storage_env == "drybox" else ("sealed" if storage_env == "sealed" else "shelf"))
            if target_kind in {"ams", "ams_lite", "external"}:
                raise ValueError(f"Cannot unbind into location_kind={target_kind!r}; use shelf, drybox, or sealed.")
            new_env = storage_env or _default_storage_env_for_location(target_kind)
            _transition_storage_env(spool, new_env, now_dt)
            spool["location"] = _build_location(kind=target_kind, label=location_label)
        elif storage_env is not None:
            _transition_storage_env(spool, storage_env, now_dt)
            if storage_env == "ams_lite" and (spool.get("location") or {}).get("kind") == "ams":
                spool["location"]["kind"] = "ams_lite"
            elif storage_env == "ams" and (spool.get("location") or {}).get("kind") == "ams_lite":
                spool["location"]["kind"] = "ams"
            if location_label is not None:
                spool.setdefault("location", {})["label"] = location_label
        elif location_label is not None:
            spool.setdefault("location", {})["label"] = location_label

        # If archived, unbind from any tray slot so slot isn't blocked.
        if spool.get("status") == "archived" and (spool.get("location") or {}).get("tray_index") is not None:
            _transition_storage_env(spool, "ambient", now_dt)
            spool["location"] = _build_location(kind="shelf")

        spool["updated_at"] = now_str
        doc["updated_at"] = now_str
        _write_doc_atomic(inv_path, doc)

    spool_copy = copy.deepcopy(spool)
    return {
        "spool_id": spool_id,
        "spool": spool_copy,
        "health": evaluate_spool_health(spool_copy, now=now_dt),
        "displaced_spool_id": displaced_id,
    }


def log_spool_drying(
    settings: Settings,
    spool_id: str,
    temp_c: float,
    duration_h: float,
    *,
    notes: str = "",
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """Record a drying cycle, resetting accumulated exposure ratio to 0.0."""
    t_c = _validate_finite_pos(temp_c, "temp_c")
    dur = _validate_finite_pos(duration_h, "duration_h")
    now_dt = _utc_now(now)
    now_str = _format_utc(now_dt)
    inv_path = _inventory_path(settings)

    with _inventory_lock(inv_path):
        doc = _read_doc_unlocked(inv_path)
        spool = _find_spool(doc, spool_id)
        moisture = spool.setdefault("moisture", {})
        moisture["accumulated_exposure_ratio"] = 0.0
        moisture["last_dried_at"] = now_str
        moisture["last_dried_temp_c"] = round(t_c, 1)
        moisture["last_dried_hours"] = round(dur, 2)
        moisture["last_state_change_at"] = now_str
        moisture.setdefault("drying_history", []).append({
            "dried_at": now_str,
            "temp_c": round(t_c, 1),
            "duration_h": round(dur, 2),
            "notes": notes,
        })
        spool["updated_at"] = now_str
        doc["updated_at"] = now_str
        _write_doc_atomic(inv_path, doc)

    spool_copy = copy.deepcopy(spool)
    return {
        "spool_id": spool_id,
        "spool": spool_copy,
        "health": evaluate_spool_health(spool_copy, now=now_dt),
    }


# ---------------------------------------------------------------------------
# Usage deduction & Spoolman write-through
# ---------------------------------------------------------------------------


def record_spool_usage(
    settings: Settings,
    spool_id: str,
    grams_used: float,
    *,
    job_name: str = "",
    job_id: str | None = None,
    source: str = "manual",
    notes: str = "",
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """Deduct filament grams from a spool with optional job_id idempotency & Spoolman write-through."""
    grams = round(_validate_finite_pos(grams_used, "grams_used"), 2)
    now_dt = _utc_now(now)
    now_str = _format_utc(now_dt)
    inv_path = _inventory_path(settings)

    spoolman_id: int | None = None
    new_remaining: float = 0.0
    new_status: str = "active"

    with _inventory_lock(inv_path):
        doc = _read_doc_unlocked(inv_path)
        spool = _find_spool(doc, spool_id)

        if job_id is not None:
            for existing in spool.get("usage_log") or []:
                if existing.get("job_id") == job_id:
                    return {
                        "deduplicated": True,
                        "spool_id": spool_id,
                        "grams_used": existing.get("grams_used", grams),
                        "remaining_g": spool["remaining_g"],
                        "status": spool["status"],
                        "job_id": job_id,
                        "spoolman_synced": bool(existing.get("spoolman_synced", False)),
                        "spoolman_warning": None,
                    }

        cur_rem = float(spool.get("remaining_g") or 0.0)
        new_remaining = max(0.0, round(cur_rem - grams, 2))
        spool["remaining_g"] = new_remaining
        if new_remaining <= 0.0:
            spool["status"] = "empty"
        new_status = spool["status"]

        entry = {
            "ts": now_str,
            "grams_used": grams,
            "source": source,
            "job_name": job_name,
            "job_id": job_id,
            "remaining_after_g": new_remaining,
            "spoolman_synced": False,
            "notes": notes,
        }
        _append_usage_entry(spool, entry)
        spool["updated_at"] = now_str
        doc["updated_at"] = now_str
        spoolman_id = (spool.get("external_refs") or {}).get("spoolman_id")
        _write_doc_atomic(inv_path, doc)

    # Best-effort live Spoolman write-through outside the file lock.
    spoolman_synced = False
    spoolman_warning: str | None = None
    if settings.spoolman_url and spoolman_id is not None:
        from . import spoolman

        try:
            remote_res = spoolman.use_spool_weight(settings.spoolman_url, int(spoolman_id), grams)
            raw_rem = remote_res.get("remaining_weight") if isinstance(remote_res, dict) else None
            synced_rem = max(0.0, round(float(raw_rem), 2)) if raw_rem is not None else new_remaining
            with _inventory_lock(inv_path):
                doc = _read_doc_unlocked(inv_path)
                sp = _find_spool(doc, spool_id)
                for item in reversed(sp.get("usage_log") or []):
                    if (job_id is not None and item.get("job_id") == job_id) or (
                        job_id is None and item.get("ts") == now_str and item.get("grams_used") == grams and not item.get("spoolman_synced")
                    ):
                        item["spoolman_synced"] = True
                        break
                ext = sp.setdefault("external_refs", {})
                ext["spoolman_last_synced_remaining_g"] = synced_rem
                doc["updated_at"] = _format_utc(_utc_now())
                _write_doc_atomic(inv_path, doc)
            spoolman_synced = True
        except Exception as exc:  # noqa: BLE001
            spoolman_warning = f"Spoolman write-through failed (saved locally for retry): {exc}"

    return {
        "deduplicated": False,
        "spool_id": spool_id,
        "grams_used": grams,
        "remaining_g": new_remaining,
        "status": new_status,
        "job_id": job_id,
        "spoolman_synced": spoolman_synced,
        "spoolman_warning": spoolman_warning,
    }


# ---------------------------------------------------------------------------
# Two-pass AMS reconciliation (Section 5.2)
# ---------------------------------------------------------------------------


def _apply_ams_humidity_observation(
    spool: dict[str, Any],
    tray: dict[str, Any],
    now_dt: datetime,
) -> bool:
    """Apply AMS humidity/temp reading, banking exposure on tier change. Returns True if write-worthy."""
    new_idx = tray.get("ams_humidity_index")
    new_rh = tray.get("ams_humidity_rh_pct")
    new_temp = tray.get("ams_temp_c")
    if new_idx is None and new_rh is None and new_temp is None:
        return False

    moisture = spool.setdefault("moisture", {})
    old_idx = moisture.get("last_observed_ams_index")
    old_rh = moisture.get("last_observed_rh_pct")
    old_temp = moisture.get("last_observed_temp_c")
    old_obs_dt = _parse_utc(moisture.get("last_observed_at"))

    _, old_tier = _effective_budget_hours(spool, now_dt)

    # Probe new tier on a shallow copy of moisture.
    probe = copy.deepcopy(spool)
    pm = probe.setdefault("moisture", {})
    pm["last_observed_ams_index"] = int(new_idx) if new_idx is not None else None
    pm["last_observed_rh_pct"] = round(float(new_rh), 1) if new_rh is not None else None
    pm["last_observed_temp_c"] = round(float(new_temp), 1) if new_temp is not None else None
    pm["last_observed_at"] = _format_utc(now_dt)
    pm["last_observed_source"] = "bambu_ams"
    _, new_tier = _effective_budget_hours(probe, now_dt)

    tier_changed = new_tier != old_tier
    if tier_changed:
        _bank_exposure(spool, now_dt)

    # Check noisy-write suppression (skip disk write if RH delta < 2%, same index, and < 1 h since last write).
    within_window = old_obs_dt is not None and _elapsed_hours(old_obs_dt, now_dt) < NOISY_WRITE_WINDOW_HOURS
    same_idx = (new_idx is None and old_idx is None) or (new_idx == old_idx)
    if new_rh is None and old_rh is None:
        small_rh_delta = True
    elif new_rh is not None and old_rh is not None:
        small_rh_delta = abs(float(new_rh) - float(old_rh)) < NOISY_WRITE_RH_DELTA_PCT
    else:
        small_rh_delta = False

    meaningful = tier_changed or (not within_window) or (not same_idx) or (not small_rh_delta)

    moisture["last_observed_ams_index"] = int(new_idx) if new_idx is not None else None
    moisture["last_observed_rh_pct"] = round(float(new_rh), 1) if new_rh is not None else None
    moisture["last_observed_temp_c"] = round(float(new_temp), 1) if new_temp is not None else None
    moisture["last_observed_at"] = _format_utc(now_dt)
    moisture["last_observed_source"] = "bambu_ams"

    return meaningful


def sync_ams_spools(
    settings: Settings,
    *,
    sync_remain: bool = False,
    unbind_empty: bool = False,
    dry_run: bool = False,
    ams_rows: list[dict[str, Any]] | None = None,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """Two-pass reconciliation between live Bambu AMS telemetry and local spool inventory."""
    rows = ams_rows if ams_rows is not None else bambu_lan.summarize_ams(bambu_lan.get_state(settings))
    now_dt = _utc_now(now)
    now_str = _format_utc(now_dt)
    printer_id = settings.printer_serial or None

    inv_path = _inventory_path(settings)
    matched_spools: list[dict[str, Any]] = []
    moved_rfid_spools: list[dict[str, Any]] = []
    mismatched_trays: list[dict[str, Any]] = []
    empty_bound_slots: list[dict[str, Any]] = []
    untracked_trays: list[dict[str, Any]] = []
    warnings: list[str] = []

    def _run_reconcile(doc: dict[str, Any]) -> tuple[bool, bool]:
        structural_change = False
        meaningful_humidity = False

        active_spools = [s for s in doc["spools"] if s.get("status") == "active"]
        by_rfid: dict[str, dict[str, Any]] = {}
        for sp in active_spools:
            uid = normalize_rfid_uid(sp.get("rfid_uid"))
            if uid:
                by_rfid[uid] = sp

        matched_tray_indices: set[int] = set()
        matched_spool_ids: set[str] = set()
        rfid_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []

        # Pass 1: RFID match across all trays first (handles moved/swapped RFID spools cleanly).
        for row in rows:
            t_type = str(row.get("type") or "").strip()
            if not t_type or t_type == "(empty)":
                continue
            uid = normalize_rfid_uid(row.get("tray_uuid"))
            if uid and uid in by_rfid:
                sp = by_rfid[uid]
                if sp["spool_id"] in matched_spool_ids:
                    continue
                rfid_pairs.append((sp, row))
                matched_spool_ids.add(sp["spool_id"])
                matched_tray_indices.add(int(row["tray_index"]))

        for sp, row in rfid_pairs:
            t_idx = int(row["tray_index"])
            old_loc = sp.get("location") or {}
            old_tray = old_loc.get("tray_index")
            if old_tray != t_idx or old_loc.get("kind") not in ("ams", "ams_lite", "external"):
                if t_idx == 254:
                    new_loc = _build_location(kind="external", printer_id=printer_id)
                    new_env = "external"
                else:
                    cur_env = str((sp.get("moisture") or {}).get("storage_env") or "")
                    loc_kind = "ams_lite" if cur_env == "ams_lite" else "ams"
                    new_loc = _build_location(
                        kind=loc_kind,
                        ams_unit=row.get("ams_unit"),
                        ams_slot=row.get("slot") if isinstance(row.get("slot"), int) else None,
                        tray_index=t_idx,
                        printer_id=printer_id,
                        label=f"AMS HT ({t_idx})" if row.get("ams_unit") is None else None,
                    )
                    new_env = loc_kind
                old_env = str((sp.get("moisture") or {}).get("storage_env") or "ambient").lower()
                _transition_storage_env(sp, new_env, now_dt)
                if (
                    old_env == new_env == "ams"
                    and old_loc.get("ams_unit") is not None
                    and old_loc.get("ams_unit") != new_loc.get("ams_unit")
                ):
                    _bank_exposure(sp, now_dt)
                    _clear_observed_environment(sp)
                sp["location"] = new_loc
                sp["updated_at"] = now_str
                structural_change = True
                displaced = _displace_tray(
                    doc,
                    tray_index=t_idx,
                    printer_id=printer_id,
                    exclude_spool_ids=matched_spool_ids,
                    now_dt=now_dt,
                )
                moved_rfid_spools.append({
                    "spool_id": sp["spool_id"],
                    "rfid_uid": normalize_rfid_uid(row.get("tray_uuid")),
                    "from_tray_index": old_tray,
                    "to_tray_index": t_idx,
                    "displaced_spool_id": displaced,
                })

        # Pass 2: Bound slots, empty slots, mismatches, and untracked trays.
        slot_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for row in rows:
            t_idx = int(row["tray_index"])
            if t_idx in matched_tray_indices:
                continue
            t_type = str(row.get("type") or "").strip()
            is_empty = not t_type or t_type == "(empty)"

            bound_sp: dict[str, Any] | None = None
            for sp in active_spools:
                if sp["spool_id"] in matched_spool_ids:
                    continue
                loc = sp.get("location") or {}
                if loc.get("tray_index") == t_idx and _spool_printer_matches(loc.get("printer_id"), printer_id):
                    bound_sp = sp
                    break

            if is_empty:
                if bound_sp is not None:
                    entry = {
                        "spool_id": bound_sp["spool_id"],
                        "tray_index": t_idx,
                        "ams_unit": row.get("ams_unit"),
                        "slot": row.get("slot"),
                        "unbound": False,
                    }
                    if unbind_empty:
                        _transition_storage_env(bound_sp, "ambient", now_dt)
                        bound_sp["location"] = _build_location(kind="shelf")
                        bound_sp["updated_at"] = now_str
                        entry["unbound"] = True
                        structural_change = True
                    empty_bound_slots.append(entry)
                continue

            if bound_sp is not None:
                bound_rfid = normalize_rfid_uid(bound_sp.get("rfid_uid"))
                tray_rfid = normalize_rfid_uid(row.get("tray_uuid"))
                if bound_rfid and tray_rfid and bound_rfid != tray_rfid:
                    mismatched_trays.append({
                        "spool_id": bound_sp["spool_id"],
                        "tray_index": t_idx,
                        "ams_unit": row.get("ams_unit"),
                        "slot": row.get("slot"),
                        "reason": "rfid_uid_mismatch",
                        "expected_rfid_uid": bound_rfid,
                        "ams_rfid_uid": tray_rfid,
                        "ams_type": t_type,
                        "ams_name": row.get("name") or "",
                        "ams_color": normalize_color_hex(row.get("color")),
                    })
                    warnings.append(
                        f"Tray {t_idx} holds RFID {tray_rfid}, but tracked spool {bound_sp['spool_id']!r} "
                        f"has RFID {bound_rfid}; not overwritten."
                    )
                    continue

                exp_fam = advisor.normalize_material_family(bound_sp.get("material_family") or bound_sp.get("material_type"))
                got_fam = advisor.normalize_material_family(t_type)
                if exp_fam != "UNKNOWN" and got_fam != "UNKNOWN" and exp_fam != got_fam:
                    mismatched_trays.append({
                        "spool_id": bound_sp["spool_id"],
                        "tray_index": t_idx,
                        "ams_unit": row.get("ams_unit"),
                        "slot": row.get("slot"),
                        "expected_material": exp_fam,
                        "ams_material": got_fam,
                        "ams_type": t_type,
                        "ams_name": row.get("name") or "",
                        "ams_color": normalize_color_hex(row.get("color")),
                    })
                    warnings.append(
                        f"Tray {t_idx} holds {t_type} ({got_fam}), but tracked spool {bound_sp['spool_id']!r} is {exp_fam}; not overwritten."
                    )
                    continue
                matched_spool_ids.add(bound_sp["spool_id"])
                slot_pairs.append((bound_sp, row))
            else:
                untracked_trays.append({
                    "ams_unit": row.get("ams_unit"),
                    "slot": row.get("slot"),
                    "tray_index": t_idx,
                    "type": t_type,
                    "material_family": advisor.normalize_material_family(t_type),
                    "name": row.get("name") or t_type,
                    "color_hex": normalize_color_hex(row.get("color")),
                    "rfid_uid": normalize_rfid_uid(row.get("tray_uuid")),
                    "remain_percent": row.get("remain_percent"),
                    "tray_weight_g": row.get("tray_weight_g"),
                    "tray_diameter_mm": row.get("tray_diameter_mm"),
                })

        # Humidity & remain updates for all matched spools (Pass 1 + Pass 2).
        for sp, row in rfid_pairs + slot_pairs:
            if _apply_ams_humidity_observation(sp, row, now_dt):
                meaningful_humidity = True
                sp["updated_at"] = now_str

            rem_pct = row.get("remain_percent")
            est_g: float | None = None
            delta_g: float | None = None
            synced_remain = False
            if rem_pct is not None and 0 <= int(rem_pct) <= 100:
                init_g = float(sp.get("initial_weight_g") or 1000.0)
                est_g = round(init_g * (int(rem_pct) / 100.0), 2)
                delta_g = round(est_g - float(sp.get("remaining_g") or 0.0), 2)
                if sync_remain and abs(delta_g) >= 0.01:
                    sp["remaining_g"] = est_g
                    if est_g <= 0.0:
                        sp["status"] = "empty"
                    elif sp.get("status") == "empty":
                        sp["status"] = "active"
                    _append_usage_entry(
                        sp,
                        {
                            "ts": now_str,
                            "grams_used": round(max(0.0, -delta_g), 2),
                            "source": "ams_rfid_sync",
                            "job_name": "",
                            "job_id": None,
                            "remaining_after_g": est_g,
                            "spoolman_synced": False,
                            "notes": f"Synced from AMS RFID remain={rem_pct}%",
                        },
                    )
                    sp["updated_at"] = now_str
                    structural_change = True
                    synced_remain = True

            matched_spools.append({
                "spool_id": sp["spool_id"],
                "tray_index": int(row["tray_index"]),
                "match_method": "rfid" if (sp, row) in rfid_pairs else "tray_binding",
                "remaining_g": sp["remaining_g"],
                "ams_remain_percent": rem_pct if (rem_pct is not None and rem_pct >= 0) else None,
                "ams_estimated_g": est_g,
                "remain_delta_g": delta_g,
                "remain_synced": synced_remain,
                "ams_humidity_index": row.get("ams_humidity_index"),
                "ams_humidity_rh_pct": row.get("ams_humidity_rh_pct"),
                "ams_temp_c": row.get("ams_temp_c"),
                "health": evaluate_spool_health(sp, now=now_dt),
            })

        return structural_change, meaningful_humidity

    if dry_run:
        doc = load_inventory_readonly(settings)
        _run_reconcile(doc)
        persisted = False
    else:
        if not inv_path.is_file():
            # Read-only check: if no spools exist yet, don't create an empty spools.json file.
            doc = _empty_doc()
            _run_reconcile(doc)
            persisted = False
        else:
            with _inventory_lock(inv_path):
                doc = _read_doc_unlocked(inv_path)
                structural, meaningful_hum = _run_reconcile(doc)
                if structural or meaningful_hum:
                    doc["updated_at"] = now_str
                    _write_doc_atomic(inv_path, doc)
                    persisted = True
                else:
                    persisted = False

    return {
        "persisted": persisted,
        "dry_run": dry_run,
        "matched_spools": matched_spools,
        "moved_rfid_spools": moved_rfid_spools,
        "mismatched_trays": mismatched_trays,
        "empty_bound_slots": empty_bound_slots,
        "untracked_trays": untracked_trays,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Pre-print filament sufficiency & moisture check (Section 5.3)
# ---------------------------------------------------------------------------


def _resolve_sliced_file(settings: Settings, sliced_file: str) -> Path:
    raw = Path(sliced_file)
    if raw.is_absolute():
        if raw.is_file():
            return raw.resolve()
        raise FileNotFoundError(f"Sliced file not found: {sliced_file}")
    if raw.is_file():
        return raw.resolve()
    ws_cand = (settings.workspace_root / raw).resolve()
    if ws_cand.is_file():
        return ws_cand
    raise FileNotFoundError(f"Sliced file not found: {sliced_file}")


def check_filament_for_job(
    settings: Settings,
    sliced_file: str,
    *,
    spool_id: str | None = None,
    ams_slot: int | None = None,
    ams_unit: int = 1,
    tray_index: int | None = None,
    buffer_pct: float = 0.05,
    min_buffer_g: float = 5.0,
    slot_grams_override: float | None = None,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """Check whether the target spool has enough filament and healthy moisture for a sliced .gcode.3mf."""
    resolved = _resolve_sliced_file(settings, sliced_file)
    summary = slicer.read_sliced_summary(str(resolved))
    is_multi = bool(summary.get("is_multi_filament"))
    required_g = round(
        float(slot_grams_override) if slot_grams_override is not None else float(summary.get("filament_grams") or 0.0),
        2,
    )
    buffer_g = round(max(float(min_buffer_g), required_g * float(buffer_pct)), 2) if required_g > 0 else 0.0
    buffered_required_g = round(required_g + buffer_g, 2)

    target_tray = tray_index if tray_index is not None else resolve_tray_index(ams_slot, ams_unit)
    doc = load_inventory_readonly(settings)
    cur_pid = settings.printer_serial or None

    matched_spool: dict[str, Any] | None = None
    match_source: str | None = None
    ambiguous_spool_ids: list[str] = []
    warnings: list[str] = []

    if spool_id is not None:
        matched_spool = _find_spool(doc, spool_id)
        match_source = "spool_id"
    else:
        if target_tray is not None:
            tray_candidates: list[tuple[tuple[int, int], dict[str, Any]]] = []
            for sp in doc["spools"]:
                if sp.get("status") not in {"active", "empty"}:
                    continue
                loc = sp.get("location") or {}
                if loc.get("tray_index") == target_tray and _spool_printer_matches(loc.get("printer_id"), cur_pid):
                    status_rank = 0 if sp.get("status") == "active" else 1
                    pid_rank = 0 if loc.get("printer_id") == cur_pid else 1
                    tray_candidates.append(((status_rank, pid_rank), sp))
            if tray_candidates:
                tray_candidates.sort(key=lambda item: item[0])
                matched_spool = tray_candidates[0][1]
                match_source = "tray_binding"

        if matched_spool is None:
            preset_name = (summary.get("filament") or "").strip().lower()
            if preset_name:
                preset_matches = [
                    sp for sp in doc["spools"]
                    if sp.get("status") == "active" and (sp.get("filament_preset") or "").strip().lower() == preset_name
                ]
                if len(preset_matches) == 1:
                    matched_spool = preset_matches[0]
                    match_source = "preset_fallback"
                    if target_tray is not None:
                        warnings.append(
                            f"Tray {target_tray} has no bound spool; fell back to preset match {matched_spool['spool_id']!r}."
                        )
                elif len(preset_matches) > 1:
                    match_source = "preset_fallback"
                    ambiguous_spool_ids = [str(sp["spool_id"]) for sp in preset_matches]
                    warnings.append(
                        f"Multiple active spools share preset {summary.get('filament')!r}: {ambiguous_spool_ids}. "
                        "Specify spool_id or bind a spool to the target AMS slot."
                    )

    remaining_g: float | None = None
    sufficient: bool | None = None
    within_buffer: bool | None = None
    shortfall_g: float = 0.0
    health: dict[str, Any] | None = None

    if is_multi and slot_grams_override is None:
        warnings.append(
            f"Multi-filament job ({len(summary.get('per_slot_grams') or {})} slots, total {required_g:.1f}g); "
            "per-slot spool mapping is required rather than checking total mass against one spool."
        )
        if matched_spool is not None:
            remaining_g = float(matched_spool.get("remaining_g") or 0.0)
            health = evaluate_spool_health(matched_spool, now=now)
            if health["needs_drying"]:
                rec = health["recommended_drying"]
                warnings.append(
                    f"Spool {matched_spool['spool_id']!r} moisture status is {health['status']!r} "
                    f"(dry at {rec['temp_c']}°C for {rec['hours']}h)."
                )
            if health.get("environment_warning"):
                warnings.append(str(health["environment_warning"]))
    elif matched_spool is not None:
        remaining_g = round(float(matched_spool.get("remaining_g") or 0.0), 2)
        sufficient = remaining_g >= required_g
        within_buffer = remaining_g >= buffered_required_g
        shortfall_g = round(max(0.0, required_g - remaining_g), 2)
        if not sufficient:
            warnings.append(
                f"Insufficient filament on {matched_spool['spool_id']!r}: "
                f"{remaining_g:.1f}g remaining < {required_g:.1f}g required (short by {shortfall_g:.1f}g)."
            )
        elif not within_buffer:
            warnings.append(
                f"Tight filament margin on {matched_spool['spool_id']!r}: "
                f"{remaining_g:.1f}g remaining vs {buffered_required_g:.1f}g with {buffer_g:.1f}g safety buffer."
            )
        health = evaluate_spool_health(matched_spool, now=now)
        if health["needs_drying"]:
            rec = health["recommended_drying"]
            warnings.append(
                f"Spool {matched_spool['spool_id']!r} moisture status is {health['status']!r} "
                f"(dry at {rec['temp_c']}°C for {rec['hours']}h)."
            )
        if health.get("environment_warning"):
            warnings.append(str(health["environment_warning"]))

    return {
        "sliced_file": str(resolved),
        "required_g": required_g,
        "buffered_required_g": buffered_required_g,
        "buffer_g": buffer_g,
        "flushed_grams": float(summary.get("flushed_grams") or 0.0),
        "per_slot_grams": summary.get("per_slot_grams") or {},
        "is_multi_filament": is_multi,
        "filament_preset": summary.get("filament") or "",
        "filament_type": summary.get("filament_type") or "",
        "match_source": match_source,
        "spool_id": matched_spool["spool_id"] if matched_spool else None,
        "spool_name": matched_spool["name"] if matched_spool else None,
        "remaining_g": remaining_g,
        "sufficient": sufficient,
        "within_buffer": within_buffer,
        "shortfall_g": shortfall_g,
        "ambiguous_spool_ids": ambiguous_spool_ids,
        "moisture_health": health,
        "warnings": warnings,
    }
