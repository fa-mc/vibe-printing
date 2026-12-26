"""Verified native OrcaSlicer v2.5.4 advanced slicing algorithm bundles."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class AlgorithmBundle:
    name: str
    kind: str  # "native" | "post_processor"
    summary: str
    overrides: dict[str, Any]
    category: str = "surface"  # "use_case" | "surface" | "structural" | "geometry"


# Verified against OrcaSlicer v2.5.4 CLI config output.
NATIVE_ALGORITHMS: dict[str, AlgorithmBundle] = {
    "scarf_seam": AlgorithmBundle(
        name="scarf_seam",
        kind="native",
        category="surface",
        summary="Tapered scarf-joint outer wall seams to hide Z-seam blobs on curved/smooth contours.",
        overrides={
            "seam_slope_type": "external",
            "seam_slope_conditional": "1",
            "seam_slope_steps": "10",
            "seam_slope_min_length": "10",
            "seam_slope_start_height": "10%",
            "scarf_angle_threshold": "155",
            "scarf_joint_flow_ratio": "1",
            "scarf_joint_speed": "100%",
        },
    ),
    "scarf_seam_all": AlgorithmBundle(
        name="scarf_seam_all",
        kind="native",
        category="surface",
        summary="Scarf-joint seams on both outer contours and internal holes.",
        overrides={
            "seam_slope_type": "all",
            "seam_slope_conditional": "0",
            "seam_slope_steps": "10",
            "seam_slope_min_length": "8",
            "seam_slope_start_height": "10%",
            "scarf_angle_threshold": "155",
            "scarf_joint_flow_ratio": "1",
            "scarf_joint_speed": "100%",
        },
    ),
    "z_anti_aliasing": AlgorithmBundle(
        name="z_anti_aliasing",
        kind="native",
        category="surface",
        summary="Z Contouring / Z-layer anti-aliasing to smooth stair-stepping on curved or sloped tops.",
        overrides={
            "zaa_enabled": "1",
            "zaa_min_z": "0.05",
            "zaa_minimize_perimeter_height": "35",
        },
    ),
    "small_area_flow_comp": AlgorithmBundle(
        name="small_area_flow_comp",
        kind="native",
        category="geometry",
        summary="Small Area Flow Compensation to reduce over-extrusion bulging in tight features and lettering.",
        overrides={
            "small_area_infill_flow_compensation": "1",
        },
    ),
    "overhang_printable": AlgorithmBundle(
        name="overhang_printable",
        kind="native",
        category="geometry",
        summary="Make Overhangs Printable + reverse-direction overhang pass to print steep overhangs cleanly.",
        overrides={
            "make_overhang_printable": "1",
            "make_overhang_printable_angle": "55",
            "overhang_reverse": "1",
            "extra_perimeters_on_overhangs": "1",
        },
    ),
    "adaptive_gyroid": AlgorithmBundle(
        name="adaptive_gyroid",
        kind="native",
        category="structural",
        summary="Adaptive density Gyroid infill grading density higher near surfaces and lighter in core.",
        overrides={
            "sparse_infill_pattern": "gyroid",
            "adaptive_infill_mode": "distance_warp",
            "adaptive_infill_interior_density": "8%",
            "adaptive_infill_gradient": "linear",
        },
    ),
    "arachne_structural": AlgorithmBundle(
        name="arachne_structural",
        kind="native",
        category="structural",
        summary="Arachne variable-width walls, alternate extra wall, and staggered inner seams for strength.",
        overrides={
            "wall_generator": "arachne",
            "wall_loops": "4",
            "alternate_extra_wall": "1",
            "staggered_inner_seams": "1",
            "precise_outer_wall": "1",
        },
    ),
    "high_impact": AlgorithmBundle(
        name="high_impact",
        kind="native",
        category="use_case",
        summary="High-impact / shock-loaded mechanical bundle: 6 Arachne walls, 45% Gyroid infill, 25% wall overlap, staggered inner seams, and >=1.2/1.0 mm shells.",
        overrides={
            "wall_generator": "arachne",
            "wall_loops": "6",
            "sparse_infill_pattern": "gyroid",
            "sparse_infill_density": "45%",
            "infill_wall_overlap": "25%",
            "alternate_extra_wall": "1",
            "staggered_inner_seams": "1",
            "top_shell_thickness": "1.2",
            "bottom_shell_thickness": "1.0",
        },
    ),
    "lightweight_lightning": AlgorithmBundle(
        name="lightweight_lightning",
        kind="native",
        category="use_case",
        summary="Minimal-material Lightning infill (15%) with 2 walls and >=1.0/0.6 mm shells for non-loadbearing, decorative, or draft parts.",
        overrides={
            "sparse_infill_pattern": "lightning",
            "sparse_infill_density": "15%",
            "wall_loops": "2",
            "top_shell_thickness": "1.0",
            "bottom_shell_thickness": "0.6",
        },
    ),
    "fuzzy_skin": AlgorithmBundle(
        name="fuzzy_skin",
        kind="native",
        category="surface",
        summary="Subtle outer-contour fuzzy skin (0.15 mm / 0.3 mm) to hide layer lines & seams with a fine matte/stone finish.",
        overrides={
            "fuzzy_skin": "external",
            "fuzzy_skin_thickness": "0.15",
            "fuzzy_skin_point_distance": "0.3",
            "fuzzy_skin_first_layer": "0",
        },
    ),
    "fuzzy_skin_grip": AlgorithmBundle(
        name="fuzzy_skin_grip",
        kind="native",
        category="surface",
        summary="Coarser outer-contour fuzzy skin (0.3 mm / 0.6 mm) for tactile grip on handles, knobs, or rugged stone texture.",
        overrides={
            "fuzzy_skin": "external",
            "fuzzy_skin_thickness": "0.3",
            "fuzzy_skin_point_distance": "0.6",
            "fuzzy_skin_first_layer": "0",
        },
    ),
    "spiral_vase": AlgorithmBundle(
        name="spiral_vase",
        kind="native",
        category="use_case",
        summary="Seamless single-wall Spiral Vase mode with smooth Z ramp, 150% sturdy outer line width, >=1.0 mm base, and no top/infill/supports.",
        overrides={
            "spiral_mode": "1",
            "spiral_mode_smooth": "1",
            "wall_loops": "1",
            "top_shell_layers": "0",
            "top_shell_thickness": "0",
            "bottom_shell_thickness": "1.0",
            "sparse_infill_density": "0%",
            "outer_wall_line_width": "150%",
            "ensure_vertical_shell_thickness": "none",
            "enable_support": "0",
            "timelapse_type": "0",
        },
    ),
    "top_ironing": AlgorithmBundle(
        name="top_ironing",
        kind="native",
        category="surface",
        summary="Rectilinear ironing pass over flat top surfaces (15% flow, 30 mm/s, 0.15 mm spacing) for smooth PLA finishes.",
        overrides={
            "ironing_type": "top",
            "ironing_pattern": "rectilinear",
            "ironing_flow": "15%",
            "ironing_speed": "30",
            "ironing_spacing": "0.15",
        },
    ),
}

POST_PROCESSOR_DOCS: list[dict[str, Any]] = [
    {
        "name": "bricklayers",
        "kind": "post_processor",
        "category": "post_processor",
        "summary": "Vertically staggered interlocking wall loops (Z - 0.5*lh) to increase Z-axis strength.",
        "default_params": {
            "offset_ratio": 0.5,
            "extrusion_multiplier": 1.05,
            "start_layer": 2,
            "shift_parity": 0,
        },
    },
    {
        "name": "nonplanar_infill",
        "kind": "post_processor",
        "category": "post_processor",
        "summary": "Bounded sinusoidal Z-wave modulation on solid infill paths to interlock layers.",
        "default_params": {
            "amplitude_mm": 0.12,
            "wavelength_mm": 8.0,
            "extrusion_multiplier": 1.03,
            "start_layer": 3,
        },
    },
]

ADAPTIVE_ALGORITHM_DOCS: list[dict[str, Any]] = [
    {
        "name": "geometry_auto",
        "kind": "adaptive",
        "category": "adaptive",
        "summary": (
            "Inspect model geometry + material before slicing and auto-apply safe parameter advisories "
            "(e.g. archimedeanchords on circular bases, large-flat PETG first-layer tuning, near-bed no_brim) "
            "without overriding CAD intent or explicit user settings."
        ),
        "default_params": {
            "min_severity": "suggestion",
        },
    },
]


def list_algorithms() -> list[dict[str, Any]]:
    items = [
        {
            "name": b.name,
            "kind": b.kind,
            "category": b.category,
            "summary": b.summary,
            "overrides": b.overrides,
        }
        for b in NATIVE_ALGORITHMS.values()
    ]
    items.extend(POST_PROCESSOR_DOCS)
    items.extend(ADAPTIVE_ALGORITHM_DOCS)
    return items


def resolve_algorithm_specs(
    specs: list[str | dict[str, Any]] | None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Split algorithm specs into (native_overrides_dict, post_processor_specs, adaptive_specs)."""
    overrides: dict[str, Any] = {}
    post_processors: list[dict[str, Any]] = []
    adaptive: list[dict[str, Any]] = []
    for spec in specs or []:
        if isinstance(spec, str):
            item = {"name": spec}
        elif isinstance(spec, dict):
            item = dict(spec)
        else:
            raise ValueError(f"Unsupported algorithm spec: {spec!r}")
        name = item["name"]
        if name in NATIVE_ALGORITHMS:
            overrides.update(NATIVE_ALGORITHMS[name].overrides)
            overrides.update(item.get("params") or {})
        elif name in {"bricklayers", "nonplanar_infill", "external_script"}:
            # G-code post-processors work on linear G1 segments, so disable G2/G3 arc fitting.
            overrides.setdefault("enable_arc_fitting", "0")
            post_processors.append(item)
        elif name == "geometry_auto":
            adaptive.append(item)
        else:
            raise ValueError(
                f"Unknown algorithm {name!r}. Valid options: {sorted(NATIVE_ALGORITHMS)} + "
                "['bricklayers', 'nonplanar_infill', 'external_script', 'geometry_auto']"
            )
    return overrides, post_processors, adaptive


