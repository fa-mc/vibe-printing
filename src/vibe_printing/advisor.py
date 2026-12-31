"""Hybrid geometry + material preflight analyzer and delta-aware slicing advisory engine."""

from __future__ import annotations

import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import geometry, presets, threemf
from .config import Settings
from .manifest import (
    ResolvedManifest,
    discover_intent_for_model,
    is_manufacturing_intent,
    resolve_manifest,
    resolve_manufacturing_intent,
    resolve_print_json,
)

SEVERITY_ORDER = {"critical": 0, "warning": 1, "suggestion": 2, "info": 3}

BED_TEMP_KEYS = {
    "Textured PEI Plate": "textured_plate_temp",
    "High Temp Plate": "hot_plate_temp",
    "Cool Plate": "cool_plate_temp",
    "Engineering Plate": "eng_plate_temp",
}

_RECTILINEAR_BOTTOM_PATTERNS = {
    "monotonic",
    "monotonicline",
    "rectilinear",
    "alignedrectilinear",
}


@dataclass
class Advisory:
    """A single geometry/material slicing finding with measured evidence and optional overrides."""

    id: str
    category: str  # orientation | layout | surface_pattern | first_layer | adhesion | thermal | support | material
    severity: str  # critical | warning | suggestion | info
    auto_applicable: bool
    title: str
    reason: str
    evidence: dict[str, Any] = field(default_factory=dict)
    recommended_overrides: dict[str, Any] = field(default_factory=dict)
    current_values: dict[str, Any] = field(default_factory=dict)
    recommended_algorithms: list[str] = field(default_factory=list)
    conflicts_with: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PreflightReport:
    """Complete pre-slice geometry sensors + deterministic advisories + merged safe overrides."""

    model: str
    geometry: dict[str, Any]
    context: dict[str, Any]
    advisories: list[dict[str, Any]]
    blocking_issues: list[str]
    suggested_overrides: dict[str, Any]
    suggested_algorithms: list[str]
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def normalize_material_family(raw_type: Any) -> str:
    """Normalize Orca/Bambu filament_type strings (e.g. ['PETG-CF'], 'PLA+') into a canonical family."""
    val = raw_type[0] if isinstance(raw_type, list) and raw_type else raw_type
    s = str(val or "").strip().upper()
    if not s:
        return "UNKNOWN"
    if "PETG" in s or s == "PET":
        return "PETG"
    if "TPU" in s or "TPE" in s or "FLEX" in s:
        return "TPU"
    if "PLA" in s:
        return "PLA"
    if "ASA" in s or "ABS" in s:
        return "ABS_ASA"
    if "PVA" in s or "BVOH" in s:
        return "PVA"
    if "PA" in s or "NYLON" in s:
        return "NYLON"
    if "PC" in s:
        return "PC"
    return s


def _unwrap_scalar(value: Any) -> str:
    if isinstance(value, list):
        return str(value[0]).strip() if value else ""
    if value is None:
        return ""
    return str(value).strip()


def _read_float(cfg: dict[str, Any], key: str, default: float | None = None) -> float | None:
    raw = _unwrap_scalar(cfg.get(key))
    if not raw:
        return default
    try:
        return float(raw.rstrip("%"))
    except ValueError:
        return default


def _read_bool(cfg: dict[str, Any], key: str, default: bool = False) -> bool:
    raw = _unwrap_scalar(cfg.get(key)).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "enabled"}


def _read_str(cfg: dict[str, Any], key: str, default: str = "") -> str:
    raw = _unwrap_scalar(cfg.get(key))
    return raw if raw else default


def _same_val(a: Any, b: Any) -> bool:
    sa = _unwrap_scalar(a).lower()
    sb = _unwrap_scalar(b).lower()
    bmap = {"true": "1", "enabled": "1", "false": "0", "disabled": "0"}
    sa = bmap.get(sa, sa)
    sb = bmap.get(sb, sb)
    if sa == sb:
        return True
    try:
        return abs(float(sa.rstrip("%")) - float(sb.rstrip("%"))) < 1e-5 and sa.endswith("%") == sb.endswith("%")
    except ValueError:
        return False


same_setting_value = _same_val

FILAMENT_PREFIXES = (
    "filament_",
    "nozzle_temperature",
    "hot_plate_temp",
    "textured_plate_temp",
    "cool_plate_temp",
    "eng_plate_temp",
    "supertack_plate_temp",
    "textured_cool_plate_temp",
    "fan_",
    "slow_down_",
    "overhang_fan",
)

FILAMENT_KEYS = frozenset({
    "activate_air_filtration",
    "activate_air_filtration_during_print",
    "activate_air_filtration_on_completion",
    "additional_cooling_fan_speed",
    "additional_fan_full_speed_layer",
    "chamber_minimal_temperature",
    "chamber_temperature",
    "close_additional_fan_first_x_layers",
    "close_fan_the_first_x_layers",
    "complete_print_exhaust_fan_speed",
    "during_print_exhaust_fan_speed",
    "enable_overhang_bridge_fan",
    "enable_pressure_advance",
    "first_x_layer_fan_speed",
    "full_fan_speed_layer",
    "idle_temperature",
    "ironing_fan_speed",
    "long_retractions_when_cut",
    "long_retractions_when_ec",
    "no_slow_down_for_cooling_on_outwalls",
    "pre_start_fan_time",
    "pressure_advance",
    "reduce_fan_stop_start_freq",
    "retraction_distances_when_cut",
    "retraction_distances_when_ec",
    "standby_temperature_delta",
    "temperature_vitrification",
})


def is_filament_key(key: str) -> bool:
    """Return True if *key* belongs to the filament preset schema in OrcaSlicer."""
    return key in FILAMENT_KEYS or key.startswith(FILAMENT_PREFIXES)


def _filter_locked(
    proposed: dict[str, Any],
    effective: dict[str, Any],
    locked_keys: dict[str, str],
) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """Keep only delta keys that differ from effective config and aren't locked by intent/user."""
    catalog = presets.load_settings_catalog()
    rec: dict[str, Any] = {}
    cur: dict[str, Any] = {}
    conflicts: list[str] = []
    for k, target in proposed.items():
        cur_val = effective.get(k)
        display_val = cur_val if cur_val is not None else catalog.get(k)
        if _same_val(display_val, target):
            continue
        if k in locked_keys:
            conflicts.append(f"{k} (locked by {locked_keys[k]}={_unwrap_scalar(display_val)!r}, suggested {target!r})")
            continue
        rec[k] = target
        cur[k] = _unwrap_scalar(display_val) if display_val is not None else None
    return rec, cur, conflicts


