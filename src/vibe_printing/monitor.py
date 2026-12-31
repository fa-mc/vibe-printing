"""Adaptive 3D print monitoring state machine, session storage, and safety policy engine."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from . import bambu_cam, bambu_lan, inventory, monitor_cv, monitor_profile, slicer
from .config import Settings

VALID_LIGHT_POLICIES = {"keep_on", "flash_and_restore", "manual"}
VALID_VERDICTS = {"ok", "occluded", "warn", "suspect", "fail_moderate", "fail_critical"}

DEBOUNCE_WINDOW_S = 10.0
TELEMETRY_REUSE_WINDOW_S = 60.0
FLASH_AE_SETTLE_S = 2.5
MAX_ROUTINE_FRAMES_KEPT = 10
POST_RESUME_COOLDOWN_LAYERS = 3
CRITICAL_AUTO_PAUSE_CONF = 0.88
MODERATE_AUTO_PAUSE_CONF = 0.80


def _monitor_root(settings: Settings) -> Path:
    return settings.workspace_root / ".runtime" / "monitor"


def _roi_config_path(settings: Settings) -> Path:
    return _monitor_root(settings) / "camera_roi.json"


def _active_session_file(settings: Settings) -> Path:
    return _monitor_root(settings) / "active_session.txt"


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(path)


def _resolve_session_id(settings: Settings, session_id: str | None) -> str:
    if session_id:
        return session_id
    active = _active_session_file(settings)
    if active.is_file():
        sid = active.read_text(encoding="utf-8").strip()
        if sid:
            return sid
    raise FileNotFoundError("No active print monitor session. Call start_print_monitor first.")


def _load_session(settings: Settings, session_id: str | None) -> tuple[Path, dict[str, Any], dict[str, Any]]:
    sid = _resolve_session_id(settings, session_id)
    sdir = _monitor_root(settings) / sid
    state_path = sdir / "state.json"
    plan_path = sdir / "plan.json"
    if not state_path.is_file() or not plan_path.is_file():
        raise FileNotFoundError(f"Monitor session not found: {sid}")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    return sdir, state, plan


def _save_state(sdir: Path, state: dict[str, Any]) -> None:
    _atomic_write_json(sdir / "state.json", state)


def _prune_rolling_files(folder: Path, protected: set[str], keep_latest: int = MAX_ROUTINE_FRAMES_KEPT) -> None:
    if not folder.is_dir():
        return
    candidates = [
        p for p in folder.iterdir()
        if p.is_file() and str(p.resolve()) not in protected and not p.name.startswith("flagged_")
    ]
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    for stale in candidates[keep_latest:]:
        try:
            stale.unlink()
        except OSError:
            pass


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def _compact_telemetry(t: dict[str, Any]) -> dict[str, Any]:
    return {
        "state": t.get("state"),
        "stage": t.get("stage_name"),
        "stg_cur": t.get("stg_cur"),
        "layer": t.get("layer"),
        "layer_num": t.get("layer_num"),
        "total_layers": t.get("total_layer_num"),
        "progress_pct": t.get("progress_percent"),
        "remaining_min": t.get("remaining_minutes"),
        "nozzle": f"{t.get('nozzle_temp')}/{t.get('nozzle_target')}",
        "bed": f"{t.get('bed_temp')}/{t.get('bed_target')}",
        "fans_cmd_pct": t.get("fans_commanded_pct"),
        "chamber_light": t.get("chamber_light"),
        "print_error": t.get("print_error", 0),
        "hms_errors": t.get("hms_errors", []),
    }


def _fmt_temp(val: Any) -> str:
    if val is None:
        return "?"
    try:
        f = float(val)
        return str(int(f)) if abs(f - round(f)) < 0.05 else f"{f:.1f}"
    except (TypeError, ValueError):
        return str(val)


def _hud_banner(t: dict[str, Any], phase: str, plan: dict[str, Any], cv: dict[str, Any]) -> str:
    fans = t.get("fans_commanded_pct") or {}
    fil = plan.get("profile", {}).get("filament_type") or "?"
    cv_s = f"CV:{cv.get('anomaly_score', 0):.2f}" if cv.get("cv_available") else "CV:off"
    return (
        f"L{t.get('layer', '?')} ({phase}) | {fil} | "
        f"N:{_fmt_temp(t.get('nozzle_temp'))}/{_fmt_temp(t.get('nozzle_target'))}C "
        f"B:{_fmt_temp(t.get('bed_temp'))}/{_fmt_temp(t.get('bed_target'))}C | "
        f"Fans(cmd):{fans.get('part')}/{fans.get('aux')}/{fans.get('chamber')}% | {cv_s}"
    )


def _compute_next_delay(plan: dict[str, Any], state: dict[str, Any], telemetry: dict[str, Any]) -> int:
    cad = plan["cadence"]
    prof = plan["profile"]
    phase = state["phase"]
    layer_num = int(telemetry.get("layer_num") or 0)
    rem_min = telemetry.get("remaining_minutes")
    rem_s = float(rem_min) * 60.0 if rem_min is not None and rem_min > 0 else None

    if phase in ("PRE_PRINT", "FINISHING"):
        return int(cad["prep_poll_s"])
    if phase == "FIRST_LAYER":
        return int(cad["first_layer_interval_s"])
    if phase == "EARLY_STABILIZATION":
        est_l = monitor_profile.estimated_layer_duration_s(plan, max(layer_num, 1), rem_min)
        return int(round(_clamp(est_l * 1.5, 45.0, 180.0)))
    if phase == "SUSPECT":
        est_l = monitor_profile.estimated_layer_duration_s(plan, max(layer_num, 1), rem_min)
        return int(round(_clamp(est_l, cad["suspect_min_s"], cad["suspect_max_s"])))

    # CRUISE: exponential backoff clamped by archetype ceiling, tall-part Z ceiling, remaining time, & next critical layer.
    streak = max(0, int(state.get("clean_streak", 0)))
    base = float(cad["cruise_min_s"]) * (float(cad["cruise_backoff_factor"]) ** min(streak, 6))
    cap = float(cad["cruise_max_s"])

    tall_z = cad.get("tall_z_threshold_mm")
    tall_cap = cad.get("tall_cruise_max_s")
    z_heights = prof.get("z_heights") or []
    cur_z = z_heights[layer_num - 1] if (z_heights and 1 <= layer_num <= len(z_heights)) else layer_num * 0.2
    if tall_z is not None and tall_cap is not None and cur_z >= float(tall_z):
        cap = min(cap, float(tall_cap))

    delay = _clamp(base, float(cad["cruise_min_s"]), cap)

    # Cap by remaining print duration so short prints aren't overslept.
    if rem_s is not None and rem_s > 0:
        delay = min(delay, max(60.0, rem_s * 0.25))

    # Pin wakeup to the next unvisited critical layer (overhang/bridge/support-interface/next object L1).
    inspected_crit = set(state.get("inspected_critical_layers") or [])
    upcoming = [l for l in (prof.get("critical_layers") or []) if l > layer_num and l not in inspected_crit]
    if upcoming:
        sec_to_next = monitor_profile.estimate_seconds_to_layer(plan, layer_num, upcoming[0], rem_min)
        if sec_to_next > 0:
            delay = min(delay, max(45.0, sec_to_next))

    # Respect blind-spot vision cap.
    last_vis = float(state.get("last_vision_ts") or 0.0)
    if last_vis > 0:
        until_cap = float(cad["blind_spot_vision_cap_s"]) - (time.time() - last_vis)
        delay = min(delay, max(60.0, until_cap))

    return int(round(max(30.0, delay)))


def _capture_with_light_policy(
    settings: Settings,
    sdir: Path,
    state: dict[str, Any],
    plan: dict[str, Any],
    telemetry: dict[str, Any],
    *,
    prefix: str,
    count: int = 1,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Grab frame(s) honoring light_policy ('keep_on' | 'flash_and_restore' | 'manual')."""
    warnings: list[str] = []
    policy = plan.get("light_policy", "keep_on")
    turned_on_temporarily = False

    if policy == "flash_and_restore" and telemetry.get("chamber_light") != "on" and state.get("write_control_available", True):
        res = bambu_lan.set_chamber_light(settings, True)
        if res.get("confirmed"):
            turned_on_temporarily = True
            time.sleep(FLASH_AE_SETTLE_S)
        else:
            if res.get("auth_rejected"):
                state["write_control_available"] = False
            if res.get("warning"):
                warnings.append(res["warning"])

    try:
        saved = bambu_cam.capture_to_files(
            settings,
            sdir / "frames",
            prefix=prefix,
            count=count,
            timeout=10.0,
            spacing_s=2.0 if count > 1 else 0.0,
        )
        return saved, warnings
    finally:
        if turned_on_temporarily:
            try:
                bambu_lan.set_chamber_light(settings, False)
            except Exception:
                pass


