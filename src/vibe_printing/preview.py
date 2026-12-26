"""Lightweight STL / 3MF / G-code preview parser for the vibe-printing MCP App UI."""

from __future__ import annotations

import base64
import json
import re
import zipfile
from functools import lru_cache
from pathlib import Path
from typing import Any

from . import algorithms, bambu_connect, mesh, presets, slicer
from .config import Settings
from .manifest import (
    discover_intent_for_model,
    is_manufacturing_intent,
    resolve_manufacturing_intent,
    resolve_print_json,
)

_MODEL_SUFFIXES = {".stl", ".3mf", ".gcode.3mf"}


def _rel_display(path: Path, root: Path) -> str:
    try:
        return str(path.resolve().relative_to(root.resolve())).replace("\\", "/")
    except ValueError:
        return str(path.resolve()).replace("\\", "/")


def _resolve_path(settings: Settings, raw: str) -> Path:
    p = Path(raw)
    return p.resolve() if p.is_absolute() else (settings.workspace_root / p).resolve()


def _fast_system_presets(settings: Settings, kind: str) -> list[str]:
    return list(
        _cached_bbl_system_presets(
            str(settings.orca_profiles_dir) if settings.orca_profiles_dir else "",
            str(settings.bambu_system_dir) if settings.bambu_system_dir else "",
            str(settings.bambu_resources_dir) if settings.bambu_resources_dir else "",
            kind,
        )
    )


@lru_cache(maxsize=16)
def _cached_bbl_system_presets(
    orca_dir: str,
    bambu_sys: str,
    bambu_res: str,
    kind: str,
) -> tuple[str, ...]:
    """Scan only BBL system preset directories so UI launch stays sub-second."""
    dirs: list[Path] = []
    if orca_dir:
        p = Path(orca_dir) / "BBL" / kind
        if p.is_dir():
            dirs.append(p)
        if kind == "filament" and (p / "base").is_dir():
            dirs.append(p / "base")
    for raw in (bambu_sys, bambu_res):
        if raw:
            p = Path(raw) / kind
            if p.is_dir():
                dirs.append(p)
    names: set[str] = set()
    for d in dirs:
        for fp in d.glob("*.json"):
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
                if data.get("instantiation") == "false":
                    continue
                n = data.get("name") or fp.stem
            except (json.JSONDecodeError, UnicodeDecodeError):
                n = fp.stem
            names.add(n)
    return tuple(sorted(names))


