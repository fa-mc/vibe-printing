"""3MF inspection, body filtering, and per-body Metadata/model_settings.config modifiers."""

from __future__ import annotations

import copy
import io
import math
import re
import threading
import uuid
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.sax.saxutils import quoteattr

from .manifest import _INFILL_MAP
from .mesh import (
    MODEL_SETTINGS_PATH,
    _apply_matrix_3mf,
    _compose_matrix,
    _parse_3mf_model_doc,
    _parse_matrix,
    is_printable_part_subtype,
    load_stl_bodies,
    parse_model_settings_metadata,
)

CONTENT_TYPES_PATH = "[Content_Types].xml"
LAYER_CONFIG_RANGES_PATH = "Metadata/layer_config_ranges.xml"
_DEFAULT_COPY_GAP_MM = 6.0
_Z_RANGE_EPS = 1e-4

_SOLID_INFILL_PATTERNS = frozenset({
    "rectilinear",
    "monotonic",
    "monotonicline",
    "alignedrectilinear",
    "concentric",
    "hilbertcurve",
    "archimedeanchords",
    "octagramspiral",
    "zig-zag",
})

_PERCENT_RE = re.compile(r"^\s*([-+]?\d+(?:\.\d+)?)\s*%?\s*$")
_XML_NS_LOCK = threading.Lock()


@dataclass
class BodyEntry:
    """A printable leaf mesh body reachable from <build><item> inside a .3mf archive."""

    name: str
    build_object_id: str
    part_id: str | None  # None for direct-mesh <build><item>; component objectid for assemblies
    assembly_name: str | None
    leaf_doc_path: str
    is_component: bool


@dataclass
class Prepared3MF:
    """Result of applying body filters, copies, reinforced_regions, and feature constraints to a .3mf."""

    modified: bool
    output_path: Path
    all_bodies: list[str] = field(default_factory=list)
    kept_bodies: list[str] = field(default_factory=list)
    excluded_bodies: list[str] = field(default_factory=list)
    copies: int = 1
    applied_regions: list[dict[str, Any]] = field(default_factory=list)
    unmatched_regions: list[dict[str, Any]] = field(default_factory=list)
    skipped_excluded_regions: list[dict[str, Any]] = field(default_factory=list)
    applied_height_ranges: list[dict[str, Any]] = field(default_factory=list)
    satisfied_constraints: list[dict[str, Any]] = field(default_factory=list)
    unapplied_constraints: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _find_root_model_path(zf: zipfile.ZipFile) -> str:
    entries = set(zf.namelist())
    root_model = "3D/3dmodel.model"
    if "_rels/.rels" in entries:
        try:
            rels_root = ET.fromstring(zf.read("_rels/.rels"))
            for rel in rels_root:
                if rel.attrib.get("Type", "").endswith("/3dmodel"):
                    cand = rel.attrib.get("Target", "").lstrip("/")
                    if cand in entries:
                        return cand
        except ET.ParseError:
            pass
    return root_model


def _ns_prefix(root: ET.Element) -> str:
    if root.tag.startswith("{"):
        return root.tag.split("}", 1)[0] + "}"
    return ""


def _extract_xml_namespaces(xml_bytes: bytes) -> dict[str, str]:
    """Capture original prefix->URI namespace bindings so serialization preserves them."""
    ns_map: dict[str, str] = {}
    try:
        for _, (prefix, uri) in ET.iterparse(io.BytesIO(xml_bytes), events=("start-ns",)):
            if prefix not in ns_map:
                ns_map[prefix] = uri
    except ET.ParseError:
        pass
    return ns_map


def _inject_missing_xmlns(xml_text: str, ns_map: dict[str, str]) -> str:
    """Re-attach declared xmlns:prefix bindings that ET.tostring drops when unused in tag/attr names.

    Preserves e.g. xmlns:p for requiredextensions="p" and xmlns:BambuStudio for metadata values.
    """
    m = re.search(r"<([A-Za-z_][\w:.-]*)\b([^>]*?)(/?)>", xml_text)
    if not m:
        return xml_text
    tag_attrs = m.group(2)
    extra: list[str] = []
    for prefix, uri in ns_map.items():
        if not prefix:
            continue
        if f"xmlns:{prefix}=" not in tag_attrs:
            extra.append(f" xmlns:{prefix}={quoteattr(uri)}")
    if not extra:
        return xml_text
    insert_at = m.end(2)
    return xml_text[:insert_at] + "".join(extra) + xml_text[insert_at:]


def _serialize_xml_preserving_ns(root: ET.Element, ns_map: dict[str, str]) -> bytes:
    """Thread-safely serialize XML while preserving original default and prefixed xmlns bindings."""
    with _XML_NS_LOCK:
        saved_ns_map = dict(ET._namespace_map)
        try:
            for prefix, uri in ns_map.items():
                ET.register_namespace(prefix, uri)
            if "" not in ns_map and root.tag.startswith("{"):
                ET.register_namespace("", root.tag.split("}", 1)[0].lstrip("{"))
            if hasattr(ET, "indent"):
                ET.indent(root, space="  ")
            xml_text = ET.tostring(root, encoding="unicode", xml_declaration=True)
        finally:
            ET._namespace_map.clear()
            ET._namespace_map.update(saved_ns_map)
    xml_text = _inject_missing_xmlns(xml_text, ns_map)
    return (xml_text + "\n").encode("utf-8")


def _component_ext_path(comp_el: ET.Element) -> str | None:
    for attr_k, attr_v in comp_el.attrib.items():
        if attr_k == "path" or attr_k.endswith("}path"):
            return attr_v.lstrip("/")
    return None


def _parse_model_structure(
    model_xml: bytes,
) -> tuple[ET.Element, str, dict[str, ET.Element], list[ET.Element]]:
    root = ET.fromstring(model_xml)
    ns = _ns_prefix(root)
    objects: dict[str, ET.Element] = {}
    for obj in root.findall(f"./{ns}resources/{ns}object"):
        oid = obj.attrib.get("id", "")
        if oid:
            objects[oid] = obj
    build_items = list(root.findall(f"./{ns}build/{ns}item"))
    return root, ns, objects, build_items


def _collect_bodies_from_zip(zf: zipfile.ZipFile) -> list[BodyEntry]:
    entries = set(zf.namelist())
    root_model = _find_root_model_path(zf)
    if root_model not in entries:
        return []

    ms_bytes = zf.read(MODEL_SETTINGS_PATH) if MODEL_SETTINGS_PATH in entries else None
    ms_obj_names, ms_part_names, ms_part_subtypes = parse_model_settings_metadata(ms_bytes)

    docs: dict[str, tuple[str, dict[str, ET.Element]]] = {}
    _, root_ns, root_objs, build_items = _parse_model_structure(zf.read(root_model))
    docs[root_model] = (root_ns, root_objs)

    def get_obj(doc_path: str, oid: str) -> tuple[str, ET.Element] | None:
        if doc_path not in docs:
            if doc_path not in entries:
                return None
            _, dns, dobjs, _ = _parse_model_structure(zf.read(doc_path))
            docs[doc_path] = (dns, dobjs)
        dns, dobjs = docs[doc_path]
        el = dobjs.get(oid)
        return (dns, el) if el is not None else None

    bodies: list[BodyEntry] = []

    def walk_components(
        doc_path: str,
        oid: str,
        *,
        visited: set[tuple[str, str]],
        leaves: list[tuple[str, str, str]],  # (leaf_doc, leaf_oid, raw_leaf_name)
    ) -> None:
        key = (doc_path, oid)
        if key in visited:
            return
        visited.add(key)
        found = get_obj(doc_path, oid)
        if found is None:
            return
        dns, el = found
        comps_el = el.find(f"./{dns}components")
        comp_children = list(comps_el.findall(f"./{dns}component")) if comps_el is not None else []
        if comp_children:
            for c in comp_children:
                child_oid = c.attrib.get("objectid", "")
                if not child_oid:
                    continue
                next_doc = _component_ext_path(c) or doc_path
                walk_components(
                    next_doc,
                    child_oid,
                    visited=set(visited),
                    leaves=leaves,
                )
            return
        if el.find(f"./{dns}mesh") is not None:
            raw_name = (el.attrib.get("name") or "").strip()
            leaves.append((doc_path, oid, raw_name))

    for item in build_items:
        top_oid = item.attrib.get("objectid", "")
        if not top_oid:
            continue
        found_top = get_obj(root_model, top_oid)
        if found_top is None:
            continue
        top_ns, top_el = found_top
        top_attr_name = (top_el.attrib.get("name") or "").strip()
        top_name = ms_obj_names.get(top_oid) or top_attr_name or f"body_{top_oid}"

        comps_el = top_el.find(f"./{top_ns}components")
        comp_children = list(comps_el.findall(f"./{top_ns}component")) if comps_el is not None else []
        if comp_children:
            leaves: list[tuple[str, str, str]] = []
            for c in comp_children:
                child_oid = c.attrib.get("objectid", "")
                if not child_oid:
                    continue
                next_doc = _component_ext_path(c) or root_model
                walk_components(
                    next_doc,
                    child_oid,
                    visited={(root_model, top_oid)},
                    leaves=leaves,
                )
            printable_leaves = [
                (leaf_doc, leaf_oid, raw_leaf_name)
                for leaf_doc, leaf_oid, raw_leaf_name in leaves
                if is_printable_part_subtype(ms_part_subtypes.get((top_oid, leaf_oid)))
            ]
            single_leaf = len(printable_leaves) == 1
            for leaf_doc, leaf_oid, raw_leaf_name in printable_leaves:
                resolved_name = (
                    ms_part_names.get((top_oid, leaf_oid))
                    or raw_leaf_name
                    or (top_name if single_leaf else "")
                    or f"body_{leaf_oid}"
                )
                bodies.append(
                    BodyEntry(
                        name=resolved_name,
                        build_object_id=top_oid,
                        part_id=leaf_oid,
                        assembly_name=top_name,
                        leaf_doc_path=leaf_doc,
                        is_component=True,
                    )
                )
        elif top_el.find(f"./{top_ns}mesh") is not None:
            bodies.append(
                BodyEntry(
                    name=top_name,
                    build_object_id=top_oid,
                    part_id=None,
                    assembly_name=None,
                    leaf_doc_path=root_model,
                    is_component=False,
                )
            )
    return bodies


def list_3mf_bodies(path: Path) -> list[BodyEntry]:
    """List printable leaf mesh bodies in a .3mf archive with their object/part IDs and names."""
    with zipfile.ZipFile(path, "r") as zf:
        return _collect_bodies_from_zip(zf)


def _parse_int_setting(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, list):
        val = val[0] if val else None
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(str(val).strip())
        if not math.isfinite(num):
            return None
        return int(round(num))
    except (TypeError, ValueError, OverflowError):
        return None


def _parse_pct_setting(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, list):
        val = val[0] if val else None
    if val is None or isinstance(val, bool):
        return None
    m = _PERCENT_RE.match(str(val))
    if not m:
        return None
    try:
        num = float(m.group(1))
        if not math.isfinite(num) or num < 0.0:
            return None
        return min(100, int(round(num)))
    except (ValueError, OverflowError):
        return None


def _normalize_selector_body_names(region: dict[str, Any]) -> tuple[bool, list[str]]:
    """Return (is_body_selector, target_names) for a reinforced_regions entry."""
    selector = region.get("selector") or {}
    if not isinstance(selector, dict) or str(selector.get("type", "")).strip() != "body":
        return False, []
    names: list[str] = []
    raw_name = selector.get("name")
    if isinstance(raw_name, str) and raw_name.strip():
        names.append(raw_name.strip())
    raw_names = selector.get("names")
    if isinstance(raw_names, list):
        for item in raw_names:
            if isinstance(item, str) and item.strip() and item.strip() not in names:
                names.append(item.strip())
    return True, names


def _resolve_region_overrides_with_meta(region: dict[str, Any]) -> tuple[dict[str, str], bool]:
    """Translate one reinforced_regions requirement into (overrides, explicit_solid_pattern)."""
    req = region.get("requirement") or {}
    if not isinstance(req, dict):
        return {}, False
    out: dict[str, str] = {}
    explicit_solid_pattern = False

    loops_candidates: list[int] = []
    if req.get("min_wall_loops") is not None:
        loops = _parse_int_setting(req.get("min_wall_loops"))
        if loops is not None and loops > 0:
            loops_candidates.append(loops)
    if req.get("min_wall_thickness_mm") is not None and not isinstance(req.get("min_wall_thickness_mm"), bool):
        try:
            thick = float(req["min_wall_thickness_mm"])
            if math.isfinite(thick) and thick > 0.0:
                loops_candidates.append(max(1, math.ceil(thick / 0.42 - 1e-9)))
        except (TypeError, ValueError, OverflowError):
            pass
    if loops_candidates:
        out["wall_loops"] = str(max(loops_candidates))

    is_solid = bool(req.get("solid"))
    infill_pct: int | None = None
    if req.get("min_infill_pct") is not None:
        infill_pct = _parse_pct_setting(req.get("min_infill_pct"))
    if is_solid:
        infill_pct = 100
    if infill_pct is not None:
        out["sparse_infill_density"] = f"{infill_pct}%"

    raw_patterns: list[str] = []
    if isinstance(req.get("preferred_infill_patterns"), list):
        raw_patterns.extend(str(p).strip().lower() for p in req["preferred_infill_patterns"] if isinstance(p, str) and p.strip())
    if isinstance(req.get("infill_pattern"), str) and req["infill_pattern"].strip():
        raw_patterns.append(req["infill_pattern"].strip().lower())

    mapped_patterns = [_INFILL_MAP.get(p, p) for p in raw_patterns]
    explicit_solid = next((p for p in mapped_patterns if p in _SOLID_INFILL_PATTERNS), None)

    if is_solid:
        if explicit_solid is not None:
            out["internal_solid_infill_pattern"] = explicit_solid
            explicit_solid_pattern = True
        else:
            out["internal_solid_infill_pattern"] = "rectilinear"
    elif infill_pct == 100:
        if explicit_solid is not None:
            out["internal_solid_infill_pattern"] = explicit_solid
            explicit_solid_pattern = True
    else:
        for pat in raw_patterns:
            if pat in _INFILL_MAP:
                out["sparse_infill_pattern"] = _INFILL_MAP[pat]
                break

    for src_keys, dst_key in (
        (("min_top_shell_layers", "top_shell_layers"), "top_shell_layers"),
        (("min_bottom_shell_layers", "bottom_shell_layers"), "bottom_shell_layers"),
    ):
        vals = [v for k in src_keys if (v := _parse_int_setting(req.get(k))) is not None and v >= 0]
        if vals:
            out[dst_key] = str(max(vals))

    return out, explicit_solid_pattern


def resolve_region_overrides(region: dict[str, Any]) -> dict[str, str]:
    """Translate one ManufacturingIntent reinforced_regions requirement into Orca metadata key/values."""
    out, _ = _resolve_region_overrides_with_meta(region)
    return out


