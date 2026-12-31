"""Load and resolve vibe-cading ManufacturingIntent v1.0 and *.print.json manifests."""

from __future__ import annotations

import json
import math
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

THREEMF_INTENT_PATH = "Metadata/manufacturing_intent.json"
THREEMF_SOURCE_STEP_PATH = "Metadata/source.step"
_STEP_BEGIN = "/* MANUFACTURING_INTENT_V1_BEGIN"
_STEP_END = "MANUFACTURING_INTENT_V1_END */"

_INFILL_MAP = {
    "3dhoneycomb": "3dhoneycomb",
    "adaptive_cubic": "adaptivecubic",
    "aligned_rectilinear": "alignedrectilinear",
    "concentric": "concentric",
    "crosshatch": "crosshatch",
    "cubic": "cubic",
    "grid": "grid",
    "gyroid": "gyroid",
    "honeycomb": "honeycomb",
    "lightning": "lightning",
    "rectilinear": "rectilinear",
    "support_cubic": "supportcubic",
    "triangles": "triangles",
}

_PRINT_SEQUENCE_MAP = {
    "by_layer": "by layer",
    "by_object": "by object",
}

_WALL_ORDER_MAP = {
    "inner_outer": "inner wall/outer wall",
    "outer_inner": "outer wall/inner wall",
    "inner_outer_inner": "inner-outer-inner wall",
}

_ADHESION_MAP = {
    "none": {"brim_type": "no_brim"},
    "skirt": {"brim_type": "no_brim", "skirt_loops": 1},
    "brim_outer": {"brim_type": "outer_only"},
    "brim_full": {"brim_type": "outer_and_inner"},
    "mouse_ears": {"brim_type": "brim_ears"},
    "raft": {"brim_type": "no_brim", "raft_layers": 2},
}


@dataclass
class ResolvedManifest:
    """Flattened slicing parameters extracted from a ManufacturingIntent or *.print.json."""

    manifest_path: Path
    model_path: Path
    kind: str = "print_json"  # "manufacturing_intent" | "print_json"
    machine: str | None = None
    process: str | None = None
    filament: str | None = None
    plate_type: str | None = None
    arrange: bool | None = None
    copies: int | None = None
    overrides: dict[str, Any] = field(default_factory=dict)
    native_algorithms: list[dict[str, Any]] = field(default_factory=list)
    post_processors: list[dict[str, Any]] = field(default_factory=list)
    excluded_materials: list[dict[str, str]] = field(default_factory=list)
    recommended_materials: list[dict[str, str]] = field(default_factory=list)
    tolerance_profile_name: str | None = None
    tolerances_baked_in: bool = False
    elephant_foot_relief_modeled: bool | None = None
    design_layer_height_mm: float | None = None
    layer_height_hints: dict[str, float] = field(default_factory=dict)
    reinforced_regions: list[dict[str, Any]] = field(default_factory=list)
    features: list[dict[str, Any]] = field(default_factory=list)
    raw_intent_bytes: bytes | None = None
    notes: list[str] = field(default_factory=list)


def extract_intent_from_step_text(step_text: str) -> dict[str, Any] | None:
    """Scan an ISO 10303-21 STEP header before top-level DATA; for MANUFACTURING_INTENT_V1."""
    header, _, _ = step_text.partition("\nDATA;")
    if not header:
        header, _, _ = step_text.partition("\r\nDATA;")
    b_idx = header.find(_STEP_BEGIN)
    if b_idx == -1:
        return None
    e_idx = header.find(_STEP_END, b_idx + len(_STEP_BEGIN))
    if e_idx == -1:
        return None
    payload = header[b_idx + len(_STEP_BEGIN) : e_idx].strip()
    return json.loads(payload)


def extract_intent_from_3mf(model_path: Path) -> dict[str, Any] | None:
    with zipfile.ZipFile(model_path, "r") as zf:
        if THREEMF_INTENT_PATH not in zf.namelist():
            return None
        return json.loads(zf.read(THREEMF_INTENT_PATH).decode("utf-8"))


