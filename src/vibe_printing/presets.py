"""Agent-first preset management, inheritance resolution, diffing, and setting search."""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from .config import Settings

KINDS = ("machine", "process", "filament")

_META_KEYS = {
    "name", "inherits", "from", "type", "setting_id", "filament_id", "instantiation",
    "version", "compatible_printers", "compatible_printers_condition", "compatible_prints",
    "compatible_prints_condition", "is_custom_defined", "base_id", "user_id", "updated_time",
    "renamed_from", "print_settings_id", "filament_settings_id", "printer_settings_id",
    "printer_model", "printer_variant", "default_print_profile", "default_filament_profile",
    "description", "include",
}

_BAMBU_ONLY_KEYS = {
    "filament_notes",
    "volumetric_speed_coefficients",
    "filament_adhesiveness_category",
    "filament_adaptive_volumetric_speed",
    "filament_printable",
    "first_x_layer_fan_speed",
    "filament_metal_stickiness",
    "filament_tower_interface_pre_extrusion_dist",
    "filament_tower_interface_pre_extrusion_length",
    "filament_tower_interface_print_temp",
    "filament_tower_interface_purge_volume",
    "filament_tower_ironing_area",
    "circle_compensation_manual_offset",
    "enable_circle_compensation",
    "enable_height_slowdown",
    "enable_support_ironing",
    "detect_floating_vertical_shell",
    "layer_time_smoothing",
    "layer_time_smoothing_threshold",
}

_SETTINGS_CATALOG_PATH = Path(__file__).resolve().parent / "data" / "orca_settings_defaults.json"
_INVALID_NAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


@lru_cache(maxsize=1)
def load_settings_catalog() -> dict[str, str]:
    """Return the bundled OrcaSlicer setting key -> default value catalog."""
    if _SETTINGS_CATALOG_PATH.is_file():
        return json.loads(_SETTINGS_CATALOG_PATH.read_text(encoding="utf-8"))
    return {}


def search_settings(query: str, limit: int = 40) -> list[dict[str, str]]:
    """Search known OrcaSlicer setting keys and default values by substring."""
    q = query.strip().lower()
    catalog = load_settings_catalog()
    hits = [
        {"key": k, "default": v}
        for k, v in sorted(catalog.items())
        if not q or q in k.lower() or q in str(v).lower()
    ]
    return hits[:limit]


def _user_dirs(settings: Settings, kind: str) -> list[Path]:
    base = settings.presets_dir / kind
    dirs = [base]
    if kind == "filament":
        dirs.append(base / "base")
    return [d for d in dirs if d.is_dir()]


def _system_dirs(settings: Settings, kind: str, engine: str = "orca") -> list[Path]:
    dirs: list[Path] = []
    if engine == "orca" and settings.orca_profiles_dir:
        bbl = settings.orca_profiles_dir / "BBL" / kind
        dirs.append(bbl)
        if kind == "filament":
            dirs.append(bbl / "base")
            ofl = settings.orca_profiles_dir / "OrcaFilamentLibrary" / "filament"
            dirs.extend([ofl, ofl / "base"])
    if settings.bambu_system_dir:
        b = settings.bambu_system_dir / kind
        dirs.append(b)
        if kind == "filament":
            dirs.append(b / "base")
    if settings.bambu_resources_dir:
        r = settings.bambu_resources_dir / kind
        dirs.append(r)
        if kind == "filament":
            dirs.append(r / "base")
    return [d for d in dirs if d.is_dir()]


def _search_dirs(settings: Settings, kind: str, engine: str = "orca", source: str = "all") -> list[Path]:
    if source == "user":
        return _user_dirs(settings, kind)
    if source == "system":
        return _system_dirs(settings, kind, engine=engine)
    return _user_dirs(settings, kind) + _system_dirs(settings, kind, engine=engine)


def _is_user_path(settings: Settings, path: Path) -> bool:
    try:
        path.resolve().relative_to(settings.presets_dir.resolve())
        return True
    except ValueError:
        return False


