"""Headless slicer orchestrator for OrcaSlicer (primary) and Bambu Studio (fallback)."""

from __future__ import annotations

import hashlib
import json
import re
import struct
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import advisor, geometry, presets, threemf
from .algorithms import apply_bricklayers, apply_nonplanar_infill
from .config import Settings
from .manifest import (
    THREEMF_INTENT_PATH,
    THREEMF_SOURCE_STEP_PATH,
    check_filament_against_manifest,
    discover_intent_for_model,
    is_manufacturing_intent,
    resolve_manifest,
    resolve_manufacturing_intent,
    resolve_print_json,
)

CLI_ERRORS = {
    -2: "invalid parameters",
    -3: "file not found",
    -5: "config file error (bad preset JSON, or filament not compatible with the printer)",
    -6: "unsupported file format in CLI mode (export STEP to STL/3MF first)",
    -17: "process preset not compatible with the printer",
    -21: "object arrange failed",
    -50: "no suitable objects to slice",
    -51: "validation error",
    -52: "object partly outside the plate",
    -61: "filament not compatible with the plate type",
    -63: "objects too close for print-by-object (slice again with arrange=True, or space them out)",
    -100: "slicing error",
    -102: "toolpath in an unprintable area",
    -104: "toolpath outside the plate",
}

PLATE_TYPES = ("Textured PEI Plate", "High Temp Plate", "Cool Plate", "Engineering Plate")
BED_SIZE = 256.0
BED_TEMP_KEYS = {
    "Textured PEI Plate": "textured_plate_temp",
    "High Temp Plate": "hot_plate_temp",
    "Cool Plate": "cool_plate_temp",
    "Engineering Plate": "eng_plate_temp",
}

_EXTRUDER_RE = re.compile(r'(<metadata key="extruder" value=")(\d+)(")')


@dataclass
class SliceResult:
    sliced_file: str
    engine: str
    model: str
    machine: str
    process: str
    filament: str
    filament_type: str
    plate_type: str
    nozzle_temp: str
    bed_temp: str
    layers: int
    print_time: str
    filament_grams: float
    bbox_mm: dict[str, float]
    arranged: bool = True
    copies: int = 1
    overrides: dict[str, list[str]] = field(default_factory=dict)
    post_processors: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    advisories: list[dict[str, Any]] = field(default_factory=list)
    applied_advisories: list[str] = field(default_factory=list)
    layer1_diagnostics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _read_stl(path: Path) -> list[tuple[float, ...]]:
    data = path.read_bytes()
    if len(data) >= 84:
        (count,) = struct.unpack_from("<I", data, 80)
        if 84 + count * 50 == len(data):
            return [struct.unpack_from("<12f", data, 84 + i * 50)[3:] for i in range(count)]
    verts = re.findall(r"vertex\s+(\S+)\s+(\S+)\s+(\S+)", data.decode("ascii", "ignore"))
    nums = [float(c) for vert in verts for c in vert]
    return [tuple(nums[i : i + 9]) for i in range(0, len(nums), 9)]


def _place_stl(src: Path, dst: Path, center_x: float, center_y: float, bed_size: float = BED_SIZE) -> None:
    tris = _read_stl(src)
    xs = [t[i] for t in tris for i in (0, 3, 6)]
    ys = [t[i] for t in tris for i in (1, 4, 7)]
    zs = [t[i] for t in tris for i in (2, 5, 8)]
    half_w, half_d = (max(xs) - min(xs)) / 2, (max(ys) - min(ys)) / 2
    if center_x - half_w < 0 or center_x + half_w > bed_size or center_y - half_d < 0 or center_y + half_d > bed_size:
        raise ValueError(
            f"Model is {2*half_w:.0f} x {2*half_d:.0f} mm; centered at ({center_x}, {center_y}) it would hang off the "
            f"{bed_size:.0f} mm bed."
        )
    dx = center_x - (max(xs) + min(xs)) / 2
    dy = center_y - (max(ys) + min(ys)) / 2
    dz = -min(zs)
    out = bytearray(b"vibe-printing placed copy".ljust(80, b"\0"))
    out += struct.pack("<I", len(tris))
    for t in tris:
        moved = [t[i] + (dx, dy, dz)[i % 3] for i in range(9)]
        out += struct.pack("<12fH", 0.0, 0.0, 0.0, *moved, 0)
    dst.write_bytes(bytes(out))


def _gcode_value(gcode: str, key: str) -> str:
    m = re.search(rf"^; {re.escape(key)} = (.*)$", gcode, re.M)
    return m.group(1).strip().strip('"') if m else ""


def _pick(value: str, index: int | None, sep: str = ",") -> str:
    if index is None:
        return value
    parts = [p.strip().strip('"') for p in value.split(sep)]
    return parts[index] if 0 <= index < len(parts) else value


def _as_setting(value: Any, current: Any) -> Any:
    def one(v: Any) -> str:
        if isinstance(v, bool):
            return "1" if v else "0"
        return str(v)

    if isinstance(value, list):
        return [one(v) for v in value]
    if isinstance(current, list):
        return [one(value)] * max(len(current), 1)
    return one(value)