def _merge_stricter_overrides(
    existing: dict[str, str],
    incoming: dict[str, str],
    *,
    existing_explicit_solid: bool = False,
    incoming_explicit_solid: bool = False,
) -> tuple[dict[str, str], bool]:
    """Merge per-body reinforced_region overrides using stricter-wins semantics."""
    merged = dict(existing)
    explicit_solid = existing_explicit_solid
    for k, v in incoming.items():
        if k not in merged:
            merged[k] = v
            if k == "internal_solid_infill_pattern" and incoming_explicit_solid:
                explicit_solid = True
            continue
        if k in ("wall_loops", "top_shell_layers", "bottom_shell_layers"):
            a = _parse_int_setting(merged[k]) or 0
            b = _parse_int_setting(v) or 0
            merged[k] = str(max(a, b))
        elif k == "sparse_infill_density":
            a = _parse_pct_setting(merged[k]) or 0
            b = _parse_pct_setting(v) or 0
            merged[k] = f"{max(a, b)}%"
        elif k == "internal_solid_infill_pattern":
            # Never let a default 'rectilinear' clobber an explicit solid infill pattern (e.g. 'concentric').
            if incoming_explicit_solid or not explicit_solid:
                merged[k] = v
                explicit_solid = explicit_solid or incoming_explicit_solid
        else:
            merged[k] = v
    if _parse_pct_setting(merged.get("sparse_infill_density")) == 100:
        sp_pat = merged.get("sparse_infill_pattern")
        if sp_pat and sp_pat not in _SOLID_INFILL_PATTERNS:
            merged.pop("sparse_infill_pattern", None)
    return merged, explicit_solid


def _clamp_against_global(
    per_body: dict[str, str],
    global_process: dict[str, Any] | None,
) -> dict[str, str]:
    """Ensure minimum-style per-body overrides never downgrade a stronger global process value."""
    if not global_process:
        return dict(per_body)
    out = dict(per_body)
    if "wall_loops" in out:
        g_loops = _parse_int_setting(global_process.get("wall_loops"))
        r_loops = _parse_int_setting(out["wall_loops"])
        if g_loops is not None and r_loops is not None and r_loops < g_loops:
            out["wall_loops"] = str(g_loops)
    g_pct = _parse_pct_setting(global_process.get("sparse_infill_density"))
    if "sparse_infill_density" in out:
        r_pct = _parse_pct_setting(out["sparse_infill_density"])
        if g_pct is not None and r_pct is not None and r_pct < g_pct:
            out["sparse_infill_density"] = f"{g_pct}%"
    eff_pct = _parse_pct_setting(out.get("sparse_infill_density"))
    if eff_pct is None:
        eff_pct = g_pct
    if eff_pct == 100:
        sp_pat = out.get("sparse_infill_pattern")
        if sp_pat and sp_pat not in _SOLID_INFILL_PATTERNS:
            out.pop("sparse_infill_pattern", None)
    for key in ("top_shell_layers", "bottom_shell_layers"):
        if key in out:
            g_val = _parse_int_setting(global_process.get(key))
            r_val = _parse_int_setting(out[key])
            if g_val is not None and r_val is not None and r_val < g_val:
                out[key] = str(g_val)
    return out


def _set_metadata(parent: ET.Element, key: str, value: str) -> None:
    for meta in parent.findall("./metadata"):
        if meta.attrib.get("key") == key:
            meta.attrib["value"] = value
            return
    ET.SubElement(parent, "metadata", {"key": key, "value": value})


def _strip_incompatible_solid_sparse_pattern(parent: ET.Element) -> None:
    """Remove pre-existing non-solid sparse_infill_pattern when upgrading a body/part to 100% infill."""
    for meta in list(parent.findall("./metadata")):
        if meta.attrib.get("key") == "sparse_infill_pattern":
            val = str(meta.attrib.get("value", "")).strip().lower()
            if val and val not in _SOLID_INFILL_PATTERNS:
                parent.remove(meta)


def _ensure_content_types_extensions(ct_bytes: bytes, extensions: dict[str, str]) -> bytes:
    """Ensure [Content_Types].xml declares all required Default Extension entries."""
    ns_map = _extract_xml_namespaces(ct_bytes)
    try:
        root = ET.fromstring(ct_bytes)
    except ET.ParseError:
        return ct_bytes
    ns = _ns_prefix(root)
    existing = {
        str(d.attrib.get("Extension", "")).lower()
        for d in root.findall(f"./{ns}Default")
    }
    added = False
    tag = f"{ns}Default" if ns else "Default"
    for ext, content_type in extensions.items():
        if ext.lower() not in existing:
            ET.SubElement(root, tag, {"Extension": ext.lower(), "ContentType": content_type})
            existing.add(ext.lower())
            added = True
    if not added:
        return ct_bytes
    if "" not in ns_map and ns:
        ns_map[""] = ns.strip("{}")
    return _serialize_xml_preserving_ns(root, ns_map)


def _ensure_content_types_has_config(ct_bytes: bytes) -> bytes:
    return _ensure_content_types_extensions(ct_bytes, {"config": "text/plain"})


def _fmt_num(val: float) -> str:
    """Format a floating-point coordinate or layer height cleanly without trailing noise."""
    rounded = round(float(val), 6)
    if abs(rounded) < 1e-9:
        return "0"
    s = f"{rounded:.6f}".rstrip("0").rstrip(".")
    return s or "0"


def _parse_float_setting(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, list):
        val = val[0] if val else None
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(str(val).strip().rstrip("%"))
        return num if math.isfinite(num) else None
    except (TypeError, ValueError, OverflowError):
        return None


def validate_copies(copies: Any) -> int:
    """Validate and return a positive integer copies count (>= 1)."""
    if copies is None:
        return 1
    if isinstance(copies, bool) or not isinstance(copies, int) or copies < 1:
        raise ValueError(f"copies must be a positive integer >= 1, got {copies!r}.")
    return copies


def stl_to_3mf(
    src: Path,
    dst: Path,
    *,
    center_x: float | None = None,
    center_y: float | None = None,
) -> Path:
    """Package a binary or ASCII STL into a minimal valid .3mf archive for copies/modifiers.

    Mesh vertices stay in CAD-local coordinates so ManufacturingIntent bbox/cylinder selectors match;
    optional center_x/center_y placement is encoded on the <build><item transform>.
    """
    bodies = load_stl_bodies(src)
    if not bodies or not bodies[0].flat_coords:
        raise ValueError(f"No mesh geometry found in {src}")
    flat = bodies[0].flat_coords
    vert_index: dict[tuple[float, float, float], int] = {}
    verts: list[tuple[float, float, float]] = []
    tris: list[tuple[int, int, int]] = []
    n_tris = len(flat) // 9
    for i in range(n_tris):
        base = i * 9
        idx_tri: list[int] = []
        for k in range(3):
            pt = (round(flat[base + k * 3], 6), round(flat[base + k * 3 + 1], 6), round(flat[base + k * 3 + 2], 6))
            vi = vert_index.get(pt)
            if vi is None:
                vi = len(verts)
                vert_index[pt] = vi
                verts.append(pt)
            idx_tri.append(vi)
        if idx_tri[0] != idx_tri[1] and idx_tri[1] != idx_tri[2] and idx_tri[2] != idx_tri[0]:
            tris.append((idx_tri[0], idx_tri[1], idx_tri[2]))

    tx, ty, tz = 0.0, 0.0, 0.0
    if verts and (center_x is not None or center_y is not None):
        xs = [v[0] for v in verts]
        ys = [v[1] for v in verts]
        zs = [v[2] for v in verts]
        if center_x is not None:
            tx = center_x - (min(xs) + max(xs)) / 2.0
        if center_y is not None:
            ty = center_y - (min(ys) + max(ys)) / 2.0
        tz = -min(zs)
    transform_str = f"1 0 0 0 1 0 0 0 1 {_fmt_num(tx)} {_fmt_num(ty)} {_fmt_num(tz)}"

    safe_name = src.stem
    v_lines = "\n".join(
        f'          <vertex x="{_fmt_num(x)}" y="{_fmt_num(y)}" z="{_fmt_num(z)}" />'
        for x, y, z in verts
    )
    t_lines = "\n".join(
        f'          <triangle v1="{a}" v2="{b}" v3="{c}" />'
        for a, b, c in tris
    )
    model_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">\n'
        "  <resources>\n"
        f'    <object id="1" name={quoteattr(safe_name)} type="model">\n'
        "      <mesh>\n"
        "        <vertices>\n"
        f"{v_lines}\n"
        "        </vertices>\n"
        "        <triangles>\n"
        f"{t_lines}\n"
        "        </triangles>\n"
        "      </mesh>\n"
        "    </object>\n"
        "  </resources>\n"
        "  <build>\n"
        f'    <item objectid="1" transform="{transform_str}" />\n'
        "  </build>\n"
        "</model>\n"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
        '  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml" />\n'
        '  <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml" />\n'
        "</Types>\n"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
        '  <Relationship Target="/3D/3dmodel.model" Id="rel0" '
        'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel" />\n'
        "</Relationships>\n"
    )
    dst.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zo:
        zo.writestr(CONTENT_TYPES_PATH, content_types)
        zo.writestr("_rels/.rels", rels)
        zo.writestr("3D/3dmodel.model", model_xml)
    return dst


def _compute_build_object_bboxes(
    zf: zipfile.ZipFile,
    root_model: str,
    *,
    kept_top_oids: set[str] | None = None,
    excluded_parts_by_top: dict[str, set[tuple[str, str]]] | None = None,
    include_only_parts_by_top: dict[str, set[tuple[str, str]]] | None = None,
) -> tuple[list[str], dict[str, dict[str, float]], dict[str, dict[str, float]]]:
    """Return (ordered_unique_build_oids, world_bboxes, local_bboxes) for build items in a .3mf archive.

    *world_bboxes* include the top-level <build><item transform> (used for plate layout/copies).
    *local_bboxes* apply only internal <component> transforms without <build><item transform>
    (matching ManufacturingIntent's untransformed CAD coordinate frame).
    """
    entries = set(zf.namelist())
    if root_model not in entries:
        return [], {}, {}
    ms_bytes = zf.read(MODEL_SETTINGS_PATH) if MODEL_SETTINGS_PATH in entries else None
    _, _, ms_part_subtypes = parse_model_settings_metadata(ms_bytes)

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
        out: list[tuple[str, dict[str, Any], tuple[float, ...] | None]],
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
            out.append((doc_path, obj, xform))

    def _merge_bb(prev: dict[str, float] | None, cur: dict[str, float]) -> dict[str, float]:
        if prev is None:
            return cur
        return {
            "x_min": min(prev["x_min"], cur["x_min"]),
            "x_max": max(prev["x_max"], cur["x_max"]),
            "y_min": min(prev["y_min"], cur["y_min"]),
            "y_max": max(prev["y_max"], cur["y_max"]),
            "z_min": min(prev["z_min"], cur["z_min"]),
            "z_max": max(prev["z_max"], cur["z_max"]),
        }

    ordered_oids: list[str] = []
    world_bboxes: dict[str, dict[str, float]] = {}
    local_bboxes: dict[str, dict[str, float]] = {}

    for top_oid, item_xform in build_items:
        if not top_oid:
            continue
        if kept_top_oids is not None and top_oid not in kept_top_oids:
            continue
        if top_oid not in ordered_oids:
            ordered_oids.append(top_oid)
        top_obj = get_obj(root_model, top_oid)
        if top_obj is None:
            continue
        excl_leaves = (excluded_parts_by_top or {}).get(top_oid, set())
        incl_leaves = (include_only_parts_by_top or {}).get(top_oid)

        local_leaves: list[tuple[str, dict[str, Any], tuple[float, ...] | None]] = []
        if top_obj["components"]:
            for child_id, ext_path, child_xform in top_obj["components"]:
                next_doc = ext_path or root_model
                collect_leaves(
                    next_doc,
                    child_id,
                    child_xform,
                    {(root_model, top_oid)},
                    local_leaves,
                )
            local_leaves = [
                (ldoc, lobj, lxform)
                for ldoc, lobj, lxform in local_leaves
                if is_printable_part_subtype(ms_part_subtypes.get((top_oid, lobj["id"])))
                and (ldoc, lobj["id"]) not in excl_leaves
                and (incl_leaves is None or (ldoc, lobj["id"]) in incl_leaves)
            ]
        elif top_obj["verts"] and top_obj["tris"] and incl_leaves is None:
            local_leaves = [(root_model, top_obj, None)]

        lxs: list[float] = []
        lys: list[float] = []
        lzs: list[float] = []
        wxs: list[float] = []
        wys: list[float] = []
        wzs: list[float] = []
        for _, lobj, lxform in local_leaves:
            wxform = _compose_matrix(lxform, item_xform)
            for vx, vy, vz in lobj["verts"]:
                lx, ly, lz = _apply_matrix_3mf(vx, vy, vz, lxform)
                lxs.append(lx)
                lys.append(ly)
                lzs.append(lz)
                wx, wy, wz = _apply_matrix_3mf(vx, vy, vz, wxform)
                wxs.append(wx)
                wys.append(wy)
                wzs.append(wz)
        if lxs:
            local_bboxes[top_oid] = _merge_bb(
                local_bboxes.get(top_oid),
                {
                    "x_min": min(lxs),
                    "x_max": max(lxs),
                    "y_min": min(lys),
                    "y_max": max(lys),
                    "z_min": min(lzs),
                    "z_max": max(lzs),
                },
            )
            world_bboxes[top_oid] = _merge_bb(
                world_bboxes.get(top_oid),
                {
                    "x_min": min(wxs),
                    "x_max": max(wxs),
                    "y_min": min(wys),
                    "y_max": max(wys),
                    "z_min": min(wzs),
                    "z_max": max(wzs),
                },
            )

    return ordered_oids, world_bboxes, local_bboxes


def _parse_layer_config_ranges(
    xml_bytes: bytes | None,
) -> dict[int, list[tuple[float, float, dict[str, str]]]]:
    """Parse Metadata/layer_config_ranges.xml into 1-based object_idx -> [(min_z, max_z, options)]."""
    if not xml_bytes:
        return {}
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return {}
    out: dict[int, list[tuple[float, float, dict[str, str]]]] = {}
    for obj_el in root.findall("./object"):
        oid = _parse_int_setting(obj_el.attrib.get("id"))
        if oid is None or oid <= 0:
            continue
        ranges: list[tuple[float, float, dict[str, str]]] = []
        for r_el in obj_el.findall("./range"):
            lo = _parse_float_setting(r_el.attrib.get("min_z"))
            hi = _parse_float_setting(r_el.attrib.get("max_z"))
            if lo is None or hi is None or hi <= lo + _Z_RANGE_EPS:
                continue
            opts: dict[str, str] = {}
            for opt_el in r_el.findall("./option"):
                key = str(opt_el.attrib.get("opt_key", "")).strip()
                if key:
                    opts[key] = (opt_el.text or "").strip()
            if opts:
                ranges.append((lo, hi, opts))
        if ranges:
            out[oid] = ranges
    return out