def find_preset(
    settings: Settings,
    kind: str,
    name: str,
    *,
    engine: str = "orca",
    source: str = "all",
) -> Path:
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    dirs = _search_dirs(settings, kind, engine=engine, source=source)
    for d in dirs:
        exact = d / f"{name}.json"
        if exact.is_file():
            return exact
    for d in dirs:
        for p in d.glob("*.json"):
            try:
                if json.loads(p.read_text(encoding="utf-8")).get("name") == name:
                    return p
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
    raise FileNotFoundError(f"No {kind} preset named {name!r} (source={source}, engine={engine})")


def list_presets(
    settings: Settings,
    kind: str = "filament",
    *,
    source: str = "user",
    engine: str = "orca",
    filter_text: str | None = None,
) -> list[str]:
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    if source not in ("all", "user", "system"):
        raise ValueError("source must be 'all', 'user', or 'system'")
    names: set[str] = set()
    q = (filter_text or "").strip().lower()
    for d in _search_dirs(settings, kind, engine=engine, source=source):
        for p in d.glob("*.json"):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if data.get("instantiation") == "false":
                    continue
                n = data.get("name") or p.stem
            except (json.JSONDecodeError, UnicodeDecodeError):
                n = p.stem
            if not q or q in n.lower():
                names.add(n)
    return sorted(names)


def resolve(
    settings: Settings,
    kind: str,
    name: str,
    *,
    engine: str = "orca",
    flatten_for_cli: bool = False,
) -> dict[str, Any]:
    """Walk inheritance chain and merge into a flat settings dict."""
    chain: list[dict[str, Any]] = []
    seen: set[str] = set()
    system_ancestor = ""
    current = name
    while current:
        if current in seen:
            raise ValueError(f"Inheritance loop at {current!r}")
        seen.add(current)
        path = find_preset(settings, kind, current, engine=engine, source="all")
        data = json.loads(path.read_text(encoding="utf-8"))
        if (
            not system_ancestor
            and not _is_user_path(settings, path)
            and data.get("instantiation", "true") == "true"
        ):
            system_ancestor = data.get("name", current)
        chain.append(data)
        current = data.get("inherits", "")

    merged: dict[str, Any] = {}
    for layer in reversed(chain):
        for inc_name in layer.get("include") or []:
            try:
                inc_path = find_preset(settings, kind, inc_name, engine=engine, source="all")
                inc_data = json.loads(inc_path.read_text(encoding="utf-8"))
                for k, v in inc_data.items():
                    if k not in ("type", "name", "instantiation", "from", "inherits", "include"):
                        merged[k] = v
            except FileNotFoundError:
                pass
        merged.update(layer)
    merged.pop("include", None)

    merged["name"] = name
    merged["type"] = kind
    if flatten_for_cli and engine == "orca":
        merged = normalize_for_orca(merged, settings)
        merged["from"] = "system"
        merged["inherits"] = ""
    elif system_ancestor == name:
        merged["from"] = "system"
        merged["inherits"] = ""
    else:
        merged["from"] = "User"
        merged["inherits"] = system_ancestor

    if kind == "machine":
        merged["printer_settings_id"] = name
    elif kind == "process":
        merged["print_settings_id"] = name
    elif kind == "filament":
        merged["filament_settings_id"] = [name]
    return merged


def normalize_for_orca(data: dict[str, Any], settings: Settings | None = None) -> dict[str, Any]:
    """Strip or fix BambuStudio-specific fields that crash or fail validation in OrcaSlicer CLI."""
    catalog = load_settings_catalog()
    out: dict[str, Any] = {}
    for k, v in data.items():
        if k in _BAMBU_ONLY_KEYS or k.startswith("filament_dev_") or k.endswith(("_nc", "_ec")):
            continue
        if catalog and k not in catalog and k not in _META_KEYS:
            continue
        if k == "bed_custom_model" and isinstance(v, str) and v:
            try:
                exists = Path(v).is_file()
            except OSError:
                exists = False
            if not exists:
                # Avoid broken or inaccessible absolute STL paths on Orca or Linux
                if settings and settings.orca_profiles_dir:
                    candidate = settings.orca_profiles_dir / "BBL" / Path(v).name
                    if candidate.is_file():
                        v = str(candidate)
                    else:
                        continue
                else:
                    continue
        out[k] = v
    return out