def _clean_task_id(raw: Any) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or s == "0":
        return None
    return s


def _resolve_initial_tracked_spool(
    settings: Settings,
    *,
    spool_id: str | None,
    ams_slot: int | None,
    ams_unit: int,
    telemetry: dict[str, Any],
    plan: dict[str, Any],
) -> tuple[str | None, str | None]:
    if spool_id:
        return spool_id, "explicit_spool_id"
    if ams_slot is not None:
        try:
            tray_idx = inventory.resolve_tray_index(ams_slot, ams_unit)
            if tray_idx is not None:
                sp = inventory.find_spool_by_tray(settings, tray_idx)
                if sp is not None:
                    return str(sp["spool_id"]), "explicit_ams_slot"
        except Exception:  # noqa: BLE001
            pass
        return None, "explicit_ams_slot"
    try:
        if telemetry.get("is_actively_printing"):
            active_tray = telemetry.get("active_tray") or {}
            if active_tray.get("tray_index") is not None:
                sp = inventory.find_spool_by_tray(settings, int(active_tray["tray_index"]))
                if sp is not None:
                    return str(sp["spool_id"]), "observed_tray"
        fil_preset = (plan.get("profile") or {}).get("filament_preset") or ""
        if fil_preset:
            matches = inventory.find_spools_by_preset(settings, fil_preset)
            if len(matches) == 1:
                return str(matches[0]["spool_id"]), "preset_fallback"
    except Exception:  # noqa: BLE001
        return None, None
    return None, None


def _update_tracking_from_telemetry(
    settings: Settings,
    state: dict[str, Any],
    telemetry: dict[str, Any],
) -> None:
    gstate = str(telemetry.get("state") or "UNKNOWN")
    if gstate in bambu_lan.ACTIVE_STATES:
        state["saw_active_state"] = True
    if telemetry.get("is_actively_printing"):
        state["saw_active_printing"] = True

    prog = telemetry.get("progress_percent")
    if prog is not None and (
        gstate in bambu_lan.ACTIVE_STATES
        or (gstate == "FAILED" and state.get("saw_active_state"))
    ):
        try:
            clamped = max(0, min(100, int(prog)))
            state["max_progress_pct"] = max(int(state.get("max_progress_pct") or 0), clamped)
        except (TypeError, ValueError):
            pass

    if gstate in bambu_lan.ACTIVE_STATES:
        tid = _clean_task_id(telemetry.get("task_id")) or _clean_task_id(telemetry.get("subtask_id"))
        if tid:
            state["bambu_task_id"] = tid

    if telemetry.get("is_actively_printing"):
        active_tray = telemetry.get("active_tray") or {}
        raw_ti = active_tray.get("tray_index")
        if raw_ti is not None:
            ti = int(raw_ti)
            observed = list(state.get("observed_tray_indices") or [])
            if ti not in observed:
                observed.append(ti)
                state["observed_tray_indices"] = observed
            if len(observed) > 1:
                state["is_multi_filament"] = True
            elif state.get("tracked_spool_source") in (None, "preset_fallback"):
                try:
                    sp = inventory.find_spool_by_tray(settings, ti)
                    if sp is not None:
                        state["tracked_spool_id"] = str(sp["spool_id"])
                        state["tracked_spool_source"] = "observed_tray"
                except Exception:  # noqa: BLE001
                    pass


def _maybe_deduct_inventory(
    settings: Settings,
    state: dict[str, Any],
    plan: dict[str, Any],
    terminal_state: str,
) -> dict[str, Any]:
    """Idempotently deduct filament mass once a print reaches a terminal state."""
    if state.get("inventory_deducted"):
        return {"deducted": False, "reason": "already_deducted"}
    if not state.get("saw_active_state"):
        return {"deducted": False, "reason": "no_active_print_observed"}
    if state.get("is_multi_filament"):
        return {"deducted": False, "reason": "multi_filament_manual_deduction_required"}

    spool_id = state.get("tracked_spool_id")
    expected_g = float(state.get("expected_filament_g") or 0.0)
    if not spool_id or expected_g <= 0.0:
        return {"deducted": False, "reason": "no_tracked_spool_or_weight"}

    max_prog = int(state.get("max_progress_pct") or 0)
    if terminal_state == "FINISH" or (terminal_state == "IDLE" and max_prog >= 95):
        grams = round(expected_g, 2)
        source = "monitor_finish"
    elif terminal_state == "FAILED" and max_prog > 0:
        grams = round(expected_g * (max_prog / 100.0), 2)
        source = "monitor_failed_partial"
    else:
        return {"deducted": False, "reason": f"terminal_state_{terminal_state.lower()}_low_progress"}

    if grams <= 0.0:
        return {"deducted": False, "reason": "zero_grams"}

    task_id = state.get("bambu_task_id")
    job_id = f"bambu:{task_id}" if task_id else f"monitor:{state['session_id']}"
    job_name = (plan.get("profile") or {}).get("job_name") or state["session_id"]

    try:
        res = inventory.record_spool_usage(
            settings,
            str(spool_id),
            grams,
            job_name=str(job_name),
            job_id=job_id,
            source=source,
        )
        state["inventory_deducted"] = True
        state["inventory_deduction"] = res
        return {
            "deducted": not bool(res.get("deduplicated")),
            **res,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "deducted": False,
            "reason": "inventory_error",
            "warning": f"Inventory auto-deduction failed: {exc}",
        }