def evaluate_advisories(
    geom: geometry.ModelGeometry,
    *,
    machine_cfg: dict[str, Any] | None = None,
    process_cfg: dict[str, Any] | None = None,
    filament_cfg: dict[str, Any] | None = None,
    plate_type: str = "Textured PEI Plate",
    locked_keys: dict[str, str] | None = None,
) -> list[Advisory]:
    """Run high-confidence deterministic geometry + material rules against resolved configs."""
    m_cfg = machine_cfg or {}
    p_cfg = process_cfg or {}
    f_cfg = filament_cfg or {}
    locks = locked_keys or {}
    effective: dict[str, Any] = {**m_cfg, **p_cfg, **f_cfg}

    material_family = normalize_material_family(f_cfg.get("filament_type"))
    nozzle_d = _read_float(m_cfg, "nozzle_diameter", 0.4) or 0.4
    advisories: list[Advisory] = []

    # 1. Exceeds bed bounds (critical, non-auto)
    if not geom.fits_on_bed:
        advisories.append(
            Advisory(
                id="exceeds_bed_bounds",
                category="layout",
                severity="critical",
                auto_applicable=False,
                title="Model exceeds build plate dimensions",
                reason=(
                    f"Model footprint is {geom.overall_size_mm['x']:.1f} × {geom.overall_size_mm['y']:.1f} mm, "
                    f"exceeding the {geom.bed_size_mm['x']:.0f} × {geom.bed_size_mm['y']:.0f} mm bed."
                ),
                evidence={
                    "overall_size_mm": geom.overall_size_mm,
                    "bed_size_mm": geom.bed_size_mm,
                },
            )
        )

    # 2. Multi-body / CAD assembly checks (critical/warning, non-auto)
    if geom.body_count > 1:
        has_overlap = bool(geom.overlapping_body_pairs)
        has_floating = bool(geom.floating_bodies)
        cannot_pack = not geom.side_by_side_fits_bed
        if has_overlap or has_floating or cannot_pack:
            reasons: list[str] = []
            if has_overlap:
                pair = geom.overlapping_body_pairs[0]
                reasons.append(
                    f"bodies {pair['body_a']!r} and {pair['body_b']!r} overlap in XY "
                    f"({pair['xy_overlap_mm2']:.0f} mm²)"
                )
            if has_floating:
                fb = geom.floating_bodies[0]
                reasons.append(f"body {fb['body']!r} floats {fb['z_offset_mm']:.2f} mm above the plate")
            if cannot_pack:
                reasons.append(
                    f"all {geom.body_count} bodies cannot fit side-by-side on the "
                    f"{geom.bed_size_mm['x']:.0f} × {geom.bed_size_mm['y']:.0f} mm bed"
                )
            sev = "critical" if (has_overlap or cannot_pack) else "warning"
            advisories.append(
                Advisory(
                    id="multibody_assembly_detected",
                    category="layout",
                    severity=sev,
                    auto_applicable=False,
                    title=f"Multi-body assembly ({geom.body_count} bodies) needs layout review",
                    reason=(
                        f"Model contains {geom.body_count} bodies: " + "; ".join(reasons) + ". "
                        "Export/split bodies onto separate plates or verify arrangement before slicing."
                    ),
                    evidence={
                        "body_count": geom.body_count,
                        "bodies": [
                            {"name": b.name, "size_mm": b.size_mm, "z_min": b.bbox_mm["z_min"]}
                            for b in geom.bodies
                        ],
                        "overlapping_body_pairs": geom.overlapping_body_pairs,
                        "floating_bodies": geom.floating_bodies,
                        "side_by_side_fits_bed": geom.side_by_side_fits_bed,
                    },
                )
            )

    # 3. Upside-down orientation detection per body (critical, non-auto)
    upside_down_bodies: set[str] = set()
    for body in geom.bodies:
        if (
            body.top_flat_area_mm2 >= 500.0
            and body.top_to_bottom_area_ratio >= 2.5
            and body.steep_overhang_area_mm2 >= 0.35 * body.top_flat_area_mm2
            and body.flipped_overhang_area_mm2 < body.steep_overhang_area_mm2 * 0.6
        ):
            upside_down_bodies.add(body.name)
            advisories.append(
                Advisory(
                    id="upside_down_orientation",
                    category="orientation",
                    severity="critical",
                    auto_applicable=False,
                    title=f"Body {body.name!r} appears upside-down",
                    reason=(
                        f"Bottom Z=0 contact area is only {body.bottom_contact_area_mm2:.0f} mm² vs "
                        f"{body.top_flat_area_mm2:.0f} mm² flat face at Z=max ({body.top_to_bottom_area_ratio:.1f}× larger), "
                        f"creating {body.steep_overhang_area_mm2:.0f} mm² of >45° overhangs (flipping 180° drops overhangs to "
                        f"~{body.flipped_overhang_area_mm2:.0f} mm²)."
                    ),
                    evidence={
                        "body": body.name,
                        "bottom_contact_area_mm2": body.bottom_contact_area_mm2,
                        "top_flat_area_mm2": body.top_flat_area_mm2,
                        "top_to_bottom_area_ratio": body.top_to_bottom_area_ratio,
                        "steep_overhang_area_mm2": body.steep_overhang_area_mm2,
                        "flipped_overhang_area_mm2": body.flipped_overhang_area_mm2,
                    },
                )
            )

    # 4. Circular bottom surface pattern (archimedeanchords / concentric)
    # Pick the largest circular body resting on the build plate (ignoring upside-down bodies).
    circular_candidates = [
        b
        for b in geom.bodies
        if b.name not in upside_down_bodies
        and b.is_circular_bottom
        and max(b.size_mm["x"], b.size_mm["y"]) >= 50.0
    ]
    if circular_candidates:
        primary = max(circular_candidates, key=lambda b: b.bottom_contact_area_mm2)
        cur_pattern = _read_str(p_cfg, "bottom_surface_pattern", "monotonic").lower()
        if cur_pattern in _RECTILINEAR_BOTTOM_PATTERNS:
            target_pattern = "concentric" if primary.is_thin_annular_ring else "archimedeanchords"
            rec, cur, conflicts = _filter_locked(
                {"bottom_surface_pattern": target_pattern},
                effective,
                locks,
            )
            if rec or conflicts:
                diam = round(max(primary.size_mm["x"], primary.size_mm["y"]), 1)
                high_risk = (
                    material_family in {"PETG", "TPU"}
                    or primary.is_slotted_bottom
                    or diam >= 100.0
                )
                slot_desc = (
                    f" with {primary.bottom_loop_count - 1} internal cutout/slot loops"
                    if primary.bottom_loop_count > 1
                    else ""
                )
                mat_desc = f" in {material_family}" if material_family != "UNKNOWN" else ""
                advisories.append(
                    Advisory(
                        id="circular_bottom_surface_pattern",
                        category="surface_pattern",
                        severity="warning" if high_risk else "suggestion",
                        auto_applicable=bool(rec),
                        title=f"Use {target_pattern} bottom surface pattern for Ø{diam:.0f} mm circular base",
                        reason=(
                            f"Circular bottom footprint (Ø{diam:.0f} mm, circularity={primary.hull_circularity:.3f}"
                            f"{slot_desc}){mat_desc} uses {cur_pattern!r} 45° strokes, which create stubby shallow-angle "
                            f"passes along the curved rim prone to plowing/rippling. {target_pattern!r} follows the "
                            "circular contour tangentially."
                        ),
                        evidence={
                            "body": primary.name,
                            "diameter_mm": diam,
                            "hull_circularity": primary.hull_circularity,
                            "bottom_loop_count": primary.bottom_loop_count,
                            "perimeter_complexity": primary.perimeter_complexity,
                            "non_axis_edge_fraction": primary.non_axis_edge_fraction,
                            "is_thin_annular_ring": primary.is_thin_annular_ring,
                            "material_family": material_family,
                        },
                        recommended_overrides=rec,
                        current_values=cur,
                        conflicts_with=conflicts,
                    )
                )

    # 5. Large flat PETG first-layer adhesion & plowing mitigation (directional, clamped deltas)
    upright_bodies = [b for b in geom.bodies if b.name not in upside_down_bodies]
    upright_contact_area = round(sum(b.bottom_contact_area_mm2 for b in upright_bodies), 1)
    upright_max_xy = max((max(b.size_mm["x"], b.size_mm["y"]) for b in upright_bodies), default=0.0)
    is_large_flat = (
        upright_contact_area >= 5000.0
        or any(
            max(b.size_mm["x"], b.size_mm["y"]) >= 120.0 and b.bbox_fill_ratio >= 0.25
            for b in upright_bodies
        )
    )
    if material_family == "PETG" and is_large_flat and upright_bodies:
        proposed_l1: dict[str, Any] = {}

        # Thicker first layer cushions textured PEI height variation & reduces PETG plowing
        target_l1_h = min(0.24, round(0.75 * nozzle_d, 2))
        cur_l1_h = _read_float(p_cfg, "initial_layer_print_height", 0.20)
        if cur_l1_h is not None and cur_l1_h < target_l1_h - 1e-4:
            proposed_l1["initial_layer_print_height"] = target_l1_h

        # Slower L1 perimeter + infill speeds prevent PETG tearing/dragging on textured PEI
        cur_l1_spd = _read_float(p_cfg, "initial_layer_speed", 50.0)
        if cur_l1_spd is not None and cur_l1_spd > 30.0:
            proposed_l1["initial_layer_speed"] = 30

        cur_l1_inf_spd = _read_float(p_cfg, "initial_layer_infill_speed", 105.0)
        if cur_l1_inf_spd is not None and cur_l1_inf_spd > 50.0:
            proposed_l1["initial_layer_infill_speed"] = 50

        # Warmer L1 nozzle temp (+5°C above print temp, clamped to filament range_high)
        nozzle_temp = _read_float(f_cfg, "nozzle_temperature")
        nozzle_l1 = _read_float(f_cfg, "nozzle_temperature_initial_layer")
        range_hi = _read_float(f_cfg, "nozzle_temperature_range_high")
        if nozzle_temp is not None and nozzle_l1 is not None:
            want_nozzle_l1 = nozzle_temp + 5.0
            if range_hi is not None:
                want_nozzle_l1 = min(want_nozzle_l1, range_hi)
            if nozzle_l1 < want_nozzle_l1 - 0.5:
                proposed_l1["nozzle_temperature_initial_layer"] = int(round(want_nozzle_l1))

        # Warmer L1 bed temp for Textured PEI / High Temp / Engineering plates (capped at 80°C)
        bed_base_key = BED_TEMP_KEYS.get(plate_type)
        if bed_base_key and plate_type != "Cool Plate":
            bed_l1_key = f"{bed_base_key}_initial_layer"
            bed_temp = _read_float(f_cfg, bed_base_key)
            bed_l1 = _read_float(f_cfg, bed_l1_key, bed_temp)
            if bed_temp is not None and bed_temp > 0.0 and bed_l1 is not None:
                want_bed_l1 = min(80.0, max(bed_temp + 5.0, 75.0))
                if bed_l1 < want_bed_l1 - 0.5:
                    proposed_l1[bed_l1_key] = int(round(want_bed_l1))

        if proposed_l1:
            rec, cur, conflicts = _filter_locked(proposed_l1, effective, locks)
            if rec or conflicts:
                big_base = upright_contact_area >= 10000.0 or upright_max_xy >= 150.0
                advisories.append(
                    Advisory(
                        id="large_flat_petg_first_layer",
                        category="first_layer",
                        severity="warning" if big_base else "suggestion",
                        auto_applicable=bool(rec),
                        title="Tune PETG first-layer height, speed, and temps for large flat base",
                        reason=(
                            f"Large flat PETG footprint ({upright_contact_area:.0f} mm², "
                            f"{geom.overall_size_mm['x']:.0f} × {geom.overall_size_mm['y']:.0f} mm) on {plate_type}: "
                            "a thicker, slower, warmer first layer improves textured-plate flow adhesion and "
                            "prevents localized rippling/corner lift."
                        ),
                        evidence={
                            "bottom_contact_area_mm2": upright_contact_area,
                            "overall_size_mm": geom.overall_size_mm,
                            "plate_type": plate_type,
                            "material_family": material_family,
                        },
                        recommended_overrides=rec,
                        current_values=cur,
                        conflicts_with=conflicts,
                    )
                )

    # 6. Footprint approaches bed limits -> disable brim when base is already wide/stable
    cur_brim = _read_str(p_cfg, "brim_type", "auto_brim").lower()
    near_edge = geom.min_bed_margin_mm <= 20.0 or geom.brim_clearance_mm < 10.0 or geom.brim_hits_exclude_zone
    if geom.fits_on_bed and near_edge and cur_brim != "no_brim":
        stable_base = geom.total_bottom_contact_area_mm2 >= 2500.0
        if stable_base:
            rec, cur, conflicts = _filter_locked({"brim_type": "no_brim"}, effective, locks)
            if rec or conflicts:
                excl_note = " and encroaches on the front-left bed exclusion zone" if geom.brim_hits_exclude_zone else ""
                advisories.append(
                    Advisory(
                        id="footprint_near_bed_limit_no_brim",
                        category="adhesion",
                        severity="warning",
                        auto_applicable=bool(rec),
                        title="Disable brim for large footprint near bed limits",
                        reason=(
                            f"Footprint ({geom.overall_size_mm['x']:.1f} × {geom.overall_size_mm['y']:.1f} mm) leaves "
                            f"only {geom.min_bed_margin_mm:.1f} mm bed margin (brim clearance {geom.brim_clearance_mm:.1f} mm)"
                            f"{excl_note}. With {geom.total_bottom_contact_area_mm2:.0f} mm² of bed contact, "
                            "set brim_type='no_brim' to avoid plate-edge/exclusion collision and tedious cleanup."
                        ),
                        evidence={
                            "overall_size_mm": geom.overall_size_mm,
                            "min_bed_margin_mm": geom.min_bed_margin_mm,
                            "brim_clearance_mm": geom.brim_clearance_mm,
                            "brim_hits_exclude_zone": geom.brim_hits_exclude_zone,
                            "bottom_contact_area_mm2": geom.total_bottom_contact_area_mm2,
                        },
                        recommended_overrides=rec,
                        current_values=cur,
                        conflicts_with=conflicts,
                    )
                )
        else:
            advisories.append(
                Advisory(
                    id="footprint_near_bed_limit_small_base",
                    category="adhesion",
                    severity="warning",
                    auto_applicable=False,
                    title="Footprint nears bed limits with small bed contact",
                    reason=(
                        f"Footprint leaves only {geom.min_bed_margin_mm:.1f} mm bed margin while bed contact is small "
                        f"({geom.total_bottom_contact_area_mm2:.0f} mm²). Verify brim_width fits or use brim_ears."
                    ),
                    evidence={
                        "min_bed_margin_mm": geom.min_bed_margin_mm,
                        "brim_clearance_mm": geom.brim_clearance_mm,
                        "bottom_contact_area_mm2": geom.total_bottom_contact_area_mm2,
                    },
                )
            )

    # 7. Dense slotted/perforated bottom face -> small_area_infill_flow_compensation
    slotted_bodies = [b for b in geom.bodies if b.name not in upside_down_bodies and b.is_slotted_bottom]
    if slotted_bodies and not _read_bool(p_cfg, "small_area_infill_flow_compensation", False):
        primary_slot = max(slotted_bodies, key=lambda b: b.bottom_loop_count)
        rec, cur, conflicts = _filter_locked({"small_area_infill_flow_compensation": "1"}, effective, locks)
        if rec or conflicts:
            advisories.append(
                Advisory(
                    id="slotted_first_layer_flow_comp",
                    category="first_layer",
                    severity="suggestion",
                    auto_applicable=bool(rec),
                    title="Enable Small Area Flow Compensation for slotted base",
                    reason=(
                        f"Body {primary_slot.name!r} has {primary_slot.bottom_loop_count} Layer-1 boundary loops "
                        f"(perimeter complexity {primary_slot.perimeter_complexity:.2f}× hull). Small Area Flow "
                        "Compensation reduces over-extrusion bulging in narrow lands between slots."
                    ),
                    evidence={
                        "body": primary_slot.name,
                        "bottom_loop_count": primary_slot.bottom_loop_count,
                        "perimeter_complexity": primary_slot.perimeter_complexity,
                    },
                    recommended_overrides=rec,
                    current_values=cur,
                    recommended_algorithms=["small_area_flow_comp"],
                    conflicts_with=conflicts,
                )
            )

    # 8. Tall/thin or top-heavy part stability + PETG layer cooling
    unstable_bodies = [
        b
        for b in geom.bodies
        if b.name not in upside_down_bodies
        and b.bottom_contact_area_mm2 < 800.0
        and (b.slenderness_ratio >= 2.2 or (b.top_heavy_ratio >= 1.8 and b.size_mm["z"] >= 15.0))
    ]
    if unstable_bodies:
        tallest = max(unstable_bodies, key=lambda b: b.slenderness_ratio)
        proposed_stab: dict[str, Any] = {}
        if cur_brim == "no_brim" and geom.brim_clearance_mm >= 8.0 and not geom.brim_hits_exclude_zone:
            proposed_stab["brim_type"] = "outer_only"
        if material_family == "PETG":
            cur_slow_t = _read_float(f_cfg, "slow_down_layer_time", 12.0)
            if cur_slow_t is not None and cur_slow_t < 20.0:
                proposed_stab["slow_down_layer_time"] = 20
        if proposed_stab:
            rec, cur, conflicts = _filter_locked(proposed_stab, effective, locks)
            if rec or conflicts:
                advisories.append(
                    Advisory(
                        id="tall_thin_stability",
                        category="adhesion" if "brim_type" in rec else "thermal",
                        severity="warning" if material_family in {"PETG", "ABS_ASA"} else "suggestion",
                        auto_applicable=bool(rec),
                        title=f"Stabilize tall/narrow body {tallest.name!r}",
                        reason=(
                            f"Body {tallest.name!r} has slenderness={tallest.slenderness_ratio:.1f}, "
                            f"top-heavy ratio={tallest.top_heavy_ratio:.1f}, and small bed contact "
                            f"({tallest.bottom_contact_area_mm2:.0f} mm²). Adding brim/layer cooling time reduces "
                            "knock-over and thermal sag risk."
                        ),
                        evidence={
                            "body": tallest.name,
                            "slenderness_ratio": tallest.slenderness_ratio,
                            "top_heavy_ratio": tallest.top_heavy_ratio,
                            "bottom_contact_area_mm2": tallest.bottom_contact_area_mm2,
                            "material_family": material_family,
                        },
                        recommended_overrides=rec,
                        current_values=cur,
                        conflicts_with=conflicts,
                    )
                )

    # 9. Steep unsupported overhangs on right-side-up bodies (warning, non-auto)
    if not _read_bool(p_cfg, "enable_support", False) and not _read_bool(p_cfg, "make_overhang_printable", False):
        overhang_bodies = [
            b
            for b in geom.bodies
            if b.name not in upside_down_bodies
            and (
                b.steep_overhang_area_mm2 >= 250.0
                or (
                    b.total_surface_area_mm2 > 0
                    and b.steep_overhang_area_mm2 >= 100.0
                    and (b.steep_overhang_area_mm2 / b.total_surface_area_mm2) >= 0.05
                )
            )
        ]
        if overhang_bodies:
            worst = max(overhang_bodies, key=lambda b: b.steep_overhang_area_mm2)
            mostly_flat = worst.severe_overhang_area_mm2 >= 0.4 * worst.steep_overhang_area_mm2
            rec_algos = [] if mostly_flat else ["overhang_printable"]
            action_hint = (
                "Consider enabling tree supports (enable_support=1, support_type='tree(auto)') or reorienting."
                if mostly_flat
                else "Consider algorithm 'overhang_printable' or enabling build-plate-only tree supports."
            )
            advisories.append(
                Advisory(
                    id="steep_overhangs_detected",
                    category="support",
                    severity="warning",
                    auto_applicable=False,
                    title=f"Steep unsupported overhangs on {worst.name!r}",
                    reason=(
                        f"Detected {worst.steep_overhang_area_mm2:.0f} mm² of >45° overhangs "
                        f"({worst.severe_overhang_area_mm2:.0f} mm² >60°) with supports disabled. {action_hint}"
                    ),
                    evidence={
                        "body": worst.name,
                        "steep_overhang_area_mm2": worst.steep_overhang_area_mm2,
                        "severe_overhang_area_mm2": worst.severe_overhang_area_mm2,
                    },
                    recommended_algorithms=rec_algos,
                )
            )

    # 10. Spiral vase mode compatibility checks (geometry + OrcaSlicer setting requirements)
    if _read_bool(p_cfg, "spiral_mode", False):
        multi_loop_bodies = [
            b
            for b in upright_bodies
            if b.bottom_loop_count > 1 or b.max_section_loop_count > 1
        ]
        if geom.body_count > 1 or multi_loop_bodies:
            spiral_reasons: list[str] = []
            if geom.body_count > 1:
                spiral_reasons.append(f"model has {geom.body_count} bodies (spiral mode requires a single continuous object)")
            if multi_loop_bodies:
                worst_loop = max(multi_loop_bodies, key=lambda b: max(b.bottom_loop_count, b.max_section_loop_count))
                if worst_loop.bottom_loop_count > 1:
                    spiral_reasons.append(
                        f"body {worst_loop.name!r} has {worst_loop.bottom_loop_count} Layer-1 loops/cutouts"
                    )
                else:
                    spiral_reasons.append(
                        f"body {worst_loop.name!r} has {worst_loop.max_section_loop_count} horizontal cross-section loops "
                        "above Z=0 (hollow double-walled shell, upper handle, or side cutout)"
                    )
            advisories.append(
                Advisory(
                    id="spiral_vase_incompatible_geometry",
                    category="layout",
                    severity="warning",
                    auto_applicable=False,
                    title="Spiral vase mode is incompatible with multi-body or multi-loop geometry",
                    reason=(
                        "spiral_mode=1 is enabled, but " + "; ".join(spiral_reasons) + ". "
                        "Use multi-wall mode (3–4 walls + scarf_seam) instead of spiral_vase."
                    ),
                    evidence={
                        "body_count": geom.body_count,
                        "multi_loop_bodies": [
                            {
                                "name": b.name,
                                "bottom_loop_count": b.bottom_loop_count,
                                "max_section_loop_count": b.max_section_loop_count,
                            }
                            for b in multi_loop_bodies
                        ],
                    },
                )
            )

        spiral_setting_issues: list[str] = []
        wl_val = _read_float(p_cfg, "wall_loops", 1.0)
        if wl_val is not None and wl_val > 1.0:
            spiral_setting_issues.append(f"wall_loops={int(wl_val)} (must be 1)")
        inf_val = _read_float(p_cfg, "sparse_infill_density", 0.0)
        if inf_val is not None and inf_val > 0.0:
            spiral_setting_issues.append(f"sparse_infill_density={inf_val:g}% (must be 0%)")
        top_val = _read_float(p_cfg, "top_shell_layers", 0.0)
        if top_val is not None and top_val > 0.0:
            spiral_setting_issues.append(f"top_shell_layers={int(top_val)} (must be 0)")
        if _read_bool(p_cfg, "enable_support", False):
            spiral_setting_issues.append("enable_support=1 (supports must be disabled)")
        iron_val = _read_str(p_cfg, "ironing_type", "no ironing").lower()
        if iron_val not in {"", "no ironing", "none", "0"}:
            spiral_setting_issues.append(f"ironing_type={iron_val!r} (disable ironing in spiral mode)")
        if spiral_setting_issues:
            advisories.append(
                Advisory(
                    id="spiral_vase_incompatible_settings",
                    category="layout",
                    severity="warning",
                    auto_applicable=False,
                    title="Spiral vase mode has conflicting slicer settings",
                    reason=(
                        "OrcaSlicer requires single-wall open-top settings for spiral_mode=1: "
                        + "; ".join(spiral_setting_issues)
                        + "."
                    ),
                    evidence={"issues": spiral_setting_issues},
                )
            )

    # 11. Top ironing caution for sticky/flexible materials (PETG/TPU)
    ironing_mode = _read_str(p_cfg, "ironing_type", "no ironing").lower()
    if ironing_mode not in {"", "no ironing", "none", "0"} and material_family in {"PETG", "TPU"}:
        is_tpu = material_family == "TPU"
        advisories.append(
            Advisory(
                id="ironing_material_caution",
                category="surface_pattern",
                severity="warning" if is_tpu else "suggestion",
                auto_applicable=False,
                title=f"Top ironing ({ironing_mode}) caution with {material_family}",
                reason=(
                    "TPU flexes and drags under ironing passes, causing tearing or nozzle clogs — disable ironing for TPU."
                    if is_tpu
                    else "PETG tends to stick and gum up on the nozzle during ironing; verify ironing_flow (10–15%) on a small test coupon or disable ironing if smearing occurs."
                ),
                evidence={"ironing_type": ironing_mode, "material_family": material_family},
            )
        )

    advisories.sort(key=lambda a: (SEVERITY_ORDER.get(a.severity, 9), a.id))
    return advisories


