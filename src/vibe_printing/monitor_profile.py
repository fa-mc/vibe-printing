"""Zero-token .gcode.3mf job risk profiler and adaptive cadence planner for print monitoring."""

from __future__ import annotations

import json
import math
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

from . import slicer
from .config import Settings
from .manifest import THREEMF_INTENT_PATH

# Feature tags emitted by OrcaSlicer and Bambu Studio that represent high-risk transitions.
_OVERHANG_FEATURES = {
    "overhang wall",
    "bridge",
    "internal bridge",
    "floating vertical shell",
}
_SUPPORT_INTERFACE_FEATURES = {
    "support interface",
    "support transition",
}
_SUPPORT_FEATURES = {
    "support",
    "support interface",
    "support transition",
}
_BRIM_FEATURES = {"brim"}

# Minimum extruded length (mm) of overhang/bridge/support-interface on a layer to count as critical.
CRITICAL_FEATURE_MIN_LENGTH_MM = 15.0
CRITICAL_CLUSTER_GAP_LAYERS = 2


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def _parse_estimated_seconds(text: str) -> float:
    """Parse Orca/Bambu duration strings like '2h 14m 30s' or '27m 5s' into seconds."""
    if not text:
        return 0.0
    total = 0.0
    for num, unit in re.findall(r"(\d+(?:\.\d+)?)\s*([dhms])", text.lower()):
        v = float(num)
        if unit == "d":
            total += v * 86400.0
        elif unit == "h":
            total += v * 3600.0
        elif unit == "m":
            total += v * 60.0
        elif unit == "s":
            total += v
    return total


def _hex_luma(hex_color: str | None) -> float | None:
    """Compute perceptual luma (0..255) for an RGB/RGBA hex string like '#4A4E52FF'."""
    if not hex_color:
        return None
    s = hex_color.strip().lstrip("#")
    if len(s) < 6:
        return None
    try:
        r = int(s[0:2], 16)
        g = int(s[2:4], 16)
        b = int(s[4:6], 16)
    except ValueError:
        return None
    return 0.299 * r + 0.587 * g + 0.114 * b


def _normalize_color_hex(raw: str | None) -> str:
    if not raw:
        return ""
    s = raw.strip().lstrip("#")
    if len(s) >= 6 and all(c in "0123456789abcdefABCDEF" for c in s[:6]):
        return "#" + s[:6].upper()
    return ""


def _parse_slice_info(zf: zipfile.ZipFile) -> dict[str, Any]:
    out: dict[str, Any] = {
        "prediction_s": 0.0,
        "first_layer_time_s": 0.0,
        "weight_g": 0.0,
        "support_used": False,
        "label_object_enabled": False,
        "objects": [],
        "filaments": [],
    }
    if "Metadata/slice_info.config" not in zf.namelist():
        return out
    try:
        root = ET.fromstring(zf.read("Metadata/slice_info.config"))
    except ET.ParseError:
        return out

    plate = slicer._select_plate_one(root)
    if plate is None:
        return out

    meta: dict[str, str] = {}
    for el in plate.findall("./metadata"):
        k = el.attrib.get("key")
        if k:
            meta[k] = el.attrib.get("value", "")

    for key, target in (("prediction", "prediction_s"), ("first_layer_time", "first_layer_time_s"), ("weight", "weight_g")):
        try:
            out[target] = float(meta.get(key, 0.0) or 0.0)
        except ValueError:
            pass
    out["support_used"] = meta.get("support_used", "").lower() == "true"
    out["label_object_enabled"] = meta.get("label_object_enabled", "").lower() == "true"

    for obj in plate.findall("./object"):
        out["objects"].append({
            "identify_id": obj.attrib.get("identify_id", ""),
            "name": obj.attrib.get("name", ""),
            "skipped": obj.attrib.get("skipped", "false").lower() == "true",
        })

    for fil in plate.findall("./filament"):
        try:
            used_g = float(fil.attrib.get("used_g", 0.0) or 0.0)
        except ValueError:
            used_g = 0.0
        out["filaments"].append({
            "id": int(fil.attrib.get("id", 0) or 0),
            "type": fil.attrib.get("type", ""),
            "color": _normalize_color_hex(fil.attrib.get("color", "")),
            "used_g": used_g,
            "used_for_object": fil.attrib.get("used_for_object", "false").lower() == "true",
            "used_for_support": fil.attrib.get("used_for_support", "false").lower() == "true",
        })
    return out