def _merge_warnings(*items: str | None) -> str | None:
    parts = [s for s in items if s]
    return " | ".join(parts) if parts else None


def start_monitor(
    settings: Settings,
    *,
    sliced_file: str | None = None,
    auto_pause: bool = True,
    light_policy: str = "keep_on",
    session_id: str | None = None,
    notes: str | None = None,
    known_issues: list[str] | None = None,
    spool_id: str | None = None,
    ams_slot: int | None = None,
    ams_unit: int = 1,
) -> dict[str, Any]:
    """Run pre-flight probes, build JobRiskProfile & MonitorPlan, and initialize session state."""
    if light_policy not in VALID_LIGHT_POLICIES:
        raise ValueError(f"light_policy must be one of {sorted(VALID_LIGHT_POLICIES)}")

    sid = session_id or f"mon_{time.strftime('%Y%m%d-%H%M%S')}"
    sdir = _monitor_root(settings) / sid
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "frames").mkdir(exist_ok=True)
    (sdir / "sheets").mkdir(exist_ok=True)

    preflight_warnings: list[str] = []
    telemetry = bambu_lan.get_monitor_telemetry(settings)

    # Auto-discover matching .gcode.3mf from active job if caller omitted sliced_file.
    resolved_3mf: Path | None = None
    if sliced_file:
        p = Path(sliced_file)
        resolved_3mf = p.resolve() if p.is_absolute() else (settings.workspace_root / p).resolve()
        if not resolved_3mf.is_file():
            raise FileNotFoundError(f"Sliced file not found: {sliced_file}")
    elif telemetry.get("job"):
        resolved_3mf = monitor_profile.find_sliced_file_for_job(settings, telemetry["job"])
        if resolved_3mf is None:
            preflight_warnings.append(
                f"No local .gcode.3mf found matching job {telemetry['job']!r}; running in telemetry-fallback cadence mode."
            )

    # Probe chamber light & detect Cloud-mode write restrictions upfront (B1).
    original_light_mode = telemetry.get("chamber_light", "unknown")
    write_control_available = True
    light_changed_by_monitor = False
    if light_policy == "keep_on" and original_light_mode == "off":
        lres = bambu_lan.set_chamber_light(settings, True)
        if lres.get("confirmed"):
            light_changed_by_monitor = True
            telemetry["chamber_light"] = "on"
            time.sleep(FLASH_AE_SETTLE_S)
        else:
            if lres.get("auth_rejected"):
                write_control_available = False
            if lres.get("warning"):
                preflight_warnings.append(lres["warning"])

    # Probe port-6000 LAN camera (graceful degradation if unavailable).
    camera_available = True
    baseline_path: str | None = None
    try:
        probe_files = bambu_cam.capture_to_files(
            settings,
            sdir / "frames",
            prefix="preflight",
            count=1,
            timeout=10.0,
        )
        probe_path = probe_files[0]["path"]
        cv_probe = monitor_cv.analyze_frame(probe_path, roi_config_path=_roi_config_path(settings))
        if cv_probe.get("dark_frame"):
            preflight_warnings.append(
                f"Pre-flight frame is very dark (luma={cv_probe.get('luma_mean')}). Turn on chamber light for reliable vision checks."
            )
        if not telemetry.get("is_actively_printing") and int(telemetry.get("layer_num") or 0) == 0:
            base_dst = sdir / "baseline.jpg"
            base_dst.write_bytes(Path(probe_path).read_bytes())
            baseline_path = str(base_dst.resolve())
    except bambu_cam.CameraError as exc:
        camera_available = False
        preflight_warnings.append(
            f"Camera pre-flight failed ({exc.reason}): {exc}. Continuing with MQTT telemetry-only monitoring until camera responds."
        )

    plan = monitor_profile.build_monitor_plan(
        resolved_3mf,
        telemetry=telemetry,
        session_dir=sdir,
        auto_pause=auto_pause,
        light_policy=light_policy,
        notes=notes,
    )
    _atomic_write_json(sdir / "plan.json", plan)

    initial_phase = "PRE_PRINT"
    if telemetry.get("is_actively_printing"):
        lnum = int(telemetry.get("layer_num") or 1)
        if lnum in (plan["profile"].get("object_first_layers") or [1]):
            initial_phase = "FIRST_LAYER"
        elif lnum <= int(plan["cadence"]["early_stabilization_end_layer"]):
            initial_phase = "EARLY_STABILIZATION"
        else:
            initial_phase = "CRUISE"

    now = time.time()
    gstate_init = str(telemetry.get("state") or "UNKNOWN")
    init_prog = telemetry.get("progress_percent")
    expected_filament_g = float(plan["profile"].get("weight_g") or 0.0)
    if expected_filament_g <= 0.0 and resolved_3mf is not None:
        try:
            expected_filament_g = float(slicer.read_sliced_summary(str(resolved_3mf)).get("filament_grams") or 0.0)
        except Exception:  # noqa: BLE001
            expected_filament_g = 0.0

    observed_trays: list[int] = []
    if telemetry.get("is_actively_printing"):
        at = telemetry.get("active_tray") or {}
        if at.get("tray_index") is not None:
            observed_trays.append(int(at["tray_index"]))

    tracked_spool_id, tracked_spool_source = _resolve_initial_tracked_spool(
        settings,
        spool_id=spool_id,
        ams_slot=ams_slot,
        ams_unit=ams_unit,
        telemetry=telemetry,
        plan=plan,
    )
    init_max_prog = (
        max(0, min(100, int(init_prog)))
        if (init_prog is not None and gstate_init in bambu_lan.ACTIVE_STATES)
        else 0
    )
    init_task_id = (
        (_clean_task_id(telemetry.get("task_id")) or _clean_task_id(telemetry.get("subtask_id")))
        if gstate_init in bambu_lan.ACTIVE_STATES
        else None
    )

    state: dict[str, Any] = {
        "session_id": sid,
        "status": "active",
        "started_at": now,
        "phase": initial_phase,
        "auto_pause": bool(auto_pause),
        "write_control_available": write_control_available,
        "camera_available": camera_available,
        "camera_error_streak": 0 if camera_available else 1,
        "original_light_mode": original_light_mode,
        "light_changed_by_monitor": light_changed_by_monitor,
        "paused_by_monitor": False,
        "was_paused": telemetry.get("state") == "PAUSE",
        "post_resume_cooldown_until_layer": 0,
        "seen_hms_codes": list(telemetry.get("hms_codes") or []),
        "thermal_drift_streak": 0,
        "last_layer_num": int(telemetry.get("layer_num") or 0),
        "last_layer_change_ts": now,
        "last_progress_pct": init_prog,
        "initial_gcode_state": gstate_init,
        "saw_active_state": gstate_init in bambu_lan.ACTIVE_STATES,
        "saw_active_printing": bool(telemetry.get("is_actively_printing")),
        "max_progress_pct": init_max_prog,
        "expected_filament_g": round(expected_filament_g, 2),
        "is_multi_filament": bool(plan["profile"].get("is_multi_filament")),
        "tracked_spool_id": tracked_spool_id,
        "tracked_spool_source": tracked_spool_source,
        "observed_tray_indices": observed_trays,
        "bambu_task_id": init_task_id,
        "inventory_deducted": False,
        "inventory_deduction": None,
        "last_check_ts": 0.0,
        "last_telemetry_ts": now,
        "last_telemetry": telemetry,
        "last_vision_ts": 0.0,
        "last_next_check_s": int(plan["cadence"]["prep_poll_s"]),
        "clean_streak": 0,
        "suspect_strikes": 0,
        "request_burst": False,
        "baseline_path": baseline_path,
        "prev_clean_path": None,
        "prev_clean_layer": None,
        "latest_frame_path": None,
        "latest_composite_path": None,
        "latest_layer_inspected": 0,
        "active_object_first_layer": 1,
        "inspected_object_first_layers": [],
        "inspected_critical_layers": [],
        "checks_count": 0,
        "vision_calls": {"tier2": 0, "tier3": 0},
        "warnings": list(preflight_warnings),
        "known_issues": [str(x).strip() for x in (known_issues or []) if str(x).strip()],
        "history": [],
    }
    next_s = _compute_next_delay(plan, state, telemetry)
    if initial_phase == "FIRST_LAYER":
        next_s = min(next_s, 30)
    state["last_next_check_s"] = next_s
    _save_state(sdir, state)

    _monitor_root(settings).mkdir(parents=True, exist_ok=True)
    _active_session_file(settings).write_text(sid, encoding="utf-8")

    return {
        "session_id": sid,
        "phase": initial_phase,
        "auto_pause": bool(auto_pause),
        "write_control_available": write_control_available,
        "camera_available": camera_available,
        "cv_available": monitor_cv.HAS_CV,
        "light_policy": light_policy,
        "next_check_s": next_s,
        "telemetry": _compact_telemetry(telemetry),
        "plan_summary": {
            "source": plan["profile"]["source"],
            "sliced_file": plan["profile"]["sliced_file"],
            "job_name": plan["profile"]["job_name"],
            "archetypes": plan["archetypes"],
            "total_layers": plan["profile"]["total_layers"],
            "height_mm": plan["profile"]["height_mm"],
            "object_count": plan["profile"]["object_count"],
            "is_seq_print": plan["profile"]["is_seq_print"],
            "object_first_layers": plan["profile"]["object_first_layers"],
            "critical_layers": plan["profile"]["critical_layers"],
            "planned_pause_layers": plan["profile"]["planned_pause_layers"],
            "filament_type": plan["profile"]["filament_type"],
            "filament_color": plan["profile"]["filament_color"],
            "cadence": plan["cadence"],
            "vision_brief": plan["vision_brief"],
        },
        "warnings": preflight_warnings,
    }