def evaluate_layer1_gcode_advisory(
    layer1_stats: dict[str, Any],
    *,
    bottom_surface_pattern: str,
    material_family: str,
) -> Advisory | None:
    """Post-slice sanity check: catch stubby Layer-1 bottom-surface zig-zags directly in G-code."""
    strokes = int(layer1_stats.get("stroke_count") or 0)
    short_frac = float(layer1_stats.get("short_stroke_fraction") or 0.0)
    reversals = int(layer1_stats.get("rapid_reversal_count") or 0)
    pat = (bottom_surface_pattern or "").strip().lower()
    if strokes < 50 or pat not in _RECTILINEAR_BOTTOM_PATTERNS:
        return None
    if (short_frac >= 0.25 and reversals >= 40) or reversals >= 120:
        sev = "warning" if material_family in {"PETG", "TPU"} else "suggestion"
        return Advisory(
            id="layer1_short_stroke_plowing_risk",
            category="surface_pattern",
            severity=sev,
            auto_applicable=False,
            title="Layer-1 G-code contains dense stubby bottom-surface strokes",
            reason=(
                f"Sliced Layer-1 bottom surface ({pat!r}) has {int(round(short_frac * 100))}% short strokes (<3.5 mm) "
                f"and {reversals} rapid zig-zag reversals across {strokes} strokes"
                f"{f' ({material_family})' if material_family != 'UNKNOWN' else ''}. "
                "Consider switching bottom_surface_pattern to 'archimedeanchords' or 'concentric' (or enabling "
                "small_area_flow_comp) if plowing/rippling occurs."
            ),
            evidence={
                "bottom_surface_pattern": pat,
                "material_family": material_family,
                **layer1_stats,
            },
            recommended_overrides={"bottom_surface_pattern": "archimedeanchords"},
            current_values={"bottom_surface_pattern": pat},
        )
    return None


