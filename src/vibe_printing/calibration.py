"""Phase 2 Auto-Calibration Engine: Flow Ratio (YOLO/Fine) & Pressure Advance (K) for Bambu P1S/X1/A1.

Provides:
  - Parametric rigid-assembly 3MF plate generation with 4 corner L-fiducials,
    Flow Ratio calibration chips, and 90-degree Pressure Advance V-chevrons.
  - Slicer-backed G-code post-processing (exact per-chip relative-E flow scaling
    and per-chevron Bambu `M900 K... L1000 M10` injection with G90/G91, M82/M83,
    G2/G3, inline-comment, and EXECUTABLE_BLOCK_END handling) plus a direct-G-code fallback.
  - Closed-loop preset + spool provenance updates (`apply_calibration_result`)
    with physical safety bounds, pre-mutation validation, confirmation gate, and JSONL ledger recording.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import time
import uuid
import zipfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import advisor, algorithms, inventory, presets, slicer
from .config import Settings

SCHEMA_VERSION = "1.0"
THREEMF_CALIBRATION_PATH = "Metadata/vibe_calibration.json"

VALID_MODES = ("both", "flow", "pressure_advance")
VALID_PASS_TYPES = ("yolo", "fine", "custom")

DEFAULT_YOLO_DELTAS = (-0.06, -0.04, -0.02, 0.0, 0.02, 0.04, 0.06)
DEFAULT_FINE_DELTAS = (-0.04, -0.03, -0.02, -0.01, 0.0, 0.01, 0.02, 0.03, 0.04)
DEFAULT_PA_START = 0.00
DEFAULT_PA_END = 0.08
DEFAULT_PA_STEP = 0.01

FLOW_RATIO_MIN = 0.70
FLOW_RATIO_MAX = 1.30
FLOW_DELTA_WARN_ABS = 0.12
PA_K_MIN = 0.0
PA_K_MAX = 0.25
PA_K_DIRECT_DRIVE_WARN = 0.12
NOZZLE_MIN_MM = 0.10
NOZZLE_MAX_MM = 2.00

_G_MOVE_RE = re.compile(r"^\s*(G[0123])\b(.*)$")
_X_RE = re.compile(r"\bX(-?[\d.]+)")
_Y_RE = re.compile(r"\bY(-?[\d.]+)")
_E_TOKEN_RE = re.compile(r"(\bE)(-?[\d.]+)")
_GCODE_3MF_SUFFIX_RE = re.compile(r"\.gcode\.3mf$", re.I)

_CONTENT_TYPES_3MF = """<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
 <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
 <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>
</Types>
"""

_RELS_3MF = """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
 <Relationship Target="/3D/3dmodel.model" Id="rel-1" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>