def _serialize_layer_config_ranges(
    ranges_by_idx: dict[int, list[tuple[float, float, dict[str, str]]]],
    *,
    default_layer_height: float,
) -> bytes:
    """Serialize 1-based object height ranges into OrcaSlicer Metadata/layer_config_ranges.xml.

    Always includes <option opt_key="layer_height"> inside every <range> because OrcaSlicer's
    layer_height_profile_from_ranges() unconditionally dereferences option("layer_height").
    """
    root = ET.Element("objects")
    lh_str = _fmt_num(default_layer_height)
    for obj_idx in sorted(ranges_by_idx):
        items = [
            (lo, hi, opts)
            for lo, hi, opts in sorted(ranges_by_idx[obj_idx], key=lambda x: (x[0], x[1]))
            if hi > lo + _Z_RANGE_EPS and opts
        ]
        if not items:
            continue
        obj_el = ET.SubElement(root, "object", {"id": str(obj_idx)})
        for lo, hi, opts in items:
            r_el = ET.SubElement(
                obj_el,
                "range",
                {"min_z": _fmt_num(lo), "max_z": _fmt_num(hi)},
            )
            ordered_keys = ["layer_height"] + sorted(k for k in opts if k != "layer_height")
            for k in ordered_keys:
                val = opts.get(k, lh_str) if k == "layer_height" else opts[k]
                opt_el = ET.SubElement(r_el, "option", {"opt_key": k})
                opt_el.text = str(val)
    if hasattr(ET, "indent"):
        ET.indent(root, space="  ")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"


def _subtract_z_intervals(
    lo: float,
    hi: float,
    blocked: list[tuple[float, float]],
) -> list[tuple[float, float]]:
    """Subtract blocked [a, b] intervals from [lo, hi], returning sorted surviving pieces."""
    if hi <= lo + _Z_RANGE_EPS:
        return []
    pieces = [(lo, hi)]
    for blo, bhi in blocked:
        if bhi <= blo + _Z_RANGE_EPS:
            continue
        nxt: list[tuple[float, float]] = []
        for plo, phi in pieces:
            if bhi <= plo + _Z_RANGE_EPS or blo >= phi - _Z_RANGE_EPS:
                nxt.append((plo, phi))
            else:
                if blo > plo + _Z_RANGE_EPS:
                    nxt.append((plo, blo))
                if bhi < phi - _Z_RANGE_EPS:
                    nxt.append((bhi, phi))
        pieces = nxt
        if not pieces:
            break
    return pieces


def _extract_selector_z_band(
    selector: dict[str, Any],
) -> tuple[str, tuple[float, float] | None, tuple[float, float, float, float] | None]:
    """Extract (selector_type, (z_lo, z_hi), optional_xy_bounds) from a ManufacturingIntent Selector."""
    stype = str(selector.get("type") or "").strip()
    if stype == "bbox":
        mn = selector.get("min_mm")
        mx = selector.get("max_mm")
        if (
            isinstance(mn, (list, tuple))
            and isinstance(mx, (list, tuple))
            and len(mn) == 3
            and len(mx) == 3
        ):
            try:
                x0, y0, z0 = float(mn[0]), float(mn[1]), float(mn[2])
                x1, y1, z1 = float(mx[0]), float(mx[1]), float(mx[2])
                if all(math.isfinite(v) for v in (x0, y0, z0, x1, y1, z1)):
                    return stype, (min(z0, z1), max(z0, z1)), (min(x0, x1), max(x0, x1), min(y0, y1), max(y0, y1))
            except (TypeError, ValueError):
                pass
        return stype, None, None
    if stype == "cylinder":
        origin = selector.get("origin_mm")
        axis = selector.get("axis")
        length = _parse_float_setting(selector.get("length_mm"))
        radius = _parse_float_setting(selector.get("radius_mm"))
        margin = _parse_float_setting(selector.get("margin_mm")) or 0.0
        if (
            isinstance(origin, (list, tuple))
            and isinstance(axis, (list, tuple))
            and len(origin) == 3
            and len(axis) == 3
            and length is not None
            and length > 0.0
            and radius is not None
            and radius > 0.0
        ):
            try:
                ox, oy, oz = float(origin[0]), float(origin[1]), float(origin[2])
                ax, ay, az = float(axis[0]), float(axis[1]), float(axis[2])
                amag = math.sqrt(ax * ax + ay * ay + az * az)
                if amag > 1e-9 and abs(az / amag) >= 0.99:
                    ez = oz + (az / amag) * length
                    z_lo, z_hi = min(oz, ez) - margin, max(oz, ez) + margin
                    r_eff = radius + margin
                    return stype, (z_lo, z_hi), (ox - r_eff, ox + r_eff, oy - r_eff, oy + r_eff)
            except (TypeError, ValueError):
                pass
        return stype, None, None
    return stype, None, None


def _bbox_covers_object_xy(
    xy: tuple[float, float, float, float] | None,
    obj_bb: dict[str, float] | None,
    *,
    tol_mm: float = 0.5,
) -> bool:
    """Return True if selector XY bounds span >=95% of the object's XY footprint."""
    if xy is None or obj_bb is None:
        return False
    sx0, sx1, sy0, sy1 = xy
    ox0, ox1 = obj_bb["x_min"], obj_bb["x_max"]
    oy0, oy1 = obj_bb["y_min"], obj_bb["y_max"]
    odx = max(ox1 - ox0, 1e-6)
    ody = max(oy1 - oy0, 1e-6)
    ix = max(0.0, min(sx1, ox1) - max(sx0, ox0))
    iy = max(0.0, min(sy1, oy1) - max(sy0, oy0))
    return (ix + tol_mm >= 0.95 * odx) and (iy + tol_mm >= 0.95 * ody)


def _bbox_intersects_object_xy(
    xy: tuple[float, float, float, float] | None,
    obj_bb: dict[str, float] | None,
    *,
    tol_mm: float = 1e-3,
) -> bool:
    if xy is None or obj_bb is None:
        return False
    sx0, sx1, sy0, sy1 = xy
    ox0, ox1 = obj_bb["x_min"], obj_bb["x_max"]
    oy0, oy1 = obj_bb["y_min"], obj_bb["y_max"]
    # Require positive interior overlap for non-degenerate selectors so touching boundaries don't cross-match.
    ix = min(sx1, ox1) - max(sx0, ox0)
    iy = min(sy1, oy1) - max(sy0, oy0)
    x_ok = (ix > tol_mm) if (sx1 - sx0) > tol_mm else (sx1 >= ox0 - tol_mm and sx0 <= ox1 + tol_mm)
    y_ok = (iy > tol_mm) if (sy1 - sy0) > tol_mm else (sy1 >= oy0 - tol_mm and sy0 <= oy1 + tol_mm)
    return x_ok and y_ok


def _merge_disjoint_height_ranges(
    existing_ranges: list[tuple[float, float, dict[str, str]]],
    spec_entries: list[dict[str, Any]],
    *,
    global_lh: float,
    global_process: dict[str, Any] | None,
) -> list[tuple[float, float, dict[str, str]]]:
    """Resolve overlapping pre-existing and feature height ranges into sorted disjoint intervals."""
    if not existing_ranges and not spec_entries:
        return []
    pts_raw: list[float] = []
    for lo, hi, _ in existing_ranges:
        pts_raw.extend((lo, hi))
    for sp in spec_entries:
        pts_raw.extend((sp["lo"], sp["hi"]))
    pts_raw.sort()
    pts: list[float] = []
    for z in pts_raw:
        if not pts or z - pts[-1] > _Z_RANGE_EPS:
            pts.append(z)
    if len(pts) < 2:
        return []

    strength_rank = {"forbid": 4, "must": 3, "prefer": 2, "avoid": 1, "existing": 0}
    elementary: list[tuple[float, float, dict[str, str]]] = []
    for i in range(len(pts) - 1):
        seg_lo, seg_hi = pts[i], pts[i + 1]
        if seg_hi - seg_lo <= _Z_RANGE_EPS:
            continue
        mid = 0.5 * (seg_lo + seg_hi)
        merged: dict[str, str] = {}
        key_priority: dict[str, int] = {}
        explicit_solid = False

        # Start from pre-existing ranges (lowest priority so intent merges cleanly, while preserved otherwise)
        for lo, hi, opts in existing_ranges:
            if lo - _Z_RANGE_EPS <= mid <= hi + _Z_RANGE_EPS:
                for k, v in opts.items():
                    merged[k] = v
                    key_priority[k] = 0

        # Apply feature spec entries
        for sp in spec_entries:
            if not (sp["lo"] - _Z_RANGE_EPS <= mid <= sp["hi"] + _Z_RANGE_EPS):
                continue
            prio = strength_rank.get(sp.get("strength", "prefer"), 2)
            for k, v in sp["options"].items():
                if k not in merged:
                    merged[k] = v
                    key_priority[k] = prio
                    if k == "internal_solid_infill_pattern" and sp.get("explicit_solid"):
                        explicit_solid = True
                    continue
                cur_prio = key_priority.get(k, 0)
                if k == "layer_height":
                    if prio > cur_prio:
                        merged[k] = v
                        key_priority[k] = prio
                    elif prio == cur_prio:
                        a = _parse_float_setting(merged[k]) or global_lh
                        b = _parse_float_setting(v) or global_lh
                        merged[k] = _fmt_num(min(a, b))
                elif k in ("wall_loops", "top_shell_layers", "bottom_shell_layers"):
                    a = _parse_int_setting(merged[k]) or 0
                    b = _parse_int_setting(v) or 0
                    merged[k] = str(max(a, b))
                    key_priority[k] = max(cur_prio, prio)
                elif k == "sparse_infill_density":
                    a = _parse_pct_setting(merged[k]) or 0
                    b = _parse_pct_setting(v) or 0
                    merged[k] = f"{max(a, b)}%"
                    key_priority[k] = max(cur_prio, prio)
                elif k in ("outer_wall_speed", "inner_wall_speed", "sparse_infill_speed"):
                    a = _parse_float_setting(merged[k])
                    b = _parse_float_setting(v)
                    if a is not None and b is not None:
                        merged[k] = _fmt_num(min(a, b))
                    else:
                        merged[k] = v
                    key_priority[k] = max(cur_prio, prio)
                elif k == "internal_solid_infill_pattern":
                    if sp.get("explicit_solid") or not explicit_solid:
                        merged[k] = v
                        explicit_solid = explicit_solid or bool(sp.get("explicit_solid"))
                        key_priority[k] = max(cur_prio, prio)
                elif prio >= cur_prio:
                    merged[k] = v
                    key_priority[k] = prio

        if not merged:
            continue
        merged = _clamp_against_global(merged, global_process)
        has_explicit_pin = any(
            sp.get("strength") == "forbid"
            and (sp["lo"] - _Z_RANGE_EPS <= mid <= sp["hi"] + _Z_RANGE_EPS)
            for sp in spec_entries
        )
        has_existing = any(
            lo - _Z_RANGE_EPS <= mid <= hi + _Z_RANGE_EPS
            for lo, hi, _ in existing_ranges
        )
        if "layer_height" not in merged:
            merged["layer_height"] = _fmt_num(global_lh)
        # Drop pure no-op ranges that only restate global layer_height when there were no other keys
        # (unless an explicit forbid pin was requested or a pre-existing range had it).
        if (
            len(merged) == 1
            and "layer_height" in merged
            and not has_explicit_pin
            and not has_existing
            and abs((_parse_float_setting(merged["layer_height"]) or global_lh) - global_lh) <= 1e-4
        ):
            continue
        elementary.append((seg_lo, seg_hi, merged))

    # Merge contiguous intervals with identical options
    collapsed: list[tuple[float, float, dict[str, str]]] = []
    for lo, hi, opts in elementary:
        if collapsed and abs(collapsed[-1][1] - lo) <= _Z_RANGE_EPS and collapsed[-1][2] == opts:
            collapsed[-1] = (collapsed[-1][0], hi, opts)
        else:
            collapsed.append((lo, hi, opts))
    return collapsed