def find_companion_manifest(model_path: Path) -> Path | None:
    """Discover sidecar *.intent.json or *.print.json beside a model file."""
    candidates = [
        model_path.with_suffix(".intent.json"),
        model_path.with_name(f"{model_path.name}.print.json"),
        model_path.with_suffix(".print.json"),
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def discover_intent_for_model(
    model_path: Path,
    explicit_path: Path | None = None,
) -> tuple[dict[str, Any] | None, Path | None, str]:
    """Discover ManufacturingIntent or *.print.json using vibe-cading precedence.

    Precedence:
      1. Explicit manifest/intent path
      2. Sibling <stem>.intent.json / <stem>.print.json
      3. Embedded Metadata/manufacturing_intent.json inside .3mf
      4. Fenced MANUFACTURING_INTENT_V1 comment inside .step/.stp
    """
    if explicit_path is not None:
        if not explicit_path.is_file():
            raise FileNotFoundError(f"Manifest/intent file not found: {explicit_path}")
        return json.loads(explicit_path.read_text(encoding="utf-8")), explicit_path, "explicit"

    sidecar = find_companion_manifest(model_path)
    if sidecar is not None:
        return json.loads(sidecar.read_text(encoding="utf-8")), sidecar, "sidecar"

    suf = model_path.suffix.lower()
    if suf == ".3mf":
        embedded = extract_intent_from_3mf(model_path)
        if embedded is not None:
            return embedded, model_path, "embedded_3mf"
    elif suf in (".step", ".stp"):
        # Read only header slice for STEP files
        head = model_path.read_text(encoding="utf-8", errors="ignore")[:262144]
        embedded = extract_intent_from_step_text(head)
        if embedded is not None:
            return embedded, model_path, "embedded_step"

    return None, None, "none"


def is_manufacturing_intent(data: dict[str, Any]) -> bool:
    return "part" in data and "tolerances" in data


def resolve_manufacturing_intent(
    data: dict[str, Any],
    source_path: Path,
    model_path: Path,
) -> ResolvedManifest:
    """Translate a vibe-cading ManufacturingIntent v1.0 document into slicer overrides + checks."""
    if data.get("schema_version") != "1.0":
        raise ValueError(f"Unsupported ManufacturingIntent schema_version: {data.get('schema_version')!r}")

    overrides: dict[str, Any] = {}
    notes: list[str] = []
    native_algorithms: list[dict[str, Any]] = []
    post_processors: list[dict[str, Any]] = []

    part = data.get("part") or {}
    tol = data.get("tolerances") or {}
    baked_in = bool(tol.get("baked_in", True))
    policy = tol.get("xy_compensation_policy", "preserve_zero" if baked_in else "slicer_managed")
    profile_name = tol.get("profile_name")

    if baked_in and policy in ("preserve_zero", "delta_only"):
        overrides["xy_hole_compensation"] = 0
        overrides["xy_contour_compensation"] = 0
        notes.append(
            f"ManufacturingIntent tolerances ({profile_name or 'baked_in'}) policy={policy}: locked xy_hole_compensation=0, xy_contour_compensation=0."
        )
    ef_relief: bool | None = None
    raw_ef = tol.get("elephant_foot_relief_modeled")
    if isinstance(raw_ef, bool):
        ef_relief = raw_ef
    elif raw_ef is not None:
        notes.append(
            f"Warning: tolerances.elephant_foot_relief_modeled must be a boolean, got {raw_ef!r}; ignored."
        )
    if ef_relief is True:
        overrides["elefant_foot_compensation"] = 0
        notes.append("Elephant-foot relief modeled in CAD: set elefant_foot_compensation=0.")
    elif ef_relief is False:
        notes.append(
            "Elephant-foot relief not modeled in CAD (elephant_foot_relief_modeled=false): "
            "slicer elefant_foot_compensation applies (recommended 0.15-0.20 mm when unset/zero)."
        )

    design_assumptions = tol.get("design_assumptions") or {}
    design_lh: float | None = None
    if design_assumptions.get("layer_height_mm") is not None and not isinstance(design_assumptions.get("layer_height_mm"), bool):
        try:
            v = float(design_assumptions["layer_height_mm"])
            if math.isfinite(v) and v > 0.0:
                design_lh = v
        except (TypeError, ValueError):
            pass

    material = data.get("material") or {}
    excluded_materials = [
        {"family": str(e.get("family", "")), "strength": str(e.get("strength", "forbid")), "reason": str(e.get("reason", ""))}
        for e in (material.get("excluded") or [])
    ]
    recommended_materials = [
        {"family": str(r.get("family", "")), "strength": str(r.get("strength", "prefer")), "reason": str(r.get("reason", ""))}
        for r in (material.get("recommended") or [])
    ]
    gates = material.get("printer_gates") or {}
    if gates.get("nozzle_hardness") == "hardened":
        notes.append("Printer gate: part requires a hardened nozzle (standard brass P1S nozzle will wear).")
    if gates.get("enclosure_required"):
        notes.append("Printer gate: enclosed chamber recommended for this material.")
    if gates.get("drying_recommended"):
        notes.append("Material note: filament drying recommended before printing.")

    orientation = data.get("orientation") or {}
    adhesion = orientation.get("adhesion_hint")
    if adhesion in _ADHESION_MAP:
        overrides.update(_ADHESION_MAP[adhesion])

    structural = data.get("structural") or {}
    min_loops = structural.get("min_wall_loops")
    if min_loops is None and structural.get("min_wall_thickness_mm"):
        min_loops = max(1, math.ceil(float(structural["min_wall_thickness_mm"]) / 0.42))
    if min_loops is not None:
        overrides["wall_loops"] = int(min_loops)
    if structural.get("min_infill_pct") is not None:
        overrides["sparse_infill_density"] = f"{int(round(float(structural['min_infill_pct'])))}%"
    for pat in structural.get("preferred_infill_patterns") or []:
        if pat in _INFILL_MAP:
            overrides["sparse_infill_pattern"] = _INFILL_MAP[pat]
            break
    raw_regions = [dict(r) for r in (structural.get("reinforced_regions") or []) if isinstance(r, dict)]
    if raw_regions:
        non_body_labels = [
            str(r.get("label", "region"))
            for r in raw_regions
            if not isinstance(r.get("selector"), dict)
            or str((r.get("selector") or {}).get("type", "")).strip() != "body"
        ]
        if non_body_labels:
            notes.append(
                f"Intent declares non-body reinforced_regions ({', '.join(non_body_labels)}); "
                "geometric region modifiers are not supported in headless CLI and will slice globally."
            )

    hints = data.get("slicing_hints") or {}
    lh = hints.get("layer_height_mm") or {}
    layer_height_hints: dict[str, float] = {}
    for k in ("min", "target", "max"):
        if lh.get(k) is not None and not isinstance(lh.get(k), bool):
            try:
                v = float(lh[k])
                if math.isfinite(v) and v > 0.0:
                    layer_height_hints[k] = v
            except (TypeError, ValueError):
                pass
    if "target" in layer_height_hints:
        overrides["layer_height"] = layer_height_hints["target"]
    wg = hints.get("wall_generator")
    if wg in ("arachne", "classic"):
        overrides["wall_generator"] = wg
    wo = hints.get("wall_order")
    if wo in _WALL_ORDER_MAP:
        overrides["wall_sequence"] = _WALL_ORDER_MAP[wo]
    seam = hints.get("seam_policy")
    scarf = hints.get("scarf_seam")
    if seam in ("aligned", "nearest", "random"):
        overrides["seam_position"] = seam
    elif seam == "rear":
        overrides["seam_position"] = "back"
    elif seam == "avoid_mating_surfaces":
        overrides["seam_position"] = "back"
        if scarf != "forbid":
            native_algorithms.append({"name": "scarf_seam", "kind": "native"})
            notes.append("seam_policy=avoid_mating_surfaces: enabled scarf_seam + back seam fallback.")
        else:
            overrides["seam_slope_type"] = "none"
            notes.append("seam_policy=avoid_mating_surfaces with scarf_seam=forbid: kept sharp back seams.")
    if scarf == "prefer" and not any(a.get("name") == "scarf_seam" for a in native_algorithms):
        native_algorithms.append({"name": "scarf_seam", "kind": "native"})
        notes.append("scarf_seam=prefer: enabled scarf_seam.")
    elif scarf == "forbid":
        overrides["seam_slope_type"] = "none"

    if hints.get("max_volumetric_speed_mm3_s") is not None:
        overrides["filament_max_volumetric_speed"] = float(hints["max_volumetric_speed_mm3_s"])
    if hints.get("avoid_crossing_walls") is not None:
        overrides["reduce_crossing_wall"] = 1 if hints["avoid_crossing_walls"] else 0
    if hints.get("print_sequence") in _PRINT_SEQUENCE_MAP:
        overrides["print_sequence"] = _PRINT_SEQUENCE_MAP[hints["print_sequence"]]

    sup = hints.get("supports") or {}
    sup_policy = sup.get("policy")
    sup_type = sup.get("type", "auto")
    if sup_policy == "none":
        overrides["enable_support"] = 0
    elif sup_policy == "build_plate_only":
        overrides["enable_support"] = 1
        overrides["support_on_build_plate_only"] = 1
    elif sup_policy in ("everywhere", "soluble_interface"):
        overrides["enable_support"] = 1
        overrides["support_on_build_plate_only"] = 0
    elif sup_policy == "manual_enforcers_only":
        overrides["enable_support"] = 1
        notes.append("supports.policy=manual_enforcers_only: check manual support enforcers.")
    if sup_policy and sup_policy != "none":
        if sup_type == "tree":
            overrides["support_type"] = "tree(auto)"
        elif sup_type == "normal":
            overrides["support_type"] = "normal(auto)"

    cooling_note = hints.get("cooling_note")
    if isinstance(cooling_note, str) and cooling_note.strip():
        notes.append(f"Cooling note: {cooling_note.strip()}")

    raw_features = [dict(f) for f in (data.get("features") or []) if isinstance(f, dict)]

    for step in data.get("post_processing") or []:
        z_str = f" at Z={step['z_mm']} mm" if step.get("z_mm") is not None else ""
        notes.append(f"Post-process [{step.get('kind')}{z_str}]: {step.get('description')}")

    vibe_cading_ext = (data.get("extensions") or {}).get("x-vibe-cading") or {}
    observed_profiles = vibe_cading_ext.get("profiles_observed") or []
    if len(observed_profiles) > 1:
        names = ", ".join(str(p.get("name") or "?") for p in observed_profiles)
        notes.append(f"Composite CAD build observed multiple tolerance profiles: {names}.")

    ext_all = data.get("extensions") or {}
    ext = ext_all.get("x-vibe-printing") or ext_all.get("x-vibe-print") or {}
    for raw_item in ext.get("algorithms") or []:
        item = {"name": raw_item} if isinstance(raw_item, str) else dict(raw_item)
        kind = item.get("kind")
        if kind == "post_processor" or item.get("name") in {"bricklayers", "nonplanar_infill", "external_script"}:
            post_processors.append(item)
        else:
            native_algorithms.append(item)
    overrides.update(ext.get("overrides") or {})

    raw_copies = ext.get("copies")
    ext_copies: int | None = None
    if raw_copies is not None:
        if isinstance(raw_copies, bool) or not isinstance(raw_copies, int) or raw_copies < 1:
            raise ValueError(f"extensions.x-vibe-printing.copies must be a positive integer >= 1, got {raw_copies!r}.")
        ext_copies = raw_copies

    raw_bytes = json.dumps(data, indent=2, allow_nan=False).encode("utf-8") + b"\n"
    return ResolvedManifest(
        manifest_path=source_path,
        model_path=model_path,
        kind="manufacturing_intent",
        machine=ext.get("machine"),
        process=ext.get("process"),
        filament=ext.get("filament"),
        plate_type=ext.get("plate_type"),
        arrange=bool(ext["arrange"]) if "arrange" in ext and ext["arrange"] is not None else None,
        copies=ext_copies,
        overrides=overrides,
        native_algorithms=native_algorithms,
        post_processors=post_processors,
        excluded_materials=excluded_materials,
        recommended_materials=recommended_materials,
        tolerance_profile_name=profile_name,
        tolerances_baked_in=baked_in,
        elephant_foot_relief_modeled=ef_relief,
        design_layer_height_mm=design_lh,
        layer_height_hints=layer_height_hints,
        reinforced_regions=raw_regions,
        features=raw_features,
        raw_intent_bytes=raw_bytes,
        notes=notes,
    )


def resolve_print_json(data: dict[str, Any], manifest_path: Path, model_override: Path | None = None) -> ResolvedManifest:
    if data.get("schema_version") != "1.0":
        raise ValueError(f"Unsupported print manifest schema_version in {manifest_path}: {data.get('schema_version')!r}")
    model_block = data.get("model") or {}
    if model_override is not None:
        model_path = model_override
    elif model_block.get("path"):
        raw = Path(model_block["path"])
        model_path = raw if raw.is_absolute() else (manifest_path.parent / raw).resolve()
    else:
        raise ValueError(f"Manifest {manifest_path} has no model.path and no explicit model_path was given.")

    overrides: dict[str, Any] = {}
    notes: list[str] = []
    target = data.get("target") or {}
    material = data.get("material") or {}
    process = data.get("process") or {}
    layout = data.get("layout") or {}
    cad_tol = data.get("cad_tolerances") or {}

    if process.get("layer_height") is not None:
        overrides["layer_height"] = process["layer_height"]
    if material.get("max_volumetric_speed") is not None:
        overrides["filament_max_volumetric_speed"] = material["max_volumetric_speed"]
    if layout.get("print_sequence"):
        overrides["print_sequence"] = layout["print_sequence"]

    if cad_tol.get("avoid_slicer_xy_compensation", True) and cad_tol:
        overrides.setdefault("xy_hole_compensation", 0)
        overrides.setdefault("xy_contour_compensation", 0)
        prof = cad_tol.get("profile") or "custom"
        notes.append(
            f"CAD tolerances ({prof}) already applied; zeroed slicer xy_hole_compensation and xy_contour_compensation."
        )

    overrides.update(process.get("overrides") or {})

    native_algorithms: list[dict[str, Any]] = []
    post_processors: list[dict[str, Any]] = []
    for raw_item in data.get("algorithms") or []:
        item = {"name": raw_item} if isinstance(raw_item, str) else dict(raw_item)
        kind = item.get("kind")
        if kind == "post_processor" or item.get("name") in {"bricklayers", "nonplanar_infill", "external_script"}:
            post_processors.append(item)
        else:
            native_algorithms.append(item)

    layout_copies: int | None = None
    raw_layout_copies = layout.get("copies")
    if raw_layout_copies is not None:
        if isinstance(raw_layout_copies, bool) or not isinstance(raw_layout_copies, int) or raw_layout_copies < 1:
            raise ValueError(f"layout.copies must be a positive integer >= 1, got {raw_layout_copies!r}.")
        layout_copies = raw_layout_copies

    return ResolvedManifest(
        manifest_path=manifest_path,
        model_path=model_path,
        kind="print_json",
        machine=target.get("machine"),
        process=process.get("preset"),
        filament=material.get("filament"),
        plate_type=target.get("plate_type"),
        arrange=bool(layout["arrange"]) if "arrange" in layout and layout["arrange"] is not None else None,
        copies=layout_copies,
        overrides=overrides,
        native_algorithms=native_algorithms,
        post_processors=post_processors,
        tolerance_profile_name=cad_tol.get("profile"),
        tolerances_baked_in=bool(cad_tol),
        notes=notes,
    )


def resolve_manifest(manifest_path: Path, model_override: Path | None = None) -> ResolvedManifest:
    """Resolve either a vibe-cading ManufacturingIntent v1.0 or a *.print.json manifest."""
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if is_manufacturing_intent(data):
        if model_override is None:
            raise ValueError("ManufacturingIntent sidecars do not embed a file path; provide model_path too.")
        return resolve_manufacturing_intent(data, manifest_path, model_override)
    return resolve_print_json(data, manifest_path, model_override=model_override)


def check_filament_against_manifest(
    filament_resolved: dict[str, Any],
    resolved_manifest: ResolvedManifest,
    *,
    allow_excluded_material: bool = False,
) -> list[str]:
    """Check filament family against ManufacturingIntent exclusions, recommendations, and tolerance profile."""
    raw_ft = filament_resolved.get("filament_type", "")
    ft = str(raw_ft[0] if isinstance(raw_ft, list) and raw_ft else raw_ft).strip()
    ft_upper = ft.upper()
    notes: list[str] = []

    for exc in resolved_manifest.excluded_materials:
        fam = exc["family"].upper()
        if ft_upper == fam or (fam == "PLA+" and ft_upper == "PLA") or (fam == "PLA" and ft_upper.startswith("PLA")):
            msg = f"Material {ft!r} is marked {exc['strength']} by CAD intent: {exc['reason']}"
            if exc["strength"] == "forbid" and not allow_excluded_material:
                raise ValueError(msg)
            notes.append(msg)

    if resolved_manifest.recommended_materials:
        recs = [r["family"].upper() for r in resolved_manifest.recommended_materials]
        if ft_upper and ft_upper not in recs and not any(r.startswith(ft_upper) for r in recs):
            notes.append(
                f"Chosen filament {ft!r} differs from CAD intent recommendations ({[r['family'] for r in resolved_manifest.recommended_materials]})."
            )

    prof = (resolved_manifest.tolerance_profile_name or "").lower()
    if prof and ft_upper:
        if prof == "petg" and ft_upper not in ("PETG", "PETG-CF"):
            notes.append(f"CAD clearances were baked for profile {prof!r}, but filament is {ft!r}.")
        elif "tpu" in prof and ft_upper != "TPU":
            notes.append(f"CAD clearances were baked for profile {prof!r}, but filament is {ft!r}.")

    return notes