def _restore_light_if_needed(settings: Settings, state: dict[str, Any], plan: dict[str, Any]) -> str | None:
    if (
        plan.get("light_policy") == "keep_on"
        and state.get("light_changed_by_monitor")
        and state.get("original_light_mode") == "off"
    ):
        try:
            res = bambu_lan.set_chamber_light(settings, False)
            state["light_changed_by_monitor"] = False
            return res.get("warning")
        except Exception as exc:  # noqa: BLE001
            return f"Could not restore chamber light off: {exc}"
    return None


def monitor_check(
    settings: Settings,
    *,
    session_id: str | None = None,
    force_vision: bool = False,
) -> dict[str, Any]:
    """Run one adaptive Tier-0 (MQTT) + Tier-1 (Camera + CV) check and return the next action."""
    sdir, state, plan = _load_session(settings, session_id)
    now = time.time()

    # Debounce duplicate wakeups within <10s (review finding E4: duplicate timer storm protection).
    elapsed = now - float(state.get("last_check_ts") or 0.0)
    if not force_vision and state.get("last_check_ts") and elapsed < DEBOUNCE_WINDOW_S:
        rem = max(15, int(round(float(state.get("last_next_check_s") or 60) - elapsed)))
        return {
            "session_id": state["session_id"],
            "decision": "sleep",
            "debounced": True,
            "phase": state["phase"],
            "next_check_s": rem,
            "reason": f"Debounced duplicate wakeup ({elapsed:.1f}s since last check).",
        }

    telemetry = bambu_lan.get_monitor_telemetry(settings)
    state["last_check_ts"] = now
    state["last_telemetry_ts"] = now
    state["last_telemetry"] = telemetry
    state["checks_count"] = int(state.get("checks_count", 0)) + 1
    _update_tracking_from_telemetry(settings, state, telemetry)

    gstate = telemetry["state"]
    layer_num = int(telemetry.get("layer_num") or 0)
    compact_t = _compact_telemetry(telemetry)

    # 1. Terminal states (FINISH / IDLE / FAILED)
    if gstate in ("FINISH", "IDLE"):
        warn = _restore_light_if_needed(settings, state, plan)
        deduction = _maybe_deduct_inventory(settings, state, plan, gstate)
        state["status"] = "completed"
        state["phase"] = "DONE"
        _save_state(sdir, state)
        return {
            "session_id": state["session_id"],
            "decision": "stop_monitoring",
            "phase": "DONE",
            "reason": f"Print ended in state {gstate}.",
            "telemetry": compact_t,
            "inventory_deduction": deduction,
            "warning": _merge_warnings(warn, deduction.get("warning"), deduction.get("spoolman_warning")),
            "summary": {
                "checks": state["checks_count"],
                "vision_calls": state["vision_calls"],
                "elapsed_min": round((now - float(state["started_at"])) / 60.0, 1),
            },
        }

    if gstate == "FAILED":
        warn = _restore_light_if_needed(settings, state, plan)
        deduction = _maybe_deduct_inventory(settings, state, plan, "FAILED")
        state["status"] = "failed"
        state["phase"] = "FAILED"
        _save_state(sdir, state)
        return {
            "session_id": state["session_id"],
            "decision": "alert_and_stop",
            "phase": "FAILED",
            "reason": "Printer reported FAILED state.",
            "telemetry": compact_t,
            "inventory_deduction": deduction,
            "warning": _merge_warnings(warn, deduction.get("warning"), deduction.get("spoolman_warning")),
        }

    # 2. Pause states (monitor-initiated vs planned vs hardware error vs user pause)
    if gstate == "PAUSE":
        state["was_paused"] = True
        if state.get("paused_by_monitor"):
            _save_state(sdir, state)
            return {
                "session_id": state["session_id"],
                "decision": "await_user",
                "phase": "PAUSED",
                "reason": "Print is paused by monitor; waiting for user inspection/decision.",
                "telemetry": compact_t,
            }
        pause_kind = telemetry.get("pause_kind")
        planned_layers = set(plan["profile"].get("planned_pause_layers") or [])
        is_planned = pause_kind == "planned" or any(abs(layer_num - pl) <= 1 for pl in planned_layers)
        if is_planned:
            state["last_next_check_s"] = 120
            _save_state(sdir, state)
            return {
                "session_id": state["session_id"],
                "decision": "planned_pause_wait",
                "phase": "PAUSED",
                "next_check_s": 120,
                "reason": f"Planned G-code / post-processing pause at layer {layer_num} ({telemetry['stage_name']}).",
                "telemetry": compact_t,
            }
        if pause_kind == "error":
            state["last_next_check_s"] = 120
            _save_state(sdir, state)
            return {
                "session_id": state["session_id"],
                "decision": "alert_user",
                "phase": "PAUSED",
                "next_check_s": 120,
                "reason": f"Printer paused due to hardware/print error: {telemetry['stage_name']}.",
                "telemetry": compact_t,
            }
        state["last_next_check_s"] = 120
        _save_state(sdir, state)
        return {
            "session_id": state["session_id"],
            "decision": "paused_wait",
            "phase": "PAUSED",
            "next_check_s": 120,
            "reason": f"Print manually paused ({telemetry['stage_name']}); polling slowly for resume.",
            "telemetry": compact_t,
        }

    # Detect user resume (PAUSE -> RUNNING): reset visual baseline & apply cooldown so monitor won't re-pause on same flaw.
    if state.get("was_paused") and gstate == "RUNNING":
        state["was_paused"] = False
        state["paused_by_monitor"] = False
        state["prev_clean_path"] = None
        state["prev_clean_layer"] = None
        state["suspect_strikes"] = 0
        state["post_resume_cooldown_until_layer"] = layer_num + POST_RESUME_COOLDOWN_LAYERS

    # 3. Non-printing transient states: PRE_PRINT (heating/ABL/homing) and mid-print AMS filament swaps (B7).
    if telemetry.get("is_filament_swap"):
        delay = int(plan["cadence"]["filament_swap_poll_s"])
        state["last_next_check_s"] = delay
        _save_state(sdir, state)
        return {
            "session_id": state["session_id"],
            "decision": "sleep",
            "phase": state["phase"],
            "next_check_s": delay,
            "reason": f"Transient filament swap ({telemetry['stage_name']}); skipping camera/CV.",
            "telemetry": compact_t,
        }

    if not telemetry.get("is_actively_printing"):
        total_layers = int(telemetry.get("total_layer_num") or plan["profile"].get("total_layers") or 0)
        prog_pct = int(telemetry.get("progress_percent") or 0)
        n_tgt = telemetry.get("nozzle_target")
        try:
            nozzle_off = n_tgt is None or float(n_tgt) == 0.0
        except (TypeError, ValueError):
            nozzle_off = True
        is_finishing = bool(
            state.get("phase") == "FINISHING"
            or (
                state.get("saw_active_printing")
                and ((total_layers > 0 and layer_num >= total_layers) or (prog_pct >= 98 and nozzle_off))
            )
        )
        delay = int(plan["cadence"]["prep_poll_s"])
        state["last_next_check_s"] = delay
        if is_finishing:
            state["phase"] = "FINISHING"
            _save_state(sdir, state)
            return {
                "session_id": state["session_id"],
                "decision": "sleep",
                "phase": "FINISHING",
                "next_check_s": delay,
                "reason": f"End G-code / finishing routine active ({telemetry['stage_name']}, layer={layer_num}); waiting for FINISH.",
                "telemetry": compact_t,
            }
        state["phase"] = "PRE_PRINT"
        # Capture 1 empty-bed baseline once prep reaches hotend heat / nozzle clean if not yet captured.
        if not state.get("baseline_path") and not state.get("saw_active_printing") and telemetry.get("stg_cur") in {7, 8, 14}:
            try:
                saved, _ = _capture_with_light_policy(settings, sdir, state, plan, telemetry, prefix="baseline", count=1)
                base_dst = sdir / "baseline.jpg"
                base_dst.write_bytes(Path(saved[0]["path"]).read_bytes())
                state["baseline_path"] = str(base_dst.resolve())
            except bambu_cam.CameraError:
                pass
        _save_state(sdir, state)
        return {
            "session_id": state["session_id"],
            "decision": "sleep",
            "phase": "PRE_PRINT",
            "next_check_s": delay,
            "reason": f"Pre-print routine active ({telemetry['stage_name']}, layer={layer_num}); waiting for active printing.",
            "telemetry": compact_t,
        }

    # 4. Actively printing (state == RUNNING, stg_cur == 0, layer_num >= 1) — Tier-0 telemetry anomaly guards.
    telemetry_alerts: list[str] = []
    seen_hms = set(state.get("seen_hms_codes") or [])
    new_hms = [h for h in (telemetry.get("hms_errors") or []) if h["code"] not in seen_hms]
    if new_hms:
        state["seen_hms_codes"] = sorted(seen_hms | {h["code"] for h in new_hms})
        telemetry_alerts.append(
            "New HMS error(s): " + "; ".join(f"{h['code']} ({h['message']})" for h in new_hms)
        )
    if telemetry.get("print_error"):
        telemetry_alerts.append(f"print_error={telemetry['print_error']}")

    # Sustained thermal drift check (2 consecutive checks >12C nozzle or >8C bed droop while printing).
    nt, n_tgt = telemetry.get("nozzle_temp"), telemetry.get("nozzle_target")
    bt, b_tgt = telemetry.get("bed_temp"), telemetry.get("bed_target")
    thermal_bad = False
    if nt is not None and n_tgt and n_tgt >= 150 and abs(float(nt) - float(n_tgt)) > 12.0:
        thermal_bad = True
    if bt is not None and b_tgt and b_tgt >= 40 and (float(b_tgt) - float(bt)) > 8.0:
        thermal_bad = True
    state["thermal_drift_streak"] = int(state.get("thermal_drift_streak", 0)) + 1 if thermal_bad else 0
    if state["thermal_drift_streak"] >= 2:
        telemetry_alerts.append(f"Sustained thermal drift (nozzle {nt}/{n_tgt}C, bed {bt}/{b_tgt}C)")

    # Progress / layer stall detection.
    if layer_num != int(state.get("last_layer_num") or 0) or telemetry.get("progress_percent") != state.get("last_progress_pct"):
        state["last_layer_num"] = layer_num
        state["last_progress_pct"] = telemetry.get("progress_percent")
        state["last_layer_change_ts"] = now
    est_layer_s = monitor_profile.estimated_layer_duration_s(plan, layer_num, telemetry.get("remaining_minutes"))
    stall_limit_s = max(2.5 * est_layer_s, 300.0)
    stalled = (now - float(state.get("last_layer_change_ts") or now)) > stall_limit_s
    if stalled:
        telemetry_alerts.append(f"Layer {layer_num} stalled for {int(now - float(state['last_layer_change_ts']))}s (est {int(est_layer_s)}s)")

    # 5. Update phase & detect per-object Layer 1 re-entry (B5).
    obj_firsts = sorted(plan["profile"].get("object_first_layers") or [1])
    current_obj_start = max((ol for ol in obj_firsts if ol <= layer_num), default=1)
    if current_obj_start != int(state.get("active_object_first_layer") or 1):
        # Entered a new object in print-by-object sequence! Reset to FIRST_LAYER and clear old object's prev_clean.
        state["active_object_first_layer"] = current_obj_start
        state["prev_clean_path"] = None
        state["prev_clean_layer"] = None
        state["clean_streak"] = 0

    layers_into_obj = layer_num - current_obj_start + 1
    if int(state.get("suspect_strikes", 0)) > 0:
        state["phase"] = "SUSPECT"
    elif layers_into_obj == 1:
        state["phase"] = "FIRST_LAYER"
    elif layers_into_obj <= int(plan["cadence"]["early_stabilization_end_layer"]):
        state["phase"] = "EARLY_STABILIZATION"
    else:
        state["phase"] = "CRUISE"

    # Hard HMS / thermal fault alerts immediately even if camera is down.
    hard_telemetry_fault = bool(new_hms or telemetry.get("print_error") or state["thermal_drift_streak"] >= 2)
    if hard_telemetry_fault and not force_vision and not state.get("camera_available", True):
        delay = 60
        state["last_next_check_s"] = delay
        _save_state(sdir, state)
        return {
            "session_id": state["session_id"],
            "decision": "alert_user",
            "phase": state["phase"],
            "next_check_s": delay,
            "reason": "; ".join(telemetry_alerts),
            "telemetry": compact_t,
        }

    # 6. Tier-1 Camera Capture + Lightweight CV Pre-Filter
    frames_to_grab = 2 if (state["phase"] == "SUSPECT" or state.get("request_burst")) else 1
    state["request_burst"] = False
    capture_warnings: list[str] = []
    try:
        saved_frames, capture_warnings = _capture_with_light_policy(
            settings,
            sdir,
            state,
            plan,
            telemetry,
            prefix=f"L{layer_num:03d}",
            count=frames_to_grab,
        )
        state["camera_available"] = True
        state["camera_error_streak"] = 0
        current_frame = saved_frames[-1]["path"]
        state["latest_frame_path"] = current_frame
    except bambu_cam.CameraError as exc:
        state["camera_error_streak"] = int(state.get("camera_error_streak", 0)) + 1
        state["camera_available"] = False
        delay = _compute_next_delay(plan, state, telemetry)
        state["last_next_check_s"] = delay
        _save_state(sdir, state)
        decision = "alert_user" if (hard_telemetry_fault or state["camera_error_streak"] >= 3) else "sleep"
        reason = f"Camera capture failed ({exc.reason}, streak={state['camera_error_streak']}): {exc}"
        if telemetry_alerts:
            reason = "; ".join(telemetry_alerts) + " | " + reason
        return {
            "session_id": state["session_id"],
            "decision": decision,
            "phase": state["phase"],
            "next_check_s": delay,
            "reason": reason,
            "telemetry": compact_t,
        }

    prev_clean_layer = state.get("prev_clean_layer")
    delta_layers = max(0, layer_num - int(prev_clean_layer)) if prev_clean_layer is not None else None
    cv_signals = monitor_cv.analyze_frame(
        current_frame,
        prev_clean_path=state.get("prev_clean_path"),
        roi_config_path=_roi_config_path(settings),
        dark_filament=bool(plan.get("dark_filament")),
        delta_layers=delta_layers,
    )

    if cv_signals.get("dark_frame") and not force_vision:
        delay = 60
        state["last_next_check_s"] = delay
        _save_state(sdir, state)
        return {
            "session_id": state["session_id"],
            "decision": "alert_user",
            "phase": state["phase"],
            "next_check_s": delay,
            "reason": (
                f"Camera frame is too dark for inspection (luma={cv_signals.get('luma_mean')}). "
                "Turn on the chamber light (or set light_policy='keep_on')."
            ),
            "telemetry": compact_t,
            "cv_signals": cv_signals,
            "warnings": capture_warnings,
        }

    # 7. Decide whether to sleep (0 vision tokens) or escalate to Tier 2 / Tier 3 vision.
    inspected_crit = set(state.get("inspected_critical_layers") or [])
    crossed_crit = [
        l for l in (plan["profile"].get("critical_layers") or [])
        if l <= layer_num and l not in inspected_crit
    ]
    time_since_vision = now - float(state.get("last_vision_ts") or 0.0)
    blind_cap_due = time_since_vision >= float(plan["cadence"]["blind_spot_vision_cap_s"])

    vision_reasons: list[str] = []
    if force_vision:
        vision_reasons.append("forced_recheck")
    if state["phase"] == "FIRST_LAYER":
        vision_reasons.append("first_layer_mandatory")
    if state["phase"] == "EARLY_STABILIZATION" and int(state.get("latest_layer_inspected") or 0) < current_obj_start + 1:
        vision_reasons.append("early_stabilization_checkpoint")
    if crossed_crit:
        vision_reasons.append(f"critical_layers:{crossed_crit}")
    if state["phase"] == "SUSPECT":
        vision_reasons.append(f"suspect_strike_{state['suspect_strikes']}_recheck")
    if cv_signals.get("trigger_triage"):
        vision_reasons.append("cv_anomaly:" + ",".join(cv_signals.get("reasons") or []))
    if telemetry_alerts:
        vision_reasons.append("telemetry:" + ";".join(telemetry_alerts))
    if blind_cap_due:
        vision_reasons.append("blind_spot_cap_due")

    if not vision_reasons:
        # Clean zero-token cruise tick!
        state["clean_streak"] = int(state.get("clean_streak", 0)) + 1
        delay = _compute_next_delay(plan, state, telemetry)
        state["last_next_check_s"] = delay
        _prune_rolling_files(
            sdir / "frames",
            protected={p for p in (state.get("baseline_path"), state.get("prev_clean_path"), current_frame) if p},
        )
        _save_state(sdir, state)
        return {
            "session_id": state["session_id"],
            "decision": "sleep",
            "phase": state["phase"],
            "next_check_s": delay,
            "reason": "Telemetry and local CV nominal; skipping vision.",
            "telemetry": compact_t,
            "cv_signals": cv_signals,
            "warnings": capture_warnings,
        }

    # Build 1 single compact 4-panel composite contact sheet for vision inspection.
    ref_img = plan["profile"].get("ref_image_path") or state.get("baseline_path")
    ref_label = "Expected Plate Render" if plan["profile"].get("ref_image_path") else "Empty-Bed Baseline"
    prev_lbl = f"Prev Clean (L{state['prev_clean_layer']})" if state.get("prev_clean_layer") else "Prev Clean"
    sheet_name = f"L{layer_num:03d}_{time.strftime('%H%M%S')}.jpg"
    composite_path = monitor_cv.build_contact_sheet(
        sdir / "sheets" / sheet_name,
        current_frame,
        prev_clean_path=state.get("prev_clean_path"),
        ref_path=ref_img,
        hud_text=_hud_banner(telemetry, state["phase"], plan, cv_signals),
        prev_label=prev_lbl,
        ref_label=ref_label,
        roi_config_path=_roi_config_path(settings),
    )
    state["latest_composite_path"] = composite_path
    state["latest_layer_inspected"] = layer_num
    if crossed_crit:
        state["inspected_critical_layers"] = sorted(inspected_crit | set(crossed_crit))

    # Tier 3 directly on Strike-2 suspect re-check or hard telemetry fault; otherwise Tier 2 triage first.
    decision = (
        "inspect_tier3"
        if (hard_telemetry_fault or (state["phase"] == "SUSPECT" and int(state.get("suspect_strikes", 0)) >= 1))
        else "inspect_tier2"
    )
    state["last_next_check_s"] = _compute_next_delay(plan, state, telemetry)
    _save_state(sdir, state)

    known = [str(x) for x in (state.get("known_issues") or []) if str(x).strip()]
    known_clause = (
        f" User-approved known cosmetic issues (do NOT flag unless worsening): {'; '.join(known)}."
        if known
        else ""
    )
    inspector_context = (
        f"{plan['vision_brief']}{known_clause} "
        f"Current state: Layer {telemetry['layer']} ({state['phase']}), "
        f"Nozzle {telemetry['nozzle_temp']}/{telemetry['nozzle_target']}C, "
        f"Bed {telemetry['bed_temp']}/{telemetry['bed_target']}C, "
        f"Trigger: {', '.join(vision_reasons)}."
    )
    return {
        "session_id": state["session_id"],
        "decision": decision,
        "phase": state["phase"],
        "triggers": vision_reasons,
        "telemetry_alerts": telemetry_alerts,
        "telemetry": compact_t,
        "cv_signals": cv_signals,
        "composite_path": composite_path,
        "current_frame_path": current_frame,
        "prev_clean_path": state.get("prev_clean_path"),
        "inspector_context": inspector_context,
        "warnings": capture_warnings,
    }