def _parse_plate_json(zf: zipfile.ZipFile) -> dict[str, Any]:
    if "Metadata/plate_1.json" not in zf.namelist():
        return {}
    try:
        data = json.loads(zf.read("Metadata/plate_1.json").decode("utf-8", "ignore"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {}


def _parse_intent(zf: zipfile.ZipFile) -> dict[str, Any] | None:
    if THREEMF_INTENT_PATH not in zf.namelist():
        return None
    try:
        data = json.loads(zf.read(THREEMF_INTENT_PATH).decode("utf-8", "ignore"))
        return data if isinstance(data, dict) else None
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None


def _arc_distance(x0: float, y0: float, x1: float, y1: float, i_off: float, j_off: float, cw: bool) -> float:
    cx, cy = x0 + i_off, y0 + j_off
    r = math.hypot(i_off, j_off)
    if r <= 1e-6:
        return math.hypot(x1 - x0, y1 - y0)
    a0 = math.atan2(y0 - cy, x0 - cx)
    a1 = math.atan2(y1 - cy, x1 - cx)
    delta = (a0 - a1) if cw else (a1 - a0)
    while delta <= 0:
        delta += 2.0 * math.pi
    if delta > 2.0 * math.pi + 1e-3:
        delta -= 2.0 * math.pi
    return r * delta


def _analyze_gcode(gcode: str, prediction_s: float) -> dict[str, Any]:
    """Single-pass streaming G-code analyzer for per-layer Z, bbox, timing, and risk features."""
    layers: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None

    cur_x = 0.0
    cur_y = 0.0
    cur_z = 0.0
    cur_f = 3000.0  # mm/min fallback
    absolute_e = False
    prev_e = 0.0
    feature = ""
    in_body = False

    def new_layer() -> dict[str, Any]:
        entry = {
            "layer": len(layers) + 1,
            "z_mm": round(cur_z, 4),
            "raw_time_s": 0.0,
            "x_min": math.inf,
            "x_max": -math.inf,
            "y_min": math.inf,
            "y_max": -math.inf,
            "extrude_len_mm": 0.0,
            "overhang_mm": 0.0,
            "support_interface_mm": 0.0,
            "support_mm": 0.0,
            "brim_mm": 0.0,
        }
        layers.append(entry)
        return entry

    for raw_line in gcode.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(";"):
            if line.startswith("; CHANGE_LAYER"):
                in_body = True
                cur = new_layer()
            elif line.startswith("; Z_HEIGHT:") and cur is not None:
                try:
                    cur_z = float(line.split(":", 1)[1].strip())
                    cur["z_mm"] = round(cur_z, 4)
                except ValueError:
                    pass
            elif line.startswith("; FEATURE:"):
                feature = line.split(":", 1)[1].strip().lower()
            continue

        if line == "M82":
            absolute_e = True
            continue
        if line == "M83":
            absolute_e = False
            continue
        if line.startswith("G92 "):
            for tok in line.split():
                if tok.startswith(";"):
                    break
                if tok.startswith("E"):
                    try:
                        prev_e = float(tok[1:])
                    except ValueError:
                        pass
            continue

        if not in_body or cur is None:
            continue

        cmd = line.split(None, 1)[0]
        if cmd not in ("G0", "G1", "G2", "G3"):
            continue

        nx, ny, nz = cur_x, cur_y, cur_z
        i_off = 0.0
        j_off = 0.0
        has_e = False
        e_val = 0.0
        for tok in line.split()[1:]:
            if not tok or tok[0] == ";":
                break
            c = tok[0]
            try:
                v = float(tok[1:])
            except ValueError:
                continue
            if c == "X":
                nx = v
            elif c == "Y":
                ny = v
            elif c == "Z":
                nz = v
            elif c == "F" and v > 0:
                cur_f = v
            elif c == "I":
                i_off = v
            elif c == "J":
                j_off = v
            elif c == "E":
                has_e = True
                e_val = v

        extruding = False
        if has_e:
            if absolute_e:
                extruding = e_val > prev_e
                prev_e = e_val
            else:
                extruding = e_val > 0.0

        if cmd in ("G2", "G3"):
            dist = _arc_distance(cur_x, cur_y, nx, ny, i_off, j_off, cw=(cmd == "G2"))
        else:
            dist = math.hypot(nx - cur_x, ny - cur_y)

        if dist > 0.0:
            speed_mm_s = max(cur_f / 60.0, 1.0)
            cur["raw_time_s"] += dist / speed_mm_s

        if extruding and dist > 0.0:
            cur["extrude_len_mm"] += dist
            for px in (cur_x, nx):
                if px < cur["x_min"]:
                    cur["x_min"] = px
                if px > cur["x_max"]:
                    cur["x_max"] = px
            for py in (cur_y, ny):
                if py < cur["y_min"]:
                    cur["y_min"] = py
                if py > cur["y_max"]:
                    cur["y_max"] = py
            # For G2/G3 arcs, include approximate arc center +- radius extents safely inside bed.
            if cmd in ("G2", "G3") and (i_off != 0.0 or j_off != 0.0):
                r = math.hypot(i_off, j_off)
                cx, cy = cur_x + i_off, cur_y + j_off
                # Only update bounds from arc endpoints & midpoint to avoid full-circle inflation.
                a0 = math.atan2(cur_y - cy, cur_x - cx)
                a1 = math.atan2(ny - cy, nx - cx)
                delta = (a0 - a1) if cmd == "G2" else (a1 - a0)
                while delta <= 0:
                    delta += 2.0 * math.pi
                amid = a0 - delta / 2.0 if cmd == "G2" else a0 + delta / 2.0
                mx, my = cx + r * math.cos(amid), cy + r * math.sin(amid)
                cur["x_min"] = min(cur["x_min"], mx)
                cur["x_max"] = max(cur["x_max"], mx)
                cur["y_min"] = min(cur["y_min"], my)
                cur["y_max"] = max(cur["y_max"], my)

            if feature in _OVERHANG_FEATURES:
                cur["overhang_mm"] += dist
            if feature in _SUPPORT_INTERFACE_FEATURES:
                cur["support_interface_mm"] += dist
            if feature in _SUPPORT_FEATURES:
                cur["support_mm"] += dist
            if feature in _BRIM_FEATURES:
                cur["brim_mm"] += dist

        cur_x, cur_y, cur_z = nx, ny, nz

    # Fallback if G-code had no `; CHANGE_LAYER` comments (e.g. standalone FullControl G-code).
    if not layers:
        est_s = prediction_s or _parse_estimated_seconds(slicer._gcode_value(gcode, "estimated printing time (normal mode)"))
        return {
            "total_layers": 1,
            "height_mm": 0.2,
            "layer_times_s": [round(est_s or 60.0, 1)],
            "first_layer_time_s": round(est_s or 60.0, 1),
            "min_layer_time_s": round(est_s or 60.0, 1),
            "object_first_layers": [1],
            "has_brim": False,
            "has_supports_gcode": False,
            "overhang_layers": [],
            "support_interface_layers": [],
            "layer1_bbox_area_mm2": 0.0,
            "max_upper_bbox_area_mm2": 0.0,
            "overall_bbox_mm": {},
            "z_heights": [0.2],
        }

    # Normalize kinematic per-layer time against authoritative slicer total prediction.
    if prediction_s <= 0.0:
        m_est = re.search(r"total estimated time:\s*([^\n;]+)", gcode)
        prediction_s = _parse_estimated_seconds(m_est.group(1).strip()) if m_est else 0.0

    raw_total = sum(l["raw_time_s"] for l in layers)
    scale = (prediction_s / raw_total) if (prediction_s > 0.0 and raw_total > 0.0) else 1.25
    layer_times_s = [round(max(l["raw_time_s"] * scale, 1.0), 1) for l in layers]

    z_heights = [l["z_mm"] for l in layers]
    height_mm = round(max(z_heights) if z_heights else 0.0, 2)

    # B5: Detect object first layers via Z-height drop (handles is_seq_print=true deterministically).
    object_first_layers = [1]
    for idx in range(1, len(layers)):
        if layers[idx]["z_mm"] > 0.0 and layers[idx]["z_mm"] < layers[idx - 1]["z_mm"] - 1e-3:
            object_first_layers.append(layers[idx]["layer"])

    # B4.4: True brim detection from actual Layer 1 `; FEATURE: Brim` extrusion.
    has_brim = layers[0]["brim_mm"] > 1.0
    has_supports_gcode = any(l["support_mm"] > 5.0 for l in layers)

    # B4.3: Compute Layer 1 bbox vs upper-layer max bbox (for top_heavy_ratio & full 3D footprint).
    def _bbox_area(layer_row: dict[str, Any]) -> float:
        if layer_row["x_min"] == math.inf or layer_row["y_min"] == math.inf:
            return 0.0
        return max(0.0, (layer_row["x_max"] - layer_row["x_min"]) * (layer_row["y_max"] - layer_row["y_min"]))

    layer1_bbox_area = _bbox_area(layers[0])
    upper_areas = [_bbox_area(l) for l in layers[1:]]
    max_upper_bbox_area = max(upper_areas) if upper_areas else layer1_bbox_area

    valid_x = [l for l in layers if l["x_min"] != math.inf]
    overall_bbox_mm = {}
    if valid_x:
        overall_bbox_mm = {
            "x_min": round(min(l["x_min"] for l in valid_x), 2),
            "x_max": round(max(l["x_max"] for l in valid_x), 2),
            "y_min": round(min(l["y_min"] for l in valid_x), 2),
            "y_max": round(max(l["y_max"] for l in valid_x), 2),
            "z_min": 0.0,
            "z_max": height_mm,
        }

    # B4.6: Threshold overhangs & support interfaces by extruded length so tiny screw holes don't spam.
    overhang_layers = [
        l["layer"] for l in layers if l["overhang_mm"] >= CRITICAL_FEATURE_MIN_LENGTH_MM
    ]
    support_interface_layers = [
        l["layer"] for l in layers if l["support_interface_mm"] >= CRITICAL_FEATURE_MIN_LENGTH_MM
    ]

    # Ignore 1-second empty/trailing layers when computing min_layer_time_s.
    body_times = [t for l, t in zip(layers, layer_times_s) if l["extrude_len_mm"] > 2.0]
    min_layer_time_s = round(min(body_times) if body_times else layer_times_s[0], 1)

    return {
        "total_layers": len(layers),
        "height_mm": height_mm,
        "layer_times_s": layer_times_s,
        "first_layer_time_s": layer_times_s[0],
        "min_layer_time_s": min_layer_time_s,
        "object_first_layers": object_first_layers,
        "has_brim": has_brim,
        "has_supports_gcode": has_supports_gcode,
        "overhang_layers": overhang_layers,
        "support_interface_layers": support_interface_layers,
        "layer1_bbox_area_mm2": round(layer1_bbox_area, 1),
        "max_upper_bbox_area_mm2": round(max_upper_bbox_area, 1),
        "overall_bbox_mm": overall_bbox_mm,
        "z_heights": z_heights,
    }


def _cluster_critical_layers(raw_layers: list[int], gap: int = CRITICAL_CLUSTER_GAP_LAYERS) -> list[int]:
    """Merge adjacent/clustered layers within ±gap, keeping onset (+1 offset if inside cluster) cleanly."""
    if not raw_layers:
        return []
    ordered = sorted(set(raw_layers))
    clustered: list[int] = [ordered[0]]
    for layer in ordered[1:]:
        if layer - clustered[-1] > gap:
            clustered.append(layer)
    return clustered


def find_sliced_file_for_job(settings: Settings, subtask_name: str | None) -> Path | None:
    """Locate the most recent local .gcode.3mf matching an active printer subtask_name."""
    if not subtask_name:
        return None
    target = subtask_name.strip().lower()
    if target.endswith(".gcode.3mf"):
        target = target[: -len(".gcode.3mf")]
    elif target.endswith(".3mf"):
        target = target[: -len(".3mf")]
    if not target:
        return None

    search_dirs = [
        settings.output_dir,
        settings.workspace_root / "tools" / "bambu_agent" / "out",
        settings.workspace_root / "models",
    ]
    exact: list[Path] = []
    partial: list[Path] = []
    for root in search_dirs:
        if not root.is_dir():
            continue
        for p in root.rglob("*.gcode.3mf"):
            stem = p.name.lower().removesuffix(".gcode.3mf")
            if stem == target:
                exact.append(p)
            elif target in stem or stem in target:
                partial.append(p)

    pool = exact or partial
    if not pool:
        return None
    pool.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return pool[0].resolve()


def _extract_reference_thumbnail(zf: zipfile.ZipFile, out_dir: Path | None) -> str | None:
    if out_dir is None:
        return None
    names = set(zf.namelist())
    for cand in ("Metadata/plate_1.png", "Metadata/top_1.png", "Metadata/plate_1_small.png"):
        if cand in names:
            out_dir.mkdir(parents=True, exist_ok=True)
            dst = out_dir / "ref_plate.png"
            dst.write_bytes(zf.read(cand))
            return str(dst.resolve())
    return None


def _compute_archetypes_and_cadence(profile: dict[str, Any]) -> tuple[list[str], dict[str, Any], str]:
    """Classify part archetypes, build adaptive cadence parameters, and craft a compact vision brief."""
    tags: list[str] = []
    height_mm = float(profile.get("height_mm") or 0.0)
    slenderness = float(profile.get("slenderness_ratio") or 0.0)
    top_heavy = float(profile.get("top_heavy_ratio") or 1.0)
    obj_count = int(profile.get("object_count") or 1)
    is_seq = bool(profile.get("is_seq_print"))
    contact_area = float(profile.get("total_contact_area_mm2") or 0.0)
    min_obj_area = float(profile.get("min_object_area_mm2") or 0.0)
    min_layer_time = float(profile.get("min_layer_time_s") or 60.0)
    first_layer_time = float(profile.get("first_layer_time_s") or 90.0)
    support_used = bool(profile.get("support_used"))
    overhang_count = len(profile.get("overhang_critical_layers") or [])
    filament_type = (profile.get("filament_type") or "").upper()
    color_luma = _hex_luma(profile.get("filament_color"))
    total_layers = int(profile.get("total_layers") or 1)
    fuzzy_skin = str(profile.get("fuzzy_skin") or "none").strip().lower()
    has_fuzzy_skin = fuzzy_skin not in ("", "none", "disabled_fuzzy", "0", "false")
    sparse_infill_pattern = str(profile.get("sparse_infill_pattern") or "").strip().lower()
    raw_infill_density = str(profile.get("sparse_infill_density") or "").strip().rstrip("%")
    try:
        infill_density_pct = float(raw_infill_density) if raw_infill_density else 15.0
    except ValueError:
        infill_density_pct = 15.0
    spiral_mode = bool(profile.get("spiral_mode"))

    if height_mm > 0.0 and slenderness < 0.35 and contact_area >= 1500.0 and obj_count == 1:
        tags.append("wide_flat")
    if slenderness >= 2.2 or (height_mm >= 35.0 and min_obj_area > 0.0 and min_obj_area < 250.0):
        tags.append("tall_thin")
    if top_heavy >= 1.8 and height_mm >= 15.0:
        tags.append("top_heavy")
    if obj_count > 1:
        tags.append("multi_object")
    if is_seq:
        tags.append("by_object")
    if support_used:
        tags.append("supported")
    if overhang_count >= 2:
        tags.append("heavy_overhang")
    if min_layer_time < 20.0 and total_layers >= 15:
        tags.append("fast_layers")

    if "TPU" in filament_type:
        tags.append("tpu_flexible")
    elif "PETG" in filament_type:
        tags.append("petg")
    elif "ABS" in filament_type or "ASA" in filament_type:
        tags.append("abs_asa")
    elif "PLA" in filament_type:
        tags.append("pla")

    dark_filament = color_luma is not None and color_luma < 85.0
    if dark_filament:
        tags.append("dark_filament")
    if has_fuzzy_skin:
        tags.append("fuzzy_skin")
    if spiral_mode:
        tags.append("spiral_vase")

    # Scale Layer 1 polling dynamically for 14s..36min first layers (review finding C1).
    first_layer_interval_s = int(round(_clamp(first_layer_time / 4.0, 30.0, 180.0)))

    # Default cruise bounds
    cruise_min_s = 240
    cruise_max_s = 960  # 16 min
    blind_spot_cap_s = 1800  # 30 min
    tall_z_threshold_mm: float | None = None
    tall_cruise_max_s: int | None = None

    if "wide_flat" in tags and not any(t in tags for t in ("tall_thin", "top_heavy", "multi_object", "tpu_flexible", "spiral_vase")):
        cruise_min_s = 300
        cruise_max_s = 1500  # 25 min
        blind_spot_cap_s = 2400  # 40 min
    if "spiral_vase" in tags:
        cruise_min_s = min(cruise_min_s, 240)
        cruise_max_s = min(cruise_max_s, 660)  # 11 min for fragile single-wall shell
        blind_spot_cap_s = min(blind_spot_cap_s, 1200)  # 20 min
    if "tall_thin" in tags or "top_heavy" in tags:
        cruise_min_s = 210
        cruise_max_s = min(cruise_max_s, 600)  # 10 min
        blind_spot_cap_s = min(blind_spot_cap_s, 1200)  # 20 min
        min_dim = float(profile.get("min_base_dim_mm") or 10.0)
        tall_z_threshold_mm = round(max(12.0, min_dim * 2.0), 1)
        tall_cruise_max_s = 480  # 8 min U-shaped ceiling at high Z
    if "multi_object" in tags and not is_seq:
        cruise_min_s = min(cruise_min_s, 240)
        cruise_max_s = min(cruise_max_s, 720)  # 12 min
        blind_spot_cap_s = min(blind_spot_cap_s, 1500)
    if "tpu_flexible" in tags:
        # Compensates for dropping CoreXY Z-growth CV: tighter blind-spot vision cap catches silent buckling.
        cruise_min_s = min(cruise_min_s, 240)
        cruise_max_s = min(cruise_max_s, 660)  # 11 min
        blind_spot_cap_s = min(blind_spot_cap_s, 1200)  # 20 min
    if "abs_asa" in tags:
        cruise_max_s = min(cruise_max_s, 720)
        blind_spot_cap_s = min(blind_spot_cap_s, 1500)

    cadence = {
        "prep_poll_s": 35,
        "filament_swap_poll_s": 25,
        "first_layer_interval_s": first_layer_interval_s,
        "early_stabilization_end_layer": min(4, max(2, total_layers)),
        "cruise_min_s": cruise_min_s,
        "cruise_max_s": cruise_max_s,
        "cruise_backoff_factor": 1.4,
        "tall_z_threshold_mm": tall_z_threshold_mm,
        "tall_cruise_max_s": tall_cruise_max_s,
        "blind_spot_vision_cap_s": blind_spot_cap_s,
        "suspect_min_s": 30,
        "suspect_max_s": 90,
    }

    # Build a crisp 2-3 sentence vision brief for the ephemeral inspector subagent.
    parts_desc = f"{obj_count} object{'s' if obj_count != 1 else ''}"
    if is_seq:
        parts_desc += " (print-by-object sequence)"
    mat_desc = filament_type or "unknown filament"
    col_hex = profile.get("filament_color") or ""
    if col_hex:
        mat_desc += f" ({col_hex}{', low-contrast dark filament on dark PEI' if dark_filament else ''})"
    plate = profile.get("plate_type") or "Textured PEI"

    risk_notes: list[str] = []
    if "wide_flat" in tags:
        risk_notes.append("watch for L1 uneven squish/lift, surface blistering/pillowing, and nozzle buildup")
    if "tall_thin" in tags or "top_heavy" in tags:
        risk_notes.append("watch for base detachment, progressive lean/sag, curling tips, and knock-over")
    if "fast_layers" in tags:
        risk_notes.append("short layer times risk heat-soak deformation/collapse")
    if "tpu_flexible" in tags:
        risk_notes.append("watch for silent air-printing/under-extrusion (no spaghetti) and heavy stringing")
    if "petg" in tags:
        risk_notes.append("PETG prone to nozzle blobs/boogers and corner lifting; ignore minor wispy strings")
    if "abs_asa" in tags:
        risk_notes.append("watch for progressive corner warping/delamination")
    if "multi_object" in tags and not is_seq:
        risk_notes.append("verify all objects stay adhered so a loose piece does not drag into neighbors")
    if "by_object" in tags:
        risk_notes.append("each object restarts at Layer 1 on the plate; watch new footprints and gantry clearance")
    if spiral_mode:
        risk_notes.append("single-wall spiral vase shell; watch for wall separation or thin-shell collapse")
    if not risk_notes:
        risk_notes.append("watch for L1 adhesion lift, detachment, spaghetti, layer shifts, and hotend blobs")

    expected_normal: list[str] = ["front-left P1S purge line"]
    if profile.get("has_brim"):
        expected_normal.append("brim")
    if support_used:
        expected_normal.append("supports/tree supports")
    if has_fuzzy_skin:
        expected_normal.append(f"deliberate fuzzy skin ({fuzzy_skin}) rough/textured outer walls")
    if sparse_infill_pattern == "lightning" and not spiral_mode and infill_density_pct > 0.0:
        expected_normal.append("mostly hollow interior with sparse branching lightning infill")
    if spiral_mode:
        expected_normal.append("open-top single-wall spiral vase shell")

    brief = (
        f"Job: {parts_desc}, height ~{height_mm:.1f}mm ({total_layers} layers), {mat_desc} on {plate}. "
        f"Archetypes: {', '.join(tags) or 'standard'}. "
        f"Priorities: {'; '.join(risk_notes)}. "
        f"Expected normal features (do NOT flag): {', '.join(expected_normal)}."
    )
    return tags, cadence, brief


def build_monitor_plan(
    sliced_file: Path | str | None = None,
    *,
    telemetry: dict[str, Any] | None = None,
    session_dir: Path | None = None,
    auto_pause: bool = True,
    light_policy: str = "keep_on",
    notes: str | None = None,
) -> dict[str, Any]:
    """Build a complete MonitorPlan from a local .gcode.3mf (or live MQTT fallback)."""
    telemetry = telemetry or {}
    path = Path(sliced_file).resolve() if sliced_file else None

    if path is not None and path.is_file():
        with zipfile.ZipFile(path) as zf:
            gcode = zf.read("Metadata/plate_1.gcode").decode("utf-8", "ignore") if "Metadata/plate_1.gcode" in zf.namelist() else ""
            s_info = _parse_slice_info(zf)
            p_json = _parse_plate_json(zf)
            intent = _parse_intent(zf)
            ref_image = _extract_reference_thumbnail(zf, session_dir)

        g_stats = _analyze_gcode(gcode, prediction_s=s_info["prediction_s"])

        # Resolve active filament cleanly (B4.5) and per-slot mass breakdown.
        active_fils = [f for f in s_info["filaments"] if f.get("used_for_object") or f.get("used_g", 0) > 0]
        per_slot_grams: dict[int, float] = {}
        for f in s_info["filaments"]:
            ug = float(f.get("used_g") or 0.0)
            if ug > 0.0:
                fid = int(f.get("id") or 0)
                per_slot_grams[fid] = round(per_slot_grams.get(fid, 0.0) + ug, 2)
        if not per_slot_grams:
            for slot_idx, val in enumerate(slicer._parse_gcode_weight_list(gcode), start=1):
                if val > 0.0:
                    per_slot_grams[slot_idx] = round(val, 2)
        is_multi_filament = len(per_slot_grams) > 1

        if active_fils:
            fil_type = active_fils[0].get("type", "")
            fil_color = active_fils[0].get("color", "")
        else:
            raw_ft = slicer._gcode_value(gcode, "filament_type")
            fil_type = raw_ft.split(";")[0].strip().strip('"') if raw_ft else ""
            raw_cols = p_json.get("filament_colors") or []
            fil_color = _normalize_color_hex(raw_cols[0] if raw_cols else "")

        preset_idx = (
            active_fils[0]["id"] - 1
            if len(active_fils) == 1 and active_fils[0].get("id", 0) >= 1
            else (next(iter(per_slot_grams)) - 1 if len(per_slot_grams) == 1 else (0 if not is_multi_filament else None))
        )
        fil_preset = slicer._pick(slicer._gcode_value(gcode, "filament_settings_id"), preset_idx, ";")

        weight_g = float(s_info["weight_g"] or 0.0)
        if weight_g <= 0.0:
            weight_g = sum(per_slot_grams.values()) if per_slot_grams else slicer._parse_gcode_total_grams(gcode)

        # Override filament color/type from live MQTT AMS/external spool when active (fixes dummy #00AE42).
        tray = telemetry.get("active_tray") or {}
        if tray:
            live_col = _normalize_color_hex(tray.get("color"))
            if live_col:
                fil_color = live_col
            if not fil_type and tray.get("type") and tray["type"] != "(empty)":
                fil_type = tray["type"]

        bbox_objs = p_json.get("bbox_objects") or []
        object_count = max(len(bbox_objs), len(s_info["objects"]), len(g_stats["object_first_layers"]), 1)
        is_seq_print = bool(p_json.get("is_seq_print")) or len(g_stats["object_first_layers"]) > 1

        # Layer-1 contact area from plate_1.json (accurate contact area, not upper 3D bbox).
        obj_areas = [float(o["area"]) for o in bbox_objs if isinstance(o, dict) and o.get("area")]
        total_contact_area = round(sum(obj_areas), 1) if obj_areas else g_stats["layer1_bbox_area_mm2"]
        min_obj_area = round(min(obj_areas), 1) if obj_areas else total_contact_area

        # Min horizontal base dimension across objects for slenderness.
        base_dims: list[float] = []
        for o in bbox_objs:
            bb = o.get("bbox") if isinstance(o, dict) else None
            if isinstance(bb, list) and len(bb) == 4:
                dx = abs(float(bb[2]) - float(bb[0]))
                dy = abs(float(bb[3]) - float(bb[1]))
                if min(dx, dy) > 0.1:
                    base_dims.append(min(dx, dy))
        if not base_dims and g_stats["overall_bbox_mm"]:
            obb = g_stats["overall_bbox_mm"]
            dx = abs(obb["x_max"] - obb["x_min"])
            dy = abs(obb["y_max"] - obb["y_min"])
            if min(dx, dy) > 0.1:
                base_dims.append(min(dx, dy))
        min_base_dim = round(min(base_dims), 2) if base_dims else 20.0

        height_mm = g_stats["height_mm"]
        slenderness = round(height_mm / max(min_base_dim, 1.0), 2)
        base_for_ratio = max(g_stats["layer1_bbox_area_mm2"], total_contact_area, 1.0)
        top_heavy = round(g_stats["max_upper_bbox_area_mm2"] / base_for_ratio, 2) if g_stats["max_upper_bbox_area_mm2"] > 0 else 1.0

        # Planned pauses from ManufacturingIntent post_processing z_mm.
        planned_pause_layers: list[int] = []
        if intent and isinstance(intent.get("post_processing"), list):
            z_heights = g_stats["z_heights"]
            for step in intent["post_processing"]:
                z_mm = step.get("z_mm") if isinstance(step, dict) else None
                if z_mm is not None and z_heights:
                    best_idx = min(range(len(z_heights)), key=lambda i: abs(z_heights[i] - float(z_mm)))
                    planned_pause_layers.append(best_idx + 1)

        # Build clustered critical layers (avoid noise spam while hitting key transitions).
        overhang_crit = _cluster_critical_layers(g_stats["overhang_layers"])
        support_crit = _cluster_critical_layers(g_stats["support_interface_layers"])
        early_check = min(3, g_stats["total_layers"])
        all_critical = sorted(set(
            g_stats["object_first_layers"]
            + ([early_check] if early_check > 1 else [])
            + overhang_crit[:8]
            + support_crit[:6]
        ))

        # Prefer Orca's slice_info first_layer_time only if > 0; otherwise use G-code kinematic estimate.
        first_layer_time_s = s_info["first_layer_time_s"] if s_info["first_layer_time_s"] > 1.0 else g_stats["first_layer_time_s"]
        est_total_s = s_info["prediction_s"] if s_info["prediction_s"] > 0 else sum(g_stats["layer_times_s"])

        raw_fuzzy = (slicer._gcode_value(gcode, "fuzzy_skin") or "none").strip().lower()
        raw_infill_pat = (slicer._gcode_value(gcode, "sparse_infill_pattern") or "").strip().lower()
        raw_infill_den = (slicer._gcode_value(gcode, "sparse_infill_density") or "").strip()
        raw_spiral = (slicer._gcode_value(gcode, "spiral_mode") or "0").strip().lower()
        spiral_mode = raw_spiral in ("1", "true", "enabled", "yes")

        profile = {
            "source": "gcode_3mf",
            "sliced_file": str(path),
            "job_name": path.name.removesuffix(".gcode.3mf"),
            "total_layers": g_stats["total_layers"],
            "estimated_total_s": round(est_total_s, 1),
            "weight_g": round(weight_g, 2),
            "per_slot_grams": per_slot_grams,
            "is_multi_filament": is_multi_filament,
            "filament_preset": fil_preset,
            "height_mm": height_mm,
            "object_count": object_count,
            "is_seq_print": is_seq_print,
            "object_first_layers": g_stats["object_first_layers"],
            "total_contact_area_mm2": total_contact_area,
            "min_object_area_mm2": min_obj_area,
            "min_base_dim_mm": min_base_dim,
            "slenderness_ratio": slenderness,
            "top_heavy_ratio": top_heavy,
            "first_layer_time_s": round(first_layer_time_s, 1),
            "min_layer_time_s": g_stats["min_layer_time_s"],
            "layer_times_s": g_stats["layer_times_s"],
            "z_heights": g_stats["z_heights"],
            "has_brim": g_stats["has_brim"],
            "support_used": bool(s_info["support_used"] or g_stats["has_supports_gcode"]),
            "fuzzy_skin": raw_fuzzy,
            "sparse_infill_pattern": raw_infill_pat,
            "sparse_infill_density": raw_infill_den,
            "spiral_mode": spiral_mode,
            "overhang_critical_layers": overhang_crit[:8],
            "support_interface_layers": support_crit[:6],
            "critical_layers": all_critical,
            "planned_pause_layers": sorted(set(planned_pause_layers)),
            "filament_type": fil_type,
            "filament_color": fil_color,
            "plate_type": slicer._gcode_value(gcode, "curr_bed_type") or str(p_json.get("bed_type") or "Textured PEI Plate"),
            "overall_bbox_mm": g_stats["overall_bbox_mm"],
            "ref_image_path": ref_image,
        }
    else:
        # Telemetry-only fallback when print was started directly from Studio/SD card without local 3MF.
        total_layers = int(telemetry.get("total_layer_num") or 100)
        rem_s = float(telemetry.get("remaining_minutes") or 60) * 60.0
        avg_layer_s = round(max(rem_s / max(total_layers, 1), 15.0), 1)
        tray = telemetry.get("active_tray") or {}
        fil_type = tray.get("type", "") if tray.get("type") != "(empty)" else ""
        fil_color = _normalize_color_hex(tray.get("color"))
        profile = {
            "source": "telemetry_fallback",
            "sliced_file": None,
            "job_name": telemetry.get("job") or "unknown_job",
            "total_layers": total_layers,
            "estimated_total_s": round(rem_s, 1),
            "weight_g": 0.0,
            "per_slot_grams": {},
            "is_multi_filament": False,
            "filament_preset": "",
            "height_mm": round(total_layers * 0.2, 1),
            "object_count": 1,
            "is_seq_print": False,
            "object_first_layers": [1],
            "total_contact_area_mm2": 0.0,
            "min_object_area_mm2": 0.0,
            "min_base_dim_mm": 20.0,
            "slenderness_ratio": 1.0,
            "top_heavy_ratio": 1.0,
            "first_layer_time_s": round(max(avg_layer_s * 1.5, 60.0), 1),
            "min_layer_time_s": avg_layer_s,
            "layer_times_s": [],
            "z_heights": [],
            "has_brim": False,
            "support_used": False,
            "fuzzy_skin": "none",
            "sparse_infill_pattern": "",
            "sparse_infill_density": "",
            "spiral_mode": False,
            "overhang_critical_layers": [],
            "support_interface_layers": [],
            "critical_layers": [1, min(3, total_layers)],
            "planned_pause_layers": [],
            "filament_type": fil_type,
            "filament_color": fil_color,
            "plate_type": "Textured PEI Plate",
            "overall_bbox_mm": {},
            "ref_image_path": None,
        }

    archetypes, cadence, vision_brief = _compute_archetypes_and_cadence(profile)
    if notes:
        vision_brief = f"{vision_brief} User notes: {notes.strip()}"

    return {
        "auto_pause": bool(auto_pause),
        "light_policy": light_policy,
        "archetypes": archetypes,
        "dark_filament": "dark_filament" in archetypes,
        "profile": profile,
        "cadence": cadence,
        "vision_brief": vision_brief,
    }


def estimate_seconds_to_layer(plan: dict[str, Any], current_layer: int, target_layer: int, remaining_minutes: float | None = None) -> float:
    """Estimate wall-clock seconds from *current_layer* to *target_layer*."""
    if target_layer <= current_layer:
        return 0.0
    prof = plan.get("profile") or {}
    layer_times = prof.get("layer_times_s") or []
    if layer_times and 1 <= current_layer <= len(layer_times):
        end_idx = min(target_layer - 1, len(layer_times))
        est = sum(layer_times[current_layer - 1 : end_idx])
        if est > 0:
            return float(est)
    total_layers = max(int(prof.get("total_layers") or 1), 1)
    rem_layers = max(total_layers - current_layer, 1)
    rem_s = float(remaining_minutes) * 60.0 if remaining_minutes is not None and remaining_minutes > 0 else float(prof.get("estimated_total_s") or 1800.0)
    return (rem_s / rem_layers) * (target_layer - current_layer)


def estimated_layer_duration_s(plan: dict[str, Any], layer_num: int, remaining_minutes: float | None = None) -> float:
    """Estimated duration (seconds) of a single layer."""
    prof = plan.get("profile") or {}
    layer_times = prof.get("layer_times_s") or []
    if layer_times and 1 <= layer_num <= len(layer_times):
        return float(layer_times[layer_num - 1])
    total_layers = max(int(prof.get("total_layers") or 1), 1)
    if remaining_minutes is not None and remaining_minutes > 0:
        rem_layers = max(total_layers - max(layer_num - 1, 0), 1)
        return max(10.0, (float(remaining_minutes) * 60.0) / rem_layers)
    return max(15.0, float(prof.get("min_layer_time_s") or 45.0))