def _resolve_feature_constraints(
    features: list[dict[str, Any]],
    *,
    kept_bodies: list[BodyEntry],
    kept_top_oids_ordered: list[str],
    obj_bboxes: dict[str, dict[str, float]],
    world_obj_bboxes: dict[str, dict[str, float]] | None = None,
    excluded_obj_bboxes: dict[str, dict[str, float]] | None = None,
    excluded_world_obj_bboxes: dict[str, dict[str, float]] | None = None,
    existing_ranges_by_orig_oid: dict[str, list[tuple[float, float, dict[str, str]]]] | None = None,
    global_process: dict[str, Any] | None,
    machine_cfg: dict[str, Any] | None,
    design_layer_height_mm: float | None,
    layer_height_hints: dict[str, float] | None,
    caller_overridden_keys: set[str],
    override_intent: bool,
    global_spiral_override: bool,
    object_overrides: dict[str, dict[str, str]],
    object_explicit_solid: dict[str, bool],
    part_overrides: dict[tuple[str, str], dict[str, str]],
    part_explicit_solid: dict[tuple[str, str], bool],
    notes: list[str],
) -> tuple[
    dict[str, list[dict[str, Any]]],  # top_oid -> list of range spec dicts
    list[dict[str, Any]],  # applied_height_ranges
    list[dict[str, Any]],  # satisfied_constraints
    list[dict[str, Any]],  # unapplied_constraints
]:
    """Resolve ManufacturingIntent.features[*].constraints into height-range/body modifiers + advisories."""
    proc = global_process or {}
    mach = machine_cfg or {}
    lh_hints = layer_height_hints or {}

    global_lh = _parse_float_setting(proc.get("layer_height")) or 0.2
    cad_base_lh = design_layer_height_mm or lh_hints.get("target") or global_lh
    min_lh = _parse_float_setting(mach.get("min_layer_height")) or 0.08
    max_lh = _parse_float_setting(mach.get("max_layer_height")) or 0.28
    global_support_on = str(proc.get("enable_support", "0")).strip().lower() in ("1", "true", "yes", "enabled")
    global_wall_seq = str(proc.get("wall_sequence", "inner wall/outer wall")).strip().lower()
    global_ironing = str(proc.get("ironing_type", "no ironing")).strip().lower()
    global_precise = str(proc.get("precise_outer_wall", "0")).strip().lower() in ("1", "true", "yes", "enabled")
    global_walls = _parse_int_setting(proc.get("wall_loops")) or 2
    global_outer_spd = _parse_float_setting(proc.get("outer_wall_speed")) or 200.0
    global_inner_spd = _parse_float_setting(proc.get("inner_wall_speed")) or 300.0

    kept_by_name: dict[str, list[BodyEntry]] = {}
    kept_by_asm: dict[str, list[BodyEntry]] = {}
    for b in kept_bodies:
        kept_by_name.setdefault(b.name, []).append(b)
        if b.assembly_name:
            kept_by_asm.setdefault(b.assembly_name, []).append(b)

    range_specs_by_oid: dict[str, list[dict[str, Any]]] = {}
    forbid_fine_by_oid: dict[str, list[tuple[float, float, str, str, str, str]]] = {}
    fine_reqs_by_oid: dict[str, list[dict[str, Any]]] = {}
    applied_height_ranges: list[dict[str, Any]] = []
    satisfied_constraints: list[dict[str, Any]] = []
    unapplied_constraints: list[dict[str, Any]] = []

    bodies_per_top_oid: dict[str, set[str]] = {}
    for b in kept_bodies:
        bodies_per_top_oid.setdefault(b.build_object_id, set()).add(b.name)

    def _record_unapplied(
        feat: dict[str, Any],
        cons: dict[str, Any],
        sel_type: str,
        unapplied_reason: str,
        suggestion: str = "Inspect in OrcaSlicer GUI (open_in_slicer) to apply manual modifiers/painting if needed.",
    ) -> None:
        fid = str(feat.get("id") or feat.get("label") or "feature")
        flabel = str(feat.get("label") or fid)
        fkind = str(feat.get("kind") or "")
        rule = str(cons.get("rule") or "")
        strength = str(cons.get("strength") or "prefer")
        rec = {
            "feature_id": fid,
            "feature_label": flabel,
            "feature_kind": fkind,
            "rule": rule,
            "strength": strength,
            "value": cons.get("value"),
            "selector_type": sel_type,
            "reason": str(cons.get("reason") or ""),
            "unapplied_reason": unapplied_reason,
            "suggestion": suggestion,
        }
        unapplied_constraints.append(rec)
        notes.append(
            f"Warning: ManufacturingIntent feature '{flabel}' constraint {rule} ({strength}) "
            f"could not be auto-applied: {unapplied_reason}"
        )

    def _record_satisfied(feat: dict[str, Any], cons: dict[str, Any], sel_type: str, detail: str) -> None:
        fid = str(feat.get("id") or feat.get("label") or "feature")
        flabel = str(feat.get("label") or fid)
        satisfied_constraints.append({
            "feature_id": fid,
            "feature_label": flabel,
            "rule": str(cons.get("rule") or ""),
            "strength": str(cons.get("strength") or "prefer"),
            "selector_type": sel_type,
            "detail": detail,
        })
        notes.append(f"Respected feature '{flabel}' constraint {cons.get('rule')} ({cons.get('strength', 'prefer')}): {detail}")

    def _local_z_band(oid: str, z_band: tuple[float, float]) -> tuple[float, float] | None:
        bb = obj_bboxes.get(oid)
        z_lo, z_hi = z_band
        if bb is not None:
            z_off = bb["z_min"]
            z_max_local = max(0.0, bb["z_max"] - z_off)
            lo = max(0.0, z_lo - z_off)
            hi = min(z_max_local, z_hi - z_off) if z_max_local > _Z_RANGE_EPS else max(0.0, z_hi - z_off)
        else:
            lo, hi = max(0.0, z_lo), max(0.0, z_hi)
        if hi <= lo + _Z_RANGE_EPS:
            return None
        return (round(lo, 4), round(hi, 4))

    def _target_oids_for_selector(
        selector: dict[str, Any],
        xy: tuple[float, float, float, float] | None,
    ) -> tuple[list[str], bool]:
        """Return (matching_kept_oids, matched_only_excluded_geometry)."""
        stype = str(selector.get("type") or "").strip()
        if stype == "body":
            name = str(selector.get("name") or "").strip()
            matched = kept_by_name.get(name) or kept_by_asm.get(name) or []
            return list(dict.fromkeys(b.build_object_id for b in matched)), False
        if stype in ("bbox", "cylinder") and xy is not None:
            # First match in CAD-local coordinates (ManufacturingIntent's native frame): kept first, then excluded.
            local_hits = [
                oid for oid in kept_top_oids_ordered
                if _bbox_intersects_object_xy(xy, obj_bboxes.get(oid))
            ]
            if local_hits:
                return local_hits, False
            if any(_bbox_intersects_object_xy(xy, bb) for bb in (excluded_obj_bboxes or {}).values()):
                return [], True
            # Fallback to world coordinates only when CAD-local coordinates matched neither kept nor excluded geometry.
            if world_obj_bboxes is not None:
                world_hits = [
                    oid for oid in kept_top_oids_ordered
                    if _bbox_intersects_object_xy(xy, world_obj_bboxes.get(oid))
                ]
                if world_hits:
                    return world_hits, False
            if any(_bbox_intersects_object_xy(xy, bb) for bb in (excluded_world_obj_bboxes or {}).values()):
                return [], True
            return [], False
        return list(kept_top_oids_ordered), False

    # First pass: collect constraints (separating fine_layers forbid vs prefer/must so forbid always clips)
    for feat in features:
        if not isinstance(feat, dict):
            continue
        fid = str(feat.get("id") or feat.get("label") or "feature")
        flabel = str(feat.get("label") or fid)
        selector = feat.get("selector") if isinstance(feat.get("selector"), dict) else {}
        sel_type, z_band, xy_bounds = _extract_selector_z_band(selector)
        constraints = [c for c in (feat.get("constraints") or []) if isinstance(c, dict)]
        if not constraints:
            continue

        target_oids, matched_only_excluded = _target_oids_for_selector(selector, xy_bounds)
        if not target_oids and matched_only_excluded:
            notes.append(f"Skipped feature '{flabel}' constraints for excluded geometry.")
            continue

        for cons in constraints:
            rule = str(cons.get("rule") or "").strip()
            strength = str(cons.get("strength") or "prefer").strip().lower()
            val = cons.get("value")

            # 1. fine_layers (height-range layer_height modifier or forbid zone)
            if rule == "fine_layers":
                if override_intent and "layer_height" in caller_overridden_keys:
                    notes.append(
                        f"Warning: override_intent=True skipped feature '{flabel}' fine_layers ({strength}) "
                        "due to explicit caller layer_height override."
                    )
                    continue

                if strength in ("forbid", "avoid"):
                    if sel_type == "whole_part" and target_oids:
                        matched_any = False
                        for oid in target_oids:
                            bb = obj_bboxes.get(oid)
                            if bb and (bb["z_max"] - bb["z_min"]) > _Z_RANGE_EPS:
                                forbid_fine_by_oid.setdefault(oid, []).append(
                                    (0.0, round(bb["z_max"] - bb["z_min"], 4), fid, flabel, strength, sel_type)
                                )
                                matched_any = True
                        if matched_any:
                            continue
                    if z_band is not None and target_oids:
                        matched_any = False
                        for oid in target_oids:
                            loc_z = _local_z_band(oid, z_band)
                            if loc_z is not None:
                                forbid_fine_by_oid.setdefault(oid, []).append(
                                    (loc_z[0], loc_z[1], fid, flabel, strength, sel_type)
                                )
                                matched_any = True
                        if matched_any:
                            continue
                    if sel_type == "body" and target_oids:
                        matched_any = False
                        for oid in target_oids:
                            bb = obj_bboxes.get(oid)
                            if bb and (bb["z_max"] - bb["z_min"]) > _Z_RANGE_EPS:
                                if len(bodies_per_top_oid.get(oid, set())) > 1:
                                    notes.append(
                                        f"Warning: feature '{flabel}' fine_layers ({strength}) targets body "
                                        f"{selector.get('name')!r} inside a multi-part assembly; height-range "
                                        "layer_height applies across the entire assembly object."
                                    )
                                forbid_fine_by_oid.setdefault(oid, []).append(
                                    (0.0, round(bb["z_max"] - bb["z_min"], 4), fid, flabel, strength, sel_type)
                                )
                                matched_any = True
                        if matched_any:
                            continue
                    _record_unapplied(
                        feat,
                        cons,
                        sel_type,
                        f"selector type {sel_type!r} did not resolve to a valid Z range on kept geometry.",
                    )
                    continue

                # fine_layers must / prefer
                req_lh = _parse_float_setting(val)
                if req_lh is None or req_lh <= 0.0:
                    req_lh = lh_hints.get("min") or round(max(min_lh, global_lh * 0.5), 2)
                clamped_lh = min(max(req_lh, min_lh), max_lh)
                if abs(clamped_lh - req_lh) > 1e-4:
                    notes.append(
                        f"Clamped feature '{flabel}' fine_layers from {_fmt_num(req_lh)} mm to "
                        f"{_fmt_num(clamped_lh)} mm (machine bounds {_fmt_num(min_lh)}-{_fmt_num(max_lh)} mm)."
                    )
                if z_band is not None and target_oids:
                    matched_any = False
                    for oid in target_oids:
                        loc_z = _local_z_band(oid, z_band)
                        if loc_z is not None:
                            fine_reqs_by_oid.setdefault(oid, []).append({
                                "lo": loc_z[0],
                                "hi": loc_z[1],
                                "layer_height": clamped_lh,
                                "strength": strength,
                                "feature_id": fid,
                                "feature_label": flabel,
                                "feat": feat,
                                "cons": cons,
                                "sel_type": sel_type,
                            })
                            matched_any = True
                    if matched_any:
                        continue
                elif sel_type == "body" and target_oids:
                    matched_any = False
                    for oid in target_oids:
                        bb = obj_bboxes.get(oid)
                        if bb and (bb["z_max"] - bb["z_min"]) > _Z_RANGE_EPS:
                            if len(bodies_per_top_oid.get(oid, set())) > 1:
                                notes.append(
                                    f"Warning: feature '{flabel}' fine_layers ({strength}) targets body "
                                    f"{selector.get('name')!r} inside a multi-part assembly; height-range "
                                    "layer_height applies across the entire assembly object."
                                )
                            fine_reqs_by_oid.setdefault(oid, []).append({
                                "lo": 0.0,
                                "hi": round(bb["z_max"] - bb["z_min"], 4),
                                "layer_height": clamped_lh,
                                "strength": strength,
                                "feature_id": fid,
                                "feature_label": flabel,
                                "feat": feat,
                                "cons": cons,
                                "sel_type": sel_type,
                            })
                            matched_any = True
                    if matched_any:
                        continue
                elif sel_type == "whole_part" and target_oids:
                    if abs(global_lh - clamped_lh) <= 1e-4:
                        _record_satisfied(feat, cons, sel_type, f"global layer_height is already {_fmt_num(global_lh)} mm.")
                        continue
                    matched_any = False
                    for oid in target_oids:
                        bb = obj_bboxes.get(oid)
                        if bb and (bb["z_max"] - bb["z_min"]) > _Z_RANGE_EPS:
                            fine_reqs_by_oid.setdefault(oid, []).append({
                                "lo": 0.0,
                                "hi": round(bb["z_max"] - bb["z_min"], 4),
                                "layer_height": clamped_lh,
                                "strength": strength,
                                "feature_id": fid,
                                "feature_label": flabel,
                                "feat": feat,
                                "cons": cons,
                                "sel_type": sel_type,
                            })
                            matched_any = True
                    if matched_any:
                        continue
                _record_unapplied(
                    feat,
                    cons,
                    sel_type,
                    f"selector type {sel_type!r} did not resolve to a valid height-range on kept geometry.",
                )
                continue

            # 2. no_supports / require_supports
            if rule == "no_supports":
                if not global_support_on:
                    _record_satisfied(feat, cons, sel_type, "satisfied globally (enable_support=0).")
                else:
                    _record_unapplied(
                        feat,
                        cons,
                        sel_type,
                        "global supports are enabled and headless CLI cannot paint local support blockers.",
                        suggestion="Open in OrcaSlicer GUI (open_in_slicer) to paint a support blocker over this feature, or set enable_support=0 if self-supporting.",
                    )
                continue

            if rule == "require_supports":
                if global_support_on:
                    _record_satisfied(feat, cons, sel_type, "global supports are enabled (enable_support=1).")
                else:
                    _record_unapplied(
                        feat,
                        cons,
                        sel_type,
                        "global supports are disabled and headless CLI cannot paint local support enforcers.",
                        suggestion="Enable supports (enable_support=1) or paint a support enforcer in OrcaSlicer GUI (open_in_slicer).",
                    )
                continue

            # 3. Spatial seam rules (never auto-applicable headlessly)
            if rule in ("no_seam", "seam_here"):
                _record_unapplied(
                    feat,
                    cons,
                    sel_type,
                    f"spatial seam placement ({rule}) requires manual seam painting and is not supported in headless CLI.",
                    suggestion="Use open_in_slicer to paint seam blocker/enforcer on this feature in OrcaSlicer GUI.",
                )
                continue

            # 4. Rules that can map to either body model_settings.config OR full-XY height ranges
            body_or_range_opts: dict[str, str] | None = None
            is_explicit_solid = False

            if rule == "solid_region":
                if strength in ("forbid", "avoid"):
                    _record_unapplied(feat, cons, sel_type, "negative solid_region constraint has no direct slicer modifier.")
                    continue
                if global_spiral_override:
                    notes.append(f"Warning: override_intent=True enabled spiral_mode='1'; skipped feature '{flabel}' solid_region.")
                    continue
                body_or_range_opts = {"sparse_infill_density": "100%", "internal_solid_infill_pattern": "rectilinear"}
            elif rule == "extra_perimeters":
                if strength in ("forbid", "avoid"):
                    _record_unapplied(feat, cons, sel_type, "negative extra_perimeters constraint has no direct slicer modifier.")
                    continue
                if global_spiral_override:
                    notes.append(f"Warning: override_intent=True enabled spiral_mode='1'; skipped feature '{flabel}' extra_perimeters.")
                    continue
                req_n = _parse_int_setting(val)
                delta = req_n if (req_n is not None and req_n > 0) else 2
                target_loops = global_walls + delta
                body_or_range_opts = {"wall_loops": str(target_loops)}
            elif rule == "slow_speed":
                if strength in ("forbid", "avoid"):
                    _record_unapplied(feat, cons, sel_type, "negative slow_speed constraint has no direct slicer modifier.")
                    continue
                spd_val = _parse_float_setting(val)
                if spd_val is not None and spd_val > 0.0:
                    if spd_val <= 1.0:
                        out_spd = max(15.0, round(global_outer_spd * spd_val, 1))
                        in_spd = max(20.0, round(global_inner_spd * spd_val, 1))
                    else:
                        out_spd = spd_val
                        in_spd = spd_val
                    body_or_range_opts = {
                        "outer_wall_speed": _fmt_num(out_spd),
                        "inner_wall_speed": _fmt_num(in_spd),
                    }
                else:
                    _record_unapplied(
                        feat,
                        cons,
                        sel_type,
                        "slow_speed has no numeric speed/factor value to translate safely into slicer overrides.",
                    )
                    continue
            elif rule == "bridging_flow":
                bf = _parse_float_setting(val)
                if bf is not None and 0.5 <= bf <= 1.5:
                    body_or_range_opts = {"bridge_flow": _fmt_num(bf)}
                else:
                    _record_unapplied(
                        feat,
                        cons,
                        sel_type,
                        f"bridging_flow value {val!r} is missing or outside safe [0.5, 1.5] flow ratio range.",
                    )
                    continue
            elif rule == "ironing":
                if strength in ("forbid", "avoid"):
                    if global_ironing in ("", "no ironing", "none", "0"):
                        _record_satisfied(feat, cons, sel_type, "satisfied globally (ironing disabled).")
                        continue
                    body_or_range_opts = {"ironing_type": "no ironing"}
                else:
                    if global_spiral_override:
                        notes.append(f"Warning: override_intent=True enabled spiral_mode='1'; skipped feature '{flabel}' ironing.")
                        continue
                    mode = str(val).strip() if isinstance(val, str) and val.strip() else "top"
                    body_or_range_opts = {"ironing_type": mode}
            elif rule == "precise_wall":
                if strength in ("forbid", "avoid"):
                    if not global_precise:
                        _record_satisfied(feat, cons, sel_type, "satisfied globally (precise_outer_wall=0).")
                        continue
                    body_or_range_opts = {"precise_outer_wall": "0"}
                else:
                    if global_precise:
                        _record_satisfied(feat, cons, sel_type, "satisfied globally (precise_outer_wall=1).")
                        continue
                    body_or_range_opts = {"precise_outer_wall": "1"}
            elif rule == "outer_walls_first":
                if strength in ("forbid", "avoid"):
                    if global_wall_seq == "inner wall/outer wall":
                        _record_satisfied(feat, cons, sel_type, "satisfied globally (wall_sequence='inner wall/outer wall').")
                        continue
                    body_or_range_opts = {"wall_sequence": "inner wall/outer wall"}
                else:
                    if global_wall_seq == "outer wall/inner wall":
                        _record_satisfied(feat, cons, sel_type, "satisfied globally (wall_sequence='outer wall/inner wall').")
                        continue
                    body_or_range_opts = {"wall_sequence": "outer wall/inner wall"}
            else:
                _record_unapplied(feat, cons, sel_type, f"unsupported feature constraint rule {rule!r}.")
                continue

            if not body_or_range_opts:
                continue

            # Respect explicit caller overrides under override_intent=True
            if override_intent and caller_overridden_keys:
                filtered_opts = {
                    k: v for k, v in body_or_range_opts.items()
                    if k not in caller_overridden_keys
                    and not (k == "internal_solid_infill_pattern" and "sparse_infill_density" in caller_overridden_keys)
                }
                if not filtered_opts:
                    notes.append(
                        f"Warning: override_intent=True skipped feature '{flabel}' constraint {rule} "
                        "due to explicit caller override."
                    )
                    continue
                body_or_range_opts = filtered_opts

            # Dispatch by selector type: body -> model_settings.config; full-XY bbox -> layer_config_ranges.xml
            if sel_type == "body":
                bname = str(selector.get("name") or "").strip()
                matched_bodies = kept_by_name.get(bname) or kept_by_asm.get(bname) or []
                if not matched_bodies:
                    _record_unapplied(feat, cons, sel_type, f"target body {bname!r} not found among kept bodies.")
                    continue
                for entry in matched_bodies:
                    if entry.is_component and entry.part_id is not None:
                        key = (entry.build_object_id, entry.part_id)
                        merged, exp_solid = _merge_stricter_overrides(
                            part_overrides.get(key, {}),
                            body_or_range_opts,
                            existing_explicit_solid=part_explicit_solid.get(key, False),
                            incoming_explicit_solid=is_explicit_solid,
                        )
                        part_overrides[key] = merged
                        part_explicit_solid[key] = exp_solid
                    else:
                        merged, exp_solid = _merge_stricter_overrides(
                            object_overrides.get(entry.build_object_id, {}),
                            body_or_range_opts,
                            existing_explicit_solid=object_explicit_solid.get(entry.build_object_id, False),
                            incoming_explicit_solid=is_explicit_solid,
                        )
                        object_overrides[entry.build_object_id] = merged
                        object_explicit_solid[entry.build_object_id] = exp_solid
                kv_str = ", ".join(f"{k}={v}" for k, v in body_or_range_opts.items())
                notes.append(f"Applied feature '{flabel}' ({rule}) to body '{bname}': {kv_str}.")
            elif sel_type == "bbox" and z_band is not None and target_oids:
                full_xy_oids = [
                    oid for oid in target_oids
                    if _bbox_covers_object_xy(xy_bounds, obj_bboxes.get(oid))
                    or (world_obj_bboxes is not None and _bbox_covers_object_xy(xy_bounds, world_obj_bboxes.get(oid)))
                ]
                if len(full_xy_oids) == len(target_oids) and full_xy_oids:
                    applied_any = False
                    for oid in full_xy_oids:
                        loc_z = _local_z_band(oid, z_band)
                        if loc_z is None:
                            continue
                        range_specs_by_oid.setdefault(oid, []).append({
                            "lo": loc_z[0],
                            "hi": loc_z[1],
                            "options": dict(body_or_range_opts),
                            "strength": strength,
                            "explicit_solid": is_explicit_solid,
                        })
                        applied_height_ranges.append({
                            "feature_id": fid,
                            "feature_label": flabel,
                            "rule": rule,
                            "object_id": oid,
                            "min_z": loc_z[0],
                            "max_z": loc_z[1],
                            "options": dict(body_or_range_opts),
                        })
                        applied_any = True
                    if applied_any:
                        kv_str = ", ".join(f"{k}={v}" for k, v in body_or_range_opts.items())
                        notes.append(
                            f"Applied height-range modifier for feature '{flabel}' ({rule}) on "
                            f"Z={_fmt_num(z_band[0])}-{_fmt_num(z_band[1])} mm: {kv_str}."
                        )
                        continue
                _record_unapplied(
                    feat,
                    cons,
                    sel_type,
                    f"localized XY bbox for {rule} cannot be isolated by a full-layer height-range modifier without affecting the rest of the Z slice.",
                )
            elif sel_type == "whole_part" and target_oids:
                applied_any = False
                for oid in target_oids:
                    bb = obj_bboxes.get(oid)
                    if bb and (bb["z_max"] - bb["z_min"]) > _Z_RANGE_EPS:
                        range_specs_by_oid.setdefault(oid, []).append({
                            "lo": 0.0,
                            "hi": round(bb["z_max"] - bb["z_min"], 4),
                            "options": dict(body_or_range_opts),
                            "strength": strength,
                            "explicit_solid": is_explicit_solid,
                        })
                        applied_height_ranges.append({
                            "feature_id": fid,
                            "feature_label": flabel,
                            "rule": rule,
                            "object_id": oid,
                            "min_z": 0.0,
                            "max_z": round(bb["z_max"] - bb["z_min"], 4),
                            "options": dict(body_or_range_opts),
                        })
                        applied_any = True
                if applied_any:
                    kv_str = ", ".join(f"{k}={v}" for k, v in body_or_range_opts.items())
                    notes.append(f"Applied whole-part feature '{flabel}' ({rule}): {kv_str}.")
                else:
                    _record_unapplied(
                        feat,
                        cons,
                        sel_type,
                        f"whole_part selector for {rule} had no valid non-zero Z extent on kept geometry.",
                    )
            else:
                _record_unapplied(
                    feat,
                    cons,
                    sel_type,
                    f"selector type {sel_type!r} for {rule} is not supported in headless CLI.",
                )

    # Second pass: reconcile fine_layers forbid zones against fine_layers prefer/must requests
    for oid in kept_top_oids_ordered:
        forbids = forbid_fine_by_oid.get(oid, [])
        blocked_intervals = [(lo, hi) for lo, hi, _, _, _, _ in forbids]
        existing_for_oid = (existing_ranges_by_orig_oid or {}).get(oid, [])

        for lo, hi, fid, flabel, f_strength, f_sel_type in forbids:
            has_finer_existing = any(
                (elo < hi - _Z_RANGE_EPS and ehi > lo + _Z_RANGE_EPS)
                and (_parse_float_setting(eopts.get("layer_height")) or global_lh) < cad_base_lh - 1e-4
                for elo, ehi, eopts in existing_for_oid
            )
            if global_lh < cad_base_lh - 1e-4 or has_finer_existing:
                # Active protection: global preset or pre-existing height range is finer than CAD base -> pin to cad_base_lh
                pin_lh = min(max(cad_base_lh, min_lh), max_lh)
                range_specs_by_oid.setdefault(oid, []).append({
                    "lo": lo,
                    "hi": hi,
                    "options": {"layer_height": _fmt_num(pin_lh)},
                    "strength": "forbid",
                })
                applied_height_ranges.append({
                    "feature_id": fid,
                    "feature_label": flabel,
                    "rule": "fine_layers_forbid_pin",
                    "object_id": oid,
                    "min_z": lo,
                    "max_z": hi,
                    "options": {"layer_height": _fmt_num(pin_lh)},
                })
                reason_src = (
                    "pre-existing finer height range"
                    if has_finer_existing and not (global_lh < cad_base_lh - 1e-4)
                    else f"finer global preset ({_fmt_num(global_lh)} mm)"
                )
                notes.append(
                    f"Enforced feature '{flabel}' fine_layers={f_strength} on Z={_fmt_num(lo)}-{_fmt_num(hi)} mm "
                    f"by pinning layer_height={_fmt_num(pin_lh)} mm over {reason_src}."
                )
            else:
                satisfied_constraints.append({
                    "feature_id": fid,
                    "feature_label": flabel,
                    "rule": "fine_layers",
                    "strength": f_strength,
                    "selector_type": f_sel_type,
                    "detail": f"kept base layer_height={_fmt_num(global_lh)} mm on Z={_fmt_num(lo)}-{_fmt_num(hi)} mm.",
                })
                notes.append(
                    f"Respected feature '{flabel}' fine_layers={f_strength} on Z={_fmt_num(lo)}-{_fmt_num(hi)} mm "
                    f"(kept base layer_height={_fmt_num(global_lh)} mm)."
                )

        for req in fine_reqs_by_oid.get(oid, []):
            surviving = _subtract_z_intervals(req["lo"], req["hi"], blocked_intervals)
            if not surviving:
                if req["strength"] == "must":
                    _record_unapplied(
                        req["feat"],
                        req["cons"],
                        req["sel_type"],
                        f"entire Z={_fmt_num(req['lo'])}-{_fmt_num(req['hi'])} mm range conflicted with a fine_layers=forbid zone.",
                    )
                else:
                    notes.append(
                        f"Skipped feature '{req['feature_label']}' fine_layers on "
                        f"Z={_fmt_num(req['lo'])}-{_fmt_num(req['hi'])} mm due to overlapping fine_layers=forbid zone."
                    )
                continue
            if len(surviving) != 1 or abs(surviving[0][0] - req["lo"]) > _Z_RANGE_EPS or abs(surviving[0][1] - req["hi"]) > _Z_RANGE_EPS:
                span_txt = ", ".join(f"{_fmt_num(a)}-{_fmt_num(b)} mm" for a, b in surviving)
                notes.append(
                    f"Clipped feature '{req['feature_label']}' fine_layers range to Z={span_txt} "
                    "to respect fine_layers=forbid zone."
                )
            lh_val_str = _fmt_num(req["layer_height"])
            for slo, shi in surviving:
                if abs(req["layer_height"] - global_lh) <= 1e-4:
                    satisfied_constraints.append({
                        "feature_id": req["feature_id"],
                        "feature_label": req["feature_label"],
                        "rule": "fine_layers",
                        "strength": req["strength"],
                        "selector_type": req["sel_type"],
                        "detail": f"global layer_height already equals {lh_val_str} mm on Z={_fmt_num(slo)}-{_fmt_num(shi)} mm.",
                    })
                    continue
                range_specs_by_oid.setdefault(oid, []).append({
                    "lo": slo,
                    "hi": shi,
                    "options": {"layer_height": lh_val_str},
                    "strength": req["strength"],
                })
                applied_height_ranges.append({
                    "feature_id": req["feature_id"],
                    "feature_label": req["feature_label"],
                    "rule": "fine_layers",
                    "object_id": oid,
                    "min_z": slo,
                    "max_z": shi,
                    "options": {"layer_height": lh_val_str},
                })
                notes.append(
                    f"Applied height-range modifier for feature '{req['feature_label']}' (fine_layers) "
                    f"on Z={_fmt_num(slo)}-{_fmt_num(shi)} mm: layer_height={lh_val_str} mm."
                )

    return range_specs_by_oid, applied_height_ranges, satisfied_constraints, unapplied_constraints


