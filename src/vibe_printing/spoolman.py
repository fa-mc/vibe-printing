"""Zero-dependency Spoolman REST adapter (stdlib urllib.request) with conflict-safe sync."""

from __future__ import annotations

from collections import Counter
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from . import advisor, inventory
from .config import Settings

DEFAULT_TIMEOUT_S = 5.0
MAX_RESPONSE_BYTES = 10 * 1024 * 1024  # 10 MB
DRIFT_TOLERANCE_G = 0.5


class SpoolmanError(RuntimeError):
    """Raised when Spoolman configuration, transport, or API responses fail."""


def validate_spoolman_url(url: str) -> str:
    """Validate that *url* uses http or https and has a non-empty hostname."""
    raw = (url or "").strip()
    if not raw:
        raise SpoolmanError("SPOOLMAN_URL is not configured.")
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise SpoolmanError(
            f"Unsupported Spoolman URL scheme {parsed.scheme!r}; only 'http' and 'https' are allowed."
        )
    if not parsed.hostname:
        raise SpoolmanError("Invalid Spoolman URL: missing hostname.")
    return raw.rstrip("/")


def redact_url(url: str) -> str:
    """Strip any embedded userinfo credentials from a URL before logging/error formatting."""
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:  # noqa: BLE001
        return "<invalid-url>"
    if parsed.username is None and parsed.password is None:
        return url
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"***:***@{host}"
    if parsed.port is not None:
        netloc = f"{netloc}:{parsed.port}"
    return urllib.parse.urlunparse((
        parsed.scheme,
        netloc,
        parsed.path,
        parsed.params,
        parsed.query,
        parsed.fragment,
    ))


