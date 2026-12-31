"""Shared pure-Python STL and 3MF mesh loader for preview, slicing, and geometry analysis."""

from __future__ import annotations

import re
import struct
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_STL_ASCII_RE = re.compile(r"vertex\s+([-+0-9eE.]+)\s+([-+0-9eE.]+)\s+([-+0-9eE.]+)")
MODEL_SETTINGS_PATH = "Metadata/model_settings.config"


def parse_model_settings_metadata(
    ms_bytes: bytes | None,
) -> tuple[dict[str, str], dict[tuple[str, str], str], dict[tuple[str, str], str]]:
    """Extract object names, part names, and part subtypes from Metadata/model_settings.config.

    Returns (object_names, part_names, part_subtypes) where keys are object_id or (object_id, part_id).
    """
    obj_names: dict[str, str] = {}
    part_names: dict[tuple[str, str], str] = {}
    part_subtypes: dict[tuple[str, str], str] = {}
    if not ms_bytes:
        return obj_names, part_names, part_subtypes
    try:
        ms_root = ET.fromstring(ms_bytes)
    except ET.ParseError:
        return obj_names, part_names, part_subtypes
    for obj_el in ms_root.findall("./object"):
        oid = str(obj_el.attrib.get("id", "")).strip()
        if not oid:
            continue
        for meta in obj_el.findall("./metadata"):
            if meta.attrib.get("key") == "name" and meta.attrib.get("value"):
                obj_names[oid] = str(meta.attrib["value"]).strip()
                break
        for part_el in obj_el.findall("./part"):
            pid = str(part_el.attrib.get("id", "")).strip()
            if not pid:
                continue
            subtype = str(part_el.attrib.get("subtype", "")).strip()
            if subtype:
                part_subtypes[(oid, pid)] = subtype
            for meta in part_el.findall("./metadata"):
                if meta.attrib.get("key") == "name" and meta.attrib.get("value"):
                    part_names[(oid, pid)] = str(meta.attrib["value"]).strip()
                    break
    return obj_names, part_names, part_subtypes


def is_printable_part_subtype(subtype: str | None) -> bool:
    """Return True if a model_settings.config part subtype is a printable solid part."""
    return not subtype or subtype == "normal_part"

DEFAULT_BODY_PALETTE = (
    "#4f86f7",
    "#f59e0b",
    "#10b981",
    "#ef4444",
    "#8b5cf6",
    "#14b8a6",
)


@dataclass
class MeshBody:
    """Full-resolution mesh body extracted from an STL or 3MF file."""

    name: str
    color: str
    original_triangles: int
    bbox_mm: dict[str, float]
    flat_coords: list[float]  # [x1,y1,z1, x2,y2,z2, x3,y3,z3, ...]
    build_item_index: int = 0
    is_component: bool = False


def bbox_from_flat(flat_coords: list[float]) -> dict[str, float]:
    """Compute axis-aligned 3D bounding box from a flat triangle vertex array."""
    if not flat_coords:
        return {"x_min": 0.0, "x_max": 0.0, "y_min": 0.0, "y_max": 0.0, "z_min": 0.0, "z_max": 0.0}
    xs = flat_coords[0::3]
    ys = flat_coords[1::3]
    zs = flat_coords[2::3]
    return {
        "x_min": round(min(xs), 3),
        "x_max": round(max(xs), 3),
        "y_min": round(min(ys), 3),
        "y_max": round(max(ys), 3),
        "z_min": round(min(zs), 3),
        "z_max": round(max(zs), 3),
    }


def combined_bbox(bodies: list[MeshBody]) -> dict[str, float] | None:
    """Return overall bounding box across one or more MeshBody objects."""
    if not bodies:
        return None
    return {
        "x_min": min(b.bbox_mm["x_min"] for b in bodies),
        "x_max": max(b.bbox_mm["x_max"] for b in bodies),
        "y_min": min(b.bbox_mm["y_min"] for b in bodies),
        "y_max": max(b.bbox_mm["y_max"] for b in bodies),
        "z_min": min(b.bbox_mm["z_min"] for b in bodies),
        "z_max": max(b.bbox_mm["z_max"] for b in bodies),
    }


