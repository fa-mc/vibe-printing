"""Pure-Python 3D geometry sensors for pre-slice analysis and Layer-1 G-code diagnostics."""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .mesh import MeshBody, combined_bbox, load_model_bodies

DEFAULT_BED_SIZE_MM = (256.0, 256.0)
DEFAULT_BED_EXCLUDE_BOXES = ({"x_min": 0.0, "x_max": 18.0, "y_min": 0.0, "y_max": 28.0},)

_Z_PLANE_TOL_MM = 0.05
_CHAMFER_SKIP_MM = 0.35
_COS_45 = math.sqrt(2.0) / 2.0  # ~0.7071
_COS_60 = 0.8660254037844386    # sin(60°) -> 60° from vertical (30° from horizontal)
_OVERHANG_SIN_60 = 0.5          # |nz| > 0.866 is >60° overhang from vertical (steep/flat underside)
_MAX_CONTOUR_BOTTOM_TRIS = 60000


@dataclass
class BodyGeometry:
    """Objective geometry metrics extracted for a single mesh body."""

    name: str
    build_item_index: int
    is_component: bool
    triangle_count: int
    bbox_mm: dict[str, float]
    size_mm: dict[str, float]
    volume_cm3: float
    total_surface_area_mm2: float
    bottom_contact_area_mm2: float
    top_flat_area_mm2: float
    top_to_bottom_area_ratio: float
    steep_overhang_area_mm2: float
    severe_overhang_area_mm2: float
    flipped_overhang_area_mm2: float
    bbox_fill_ratio: float
    slenderness_ratio: float
    top_heavy_ratio: float
    bottom_loop_count: int
    max_section_loop_count: int
    bottom_boundary_edges: int
    bottom_perimeter_mm: float
    hull_area_mm2: float
    hull_perimeter_mm: float
    hull_circularity: float
    hull_vertex_count: int
    bottom_aspect_ratio: float
    non_axis_edge_fraction: float
    shallow_45_edge_fraction: float
    perimeter_complexity: float
    bottom_disk_fill_ratio: float
    is_circular_bottom: bool
    is_thin_annular_ring: bool
    is_slotted_bottom: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ModelGeometry:
    """Plate-level and per-body geometry metrics for a loaded STL/3MF model."""

    model_path: str
    body_count: int
    distinct_build_items: int
    overall_bbox_mm: dict[str, float]
    overall_size_mm: dict[str, float]
    total_bottom_contact_area_mm2: float
    bed_size_mm: dict[str, float]
    bed_exclude_boxes: list[dict[str, float]]
    min_bed_margin_mm: float
    fits_on_bed: bool
    brim_clearance_mm: float
    brim_hits_exclude_zone: bool
    overlapping_body_pairs: list[dict[str, Any]] = field(default_factory=list)
    floating_bodies: list[dict[str, Any]] = field(default_factory=list)
    side_by_side_fits_bed: bool = True
    archetypes: list[str] = field(default_factory=list)
    bodies: list[BodyGeometry] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _parse_xy_polygon(raw: Any) -> list[tuple[float, float]]:
    """Parse Orca/Bambu polygon strings like ['0x0', '256x0', ...] or '0x0,256x0,...'."""
    if not raw:
        return []
    tokens: list[str] = []
    if isinstance(raw, str):
        tokens = [t.strip() for t in raw.split(",") if t.strip()]
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, str):
                tokens.extend(t.strip() for t in item.split(",") if t.strip())
    pts: list[tuple[float, float]] = []
    for tok in tokens:
        if "x" not in tok.lower():
            continue
        xs, ys = tok.lower().split("x", 1)
        try:
            pts.append((float(xs), float(ys)))
        except ValueError:
            continue
    return pts


def parse_bed_geometry(machine_cfg: dict[str, Any] | None = None) -> tuple[tuple[float, float], list[dict[str, float]]]:
    """Extract (bed_x, bed_y) and exclusion bounding boxes from a resolved machine preset."""
    cfg = machine_cfg or {}
    area_pts = _parse_xy_polygon(cfg.get("printable_area"))
    if len(area_pts) >= 3:
        xs = [p[0] for p in area_pts]
        ys = [p[1] for p in area_pts]
        bed_size = (round(max(xs) - min(xs), 2), round(max(ys) - min(ys), 2))
    else:
        bed_size = DEFAULT_BED_SIZE_MM

    excl_pts = _parse_xy_polygon(cfg.get("bed_exclude_area"))
    exclude_boxes: list[dict[str, float]] = []
    if len(excl_pts) >= 3:
        xs = [p[0] for p in excl_pts]
        ys = [p[1] for p in excl_pts]
        exclude_boxes.append({
            "x_min": round(min(xs), 2),
            "x_max": round(max(xs), 2),
            "y_min": round(min(ys), 2),
            "y_max": round(max(ys), 2),
        })
    elif "bed_exclude_area" not in cfg:
        exclude_boxes = [dict(b) for b in DEFAULT_BED_EXCLUDE_BOXES]
    return bed_size, exclude_boxes