def record_verdict(
    settings: Settings,
    *,
    verdict: str,
    confidence: float,
    tier: int,
    failure_modes: list[str] | None = None,
    evidence: str = "",
    session_id: str | None = None,
) -> dict[str, Any]:
    """Record a vision subagent verdict, update strikes/baselines, and return the next action."""
    if verdict not in VALID_VERDICTS:
        raise ValueError(f"verdict must be one of {sorted(VALID_VERDICTS)}")
    if tier not in (2, 3):
        raise ValueError("tier must be 2 or 3")
    conf = _clamp(float(confidence), 0.0, 1.0)
    modes = [str(m) for m in (failure_modes or [])]

    sdir, state, plan = _load_session(settings, session_id)
    now = time.time()
    state["last_vision_ts"] = now
    tier_key = f"tier{tier}"
    state["vision_calls"][tier_key] = int(state["vision_calls"].get(tier_key, 0)) + 1

    cached_t = state.get("last_telemetry")
    cached_ts = float(state.get("last_telemetry_ts") or 0.0)
    if isinstance(cached_t, dict) and cached_ts > 0.0 and (now - cached_ts) <= TELEMETRY_REUSE_WINDOW_S:
        telemetry = cached_t
    else:
        telemetry = bambu_lan.get_monitor_telemetry(settings)
        state["last_telemetry"] = telemetry
        state["last_telemetry_ts"] = now
    layer_num = int(telemetry.get("layer_num") or state.get("latest_layer_inspected") or 0)
    in_cooldown = layer_num <= int(state.get("post_resume_cooldown_until_layer") or 0)

    state["history"].append({
        "ts": now,
        "layer": layer_num,
        "tier": tier,
        "verdict": verdict,
        "confidence": conf,
        "failure_modes": modes,
        "evidence": evidence[:240],
    })
    state["history"] = state["history"][-50:]

    action = "continue"
    reason = ""

    if verdict == "ok":
        if state.get("latest_frame_path") and Path(state["latest_frame_path"]).is_file():
            prev_dst = sdir / "prev_clean.jpg"
            prev_dst.write_bytes(Path(state["latest_frame_path"]).read_bytes())
            state["prev_clean_path"] = str(prev_dst.resolve())
            state["prev_clean_layer"] = layer_num
        state["clean_streak"] = int(state.get("clean_streak", 0)) + 1
        state["suspect_strikes"] = 0
        if state["phase"] == "SUSPECT":
            state["phase"] = "CRUISE"
        next_s = _compute_next_delay(plan, state, telemetry)
        reason = "Clean visual inspection; continuing adaptive schedule."

    elif verdict == "occluded":
        state["request_burst"] = True
        next_s = 20
        action = "retry_occluded"
        reason = "View occluded by toolhead; retrying briefly with a 2-frame burst without adding strikes."

    elif verdict == "warn":
        if state.get("latest_frame_path") and Path(state["latest_frame_path"]).is_file():
            prev_dst = sdir / "prev_clean.jpg"
            prev_dst.write_bytes(Path(state["latest_frame_path"]).read_bytes())
            state["prev_clean_path"] = str(prev_dst.resolve())
            state["prev_clean_layer"] = layer_num
        state["suspect_strikes"] = 0
        if state["phase"] == "SUSPECT":
            state["phase"] = "CRUISE"
        next_s = _compute_next_delay(plan, state, telemetry)
        action = "warn_user"
        reason = f"Minor non-critical issue ({', '.join(modes) or 'cosmetic'}); logging warning without pausing."

    elif verdict == "fail_critical":
        _flag_evidence(sdir, state)
        if tier == 2:
            # Same-wakeup Tier-3 confirmation for catastrophic Strike 1 (don't wait while hotend floods!).
            state["suspect_strikes"] = max(1, int(state.get("suspect_strikes", 0)) + 1)
            state["phase"] = "SUSPECT"
            action = "escalate_tier3_now"
            next_s = 0
            reason = f"Tier-2 flagged critical failure ({', '.join(modes)}); confirm immediately with Tier-3 vision."
        else:
            if conf >= CRITICAL_AUTO_PAUSE_CONF:
                if state.get("auto_pause") and state.get("write_control_available", True):
                    action = "auto_pause"
                    reason = f"Tier-3 confirmed critical failure ({', '.join(modes)}, conf={conf:.2f}); call pause_print(by_monitor=True)."
                else:
                    action = "alert_user_urgent"
                    reason = (
                        f"Tier-3 confirmed critical failure ({', '.join(modes)}, conf={conf:.2f}), "
                        "but auto-pause is disabled or write control unavailable — alert user immediately to pause!"
                    )
                next_s = 0
            else:
                state["suspect_strikes"] = int(state.get("suspect_strikes", 0)) + 1
                state["phase"] = "SUSPECT"
                action = "recheck_soon"
                next_s = _compute_next_delay(plan, state, telemetry)
                reason = f"Tier-3 critical confidence ({conf:.2f}) below {CRITICAL_AUTO_PAUSE_CONF}; scheduling quick progression recheck."

    else:
        # 'suspect' or 'fail_moderate' -> 2-strike worsening policy
        _flag_evidence(sdir, state)
        if in_cooldown and verdict != "fail_critical":
            action = "warn_user"
            state["suspect_strikes"] = 0
            next_s = _compute_next_delay(plan, state, telemetry)
            reason = f"Moderate/suspect finding during post-resume cooldown (until L{state['post_resume_cooldown_until_layer']}); warning only."
        else:
            state["suspect_strikes"] = int(state.get("suspect_strikes", 0)) + 1
            state["clean_streak"] = 0
            state["phase"] = "SUSPECT"

            if state["suspect_strikes"] == 1:
                action = "recheck_soon"
                next_s = _compute_next_delay(plan, state, telemetry)
                reason = f"Strike 1 ({verdict}: {', '.join(modes)}); rechecking in {next_s}s to confirm progression."
            elif tier == 2:
                action = "escalate_tier3_now"
                next_s = 0
                reason = f"Strike {state['suspect_strikes']} at Tier 2; escalating to Tier 3 confirmation."
            elif verdict == "fail_moderate" and conf >= MODERATE_AUTO_PAUSE_CONF:
                if state.get("auto_pause") and state.get("write_control_available", True):
                    action = "auto_pause"
                    reason = (
                        f"Tier-3 confirmed worsening moderate failure on strike {state['suspect_strikes']} "
                        f"({', '.join(modes)}, conf={conf:.2f}); call pause_print(by_monitor=True)."
                    )
                else:
                    action = "alert_user_urgent"
                    reason = (
                        f"Tier-3 confirmed worsening moderate failure ({', '.join(modes)}, conf={conf:.2f}), "
                        "but auto-pause is disabled/unavailable — alert user to inspect/pause."
                    )
                next_s = 0
            else:
                action = "alert_user"
                next_s = _compute_next_delay(plan, state, telemetry)
                reason = f"Persistent suspect condition (strike {state['suspect_strikes']}, conf={conf:.2f}); alerting user and keeping tight watch."

    state["last_next_check_s"] = next_s
    protected = {p for p in (state.get("baseline_path"), state.get("prev_clean_path"), state.get("latest_frame_path")) if p}
    _prune_rolling_files(sdir / "frames", protected=protected)
    _prune_rolling_files(sdir / "sheets", protected={p for p in (state.get("latest_composite_path"),) if p})
    _save_state(sdir, state)

    return {
        "session_id": state["session_id"],
        "action": action,
        "phase": state["phase"],
        "suspect_strikes": state["suspect_strikes"],
        "next_check_s": next_s,
        "reason": reason,
        "evidence_paths": {
            "composite": state.get("latest_composite_path"),
            "current_frame": state.get("latest_frame_path"),
            "prev_clean": state.get("prev_clean_path"),
        },
        "never_auto_stop": True,
    }