def inspect_preset(
    settings: Settings,
    kind: str,
    name: str,
    *,
    resolved: bool = False,
    engine: str = "orca",
) -> dict[str, Any]:
    path = find_preset(settings, kind, name, engine=engine, source="all")
    raw = json.loads(path.read_text(encoding="utf-8"))
    chain: list[str] = []
    cur = name
    seen: set[str] = set()
    while cur and cur not in seen:
        seen.add(cur)
        chain.append(cur)
        p = find_preset(settings, kind, cur, engine=engine, source="all")
        cur = json.loads(p.read_text(encoding="utf-8")).get("inherits", "")
    info: dict[str, Any] = {
        "kind": kind,
        "name": name,
        "source": "user" if _is_user_path(settings, path) else "system",
        "path": str(path),
        "inherits": raw.get("inherits", ""),
        "chain": chain,
        "raw": raw,
    }
    if resolved:
        info["resolved"] = resolve(settings, kind, name, engine=engine)
    return info


def diff_preset(
    settings: Settings,
    kind: str,
    name: str,
    *,
    against: str | None = None,
    engine: str = "orca",
) -> dict[str, Any]:
    info = inspect_preset(settings, kind, name, resolved=True, engine=engine)
    target = against or info["inherits"]
    if not target:
        return {"name": name, "against": None, "changed": {}, "note": "No parent preset to diff against."}
    base = resolve(settings, kind, target, engine=engine)
    cur = info["resolved"]
    changed = {}
    for k in sorted(set(cur) | set(base)):
        if k in _META_KEYS:
            continue
        if cur.get(k) != base.get(k):
            changed[k] = {"base": base.get(k), "current": cur.get(k)}
    return {"name": name, "against": target, "changed": changed}


def format_setting_value(key: str, value: Any, kind: str, reference: dict[str, Any] | None = None) -> Any:
    """Convert Python booleans/numbers into Orca/Bambu JSON string/list representation."""
    def one(v: Any) -> str:
        if isinstance(v, bool):
            return "1" if v else "0"
        return str(v)

    if isinstance(value, list):
        return [one(v) for v in value]
    current = (reference or {}).get(key)
    if isinstance(current, list):
        return [one(value)] * max(len(current), 1)
    if current is None and kind == "filament" and key not in _META_KEYS:
        return [one(value)]
    return one(value)


def _validate_preset_name(name: str) -> None:
    if not name or not name.strip() or _INVALID_NAME_RE.search(name):
        raise ValueError(f"Invalid preset name: {name!r}")


