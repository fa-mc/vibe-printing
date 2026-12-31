"""3MF inspection, body filtering, and per-body Metadata/model_settings.config modifiers."""

from __future__ import annotations

import copy
import io
import math
import re
import threading
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.sax.saxutils import quoteattr

from .manifest import _INFILL_MAP
from .mesh import MODEL_SETTINGS_PATH, is_printable_part_subtype, parse_model_settings_metadata

CONTENT_TYPES_PATH = "[Content_Types].xml"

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
    """Result of applying body filters and/or per-body reinforced_regions to a .3mf."""

    modified: bool
    output_path: Path
    all_bodies: list[str] = field(default_factory=list)
    kept_bodies: list[str] = field(default_factory=list)
    excluded_bodies: list[str] = field(default_factory=list)
    applied_regions: list[dict[str, Any]] = field(default_factory=list)
    unmatched_regions: list[dict[str, Any]] = field(default_factory=list)
    skipped_excluded_regions: list[dict[str, Any]] = field(default_factory=list)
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


def _ensure_content_types_has_config(ct_bytes: bytes) -> bytes:
    ns_map = _extract_xml_namespaces(ct_bytes)
    try:
        root = ET.fromstring(ct_bytes)
    except ET.ParseError:
        return ct_bytes
    ns = _ns_prefix(root)
    for d in root.findall(f"./{ns}Default"):
        if str(d.attrib.get("Extension", "")).lower() == "config":
            return ct_bytes
    tag = f"{ns}Default" if ns else "Default"
    ET.SubElement(root, tag, {"Extension": "config", "ContentType": "text/plain"})
    if "" not in ns_map and ns:
        ns_map[""] = ns.strip("{}")
    return _serialize_xml_preserving_ns(root, ns_map)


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
    include_bodies: list[str] | None = None,
    exclude_bodies: list[str] | None = None,
    global_process: dict[str, Any] | None = None,
    caller_overridden_keys: set[str] | None = None,
    override_intent: bool = False,
    dry_run: bool = False,
) -> Prepared3MF:
    """Inspect a .3mf, optionally filter bodies and/or emit per-body reinforced_regions into dst.

    Never mutates *src*. Only writes *dst* when *dry_run* is False and filtering or per-body overrides modify the 3MF.
    """
    if not dry_run and src.resolve() == dst.resolve():
        raise ValueError("dst must be a distinct path from src so the source .3mf is never mutated.")

    inc = _normalize_name_list(include_bodies, param_name="include_bodies")
    exc = _normalize_name_list(exclude_bodies, param_name="exclude_bodies")

    with zipfile.ZipFile(src, "r") as zf:
        bodies = _collect_bodies_from_zip(zf)
        entries = set(zf.namelist())
        root_model = _find_root_model_path(zf)
        existing_ms_bytes = zf.read(MODEL_SETTINGS_PATH) if MODEL_SETTINGS_PATH in entries else None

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

    filter_modified = bool(excluded_bodies)
    kept_names = list(dict.fromkeys(b.name for b in kept_bodies))
    excluded_names = list(dict.fromkeys(b.name for b in excluded_bodies))
    if filter_modified:
        notes.append(f"Filtered 3MF bodies: kept {kept_names}; excluded {excluded_names}.")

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
    if dry_run or (not filter_modified and not has_overrides):
        return Prepared3MF(
            modified=False,
            output_path=src,
            all_bodies=all_body_names,
            kept_bodies=kept_names,
            excluded_bodies=excluded_names if filter_modified else [],
            applied_regions=applied_regions,
            unmatched_regions=unmatched_regions,
            skipped_excluded_regions=skipped_excluded_regions,
            notes=notes,
        )

    # 3. Write modified temporary .3mf archive without mutating src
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

        with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zo:
            wrote_ms = False
            for item in zi.infolist():
                fname = item.filename
                if fname in updated_models:
                    zo.writestr(fname, updated_models[fname])
                elif fname == MODEL_SETTINGS_PATH and new_ms_bytes is not None:
                    zo.writestr(fname, new_ms_bytes)
                    wrote_ms = True
                elif fname == CONTENT_TYPES_PATH and new_ms_bytes is not None:
                    zo.writestr(fname, _ensure_content_types_has_config(zi.read(fname)))
                else:
                    zo.writestr(item, zi.read(fname))
            if new_ms_bytes is not None and not wrote_ms:
                zo.writestr(MODEL_SETTINGS_PATH, new_ms_bytes)

    return Prepared3MF(
        modified=True,
        output_path=dst,
        all_bodies=all_body_names,
        kept_bodies=kept_names,
        excluded_bodies=excluded_names,
        applied_regions=applied_regions,
        unmatched_regions=unmatched_regions,
        skipped_excluded_regions=skipped_excluded_regions,
        notes=notes,
    )