def _choose_copy_grid(
    copies: int,
    span_x: float,
    span_y: float,
    *,
    bed_size_mm: tuple[float, float] = (256.0, 256.0),
    gap_mm: float = _DEFAULT_COPY_GAP_MM,
) -> tuple[int, int]:
    """Choose (cols, rows) grid for copies minimizing footprint while preferring bed-fitting layouts."""
    if copies <= 1:
        return 1, 1
    usable_x = max(1.0, bed_size_mm[0] - 4.0)
    usable_y = max(1.0, bed_size_mm[1] - 4.0)
    best_fit: tuple[float, float, int, int, int] | None = None
    best_any: tuple[float, float, int, int, int] | None = None
    for cols in range(1, copies + 1):
        rows = math.ceil(copies / cols)
        tot_x = cols * span_x + max(0, cols - 1) * gap_mm
        tot_y = rows * span_y + max(0, rows - 1) * gap_mm
        score = (max(tot_x, tot_y), tot_x * tot_y, -cols, cols, rows)
        if tot_x <= usable_x + 0.1 and tot_y <= usable_y + 0.1:
            if best_fit is None or score < best_fit:
                best_fit = score
        if best_any is None or score < best_any:
            best_any = score
    chosen = best_fit or best_any
    assert chosen is not None
    return chosen[3], chosen[4]


def _shift_transform_xy(raw_transform: str | None, dx: float, dy: float) -> str:
    mat = _parse_matrix(raw_transform)
    if mat is None:
        mat = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)
    shifted = (*mat[:9], mat[9] + dx, mat[10] + dy, mat[11])
    return " ".join(_fmt_num(v) for v in shifted)


def _find_production_ns(ns_map: dict[str, str], root_el: ET.Element) -> str | None:
    """Return the 3MF Production Extension namespace URI if declared/used in the document."""
    for uri in ns_map.values():
        if "3dmanufacturing/production" in uri:
            return uri
    for k in root_el.attrib:
        if k.startswith("{") and "3dmanufacturing/production" in k:
            return k.split("}", 1)[0].lstrip("{")
    return None


def _refresh_uuid_attrs(el: ET.Element, *, prod_ns: str | None = None, ensure_uuid: bool = False) -> None:
    """Regenerate UUID / p:UUID attributes on cloned elements to keep 3MF Production Extension valid."""
    had_uuid = False
    for attr_k in list(el.attrib):
        if attr_k == "UUID" or attr_k.endswith("}UUID"):
            el.attrib[attr_k] = str(uuid.uuid4())
            had_uuid = True
    if ensure_uuid and not had_uuid and prod_ns:
        el.attrib[f"{{{prod_ns}}}UUID"] = str(uuid.uuid4())


def _shift_offset_xyz(raw_offset: str | None, dx: float, dy: float) -> str:
    parts = [p for p in str(raw_offset or "0 0 0").split() if p]
    try:
        vals = [float(p) for p in parts[:3]]
        while len(vals) < 3:
            vals.append(0.0)
        vals[0] += dx
        vals[1] += dy
        return " ".join(_fmt_num(v) for v in vals)
    except ValueError:
        return f"{_fmt_num(dx)} {_fmt_num(dy)} 0"