def evaluate_inventory_advisories(
    settings: Settings,
    *,
    filament_name: str | None = None,
    material_family: str | None = None,
    now: Any = None,
) -> list[Advisory]:
    """Emit non-blocking hygroscopic moisture advisories from local spool inventory (read-only)."""
    inv_path = settings.inventory_path
    if inv_path is None or not inv_path.is_file() or not filament_name or not filament_name.strip():
        return []

    from . import inventory

    try:
        matches = inventory.find_spools_by_preset(settings, filament_name)
    except Exception:  # noqa: BLE001
        return []
    if not matches:
        return []

    loaded_kinds = {"ams", "ams_lite", "external"}
    loaded_matches = [
        sp for sp in matches
        if str((sp.get("location") or {}).get("kind") or "").lower() in loaded_kinds
    ]
    candidates = loaded_matches or matches

    scored: list[tuple[tuple[int, float], dict[str, Any], dict[str, Any]]] = []
    for sp in candidates:
        health = inventory.evaluate_spool_health(sp, now=now)
        rank = inventory.HEALTH_STATUS_RANK.get(health["status"], 0)
        scored.append(((rank, float(health["exposure_ratio"])), sp, health))

    scored.sort(key=lambda item: item[0], reverse=True)
    _, worst_spool, worst_health = scored[0]
    status = worst_health["status"]
    if status not in {"dry_recommended", "wet"}:
        return []

    eff_family = (
        normalize_material_family(material_family)
        if material_family and normalize_material_family(material_family) != "UNKNOWN"
        else worst_health["material_family"]
    )
    severity = "info" if (eff_family == "PLA" and status == "dry_recommended") else "warning"
    rec = worst_health["recommended_drying"]
    loc_label = (worst_spool.get("location") or {}).get("label") or worst_health["storage_env"]

    multi_note = ""
    if len(matches) > 1:
        multi_note = (
            f" ({len(loaded_matches)} loaded / {len(matches)} active spools share preset "
            f"{filament_name!r}; reporting wettest match)"
        )
    env_note = f" {worst_health['environment_warning']}" if worst_health.get("environment_warning") else ""

    return [
        Advisory(
            id="filament_moisture_risk",
            category="material",
            severity=severity,
            auto_applicable=False,
            title=f"Filament moisture risk ({status}): {worst_spool['name']}",
            reason=(
                f"Spool {worst_spool['spool_id']!r} ({eff_family}, {loc_label}) is {status!r} "
                f"(exposure ratio {worst_health['exposure_ratio']:.2f}).{multi_note}"
                f"{env_note} Recommended drying: {rec['temp_c']}°C for {rec['hours']}h."
            ),
            evidence={
                "spool_id": worst_spool["spool_id"],
                "spool_name": worst_spool["name"],
                "filament_preset": filament_name,
                "material_family": eff_family,
                "status": status,
                "exposure_ratio": worst_health["exposure_ratio"],
                "storage_env": worst_health["storage_env"],
                "location": loc_label,
                "wet_environment_alert": worst_health["wet_environment_alert"],
                "recommended_drying": rec,
                "matching_spool_count": len(matches),
                "loaded_matching_count": len(loaded_matches),
            },
        )
    ]