def subsample_flat_tris(flat_coords: list[float], cap_tris: int) -> list[float]:
    """Uniformly decimate triangles for lightweight WebGL preview transfer."""
    total_tris = len(flat_coords) // 9
    if total_tris <= cap_tris or cap_tris <= 0:
        return [round(v, 3) for v in flat_coords]
    step = total_tris / cap_tris
    out: list[float] = []
    idx = 0.0
    while len(out) // 9 < cap_tris and int(idx) < total_tris:
        base = int(idx) * 9
        out.extend(round(v, 3) for v in flat_coords[base : base + 9])
        idx += step
    return out


def _apply_matrix_3mf(
    x: float,
    y: float,
    z: float,
    mat: tuple[float, ...] | None,
) -> tuple[float, float, float]:
    if not mat:
        return x, y, z
    # 3MF Core 1.3 spec section 3.3: row-vector post-multiplication by 4x3 matrix
    # (m00 m01 m02 m10 m11 m12 m20 m21 m22 m30 m31 m32)
    return (
        x * mat[0] + y * mat[3] + z * mat[6] + mat[9],
        x * mat[1] + y * mat[4] + z * mat[7] + mat[10],
        x * mat[2] + y * mat[5] + z * mat[8] + mat[11],
    )


def _parse_matrix(raw: str | None) -> tuple[float, ...] | None:
    if not raw:
        return None
    parts = [float(p) for p in raw.split()]
    if len(parts) != 12:
        return None
    return tuple(parts)


def _compose_matrix(
    child: tuple[float, ...] | None,
    parent: tuple[float, ...] | None,
) -> tuple[float, ...] | None:
    if child is None:
        return parent
    if parent is None:
        return child

    def mul_row(i: int) -> tuple[float, float, float]:
        cx, cy, cz = child[i * 3], child[i * 3 + 1], child[i * 3 + 2]
        return (
            cx * parent[0] + cy * parent[3] + cz * parent[6],
            cx * parent[1] + cy * parent[4] + cz * parent[7],
            cx * parent[2] + cy * parent[5] + cz * parent[8],
        )

    r0 = mul_row(0)
    r1 = mul_row(1)
    r2 = mul_row(2)
    t = _apply_matrix_3mf(child[9], child[10], child[11], parent)
    return (*r0, *r1, *r2, *t)


def _hex_from_3mf_color(raw: str | None) -> str | None:
    if not raw or not raw.startswith("#"):
        return None
    if len(raw) >= 7:
        return raw[:7].lower()
    return None


def _parse_3mf_model_doc(
    model_xml: bytes,
) -> tuple[
    dict[str, list[str]],
    dict[str, dict[str, Any]],
    list[tuple[str, tuple[float, ...] | None]],
]:
    root = ET.fromstring(model_xml)
    ns_uri = root.tag.split("}", 1)[0].lstrip("{") if root.tag.startswith("{") else ""
    m = f"{{{ns_uri}}}" if ns_uri else ""

    basemats: dict[str, list[str]] = {}
    for bm in root.findall(f"./{m}resources/{m}basematerials"):
        bm_id = bm.attrib.get("id", "")
        cols = [
            _hex_from_3mf_color(b.attrib.get("displaycolor")) or DEFAULT_BODY_PALETTE[i % len(DEFAULT_BODY_PALETTE)]
            for i, b in enumerate(bm.findall(f"./{m}base"))
        ]
        basemats[bm_id] = cols

    objects: dict[str, dict[str, Any]] = {}
    for obj in root.findall(f"./{m}resources/{m}object"):
        oid = obj.attrib.get("id", "")
        name = obj.attrib.get("name", "") or f"body_{oid}"
        pid = obj.attrib.get("pid")
        pindex = obj.attrib.get("pindex")
        col: str | None = None
        if pid in basemats and pindex is not None:
            try:
                cols = basemats[pid]
                col = cols[int(pindex)]
            except (ValueError, IndexError):
                pass
        mesh_el = obj.find(f"./{m}mesh")
        verts: list[tuple[float, float, float]] = []
        tris: list[tuple[int, int, int]] = []
        if mesh_el is not None:
            verts_el = mesh_el.find(f"./{m}vertices")
            tris_el = mesh_el.find(f"./{m}triangles")
            if verts_el is not None:
                for v in verts_el.findall(f"./{m}vertex"):
                    verts.append((float(v.attrib["x"]), float(v.attrib["y"]), float(v.attrib["z"])))
            if tris_el is not None:
                for t in tris_el.findall(f"./{m}triangle"):
                    tris.append((int(t.attrib["v1"]), int(t.attrib["v2"]), int(t.attrib["v3"])))

        comps: list[tuple[str, str | None, tuple[float, ...] | None]] = []
        comps_el = obj.find(f"./{m}components")
        if comps_el is not None:
            for c in comps_el.findall(f"./{m}component"):
                ext_path: str | None = None
                for attr_k, attr_v in c.attrib.items():
                    if attr_k == "path" or attr_k.endswith("}path"):
                        ext_path = attr_v.lstrip("/")
                        break
                comps.append((
                    c.attrib.get("objectid", ""),
                    ext_path,
                    _parse_matrix(c.attrib.get("transform")),
                ))

        objects[oid] = {
            "id": oid,
            "name": name,
            "color": col,
            "verts": verts,
            "tris": tris,
            "components": comps,
        }

    build_items: list[tuple[str, tuple[float, ...] | None]] = []
    for item in root.findall(f"./{m}build/{m}item"):
        build_items.append((item.attrib.get("objectid", ""), _parse_matrix(item.attrib.get("transform"))))

    return basemats, objects, build_items