def _duplicate_root_model_for_copies(
    root_model_bytes: bytes,
    *,
    copies: int,
    obj_bboxes: dict[str, dict[str, float]],
    bed_size_mm: tuple[float, float] = (256.0, 256.0),
    gap_mm: float = _DEFAULT_COPY_GAP_MM,
) -> tuple[bytes, list[tuple[str, str, int, float, float]], tuple[float, float], list[str]]:
    """Duplicate build items in root 3D/3dmodel.model using lightweight <object> wrappers (zero mesh bloat).

    Centers the full copy grid on the bed when outward shifting would overflow [0, bed_x] x [0, bed_y]
    while the grid fits on the bed. Regenerates 3MF Production Extension p:UUID attributes on clones.

    Returns (updated_root_bytes, copy_records=[(orig_oid, new_oid, copy_num, ox, oy)], base_shift=(bx, by), final_unique_build_oids).
    """
    ns_map = _extract_xml_namespaces(root_model_bytes)
    root_el, root_ns, root_objs, build_items = _parse_model_structure(root_model_bytes)
    res_el = root_el.find(f"./{root_ns}resources")
    build_el = root_el.find(f"./{root_ns}build")
    if copies <= 1 or res_el is None or build_el is None or not build_items:
        uniq = list(dict.fromkeys(it.attrib.get("objectid", "") for it in build_items if it.attrib.get("objectid")))
        return root_model_bytes, [], (0.0, 0.0), uniq

    prod_ns = _find_production_ns(ns_map, root_el)
    bbs = [obj_bboxes[it.attrib.get("objectid", "")] for it in build_items if it.attrib.get("objectid", "") in obj_bboxes]
    if bbs:
        min_x = min(b["x_min"] for b in bbs)
        max_x = max(b["x_max"] for b in bbs)
        min_y = min(b["y_min"] for b in bbs)
        max_y = max(b["y_max"] for b in bbs)
        span_x = max_x - min_x
        span_y = max_y - min_y
    else:
        min_x, max_x, min_y, max_y = 0.0, 20.0, 0.0, 20.0
        span_x, span_y = 20.0, 20.0

    cols, rows = _choose_copy_grid(copies, span_x, span_y, bed_size_mm=bed_size_mm, gap_mm=gap_mm)
    tot_x = cols * span_x + max(0, cols - 1) * gap_mm
    tot_y = rows * span_y + max(0, rows - 1) * gap_mm

    # If outward shift from copy 0 overflows [0, bed_x] x [0, bed_y] while the grid fits on the bed,
    # center the entire grid cleanly inside the build plate so arrange=False never hangs off-plate.
    bed_x, bed_y = bed_size_mm
    base_dx = 0.0
    base_dy = 0.0
    if (
        min_x < 0.0
        or min_y < 0.0
        or (min_x + tot_x) > bed_x - 2.0
        or (min_y + tot_y) > bed_y - 2.0
    ) and tot_x <= bed_x - 2.0 and tot_y <= bed_y - 2.0:
        base_dx = (bed_x - tot_x) / 2.0 - min_x
        base_dy = (bed_y - tot_y) / 2.0 - min_y

    orig_items = list(build_items)
    if abs(base_dx) > 1e-6 or abs(base_dy) > 1e-6:
        for orig_item in orig_items:
            orig_item.attrib["transform"] = _shift_transform_xy(orig_item.attrib.get("transform"), base_dx, base_dy)

    copy_records: list[tuple[str, str, int, float, float]] = []

    for copy_idx in range(1, copies):
        col = copy_idx % cols
        row = copy_idx // cols
        ox = col * (span_x + gap_mm)
        oy = row * (span_y + gap_mm)

        # Map original objectid -> newly created copy objectid within this copy batch
        batch_oid_map: dict[str, str] = {}
        for orig_item in orig_items:
            orig_oid = orig_item.attrib.get("objectid", "")
            if not orig_oid or orig_oid not in root_objs:
                continue
            new_oid = batch_oid_map.get(orig_oid)
            if new_oid is None:
                orig_obj = root_objs[orig_oid]
                new_oid = _fresh_object_id(root_objs)
                new_attrib = dict(orig_obj.attrib)
                new_attrib["id"] = new_oid
                orig_name = (orig_obj.attrib.get("name") or "").strip()
                if orig_name:
                    new_attrib["name"] = f"{orig_name}_copy{copy_idx + 1}"
                new_obj = ET.Element(f"{root_ns}object", new_attrib)
                _refresh_uuid_attrs(new_obj, prod_ns=prod_ns, ensure_uuid=bool(prod_ns))
                orig_comps = orig_obj.find(f"./{root_ns}components")
                if orig_comps is not None:
                    cloned_comps = copy.deepcopy(orig_comps)
                    for comp in cloned_comps.findall(f"./{root_ns}component"):
                        _refresh_uuid_attrs(comp, prod_ns=prod_ns, ensure_uuid=bool(prod_ns))
                    new_obj.append(cloned_comps)
                else:
                    comps_el = ET.SubElement(new_obj, f"{root_ns}components")
                    comp_el = ET.SubElement(comps_el, f"{root_ns}component", {"objectid": orig_oid})
                    _refresh_uuid_attrs(comp_el, prod_ns=prod_ns, ensure_uuid=bool(prod_ns))
                res_el.append(new_obj)
                root_objs[new_oid] = new_obj
                batch_oid_map[orig_oid] = new_oid
                copy_records.append((orig_oid, new_oid, copy_idx + 1, ox, oy))

            new_item = copy.deepcopy(orig_item)
            new_item.attrib["objectid"] = new_oid
            _refresh_uuid_attrs(new_item, prod_ns=prod_ns, ensure_uuid=bool(prod_ns))
            # orig_item already incorporates base_dx/base_dy if centered; add relative (ox, oy)
            new_item.attrib["transform"] = _shift_transform_xy(orig_item.attrib.get("transform"), ox, oy)
            build_el.append(new_item)

    final_unique_oids = list(
        dict.fromkeys(
            it.attrib.get("objectid", "")
            for it in build_el.findall(f"./{root_ns}item")
            if it.attrib.get("objectid")
        )
    )
    return _serialize_xml_preserving_ns(root_el, ns_map), copy_records, (base_dx, base_dy), final_unique_oids


def _clone_model_settings_for_copies(
    ms_bytes: bytes,
    copy_records: list[tuple[str, str, int, float, float]],
    *,
    direct_mesh_oids: set[str],
    base_shift: tuple[float, float] = (0.0, 0.0),
) -> bytes:
    """Propagate <object>, <plate><model_instance>, and <assemble><assemble_item> entries (with shifted offsets) to copies."""
    if not copy_records:
        return ms_bytes
    try:
        root = ET.fromstring(ms_bytes)
    except ET.ParseError:
        return ms_bytes

    obj_by_id: dict[str, ET.Element] = {
        str(el.attrib.get("id", "")).strip(): el
        for el in root.findall("./object")
        if str(el.attrib.get("id", "")).strip()
    }

    # Shift original <assemble_item> offsets if bed-centering shifted copy 0
    base_dx, base_dy = base_shift
    if abs(base_dx) > 1e-6 or abs(base_dy) > 1e-6:
        orig_oids = {r[0] for r in copy_records}
        for asm_el in root.findall("./assemble"):
            for asm_item in asm_el.findall("./assemble_item"):
                if str(asm_item.attrib.get("object_id", "")).strip() in orig_oids and "offset" in asm_item.attrib:
                    asm_item.attrib["offset"] = _shift_offset_xyz(asm_item.attrib.get("offset"), base_dx, base_dy)

    # Track highest identify_id across plate instances to avoid collisions
    max_identify_id = 0
    for inst in root.findall("./plate/model_instance"):
        for meta in inst.findall("./metadata"):
            if meta.attrib.get("key") == "identify_id":
                val = _parse_int_setting(meta.attrib.get("value"))
                if val is not None:
                    max_identify_id = max(max_identify_id, val)

    for orig_oid, new_oid, copy_num, ox, oy in copy_records:
        orig_el = obj_by_id.get(orig_oid)
        if orig_el is not None:
            cloned = copy.deepcopy(orig_el)
            cloned.attrib["id"] = new_oid
            for meta in cloned.findall("./metadata"):
                if meta.attrib.get("key") == "name" and meta.attrib.get("value"):
                    meta.attrib["value"] = f"{meta.attrib['value']}_copy{copy_num}"
                    break
            # If original was a direct mesh wrapped in <components><component objectid="orig_oid"/>,
            # ensure a matching <part id="orig_oid" subtype="normal_part"> exists if none present.
            if orig_oid in direct_mesh_oids and not cloned.findall("./part"):
                part_el = ET.SubElement(cloned, "part", {"id": orig_oid, "subtype": "normal_part"})
                orig_name = next(
                    (m.attrib.get("value", "") for m in orig_el.findall("./metadata") if m.attrib.get("key") == "name"),
                    f"body_{orig_oid}",
                )
                _set_metadata(part_el, "name", orig_name)
            root.append(cloned)
            obj_by_id[new_oid] = cloned

        for plate_el in root.findall("./plate"):
            for inst in list(plate_el.findall("./model_instance")):
                if any(
                    m.attrib.get("key") == "object_id" and str(m.attrib.get("value", "")).strip() == orig_oid
                    for m in inst.findall("./metadata")
                ):
                    new_inst = copy.deepcopy(inst)
                    for meta in new_inst.findall("./metadata"):
                        if meta.attrib.get("key") == "object_id":
                            meta.attrib["value"] = new_oid
                        elif meta.attrib.get("key") == "identify_id":
                            max_identify_id += 1
                            meta.attrib["value"] = str(max_identify_id)
                    plate_el.append(new_inst)

        for asm_el in root.findall("./assemble"):
            for asm_item in list(asm_el.findall("./assemble_item")):
                if str(asm_item.attrib.get("object_id", "")).strip() == orig_oid:
                    new_asm = copy.deepcopy(asm_item)
                    new_asm.attrib["object_id"] = new_oid
                    if "offset" in new_asm.attrib:
                        new_asm.attrib["offset"] = _shift_offset_xyz(new_asm.attrib.get("offset"), ox, oy)
                    asm_el.append(new_asm)

    if hasattr(ET, "indent"):
        ET.indent(root, space="  ")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"


def _fresh_object_id(dobjs: dict[str, ET.Element]) -> str:
    max_num = 0
    for k in dobjs:
        if k.isdigit():
            max_num = max(max_num, int(k))
    cand = max_num + 1
    while str(cand) in dobjs:
        cand += 1
    return str(cand)


def _prune_model_xml_for_exclusions(
    zf: zipfile.ZipFile,
    root_model: str,
    kept_top_oids: set[str],
    excluded_parts_by_top: dict[str, set[tuple[str, str]]],  # top_oid -> set of (leaf_doc, leaf_oid)
) -> tuple[dict[str, bytes], set[str]]:
    """Remove excluded build items and component references across root + external model XMLs.

    - Whole-excluded build items are removed directly without mutating shared sub-assemblies.
    - Partially-pruned shared sub-assemblies are copy-on-write cloned before mutation.
    - Unreferenced <object> elements are pruned across ALL 3D/*.model files in the archive.
    """
    entries = set(zf.namelist())
    raw_bytes: dict[str, bytes] = {root_model: zf.read(root_model)}
    ns_maps: dict[str, dict[str, str]] = {root_model: _extract_xml_namespaces(raw_bytes[root_model])}
    parsed: dict[str, tuple[ET.Element, str, dict[str, ET.Element], list[ET.Element]]] = {
        root_model: _parse_model_structure(raw_bytes[root_model])
    }
    dirty_docs: set[str] = set()

    def ensure_doc(doc_path: str) -> tuple[ET.Element, str, dict[str, ET.Element], list[ET.Element]] | None:
        if doc_path in parsed:
            return parsed[doc_path]
        if doc_path not in entries:
            return None
        b = zf.read(doc_path)
        raw_bytes[doc_path] = b
        ns_maps[doc_path] = _extract_xml_namespaces(b)
        parsed[doc_path] = _parse_model_structure(b)
        return parsed[doc_path]

    root_el, root_ns, _, _ = parsed[root_model]
    build_el = root_el.find(f"./{root_ns}build")
    removed_top_oids: set[str] = set()

    # Step 1: Remove completely excluded top-level <build><item> entries directly (zero sub-tree mutation!)
    if build_el is not None:
        for item in list(build_el.findall(f"./{root_ns}item")):
            top_oid = item.attrib.get("objectid", "")
            if not top_oid:
                continue
            if top_oid not in kept_top_oids:
                build_el.remove(item)
                removed_top_oids.add(top_oid)
                dirty_docs.add(root_model)

    # Step 2: Count references to every (doc_path, oid) across all remaining <build><item> trees
    # so shared intermediate sub-assemblies are copy-on-write cloned before any partial mutation.
    ref_counts: dict[tuple[str, str], int] = {}

    def count_refs(doc_path: str, oid: str, visited: set[tuple[str, str]]) -> None:
        key = (doc_path, oid)
        ref_counts[key] = ref_counts.get(key, 0) + 1
        if key in visited:
            return
        visited.add(key)
        doc = ensure_doc(doc_path)
        if doc is None:
            return
        _, dns, dobjs, _ = doc
        el = dobjs.get(oid)
        if el is None:
            return
        comps_el = el.find(f"./{dns}components")
        if comps_el is not None:
            for comp in comps_el.findall(f"./{dns}component"):
                c_oid = comp.attrib.get("objectid", "")
                if not c_oid:
                    continue
                next_doc = _component_ext_path(comp) or doc_path
                count_refs(next_doc, c_oid, set(visited))

    if build_el is not None:
        for item in build_el.findall(f"./{root_ns}item"):
            top_oid = item.attrib.get("objectid", "")
            if top_oid:
                count_refs(root_model, top_oid, set())

    def subtree_has_exclusion(
        doc_path: str,
        oid: str,
        excluded_leaves: set[tuple[str, str]],
        visited: set[tuple[str, str]],
    ) -> bool:
        key = (doc_path, oid)
        if key in visited:
            return False
        visited.add(key)
        doc = ensure_doc(doc_path)
        if doc is None:
            return False
        _, dns, dobjs, _ = doc
        el = dobjs.get(oid)
        if el is None:
            return False
        comps_el = el.find(f"./{dns}components")
        if comps_el is None:
            return key in excluded_leaves
        for comp in comps_el.findall(f"./{dns}component"):
            c_oid = comp.attrib.get("objectid", "")
            if not c_oid:
                continue
            next_doc = _component_ext_path(comp) or doc_path
            if subtree_has_exclusion(next_doc, c_oid, excluded_leaves, set(visited)):
                return True
        return False

    def prune_node(
        doc_path: str,
        oid: str,
        excluded_leaves: set[tuple[str, str]],
        visited: set[tuple[str, str]],
        *,
        is_top_level: bool = False,
    ) -> str | None:
        """Prune excluded leaves under (doc_path, oid).

        Returns the kept object ID (possibly a copy-on-write clone ID), or None if empty.
        """
        key = (doc_path, oid)
        if key in visited:
            return oid
        visited.add(key)
        doc = ensure_doc(doc_path)
        if doc is None:
            return None
        doc_root, dns, dobjs, _ = doc
        el = dobjs.get(oid)
        if el is None:
            return None
        comps_el = el.find(f"./{dns}components")
        if comps_el is None:
            if el.find(f"./{dns}mesh") is None:
                return None
            return None if key in excluded_leaves else oid

        if not subtree_has_exclusion(doc_path, oid, excluded_leaves, set()):
            return oid

        # Copy-on-write clone shared intermediate sub-assemblies so sibling kept assemblies remain intact!
        target_oid = oid
        target_el = el
        if not is_top_level and ref_counts.get(key, 0) > 1:
            res_el = doc_root.find(f"./{dns}resources")
            if res_el is not None:
                clone = copy.deepcopy(el)
                new_oid = _fresh_object_id(dobjs)
                clone.attrib["id"] = new_oid
                res_el.append(clone)
                dobjs[new_oid] = clone
                ref_counts[key] -= 1
                ref_counts[(doc_path, new_oid)] = 1
                target_oid = new_oid
                target_el = clone
                dirty_docs.add(doc_path)

        target_comps = target_el.find(f"./{dns}components")
        assert target_comps is not None
        kept_any = False
        for comp in list(target_comps.findall(f"./{dns}component")):
            child_oid = comp.attrib.get("objectid", "")
            if not child_oid:
                continue
            next_doc = _component_ext_path(comp) or doc_path
            new_child_oid = prune_node(next_doc, child_oid, excluded_leaves, set(visited), is_top_level=False)
            if new_child_oid is None:
                target_comps.remove(comp)
                dirty_docs.add(doc_path)
            else:
                if new_child_oid != child_oid:
                    comp.attrib["objectid"] = new_child_oid
                    dirty_docs.add(doc_path)
                kept_any = True

        return target_oid if kept_any else None

    # Step 3: Partially prune kept assemblies that have excluded leaves
    if build_el is not None:
        pruned_top_cache: dict[str, str | None] = {}
        for item in list(build_el.findall(f"./{root_ns}item")):
            top_oid = item.attrib.get("objectid", "")
            if not top_oid:
                continue
            excl_leaves = excluded_parts_by_top.get(top_oid)
            if not excl_leaves:
                continue
            if top_oid not in pruned_top_cache:
                pruned_top_cache[top_oid] = prune_node(
                    root_model, top_oid, excl_leaves, set(), is_top_level=True
                )
            if pruned_top_cache[top_oid] is None:
                build_el.remove(item)
                removed_top_oids.add(top_oid)
                dirty_docs.add(root_model)

    # Step 4: Prune unreferenced <object> elements across root_model AND all external 3D/*.model files
    if dirty_docs and build_el is not None:
        reachable: dict[str, set[str]] = {}

        def mark_reachable(doc_path: str, oid: str) -> None:
            doc_set = reachable.setdefault(doc_path, set())
            if oid in doc_set:
                return
            doc_set.add(oid)
            doc = ensure_doc(doc_path)
            if doc is None:
                return
            _, dns, dobjs, _ = doc
            el = dobjs.get(oid)
            if el is None:
                return
            comps_el = el.find(f"./{dns}components")
            if comps_el is not None:
                for comp in comps_el.findall(f"./{dns}component"):
                    c_oid = comp.attrib.get("objectid", "")
                    if not c_oid:
                        continue
                    next_doc = _component_ext_path(comp) or doc_path
                    mark_reachable(next_doc, c_oid)

        for item in build_el.findall(f"./{root_ns}item"):
            oid = item.attrib.get("objectid", "")
            if oid:
                mark_reachable(root_model, oid)

        model_entries = sorted(
            n for n in entries if n == root_model or (n.startswith("3D/") and n.endswith(".model"))
        )
        for doc_path in model_entries:
            doc = ensure_doc(doc_path)
            if doc is None:
                continue
            doc_root, dns, _, _ = doc
            res_el = doc_root.find(f"./{dns}resources")
            if res_el is None:
                continue
            kept_in_doc = reachable.get(doc_path, set())
            for obj_el in list(res_el.findall(f"./{dns}object")):
                oid = obj_el.attrib.get("id", "")
                if oid and oid not in kept_in_doc:
                    res_el.remove(obj_el)
                    dirty_docs.add(doc_path)

    updated: dict[str, bytes] = {}
    for doc_path in dirty_docs:
        doc_root = parsed[doc_path][0]
        updated[doc_path] = _serialize_xml_preserving_ns(doc_root, ns_maps[doc_path])
    return updated, removed_top_oids