def evaluate_intent_advisories(
    manifest_obj: ResolvedManifest | None,
    *,
    process_cfg: dict[str, Any] | None = None,
    locked_keys: dict[str, str] | None = None,
    unapplied_constraints: list[dict[str, Any]] | None = None,
) -> list[Advisory]:
    """Emit structured advisories for ManufacturingIntent tolerances and unapplied feature constraints."""
    advisories: list[Advisory] = []
    p_cfg = process_cfg or {}
    locks = locked_keys or {}

    if manifest_obj is not None and manifest_obj.elephant_foot_relief_modeled is False:
        if "elefant_foot_compensation" in p_cfg and _unwrap_scalar(p_cfg.get("elefant_foot_compensation")) != "":
            cur_ef = _read_float(p_cfg, "elefant_foot_compensation", 0.0) or 0.0
        else:
            cur_ef = _read_float(presets.load_settings_catalog(), "elefant_foot_compensation", 0.15) or 0.0
        if cur_ef <= 1e-4:
            rec, cur, conflicts = _filter_locked({"elefant_foot_compensation": 0.15}, p_cfg, locks)
            advisories.append(
                Advisory(
                    id="elephant_foot_compensation_recommended",
                    category="first_layer",
                    severity="warning" if manifest_obj.tolerances_baked_in else "suggestion",
                    auto_applicable=bool(rec),
                    title="Enable first-layer elephant-foot compensation (not modeled in CAD)",
                    reason=(
                        "ManufacturingIntent sets tolerances.elephant_foot_relief_modeled=false, but effective "
                        "elefant_foot_compensation is 0 mm. Setting elefant_foot_compensation=0.15 mm "
                        "(typical 0.15-0.20 mm) prevents first-layer squish from encroaching on Z=0 edges."
                    ),
                    evidence={
                        "elephant_foot_relief_modeled": False,
                        "current_elefant_foot_compensation_mm": cur_ef,
                        "recommended_range_mm": [0.15, 0.20],
                    },
                    recommended_overrides=rec,
                    current_values=cur,
                    conflicts_with=conflicts,
                )
            )
        else:
            advisories.append(
                Advisory(
                    id="elephant_foot_compensation_active",
                    category="first_layer",
                    severity="info",
                    auto_applicable=False,
                    title=f"Elephant-foot compensation active ({cur_ef:g} mm) per CAD intent",
                    reason=(
                        f"ManufacturingIntent sets tolerances.elephant_foot_relief_modeled=false; active preset "
                        f"applies elefant_foot_compensation={cur_ef:g} mm (typical 0.15-0.20 mm; consider "
                        "0.18-0.20 mm on Textured PEI if Z=0 mating edges bind)."
                    ),
                    evidence={
                        "elephant_foot_relief_modeled": False,
                        "current_elefant_foot_compensation_mm": cur_ef,
                        "recommended_range_mm": [0.15, 0.20],
                    },
                    current_values={"elefant_foot_compensation": f"{cur_ef:g}"},
                )
            )

    for item in unapplied_constraints or []:
        flabel = str(item.get("feature_label") or item.get("feature_id") or "feature")
        rule = str(item.get("rule") or "unknown")
        strength = str(item.get("strength") or "prefer")
        why = str(item.get("unapplied_reason") or "not supported in headless CLI")
        cad_reason = str(item.get("reason") or "").strip()
        sugg = str(item.get("suggestion") or "").strip()
        parts = [why]
        if cad_reason:
            parts.append(f"CAD reason: {cad_reason}")
        if sugg:
            parts.append(sugg)
        advisories.append(
            Advisory(
                id="intent_unapplied_feature_constraint",
                category="layout",
                severity="warning",
                auto_applicable=False,
                title=f"Feature '{flabel}' constraint '{rule}' ({strength}) not auto-applied",
                reason=" ".join(parts),
                evidence=dict(item),
            )
        )

    return advisories


def collect_auto_overrides(
    advisories: list[Advisory],
    *,
    min_severity: str = "suggestion",
) -> tuple[dict[str, Any], list[str]]:
    """Merge auto_applicable overrides meeting min_severity; returns (overrides_dict, applied_ids)."""
    if min_severity not in SEVERITY_ORDER:
        raise ValueError(f"min_severity must be one of {list(SEVERITY_ORDER)}, got {min_severity!r}")
    threshold = SEVERITY_ORDER[min_severity]
    merged: dict[str, Any] = {}
    applied: list[str] = []
    for adv in advisories:
        if not adv.auto_applicable or not adv.recommended_overrides:
            continue
        if SEVERITY_ORDER.get(adv.severity, 9) > threshold:
            continue
        added_any = False
        for k, v in adv.recommended_overrides.items():
            if k not in merged:
                merged[k] = v
                added_any = True
        if added_any:
            applied.append(adv.id)
    return merged, applied


def _apply_preview_overrides(
    overrides: dict[str, Any],
    m_cfg: dict[str, Any],
    p_cfg: dict[str, Any],
    f_cfg: dict[str, Any],
) -> None:
    """Lightweight in-place merge of overrides into resolved preset dicts for analysis."""
    for k, v in overrides.items():
        if k in p_cfg:
            p_cfg[k] = v
        elif k in f_cfg:
            f_cfg[k] = v
        elif k in m_cfg:
            m_cfg[k] = v
        elif is_filament_key(k):
            f_cfg[k] = v
        else:
            p_cfg[k] = v


@dataclass
class MergedSettingsPlan:
    """Resolved targets, overrides, locks, post-processors, adaptive specs, and intent/bundle advisories."""

    machine: str | None
    process: str | None
    filament: str | None
    plate_type: str
    arrange: bool
    combined_overrides: dict[str, Any]
    locked_keys: dict[str, str]
    post_processors: list[dict[str, Any]]
    adaptive_specs: list[dict[str, Any]]
    conflict_advisories: list[Advisory]
    conflict_notes: list[str]
    preserved_from_intent: list[str] = field(default_factory=list)
    caller_overridden_keys: set[str] = field(default_factory=set)
    copies: int = 1