def _request_json(
    base_url: str,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> Any:
    base = validate_spoolman_url(base_url)
    full_url = f"{base}{path}"
    safe_url = redact_url(full_url)
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(full_url, data=body, method=method.upper(), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read(1024).decode("utf-8", "ignore").strip()
        except Exception:  # noqa: BLE001
            pass
        raise SpoolmanError(f"Spoolman HTTP {exc.code} for {method.upper()} {safe_url}: {detail or exc.reason}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SpoolmanError(f"Spoolman request failed for {method.upper()} {safe_url}: {exc}") from exc

    if len(raw) > MAX_RESPONSE_BYTES:
        raise SpoolmanError(f"Spoolman response from {safe_url} exceeded {MAX_RESPONSE_BYTES} bytes limit.")
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SpoolmanError(f"Invalid JSON from Spoolman {safe_url}: {exc}") from exc


def _resolve_remote_fields(remote: dict[str, Any]) -> dict[str, Any]:
    """Map nullable/inherited Spoolman spool + filament + vendor fields to local conventions."""
    filament = remote.get("filament") or {}
    vendor = filament.get("vendor") or {}

    init_raw = remote.get("initial_weight")
    if init_raw is None:
        init_raw = filament.get("weight")
    initial_weight_g = max(0.0, round(float(init_raw), 2)) if init_raw is not None else 1000.0

    tare_raw = remote.get("spool_weight")
    if tare_raw is None:
        tare_raw = filament.get("spool_weight")
    empty_spool_weight_g = max(0.0, round(float(tare_raw), 2)) if tare_raw is not None else None

    rem_raw = remote.get("remaining_weight")
    if rem_raw is not None:
        remaining_g = max(0.0, round(float(rem_raw), 2))
    else:
        used_raw = float(remote.get("used_weight") or 0.0)
        remaining_g = max(0.0, round(initial_weight_g - used_raw, 2))

    brand = str(vendor.get("name") or "").strip()
    material_type = str(filament.get("material") or "PLA").strip() or "PLA"
    material_family = advisor.normalize_material_family(material_type)
    color_hex = inventory.normalize_color_hex(filament.get("color_hex"), strict=False)
    fil_name = str(filament.get("name") or "").strip()
    rid = int(remote["id"])
    display_name = " ".join(p for p in (brand, fil_name or material_type) if p) or f"Spool #{rid}"
    if f"#{rid}" not in display_name:
        display_name = f"{display_name} #{rid}"

    raw_diam = filament.get("diameter")
    diameter_mm = float(raw_diam) if (raw_diam is not None and float(raw_diam) > 0.0) else 1.75
    raw_dens = filament.get("density")
    density_g_cm3 = float(raw_dens) if (raw_dens is not None and float(raw_dens) > 0.0) else None
    lot_number = str(remote.get("lot_nr") or "").strip() or None
    archived = bool(remote.get("archived"))
    status = "archived" if archived else ("empty" if remaining_g <= 0.0 else "active")

    return {
        "spoolman_id": rid,
        "name": display_name,
        "brand": brand,
        "material_type": material_type,
        "material_family": material_family,
        "color_name": fil_name,
        "color_hex": color_hex,
        "diameter_mm": diameter_mm,
        "density_g_cm3": density_g_cm3,
        "initial_weight_g": initial_weight_g,
        "empty_spool_weight_g": empty_spool_weight_g,
        "remaining_g": remaining_g,
        "lot_number": lot_number,
        "status": status,
    }


def list_remote_spools(base_url: str, *, timeout: float = DEFAULT_TIMEOUT_S) -> list[dict[str, Any]]:
    data = _request_json(base_url, "GET", "/api/v1/spool", timeout=timeout)
    if not isinstance(data, list):
        raise SpoolmanError(f"Expected list from /api/v1/spool, got {type(data).__name__}")
    return data


def get_remote_spool(base_url: str, spoolman_id: int, *, timeout: float = DEFAULT_TIMEOUT_S) -> dict[str, Any]:
    data = _request_json(base_url, "GET", f"/api/v1/spool/{int(spoolman_id)}", timeout=timeout)
    if not isinstance(data, dict):
        raise SpoolmanError(f"Expected object from /api/v1/spool/{spoolman_id}, got {type(data).__name__}")
    return data


def use_spool_weight(
    base_url: str,
    spoolman_id: int,
    grams_used: float,
    *,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Record filament consumption via PUT /api/v1/spool/{id}/use."""
    grams = round(float(grams_used), 2)
    return _request_json(
        base_url,
        "PUT",
        f"/api/v1/spool/{int(spoolman_id)}/use",
        {"use_weight": grams},
        timeout=timeout,
    )


def patch_spool_remaining(
    base_url: str,
    spoolman_id: int,
    remaining_g: float,
    *,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Update remaining weight directly via PATCH /api/v1/spool/{id}."""
    rem = max(0.0, round(float(remaining_g), 2))
    return _request_json(
        base_url,
        "PATCH",
        f"/api/v1/spool/{int(spoolman_id)}",
        {"remaining_weight": rem},
        timeout=timeout,
    )


def sync_with_spoolman(
    settings: Settings,
    *,
    direction: str = "pull",
    force: bool = False,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Conflict-checked pull or push synchronization with a Spoolman server."""
    if direction not in {"pull", "push"}:
        raise ValueError(f"direction must be 'pull' or 'push', got {direction!r}")

    base_url = validate_spoolman_url(settings.spoolman_url)
    inv_path = inventory._inventory_path(settings)
    now_dt = inventory._utc_now()
    now_str = inventory._format_utc(now_dt)

    if direction == "pull":
        remote_spools = list_remote_spools(base_url, timeout=timeout)
        created: list[dict[str, Any]] = []
        updated: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []
        warnings: list[str] = []

        with inventory._inventory_lock(inv_path):
            doc = inventory._read_doc_unlocked(inv_path)
            existing_ids = {str(s.get("spool_id")) for s in doc["spools"]}
            by_sm_id: dict[int, dict[str, Any]] = {}
            for sp in doc["spools"]:
                sm_id = (sp.get("external_refs") or {}).get("spoolman_id")
                if sm_id is not None:
                    by_sm_id[int(sm_id)] = sp

            changed = False
            for remote in remote_spools:
                if not isinstance(remote, dict) or remote.get("id") is None:
                    continue
                mapped = _resolve_remote_fields(remote)
                sm_id = mapped["spoolman_id"]

                if sm_id in by_sm_id:
                    local = by_sm_id[sm_id]
                    unsynced = [e for e in (local.get("usage_log") or []) if e.get("spoolman_synced") is False]
                    if unsynced and not force:
                        conflicts.append({
                            "spool_id": local["spool_id"],
                            "spoolman_id": sm_id,
                            "reason": "unsynced_local_usage",
                            "unsynced_entries": len(unsynced),
                            "local_remaining_g": local.get("remaining_g"),
                            "remote_remaining_g": mapped["remaining_g"],
                        })
                        continue

                    # Preserve local location, filament_preset, rfid_uid, moisture, calibration, notes, usage_log.
                    local["brand"] = mapped["brand"]
                    local["material_type"] = mapped["material_type"]
                    local["material_family"] = mapped["material_family"]
                    if mapped["color_hex"] is not None:
                        local["color_hex"] = mapped["color_hex"]
                    local["diameter_mm"] = mapped["diameter_mm"]
                    if mapped["density_g_cm3"] is not None:
                        local["density_g_cm3"] = mapped["density_g_cm3"]
                    local["initial_weight_g"] = mapped["initial_weight_g"]
                    if mapped["empty_spool_weight_g"] is not None:
                        local["empty_spool_weight_g"] = mapped["empty_spool_weight_g"]
                    local["remaining_g"] = mapped["remaining_g"]
                    if mapped["lot_number"] is not None:
                        local["lot_number"] = mapped["lot_number"]
                    local["status"] = mapped["status"]
                    ext = local.setdefault("external_refs", {})
                    ext["spoolman_id"] = sm_id
                    ext["spoolman_last_synced_remaining_g"] = mapped["remaining_g"]
                    if force and unsynced:
                        for entry in unsynced:
                            entry["spoolman_synced"] = True
                    local["updated_at"] = now_str
                    changed = True
                    updated.append({
                        "spool_id": local["spool_id"],
                        "spoolman_id": sm_id,
                        "remaining_g": mapped["remaining_g"],
                    })
                else:
                    sid = inventory.generate_spool_id(
                        existing_ids,
                        brand=mapped["brand"],
                        material_type=mapped["material_type"],
                        color_name=mapped["color_name"],
                        name=mapped["name"],
                    )
                    existing_ids.add(sid)
                    new_spool = {
                        "brand": mapped["brand"],
                        "calibration": {"by_nozzle": {}},
                        "color_hex": mapped["color_hex"],
                        "color_name": mapped["color_name"],
                        "created_at": now_str,
                        "density_g_cm3": mapped["density_g_cm3"],
                        "diameter_mm": mapped["diameter_mm"],
                        "empty_spool_weight_g": mapped["empty_spool_weight_g"],
                        "external_refs": {
                            "spoolman_id": sm_id,
                            "spoolman_last_synced_remaining_g": mapped["remaining_g"],
                        },
                        "filament_preset": None,
                        "initial_weight_g": mapped["initial_weight_g"],
                        "location": inventory._build_location(kind="shelf"),
                        "lot_number": mapped["lot_number"],
                        "material_family": mapped["material_family"],
                        "material_type": mapped["material_type"],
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
                            "opened_at": now_str,
                            "storage_env": "ambient",
                        },
                        "name": mapped["name"],
                        "notes": "",
                        "remaining_g": mapped["remaining_g"],
                        "rfid_uid": None,
                        "spool_id": sid,
                        "status": mapped["status"],
                        "updated_at": now_str,
                        "usage_log": [],
                    }
                    doc["spools"].append(new_spool)
                    changed = True
                    created.append({
                        "spool_id": sid,
                        "spoolman_id": sm_id,
                        "remaining_g": mapped["remaining_g"],
                    })

            if changed:
                doc["updated_at"] = now_str
                inventory._write_doc_atomic(inv_path, doc)

        return {
            "direction": "pull",
            "created": created,
            "updated": updated,
            "conflicts": conflicts,
            "warnings": warnings,
        }

    # direction == "push"
    doc_ro = inventory.load_inventory_readonly(settings)
    linked = [
        sp for sp in doc_ro["spools"]
        if (sp.get("external_refs") or {}).get("spoolman_id") is not None
    ]

    pushed: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    warnings: list[str] = []

    # Track per-spool sync updates incrementally and always commit completed HTTP calls in finally.
    sync_commits: dict[str, dict[str, Any]] = {}

    try:
        for sp in linked:
            sid = sp["spool_id"]
            ext = sp.get("external_refs") or {}
            sm_id = int(ext["spoolman_id"])
            local_rem = max(0.0, round(float(sp.get("remaining_g") or 0.0), 2))
            last_synced = ext.get("spoolman_last_synced_remaining_g")

            remote = get_remote_spool(base_url, sm_id, timeout=timeout)
            remote_mapped = _resolve_remote_fields(remote)
            remote_rem = remote_mapped["remaining_g"]

            if last_synced is not None and abs(remote_rem - float(last_synced)) > DRIFT_TOLERANCE_G and not force:
                conflicts.append({
                    "spool_id": sid,
                    "spoolman_id": sm_id,
                    "reason": "remote_weight_drifted",
                    "local_remaining_g": local_rem,
                    "remote_remaining_g": remote_rem,
                    "last_synced_remaining_g": float(last_synced),
                })
                continue

            usage_log = sp.get("usage_log") or []
            unsynced_indices = [i for i, e in enumerate(usage_log) if e.get("spoolman_synced") is False]
            has_absolute_sync = any(
                usage_log[i].get("source") in {"weigh_in", "ams_rfid_sync"} for i in unsynced_indices
            )

            if has_absolute_sync or (force and not unsynced_indices and abs(remote_rem - local_rem) > 0.01):
                res = patch_spool_remaining(base_url, sm_id, local_rem, timeout=timeout)
                raw_rem = res.get("remaining_weight") if isinstance(res, dict) else None
                final_rem = max(0.0, round(float(raw_rem), 2)) if raw_rem is not None else local_rem
                entry_counts = Counter(
                    (usage_log[i].get("ts"), usage_log[i].get("job_id"), usage_log[i].get("grams_used"))
                    for i in unsynced_indices
                )
                sync_commits[sid] = {
                    "mark_counts": entry_counts,
                    "last_synced_remaining_g": final_rem,
                }
                pushed.append({
                    "spool_id": sid,
                    "spoolman_id": sm_id,
                    "method": "PATCH",
                    "remaining_g": final_rem,
                })
            elif unsynced_indices:
                commit_entry = sync_commits.setdefault(
                    sid,
                    {"mark_counts": Counter(), "last_synced_remaining_g": remote_rem},
                )
                latest_rem = remote_rem
                total_pushed_g = 0.0
                for idx in unsynced_indices:
                    entry = usage_log[idx]
                    grams = float(entry.get("grams_used") or 0.0)
                    if grams > 0.0:
                        res = use_spool_weight(base_url, sm_id, grams, timeout=timeout)
                        total_pushed_g = round(total_pushed_g + grams, 2)
                        raw_rem = res.get("remaining_weight") if isinstance(res, dict) else None
                        if raw_rem is not None:
                            latest_rem = max(0.0, round(float(raw_rem), 2))
                        else:
                            latest_rem = max(0.0, round(latest_rem - grams, 2))
                    key = (entry.get("ts"), entry.get("job_id"), entry.get("grams_used"))
                    commit_entry["mark_counts"][key] += 1
                    commit_entry["last_synced_remaining_g"] = latest_rem
                pushed.append({
                    "spool_id": sid,
                    "spoolman_id": sm_id,
                    "method": "PUT_USE",
                    "grams_pushed": total_pushed_g,
                    "remaining_g": latest_rem,
                })
            else:
                skipped.append({"spool_id": sid, "spoolman_id": sm_id, "reason": "up_to_date"})
    finally:
        if sync_commits:
            with inventory._inventory_lock(inv_path):
                doc = inventory._read_doc_unlocked(inv_path)
                for sp in doc["spools"]:
                    commit = sync_commits.get(sp.get("spool_id"))
                    if not commit:
                        continue
                    remaining_counts: Counter = Counter(commit["mark_counts"])
                    for entry in sp.get("usage_log") or []:
                        key = (entry.get("ts"), entry.get("job_id"), entry.get("grams_used"))
                        if remaining_counts.get(key, 0) > 0 and entry.get("spoolman_synced") is False:
                            entry["spoolman_synced"] = True
                            remaining_counts[key] -= 1
                    ext = sp.setdefault("external_refs", {})
                    ext["spoolman_last_synced_remaining_g"] = commit["last_synced_remaining_g"]
                    sp["updated_at"] = now_str
                doc["updated_at"] = now_str
                inventory._write_doc_atomic(inv_path, doc)

    return {
        "direction": "push",
        "pushed": pushed,
        "skipped": skipped,
        "conflicts": conflicts,
        "warnings": warnings,
    }