def apply_overrides(
    overrides: dict[str, Any],
    machine: dict[str, Any],
    process: dict[str, Any],
    filament: dict[str, Any],
) -> dict[str, list[str]]:
    changed: dict[str, list[str]] = {"process": [], "filament": [], "machine": []}
    for key, value in (overrides or {}).items():
        for kind, data in (("process", process), ("filament", filament), ("machine", machine)):
            if key in data:
                data[key] = _as_setting(value, data[key])
                changed[kind].append(key)
                break
        else:
            kind, data = ("filament", filament) if advisor.is_filament_key(key) else ("process", process)
            data[key] = _as_setting(value, [""] if kind == "filament" else "")
            changed[kind].append(key)
    return changed


def _same(a: Any, b: Any) -> bool:
    return advisor.same_setting_value(a, b)


def verify_overrides(gcode: str, overrides: dict[str, Any], idx: int | None) -> tuple[list[str], list[str]]:
    unknown: list[str] = []
    mismatched: list[str] = []
    for key, value in (overrides or {}).items():
        gcode_key = "wall_sequence" if key == "wall_infill_order" else key
        actual = _gcode_value(gcode, gcode_key)
        if not actual and not re.search(rf"^; {re.escape(gcode_key)} = ", gcode, re.M):
            unknown.append(key)
            continue
        want_raw = _as_setting(value, "")
        want = want_raw[0] if isinstance(want_raw, list) else str(want_raw)
        if key == "wall_infill_order":
            want = want.replace("/infill", "").replace("infill/", "").strip()
        # Check exact scalar match first so comma-containing scalars (e.g. bed_exclude_area) aren't split.
        if _same(actual, want):
            continue
        matched = False
        if idx is not None:
            for sep in (",", ";"):
                if sep in actual and _same(_pick(actual, idx, sep), want):
                    matched = True
                    break
        if not matched:
            got = _pick(actual, idx, ",") if (idx is not None and "," in actual) else actual
            mismatched.append(f"{key}: asked {want!r}, sliced with {got!r}")
    return unknown, mismatched


def _changed_vs_system(settings: Settings, kind: str, data: dict[str, Any], engine: str) -> list[str]:
    ancestor = data.get("inherits") or ""
    if not ancestor:
        return []
    base = presets.resolve(settings, kind, ancestor, engine=engine)
    return sorted(k for k, v in data.items() if k not in presets._META_KEYS and k in base and base[k] != v)


def _filament_slots_used(model: Path) -> set[int]:
    with zipfile.ZipFile(model) as z:
        names = set(z.namelist())
        if "Metadata/model_settings.config" not in names:
            return set()
        cfg_bytes = z.read("Metadata/model_settings.config")
        painted = any(n.startswith("3D/") and n.endswith(".model") and b"paint_color" in z.read(n) for n in names)
    if painted:
        raise ValueError("This 3MF has multi-colour painting; slice_model only handles single-filament jobs.")

    def _pos_extruder(el: ET.Element) -> int | None:
        for meta in el.findall("./metadata"):
            if meta.attrib.get("key") == "extruder":
                try:
                    val = int(str(meta.attrib.get("value", "")).strip())
                    if val > 0:
                        return val
                except ValueError:
                    pass
        return None

    try:
        root = ET.fromstring(cfg_bytes)
        slots: set[int] = set()
        for obj_el in root.findall("./object"):
            obj_ext = _pos_extruder(obj_el)
            printable_parts = [
                p for p in obj_el.findall("./part")
                if not str(p.attrib.get("subtype", "")).strip()
                or str(p.attrib.get("subtype", "")).strip() == "normal_part"
            ]
            if printable_parts:
                for p in printable_parts:
                    p_ext = _pos_extruder(p)
                    eff = p_ext if p_ext is not None else obj_ext
                    if eff is not None:
                        slots.add(eff)
            elif obj_ext is not None:
                slots.add(obj_ext)
        return slots
    except ET.ParseError:
        cfg = cfg_bytes.decode("utf-8", "ignore")
        return {int(m.group(2)) for m in _EXTRUDER_RE.finditer(cfg)}


def _remap_to_slot1(src: Path, dst: Path) -> None:
    with zipfile.ZipFile(src) as zi, zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zo:
        for item in zi.infolist():
            data = zi.read(item.filename)
            if item.filename == "Metadata/model_settings.config":
                data = _EXTRUDER_RE.sub(r"\g<1>1\g<3>", data.decode("utf-8")).encode("utf-8")
            zo.writestr(item, data)