def _spiral_incompatible_reasons(
    cfg: dict[str, Any],
    spec_names: set[str],
    has_spiral_breaking_posts: bool,
    reinforced_regions: list[dict[str, Any]] | None = None,
    features: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Return concrete reasons why *cfg* / *spec_names* cannot coexist with spiral_mode=1."""
    from .algorithms.native import _SPIRAL_INCOMPATIBLE_ALGOS

    reasons: list[str] = []
    bad_specs = sorted(spec_names & _SPIRAL_INCOMPATIBLE_ALGOS)
    if bad_specs:
        reasons.append(f"incompatible algorithm(s): {', '.join(bad_specs)}")
    if has_spiral_breaking_posts and not ({"bricklayers", "nonplanar_infill"} & set(bad_specs)):
        reasons.append("incompatible post-processor (bricklayers/nonplanar_infill)")
    wl = _read_float(cfg, "wall_loops")
    if wl is not None and wl > 1.0:
        reasons.append(f"wall_loops={int(wl)}")
    inf = _read_float(cfg, "sparse_infill_density")
    if inf is not None and inf > 0.0:
        reasons.append(f"sparse_infill_density={inf:g}%")
    top = _read_float(cfg, "top_shell_layers")
    if top is not None and top > 0.0:
        reasons.append(f"top_shell_layers={int(top)}")
    if _read_bool(cfg, "enable_support", False):
        reasons.append("enable_support='1'")
    iron = _read_str(cfg, "ironing_type", "").lower()
    if iron and iron not in {"no ironing", "none", "0"}:
        reasons.append(f"ironing_type={iron!r}")
    if reinforced_regions:
        reinf_labels: list[str] = []
        for reg in reinforced_regions:
            if not isinstance(reg, dict):
                continue
            ov = threemf.resolve_region_overrides(reg)
            wl_r = _read_float(ov, "wall_loops")
            inf_r = _read_float(ov, "sparse_infill_density")
            top_r = _read_float(ov, "top_shell_layers")
            if (wl_r is not None and wl_r > 1.0) or (inf_r is not None and inf_r > 0.0) or (top_r is not None and top_r > 0.0):
                reinf_labels.append(str(reg.get("label") or (reg.get("selector") or {}).get("name") or "region"))
        if reinf_labels:
            reasons.append(f"reinforced_regions ({', '.join(reinf_labels)})")
    if features:
        feat_labels: list[str] = []
        for feat in features:
            if not isinstance(feat, dict):
                continue
            flabel = str(feat.get("label") or feat.get("id") or "feature")
            for cons in feat.get("constraints") or []:
                if not isinstance(cons, dict):
                    continue
                rule = str(cons.get("rule") or "").strip()
                strength = str(cons.get("strength") or "prefer").strip().lower()
                if rule in ("solid_region", "extra_perimeters", "ironing") and strength in ("must", "prefer"):
                    feat_labels.append(f"{flabel}:{rule}")
        if feat_labels:
            reasons.append(f"features ({', '.join(feat_labels)})")
    return reasons


def _raw_override_breaks_spiral(key: str, val: Any) -> str | None:
    if key == "wall_loops":
        fv = _read_float({key: val}, key)
        if fv is not None and fv > 1.0:
            return f"wall_loops={val!r} (>1)"
    elif key == "sparse_infill_density":
        fv = _read_float({key: val}, key)
        if fv is not None and fv > 0.0:
            return f"sparse_infill_density={val!r} (>0%)"
    elif key == "top_shell_layers":
        fv = _read_float({key: val}, key)
        if fv is not None and fv > 0.0:
            return f"top_shell_layers={val!r} (>0)"
    elif key == "enable_support" and _read_bool({key: val}, key, False):
        return f"enable_support={val!r}"
    elif key == "ironing_type":
        sv = _unwrap_scalar(val).lower()
        if sv and sv not in {"no ironing", "none", "0"}:
            return f"ironing_type={val!r}"
    return None


def merge_intent_and_caller_settings(
    *,
    manifest_obj: ResolvedManifest | None,
    caller_algorithms: list[str | dict[str, Any]] | None,
    caller_overrides: dict[str, Any] | None,
    override_intent: bool = False,
    caller_machine: str | None = None,
    caller_process: str | None = None,
    caller_filament: str | None = None,
    caller_plate_type: str | None = None,
    caller_arrange: bool | None = None,
    caller_copies: int | None = None,
    default_machine: str | None = None,
    default_process: str | None = None,
    default_plate_type: str = "Textured PEI Plate",
    default_arrange: bool = True,
    default_copies: int = 1,
) -> MergedSettingsPlan:
    """Merge designer metadata with caller targets/algorithms/overrides under strict designer-first precedence.

    When *manifest_obj* is present and *override_intent* is False (default):
      - Designer targets (machine, process, filament, plate_type, arrange) and settings
        (manifest_algos < manifest_overrides) are authoritative.
      - Any caller algorithm bundle that conflicts with a designer setting (or breaks
        spiral_mode compatibility in either direction) is skipped atomically.
      - Any caller explicit override on a designer-set key (or incompatible with designer's
        spiral/non-spiral mode) is skipped while non-conflicting keys apply.
      - Post-processors and adaptive specs are deduplicated without double-execution.
      - Skipped targets/bundles/keys emit a structured `intent_protected_keys` warning advisory.

    When *override_intent* is True (user explicitly asked to deviate from designer metadata):
      - Caller targets, algorithms, and explicit overrides may replace designer settings,
        dropping incompatible manifest post-processors when switching to spiral_mode=1, and
        emitting a structured `intent_override_conflict` warning advisory.
    """
    from .algorithms import detect_algorithm_conflicts, resolve_algorithm_specs
    from .algorithms.native import _SPIRAL_INCOMPATIBLE_ALGOS

    manifest_specs: list[str | dict[str, Any]] = []
    manifest_effective: dict[str, Any] = {}
    manifest_posts: list[dict[str, Any]] = []
    manifest_adaptive: list[dict[str, Any]] = []
    manifest_spec_names: set[str] = set()
    if manifest_obj:
        manifest_specs.extend(manifest_obj.native_algorithms)
        manifest_specs.extend(manifest_obj.post_processors)
        manifest_spec_names = {
            (sp if isinstance(sp, str) else str(sp.get("name") or ""))
            for sp in manifest_specs
        }
        manifest_algo_ov, manifest_posts, manifest_adaptive = resolve_algorithm_specs(manifest_specs)
        manifest_effective.update(manifest_algo_ov)
        manifest_effective.update(manifest_obj.overrides)

    skipped_bundles: list[str] = []
    skipped_overrides: list[str] = []
    replaced_targets: list[str] = []

    # 1. Resolve preset/layout targets (machine, process, filament, plate_type, arrange)
    def _resolve_target(field_name: str, cal_val: Any, default_val: Any) -> Any:
        man_val = getattr(manifest_obj, field_name) if manifest_obj else None
        if man_val is not None:
            if cal_val is not None and not _same_val(man_val, cal_val):
                if not override_intent:
                    skipped_overrides.append(f"{field_name} (designer={man_val!r}, requested={cal_val!r})")
                    return man_val
                replaced_targets.append(f"{field_name} ({man_val!r} -> {cal_val!r})")
                return cal_val
            return man_val
        return cal_val if cal_val is not None else default_val

    res_machine = _resolve_target("machine", caller_machine, default_machine)
    res_process = _resolve_target("process", caller_process, default_process)
    res_filament = _resolve_target("filament", caller_filament, None)
    res_plate_type = str(_resolve_target("plate_type", caller_plate_type, default_plate_type))
    res_arrange = bool(_resolve_target("arrange", caller_arrange, default_arrange))
    if caller_copies is not None:
        res_copies = threemf.validate_copies(caller_copies)
    elif manifest_obj is not None and manifest_obj.copies is not None:
        res_copies = threemf.validate_copies(manifest_obj.copies)
    else:
        res_copies = threemf.validate_copies(default_copies)

    combined: dict[str, Any] = dict(manifest_effective)
    locked_keys: dict[str, str] = {k: "manifest" for k in manifest_effective}
    applied_caller_specs: list[str | dict[str, Any]] = []

    manifest_has_spiral = _same_val(manifest_effective.get("spiral_mode"), "1") or ("spiral_vase" in manifest_spec_names)
    manifest_spiral_breaking_posts = any(
        p.get("name") in {"bricklayers", "nonplanar_infill"} for p in manifest_posts
    )
    manifest_spiral_blockers = _spiral_incompatible_reasons(
        manifest_effective,
        manifest_spec_names,
        manifest_spiral_breaking_posts,
        reinforced_regions=manifest_obj.reinforced_regions if manifest_obj else None,
        features=manifest_obj.features if manifest_obj else None,
    )
    caller_overridden_keys: set[str] = set()

    # Track post-processors and adaptive specs by name to prevent double execution
    merged_posts: list[dict[str, Any]] = [dict(p) for p in manifest_posts]
    merged_adaptive: list[dict[str, Any]] = [dict(a) for a in manifest_adaptive]
    replaced_specs: list[str] = []

    def _spec_identity(spec_dict: dict[str, Any]) -> tuple[str, str]:
        nm = str(spec_dict.get("name") or "")
        if nm == "external_script":
            p = spec_dict.get("params") or {}
            return (nm, f"{p.get('script', '')}:{p.get('args', [])}")
        return (nm, "")

    manifest_post_map = {_spec_identity(p): p for p in manifest_posts}
    manifest_adapt_map = {str(a.get("name") or ""): a for a in manifest_adaptive}

    # 2. Merge caller algorithms with atomic conflict protection & deduplication
    for spec in caller_algorithms or []:
        spec_name = spec if isinstance(spec, str) else str(spec.get("name") or "")
        spec_ov, spec_posts, spec_adapt = resolve_algorithm_specs([spec])
        if manifest_obj and not override_intent:
            collisions: list[str] = [
                f"{k} (designer={manifest_effective[k]!r}, bundle={v!r})"
                for k, v in spec_ov.items()
                if k in manifest_effective and not _same_val(manifest_effective[k], v)
            ]
            # Bidirectional spiral_vase incompatibility checks
            if manifest_has_spiral and spec_name in _SPIRAL_INCOMPATIBLE_ALGOS:
                collisions.append(f"spiral_mode='1' (incompatible with {spec_name})")
            elif (spec_name == "spiral_vase" or _same_val(spec_ov.get("spiral_mode"), "1")) and manifest_spiral_blockers:
                collisions.extend(f"designer {r}" for r in manifest_spiral_blockers)
            # Duplicate post-processor with conflicting params
            for sp in spec_posts:
                sid = _spec_identity(sp)
                if sid in manifest_post_map:
                    man_params = manifest_post_map[sid].get("params") or {}
                    cal_params = sp.get("params") or {}
                    if cal_params and cal_params != man_params:
                        collisions.append(f"{spec_name}.params (designer={man_params!r}, requested={cal_params!r})")
            # Duplicate adaptive spec (geometry_auto) with conflicting params
            for sa in spec_adapt:
                aname = str(sa.get("name") or "")
                if aname in manifest_adapt_map:
                    man_params = manifest_adapt_map[aname].get("params") or {}
                    cal_params = sa.get("params") or {}
                    if cal_params and cal_params != man_params:
                        collisions.append(f"{aname}.params (designer={man_params!r}, requested={cal_params!r})")
            if collisions:
                skipped_bundles.append(f"{spec_name}: {', '.join(collisions)}")
                continue

        applied_caller_specs.append(spec)
        if override_intent:
            caller_overridden_keys.update(spec_ov.keys())
        combined.update(spec_ov)
        for k in spec_ov:
            if k in manifest_effective and _same_val(manifest_effective[k], spec_ov[k]):
                locked_keys[k] = "manifest"
            else:
                locked_keys[k] = "algorithm"

        for sp in spec_posts:
            sid = _spec_identity(sp)
            existing_idx = next((i for i, ep in enumerate(merged_posts) if _spec_identity(ep) == sid), None)
            if existing_idx is not None:
                if (override_intent or manifest_obj is None) and (sp.get("params") or {}) != (merged_posts[existing_idx].get("params") or {}):
                    if manifest_obj and sid in manifest_post_map:
                        replaced_specs.append(f"{spec_name}.params ({merged_posts[existing_idx].get('params') or {}!r} -> {sp.get('params') or {}!r})")
                    merged_posts[existing_idx] = dict(sp)
                # Otherwise silently deduplicate (never execute bricklayers/nonplanar_infill twice!)
            else:
                merged_posts.append(dict(sp))

        for sa in spec_adapt:
            aname = str(sa.get("name") or "")
            existing_idx = next((i for i, ea in enumerate(merged_adaptive) if str(ea.get("name") or "") == aname), None)
            if existing_idx is not None:
                if (override_intent or manifest_obj is None) and (sa.get("params") or {}) != (merged_adaptive[existing_idx].get("params") or {}):
                    if manifest_obj and aname in manifest_adapt_map:
                        replaced_specs.append(f"{aname}.params ({merged_adaptive[existing_idx].get('params') or {}!r} -> {sa.get('params') or {}!r})")
                    merged_adaptive[existing_idx] = dict(sa)
            else:
                merged_adaptive.append(dict(sa))

    # 3. Merge caller explicit overrides
    for k, v in (caller_overrides or {}).items():
        if manifest_obj and not override_intent:
            if k in manifest_effective and not _same_val(manifest_effective[k], v):
                skipped_overrides.append(f"{k} (designer={manifest_effective[k]!r}, requested={v!r})")
                continue
            if manifest_has_spiral:
                bad_ov = _raw_override_breaks_spiral(k, v)
                if bad_ov:
                    skipped_overrides.append(f"{bad_ov} (incompatible with designer spiral_mode='1')")
                    continue
            if k == "spiral_mode" and _same_val(v, "1") and manifest_spiral_blockers:
                skipped_overrides.append(
                    f"spiral_mode={v!r} (incompatible with designer {', '.join(manifest_spiral_blockers)})"
                )
                continue
        combined[k] = v
        if override_intent:
            caller_overridden_keys.add(k)
        if k in manifest_effective and _same_val(manifest_effective[k], v):
            locked_keys[k] = "manifest"
        else:
            locked_keys[k] = "explicit_override"

    # 4. If override_intent=True switched into spiral_mode=1, drop incompatible manifest post-processors
    final_has_spiral = _same_val(combined.get("spiral_mode"), "1")
    dropped_manifest_posts: set[str] = set()
    if override_intent and final_has_spiral:
        caller_post_names = {
            (sp if isinstance(sp, str) else str(sp.get("name") or ""))
            for sp in applied_caller_specs
        }
        kept_posts: list[dict[str, Any]] = []
        for p in merged_posts:
            pname = str(p.get("name") or "")
            if (
                pname in {"bricklayers", "nonplanar_infill"}
                and _spec_identity(p) in manifest_post_map
                and pname not in caller_post_names
            ):
                dropped_manifest_posts.add(pname)
                replaced_specs.append(f"post_processor {pname} (dropped for spiral_mode='1')")
            else:
                kept_posts.append(p)
        merged_posts = kept_posts

    conflict_advs: list[Advisory] = []
    conflict_notes: list[str] = []
    preserved_list = [*skipped_bundles, *skipped_overrides]

    if manifest_obj:
        source_label = "ManufacturingIntent" if manifest_obj.kind == "manufacturing_intent" else "PrintManifest"
        if preserved_list:
            for item in skipped_bundles:
                conflict_notes.append(
                    f"Preserved {source_label} designer settings; skipped conflicting algorithm bundle {item}. "
                    "Pass override_intent=True to override."
                )
            for item in skipped_overrides:
                conflict_notes.append(
                    f"Preserved {source_label} designer setting; skipped conflicting override {item}. "
                    "Pass override_intent=True to override."
                )
            conflict_advs.append(
                Advisory(
                    id="intent_protected_keys",
                    category="layout",
                    severity="warning",
                    auto_applicable=False,
                    title=f"Preserved {source_label} designer settings over conflicting caller requests",
                    reason=(
                        f"Respected model designer metadata ({source_label}) and skipped "
                        f"{len(preserved_list)} conflicting item(s): {'; '.join(preserved_list)}. "
                        "Pass override_intent=True only if the user explicitly asks to override the designer."
                    ),
                    evidence={
                        "source": source_label,
                        "skipped_bundles": skipped_bundles,
                        "skipped_overrides": skipped_overrides,
                    },
                )
            )
        elif override_intent:
            replaced: list[str] = [*replaced_targets, *replaced_specs]
            for k, orig_val in manifest_effective.items():
                if k in combined and not _same_val(orig_val, combined[k]):
                    replaced.append(f"{k} ({orig_val!r} -> {combined[k]!r})")
            for msg in replaced:
                conflict_notes.append(f"Warning: override_intent=True replaced {source_label} setting {msg}.")
            if replaced:
                conflict_advs.append(
                    Advisory(
                        id="intent_override_conflict",
                        category="layout",
                        severity="warning",
                        auto_applicable=False,
                        title=f"Caller settings override {source_label} constraints",
                        reason=(
                            f"override_intent=True replaced {len(replaced)} {source_label} "
                            f"setting(s): {'; '.join(replaced)}."
                        ),
                        evidence={"source": source_label, "replaced": replaced},
                    )
                )

    effective_manifest_specs = [
        sp for sp in manifest_specs
        if (sp if isinstance(sp, str) else str(sp.get("name") or "")) not in dropped_manifest_posts
    ]
    algo_conflicts = detect_algorithm_conflicts(effective_manifest_specs + applied_caller_specs)
    if algo_conflicts:
        for c in algo_conflicts:
            conflict_notes.append(f"Warning: {c}")
        conflict_advs.append(
            Advisory(
                id="algorithm_composition_conflict",
                category="layout",
                severity="warning",
                auto_applicable=False,
                title="Conflicting slicing algorithm combination detected",
                reason=" ".join(algo_conflicts),
                evidence={"conflicts": algo_conflicts},
            )
        )

    return MergedSettingsPlan(
        machine=res_machine,
        process=res_process,
        filament=res_filament,
        plate_type=res_plate_type,
        arrange=res_arrange,
        combined_overrides=combined,
        locked_keys=locked_keys,
        post_processors=merged_posts,
        adaptive_specs=merged_adaptive,
        conflict_advisories=conflict_advs,
        conflict_notes=conflict_notes,
        preserved_from_intent=preserved_list,
        caller_overridden_keys=caller_overridden_keys,
        copies=res_copies,
    )


def analyze_model(
    settings: Settings,
    *,
    model_path: str | None = None,
    manifest_path: str | None = None,
    filament: str | None = None,
    process: str | None = None,
    machine: str | None = None,
    plate_type: str | None = None,
    overrides: dict[str, Any] | None = None,
    algorithms: list[str | dict[str, Any]] | None = None,
    engine: str | None = None,
    override_intent: bool = False,
    include_bodies: list[str] | None = None,
    exclude_bodies: list[str] | None = None,
    copies: int | None = None,
) -> PreflightReport:
    """Inspect a model's geometry + resolved presets/material and return a PreflightReport (<200ms)."""

    notes: list[str] = []
    manifest_obj: ResolvedManifest | None = None
    explicit_model: Path | None = None
    if model_path:
        raw_m = Path(model_path)
        explicit_model = raw_m if raw_m.is_absolute() else (settings.workspace_root / raw_m).resolve()

    explicit_man_path: Path | None = None
    if manifest_path:
        raw_man = Path(manifest_path)
        explicit_man_path = raw_man if raw_man.is_absolute() else (settings.workspace_root / raw_man).resolve()

    if explicit_model is not None and explicit_model.name.lower().endswith(".print.json"):
        explicit_man_path = explicit_model
        explicit_model = None

    if explicit_model is not None:
        raw_intent, src_path, origin = discover_intent_for_model(explicit_model, explicit_man_path)
        if raw_intent is not None and src_path is not None:
            if is_manufacturing_intent(raw_intent):
                manifest_obj = resolve_manufacturing_intent(raw_intent, src_path, explicit_model)
            else:
                manifest_obj = resolve_print_json(raw_intent, src_path, model_override=explicit_model)
            notes.append(f"Loaded intent ({origin}): {src_path.name}")
    elif explicit_man_path is not None:
        manifest_obj = resolve_manifest(explicit_man_path, model_override=None)
        notes.append(f"Loaded manifest: {explicit_man_path.name}")

    if manifest_obj:
        model = manifest_obj.model_path
        notes.extend(manifest_obj.notes)
    else:
        if explicit_model is None:
            raise ValueError("Provide either model_path or manifest_path.")
        model = explicit_model

    if not model.is_file():
        raise FileNotFoundError(f"Model not found: {model}")
    is_3mf = model.suffix.lower() == ".3mf"
    if (include_bodies is not None or exclude_bodies is not None) and not is_3mf:
        raise ValueError("include_bodies and exclude_bodies are only supported for .3mf models.")

    plan = merge_intent_and_caller_settings(
        manifest_obj=manifest_obj,
        caller_algorithms=algorithms,
        caller_overrides=overrides,
        override_intent=override_intent,
        caller_machine=machine,
        caller_process=process,
        caller_filament=filament,
        caller_plate_type=plate_type,
        caller_copies=copies,
        default_machine=settings.default_machine,
        default_process=settings.default_process,
        default_plate_type="Textured PEI Plate",
    )
    machine = plan.machine
    process = plan.process
    filament = plan.filament
    plate_type = plan.plate_type
    eff_copies = plan.copies

    chosen_engine = engine or settings.default_engine

    # Resolve presets gracefully (if a preset isn't installed in test/minimal env, continue with geometry-only)
    m_cfg: dict[str, Any] = {}
    p_cfg: dict[str, Any] = {}
    f_cfg: dict[str, Any] = {}
    for kind, name, target in (("machine", machine, m_cfg), ("process", process, p_cfg), ("filament", filament, f_cfg)):
        if not name:
            continue
        try:
            target.update(presets.resolve(settings, kind, name, engine=chosen_engine, flatten_for_cli=False))
        except FileNotFoundError:
            notes.append(f"Preset not found ({kind}={name!r}); falling back to defaults for {kind} checks.")

    if plan.combined_overrides:
        _apply_preview_overrides(plan.combined_overrides, m_cfg, p_cfg, f_cfg)
    notes.extend(plan.conflict_notes)

    caller_overridden_keys = set(plan.caller_overridden_keys)

    body_regions = [
        r
        for r in (manifest_obj.reinforced_regions if manifest_obj else [])
        if isinstance(r, dict)
        and isinstance(r.get("selector"), dict)
        and str((r.get("selector") or {}).get("type", "")).strip() == "body"
    ]
    if body_regions and not is_3mf:
        labels = [
            str(r.get("label") or (r.get("selector") or {}).get("name") or "region")
            for r in body_regions
        ]
        notes.append(
            f"Intent declares body reinforced_regions ({', '.join(labels)}), which require a .3mf model; "
            f"slicing {model.suffix or 'model'} globally."
        )

    features = list(manifest_obj.features) if manifest_obj else []
    design_lh = manifest_obj.design_layer_height_mm if manifest_obj else None
    lh_hints = manifest_obj.layer_height_hints if manifest_obj else None
    bed_xy, _ = geometry.parse_bed_geometry(m_cfg)

    brim_width = _read_float(p_cfg, "brim_width", 5.0) or 5.0
    applied_height_ranges: list[dict[str, Any]] = []
    unapplied_constraints: list[dict[str, Any]] = []

    if is_3mf and (include_bodies is not None or exclude_bodies is not None or eff_copies > 1):
        with tempfile.TemporaryDirectory(prefix="vibe-printing-analyze-") as tmp_dir_str:
            prep = threemf.prepare_3mf_for_slicing(
                model,
                Path(tmp_dir_str) / model.name,
                reinforced_regions=body_regions,
                features=features,
                include_bodies=include_bodies,
                exclude_bodies=exclude_bodies,
                copies=eff_copies,
                global_process=p_cfg,
                machine_cfg=m_cfg,
                design_layer_height_mm=design_lh,
                layer_height_hints=lh_hints,
                bed_size_mm=bed_xy,
                caller_overridden_keys=caller_overridden_keys,
                override_intent=override_intent,
            )
            notes.extend(prep.notes)
            applied_height_ranges = prep.applied_height_ranges
            unapplied_constraints = prep.unapplied_constraints
            geom = geometry.analyze_model_geometry(prep.output_path, machine_cfg=m_cfg, brim_width_mm=brim_width)
            geom.model_path = str(model)
    elif model.suffix.lower() == ".stl" and (eff_copies > 1 or features):
        with tempfile.TemporaryDirectory(prefix="vibe-printing-analyze-") as tmp_dir_str:
            tmp_dir = Path(tmp_dir_str)
            base_3mf = threemf.stl_to_3mf(model, tmp_dir / f"{model.stem}-base.3mf")
            prep = threemf.prepare_3mf_for_slicing(
                base_3mf,
                tmp_dir / f"{model.stem}.3mf",
                features=features,
                copies=eff_copies,
                global_process=p_cfg,
                machine_cfg=m_cfg,
                design_layer_height_mm=design_lh,
                layer_height_hints=lh_hints,
                bed_size_mm=bed_xy,
                caller_overridden_keys=caller_overridden_keys,
                override_intent=override_intent,
                dry_run=(eff_copies == 1),
            )
            notes.extend(prep.notes)
            applied_height_ranges = prep.applied_height_ranges
            unapplied_constraints = prep.unapplied_constraints
            geom_src = prep.output_path if eff_copies > 1 else model
            geom = geometry.analyze_model_geometry(geom_src, machine_cfg=m_cfg, brim_width_mm=brim_width)
            geom.model_path = str(model)
    else:
        if is_3mf and (body_regions or features):
            prep = threemf.prepare_3mf_for_slicing(
                model,
                model,
                reinforced_regions=body_regions,
                features=features,
                global_process=p_cfg,
                machine_cfg=m_cfg,
                design_layer_height_mm=design_lh,
                layer_height_hints=lh_hints,
                bed_size_mm=bed_xy,
                caller_overridden_keys=caller_overridden_keys,
                override_intent=override_intent,
                dry_run=True,
            )
            notes.extend(prep.notes)
            applied_height_ranges = prep.applied_height_ranges
            unapplied_constraints = prep.unapplied_constraints
        geom = geometry.analyze_model_geometry(model, machine_cfg=m_cfg, brim_width_mm=brim_width)
    advisories = evaluate_advisories(
        geom,
        machine_cfg=m_cfg,
        process_cfg=p_cfg,
        filament_cfg=f_cfg,
        plate_type=plate_type,
        locked_keys=plan.locked_keys,
    )
    intent_advs = evaluate_intent_advisories(
        manifest_obj,
        process_cfg=p_cfg,
        locked_keys=plan.locked_keys,
        unapplied_constraints=unapplied_constraints,
    )
    inv_advs = evaluate_inventory_advisories(
        settings,
        filament_name=filament,
        material_family=normalize_material_family(f_cfg.get("filament_type")),
    )
    if intent_advs:
        advisories.extend(intent_advs)
    if inv_advs:
        advisories.extend(inv_advs)
    if plan.conflict_advisories:
        advisories.extend(plan.conflict_advisories)
    if intent_advs or inv_advs or plan.conflict_advisories:
        advisories.sort(key=lambda a: (SEVERITY_ORDER.get(a.severity, 9), a.id))

    suggested_overrides, _ = collect_auto_overrides(advisories, min_severity="suggestion")
    suggested_algos = sorted({a for adv in advisories for a in adv.recommended_algorithms})
    blocking = [adv.title for adv in advisories if adv.severity == "critical" and not adv.auto_applicable]

    context = {
        "machine": machine,
        "process": process,
        "filament": filament,
        "material_family": normalize_material_family(f_cfg.get("filament_type")),
        "plate_type": plate_type,
        "nozzle_diameter_mm": _read_float(m_cfg, "nozzle_diameter", 0.4) or 0.4,
        "intent_loaded": manifest_obj is not None,
        "override_intent": override_intent,
        "copies": eff_copies,
        "feature_height_ranges": applied_height_ranges,
    }

    return PreflightReport(
        model=str(model),
        geometry=geom.to_dict(),
        context=context,
        advisories=[a.to_dict() for a in advisories],
        blocking_issues=blocking,
        suggested_overrides=suggested_overrides,
        suggested_algorithms=suggested_algos,
        notes=notes,
    )