def _flag_evidence(sdir: Path, state: dict[str, Any]) -> None:
    """Copy flagged current frame & contact sheet with `flagged_` prefix so rolling pruning keeps them."""
    stamp = time.strftime("%H%M%S")
    for key, folder in (("latest_frame_path", "frames"), ("latest_composite_path", "sheets")):
        raw = state.get(key)
        if raw and Path(raw).is_file():
            src = Path(raw)
            dst = sdir / folder / f"flagged_{stamp}_{src.name}"
            if not dst.exists():
                try:
                    dst.write_bytes(src.read_bytes())
                except OSError:
                    pass


def acknowledge_issue(
    settings: Settings,
    note: str,
    *,
    session_id: str | None = None,
    clear_strikes: bool = True,
) -> dict[str, Any]:
    """Record a user-approved cosmetic defect so future vision checks don't re-flag it unless worsening."""
    cleaned = note.strip()
    if not cleaned:
        raise ValueError("note must be a non-empty description of the approved cosmetic issue.")
    sdir, state, plan = _load_session(settings, session_id)
    known = list(state.get("known_issues") or [])
    if cleaned not in known:
        known.append(cleaned)
    state["known_issues"] = known

    if clear_strikes:
        state["suspect_strikes"] = 0
        if state.get("phase") == "SUSPECT":
            obj_start = int(state.get("active_object_first_layer") or 1)
            cur_layer = int(state.get("latest_layer_inspected") or state.get("last_layer_num") or 1)
            layers_into_obj = cur_layer - obj_start + 1
            if layers_into_obj <= 1:
                state["phase"] = "FIRST_LAYER"
            elif layers_into_obj <= int(plan["cadence"]["early_stabilization_end_layer"]):
                state["phase"] = "EARLY_STABILIZATION"
            else:
                state["phase"] = "CRUISE"
        if state.get("latest_frame_path") and Path(state["latest_frame_path"]).is_file():
            prev_dst = sdir / "prev_clean.jpg"
            prev_dst.write_bytes(Path(state["latest_frame_path"]).read_bytes())
            state["prev_clean_path"] = str(prev_dst.resolve())
            state["prev_clean_layer"] = int(state.get("latest_layer_inspected") or state.get("last_layer_num") or 0)

    _save_state(sdir, state)
    return {
        "session_id": state["session_id"],
        "phase": state["phase"],
        "suspect_strikes": state["suspect_strikes"],
        "known_issues": state["known_issues"],
    }