def _convex_hull_2d(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Andrew's monotone chain 2D convex hull (CCW order, no duplicate endpoint)."""
    pts = sorted(set(points))
    if len(pts) <= 2:
        return pts

    def cross(o: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower: list[tuple[float, float]] = []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0.0:
            lower.pop()
        lower.append(p)

    upper: list[tuple[float, float]] = []
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0.0:
            upper.pop()
        upper.append(p)

    return lower[:-1] + upper[:-1]


def _polygon_area_perimeter(poly: list[tuple[float, float]]) -> tuple[float, float]:
    n = len(poly)
    if n < 3:
        return 0.0, 0.0
    area2 = 0.0
    perim = 0.0
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        area2 += x1 * y2 - x2 * y1
        perim += math.hypot(x2 - x1, y2 - y1)
    return 0.5 * abs(area2), perim


def _analyze_bottom_contours(
    bottom_tris: list[tuple[float, float, float, float, float, float]],
    bottom_area: float,
) -> dict[str, Any]:
    """Extract 2D boundary loops, convex-hull circularity, and edge-angle statistics."""
    empty = {
        "bottom_loop_count": 0,
        "bottom_boundary_edges": 0,
        "bottom_perimeter_mm": 0.0,
        "hull_area_mm2": 0.0,
        "hull_perimeter_mm": 0.0,
        "hull_circularity": 0.0,
        "hull_vertex_count": 0,
        "bottom_aspect_ratio": 1.0,
        "non_axis_edge_fraction": 0.0,
        "shallow_45_edge_fraction": 0.0,
        "perimeter_complexity": 1.0,
        "bottom_disk_fill_ratio": 0.0,
        "is_circular_bottom": False,
        "is_thin_annular_ring": False,
        "is_slotted_bottom": False,
    }
    if not bottom_tris:
        return empty

    # Quantize vertices to 1 micron (0.001 mm) so shared STL triangle edges match cleanly.
    edge_counts: Counter[tuple[tuple[float, float], tuple[float, float]]] = Counter()
    all_pts: list[tuple[float, float]] = []

    if len(bottom_tris) <= _MAX_CONTOUR_BOTTOM_TRIS:
        for x1, y1, x2, y2, x3, y3 in bottom_tris:
            p1 = (round(x1, 3), round(y1, 3))
            p2 = (round(x2, 3), round(y2, 3))
            p3 = (round(x3, 3), round(y3, 3))
            all_pts.extend((p1, p2, p3))
            for a, b in ((p1, p2), (p2, p3), (p3, p1)):
                if a == b:
                    continue
                key = (a, b) if a < b else (b, a)
                edge_counts[key] += 1
        b_edges = [k for k, cnt in edge_counts.items() if cnt == 1]
    else:
        # Very high-poly fallback: compute hull directly from vertices without full loop walk.
        for x1, y1, x2, y2, x3, y3 in bottom_tris:
            all_pts.extend(((round(x1, 3), round(y1, 3)), (round(x2, 3), round(y2, 3)), (round(x3, 3), round(y3, 3))))
        b_edges = []

    hull = _convex_hull_2d(all_pts)
    hull_area, hull_perim = _polygon_area_perimeter(hull)
    hull_circ = min(1.0, (4.0 * math.pi * hull_area / (hull_perim * hull_perim))) if hull_perim > 1e-6 else 0.0

    # Bottom footprint aspect ratio
    bxs = [p[0] for p in hull] if hull else [0.0]
    bys = [p[1] for p in hull] if hull else [0.0]
    bot_dx = max(bxs) - min(bxs)
    bot_dy = max(bys) - min(bys)
    min_d = min(bot_dx, bot_dy)
    max_d = max(bot_dx, bot_dy)
    aspect_ratio = (max_d / min_d) if min_d > 1e-3 else 1.0

    # Connected boundary loops & edge orientation stats
    loops_count = 0
    perim = 0.0
    non_axis_len = 0.0
    shallow_45_len = 0.0
    axis_tol_rad = math.radians(3.0)
    grazing_tol_rad = math.radians(20.0)

    if b_edges:
        adj: dict[tuple[float, float], list[tuple[float, float]]] = {}
        for p, q in b_edges:
            adj.setdefault(p, []).append(q)
            adj.setdefault(q, []).append(p)
            dx = q[0] - p[0]
            dy = q[1] - p[1]
            elen = math.hypot(dx, dy)
            perim += elen
            if elen > 1e-6:
                ang = abs(math.atan2(abs(dy), abs(dx)))  # 0 .. pi/2
                if ang > axis_tol_rad and (math.pi / 2.0 - ang) > axis_tol_rad:
                    non_axis_len += elen
                # Angle between edge tangent and 45° rectilinear infill
                if abs(ang - math.pi / 4.0) <= grazing_tol_rad:
                    shallow_45_len += elen

        visited: set[tuple[float, float]] = set()
        for start in adj:
            if start in visited:
                continue
            loops_count += 1
            stack = [start]
            while stack:
                u = stack.pop()
                if u in visited:
                    continue
                visited.add(u)
                for v in adj[u]:
                    if v not in visited:
                        stack.append(v)
    elif hull_perim > 0.0:
        loops_count = 1
        perim = hull_perim
        for i in range(len(hull)):
            p = hull[i]
            q = hull[(i + 1) % len(hull)]
            dx, dy = q[0] - p[0], q[1] - p[1]
            elen = math.hypot(dx, dy)
            if elen > 1e-6:
                ang = abs(math.atan2(abs(dy), abs(dx)))
                if ang > axis_tol_rad and (math.pi / 2.0 - ang) > axis_tol_rad:
                    non_axis_len += elen
                if abs(ang - math.pi / 4.0) <= grazing_tol_rad:
                    shallow_45_len += elen

    non_axis_frac = (non_axis_len / perim) if perim > 1e-6 else 0.0
    shallow_45_frac = (shallow_45_len / perim) if perim > 1e-6 else 0.0
    perim_complexity = (perim / hull_perim) if hull_perim > 1e-6 else 1.0
    disk_fill_ratio = (bottom_area / hull_area) if hull_area > 1e-6 else 0.0

    is_circular = (
        hull_circ >= 0.93
        and len(hull) >= 16
        and aspect_ratio <= 1.18
        and non_axis_frac >= 0.65
    )

    # Distinguish narrow hollow ring (concentric preferred) from solid/slotted disk (archimedeanchords preferred)
    outer_r = max_d / 2.0
    approx_ring_width = (bottom_area / (math.pi * max(max_d, 1e-6))) if is_circular else 999.0
    is_thin_ring = bool(
        is_circular
        and loops_count == 2
        and outer_r >= 15.0
        and disk_fill_ratio < 0.30
        and approx_ring_width < 6.0
    )
    is_slotted = bool(loops_count >= 6 and perim_complexity >= 1.8)

    return {
        "bottom_loop_count": loops_count,
        "bottom_boundary_edges": len(b_edges),
        "bottom_perimeter_mm": round(perim, 1),
        "hull_area_mm2": round(hull_area, 1),
        "hull_perimeter_mm": round(hull_perim, 1),
        "hull_circularity": round(hull_circ, 4),
        "hull_vertex_count": len(hull),
        "bottom_aspect_ratio": round(aspect_ratio, 3),
        "non_axis_edge_fraction": round(non_axis_frac, 3),
        "shallow_45_edge_fraction": round(shallow_45_frac, 3),
        "perimeter_complexity": round(perim_complexity, 2),
        "bottom_disk_fill_ratio": round(disk_fill_ratio, 3),
        "is_circular_bottom": is_circular,
        "is_thin_annular_ring": is_thin_ring,
        "is_slotted_bottom": is_slotted,
    }


def _count_z_plane_loops(
    flat: list[float],
    n_tris: int,
    z_min: float,
    z_max: float,
) -> int:
    """Count maximum closed 2D contour loops across interior horizontal Z slices.

    Catches solid-bottom hollow double-walled vases/planters and upper handles/cutouts
    that have bottom_loop_count == 1 at Z=0 but multiple loops at upper Z heights.
    """
    dz = z_max - z_min
    if dz < 1.0 or n_tris == 0 or n_tris > 150_000:
        return 0
    # Slight irrational-like offsets avoid slicing exactly through common round Z vertices.
    z_planes = (
        z_min + 0.3513 * dz,
        z_min + 0.5517 * dz,
        z_min + 0.8011 * dz,
    )
    plane_edges: list[list[tuple[tuple[float, float], tuple[float, float]]]] = [[] for _ in z_planes]

    for i in range(n_tris):
        b = i * 9
        x1, y1, z1, x2, y2, z2, x3, y3, z3 = flat[b : b + 9]
        tmin = z1 if z1 < z2 else z2
        if z3 < tmin:
            tmin = z3
        tmax = z1 if z1 > z2 else z2
        if z3 > tmax:
            tmax = z3
        for pi, zp in enumerate(z_planes):
            if zp < tmin or zp > tmax:
                continue
            pts: list[tuple[float, float]] = []
            for ax, ay, az, bx, by, bz in (
                (x1, y1, z1, x2, y2, z2),
                (x2, y2, z2, x3, y3, z3),
                (x3, y3, z3, x1, y1, z1),
            ):
                if (az < zp <= bz) or (bz < zp <= az):
                    if (ax, ay, az) > (bx, by, bz):
                        ax, ay, az, bx, by, bz = bx, by, bz, ax, ay, az
                    t = (zp - az) / (bz - az)
                    pts.append((round(ax + t * (bx - ax), 2), round(ay + t * (by - ay), 2)))
            if len(pts) == 2 and pts[0] != pts[1]:
                plane_edges[pi].append((pts[0], pts[1]))

    max_loops = 0
    for edges in plane_edges:
        if not edges:
            continue
        adj: dict[tuple[float, float], list[tuple[float, float]]] = {}
        for p, q in edges:
            adj.setdefault(p, []).append(q)
            adj.setdefault(q, []).append(p)
        visited: set[tuple[float, float]] = set()
        loops = 0
        for start in adj:
            if start in visited:
                continue
            stack = [start]
            comp_size = 0
            while stack:
                u = stack.pop()
                if u in visited:
                    continue
                visited.add(u)
                comp_size += 1
                for v in adj[u]:
                    if v not in visited:
                        stack.append(v)
            if comp_size >= 3:
                loops += 1
        if loops > max_loops:
            max_loops = loops
    return max_loops


def analyze_body(body: MeshBody) -> BodyGeometry:
    """Compute objective geometry metrics for a single MeshBody."""
    flat = body.flat_coords
    n_tris = len(flat) // 9
    bb = body.bbox_mm
    dx = round(bb["x_max"] - bb["x_min"], 3)
    dy = round(bb["y_max"] - bb["y_min"], 3)
    dz = round(bb["z_max"] - bb["z_min"], 3)
    z_min = bb["z_min"]
    z_max = bb["z_max"]

    total_area = 0.0
    bot_area = 0.0
    top_area = 0.0
    signed_vol6 = 0.0
    down_45_area = 0.0
    down_60_area = 0.0
    up_45_area = 0.0
    up_60_area = 0.0
    bottom_tris: list[tuple[float, float, float, float, float, float]] = []

    # 10 Z-bands to measure top-heavy ratio cleanly in one pass
    n_bands = 10
    band_x_min = [math.inf] * n_bands
    band_x_max = [-math.inf] * n_bands
    band_y_min = [math.inf] * n_bands
    band_y_max = [-math.inf] * n_bands
    inv_dz = (n_bands / dz) if dz > 1e-6 else 0.0

    bot_z_cut = z_min + _Z_PLANE_TOL_MM
    top_z_cut = z_max - _Z_PLANE_TOL_MM
    chamfer_z_cut = z_min + _CHAMFER_SKIP_MM
    top_chamfer_cut = z_max - _CHAMFER_SKIP_MM

    for i in range(n_tris):
        b = i * 9
        x1, y1, z1, x2, y2, z2, x3, y3, z3 = flat[b : b + 9]

        ux, uy, uz = x2 - x1, y2 - y1, z2 - z1
        vx, vy, vz = x3 - x1, y3 - y1, z3 - z1
        nx = uy * vz - uz * vy
        ny = uz * vx - ux * vz
        nz = ux * vy - uy * vx
        mag = math.sqrt(nx * nx + ny * ny + nz * nz)
        area = 0.5 * mag
        total_area += area

        # Signed tetrahedron volume * 6 = v1 . (v2 x v3)
        signed_vol6 += (
            x1 * (y2 * z3 - z2 * y3)
            - y1 * (x2 * z3 - z2 * x3)
            + z1 * (x2 * y3 - y2 * x3)
        )

        if z1 <= bot_z_cut and z2 <= bot_z_cut and z3 <= bot_z_cut:
            bot_area += area
            bottom_tris.append((x1, y1, x2, y2, x3, y3))
        elif z1 >= top_z_cut and z2 >= top_z_cut and z3 >= top_z_cut:
            top_area += area
        elif mag > 1e-12:
            nz_u = nz / mag
            min_z_tri = min(z1, z2, z3)
            max_z_tri = max(z1, z2, z3)
            if nz_u < -_COS_45 and min_z_tri > chamfer_z_cut:
                down_45_area += area
                if nz_u < -_COS_60:
                    down_60_area += area
            elif nz_u > _COS_45 and max_z_tri < top_chamfer_cut:
                up_45_area += area
                if nz_u > _COS_60:
                    up_60_area += area

        if inv_dz > 0.0:
            for px, py, pz in ((x1, y1, z1), (x2, y2, z2), (x3, y3, z3)):
                bi = int((pz - z_min) * inv_dz)
                if bi >= n_bands:
                    bi = n_bands - 1
                elif bi < 0:
                    bi = 0
                if px < band_x_min[bi]:
                    band_x_min[bi] = px
                if px > band_x_max[bi]:
                    band_x_max[bi] = px
                if py < band_y_min[bi]:
                    band_y_min[bi] = py
                if py > band_y_max[bi]:
                    band_y_max[bi] = py

    # Guard against inside-out STLs (negative signed volume flips normal orientation)
    if signed_vol6 < -1e-3:
        down_45_area, up_45_area = up_45_area, down_45_area
        down_60_area, up_60_area = up_60_area, down_60_area

    volume_cm3 = round(abs(signed_vol6) / 6000.0, 2)

    band_areas: list[float] = []
    for bi in range(n_bands):
        if band_x_min[bi] != math.inf and band_y_min[bi] != math.inf:
            band_areas.append(max(0.0, (band_x_max[bi] - band_x_min[bi]) * (band_y_max[bi] - band_y_min[bi])))
        else:
            band_areas.append(0.0)
    base_band_area = max(band_areas[0], bot_area, 1.0)
    max_upper_area = max(band_areas[1:]) if len(band_areas) > 1 else base_band_area
    top_heavy_ratio = round(max_upper_area / base_band_area, 2)

    min_xy = min(dx, dy)
    slenderness = round(dz / max(min_xy, 1.0), 2)
    bbox_fill = round(bot_area / max(dx * dy, 1.0), 3)
    top_to_bottom = round(top_area / max(bot_area, 1.0), 2)

    contour = _analyze_bottom_contours(bottom_tris, bot_area)
    mid_loops = _count_z_plane_loops(flat, n_tris, z_min, z_max)
    max_section_loops = max(int(contour["bottom_loop_count"]), mid_loops)

    return BodyGeometry(
        name=body.name,
        build_item_index=body.build_item_index,
        is_component=body.is_component,
        triangle_count=body.original_triangles,
        bbox_mm=bb,
        size_mm={"x": round(dx, 2), "y": round(dy, 2), "z": round(dz, 2)},
        volume_cm3=volume_cm3,
        total_surface_area_mm2=round(total_area, 1),
        bottom_contact_area_mm2=round(bot_area, 1),
        top_flat_area_mm2=round(top_area, 1),
        top_to_bottom_area_ratio=top_to_bottom,
        steep_overhang_area_mm2=round(down_45_area, 1),
        severe_overhang_area_mm2=round(down_60_area, 1),
        flipped_overhang_area_mm2=round(up_45_area, 1),
        bbox_fill_ratio=bbox_fill,
        slenderness_ratio=slenderness,
        top_heavy_ratio=top_heavy_ratio,
        max_section_loop_count=max_section_loops,
        **contour,
    )


def _check_exclude_collision(
    dx: float,
    dy: float,
    bed_x: float,
    bed_y: float,
    exclude_boxes: list[dict[str, float]],
    *,
    inflate_mm: float = 0.0,
    is_circular: bool = False,
) -> bool:
    """Check whether a centered footprint (+ brim inflation) hits any bed_exclude_area box."""
    cx, cy = bed_x / 2.0, bed_y / 2.0
    hx = dx / 2.0 + inflate_mm
    hy = dy / 2.0 + inflate_mm
    fx0, fx1 = cx - hx, cx + hx
    fy0, fy1 = cy - hy, cy + hy
    radius = max(hx, hy)

    for box in exclude_boxes:
        bx0, bx1 = box["x_min"], box["x_max"]
        by0, by1 = box["y_min"], box["y_max"]
        if is_circular:
            # Closest point on rectangle [bx0,bx1] x [by0,by1] to bed center (cx, cy)
            px = min(max(cx, bx0), bx1)
            py = min(max(cy, by0), by1)
            if math.hypot(px - cx, py - cy) < radius:
                return True
        else:
            if fx0 < bx1 and fx1 > bx0 and fy0 < by1 and fy1 > by0:
                return True
    return False


def _can_pack_side_by_side(bodies: list[BodyGeometry], bed_x: float, bed_y: float, gap_mm: float = 5.0) -> bool:
    """Fast conservative check whether multiple bodies can fit side-by-side on a single bed."""
    if len(bodies) <= 1:
        return True
    usable_x = bed_x - 4.0
    usable_y = bed_y - 4.0

    # Special case: 2 circular bodies can pack diagonally into opposite corners.
    if len(bodies) == 2 and all(b.is_circular_bottom for b in bodies):
        r1 = max(bodies[0].size_mm["x"], bodies[0].size_mm["y"]) / 2.0
        r2 = max(bodies[1].size_mm["x"], bodies[1].size_mm["y"]) / 2.0
        # Max distance between two circle centers inscribed inside [0, usable_x] x [0, usable_y]
        avail_dx = usable_x - r1 - r2
        avail_dy = usable_y - r1 - r2
        if avail_dx < 0 or avail_dy < 0:
            return False
        return math.hypot(avail_dx, avail_dy) >= (r1 + r2 + gap_mm)

    # First-fit decreasing shelf pack (2D boxes)
    rects = sorted(
        [(max(b.size_mm["x"], b.size_mm["y"]), min(b.size_mm["x"], b.size_mm["y"])) for b in bodies],
        key=lambda r: (r[0], r[1]),
        reverse=True,
    )
    shelves: list[list[float]] = []  # [used_x, shelf_height]
    used_y = 0.0
    for w, h in rects:
        if w > usable_x or h > usable_y:
            return False
        placed = False
        for shelf in shelves:
            for rw, rh in ((w, h), (h, w)):
                if shelf[0] + gap_mm + rw <= usable_x and rh <= shelf[1]:
                    shelf[0] += gap_mm + rw
                    placed = True
                    break
            if placed:
                break
        if not placed:
            new_y = used_y + (gap_mm if shelves else 0.0) + h
            if new_y > usable_y:
                return False
            shelves.append([w, h])
            used_y = new_y
    return True


def analyze_model_geometry(
    model_path: Path,
    *,
    machine_cfg: dict[str, Any] | None = None,
    brim_width_mm: float = 5.0,
) -> ModelGeometry:
    """Load an STL or 3MF and extract complete per-body and plate-level geometry sensors."""
    raw_bodies = load_model_bodies(model_path)
    if not raw_bodies:
        raise ValueError(f"No mesh geometry found in {model_path}")

    body_stats = [analyze_body(b) for b in raw_bodies]
    overall_bb = combined_bbox(raw_bodies) or {
        "x_min": 0.0, "x_max": 0.0, "y_min": 0.0, "y_max": 0.0, "z_min": 0.0, "z_max": 0.0,
    }
    overall_dx = round(overall_bb["x_max"] - overall_bb["x_min"], 2)
    overall_dy = round(overall_bb["y_max"] - overall_bb["y_min"], 2)
    overall_dz = round(overall_bb["z_max"] - overall_bb["z_min"], 2)

    bed_xy, exclude_boxes = parse_bed_geometry(machine_cfg)
    bed_x, bed_y = bed_xy

    margin_x = (bed_x - overall_dx) / 2.0
    margin_y = (bed_y - overall_dy) / 2.0
    min_margin = round(min(margin_x, margin_y), 2)
    fits_on_bed = overall_dx <= bed_x + 0.1 and overall_dy <= bed_y + 0.1

    primary_circular = len(body_stats) == 1 and body_stats[0].is_circular_bottom
    brim_clearance = round(min_margin - brim_width_mm, 2)
    brim_hits_exclude = _check_exclude_collision(
        overall_dx,
        overall_dy,
        bed_x,
        bed_y,
        exclude_boxes,
        inflate_mm=brim_width_mm,
        is_circular=primary_circular,
    )

    # Multi-body spatial checks (XY overlap, floating bodies, plate packing)
    overlaps: list[dict[str, Any]] = []
    for i in range(len(body_stats)):
        a = body_stats[i].bbox_mm
        for j in range(i + 1, len(body_stats)):
            b = body_stats[j].bbox_mm
            ox = min(a["x_max"], b["x_max"]) - max(a["x_min"], b["x_min"])
            oy = min(a["y_max"], b["y_max"]) - max(a["y_min"], b["y_min"])
            oz = min(a["z_max"], b["z_max"]) - max(a["z_min"], b["z_min"])
            if ox > 0.5 and oy > 0.5:
                overlaps.append({
                    "body_a": body_stats[i].name,
                    "body_b": body_stats[j].name,
                    "xy_overlap_mm2": round(ox * oy, 1),
                    "z_overlap_mm": round(max(0.0, oz), 2),
                })

    global_z_min = overall_bb["z_min"]
    floating: list[dict[str, Any]] = []
    for b in body_stats:
        z_gap = round(b.bbox_mm["z_min"] - global_z_min, 2)
        if z_gap > 0.2:
            floating.append({"body": b.name, "z_offset_mm": z_gap})

    side_by_side_fits = _can_pack_side_by_side(body_stats, bed_x, bed_y)
    total_contact = round(sum(b.bottom_contact_area_mm2 for b in body_stats), 1)
    distinct_items = len({b.build_item_index for b in body_stats})

    # Classify objective geometry archetypes (aligned with monitor_profile vocabulary)
    archetypes: list[str] = []
    if len(body_stats) > 1:
        archetypes.append("multi_body")
    if overlaps:
        archetypes.append("assembly_overlap")
    if floating:
        archetypes.append("floating_body")
    if any(b.is_circular_bottom for b in body_stats):
        archetypes.append("circular_base")
    if any(b.is_slotted_bottom for b in body_stats):
        archetypes.append("slotted_base")
    if total_contact >= 5000.0 and overall_dz <= max(overall_dx, overall_dy) * 0.45:
        archetypes.append("wide_flat")
    if min_margin <= 20.0 or brim_hits_exclude:
        archetypes.append("near_bed_limit")
    if any(b.slenderness_ratio >= 2.2 for b in body_stats):
        archetypes.append("tall_thin")
    if any(b.top_heavy_ratio >= 1.8 and b.size_mm["z"] >= 15.0 for b in body_stats):
        archetypes.append("top_heavy")
    if any(
        b.top_flat_area_mm2 >= 500.0
        and b.top_to_bottom_area_ratio >= 2.5
        and b.steep_overhang_area_mm2 >= 0.35 * b.top_flat_area_mm2
        and b.flipped_overhang_area_mm2 < b.steep_overhang_area_mm2 * 0.6
        for b in body_stats
    ):
        archetypes.append("upside_down_candidate")
    elif any(b.steep_overhang_area_mm2 >= 200.0 for b in body_stats):
        archetypes.append("steep_overhangs")

    return ModelGeometry(
        model_path=str(model_path),
        body_count=len(body_stats),
        distinct_build_items=distinct_items,
        overall_bbox_mm=overall_bb,
        overall_size_mm={"x": overall_dx, "y": overall_dy, "z": overall_dz},
        total_bottom_contact_area_mm2=total_contact,
        bed_size_mm={"x": bed_x, "y": bed_y},
        bed_exclude_boxes=exclude_boxes,
        min_bed_margin_mm=min_margin,
        fits_on_bed=fits_on_bed,
        brim_clearance_mm=brim_clearance,
        brim_hits_exclude_zone=brim_hits_exclude,
        overlapping_body_pairs=overlaps,
        floating_bodies=floating,
        side_by_side_fits_bed=side_by_side_fits,
        archetypes=archetypes,
        bodies=body_stats,
    )


def analyze_layer1_gcode(gcode: str, *, short_stroke_mm: float = 3.5) -> dict[str, Any]:
    """Fast Layer-1 G-code diagnostic merging smooth tangential chords into continuous strokes."""
    in_layer1 = False
    feature = ""
    absolute_e = False
    prev_e = 0.0
    cur_x = 0.0
    cur_y = 0.0

    # Merge smooth tangential G1/G2/G3 moves (turn <= 35 deg, dot >= 0.819) into continuous strokes
    # so discretized spirals (archimedeanchords / concentric) aren't miscounted as stubby strokes.
    cur_stroke_len = 0.0
    cur_start_vec: tuple[float, float] | None = None
    cur_end_vec: tuple[float, float] | None = None
    strokes: list[tuple[float, tuple[float, float], tuple[float, float], bool]] = []
    travel_since_last = True

    moves = 0
    total_len = 0.0
    arc_len = 0.0
    bottom_features = {"bottom surface", "internal solid infill"}

    def flush_stroke() -> None:
        nonlocal cur_stroke_len, cur_start_vec, cur_end_vec
        if cur_stroke_len > 1e-4 and cur_start_vec is not None and cur_end_vec is not None:
            strokes.append((cur_stroke_len, cur_start_vec, cur_end_vec, travel_since_last))
        cur_stroke_len = 0.0
        cur_start_vec = None
        cur_end_vec = None

    for raw_line in gcode.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(";"):
            if line.startswith("; CHANGE_LAYER"):
                if in_layer1:
                    break  # Done with Layer 1!
                in_layer1 = True
                flush_stroke()
                travel_since_last = True
            elif line.startswith("; FEATURE:"):
                flush_stroke()
                feature = line.split(":", 1)[1].strip().lower()
                travel_since_last = True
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

        if not in_layer1:
            continue

        parts = line.split()
        cmd = parts[0]
        if cmd not in ("G0", "G1", "G2", "G3"):
            continue

        nx, ny = cur_x, cur_y
        i_off = 0.0
        j_off = 0.0
        has_e = False
        e_val = 0.0
        for tok in parts[1:]:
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

        dx, dy = nx - cur_x, ny - cur_y
        if cmd in ("G2", "G3"):
            r = math.hypot(i_off, j_off)
            if r > 1e-6:
                cx_a, cy_a = cur_x + i_off, cur_y + j_off
                a0 = math.atan2(cur_y - cy_a, cur_x - cx_a)
                a1 = math.atan2(ny - cy_a, nx - cx_a)
                delta = (a0 - a1) if cmd == "G2" else (a1 - a0)
                while delta <= 0.0:
                    delta += 2.0 * math.pi
                if delta > 2.0 * math.pi + 1e-3:
                    delta -= 2.0 * math.pi
                seg_len = r * delta
                s_vec = (math.sin(a0), -math.cos(a0)) if cmd == "G2" else (-math.sin(a0), math.cos(a0))
                e_vec = (math.sin(a1), -math.cos(a1)) if cmd == "G2" else (-math.sin(a1), math.cos(a1))
            else:
                seg_len = math.hypot(dx, dy)
                s_vec = e_vec = (dx / seg_len, dy / seg_len) if seg_len > 1e-6 else (1.0, 0.0)
        else:
            seg_len = math.hypot(dx, dy)
            s_vec = e_vec = (dx / seg_len, dy / seg_len) if seg_len > 1e-6 else (1.0, 0.0)

        if feature in bottom_features and extruding and seg_len > 1e-4:
            moves += 1
            total_len += seg_len
            if cmd in ("G2", "G3"):
                arc_len += seg_len
            if cur_end_vec is not None:
                dot = cur_end_vec[0] * s_vec[0] + cur_end_vec[1] * s_vec[1]
                if dot >= 0.819:  # <= 35 deg turn -> smooth continuation
                    cur_stroke_len += seg_len
                    cur_end_vec = e_vec
                else:
                    flush_stroke()
                    travel_since_last = False
                    cur_stroke_len = seg_len
                    cur_start_vec = s_vec
                    cur_end_vec = e_vec
            else:
                cur_stroke_len = seg_len
                cur_start_vec = s_vec
                cur_end_vec = e_vec
        elif not extruding and seg_len > 1e-4:
            flush_stroke()
            travel_since_last = seg_len > 2.0

        cur_x, cur_y = nx, ny

    flush_stroke()

    # Filter out tiny perpendicular step-over connectors (<0.75 mm) between adjacent infill lines.
    primary = [st for st in strokes if st[0] >= 0.75]
    short = [st for st in primary if st[0] < short_stroke_mm]
    rapid_reversals = 0
    for idx in range(1, len(primary)):
        l_prev, _, e_prev, _ = primary[idx - 1]
        l_cur, s_cur, _, broke = primary[idx]
        if broke:
            continue
        dot = e_prev[0] * s_cur[0] + e_prev[1] * s_cur[1]
        if dot < -0.866 and (l_cur < short_stroke_mm + 1.0 or l_prev < short_stroke_mm + 1.0):
            rapid_reversals += 1

    stroke_count = len(primary)
    short_count = len(short)
    short_len = sum(st[0] for st in short)
    lengths_sorted = sorted(st[0] for st in primary)
    median_stroke = round(lengths_sorted[stroke_count // 2], 2) if stroke_count else 0.0

    return {
        "bottom_surface_moves": moves,
        "stroke_count": stroke_count,
        "bottom_surface_length_mm": round(total_len, 1),
        "median_stroke_mm": median_stroke,
        "short_stroke_count": short_count,
        "short_stroke_fraction": round(short_count / stroke_count, 3) if stroke_count > 0 else 0.0,
        "short_stroke_length_fraction": round(short_len / total_len, 3) if total_len > 1e-6 else 0.0,
        "rapid_reversal_count": rapid_reversals,
        "arc_length_fraction": round(arc_len / total_len, 3) if total_len > 1e-6 else 0.0,
    }