def workspace_overview(settings: Settings) -> dict[str, Any]:
    """Collect available models, recent sliced .gcode.3mf outputs, presets, and desktop tools."""
    models: list[dict[str, Any]] = []
    for folder_name in ("models", "examples"):
        folder = settings.workspace_root / folder_name
        if not folder.is_dir():
            continue
        for p in sorted(folder.rglob("*")):
            if not p.is_file():
                continue
            name_low = p.name.lower()
            if name_low.endswith((".stl", ".3mf", ".print.json")):
                models.append({
                    "name": p.name,
                    "path": _rel_display(p, settings.workspace_root),
                    "kind": "manifest" if name_low.endswith(".print.json") else (
                        "gcode_3mf" if name_low.endswith(".gcode.3mf") else p.suffix.lower().lstrip(".")
                    ),
                    "bytes": p.stat().st_size,
                })

    sliced_jobs: list[dict[str, Any]] = []
    if settings.output_dir.is_dir():
        found = sorted(
            settings.output_dir.rglob("*.gcode.3mf"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:20]
        for p in found:
            info: dict[str, Any] = {
                "name": p.name,
                "path": _rel_display(p, settings.workspace_root),
                "bytes": p.stat().st_size,
            }
            try:
                info.update(slicer.read_sliced_summary(str(p)))
            except Exception:  # noqa: BLE001
                pass
            sliced_jobs.append(info)

    user_filaments = presets.list_presets(settings, "filament", source="user")
    sys_filaments = _fast_system_presets(settings, "filament")
    bbl_filaments = [
        n for n in sys_filaments if "@BBL P1S" in n or "@BBL X1C" in n or n.startswith("Generic ")
    ][:40]
    filaments = user_filaments + [n for n in bbl_filaments if n not in user_filaments]

    user_processes = presets.list_presets(settings, "process", source="user")
    sys_processes = [
        n for n in _fast_system_presets(settings, "process") if "@BBL X1C" in n or "@BBL P1S" in n
    ][:30]
    processes = user_processes + [n for n in sys_processes if n not in user_processes]

    user_machines = presets.list_presets(settings, "machine", source="user")
    sys_machines = [n for n in _fast_system_presets(settings, "machine") if "Bambu Lab" in n][:20]
    machines = user_machines + [n for n in sys_machines if n not in user_machines]

    return {
        "workspace_root": str(settings.workspace_root).replace("\\", "/"),
        "models": models,
        "sliced_jobs": sliced_jobs,
        "presets": {
            "machines": machines,
            "processes": processes,
            "filaments": filaments,
            "defaults": {
                "machine": settings.default_machine if settings.default_machine in machines else (machines[0] if machines else ""),
                "process": settings.default_process if settings.default_process in processes else (processes[0] if processes else ""),
                "filament": user_filaments[0] if user_filaments else (filaments[0] if filaments else ""),
                "plate_type": "Textured PEI Plate",
            },
        },
        "plate_types": list(slicer.PLATE_TYPES),
        "algorithms": algorithms.list_algorithms(),
        "capabilities": {
            "orca_available": bool(settings.orca_exe),
            "bambu_available": bool(settings.bambu_exe),
            "bambu_connect_available": bambu_connect.is_installed(),
            "lan_configured": not settings.missing_printer_settings(),
        },
    }


def _bodies_to_preview_meshes(bodies: list[mesh.MeshBody], max_tris: int = 8000) -> list[dict[str, Any]]:
    if not bodies:
        return []
    total_tris = sum(b.original_triangles for b in bodies) or 1
    out: list[dict[str, Any]] = []
    for body in bodies:
        share = max_tris if len(bodies) == 1 else max(100, int(max_tris * (body.original_triangles / total_tris)))
        out.append({
            "name": body.name,
            "color": body.color,
            "original_triangles": body.original_triangles,
            "bbox_mm": body.bbox_mm,
            "tris": mesh.subsample_flat_tris(body.flat_coords, share),
        })
    return out


def _load_stl_meshes(path: Path, max_tris: int = 8000) -> list[dict[str, Any]]:
    return _bodies_to_preview_meshes(mesh.load_stl_bodies(path), max_tris=max_tris)


def _load_3mf_meshes(path: Path, max_tris: int = 8000) -> list[dict[str, Any]]:
    return _bodies_to_preview_meshes(mesh.load_3mf_bodies(path), max_tris=max_tris)


def _index_gcode_layers(gcode: str) -> list[dict[str, Any]]:
    layers: list[dict[str, Any]] = []
    cur_z = 0.0
    lines = gcode.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("; CHANGE_LAYER"):
            if layers:
                layers[-1]["end_line"] = i
            layers.append({"index": len(layers) + 1, "z_mm": cur_z, "start_line": i, "end_line": len(lines)})
        elif line.startswith("; Z_HEIGHT:") and layers:
            try:
                cur_z = float(line.split(":", 1)[1].strip())
                layers[-1]["z_mm"] = round(cur_z, 4)
            except ValueError:
                pass
    if not layers and gcode.strip():
        layers.append({"index": 1, "z_mm": 0.2, "start_line": 0, "end_line": len(lines)})
    return layers


def _extract_applied_settings(gcode: str) -> dict[str, str]:
    keys = (
        "layer_height",
        "initial_layer_print_height",
        "initial_layer_speed",
        "initial_layer_infill_speed",
        "bottom_surface_pattern",
        "wall_loops",
        "wall_generator",
        "wall_sequence",
        "outer_wall_line_width",
        "top_shell_thickness",
        "bottom_shell_thickness",
        "sparse_infill_density",
        "sparse_infill_pattern",
        "fuzzy_skin",
        "fuzzy_skin_thickness",
        "fuzzy_skin_point_distance",
        "spiral_mode",
        "ironing_type",
        "small_area_infill_flow_compensation",
        "seam_position",
        "seam_slope_type",
        "zaa_enabled",
        "xy_hole_compensation",
        "xy_contour_compensation",
        "elefant_foot_compensation",
        "filament_max_volumetric_speed",
        "reduce_crossing_wall",
        "print_sequence",
        "enable_support",
        "brim_type",
    )
    out: dict[str, str] = {}
    for k in keys:
        val = slicer._gcode_value(gcode, k)
        if val != "":
            out[k] = val
    return out


def _load_intent_summary(settings: Settings, target: Path) -> dict[str, Any] | None:
    raw, src_path, origin = discover_intent_for_model(target)
    if raw is None or src_path is None:
        return None
    out: dict[str, Any] = {
        "origin": origin,
        "source_path": _rel_display(src_path, settings.workspace_root),
        "kind": "manufacturing_intent" if is_manufacturing_intent(raw) else "print_json",
        "raw": raw,
    }
    try:
        resolved = (
            resolve_manufacturing_intent(raw, src_path, target)
            if is_manufacturing_intent(raw)
            else resolve_print_json(raw, src_path, model_override=target)
        )
        out["resolved_notes"] = resolved.notes
        out["resolved_overrides"] = resolved.overrides
        out["machine"] = resolved.machine
        out["process"] = resolved.process
        out["filament"] = resolved.filament
        out["plate_type"] = resolved.plate_type
        out["arrange"] = resolved.arrange
        out["excluded_materials"] = resolved.excluded_materials
        out["recommended_materials"] = resolved.recommended_materials
        out["native_algorithms"] = [a.get("name") for a in resolved.native_algorithms]
        out["post_processors"] = [p.get("name") for p in resolved.post_processors]
    except Exception as exc:  # noqa: BLE001
        out["resolve_error"] = str(exc)
    return out


def inspect_preview(
    settings: Settings,
    *,
    model_path: str | None = None,
    sliced_file: str | None = None,
    max_tris: int = 8000,
) -> dict[str, Any]:
    """Return 3D mesh triangles, intent metadata, and sliced layer index for UI rendering."""
    target_sliced = _resolve_path(settings, sliced_file) if sliced_file else None
    target_model = _resolve_path(settings, model_path) if model_path else None

    if target_sliced and not target_sliced.is_file():
        raise FileNotFoundError(f"Sliced file not found: {sliced_file}")
    if target_model and not target_model.is_file():
        raise FileNotFoundError(f"Model file not found: {model_path}")

    geometry_file = target_model or target_sliced
    if geometry_file is None:
        raise ValueError("Provide model_path or sliced_file")

    meshes: list[dict[str, Any]] = []
    if geometry_file.name.lower().endswith(".print.json"):
        raw_pj = json.loads(geometry_file.read_text(encoding="utf-8"))
        resolved = resolve_print_json(raw_pj, geometry_file)
        geometry_file = resolved.model_path
        target_model = resolved.model_path

    suf = geometry_file.suffix.lower()
    if suf == ".stl":
        meshes = _load_stl_meshes(geometry_file, max_tris=max_tris)
    elif suf == ".3mf":
        meshes = _load_3mf_meshes(geometry_file, max_tris=max_tris)

    overall_bbox = None
    if meshes:
        overall_bbox = {
            "x_min": min(m["bbox_mm"]["x_min"] for m in meshes),
            "x_max": max(m["bbox_mm"]["x_max"] for m in meshes),
            "y_min": min(m["bbox_mm"]["y_min"] for m in meshes),
            "y_max": max(m["bbox_mm"]["y_max"] for m in meshes),
            "z_min": min(m["bbox_mm"]["z_min"] for m in meshes),
            "z_max": max(m["bbox_mm"]["z_max"] for m in meshes),
        }

    intent_info = _load_intent_summary(settings, target_model or geometry_file)

    sliced_info: dict[str, Any] | None = None
    if target_sliced and target_sliced.is_file():
        with zipfile.ZipFile(target_sliced) as zf:
            gcode = zf.read("Metadata/plate_1.gcode").decode("utf-8", "ignore")
            names = set(zf.namelist())
            thumb_b64 = None
            for cand in ("Metadata/plate_1_small.png", "Metadata/plate_1.png"):
                if cand in names:
                    thumb_b64 = "data:image/png;base64," + base64.b64encode(zf.read(cand)).decode("ascii")
                    break
        layer_idx = _index_gcode_layers(gcode)
        summary = slicer.read_sliced_summary(str(target_sliced))
        est_grams = 0.0
        with zipfile.ZipFile(target_sliced) as zf2:
            used = slicer._used_filaments(zf2)
            est_grams = round(sum(u["used_g"] for u in used), 2)
        if not est_grams:
            gm = re.search(r"; total filament weight \[g\] : ([\d.]+)", gcode)
            if gm:
                est_grams = round(float(gm.group(1)), 2)

        sliced_info = {
            "sliced_file": _rel_display(target_sliced, settings.workspace_root),
            "abs_path": str(target_sliced),
            "summary": summary,
            "filament_grams": est_grams,
            "layer_count": len(layer_idx),
            "z_heights": [l["z_mm"] for l in layer_idx],
            "applied_settings": _extract_applied_settings(gcode),
            "footprint_mm": slicer._print_footprint(gcode),
            "thumbnail": thumb_b64,
        }

    return {
        "model_path": _rel_display(target_model, settings.workspace_root) if target_model else None,
        "geometry_file": _rel_display(geometry_file, settings.workspace_root),
        "meshes": meshes,
        "bbox_mm": overall_bbox,
        "intent": intent_info,
        "sliced": sliced_info,
    }


def _parse_move_coords(
    line: str,
    cur_x: float,
    cur_y: float,
    cur_z: float,
) -> tuple[float, float, float, bool]:
    nx, ny, nz = cur_x, cur_y, cur_z
    extruding = False
    for tok in line.split():
        if not tok:
            continue
        code = tok[0]
        if code == ";":
            break
        if code == "X":
            try:
                nx = float(tok[1:])
            except ValueError:
                pass
        elif code == "Y":
            try:
                ny = float(tok[1:])
            except ValueError:
                pass
        elif code == "Z":
            try:
                nz = float(tok[1:])
            except ValueError:
                pass
        elif code == "E":
            try:
                if float(tok[1:]) > 0.0:
                    extruding = True
            except ValueError:
                pass
    return nx, ny, nz, extruding


def get_gcode_layer(
    settings: Settings,
    sliced_file: str,
    layer: int,
    *,
    max_segments: int = 12000,
) -> dict[str, Any]:
    """Extract 3D toolpath segments for one layer, preserving Bricklayers/non-planar Z modulation."""
    path = _resolve_path(settings, sliced_file)
    if not path.is_file():
        raise FileNotFoundError(f"Sliced file not found: {sliced_file}")
    with zipfile.ZipFile(path) as zf:
        gcode = zf.read("Metadata/plate_1.gcode").decode("utf-8", "ignore")

    lines = gcode.splitlines()
    layer_idx = _index_gcode_layers(gcode)
    if not layer_idx:
        return {"layer": 0, "total_layers": 0, "z_mm": 0.0, "features": {}}

    clamped = max(1, min(int(layer), len(layer_idx)))
    entry = layer_idx[clamped - 1]
    start_line = entry["start_line"]
    end_line = entry["end_line"]

    # Find initial XYZ state just before this layer
    cur_x = 0.0
    cur_y = 0.0
    feature = "Perimeter"
    absolute_e = False
    prev_e = 0.0
    for line in lines[max(0, start_line - 80) : start_line]:
        s = line.strip()
        if s == "M82":
            absolute_e = True
        elif s == "M83":
            absolute_e = False
        elif s.startswith("; FEATURE:"):
            feature = s.split(":", 1)[1].strip() or feature
        elif s.startswith(("G0 ", "G1 ")):
            cur_x, cur_y, _, _ = _parse_move_coords(s, cur_x, cur_y, entry["z_mm"])
    cur_z = entry["z_mm"]

    features: dict[str, list[float]] = {}
    seg_count = 0
    truncated = False

    for line in lines[start_line:end_line]:
        s = line.strip()
        if not s:
            continue
        if s.startswith("; FEATURE:"):
            feature = s.split(":", 1)[1].strip() or "Other"
            continue
        if s.startswith("; Z_HEIGHT:"):
            try:
                cur_z = float(s.split(":", 1)[1].strip())
            except ValueError:
                pass
            continue
        if s == "M82":
            absolute_e = True
            continue
        if s == "M83":
            absolute_e = False
            continue
        if s.startswith("G92 "):
            for tok in s.split():
                if tok.startswith("E"):
                    try:
                        prev_e = float(tok[1:])
                    except ValueError:
                        pass
            continue
        if not s.startswith(("G0 ", "G1 ")):
            continue

        nx, ny, nz, extruding = _parse_move_coords(s, cur_x, cur_y, cur_z)
        if absolute_e:
            e_match = re.search(r"(?:^|\s)E([-+0-9eE.]+)", s)
            if e_match:
                try:
                    new_e = float(e_match.group(1))
                    extruding = new_e > prev_e
                    prev_e = new_e
                except ValueError:
                    pass
        if (nx != cur_x or ny != cur_y or nz != cur_z) and seg_count < max_segments:
            bucket = feature if extruding else "Travel"
            arr = features.setdefault(bucket, [])
            arr.extend((
                round(cur_x, 3),
                round(cur_y, 3),
                round(cur_z, 3),
                round(nx, 3),
                round(ny, 3),
                round(nz, 3),
            ))
            seg_count += 1
        elif seg_count >= max_segments:
            truncated = True
        cur_x, cur_y, cur_z = nx, ny, nz

    return {
        "layer": clamped,
        "total_layers": len(layer_idx),
        "z_mm": entry["z_mm"],
        "segment_count": seg_count,
        "truncated": truncated,
        "features": features,
    }