def load_stl_bodies(path: Path) -> list[MeshBody]:
    """Load a binary or ASCII STL file as a single-element MeshBody list."""
    data = path.read_bytes()
    flat: list[float] = []
    if len(data) >= 84:
        (count,) = struct.unpack_from("<I", data, 80)
        if 84 + count * 50 == len(data):
            unpack = struct.Struct("<12fH").iter_unpack
            for rec in unpack(memoryview(data)[84:]):
                flat.extend(rec[3:12])
    if not flat:
        txt = data.decode("ascii", "ignore")
        verts = _STL_ASCII_RE.findall(txt)
        for v in verts:
            flat.extend((float(v[0]), float(v[1]), float(v[2])))
        rem = len(flat) % 9
        if rem:
            flat = flat[: len(flat) - rem]
    return [
        MeshBody(
            name=path.stem,
            color=DEFAULT_BODY_PALETTE[0],
            original_triangles=len(flat) // 9,
            bbox_mm=bbox_from_flat(flat),
            flat_coords=flat,
            build_item_index=0,
            is_component=False,
        )
    ]


def load_3mf_bodies(path: Path) -> list[MeshBody]:
    """Load all mesh bodies from a .3mf or .gcode.3mf, resolving components and transforms."""
    bodies: list[MeshBody] = []
    with zipfile.ZipFile(path) as zf:
        entries = set(zf.namelist())
        root_model = "3D/3dmodel.model"
        if "_rels/.rels" in entries:
            rels_root = ET.fromstring(zf.read("_rels/.rels"))
            for rel in rels_root:
                if rel.attrib.get("Type", "").endswith("/3dmodel"):
                    cand = rel.attrib.get("Target", "").lstrip("/")
                    if cand in entries:
                        root_model = cand
                        break
        if root_model not in entries:
            return []

        ms_bytes = zf.read(MODEL_SETTINGS_PATH) if MODEL_SETTINGS_PATH in entries else None
        ms_obj_names, ms_part_names, ms_part_subtypes = parse_model_settings_metadata(ms_bytes)

        docs: dict[str, tuple[dict[str, Any], list[Any]]] = {}
        _, root_objs, build_items = _parse_3mf_model_doc(zf.read(root_model))
        docs[root_model] = (root_objs, build_items)

        def get_obj(doc_path: str, oid: str) -> dict[str, Any] | None:
            if doc_path not in docs:
                if doc_path not in entries:
                    return None
                _, objs, bis = _parse_3mf_model_doc(zf.read(doc_path))
                docs[doc_path] = (objs, bis)
            return docs[doc_path][0].get(oid)

        def collect_leaves(
            doc_path: str,
            oid: str,
            xform: tuple[float, ...] | None,
            visited: set[tuple[str, str]],
            out: list[tuple[dict[str, Any], tuple[float, ...] | None]],
        ) -> None:
            key = (doc_path, oid)
            if key in visited:
                return
            visited.add(key)
            obj = get_obj(doc_path, oid)
            if obj is None:
                return
            if obj["components"]:
                for child_id, ext_path, child_xform in obj["components"]:
                    next_doc = ext_path or doc_path
                    collect_leaves(next_doc, child_id, _compose_matrix(child_xform, xform), set(visited), out)
                return
            if obj["verts"] and obj["tris"]:
                out.append((obj, xform))

        def append_mesh_body(
            obj: dict[str, Any],
            xform: tuple[float, ...] | None,
            build_idx: int,
            body_name: str,
            *,
            is_component: bool,
        ) -> None:
            verts = obj["verts"]
            tris = obj["tris"]
            # Pre-transform unique vertices once per instance (much faster than 3x per triangle)
            if xform:
                t_verts = [_apply_matrix_3mf(vx, vy, vz, xform) for vx, vy, vz in verts]
            else:
                t_verts = verts
            flat: list[float] = []
            for a, b, c in tris:
                va = t_verts[a]
                vb = t_verts[b]
                vc = t_verts[c]
                flat.extend((va[0], va[1], va[2], vb[0], vb[1], vb[2], vc[0], vc[1], vc[2]))
            idx = len(bodies)
            col = obj["color"] or DEFAULT_BODY_PALETTE[idx % len(DEFAULT_BODY_PALETTE)]
            bodies.append(
                MeshBody(
                    name=body_name,
                    color=col,
                    original_triangles=len(tris),
                    bbox_mm=bbox_from_flat(flat),
                    flat_coords=flat,
                    build_item_index=build_idx,
                    is_component=is_component,
                )
            )

        for build_idx, (top_oid, item_xform) in enumerate(build_items):
            top_obj = get_obj(root_model, top_oid)
            if top_obj is None:
                continue
            raw_top_name = "" if top_obj["name"] == f"body_{top_oid}" else top_obj["name"]
            top_name = ms_obj_names.get(top_oid) or raw_top_name or f"body_{top_oid}"
            if top_obj["components"]:
                leaves: list[tuple[dict[str, Any], tuple[float, ...] | None]] = []
                for child_id, ext_path, child_xform in top_obj["components"]:
                    next_doc = ext_path or root_model
                    collect_leaves(
                        next_doc,
                        child_id,
                        _compose_matrix(child_xform, item_xform),
                        {(root_model, top_oid)},
                        leaves,
                    )
                printable_leaves = [
                    (leaf_obj, leaf_xform)
                    for leaf_obj, leaf_xform in leaves
                    if is_printable_part_subtype(ms_part_subtypes.get((top_oid, leaf_obj["id"])))
                ]
                single_leaf = len(printable_leaves) == 1
                for leaf_obj, leaf_xform in printable_leaves:
                    leaf_oid = leaf_obj["id"]
                    raw_leaf_name = "" if leaf_obj["name"] == f"body_{leaf_oid}" else leaf_obj["name"]
                    body_name = (
                        ms_part_names.get((top_oid, leaf_oid))
                        or raw_leaf_name
                        or (top_name if single_leaf else "")
                        or f"body_{leaf_oid}"
                    )
                    append_mesh_body(leaf_obj, leaf_xform, build_idx, body_name, is_component=True)
            elif top_obj["verts"] and top_obj["tris"]:
                append_mesh_body(top_obj, item_xform, build_idx, top_name, is_component=False)

    return bodies


def load_model_bodies(path: Path) -> list[MeshBody]:
    """Load full-resolution mesh bodies from an STL or 3MF file."""
    suf = path.suffix.lower()
    if suf == ".stl":
        return load_stl_bodies(path)
    if suf == ".3mf":
        return load_3mf_bodies(path)
    raise ValueError(f"Unsupported mesh format {path.suffix!r} (expected .stl or .3mf).")