def _positive_extruder(el: ET.Element) -> int | None:
    for meta in el.findall("./metadata"):
        if meta.attrib.get("key") == "extruder":
            val = _parse_int_setting(meta.attrib.get("value"))
            if val is not None and val > 0:
                return val
    return None


def _build_or_update_model_settings(
    existing_bytes: bytes | None,
    *,
    kept_bodies: list[BodyEntry],
    removed_top_oids: set[str],
    removed_part_ids_by_top: dict[str, set[str]],
    object_overrides: dict[str, dict[str, str]],
    part_overrides: dict[tuple[str, str], dict[str, str]],
    notes: list[str] | None = None,
) -> bytes:
    """Create or merge Metadata/model_settings.config with pruned exclusions and per-part overrides."""
    if existing_bytes is not None:
        try:
            root = ET.fromstring(existing_bytes)
        except ET.ParseError:
            root = ET.Element("config")
            if notes is not None:
                notes.append("Warning: existing Metadata/model_settings.config was malformed; rebuilt fresh config.")
    else:
        root = ET.Element("config")

    # 1. Prune removed objects, parts, plate instances, empty plates, and assemble entries
    if removed_top_oids or removed_part_ids_by_top:
        for obj_el in list(root.findall("./object")):
            oid = str(obj_el.attrib.get("id", "")).strip()
            if oid in removed_top_oids:
                root.remove(obj_el)
                continue
            rem_parts = removed_part_ids_by_top.get(oid)
            if rem_parts:
                for part_el in list(obj_el.findall("./part")):
                    pid = str(part_el.attrib.get("id", "")).strip()
                    if pid in rem_parts:
                        obj_el.remove(part_el)
                # Sync parent <object> extruder if all remaining printable parts explicitly share a single slot
                printable_parts = [
                    p for p in obj_el.findall("./part")
                    if is_printable_part_subtype(str(p.attrib.get("subtype", "")).strip())
                ]
                if printable_parts:
                    part_exts = [_positive_extruder(p) for p in printable_parts]
                    if all(e is not None for e in part_exts) and len(set(part_exts)) == 1:
                        _set_metadata(obj_el, "extruder", str(part_exts[0]))

        if removed_top_oids:
            plates = list(root.findall("./plate"))
            had_instances: dict[ET.Element, bool] = {}
            for plate_el in plates:
                insts = list(plate_el.findall("./model_instance"))
                had_instances[plate_el] = bool(insts)
                for inst_el in insts:
                    if any(
                        m.attrib.get("key") == "object_id" and str(m.attrib.get("value", "")).strip() in removed_top_oids
                        for m in inst_el.findall("./metadata")
                    ):
                        plate_el.remove(inst_el)
            # In multi-plate 3MFs, drop plates emptied by exclusion and renumber remaining plater_id from 1
            if len(plates) > 1:
                kept_plates = [
                    p for p in plates if not (had_instances.get(p) and not p.findall("./model_instance"))
                ]
                if kept_plates and len(kept_plates) < len(plates):
                    for p in plates:
                        if p not in kept_plates:
                            root.remove(p)
                    for idx, p in enumerate(kept_plates, start=1):
                        _set_metadata(p, "plater_id", str(idx))

            for asm_el in root.findall("./assemble"):
                for asm_item in list(asm_el.findall("./assemble_item")):
                    if str(asm_item.attrib.get("object_id", "")).strip() in removed_top_oids:
                        asm_el.remove(asm_item)

    # 2. Index existing <object> elements and ensure every kept build object & assembly part is represented
    obj_by_id: dict[str, ET.Element] = {
        str(el.attrib.get("id", "")).strip(): el
        for el in root.findall("./object")
        if str(el.attrib.get("id", "")).strip()
    }

    grouped: dict[str, list[BodyEntry]] = {}
    for body in kept_bodies:
        grouped.setdefault(body.build_object_id, []).append(body)

    for top_oid, entries in grouped.items():
        obj_el = obj_by_id.get(top_oid)
        if obj_el is None:
            obj_el = ET.SubElement(root, "object", {"id": top_oid})
            obj_by_id[top_oid] = obj_el
            asm_name = entries[0].assembly_name if entries[0].is_component else entries[0].name
            _set_metadata(obj_el, "name", asm_name or f"object_{top_oid}")
            _set_metadata(obj_el, "extruder", "1")
        else:
            if not any(m.attrib.get("key") == "extruder" for m in obj_el.findall("./metadata")):
                _set_metadata(obj_el, "extruder", "1")

        # Apply object-level overrides (for direct-mesh build items)
        obj_ov = object_overrides.get(top_oid)
        if obj_ov:
            if _parse_pct_setting(obj_ov.get("sparse_infill_density")) == 100:
                _strip_incompatible_solid_sparse_pattern(obj_el)
            existing_parts = [
                p for p in obj_el.findall("./part")
                if is_printable_part_subtype(str(p.attrib.get("subtype", "")).strip())
            ]
            for k, v in obj_ov.items():
                _set_metadata(obj_el, k, v)
                if not entries[0].is_component and existing_parts:
                    for part_el in existing_parts:
                        if k == "sparse_infill_density" and _parse_pct_setting(v) == 100:
                            _strip_incompatible_solid_sparse_pattern(part_el)
                        for meta in list(part_el.findall("./metadata")):
                            if meta.attrib.get("key") == k:
                                meta.attrib["value"] = v

        # Ensure <part> entries exist for assembly components and apply per-part overrides
        if entries[0].is_component:
            parts_by_id: dict[str, ET.Element] = {
                str(p.attrib.get("id", "")).strip(): p
                for p in obj_el.findall("./part")
                if str(p.attrib.get("id", "")).strip()
            }
            seen_parts: set[str] = set()
            for b in entries:
                if b.part_id is None or b.part_id in seen_parts:
                    continue
                seen_parts.add(b.part_id)
                part_el = parts_by_id.get(b.part_id)
                if part_el is None:
                    part_el = ET.SubElement(obj_el, "part", {"id": b.part_id, "subtype": "normal_part"})
                    parts_by_id[b.part_id] = part_el
                    _set_metadata(part_el, "name", b.name)
                p_ov = part_overrides.get((top_oid, b.part_id))
                if p_ov:
                    if _parse_pct_setting(p_ov.get("sparse_infill_density")) == 100:
                        _strip_incompatible_solid_sparse_pattern(part_el)
                    for k, v in p_ov.items():
                        _set_metadata(part_el, k, v)

    if hasattr(ET, "indent"):
        ET.indent(root, space="  ")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"


def _normalize_name_list(raw: list[str] | None, *, param_name: str) -> list[str] | None:
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ValueError(f"{param_name} must be a list of body names, got {type(raw).__name__}.")
    cleaned: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise ValueError(f"{param_name} items must be strings, got {type(item).__name__} ({item!r}).")
        s = item.strip()
        if s:
            cleaned.append(s)
    if param_name == "include_bodies" and not cleaned:
        raise ValueError("include_bodies cannot be empty; omit it (None) to include all bodies.")
    return cleaned