def mark_paused_by_monitor(settings: Settings, session_id: str | None = None) -> None:
    """Mark active monitor session as paused-by-monitor once pause_print confirms PAUSE."""
    try:
        sdir, state, _ = _load_session(settings, session_id)
    except FileNotFoundError:
        return
    state["paused_by_monitor"] = True
    state["was_paused"] = True
    state["phase"] = "PAUSED"
    _save_state(sdir, state)


def mark_write_control_rejected(settings: Settings, session_id: str | None = None) -> None:
    """Record that MQTT write control was rejected (e.g. Cloud mode) on the active session."""
    try:
        sdir, state, _ = _load_session(settings, session_id)
    except FileNotFoundError:
        return
    state["write_control_available"] = False
    _save_state(sdir, state)


def stop_monitor(
    settings: Settings,
    *,
    session_id: str | None = None,
    restore_light: bool = True,
) -> dict[str, Any]:
    """End a print monitor session, optionally restore chamber light, and return summary metrics."""
    sdir, state, plan = _load_session(settings, session_id)
    light_warning: str | None = None
    if restore_light:
        light_warning = _restore_light_if_needed(settings, state, plan)

    deduction: dict[str, Any] | None = None
    if not state.get("inventory_deducted") and state.get("saw_active_state"):
        terminal_state: str | None = None
        try:
            live_t = bambu_lan.get_monitor_telemetry(settings)
            _update_tracking_from_telemetry(settings, state, live_t)
            live_gstate = str(live_t.get("state") or "UNKNOWN")
            if live_gstate in bambu_lan.TERMINAL_STATES:
                terminal_state = live_gstate
        except Exception:  # noqa: BLE001
            if state.get("phase") == "DONE" or state.get("status") == "completed":
                terminal_state = "FINISH"
            elif state.get("phase") == "FAILED" or state.get("status") == "failed":
                terminal_state = "FAILED"
        if terminal_state is not None:
            deduction = _maybe_deduct_inventory(settings, state, plan, terminal_state)

    now = time.time()
    state["status"] = "stopped"
    state["stopped_at"] = now
    _save_state(sdir, state)

    active_file = _active_session_file(settings)
    if active_file.is_file() and active_file.read_text(encoding="utf-8").strip() == state["session_id"]:
        try:
            active_file.unlink()
        except OSError:
            pass

    return {
        "session_id": state["session_id"],
        "status": "stopped",
        "elapsed_min": round((now - float(state.get("started_at") or now)) / 60.0, 1),
        "checks_count": state.get("checks_count", 0),
        "vision_calls": state.get("vision_calls", {}),
        "history_entries": len(state.get("history") or []),
        "session_dir": str(sdir.resolve()),
        "inventory_deduction": deduction,
        "warning": _merge_warnings(
            light_warning,
            deduction.get("warning") if deduction else None,
            deduction.get("spoolman_warning") if deduction else None,
        ),
    }