def _rewrite_3mf_entries(
    sliced: Path,
    *,
    diffs: dict[str, list[str]],
    slot: int,
    new_gcode: str | None = None,
    preserve_intent_bytes: bytes | None = None,
    preserve_step_bytes: bytes | None = None,
) -> None:
    """Update different_settings_to_system, optional G-code/MD5, and preserve CAD intent/STEP."""
    tmp = sliced.with_suffix(".tmp")
    gcode_bytes = new_gcode.replace("\r\n", "\n").encode("utf-8") if new_gcode is not None else None
    new_md5 = hashlib.md5(gcode_bytes).hexdigest().upper().encode("utf-8") if gcode_bytes is not None else None

    with zipfile.ZipFile(sliced) as zi, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zo:
        seen: set[str] = set()
        for item in zi.infolist():
            seen.add(item.filename)
            data = zi.read(item.filename)
            if item.filename == "Metadata/project_settings.config":
                cfg = json.loads(data)
                n_fil = len(cfg.get("filament_settings_id", [])) or 1
                lst = list(cfg.get("different_settings_to_system", []))
                lst += [""] * (n_fil + 2 - len(lst))

                def add(i: int, keys: list[str]) -> None:
                    cur = [k for k in lst[i].split(";") if k]
                    lst[i] = ";".join(cur + [k for k in keys if k not in cur])

                add(0, diffs["process"])
                add(slot, diffs["filament"])
                add(len(lst) - 1, diffs["machine"])
                cfg["different_settings_to_system"] = lst
                data = json.dumps(cfg, indent=4).encode("utf-8")
            elif gcode_bytes is not None and item.filename == "Metadata/plate_1.gcode":
                data = gcode_bytes
            elif new_md5 is not None and item.filename == "Metadata/plate_1.gcode.md5":
                data = new_md5
            zo.writestr(item, data)
        if preserve_intent_bytes is not None and THREEMF_INTENT_PATH not in seen:
            zo.writestr(THREEMF_INTENT_PATH, preserve_intent_bytes)
        if preserve_step_bytes is not None and THREEMF_SOURCE_STEP_PATH not in seen:
            zo.writestr(THREEMF_SOURCE_STEP_PATH, preserve_step_bytes)
    tmp.replace(sliced)