</Relationships>
"""


@dataclass
class CalibrationJobResult:
    calibration_id: str
    mode: str
    pass_type: str
    generation_mode: str
    sliced_file: str
    manifest_path: str
    model_3mf_path: str
    filament: str
    filament_type: str
    machine: str
    process: str
    plate_type: str
    nozzle_diameter_mm: float
    layer_height_mm: float
    baseline_flow_ratio: float
    baseline_pressure_advance: float | None
    flow_chips: list[dict[str, Any]]
    pa_chevrons: list[dict[str, Any]]
    fiducials: list[dict[str, Any]]
    plate_bounds_mm: dict[str, float]
    print_time: str
    filament_grams: float
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _first_scalar(val: Any) -> Any:
    if isinstance(val, list):
        return val[0] if val else None
    return val


def _read_preset_float(cfg: dict[str, Any], key: str, default: float | None = None) -> float | None:
    raw = _first_scalar(cfg.get(key))
    if raw is None or raw == "":
        return default
    try:
        v = float(str(raw).strip().rstrip("%"))
        return v if math.isfinite(v) else default
    except (ValueError, TypeError):
        return default


def _validate_nozzle_mm(val: str | float) -> float:
    try:
        f = float(val)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"Invalid nozzle_diameter {val!r}: expected a finite number in [{NOZZLE_MIN_MM}, {NOZZLE_MAX_MM}].") from exc
    if not math.isfinite(f) or not (NOZZLE_MIN_MM <= f <= NOZZLE_MAX_MM):
        raise ValueError(f"nozzle_diameter {val!r} out of valid range [{NOZZLE_MIN_MM}, {NOZZLE_MAX_MM}] mm.")
    return f


def _format_nozzle_key(nozzle_mm: float) -> str:
    return f"{nozzle_mm:.2f}".rstrip("0").rstrip(".")


def _strip_gcode_3mf_suffix(name: str) -> str:
    return _GCODE_3MF_SUFFIX_RE.sub("", name)


def _atomic_write_text(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.stem}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _resolve_flow_deltas(pass_type: str, flow_deltas: list[float] | None) -> tuple[str, list[float]]:
    if flow_deltas is not None:
        cleaned = [round(float(d), 4) for d in flow_deltas]
        if len(cleaned) < 2 or len(cleaned) > 15:
            raise ValueError("flow_deltas must contain between 2 and 15 values.")
        for d in cleaned:
            if not math.isfinite(d) or not (-0.25 <= d <= 0.25):
                raise ValueError(f"flow delta {d!r} out of safe range [-0.25, +0.25].")
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("flow_deltas must not contain duplicates.")
        return "custom", cleaned
    if pass_type == "yolo":
        return "yolo", list(DEFAULT_YOLO_DELTAS)
    if pass_type == "fine":
        return "fine", list(DEFAULT_FINE_DELTAS)
    raise ValueError(f"pass_type must be 'yolo', 'fine', or 'custom' (with flow_deltas), got {pass_type!r}")


def _resolve_pa_values(
    k_values: list[float] | None,
    k_start: float,
    k_end: float,
    k_step: float,
) -> list[float]:
    if k_values is not None:
        cleaned = [round(float(k), 4) for k in k_values]
    else:
        if not math.isfinite(k_step) or k_step <= 0:
            raise ValueError("k_step must be > 0.")
        if not (math.isfinite(k_start) and math.isfinite(k_end)) or k_end < k_start:
            raise ValueError("k_end must be >= k_start.")
        steps = int(round((k_end - k_start) / k_step)) + 1
        if steps < 2 or steps > 15:
            raise ValueError(f"PA sweep produces {steps} chevrons; must be between 2 and 15.")
        cleaned = [round(k_start + i * k_step, 4) for i in range(steps)]
    if len(cleaned) < 2 or len(cleaned) > 15:
        raise ValueError("k_values must contain between 2 and 15 values.")
    for k in cleaned:
        if not math.isfinite(k) or not (PA_K_MIN <= k <= PA_K_MAX):
            raise ValueError(f"Pressure Advance K={k!r} out of safe range [{PA_K_MIN}, {PA_K_MAX}].")
    if len(set(cleaned)) != len(cleaned):
        raise ValueError("k_values must not contain duplicates.")
    return cleaned


# ---------------------------------------------------------------------------
# Manifold 3MF mesh builders (pure Python, watertight outward normals)
# ---------------------------------------------------------------------------


def _extrude_polygon_2d(
    pts_ccw: list[tuple[float, float]],
    tri_indices_ccw: list[tuple[int, int, int]],
    z_height: float,
) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]:
    """Extrude a simple CCW 2D polygon from z=0 to z=z_height into a watertight 3MF mesh."""
    n = len(pts_ccw)
    verts: list[tuple[float, float, float]] = [(x, y, 0.0) for x, y in pts_ccw] + [
        (x, y, z_height) for x, y in pts_ccw
    ]
    tris: list[tuple[int, int, int]] = []
    for a, b, c in tri_indices_ccw:
        tris.append((a, c, b))
    for a, b, c in tri_indices_ccw:
        tris.append((a + n, b + n, c + n))
    for i in range(n):
        j = (i + 1) % n
        tris.append((i, j, j + n))
        tris.append((i, j + n, i + n))
    return verts, tris


def _box_mesh(x0: float, y0: float, x1: float, y1: float, z_h: float) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]:
    pts = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    return _extrude_polygon_2d(pts, [(0, 1, 2), (0, 2, 3)], z_h)


def _l_fiducial_mesh(
    corner: str,
    outer_x: float,
    outer_y: float,
    arm_len: float,
    arm_w: float,
    z_h: float,
) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]], dict[str, float]]:
    """Build an L-shaped corner fiducial anchored at (outer_x, outer_y) extending inward."""
    canon = [(0.0, 0.0), (arm_len, 0.0), (arm_len, arm_w), (arm_w, arm_w), (arm_w, arm_len), (0.0, arm_len)]
    sx = 1.0 if corner in ("bl", "tl") else -1.0
    sy = 1.0 if corner in ("bl", "br") else -1.0
    pts = [(outer_x + sx * px, outer_y + sy * py) for px, py in canon]
    if sx * sy < 0:
        pts = [pts[0], pts[5], pts[4], pts[3], pts[2], pts[1]]
    tris_2d = [(0, 1, 2), (0, 2, 3), (0, 3, 4), (0, 4, 5)]
    verts, tris = _extrude_polygon_2d(pts, tris_2d, z_h)
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    bbox = {"x_min": round(min(xs), 3), "x_max": round(max(xs), 3), "y_min": round(min(ys), 3), "y_max": round(max(ys), 3)}
    return verts, tris, bbox


def _pa_chevron_mesh(
    apex_x: float,
    apex_y: float,
    leg_len: float,
    wall_t: float,
    z_h: float,
) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]], dict[str, float]]:
    """Build a 90-degree V-chevron pointing +Y with exact outer apex at (apex_x, apex_y)."""
    inv_sqrt2 = 1.0 / math.sqrt(2.0)
    d = leg_len * inv_sqrt2
    s = wall_t * inv_sqrt2
    pts = [
        (apex_x, apex_y),
        (apex_x - d, apex_y - d),
        (apex_x - d + s, apex_y - d - s),
        (apex_x, apex_y - 2.0 * s),
        (apex_x + d - s, apex_y - d - s),
        (apex_x + d, apex_y - d),
    ]
    tris_2d = [(0, 1, 2), (0, 2, 3), (0, 3, 4), (0, 4, 5)]
    verts, tris = _extrude_polygon_2d(pts, tris_2d, z_h)
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    bbox = {"x_min": round(min(xs), 3), "x_max": round(max(xs), 3), "y_min": round(min(ys), 3), "y_max": round(max(ys), 3)}
    return verts, tris, bbox


def _write_multi_object_3mf(
    out_path: Path,
    objects: list[tuple[str, list[tuple[float, float, float]], list[tuple[int, int, int]]]],
) -> Path:
    """Write a valid single-assembly 3MF preserving exact relative coordinates across all slicers."""
    obj_xml_parts: list[str] = []
    comp_items: list[str] = []
    for obj_id, (name, verts, tris) in enumerate(objects, start=1):
        v_lines = "\n".join(f'     <vertex x="{x:.4f}" y="{y:.4f}" z="{z:.4f}"/>' for x, y, z in verts)
        t_lines = "\n".join(f'     <triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in tris)
        obj_xml_parts.append(
            f'  <object id="{obj_id}" name="{name}" type="model">\n'
            f"   <mesh>\n"
            f"    <vertices>\n{v_lines}\n    </vertices>\n"
            f"    <triangles>\n{t_lines}\n    </triangles>\n"
            f"   </mesh>\n"
            f"  </object>"
        )
        comp_items.append(f'    <component objectid="{obj_id}"/>')

    assembly_id = len(objects) + 1
    obj_xml_parts.append(
        f'  <object id="{assembly_id}" name="calibration_plate" type="model">\n'
        f"   <components>\n"
        + "\n".join(comp_items)
        + "\n   </components>\n  </object>"
    )

    model_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xml:lang="en-US" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">\n'
        " <resources>\n"
        + "\n".join(obj_xml_parts)
        + "\n </resources>\n <build>\n"
        + f'  <item objectid="{assembly_id}"/>\n'
        + " </build>\n</model>\n"
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(out_path.parent), prefix=f".{out_path.stem}.", suffix=".tmp")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("[Content_Types].xml", _CONTENT_TYPES_3MF)
            z.writestr("_rels/.rels", _RELS_3MF)
            z.writestr("3D/3dmodel.model", model_xml.encode("utf-8"))
        os.replace(tmp, out_path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return out_path


# ---------------------------------------------------------------------------
# Parametric calibration plate layout planner
# ---------------------------------------------------------------------------


def build_calibration_layout(
    *,
    mode: str = "both",
    pass_type: str = "yolo",
    flow_deltas: list[float] | None = None,
    k_values: list[float] | None = None,
    k_start: float = DEFAULT_PA_START,
    k_end: float = DEFAULT_PA_END,
    k_step: float = DEFAULT_PA_STEP,
    baseline_flow_ratio: float = 0.98,
    baseline_pressure_advance: float | None = None,
    nozzle_diameter_mm: float = 0.4,
    layer_height_mm: float | None = None,
    bed_size_mm: float = slicer.BED_SIZE,
) -> tuple[dict[str, Any], list[tuple[str, list[tuple[float, float, float]], list[tuple[int, int, int]]]]]:
    """Compute centered bed layout + watertight 3MF meshes for Flow chips, PA chevrons & corner fiducials."""
    if mode not in VALID_MODES:
        raise ValueError(f"mode must be one of {VALID_MODES}, got {mode!r}")
    if pass_type not in VALID_PASS_TYPES:
        raise ValueError(f"pass_type must be one of {VALID_PASS_TYPES}, got {pass_type!r}")
    _validate_nozzle_mm(nozzle_diameter_mm)
    if not math.isfinite(baseline_flow_ratio) or not (0.5 <= baseline_flow_ratio <= 1.5):
        raise ValueError(f"baseline_flow_ratio out of range: {baseline_flow_ratio!r}")

    eff_layer_h = layer_height_mm if (layer_height_mm is not None and layer_height_mm > 0) else round(max(0.08, nozzle_diameter_mm * 0.5), 2)

    resolved_pass = pass_type
    deltas: list[float] = []
    if mode in ("flow", "both"):
        resolved_pass, deltas = _resolve_flow_deltas(pass_type, flow_deltas)
    pa_ks: list[float] = []
    if mode in ("pressure_advance", "both"):
        pa_ks = _resolve_pa_values(k_values, k_start, k_end, k_step)

    # Scale geometry sensibly for 0.2 / 0.4 / 0.6 / 0.8 mm nozzles and guarantee >= 3-5 layers
    scale = max(0.85, min(1.3, nozzle_diameter_mm / 0.4))
    chip_w = round(20.0 * scale, 1)
    chip_gap = 6.0
    chip_z = round(max(1.2, 5.0 * eff_layer_h), 2)

    pa_leg = round(12.0 * scale, 1)
    pa_wall = round(max(1.8, 5.0 * nozzle_diameter_mm), 2)
    pa_z = round(max(1.0, 4.0 * eff_layer_h), 2)
    inv_sqrt2 = 1.0 / math.sqrt(2.0)
    pa_w = round(2.0 * (pa_leg * inv_sqrt2 + pa_wall * inv_sqrt2), 2)
    pa_h = round(pa_leg * inv_sqrt2 + pa_wall * inv_sqrt2, 2)
    pa_gap_y = 3.6
    pa_pitch_y = round(pa_h + pa_gap_y, 2)

    fid_arm = 9.0
    fid_w = round(max(2.0, 5.0 * nozzle_diameter_mm), 2)
    fid_z = round(max(0.8, 3.0 * eff_layer_h), 2)
    pad = 8.0

    flow_local: list[dict[str, Any]] = []
    flow_w = 0.0
    flow_h = 0.0
    if deltas:
        cols = 3 if len(deltas) >= 5 else len(deltas)
        rows = math.ceil(len(deltas) / cols)
        flow_w = cols * chip_w + (cols - 1) * chip_gap
        flow_h = rows * chip_w + (rows - 1) * chip_gap
        for i, delta in enumerate(deltas):
            r = i // cols
            c = i % cols
            x0 = c * (chip_w + chip_gap)
            y0 = (rows - 1 - r) * (chip_w + chip_gap)
            eff = round(baseline_flow_ratio * (1.0 + delta), 4)
            sign = "+" if delta > 0 else ""
            flow_local.append({
                "id": f"flow_chip_{i}",
                "index": i,
                "label": f"{sign}{delta * 100:.1f}%",
                "delta": delta,
                "effective_flow_ratio": eff,
                "x0": x0,
                "y0": y0,
                "x1": x0 + chip_w,
                "y1": y0 + chip_w,
            })

    pa_local: list[dict[str, Any]] = []
    pa_block_w = 0.0
    pa_block_h = 0.0
    if pa_ks:
        pa_cols = 1 if len(pa_ks) <= 9 else 2
        pa_rows = math.ceil(len(pa_ks) / pa_cols)
        pa_col_gap = 8.0
        pa_block_w = pa_cols * pa_w + (pa_cols - 1) * pa_col_gap
        pa_block_h = pa_rows * pa_h + (pa_rows - 1) * pa_gap_y
        for i, k_val in enumerate(pa_ks):
            col = i // pa_rows
            row = i % pa_rows
            cx = col * (pa_w + pa_col_gap) + pa_w / 2.0
            y_bot = (pa_rows - 1 - row) * pa_pitch_y
            apex_y = y_bot + pa_h
            pa_local.append({
                "id": f"pa_chevron_{i}",
                "index": i,
                "label": f"K={k_val:.3f}",
                "k_value": k_val,
                "apex_x": cx,
                "apex_y": apex_y,
            })

    section_gap = 12.0 if (flow_local and pa_local) else 0.0
    content_w = flow_w + section_gap + pa_block_w
    content_h = max(flow_h, pa_block_h)

    flow_y_off = (content_h - flow_h) / 2.0
    pa_x_off = flow_w + section_gap
    pa_y_off = (content_h - pa_block_h) / 2.0

    plate_w = content_w + 2.0 * (fid_arm + pad)
    plate_h = content_h + 2.0 * (fid_arm + pad)
    if plate_w > bed_size_mm - 20.0 or plate_h > bed_size_mm - 20.0:
        raise ValueError(
            f"Calibration plate ({plate_w:.1f} x {plate_h:.1f} mm) exceeds safe area of {bed_size_mm:.0f} mm bed. "
            "Reduce number of chips/chevrons."
        )

    origin_x = round((bed_size_mm - plate_w) / 2.0, 2)
    origin_y = round((bed_size_mm - plate_h) / 2.0, 2)
    # Guard Bambu P1S/X1 front-left filament-cutter exclusion zone (x: 0..18, y: 0..28)
    if origin_x < 20.0 and origin_y < 30.0:
        raise ValueError(
            f"Calibration plate ({plate_w:.1f} x {plate_h:.1f} mm) intrudes into the Bambu front-left exclusion zone "
            f"(origin=({origin_x}, {origin_y})). Reduce number of chips/chevrons."
        )

    inner_x0 = origin_x + fid_arm + pad
    inner_y0 = origin_y + fid_arm + pad

    plate_bounds = {
        "x_min": round(origin_x, 3),
        "x_max": round(origin_x + plate_w, 3),
        "y_min": round(origin_y, 3),
        "y_max": round(origin_y + plate_h, 3),
    }

    objects: list[tuple[str, list[tuple[float, float, float]], list[tuple[int, int, int]]]] = []
    fiducials: list[dict[str, Any]] = []
    fid_specs = [
        ("tl", plate_bounds["x_min"], plate_bounds["y_max"]),
        ("tr", plate_bounds["x_max"], plate_bounds["y_max"]),
        ("br", plate_bounds["x_max"], plate_bounds["y_min"]),
        ("bl", plate_bounds["x_min"], plate_bounds["y_min"]),
    ]
    for corner, fx, fy in fid_specs:
        verts, tris, bbox = _l_fiducial_mesh(corner, fx, fy, fid_arm, fid_w, fid_z)
        fid_id = f"fiducial_{corner}"
        objects.append((fid_id, verts, tris))
        fiducials.append({
            "id": fid_id,
            "corner": corner,
            "x_mm": round(fx, 3),
            "y_mm": round(fy, 3),
            "bbox_mm": bbox,
        })

    flow_chips: list[dict[str, Any]] = []
    for item in flow_local:
        x0 = round(inner_x0 + item["x0"], 3)
        y0 = round(inner_y0 + flow_y_off + item["y0"], 3)
        x1 = round(inner_x0 + item["x1"], 3)
        y1 = round(inner_y0 + flow_y_off + item["y1"], 3)
        verts, tris = _box_mesh(x0, y0, x1, y1, chip_z)
        objects.append((item["id"], verts, tris))
        flow_chips.append({
            "id": item["id"],
            "index": item["index"],
            "label": item["label"],
            "delta": item["delta"],
            "effective_flow_ratio": item["effective_flow_ratio"],
            "bbox_mm": {"x_min": x0, "x_max": x1, "y_min": y0, "y_max": y1},
            "modified_extrusions": 0,
        })

    pa_chevrons: list[dict[str, Any]] = []
    for item in pa_local:
        ax = round(inner_x0 + pa_x_off + item["apex_x"], 3)
        ay = round(inner_y0 + pa_y_off + item["apex_y"], 3)
        verts, tris, bbox = _pa_chevron_mesh(ax, ay, pa_leg, pa_wall, pa_z)
        objects.append((item["id"], verts, tris))
        pa_chevrons.append({
            "id": item["id"],
            "index": item["index"],
            "label": item["label"],
            "k_value": item["k_value"],
            "apex_mm": {"x": ax, "y": ay},
            "bbox_mm": bbox,
            "m900_injections": 0,
            "matched_extrusions": 0,
        })

    layout = {
        "schema_version": SCHEMA_VERSION,
        "mode": mode,
        "pass_type": resolved_pass,
        "nozzle_diameter_mm": round(nozzle_diameter_mm, 3),
        "layer_height_mm": round(eff_layer_h, 3),
        "baseline_flow_ratio": round(baseline_flow_ratio, 4),
        "baseline_pressure_advance": round(baseline_pressure_advance, 4) if baseline_pressure_advance is not None else None,
        "plate_bounds_mm": plate_bounds,
        "fiducials": fiducials,
        "flow_chips": flow_chips,
        "pa_chevrons": pa_chevrons,
    }
    return layout, objects


# ---------------------------------------------------------------------------
# G-code post-processor (exact per-chip flow scaling + Bambu M900 PA injection)
# ---------------------------------------------------------------------------


def _shift_layout(layout: dict[str, Any], dx: float, dy: float) -> None:
    """Shift all layout bed coordinates in place by (dx, dy) if the slicer recentered the assembly."""
    if abs(dx) < 0.05 and abs(dy) < 0.05:
        return
    pb = layout["plate_bounds_mm"]
    pb["x_min"] = round(pb["x_min"] + dx, 3)
    pb["x_max"] = round(pb["x_max"] + dx, 3)
    pb["y_min"] = round(pb["y_min"] + dy, 3)
    pb["y_max"] = round(pb["y_max"] + dy, 3)
    for fid in layout["fiducials"]:
        fid["x_mm"] = round(fid["x_mm"] + dx, 3)
        fid["y_mm"] = round(fid["y_mm"] + dy, 3)
        b = fid["bbox_mm"]
        b["x_min"] = round(b["x_min"] + dx, 3)
        b["x_max"] = round(b["x_max"] + dx, 3)
        b["y_min"] = round(b["y_min"] + dy, 3)
        b["y_max"] = round(b["y_max"] + dy, 3)
    for chip in layout["flow_chips"]:
        b = chip["bbox_mm"]
        b["x_min"] = round(b["x_min"] + dx, 3)
        b["x_max"] = round(b["x_max"] + dx, 3)
        b["y_min"] = round(b["y_min"] + dy, 3)
        b["y_max"] = round(b["y_max"] + dy, 3)
    for chev in layout["pa_chevrons"]:
        chev["apex_mm"]["x"] = round(chev["apex_mm"]["x"] + dx, 3)
        chev["apex_mm"]["y"] = round(chev["apex_mm"]["y"] + dy, 3)
        b = chev["bbox_mm"]
        b["x_min"] = round(b["x_min"] + dx, 3)
        b["x_max"] = round(b["x_max"] + dx, 3)
        b["y_min"] = round(b["y_min"] + dy, 3)
        b["y_max"] = round(b["y_max"] + dy, 3)


def _in_bbox(x: float, y: float, bbox: dict[str, float], margin: float = 0.6) -> bool:
    return (bbox["x_min"] - margin) <= x <= (bbox["x_max"] + margin) and (
        bbox["y_min"] - margin
    ) <= y <= (bbox["y_max"] + margin)


def _scale_e_in_code_part(line: str, factor: float) -> str:
    """Scale only the E parameter in the executable part of a G-code line (preserving inline comments)."""
    code, sep, comment = line.partition(";")
    scaled = _E_TOKEN_RE.sub(lambda m: f"{m.group(1)}{float(m.group(2)) * factor:.5f}", code, count=1)
    return f"{scaled}{sep}{comment}"


def _insert_restore_before_end(lines: list[str], restore_cmd: str) -> None:
    """Insert a final M900 restore inside the executable block before end/footer markers."""
    markers = ("; EXECUTABLE_BLOCK_END", "; MACHINE_END_GCODE", "; CONFIG_BLOCK_START")
    for idx in range(len(lines) - 1, -1, -1):
        s = lines[idx].strip()
        if any(s.startswith(m) for m in markers):
            lines.insert(idx, restore_cmd)
            return
    for idx in range(len(lines) - 1, -1, -1):
        code = lines[idx].split(";", 1)[0].strip()
        if code.startswith(("M84", "M104 S0", "M140 S0")):
            lines.insert(idx, restore_cmd)
            return
    lines.append(restore_cmd)


def apply_calibration_gcode(
    gcode: str,
    layout: dict[str, Any],
    *,
    start_layer: int = 2,
    bbox_margin_mm: float = 0.6,
) -> tuple[str, dict[str, Any]]:
    """Inject per-chip relative-E flow scaling and per-chevron Bambu M900 K commands into sliced G-code."""
    # Only align layout center if the actual print footprint matches the planned plate size
    fp = slicer._print_footprint(gcode)
    if fp:
        pb = layout["plate_bounds_mm"]
        plan_w = pb["x_max"] - pb["x_min"]
        plan_h = pb["y_max"] - pb["y_min"]
        act_w = fp["x_max"] - fp["x_min"]
        act_h = fp["y_max"] - fp["y_min"]
        if abs(act_w - plan_w) <= 6.0 and abs(act_h - plan_h) <= 6.0:
            plan_cx = 0.5 * (pb["x_min"] + pb["x_max"])
            plan_cy = 0.5 * (pb["y_min"] + pb["y_max"])
            act_cx = 0.5 * (fp["x_min"] + fp["x_max"])
            act_cy = 0.5 * (fp["y_min"] + fp["y_max"])
            if abs(act_cx - plan_cx) <= 25.0 and abs(act_cy - plan_cy) <= 25.0:
                _shift_layout(layout, act_cx - plan_cx, act_cy - plan_cy)

    flow_chips: list[dict[str, Any]] = layout.get("flow_chips") or []
    pa_chevrons: list[dict[str, Any]] = layout.get("pa_chevrons") or []
    for c in flow_chips:
        c["modified_extrusions"] = 0
    for ch in pa_chevrons:
        ch["m900_injections"] = 0
        ch["matched_extrusions"] = 0

    baseline_k = layout.get("baseline_pressure_advance")
    if baseline_k is None:
        baseline_k = 0.02
    active_k: float | None = None
    active_chev_id: str | None = None

    lines = gcode.splitlines()
    out: list[str] = []
    layer_num = 0
    cur_x = 0.0
    cur_y = 0.0
    abs_xy = True
    rel_e: bool | None = None
    in_config = False
    in_executable = True
    total_flow_edits = 0
    total_pa_injections = 0

    for ln in lines:
        stripped = ln.strip()
        if stripped.startswith("; CONFIG_BLOCK_START"):
            in_config = True
            out.append(ln)
            continue
        if stripped.startswith("; CONFIG_BLOCK_END"):
            in_config = False
            out.append(ln)
            continue
        if stripped.startswith("; EXECUTABLE_BLOCK_START"):
            in_config = False
            in_executable = True
            out.append(ln)
            continue
        if stripped.startswith("; EXECUTABLE_BLOCK_END"):
            if active_k is not None and abs(active_k - baseline_k) > 1e-6:
                out.append(f"M900 K{baseline_k:.4f} L1000 M10 ; vibe-cal final restore")
                active_k = baseline_k
                active_chev_id = None
            in_executable = False
            out.append(ln)
            continue

        if in_config or not in_executable:
            out.append(ln)
            continue

        if stripped == "; CHANGE_LAYER":
            layer_num += 1
            out.append(ln)
            continue

        code = ln.split(";", 1)[0].strip()
        if not code:
            out.append(ln)
            continue

        # Track positioning & extrusion modes cleanly from executable code only
        first_tok = code.split()[0]
        if first_tok == "G90":
            abs_xy = True
            out.append(ln)
            continue
        if first_tok == "G91":
            abs_xy = False
            out.append(ln)
            continue
        if first_tok == "M83":
            rel_e = True
            out.append(ln)
            continue
        if first_tok == "M82":
            rel_e = False
            out.append(ln)
            continue

        m_move = _G_MOVE_RE.match(code)
        if not m_move:
            out.append(ln)
            continue

        cmd = m_move.group(1)
        rest = m_move.group(2)
        mx = _X_RE.search(rest)
        my = _Y_RE.search(rest)
        if abs_xy:
            nx = float(mx.group(1)) if mx else cur_x
            ny = float(my.group(1)) if my else cur_y
        else:
            nx = cur_x + (float(mx.group(1)) if mx else 0.0)
            ny = cur_y + (float(my.group(1)) if my else 0.0)

        m_e = _E_TOKEN_RE.search(rest) if cmd in ("G1", "G2", "G3") else None
        e_val = float(m_e.group(2)) if m_e else 0.0
        is_extruding = bool(m_e and e_val > 0.0 and (mx or my))

        if is_extruding and layer_num >= start_layer:
            mid_x = 0.5 * (cur_x + nx)
            mid_y = 0.5 * (cur_y + ny)

            matched_chip = None
            for chip in flow_chips:
                if _in_bbox(mid_x, mid_y, chip["bbox_mm"], margin=bbox_margin_mm):
                    matched_chip = chip
                    break

            matched_chev = None
            if matched_chip is None:
                for chev in pa_chevrons:
                    if _in_bbox(mid_x, mid_y, chev["bbox_mm"], margin=bbox_margin_mm):
                        matched_chev = chev
                        break

            if matched_chev is not None:
                target_k = float(matched_chev["k_value"])
                # Emit M900 whenever entering a new chevron (even if target_k == baseline_k)
                if active_chev_id != matched_chev["id"] or active_k is None or abs(active_k - target_k) > 1e-6:
                    out.append(f"M900 K{target_k:.4f} L1000 M10 ; vibe-cal {matched_chev['id']}")
                    active_k = target_k
                    active_chev_id = matched_chev["id"]
                    matched_chev["m900_injections"] += 1
                    total_pa_injections += 1
                matched_chev["matched_extrusions"] += 1
                out.append(ln)
            elif matched_chip is not None:
                if rel_e is False:
                    raise ValueError(
                        "Calibration G-code post-processor requires relative extrusion (M83); "
                        "absolute extrusion (M82) is active during flow-chip printing."
                    )
                if active_k is not None and abs(active_k - baseline_k) > 1e-6:
                    out.append(f"M900 K{baseline_k:.4f} L1000 M10 ; vibe-cal restore baseline")
                    active_k = baseline_k
                active_chev_id = None
                factor = max(0.75, min(1.25, 1.0 + float(matched_chip["delta"])))
                out.append(_scale_e_in_code_part(ln, factor))
                matched_chip["modified_extrusions"] += 1
                total_flow_edits += 1
            else:
                if active_k is not None and abs(active_k - baseline_k) > 1e-6:
                    out.append(f"M900 K{baseline_k:.4f} L1000 M10 ; vibe-cal restore baseline")
                    active_k = baseline_k
                active_chev_id = None
                out.append(ln)
        else:
            out.append(ln)

        cur_x, cur_y = nx, ny

    if rel_e is False and flow_chips and total_flow_edits == 0:
        raise ValueError("Calibration G-code post-processor requires relative extrusion (M83); absolute extrusion (M82) detected.")

    if active_k is not None and abs(active_k - baseline_k) > 1e-6:
        _insert_restore_before_end(out, f"M900 K{baseline_k:.4f} L1000 M10 ; vibe-cal final restore")

    missing_chips = [c["id"] for c in flow_chips if c["modified_extrusions"] == 0]
    missing_chevs = [c["id"] for c in pa_chevrons if c["matched_extrusions"] == 0]
    if missing_chips or missing_chevs:
        raise RuntimeError(
            f"Calibration G-code post-processor missed elements (chips={missing_chips}, chevrons={missing_chevs}). "
            "Check layer count (>=2 layers required) and plate bounds."
        )

    stats = {
        "layers_seen": layer_num,
        "total_flow_extrusions_scaled": total_flow_edits,
        "total_pa_m900_injections": total_pa_injections,
    }
    return "\n".join(out) + "\n", stats


# ---------------------------------------------------------------------------
# Direct parametric G-code fallback (no slicer binary required)
# ---------------------------------------------------------------------------


def _generate_direct_calibration_gcode(
    layout: dict[str, Any],
    *,
    nozzle_temp: int,
    bed_temp: int,
    layer_height: float,
    filament_type: str,
    filament_name: str,
    plate_type: str,
    estimated_seconds: int = 600,
) -> str:
    """Emit self-contained relative-extrusion (M83) calibration G-code for fallback/offline use."""
    nozzle = float(layout["nozzle_diameter_mm"])
    line_w = round(nozzle * 1.05, 3)
    e_per_mm = (line_w * layer_height) / 2.40528 * float(layout["baseline_flow_ratio"])
    layers = 4
    bed_key = slicer.BED_TEMP_KEYS.get(plate_type, "textured_plate_temp")
    lines = [
        "; vibe-printing direct calibration G-code (M83 relative extrusion)",
        f"; total layer number: {layers}",
        f"; total estimated time: {estimated_seconds // 60}m {estimated_seconds % 60}s",
        f"; filament_type = {filament_type}",
        f'; filament_settings_id = "{filament_name}"',
        f"; nozzle_temperature = {nozzle_temp}",
        f"; {bed_key} = {bed_temp}",
        f"; curr_bed_type = {plate_type}",
        "G21 ; mm",
        "G90 ; absolute positioning",
        "M83 ; relative extrusion",
        f"M140 S{bed_temp}",
        f"M104 S{nozzle_temp}",
        "G28 ; home",
        f"M190 S{bed_temp}",
        f"M109 S{nozzle_temp}",
        "G92 E0",
        "M106 S0",
    ]

    def _travel_with_retract(x: float, y: float, z: float | None = None) -> None:
        lines.append("G1 E-0.80000 F2400")
        z_part = f" Z{z:.3f}" if z is not None else ""
        lines.append(f"G0 X{x:.3f} Y{y:.3f}{z_part} F9000")
        lines.append("G1 E0.80000 F2400")

    def emit_rect_hatch(x0: float, y0: float, x1: float, y1: float, z: float, angle_flip: bool, feed: int) -> None:
        _travel_with_retract(x0, y0, z)
        perim = [(x1, y0), (x1, y1), (x0, y1), (x0, y0)]
        px, py = x0, y0
        for nx, ny in perim:
            dist = math.hypot(nx - px, ny - py)
            lines.append(f"G1 X{nx:.3f} Y{ny:.3f} E{dist * e_per_mm:.5f} F{feed}")
            px, py = nx, ny
        step = line_w
        if not angle_flip:
            y = y0 + step
            while y < y1 - step * 0.5:
                lines.append(f"G0 X{x0 + step:.3f} Y{y:.3f} F9000")
                dist = max(0.1, (x1 - step) - (x0 + step))
                lines.append(f"G1 X{x1 - step:.3f} Y{y:.3f} E{dist * e_per_mm:.5f} F{feed}")
                y += step
        else:
            x = x0 + step
            while x < x1 - step * 0.5:
                lines.append(f"G0 X{x:.3f} Y{y0 + step:.3f} F9000")
                dist = max(0.1, (y1 - step) - (y0 + step))
                lines.append(f"G1 X{x:.3f} Y{y1 - step:.3f} E{dist * e_per_mm:.5f} F{feed}")
                x += step

    def emit_chevron(chev: dict[str, Any], z: float, feed: int) -> None:
        ax = float(chev["apex_mm"]["x"])
        ay = float(chev["apex_mm"]["y"])
        b = chev["bbox_mm"]
        half_w = 0.5 * (b["x_max"] - b["x_min"]) - line_w
        lx, ly = ax - half_w, ay - half_w
        rx, ry = ax + half_w, ay - half_w
        for off in (0.0, line_w, 2.0 * line_w):
            _travel_with_retract(lx, ly - off, z)
            d1 = math.hypot(ax - lx, (ay - off) - (ly - off))
            lines.append(f"G1 X{ax:.3f} Y{ay - off:.3f} E{d1 * e_per_mm:.5f} F{feed}")
            d2 = math.hypot(rx - ax, (ry - off) - (ay - off))
            lines.append(f"G1 X{rx:.3f} Y{ry - off:.3f} E{d2 * e_per_mm:.5f} F{feed}")

    for lyr in range(1, layers + 1):
        z = round(lyr * layer_height, 3)
        lines.append("; CHANGE_LAYER")
        lines.append(f"; Z_HEIGHT: {z:.3f}")
        lines.append(f"; LAYER_HEIGHT: {layer_height:.3f}")
        if lyr == 2:
            lines.append("M106 S180")
        chip_feed = 2400 if lyr == 1 else 4800
        pa_feed = 2400 if lyr == 1 else 9000
        if lyr <= 2:
            for fid in layout["fiducials"]:
                b = fid["bbox_mm"]
                emit_rect_hatch(b["x_min"], b["y_min"], b["x_max"], b["y_max"], z, False, chip_feed)
        for chip in layout["flow_chips"]:
            b = chip["bbox_mm"]
            emit_rect_hatch(b["x_min"], b["y_min"], b["x_max"], b["y_max"], z, lyr % 2 == 0, chip_feed)
        if lyr <= 3:
            for chev in layout["pa_chevrons"]:
                emit_chevron(chev, z, pa_feed)

    lines.extend([
        "M106 S0",
        "M104 S0",
        "M140 S0",
        "G0 Z20 F3000",
        "M84",
        "; EXECUTABLE_BLOCK_END",
    ])
    return "\n".join(lines) + "\n"


def _embed_calibration_in_3mf(sliced_path: Path, new_gcode: str, manifest: dict[str, Any]) -> None:
    """Update Metadata/plate_1.gcode, MD5, and embed Metadata/vibe_calibration.json atomically."""
    gcode_bytes = new_gcode.replace("\r\n", "\n").encode("utf-8")
    md5_bytes = hashlib.md5(gcode_bytes).hexdigest().upper().encode("utf-8")
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=str(sliced_path.parent), prefix=f".{sliced_path.stem}.", suffix=".tmp")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        with zipfile.ZipFile(sliced_path) as zi, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zo:
            for item in zi.infolist():
                if item.filename == "Metadata/plate_1.gcode":
                    zo.writestr(item, gcode_bytes)
                elif item.filename == "Metadata/plate_1.gcode.md5":
                    zo.writestr(item, md5_bytes)
                elif item.filename == THREEMF_CALIBRATION_PATH:
                    continue
                else:
                    zo.writestr(item, zi.read(item.filename))
            zo.writestr(THREEMF_CALIBRATION_PATH, manifest_bytes)
        os.replace(tmp, sliced_path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def load_calibration_manifest(
    settings: Settings,
    *,
    sliced_file: str | None = None,
    manifest_path: str | None = None,
) -> dict[str, Any]:
    """Load calibration plate metadata from a .gcode.3mf or sibling *.calibration.json file."""
    if manifest_path:
        raw = Path(manifest_path)
        p = raw.resolve() if raw.is_absolute() else (settings.workspace_root / raw).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Calibration manifest not found: {p}")
        return json.loads(p.read_text(encoding="utf-8"))
    if sliced_file:
        raw = Path(sliced_file)
        p = raw.resolve() if raw.is_absolute() else (settings.workspace_root / raw).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Sliced calibration file not found: {p}")
        if p.suffix.lower() == ".json":
            return json.loads(p.read_text(encoding="utf-8"))
        with zipfile.ZipFile(p) as z:
            if THREEMF_CALIBRATION_PATH in z.namelist():
                return json.loads(z.read(THREEMF_CALIBRATION_PATH).decode("utf-8"))
        sibling = p.with_name(_strip_gcode_3mf_suffix(p.name) + ".calibration.json")
        if sibling.is_file():
            return json.loads(sibling.read_text(encoding="utf-8"))
        raise FileNotFoundError(
            f"No {THREEMF_CALIBRATION_PATH} embedded in {p.name} and no sibling {sibling.name} found."
        )
    raise ValueError("Provide either sliced_file or manifest_path.")


# ---------------------------------------------------------------------------
# Public API: generate_calibration_job
# ---------------------------------------------------------------------------


def generate_calibration_job(
    settings: Settings,
    *,
    filament: str,
    mode: str = "both",
    pass_type: str = "yolo",
    flow_deltas: list[float] | None = None,
    k_values: list[float] | None = None,
    k_start: float = DEFAULT_PA_START,
    k_end: float = DEFAULT_PA_END,
    k_step: float = DEFAULT_PA_STEP,
    process: str | None = None,
    machine: str | None = None,
    plate_type: str = "Textured PEI Plate",
    nozzle_diameter: float | None = None,
    spool_id: str | None = None,
    engine: str | None = None,
    direct_gcode: bool = False,
) -> CalibrationJobResult:
    """Generate and slice a P1S-ready Flow Ratio & Pressure Advance calibration .gcode.3mf job."""
    if mode not in VALID_MODES:
        raise ValueError(f"mode must be one of {VALID_MODES}, got {mode!r}")
    if plate_type not in slicer.PLATE_TYPES:
        raise ValueError(f"plate_type must be one of {slicer.PLATE_TYPES}, got {plate_type!r}")
    if nozzle_diameter is not None:
        _validate_nozzle_mm(nozzle_diameter)

    chosen_machine = machine or settings.default_machine
    chosen_process = process or settings.default_process
    chosen_engine = engine or settings.default_engine
    notes: list[str] = []

    m_cfg: dict[str, Any] = {}
    p_cfg: dict[str, Any] = {}
    f_cfg: dict[str, Any] = {}
    try:
        f_cfg = presets.resolve(settings, "filament", filament, engine=chosen_engine, flatten_for_cli=False)
    except FileNotFoundError:
        if not direct_gcode:
            raise
        notes.append(f"Filament preset {filament!r} not found locally; using generic PLA defaults for direct_gcode.")
    try:
        m_cfg = presets.resolve(settings, "machine", chosen_machine, engine=chosen_engine, flatten_for_cli=False)
    except FileNotFoundError:
        if not direct_gcode:
            raise
    try:
        p_cfg = presets.resolve(settings, "process", chosen_process, engine=chosen_engine, flatten_for_cli=False)
    except FileNotFoundError:
        if not direct_gcode:
            raise

    resolved_nozzle = (
        float(nozzle_diameter)
        if nozzle_diameter is not None
        else (_read_preset_float(m_cfg, "nozzle_diameter", 0.4) or 0.4)
    )
    resolved_layer_h = _read_preset_float(p_cfg, "layer_height", round(resolved_nozzle * 0.5, 2)) or 0.2
    baseline_flow = _read_preset_float(f_cfg, "filament_flow_ratio", 0.98) or 0.98
    pa_enabled = str(_first_scalar(f_cfg.get("enable_pressure_advance")) or "0").strip() == "1"
    baseline_pa = _read_preset_float(f_cfg, "pressure_advance", None) if pa_enabled else None
    fil_type = str(_first_scalar(f_cfg.get("filament_type")) or "PLA")
    fil_family = advisor.normalize_material_family(fil_type)

    bed_size = slicer.BED_SIZE
    printable_area = m_cfg.get("printable_area")
    if isinstance(printable_area, list) and printable_area:
        try:
            xs = [float(str(pt).split("x")[0]) for pt in printable_area]
            ys = [float(str(pt).split("x")[1]) for pt in printable_area]
            bed_size = min(max(xs) - min(xs), max(ys) - min(ys))
        except (ValueError, IndexError):
            pass

    layout, objects = build_calibration_layout(
        mode=mode,
        pass_type=pass_type,
        flow_deltas=flow_deltas,
        k_values=k_values,
        k_start=k_start,
        k_end=k_end,
        k_step=k_step,
        baseline_flow_ratio=baseline_flow,
        baseline_pressure_advance=baseline_pa,
        nozzle_diameter_mm=resolved_nozzle,
        layer_height_mm=resolved_layer_h,
        bed_size_mm=bed_size,
    )

    cal_id = f"cal-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    cal_dir = settings.output_dir / "calibration" / cal_id
    cal_dir.mkdir(parents=True, exist_ok=True)
    plate_3mf = cal_dir / f"{cal_id}_plate.3mf"
    _write_multi_object_3mf(plate_3mf, objects)

    use_direct = direct_gcode
    if not use_direct:
        try:
            slicer._pick_engine_exe(settings, chosen_engine)
        except FileNotFoundError:
            use_direct = True
            notes.append(
                f"No {chosen_engine} slicer binary found; fell back to direct_gcode packaging "
                "(install OrcaSlicer for full P1S machine start/end & AMS routines)."
            )

    if not use_direct:
        cal_overrides: dict[str, Any] = {
            "top_surface_pattern": "monotonic",
            "wall_loops": "2",
            "top_shell_layers": "4",
            "sparse_infill_density": "25%",
            "brim_type": "no_brim",
            "enable_arc_fitting": "0",
        }
        # Only OrcaSlicer exposes enable_pressure_advance in filament JSON; Bambu Studio rejects it.
        if chosen_engine == "orca":
            cal_overrides["enable_pressure_advance"] = "0"
        # Exercise PA corners briskly on rigid filaments with >= 0.4 mm nozzles; preserve speed on TPU / 0.2 mm / flow-only.
        if mode in ("pressure_advance", "both") and fil_family != "TPU" and resolved_nozzle >= 0.4:
            cal_overrides["outer_wall_speed"] = "180"

        s_res = slicer.slice_model(
            settings,
            model_path=str(plate_3mf),
            filament=filament,
            process=chosen_process,
            machine=chosen_machine,
            plate_type=plate_type,
            overrides=cal_overrides,
            arrange=False,
            engine=chosen_engine,
            advisory_mode="off",
        )
        sliced_path = Path(s_res.sliced_file).resolve()
        with zipfile.ZipFile(sliced_path) as z:
            raw_gcode = z.read("Metadata/plate_1.gcode").decode("utf-8", "ignore")
        patched_gcode, post_stats = apply_calibration_gcode(raw_gcode, layout)
        generation_mode = "sliced"
        print_time = s_res.print_time
        filament_grams = s_res.filament_grams
        fil_type = s_res.filament_type or fil_type
        notes.extend(s_res.notes)
        notes.append(
            f"Post-processed calibration G-code: {post_stats['total_flow_extrusions_scaled']} flow moves scaled, "
            f"{post_stats['total_pa_m900_injections']} M900 K injections."
        )
    else:
        nozzle_t = int(_read_preset_float(f_cfg, "nozzle_temperature", 220) or 220)
        bed_key = slicer.BED_TEMP_KEYS.get(plate_type, "textured_plate_temp")
        bed_t = int(_read_preset_float(f_cfg, bed_key, 55) or 55)
        est_s = 420 if mode != "both" else 720
        raw_gcode = _generate_direct_calibration_gcode(
            layout,
            nozzle_temp=nozzle_t,
            bed_temp=bed_t,
            layer_height=resolved_layer_h,
            filament_type=fil_type,
            filament_name=filament,
            plate_type=plate_type,
            estimated_seconds=est_s,
        )
        patched_gcode, post_stats = apply_calibration_gcode(raw_gcode, layout)
        sliced_path = (cal_dir / f"{cal_id}.gcode.3mf").resolve()
        algorithms.package_gcode_to_3mf(
            patched_gcode,
            sliced_path,
            filament_type=fil_type,
            filament_name=filament,
            nozzle_temp=nozzle_t,
            bed_temp=bed_t,
            plate_type=plate_type,
            estimated_seconds=est_s,
            nozzle_diameter=resolved_nozzle,
        )
        summary = slicer.read_sliced_summary(str(sliced_path))
        generation_mode = "direct_gcode"
        print_time = summary.get("print_time") or f"{est_s // 60}m 0s"
        filament_grams = float(summary.get("filament_grams") or 0.0)
        notes.append(
            "Direct G-code mode omits full Bambu P1S machine start/end routines (nozzle wipe, ABL, AMS load). "
            "Use OrcaSlicer/Bambu Studio slicing (direct_gcode=False) before printing on a physical P1S."
        )

    manifest = {
        **layout,
        "calibration_id": cal_id,
        "generation_mode": generation_mode,
        "created_at": _utc_iso(),
        "filament": filament,
        "filament_type": fil_type,
        "machine": chosen_machine,
        "process": chosen_process,
        "plate_type": plate_type,
        "spool_id": spool_id,
        "layer_height_mm": round(resolved_layer_h, 3),
        "sliced_file": str(sliced_path),
    }
    _embed_calibration_in_3mf(sliced_path, patched_gcode, manifest)

    manifest_path = sliced_path.with_name(_strip_gcode_3mf_suffix(sliced_path.name) + ".calibration.json")
    _atomic_write_text(manifest_path, json.dumps(manifest, indent=2, sort_keys=True) + "\n")

    return CalibrationJobResult(
        calibration_id=cal_id,
        mode=mode,
        pass_type=layout["pass_type"],
        generation_mode=generation_mode,
        sliced_file=str(sliced_path),
        manifest_path=str(manifest_path),
        model_3mf_path=str(plate_3mf),
        filament=filament,
        filament_type=fil_type,
        machine=chosen_machine,
        process=chosen_process,
        plate_type=plate_type,
        nozzle_diameter_mm=layout["nozzle_diameter_mm"],
        layer_height_mm=round(resolved_layer_h, 3),
        baseline_flow_ratio=layout["baseline_flow_ratio"],
        baseline_pressure_advance=layout["baseline_pressure_advance"],
        flow_chips=layout["flow_chips"],
        pa_chevrons=layout["pa_chevrons"],
        fiducials=layout["fiducials"],
        plate_bounds_mm=layout["plate_bounds_mm"],
        print_time=print_time,
        filament_grams=round(filament_grams, 2),
        notes=notes,
    )


# ---------------------------------------------------------------------------
# Closed-loop preset + spool provenance apply (with safety & confirmation gate)
# ---------------------------------------------------------------------------


def _append_calibration_ledger(settings: Settings, record: dict[str, Any]) -> str:
    dd = settings.data_dir if settings.data_dir is not None else settings.workspace_root
    ledger_path = (dd / "ledger" / "calibrations.jsonl").resolve()
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with ledger_path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")
    return str(ledger_path)


def apply_calibration_result(
    settings: Settings,
    *,
    filament_preset: str,
    flow_ratio: float | None = None,
    flow_delta: float | None = None,
    pressure_advance: float | None = None,
    enable_pressure_advance: bool = True,
    new_preset_name: str | None = None,
    nozzle_diameter: str | float = "0.4",
    spool_id: str | None = None,
    sensor: str = "vision_camera",
    confidence: float | None = None,
    calibration_id: str | None = None,
    contact_sheet_path: str | None = None,
    notes: str = "",
    dry_run: bool = False,
    user_confirmed: bool = False,
) -> dict[str, Any]:
    """Preview (dry_run=True) or apply (user_confirmed=True) calibrated flow_ratio & pressure_advance."""
    if flow_ratio is None and flow_delta is None and pressure_advance is None:
        raise ValueError("Provide at least one of flow_ratio, flow_delta, or pressure_advance.")
    if flow_ratio is not None and flow_delta is not None:
        raise ValueError("Provide either flow_ratio or flow_delta, not both.")
    if not dry_run and not user_confirmed:
        raise PermissionError(
            "Refusing to mutate filament preset without confirmation. Preview with dry_run=True or show the user "
            "the contact sheet & diff first, then call apply_calibration_result(..., user_confirmed=True)."
        )

    nozzle_mm = _validate_nozzle_mm(nozzle_diameter)
    nozzle_key = _format_nozzle_key(nozzle_mm)
    clean_new_name = (new_preset_name or "").strip() or None

    # Inspect target preset (user or system)
    resolved_preset = presets.resolve(settings, "filament", filament_preset, flatten_for_cli=False)
    is_user_preset = True
    try:
        presets.find_preset(settings, "filament", filament_preset, source="user")
    except FileNotFoundError:
        is_user_preset = False

    if not is_user_preset and (not clean_new_name or clean_new_name == filament_preset):
        raise ValueError(
            f"Filament preset {filament_preset!r} is a read-only system preset. "
            f"Pass a distinct new_preset_name (e.g. '{filament_preset} - Calibrated') to clone it into your user presets."
        )

    target_preset_name = clean_new_name or filament_preset
    action = "clone_preset" if (clean_new_name and clean_new_name != filament_preset) else "update_preset"

    # Pre-validate clone destination does not already exist (before dry_run or writes)
    if action == "clone_preset":
        try:
            existing = presets.find_preset(settings, "filament", target_preset_name, source="user")
            raise FileExistsError(
                f"Target preset {target_preset_name!r} already exists at {existing}. "
                "Update it directly or choose a different new_preset_name."
            )
        except FileNotFoundError:
            pass

    # Pre-validate spool_id before dry_run return or mutating any preset (prevents partial writes)
    if spool_id:
        inventory.get_spool(settings, spool_id)

    old_flow = _read_preset_float(resolved_preset, "filament_flow_ratio", 0.98) or 0.98
    old_pa_enabled = str(_first_scalar(resolved_preset.get("enable_pressure_advance")) or "0") == "1"
    old_pa = _read_preset_float(resolved_preset, "pressure_advance", None)

    warnings: list[str] = []
    updates: dict[str, Any] = {}
    final_flow: float | None = None
    final_pa: float | None = None

    if flow_delta is not None:
        d = float(flow_delta)
        if not math.isfinite(d) or not (-0.25 <= d <= 0.25):
            raise ValueError(f"flow_delta {d!r} out of safe range [-0.25, +0.25].")
        final_flow = round(old_flow * (1.0 + d), 4)
    elif flow_ratio is not None:
        final_flow = round(float(flow_ratio), 4)

    if final_flow is not None:
        if not math.isfinite(final_flow) or not (FLOW_RATIO_MIN <= final_flow <= FLOW_RATIO_MAX):
            raise ValueError(
                f"flow_ratio {final_flow!r} is outside physical safety bounds [{FLOW_RATIO_MIN}, {FLOW_RATIO_MAX}]."
            )
        rel_change = (final_flow - old_flow) / max(old_flow, 1e-6)
        if abs(rel_change) > FLOW_DELTA_WARN_ABS:
            warnings.append(
                f"Large flow_ratio jump ({old_flow:.4f} -> {final_flow:.4f}, {rel_change * 100:+.1f}%). "
                "Verify filament diameter and nozzle partial clogs."
            )
        updates["filament_flow_ratio"] = [f"{final_flow:.4f}"]

    if pressure_advance is not None:
        final_pa = round(float(pressure_advance), 4)
        if not math.isfinite(final_pa) or not (PA_K_MIN <= final_pa <= PA_K_MAX):
            raise ValueError(
                f"pressure_advance {final_pa!r} is outside physical safety bounds [{PA_K_MIN}, {PA_K_MAX}]."
            )
        if final_pa > PA_K_DIRECT_DRIVE_WARN:
            warnings.append(
                f"pressure_advance K={final_pa:.4f} is unusually high for a direct-drive P1S extruder "
                "(typical PLA/PETG is 0.015-0.060)."
            )
        updates["pressure_advance"] = [f"{final_pa:.4f}"]
        updates["enable_pressure_advance"] = ["1" if enable_pressure_advance else "0"]

    if confidence is not None:
        conf_val = float(confidence)
        if not math.isfinite(conf_val) or not (0.0 <= conf_val <= 1.0):
            raise ValueError("confidence must be between 0.0 and 1.0.")
    else:
        conf_val = None

    diff = {
        "filament_flow_ratio": {"before": old_flow, "after": final_flow} if final_flow is not None else None,
        "pressure_advance": {"before": old_pa, "after": final_pa} if final_pa is not None else None,
        "enable_pressure_advance": {
            "before": "1" if old_pa_enabled else "0",
            "after": "1" if enable_pressure_advance else "0",
        }
        if final_pa is not None
        else None,
    }
    diff = {k: v for k, v in diff.items() if v is not None}

    if dry_run:
        return {
            "applied": False,
            "dry_run": True,
            "action": action,
            "source_preset": filament_preset,
            "target_preset": target_preset_name,
            "updates": updates,
            "diff": diff,
            "nozzle_diameter": nozzle_key,
            "spool_id": spool_id,
            "warnings": warnings,
        }

    if action == "clone_preset":
        preset_res = presets.clone_preset(
            settings,
            "filament",
            filament_preset,
            target_preset_name,
            updates=updates,
            overwrite=False,
        )
    else:
        preset_res = presets.update_preset(
            settings,
            "filament",
            target_preset_name,
            updates=updates,
        )

    now_iso = _utc_iso()
    spool_res: dict[str, Any] | None = None
    if spool_id:
        nozzle_entry: dict[str, Any] = {
            "calibrated_at": now_iso,
            "sensor": sensor,
        }
        if final_flow is not None:
            nozzle_entry["flow_ratio"] = final_flow
        if final_pa is not None:
            nozzle_entry["pressure_advance"] = final_pa
        if conf_val is not None:
            nozzle_entry["confidence"] = round(conf_val, 3)
        spool_res = inventory.update_spool(
            settings,
            spool_id,
            filament_preset=target_preset_name if action == "clone_preset" else None,
            calibration={"by_nozzle": {nozzle_key: nozzle_entry}},
        )

    ledger_record = {
        "ts": now_iso,
        "calibration_id": calibration_id,
        "action": action,
        "source_preset": filament_preset,
        "target_preset": target_preset_name,
        "nozzle_diameter": nozzle_key,
        "flow_ratio_before": old_flow,
        "flow_ratio_after": final_flow,
        "pressure_advance_before": old_pa,
        "pressure_advance_after": final_pa,
        "sensor": sensor,
        "confidence": conf_val,
        "spool_id": spool_id,
        "contact_sheet_path": contact_sheet_path,
        "notes": notes,
    }
    ledger_path = _append_calibration_ledger(settings, ledger_record)

    return {
        "applied": True,
        "dry_run": False,
        "action": action,
        "source_preset": filament_preset,
        "target_preset": target_preset_name,
        "preset_result": preset_res,
        "diff": diff,
        "nozzle_diameter": nozzle_key,
        "spool_updated": spool_res is not None,
        "spool_id": spool_id,
        "ledger_path": ledger_path,
        "warnings": warnings,
    }