_SPIRAL_INCOMPATIBLE_ALGOS = frozenset({
    "bricklayers",
    "nonplanar_infill",
    "arachne_structural",
    "adaptive_gyroid",
    "high_impact",
    "lightweight_lightning",
    "top_ironing",
    "overhang_printable",
    "scarf_seam",
    "scarf_seam_all",
})


def detect_algorithm_conflicts(specs: list[str | dict[str, Any]] | None) -> list[str]:
    """Detect incompatible algorithm combinations or setting-key collisions between bundles."""
    items: list[dict[str, Any]] = []
    for spec in specs or []:
        if isinstance(spec, str):
            items.append({"name": spec})
        elif isinstance(spec, dict) and spec.get("name"):
            items.append(dict(spec))

    names = [str(it["name"]) for it in items]
    conflicts: list[str] = []

    if "spiral_vase" in names:
        bad = sorted({n for n in names if n in _SPIRAL_INCOMPATIBLE_ALGOS})
        if bad:
            conflicts.append(
                f"spiral_vase is incompatible with {', '.join(bad)} "
                "(continuous single-wall spiral mode requires wall_loops=1, 0% infill, no supports/ironing, and unmodified Z ramps)."
            )

    seen_keys: dict[str, tuple[str, str, str]] = {}
    for it in items:
        name = str(it["name"])
        if name not in NATIVE_ALGORITHMS:
            continue
        merged = dict(NATIVE_ALGORITHMS[name].overrides)
        merged.update(it.get("params") or {})
        for k, v in merged.items():
            raw = "1" if v is True else ("0" if v is False else str(v).strip())
            norm = {"true": "1", "enabled": "1", "false": "0", "disabled": "0"}.get(raw.lower(), raw.lower())
            if k in seen_keys:
                prev_name, prev_raw, prev_norm = seen_keys[k]
                if prev_name != name and prev_norm != norm:
                    conflicts.append(
                        f"Algorithm {name!r} overwrote {k} from {prev_name!r} ({prev_raw!r} -> {raw!r})."
                    )
            seen_keys[k] = (name, raw, norm)

    return conflicts


def resolve_algorithm_overrides(specs: list[str | dict[str, Any]] | None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Backward-compatible helper returning (native_overrides_dict, post_processor_specs)."""
    overrides, post_processors, _ = resolve_algorithm_specs(specs)
    return overrides, post_processors