def prepare_3mf_for_slicing(
    src: Path,
    dst: Path,
    *,
    reinforced_regions: list[dict[str, Any]] | None = None,
    features: list[dict[str, Any]] | None = None,
    include_bodies: list[str] | None = None,
    exclude_bodies: list[str] | None = None,
    copies: int = 1,
    global_process: dict[str, Any] | None = None,
    machine_cfg: dict[str, Any] | None = None,
    design_layer_height_mm: float | None = None,
    layer_height_hints: dict[str, float] | None = None,
    bed_size_mm: tuple[float, float] = (256.0, 256.0),
    caller_overridden_keys: set[str] | None = None,
    override_intent: bool = False,
    dry_run: bool = False,
) -> Prepared3MF:
    """Inspect a .3mf, optionally filter bodies, duplicate copies, and emit per-body/height-range modifiers into dst.

    Never mutates *src*. Only writes *dst* when *dry_run* is False and filtering, copies, or modifiers change the 3MF.
    """
    copies = validate_copies(copies)
    if not dry_run and src.resolve() == dst.resolve():
        raise ValueError("dst must be a distinct path from src so the source .3mf is never mutated.")

    inc = _normalize_name_list(include_bodies, param_name="include_bodies")
    exc = _normalize_name_list(exclude_bodies, param_name="exclude_bodies")

    with zipfile.ZipFile(src, "r") as zf:
        bodies = _collect_bodies_from_zip(zf)
        entries = set(zf.namelist())
        root_model = _find_root_model_path(zf)
        existing_ms_bytes = zf.read(MODEL_SETTINGS_PATH) if MODEL_SETTINGS_PATH in entries else None
        existing_lcr_bytes = zf.read(LAYER_CONFIG_RANGES_PATH) if LAYER_CONFIG_RANGES_PATH in entries else None
        orig_ordered_oids, orig_world_bboxes, orig_local_bboxes = _compute_build_object_bboxes(zf, root_model)

    all_body_names = list(dict.fromkeys(b.name for b in bodies))
    leaf_name_set = set(all_body_names)
    assembly_names = {b.assembly_name for b in bodies if b.assembly_name}
    known_names = leaf_name_set | assembly_names

    notes: list[str] = []

    # 1. Validate and apply include_bodies / exclude_bodies
    # Precedence matches reinforced_regions: if a filter name exists as a leaf body name,
    # it matches ONLY leaf bodies with that name (not sibling parts under an identically named parent <object>).
    if inc is not None or exc is not None:
        if not bodies:
            raise ValueError(f"No sliceable mesh bodies found in {src.name}.")
        missing_inc = [n for n in (inc or []) if n not in known_names]
        missing_exc = [n for n in (exc or []) if n not in known_names]
        missing = list(dict.fromkeys(missing_inc + missing_exc))
        if missing:
            raise ValueError(
                f"Unknown body name(s) in include_bodies/exclude_bodies: {missing}. "
                f"Available bodies in {src.name}: {all_body_names}"
            )

    def _matches_filter(body: BodyEntry, names: list[str]) -> bool:
        for n in names:
            if n in leaf_name_set:
                if body.name == n:
                    return True
            elif body.assembly_name == n:
                return True
        return False

    kept_bodies: list[BodyEntry] = []
    excluded_bodies: list[BodyEntry] = []
    for body in bodies:
        is_kept = (inc is None or _matches_filter(body, inc)) and not (exc is not None and _matches_filter(body, exc))
        if is_kept:
            kept_bodies.append(body)
        else:
            excluded_bodies.append(body)

    if (inc is not None or exc is not None) and not kept_bodies:
        raise ValueError(
            f"Body filter excluded all bodies from {src.name} (available bodies: {all_body_names})."
        )
    if copies > 1 and not kept_bodies:
        raise ValueError(f"No sliceable mesh bodies found in {src.name} to duplicate ({copies} copies).")

    filter_modified = bool(excluded_bodies)
    copies_modified = copies > 1
    kept_names = list(dict.fromkeys(b.name for b in kept_bodies))
    excluded_names = list(dict.fromkeys(b.name for b in excluded_bodies))
    if filter_modified:
        notes.append(f"Filtered 3MF bodies: kept {kept_names}; excluded {excluded_names}.")
    if copies_modified:
        notes.append(f"Duplicated build plate items to {copies} copies (preserving intent and modifiers).")

    kept_top_oids = {b.build_object_id for b in kept_bodies}
    kept_top_part_ids: dict[str, set[str]] = {}
    for b in kept_bodies:
        if b.is_component and b.part_id is not None:
            kept_top_part_ids.setdefault(b.build_object_id, set()).add(b.part_id)

    excluded_parts_by_top: dict[str, set[tuple[str, str]]] = {}
    removed_part_ids_by_top: dict[str, set[str]] = {}
    for b in excluded_bodies:
        if b.build_object_id in kept_top_oids and b.is_component and b.part_id is not None:
            excluded_parts_by_top.setdefault(b.build_object_id, set()).add((b.leaf_doc_path, b.part_id))
            if b.part_id not in kept_top_part_ids.get(b.build_object_id, set()):
                removed_part_ids_by_top.setdefault(b.build_object_id, set()).add(b.part_id)

    # Compute per-object bounding boxes for kept geometry when needed by features or copies
    kept_top_oids_ordered = [oid for oid in orig_ordered_oids if oid in kept_top_oids]
    obj_bboxes: dict[str, dict[str, float]] = {}
    local_obj_bboxes: dict[str, dict[str, float]] = {}
    if features or copies_modified:
        with zipfile.ZipFile(src, "r") as zf:
            kept_top_oids_ordered, obj_bboxes, local_obj_bboxes = _compute_build_object_bboxes(
                zf,
                root_model,
                kept_top_oids=kept_top_oids,
                excluded_parts_by_top=excluded_parts_by_top,
            )

    # 2. Match body-targeted reinforced_regions against kept bodies
    kept_by_name: dict[str, list[BodyEntry]] = {}
    kept_by_asm: dict[str, list[BodyEntry]] = {}
    for b in kept_bodies:
        kept_by_name.setdefault(b.name, []).append(b)
        if b.assembly_name:
            kept_by_asm.setdefault(b.assembly_name, []).append(b)
    excluded_name_set = {b.name for b in excluded_bodies} | {
        b.assembly_name for b in excluded_bodies if b.assembly_name
    }

    object_overrides: dict[str, dict[str, str]] = {}
    object_explicit_solid: dict[str, bool] = {}
    part_overrides: dict[tuple[str, str], dict[str, str]] = {}
    part_explicit_solid: dict[tuple[str, str], bool] = {}
    applied_regions: list[dict[str, Any]] = []
    unmatched_regions: list[dict[str, Any]] = []
    skipped_excluded_regions: list[dict[str, Any]] = []
    caller_ov = set(caller_overridden_keys or ())

    # Detect duplicate part_ids within the same assembly referencing different external files
    part_doc_map: dict[tuple[str, str], set[str]] = {}
    for b in kept_bodies:
        if b.is_component and b.part_id is not None:
            part_doc_map.setdefault((b.build_object_id, b.part_id), set()).add(b.leaf_doc_path)

    global_spiral_override = bool(
        override_intent
        and "spiral_mode" in caller_ov
        and global_process
        and str(global_process.get("spiral_mode", "")).strip() in ("1", "true", "True")
    )

    # First pass: resolve, respect override_intent, match targets, and merge stricter-wins BEFORE clamping
    matched_region_records: list[tuple[str, str, list[BodyEntry], dict[str, str]]] = []
    for region in reinforced_regions or []:
        if not isinstance(region, dict):
            continue
        is_body_sel, target_names = _normalize_selector_body_names(region)
        if not is_body_sel:
            continue  # Non-body selectors are reported by manifest.py
        label = str(region.get("label") or (target_names[0] if target_names else "region"))
        if not target_names:
            notes.append(
                f"Warning: reinforced_region '{label}' has selector.type='body' without a valid non-empty 'name' or 'names'; skipped."
            )
            continue

        raw_ov, is_explicit_solid = _resolve_region_overrides_with_meta(region)
        if not raw_ov:
            notes.append(f"Intent reinforced_region '{label}' declares no actionable slicer overrides; skipped.")
            continue

        if global_spiral_override:
            notes.append(
                f"Warning: override_intent=True enabled spiral_mode='1'; skipped per-body reinforced_region '{label}'."
            )
            continue

        effective_ov = dict(raw_ov)
        if override_intent and caller_ov:
            skipped_keys: list[str] = []
            for k in list(effective_ov):
                if k in caller_ov or (k == "internal_solid_infill_pattern" and "sparse_infill_density" in caller_ov):
                    skipped_keys.append(k)
                    effective_ov.pop(k, None)
            if skipped_keys:
                notes.append(
                    f"Warning: override_intent=True skipped per-body reinforced_region '{label}' "
                    f"key(s) {skipped_keys} due to explicit caller override."
                )
        if not effective_ov:
            continue

        for target_name in target_names:
            matched = kept_by_name.get(target_name) or kept_by_asm.get(target_name)
            if not matched:
                if target_name in excluded_name_set:
                    skipped_excluded_regions.append({"label": label, "body": target_name})
                    notes.append(
                        f"Skipped reinforced_region '{label}' for excluded body '{target_name}'."
                    )
                else:
                    unmatched_regions.append({"label": label, "body": target_name})
                    notes.append(
                        f"Warning: reinforced_region '{label}' targets body '{target_name}', "
                        f"which was not found in {src.name} (available bodies: {all_body_names})."
                    )
                continue

            for entry in matched:
                if entry.is_component and entry.part_id is not None:
                    docs_for_part = part_doc_map.get((entry.build_object_id, entry.part_id), set())
                    if len(docs_for_part) > 1:
                        notes.append(
                            f"Warning: assembly object {entry.build_object_id} reuses part id {entry.part_id} "
                            f"across multiple external .model files; per-part override for '{target_name}' may apply to both."
                        )
                    key = (entry.build_object_id, entry.part_id)
                    merged, exp_solid = _merge_stricter_overrides(
                        part_overrides.get(key, {}),
                        effective_ov,
                        existing_explicit_solid=part_explicit_solid.get(key, False),
                        incoming_explicit_solid=is_explicit_solid,
                    )
                    part_overrides[key] = merged
                    part_explicit_solid[key] = exp_solid
                else:
                    merged, exp_solid = _merge_stricter_overrides(
                        object_overrides.get(entry.build_object_id, {}),
                        effective_ov,
                        existing_explicit_solid=object_explicit_solid.get(entry.build_object_id, False),
                        incoming_explicit_solid=is_explicit_solid,
                    )
                    object_overrides[entry.build_object_id] = merged
                    object_explicit_solid[entry.build_object_id] = exp_solid

            matched_region_records.append((label, target_name, matched, dict(effective_ov)))

    # 2b. Resolve ManufacturingIntent.features[*].constraints (height-range & body modifiers + advisories)
    existing_lcr_by_idx = _parse_layer_config_ranges(existing_lcr_bytes)
    existing_ranges_by_orig_oid: dict[str, list[tuple[float, float, dict[str, str]]]] = {}
    for old_idx, ranges in existing_lcr_by_idx.items():
        if 1 <= old_idx <= len(orig_ordered_oids):
            existing_ranges_by_orig_oid[orig_ordered_oids[old_idx - 1]] = ranges

    excluded_obj_bboxes: dict[str, dict[str, float]] = {
        oid: bb for oid, bb in orig_local_bboxes.items() if oid not in kept_top_oids
    }
    excluded_world_obj_bboxes: dict[str, dict[str, float]] = {
        oid: bb for oid, bb in orig_world_bboxes.items() if oid not in kept_top_oids
    }
    if features and excluded_parts_by_top:
        with zipfile.ZipFile(src, "r") as zf:
            _, excl_part_world, excl_part_local = _compute_build_object_bboxes(
                zf,
                root_model,
                kept_top_oids=set(excluded_parts_by_top.keys()),
                include_only_parts_by_top=excluded_parts_by_top,
            )
        for oid, bb in excl_part_local.items():
            excluded_obj_bboxes[f"{oid}#excluded_parts"] = bb
        for oid, bb in excl_part_world.items():
            excluded_world_obj_bboxes[f"{oid}#excluded_parts"] = bb

    range_specs_by_oid: dict[str, list[dict[str, Any]]] = {}
    applied_height_ranges: list[dict[str, Any]] = []
    satisfied_constraints: list[dict[str, Any]] = []
    unapplied_constraints: list[dict[str, Any]] = []
    if features:
        (
            range_specs_by_oid,
            applied_height_ranges,
            satisfied_constraints,
            unapplied_constraints,
        ) = _resolve_feature_constraints(
            features,
            kept_bodies=kept_bodies,
            kept_top_oids_ordered=kept_top_oids_ordered,
            obj_bboxes=local_obj_bboxes,
            world_obj_bboxes=obj_bboxes,
            excluded_obj_bboxes=excluded_obj_bboxes,
            excluded_world_obj_bboxes=excluded_world_obj_bboxes,
            existing_ranges_by_orig_oid=existing_ranges_by_orig_oid,
            global_process=global_process,
            machine_cfg=machine_cfg,
            design_layer_height_mm=design_layer_height_mm,
            layer_height_hints=layer_height_hints,
            caller_overridden_keys=caller_ov,
            override_intent=override_intent,
            global_spiral_override=global_spiral_override,
            object_overrides=object_overrides,
            object_explicit_solid=object_explicit_solid,
            part_overrides=part_overrides,
            part_explicit_solid=part_explicit_solid,
            notes=notes,
        )

    # Clamp final merged overrides against global_process so minimum-style overrides never downgrade global settings
    for oid in list(object_overrides):
        object_overrides[oid] = _clamp_against_global(object_overrides[oid], global_process)
        if not object_overrides[oid]:
            object_overrides.pop(oid, None)
    for key in list(part_overrides):
        part_overrides[key] = _clamp_against_global(part_overrides[key], global_process)
        if not part_overrides[key]:
            part_overrides.pop(key, None)

    for label, target_name, matched, reg_ov in matched_region_records:
        clamped_reg = _clamp_against_global(reg_ov, global_process)
        if not clamped_reg:
            continue
        applied_regions.append({"label": label, "body": target_name, "overrides": clamped_reg})
        kv_summary = ", ".join(f"{k}={v}" for k, v in clamped_reg.items())
        notes.append(f"Applied reinforced_region '{label}' to body '{target_name}': {kv_summary}.")

    has_overrides = bool(object_overrides or part_overrides)
    has_height_ranges = bool(range_specs_by_oid)
    need_lcr_update = has_height_ranges or (bool(existing_lcr_by_idx) and (filter_modified or copies_modified))

    if dry_run or (not filter_modified and not copies_modified and not has_overrides and not need_lcr_update):
        return Prepared3MF(
            modified=False,
            output_path=src,
            all_bodies=all_body_names,
            kept_bodies=kept_names,
            excluded_bodies=excluded_names if filter_modified else [],
            copies=copies,
            applied_regions=applied_regions,
            unmatched_regions=unmatched_regions,
            skipped_excluded_regions=skipped_excluded_regions,
            applied_height_ranges=applied_height_ranges,
            satisfied_constraints=satisfied_constraints,
            unapplied_constraints=unapplied_constraints,
            notes=notes,
        )

    # 3. Write modified temporary .3mf archive without mutating src
    direct_mesh_oids = {b.build_object_id for b in kept_bodies if not b.is_component}
    global_lh = _parse_float_setting((global_process or {}).get("layer_height")) or 0.2

    dst.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(src, "r") as zi:
        updated_models: dict[str, bytes] = {}
        removed_top_oids: set[str] = set()
        if filter_modified:
            updated_models, removed_top_oids = _prune_model_xml_for_exclusions(
                zi,
                root_model,
                kept_top_oids,
                excluded_parts_by_top,
            )

        copy_records: list[tuple[str, str, int, float, float]] = []
        base_shift: tuple[float, float] = (0.0, 0.0)
        final_unique_oids = list(kept_top_oids_ordered)
        if copies_modified:
            root_in = updated_models.get(root_model) or zi.read(root_model)
            dup_root, copy_records, base_shift, final_unique_oids = _duplicate_root_model_for_copies(
                root_in,
                copies=copies,
                obj_bboxes=obj_bboxes,
                bed_size_mm=bed_size_mm,
            )
            updated_models[root_model] = dup_root

        new_ms_bytes: bytes | None = None
        if has_overrides or (filter_modified and existing_ms_bytes is not None):
            new_ms_bytes = _build_or_update_model_settings(
                existing_ms_bytes,
                kept_bodies=kept_bodies,
                removed_top_oids=removed_top_oids,
                removed_part_ids_by_top=removed_part_ids_by_top,
                object_overrides=object_overrides,
                part_overrides=part_overrides,
                notes=notes,
            )
        elif copies_modified and existing_ms_bytes is not None:
            new_ms_bytes = existing_ms_bytes

        if copies_modified and new_ms_bytes is not None and copy_records:
            new_ms_bytes = _clone_model_settings_for_copies(
                new_ms_bytes,
                copy_records,
                direct_mesh_oids=direct_mesh_oids,
                base_shift=base_shift,
            )

        # Build Metadata/layer_config_ranges.xml using 1-based ModelObject indices matching OrcaSlicer bbs_3mf.cpp
        new_lcr_bytes: bytes | None = None
        drop_existing_lcr = False
        if need_lcr_update:
            copy_parent_map = {new_oid: orig_oid for orig_oid, new_oid, _, _, _ in copy_records}
            final_ranges_by_idx: dict[int, list[tuple[float, float, dict[str, str]]]] = {}
            for obj_idx, oid in enumerate(final_unique_oids, start=1):
                src_oid = copy_parent_map.get(oid, oid)
                merged_ranges = _merge_disjoint_height_ranges(
                    existing_ranges_by_orig_oid.get(src_oid, []),
                    range_specs_by_oid.get(src_oid, []),
                    global_lh=global_lh,
                    global_process=global_process,
                )
                if merged_ranges:
                    final_ranges_by_idx[obj_idx] = merged_ranges
            if final_ranges_by_idx:
                new_lcr_bytes = _serialize_layer_config_ranges(
                    final_ranges_by_idx,
                    default_layer_height=global_lh,
                )
            elif existing_lcr_bytes is not None:
                drop_existing_lcr = True

        ct_exts: dict[str, str] = {}
        if new_ms_bytes is not None:
            ct_exts["config"] = "text/plain"
        if new_lcr_bytes is not None:
            ct_exts["xml"] = "application/xml"

        with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zo:
            wrote_ms = False
            wrote_lcr = False
            for item in zi.infolist():
                fname = item.filename
                if fname in updated_models:
                    zo.writestr(fname, updated_models[fname])
                elif fname == MODEL_SETTINGS_PATH and new_ms_bytes is not None:
                    zo.writestr(fname, new_ms_bytes)
                    wrote_ms = True
                elif fname == LAYER_CONFIG_RANGES_PATH and (new_lcr_bytes is not None or drop_existing_lcr):
                    if new_lcr_bytes is not None:
                        zo.writestr(fname, new_lcr_bytes)
                        wrote_lcr = True
                elif fname == CONTENT_TYPES_PATH and ct_exts:
                    zo.writestr(fname, _ensure_content_types_extensions(zi.read(fname), ct_exts))
                else:
                    zo.writestr(item, zi.read(fname))
            if new_ms_bytes is not None and not wrote_ms:
                zo.writestr(MODEL_SETTINGS_PATH, new_ms_bytes)
            if new_lcr_bytes is not None and not wrote_lcr:
                zo.writestr(LAYER_CONFIG_RANGES_PATH, new_lcr_bytes)

    return Prepared3MF(
        modified=True,
        output_path=dst,
        all_bodies=all_body_names,
        kept_bodies=kept_names,
        excluded_bodies=excluded_names,
        copies=copies,
        applied_regions=applied_regions,
        unmatched_regions=unmatched_regions,
        skipped_excluded_regions=skipped_excluded_regions,
        applied_height_ranges=applied_height_ranges,
        satisfied_constraints=satisfied_constraints,
        unapplied_constraints=unapplied_constraints,
        notes=notes,
    )