def create_preset(
    settings: Settings,
    kind: str,
    name: str,
    inherits: str,
    values: dict[str, Any] | None = None,
    *,
    overwrite: bool = False,
    engine: str = "orca",
) -> dict[str, Any]:
    """Create a new repo-managed user preset inheriting from an existing concrete preset."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    _validate_preset_name(name)
    parent_path = find_preset(settings, kind, inherits, engine=engine, source="all")
    parent_raw = json.loads(parent_path.read_text(encoding="utf-8"))
    if parent_raw.get("instantiation") == "false":
        raise ValueError(
            f"Parent preset {inherits!r} is abstract (instantiation='false'). Pick a concrete child preset instead."
        )
    parent_resolved = resolve(settings, kind, inherits, engine=engine)

    out_dir = settings.presets_dir / kind
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{name}.json"
    if out_path.exists() and not overwrite:
        raise FileExistsError(f"Preset already exists: {out_path}. Pass overwrite=True or use update_preset().")

    data: dict[str, Any] = {
        "from": "User",
        "inherits": inherits,
        "name": name,
    }
    if kind == "machine":
        data["printer_settings_id"] = name
    elif kind == "process":
        data["print_settings_id"] = name
    elif kind == "filament":
        data["filament_settings_id"] = [name]

    for k, v in (values or {}).items():
        if k in {"name", "inherits", "from", "type"}:
            continue
        data[k] = format_setting_value(k, v, kind, parent_resolved)

    out_path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {"created": True, "kind": kind, "name": name, "path": str(out_path), "data": data}


def update_preset(
    settings: Settings,
    kind: str,
    name: str,
    updates: dict[str, Any] | None = None,
    *,
    unset_keys: list[str] | None = None,
    engine: str = "orca",
) -> dict[str, Any]:
    """Edit values in an existing user preset on disk (never edits read-only system presets)."""
    path = find_preset(settings, kind, name, engine=engine, source="user")
    data = json.loads(path.read_text(encoding="utf-8"))
    inherits = data.get("inherits", "")
    parent_resolved = resolve(settings, kind, inherits, engine=engine) if inherits else data

    for k, v in (updates or {}).items():
        if k in {"name", "from", "type"}:
            continue
        data[k] = format_setting_value(k, v, kind, parent_resolved)
    for k in unset_keys or []:
        if k not in {"name", "inherits", "from", "type", "printer_settings_id", "print_settings_id", "filament_settings_id"}:
            data.pop(k, None)

    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {"updated": True, "kind": kind, "name": name, "path": str(path), "data": data}


def clone_preset(
    settings: Settings,
    kind: str,
    source_name: str,
    new_name: str,
    updates: dict[str, Any] | None = None,
    *,
    overwrite: bool = False,
    engine: str = "orca",
) -> dict[str, Any]:
    """Fork an existing user or system preset into a new repo-managed preset."""
    src_path = find_preset(settings, kind, source_name, engine=engine, source="all")
    src_raw = json.loads(src_path.read_text(encoding="utf-8"))
    if _is_user_path(settings, src_path) and src_raw.get("inherits"):
        inherits = src_raw["inherits"]
        base_values = {
            k: v
            for k, v in src_raw.items()
            if k not in {"from", "inherits", "name", "type", "printer_settings_id", "print_settings_id", "filament_settings_id"}
        }
    else:
        inherits = source_name
        base_values = {}
    merged_updates = {**base_values, **(updates or {})}
    return create_preset(
        settings,
        kind,
        new_name,
        inherits=inherits,
        values=merged_updates,
        overwrite=overwrite,
        engine=engine,
    )


def machine_system_name(machine: dict[str, Any]) -> str:
    return machine["name"] if machine.get("from") == "system" else machine.get("inherits", "")


def check_compatible(machine: dict[str, Any], process: dict[str, Any], filaments: list[dict[str, Any]]) -> list[str]:
    sys_name = machine_system_name(machine)
    problems = []
    if not sys_name:
        problems.append(f"machine {machine['name']!r} has no system printer ancestor")
    p_compat = process.get("compatible_printers", [])
    if p_compat and sys_name not in p_compat and machine["name"] not in p_compat:
        problems.append(f"process {process['name']!r} is not marked compatible with {sys_name!r}")
    for f in filaments:
        compat = f.get("compatible_printers", [])
        if compat and sys_name not in compat and machine["name"] not in compat:
            problems.append(f"filament {f['name']!r} is not marked compatible with {sys_name!r}")
    return problems


def ensure_cli_compatibility(
    machine: dict[str, Any],
    process: dict[str, Any],
    filaments: list[dict[str, Any]],
) -> None:
    """When flattened for Orca CLI (inherits=''), ensure compatible_printers includes machine['name']."""
    m_name = machine["name"]
    for cfg in (process, *filaments):
        compat = cfg.get("compatible_printers")
        if isinstance(compat, list) and compat and m_name not in compat:
            cfg["compatible_printers"] = [*compat, m_name]


def write_json(kind: str, data: dict[str, Any], out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    safe = "".join(c if c.isalnum() or c in " -_.@()" else "_" for c in data["name"])
    path = out_dir / f"{kind}-{safe}.json"
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path