def _run_post_processors(
    gcode: str,
    post_processors: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    reports: list[dict[str, Any]] = []
    cur = gcode
    for spec in post_processors:
        name = spec["name"]
        params = spec.get("params") or {}
        if name == "bricklayers":
            cur, stats = apply_bricklayers(cur, **params)
            reports.append({"name": "bricklayers", **asdict(stats)})
        elif name == "nonplanar_infill":
            cur, stats = apply_nonplanar_infill(cur, **params)
            reports.append({"name": "nonplanar_infill", **asdict(stats)})
        elif name == "external_script":
            script = Path(params["script"]).resolve()
            if not script.is_file():
                raise FileNotFoundError(f"Post-processor script not found: {script}")
            extra_args = [str(a) for a in params.get("args", [])]
            with tempfile.NamedTemporaryFile("w", suffix=".gcode", encoding="utf-8", delete=False) as tf:
                tf.write(cur)
                tmp_path = Path(tf.name)
            try:
                subprocess.run([sys.executable, str(script), str(tmp_path), *extra_args], check=True, timeout=180)
                cur = tmp_path.read_text(encoding="utf-8", errors="ignore")
            finally:
                tmp_path.unlink(missing_ok=True)
            reports.append({"name": "external_script", "script": str(script), "args": extra_args})
        else:
            raise ValueError(f"Unsupported post-processor: {name!r}")
    return cur, reports


def _select_plate_one(root: ET.Element) -> ET.Element | None:
    plates = root.findall("./plate")
    if not plates:
        return None
    for plate in plates:
        for meta in plate.findall("./metadata"):
            if meta.attrib.get("key") == "index" and str(meta.attrib.get("value", "")).strip() == "1":
                return plate
    return plates[0]


def _used_filaments(z: zipfile.ZipFile) -> list[dict[str, Any]]:
    try:
        raw = z.read("Metadata/slice_info.config")
    except KeyError:
        return []
    out: list[dict[str, Any]] = []
    try:
        root = ET.fromstring(raw)
        plate = _select_plate_one(root)
        if plate is None:
            return []
        for fil in plate.findall("./filament"):
            try:
                used_g = float(fil.attrib.get("used_g", 0) or 0)
            except ValueError:
                used_g = 0.0
            if used_g <= 0.0:
                continue
            try:
                fid = int(fil.attrib.get("id", 0) or 0)
            except ValueError:
                fid = 0
            out.append({
                "id": fid,
                "type": fil.attrib.get("type", ""),
                "color": fil.attrib.get("color", ""),
                "used_g": used_g,
            })
        return out
    except ET.ParseError:
        info = raw.decode("utf-8", "ignore")
        for m in re.finditer(r"<filament ([^>]*)/>", info):
            attrs = dict(re.findall(r'(\w+)="([^"]*)"', m.group(1)))
            try:
                used_g = float(attrs.get("used_g", 0) or 0)
            except ValueError:
                used_g = 0.0
            if used_g <= 0.0:
                continue
            try:
                fid = int(attrs.get("id", 0) or 0)
            except ValueError:
                fid = 0
            out.append({
                "id": fid,
                "type": attrs.get("type", ""),
                "color": attrs.get("color", ""),
                "used_g": used_g,
            })
        return out


def _parse_float_csv(raw: str) -> list[float]:
    vals: list[float] = []
    for part in raw.split(","):
        m = re.search(r"[-+]?\d+(?:\.\d+)?", part)
        if m:
            try:
                vals.append(float(m.group(0)))
            except ValueError:
                pass
    return vals


def _parse_gcode_weight_list(gcode: str) -> list[float]:
    m = re.search(r"^;\s*filament used \[g\]\s*[:=]\s*(.+)$", gcode, re.M)
    if m:
        return _parse_float_csv(m.group(1))
    m_tot = re.search(r"^;\s*total filament weight \[g\]\s*[:=]\s*(.+)$", gcode, re.M)
    if m_tot:
        return _parse_float_csv(m_tot.group(1))
    return []


def _parse_gcode_total_grams(gcode: str) -> float:
    m = re.search(r"^;\s*total filament weight \[g\]\s*[:=]\s*(.+)$", gcode, re.M)
    if m:
        nums = _parse_float_csv(m.group(1))
        if nums:
            return round(sum(v for v in nums if v > 0.0), 2)
    per_slot = _parse_gcode_weight_list(gcode)
    if per_slot:
        return round(sum(v for v in per_slot if v > 0.0), 2)
    return 0.0


def _parse_flushed_grams(z: zipfile.ZipFile, gcode: str) -> float:
    """Parse informational flush/purge weight subset (already included in filament_grams)."""
    if "Metadata/slice_info.config" in z.namelist():
        try:
            root = ET.fromstring(z.read("Metadata/slice_info.config"))
            plate = _select_plate_one(root)
            if plate is not None:
                for meta in plate.findall("./metadata"):
                    if meta.attrib.get("key") in ("flushed_weight", "flush_weight", "weight_flushed"):
                        try:
                            val = float(meta.attrib.get("value", 0) or 0)
                            if val > 0.0:
                                return round(val, 2)
                        except ValueError:
                            pass
        except ET.ParseError:
            pass
    for pat in (
        r"^;\s*(?:total )?flush(?:ed)? weight \[g\]\s*[:=]\s*(.+)$",
        r"^;\s*filament flushed \[g\]\s*[:=]\s*(.+)$",
    ):
        m = re.search(pat, gcode, re.M | re.I)
        if m:
            nums = _parse_float_csv(m.group(1))
            if nums:
                return round(sum(v for v in nums if v > 0.0), 2)
    return 0.0


def _print_footprint(gcode: str) -> dict[str, float]:
    body = gcode.split("; CHANGE_LAYER", 1)[-1]
    pts = re.findall(r"^G1 X([\d.]+) Y([\d.]+) E", body, re.M)
    if not pts:
        return {}
    xs = [float(x) for x, _ in pts]
    ys = [float(y) for _, y in pts]
    return {"x_min": min(xs), "x_max": max(xs), "y_min": min(ys), "y_max": max(ys)}


def _pick_engine_exe(settings: Settings, engine: str) -> Path:
    if engine == "orca":
        if not settings.orca_exe:
            raise FileNotFoundError("OrcaSlicer executable not found. Set ORCA_SLICER_EXE or install OrcaSlicer.")
        return settings.orca_exe
    if engine == "bambu":
        if not settings.bambu_exe:
            raise FileNotFoundError("Bambu Studio executable not found. Set BAMBU_STUDIO_EXE or install Bambu Studio.")
        return settings.bambu_exe
    raise ValueError(f"engine must be 'orca' or 'bambu', got {engine!r}")


def slice_model(
    settings: Settings,
    model_path: str | None = None,
    filament: str | None = None,
    process: str | None = None,
    machine: str | None = None,
    *,
    manifest_path: str | None = None,
    plate_type: str | None = None,
    center_x: float | None = None,
    center_y: float | None = None,
    overrides: dict[str, Any] | None = None,
    algorithms: list[str | dict[str, Any]] | None = None,
    arrange: bool | None = None,
    engine: str | None = None,
    allow_excluded_material: bool = False,
    override_intent: bool = False,
    advisory_mode: str = "suggest",
    include_bodies: list[str] | None = None,
    exclude_bodies: list[str] | None = None,
    copies: int | None = None,
) -> SliceResult:
    if advisory_mode not in ("suggest", "auto", "off"):
        raise ValueError(f"advisory_mode must be 'suggest', 'auto', or 'off', got {advisory_mode!r}")
    notes: list[str] = []
    manifest_obj = None
    explicit_model = None
    if model_path:
        raw_m = Path(model_path)
        explicit_model = raw_m if raw_m.is_absolute() else (settings.workspace_root / raw_m).resolve()

    explicit_man_path = None
    if manifest_path:
        raw_man = Path(manifest_path)
        explicit_man_path = raw_man if raw_man.is_absolute() else (settings.workspace_root / raw_man).resolve()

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

    # Unified designer-first target & settings merge:
    #   override_intent=False (default): designer targets & settings win over conflicting caller requests.
    #   override_intent=True: caller targets/bundles/overrides may replace designer metadata (logged as warning).
    merge_plan = advisor.merge_intent_and_caller_settings(
        manifest_obj=manifest_obj,
        caller_algorithms=algorithms,
        caller_overrides=overrides,
        override_intent=override_intent,
        caller_machine=machine,
        caller_process=process,
        caller_filament=filament,
        caller_plate_type=plate_type,
        caller_arrange=arrange,
        caller_copies=copies,
        default_machine=settings.default_machine,
        default_process=settings.default_process,
        default_plate_type="Textured PEI Plate",
        default_arrange=True,
    )
    machine = merge_plan.machine
    process = merge_plan.process
    filament = merge_plan.filament
    plate_type = merge_plan.plate_type
    arrange = merge_plan.arrange
    eff_copies = merge_plan.copies

    if not model.is_file():
        raise FileNotFoundError(f"Model not found: {model}")
    is_3mf = model.suffix.lower() == ".3mf"
    is_stl = model.suffix.lower() == ".stl"
    if (include_bodies is not None or exclude_bodies is not None) and not is_3mf:
        raise ValueError("include_bodies and exclude_bodies are only supported for .3mf models.")
    if (center_x is not None or center_y is not None) and eff_copies > 1:
        raise ValueError("center_x/center_y placement is only supported when copies=1.")
    if eff_copies > 1 and not (is_3mf or is_stl):
        raise ValueError(f"copies > 1 is only supported for .3mf and .stl models, got {model.suffix!r}.")
    if not filament:
        raise ValueError("filament is required (either directly or in the manifest).")
    if plate_type not in PLATE_TYPES:
        raise ValueError(f"plate_type must be one of {PLATE_TYPES}")

    chosen_engine = engine or settings.default_engine
    exe = _pick_engine_exe(settings, chosen_engine)

    combined_overrides = dict(merge_plan.combined_overrides)
    locked_keys = dict(merge_plan.locked_keys)
    post_processors = list(merge_plan.post_processors)
    adaptive_specs = list(merge_plan.adaptive_specs)
    conflict_advs = list(merge_plan.conflict_advisories)
    notes.extend(merge_plan.conflict_notes)

    caller_overridden_keys = set(merge_plan.caller_overridden_keys)

    body_regions = [
        r
        for r in (manifest_obj.reinforced_regions if manifest_obj else [])
        if isinstance(r, dict)
        and isinstance(r.get("selector"), dict)
        and str((r.get("selector") or {}).get("type", "")).strip() == "body"
    ]
    features = list(manifest_obj.features) if manifest_obj else []
    design_lh = manifest_obj.design_layer_height_mm if manifest_obj else None
    lh_hints = manifest_obj.layer_height_hints if manifest_obj else None
    if body_regions and not is_3mf:
        labels = [
            str(r.get("label") or (r.get("selector") or {}).get("name") or "region")
            for r in body_regions
        ]
        notes.append(
            f"Intent declares body reinforced_regions ({', '.join(labels)}), which require a .3mf model; "
            f"slicing {model.suffix or 'model'} globally."
        )

    effective_advisory_mode = advisory_mode
    auto_min_severity = "suggestion"
    for spec in adaptive_specs:
        if spec.get("name") == "geometry_auto":
            effective_advisory_mode = "auto"
            auto_min_severity = str((spec.get("params") or {}).get("min_severity") or "suggestion")

    # Resolve presets and check compatibility BEFORE flattening inherits='' for Orca CLI
    m_raw = presets.resolve(settings, "machine", machine, engine=chosen_engine, flatten_for_cli=False)
    p_raw = presets.resolve(settings, "process", process, engine=chosen_engine, flatten_for_cli=False)
    f_raw = presets.resolve(settings, "filament", filament, engine=chosen_engine, flatten_for_cli=False)
    problems = presets.check_compatible(m_raw, p_raw, [f_raw])
    if problems:
        raise ValueError("Preset combination rejected: " + "; ".join(problems))
    if manifest_obj:
        notes.extend(
            check_filament_against_manifest(
                f_raw,
                manifest_obj,
                allow_excluded_material=allow_excluded_material,
            )
        )

    bed_xy, _ = geometry.parse_bed_geometry(m_raw)
    need_stage_3mf = (
        is_3mf
        and (
            bool(body_regions)
            or bool(features)
            or include_bodies is not None
            or exclude_bodies is not None
            or eff_copies > 1
        )
    )
    need_stl_as_3mf = is_stl and (eff_copies > 1 or bool(features))

    with tempfile.TemporaryDirectory(prefix="vibe-printing-3mf-") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        stl_base_3mf: Path | None = None
        if need_stl_as_3mf:
            stl_cx = center_x if center_x is not None else (BED_SIZE / 2 if center_y is not None else None)
            stl_cy = center_y if center_y is not None else (BED_SIZE / 2 if center_x is not None else None)
            stl_base_3mf = threemf.stl_to_3mf(
                model,
                tmp_dir / f"{model.stem}-base.3mf",
                center_x=stl_cx,
                center_y=stl_cy,
            )

        analysis_model = model
        if is_3mf and (include_bodies is not None or exclude_bodies is not None or eff_copies > 1):
            if effective_advisory_mode != "off":
                analysis_prep = threemf.prepare_3mf_for_slicing(
                    model,
                    tmp_dir / f"analysis-{model.name}",
                    include_bodies=include_bodies,
                    exclude_bodies=exclude_bodies,
                    copies=eff_copies,
                    bed_size_mm=bed_xy,
                )
                analysis_model = analysis_prep.output_path
            else:
                # Validate filters/copies early before preset/job setup; single final write runs once p is resolved.
                threemf.prepare_3mf_for_slicing(
                    model,
                    model,
                    include_bodies=include_bodies,
                    exclude_bodies=exclude_bodies,
                    copies=eff_copies,
                    bed_size_mm=bed_xy,
                    dry_run=True,
                )
        elif stl_base_3mf is not None and eff_copies > 1 and effective_advisory_mode != "off":
            stl_analysis_prep = threemf.prepare_3mf_for_slicing(
                stl_base_3mf,
                tmp_dir / f"analysis-{model.stem}.3mf",
                copies=eff_copies,
                bed_size_mm=bed_xy,
            )
            analysis_model = stl_analysis_prep.output_path

        # Pre-slice geometry + material inspection (pure Python, <200ms)
        preflight_advisories: list[advisor.Advisory] = []
        applied_advisories: list[str] = []
        if effective_advisory_mode != "off" and model.suffix.lower() in (".stl", ".3mf"):
            m_chk, p_chk, f_chk = dict(m_raw), dict(p_raw), dict(f_raw)
            apply_overrides(combined_overrides, m_chk, p_chk, f_chk)
            brim_w = advisor._read_float(p_chk, "brim_width", 5.0) or 5.0
            try:
                geom = geometry.analyze_model_geometry(analysis_model, machine_cfg=m_chk, brim_width_mm=brim_w)
                preflight_advisories = advisor.evaluate_advisories(
                    geom,
                    machine_cfg=m_chk,
                    process_cfg=p_chk,
                    filament_cfg=f_chk,
                    plate_type=plate_type,
                    locked_keys=locked_keys,
                )
                ef_advs = advisor.evaluate_intent_advisories(
                    manifest_obj,
                    process_cfg=p_chk,
                    locked_keys=locked_keys,
                )
                if ef_advs:
                    preflight_advisories.extend(ef_advs)
                if effective_advisory_mode == "auto":
                    auto_ov, applied_advisories = advisor.collect_auto_overrides(
                        preflight_advisories,
                        min_severity=auto_min_severity,
                    )
                    added = {k: v for k, v in auto_ov.items() if k not in combined_overrides}
                    if added:
                        combined_overrides.update(added)
                        notes.append(f"geometry_auto applied {applied_advisories}: {added}")
                applied_set = set(applied_advisories)
                for adv in preflight_advisories:
                    if adv.severity == "critical" or (adv.severity == "warning" and adv.id not in applied_set):
                        notes.append(f"[Advisory:{adv.severity}] {adv.title} — {adv.reason}")
            except Exception as exc:  # noqa: BLE001
                notes.append(f"Preflight geometry analysis skipped: {exc}")
        if effective_advisory_mode != "off":
            inv_advs = advisor.evaluate_inventory_advisories(
                settings,
                filament_name=filament,
                material_family=advisor.normalize_material_family(f_raw.get("filament_type")),
            )
            if inv_advs:
                preflight_advisories.extend(inv_advs)
                for adv in inv_advs:
                    if adv.severity in ("critical", "warning"):
                        notes.append(f"[Advisory:{adv.severity}] {adv.title} — {adv.reason}")
        if conflict_advs:
            preflight_advisories.extend(conflict_advs)

        m = presets.resolve(settings, "machine", machine, engine=chosen_engine, flatten_for_cli=True)
        p = presets.resolve(settings, "process", process, engine=chosen_engine, flatten_for_cli=True)
        f = presets.resolve(settings, "filament", filament, engine=chosen_engine, flatten_for_cli=True)
        presets.ensure_cli_compatibility(m, p, [f])
        changed = apply_overrides(combined_overrides, m, p, f)

        model_in = model
        model_in_is_3mf = is_3mf
        preserve_intent_bytes = manifest_obj.raw_intent_bytes if manifest_obj else None
        preserve_step_bytes: bytes | None = None
        unapplied_feature_constraints: list[dict[str, Any]] = []
        stl_placed_via_3mf = False
        if is_3mf:
            with zipfile.ZipFile(model) as mz:
                if THREEMF_SOURCE_STEP_PATH in mz.namelist():
                    preserve_step_bytes = mz.read(THREEMF_SOURCE_STEP_PATH)
                if preserve_intent_bytes is None and THREEMF_INTENT_PATH in mz.namelist():
                    preserve_intent_bytes = mz.read(THREEMF_INTENT_PATH)
            if need_stage_3mf:
                prep = threemf.prepare_3mf_for_slicing(
                    model,
                    tmp_dir / model.name,
                    reinforced_regions=body_regions,
                    features=features,
                    include_bodies=include_bodies,
                    exclude_bodies=exclude_bodies,
                    copies=eff_copies,
                    global_process=p,
                    machine_cfg=m,
                    design_layer_height_mm=design_lh,
                    layer_height_hints=lh_hints,
                    bed_size_mm=bed_xy,
                    caller_overridden_keys=caller_overridden_keys,
                    override_intent=override_intent,
                )
                model_in = prep.output_path
                notes.extend(prep.notes)
                unapplied_feature_constraints = prep.unapplied_constraints
        elif stl_base_3mf is not None:
            prep = threemf.prepare_3mf_for_slicing(
                stl_base_3mf,
                tmp_dir / f"{model.stem}.3mf",
                features=features,
                copies=eff_copies,
                global_process=p,
                machine_cfg=m,
                design_layer_height_mm=design_lh,
                layer_height_hints=lh_hints,
                bed_size_mm=bed_xy,
                caller_overridden_keys=caller_overridden_keys,
                override_intent=override_intent,
            )
            notes.extend(prep.notes)
            unapplied_feature_constraints = prep.unapplied_constraints
            if prep.modified:
                model_in = prep.output_path
                model_in_is_3mf = True
                if center_x is not None or center_y is not None:
                    stl_placed_via_3mf = True
                    arrange = False

        if unapplied_feature_constraints:
            feat_advs = advisor.evaluate_intent_advisories(
                None,
                unapplied_constraints=unapplied_feature_constraints,
            )
            preflight_advisories.extend(feat_advs)
        if preflight_advisories:
            preflight_advisories.sort(key=lambda a: (advisor.SEVERITY_ORDER.get(a.severity, 9), a.id))

        if model_in_is_3mf:
            slots = _filament_slots_used(model_in)
            if len(slots) > 1:
                raise ValueError(
                    f"Objects in this 3MF use filament slots {sorted(slots)}; slice_model only handles single-filament jobs."
                )
        else:
            slots = set()

        settings.output_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        n = 1
        while True:
            job_dir = settings.output_dir / (stamp if n == 1 else f"{stamp}-{n}")
            try:
                job_dir.mkdir(parents=False, exist_ok=False)
                break
            except FileExistsError:
                n += 1

        mp = presets.write_json("machine", m, job_dir / "presets")
        pp = presets.write_json("process", p, job_dir / "presets")
        fp = presets.write_json("filament", f, job_dir / "presets")

        settings.orca_datadir.mkdir(parents=True, exist_ok=True)
        args = [str(exe)]
        if chosen_engine == "orca":
            args += ["--datadir", str(settings.orca_datadir)]
        args += ["--debug", "1", "--slice", "0", "--curr-bed-type", plate_type]

        if model_in_is_3mf and slots and slots != {1}:
            slot1_in = job_dir / f"{model.stem}-slot1.3mf"
            _remap_to_slot1(model_in, slot1_in)
            model_in = slot1_in
            notes.append(
                f"Objects were on filament slot {slots.pop()}; moved to slot 1 so the {filament!r} preset applies."
            )

        if (center_x is not None or center_y is not None) and not stl_placed_via_3mf:
            if model_in_is_3mf or model.suffix.lower() != ".stl":
                raise ValueError("center_x/center_y placement is only supported for STL models")
            model_in = job_dir / f"{model.stem}-placed.stl"
            _place_stl(
                model,
                model_in,
                center_x if center_x is not None else BED_SIZE / 2,
                center_y if center_y is not None else BED_SIZE / 2,
            )
            arrange = False

        args += ["--arrange", "1" if arrange else "0"]
        out_name = f"{model.stem}.gcode.3mf"
        args += [
            "--load-settings", f"{mp};{pp}",
            "--load-filaments", str(fp),
            "--outputdir", str(job_dir),
            "--export-3mf", out_name,
            str(model_in),
        ]

        proc = subprocess.run(args, capture_output=True, text=True, cwd=str(job_dir), timeout=900)
        rc = proc.returncode - (1 << 32) if proc.returncode >= (1 << 31) else proc.returncode
        result_json = job_dir / "result.json"
        detail = ""
        if result_json.is_file():
            detail = json.loads(result_json.read_text(encoding="utf-8")).get("error_string", "")
        out_file = job_dir / out_name
        if rc != 0 or not out_file.is_file():
            reason = CLI_ERRORS.get(rc, "unknown error")
            raise RuntimeError(f"{chosen_engine} CLI failed with exit code {rc} ({reason}). {detail}".strip())

    diffs = {
        kind: sorted(set(_changed_vs_system(settings, kind, raw, chosen_engine)) | set(changed[kind]))
        for kind, raw in (("process", p_raw), ("filament", f_raw), ("machine", m_raw))
    }

    with zipfile.ZipFile(out_file) as z:
        gcode = z.read("Metadata/plate_1.gcode").decode("utf-8", "ignore")
        used = _used_filaments(z)

    idx = used[0]["id"] - 1 if len(used) == 1 else None
    unknown, mismatched = verify_overrides(gcode, combined_overrides, idx)
    if unknown:
        raise ValueError(
            f"{chosen_engine} doesn't recognise setting(s) {unknown}. Use search_settings to look up exact keys. Output in {job_dir}."
        )
    notes += [f"Override not applied as asked — {m}" for m in mismatched]

    post_reports: list[dict[str, Any]] = []
    final_gcode: str | None = None
    if post_processors:
        final_gcode, post_reports = _run_post_processors(gcode, post_processors)
        gcode = final_gcode

    _rewrite_3mf_entries(
        out_file,
        diffs=diffs,
        slot=1,
        new_gcode=final_gcode,
        preserve_intent_bytes=preserve_intent_bytes,
        preserve_step_bytes=preserve_step_bytes,
    )

    layers = re.search(r"; total layer number: (\d+)", gcode)
    est = re.search(r"total estimated time: ([^\n;]+)", gcode)
    grams = sum(u["used_g"] for u in used)
    if not grams:
        grams = _parse_gcode_total_grams(gcode)

    fil_type_str = _pick(_gcode_value(gcode, "filament_type"), idx, ";")
    layer1_diag = geometry.analyze_layer1_gcode(gcode)
    if effective_advisory_mode != "off":
        bot_pat = _gcode_value(gcode, "bottom_surface_pattern") or str(p.get("bottom_surface_pattern") or "monotonic")
        l1_adv = advisor.evaluate_layer1_gcode_advisory(
            layer1_diag,
            bottom_surface_pattern=bot_pat,
            material_family=advisor.normalize_material_family(fil_type_str),
        )
        if l1_adv is not None and not any(a.id == "circular_bottom_surface_pattern" for a in preflight_advisories):
            preflight_advisories.append(l1_adv)
            notes.append(f"[Advisory:{l1_adv.severity}] {l1_adv.title} — {l1_adv.reason}")

    applied_set = set(applied_advisories)
    return SliceResult(
        sliced_file=str(out_file),
        engine=chosen_engine,
        model=str(model),
        machine=machine,
        process=process,
        filament=filament,
        filament_type=fil_type_str,
        plate_type=plate_type,
        nozzle_temp=_pick(_gcode_value(gcode, "nozzle_temperature"), idx),
        bed_temp=_pick(_gcode_value(gcode, BED_TEMP_KEYS[plate_type]), idx),
        layers=int(layers.group(1)) if layers else 0,
        print_time=est.group(1).strip() if est else "",
        filament_grams=round(grams, 2),
        bbox_mm=_print_footprint(gcode),
        arranged=arrange,
        copies=eff_copies,
        overrides={k: v for k, v in changed.items() if v},
        post_processors=post_reports,
        notes=notes,
        advisories=[{**a.to_dict(), "applied": a.id in applied_set} for a in preflight_advisories],
        applied_advisories=applied_advisories,
        layer1_diagnostics=layer1_diag,
    )


def compare_slices(
    settings: Settings,
    model_path: str,
    filament: str,
    variants: list[dict[str, Any]],
    *,
    process: str | None = None,
    machine: str | None = None,
    plate_type: str | None = None,
    engine: str | None = None,
    override_intent: bool = False,
    advisory_mode: str = "suggest",
    include_bodies: list[str] | None = None,
    exclude_bodies: list[str] | None = None,
    copies: int | None = None,
) -> list[dict[str, Any]]:
    """Slice a model across multiple algorithm/setting variants and return comparable summaries."""
    results = []
    for var in variants:
        label = var.get("name") or f"variant_{len(results) + 1}"
        res = slice_model(
            settings,
            model_path=model_path,
            filament=var.get("filament", filament),
            process=var.get("process", process),
            machine=var.get("machine", machine),
            plate_type=var.get("plate_type", plate_type),
            overrides=var.get("overrides"),
            algorithms=var.get("algorithms"),
            arrange=var.get("arrange"),
            engine=var.get("engine", engine),
            allow_excluded_material=bool(var.get("allow_excluded_material", False)),
            override_intent=bool(var.get("override_intent", override_intent)),
            advisory_mode=var.get("advisory_mode", advisory_mode),
            include_bodies=var.get("include_bodies", include_bodies),
            exclude_bodies=var.get("exclude_bodies", exclude_bodies),
            copies=var.get("copies", copies),
        )
        results.append({"variant": label, **res.to_dict()})
    return results


def read_sliced_summary(sliced_file: str) -> dict[str, Any]:
    with zipfile.ZipFile(sliced_file) as z:
        gcode = z.read("Metadata/plate_1.gcode").decode("utf-8", "ignore")
        used = _used_filaments(z)
        flushed_g = _parse_flushed_grams(z, gcode)
    per_slot: dict[int, float] = {}
    for u in used:
        fid = int(u["id"])
        per_slot[fid] = round(per_slot.get(fid, 0.0) + float(u["used_g"]), 2)
    if not per_slot:
        gcode_list = _parse_gcode_weight_list(gcode)
        for slot_idx, val in enumerate(gcode_list, start=1):
            if val > 0.0:
                per_slot[slot_idx] = round(val, 2)
    total_grams = round(sum(per_slot.values()), 2) if per_slot else _parse_gcode_total_grams(gcode)
    is_multi = len(per_slot) > 1
    idx = used[0]["id"] - 1 if len(used) == 1 else (next(iter(per_slot)) - 1 if len(per_slot) == 1 else None)
    est = re.search(r"total estimated time: ([^\n;]+)", gcode)
    return {
        "filament_type": _pick(_gcode_value(gcode, "filament_type"), idx, ";"),
        "filament": _pick(_gcode_value(gcode, "filament_settings_id"), idx, ";"),
        "filament_slot": used[0]["id"] if len(used) == 1 else ([u["id"] for u in used] if used else sorted(per_slot)),
        "plate_type": _gcode_value(gcode, "curr_bed_type"),
        "nozzle_temp": _pick(_gcode_value(gcode, "nozzle_temperature"), idx),
        "print_time": est.group(1).strip() if est else "",
        "filament_grams": total_grams,
        "per_slot_grams": per_slot,
        "is_multi_filament": is_multi,
        "flushed_grams": flushed_g,
    }
