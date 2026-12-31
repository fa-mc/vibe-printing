"""Unit and headless OrcaSlicer integration tests for per-body reinforced_regions and body filtering."""

from __future__ import annotations

import asyncio
import json
import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from vibe_printing import advisor, cli, gui, presets, server, slicer, threemf
from vibe_printing.config import Settings, load_settings
from vibe_printing.manifest import THREEMF_INTENT_PATH, resolve_manufacturing_intent

_CONTENT_TYPES_NO_CFG = """<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml" />
  <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml" />
</Types>
"""

_RELS = """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Target="/3D/3dmodel.model" Id="rel0" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel" />
</Relationships>
"""


def _box_object_xml(
    oid: int,
    name: str | None,
    x0: float,
    y0: float,
    z0: float,
    dx: float,
    dy: float,
    dz: float,
    extra_tri_attr: str = "",
) -> str:
    verts = [
        (x0, y0, z0),
        (x0 + dx, y0, z0),
        (x0 + dx, y0 + dy, z0),
        (x0, y0 + dy, z0),
        (x0, y0, z0 + dz),
        (x0 + dx, y0, z0 + dz),
        (x0 + dx, y0 + dy, z0 + dz),
        (x0, y0 + dy, z0 + dz),
    ]
    tris = [
        (0, 2, 1), (0, 3, 2),
        (4, 5, 6), (4, 6, 7),
        (0, 1, 5), (0, 5, 4),
        (1, 2, 6), (1, 6, 5),
        (2, 3, 7), (2, 7, 6),
        (3, 0, 4), (3, 4, 7),
    ]
    v_xml = "\n".join(f'          <vertex x="{x}" y="{y}" z="{z}" />' for x, y, z in verts)
    t_xml = "\n".join(f'          <triangle v1="{a}" v2="{b}" v3="{c}"{extra_tri_attr} />' for a, b, c in tris)
    name_attr = f' name="{name}"' if name else ""
    return f"""    <object id="{oid}"{name_attr} type="model">
      <mesh>
        <vertices>
{v_xml}
        </vertices>
        <triangles>
{t_xml}
        </triangles>
      </mesh>
    </object>"""


def _write_3mf(
    path: Path,
    model_xml: str,
    *,
    intent: dict[str, Any] | None = None,
    model_settings: str | None = None,
    extra_files: dict[str, str | bytes] | None = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES_NO_CFG)
        zf.writestr("_rels/.rels", _RELS)
        zf.writestr("3D/3dmodel.model", model_xml)
        if intent is not None:
            zf.writestr(THREEMF_INTENT_PATH, json.dumps(intent, indent=2))
        if model_settings is not None:
            zf.writestr(threemf.MODEL_SETTINGS_PATH, model_settings)
        for rel_name, data in (extra_files or {}).items():
            zf.writestr(rel_name, data)
    return path


def _assembly_kit_xml(nested: bool = False) -> str:
    box_a = _box_object_xml(2, "shaft_coupler_d3175", 0, 0, 0, 22, 22, 6)
    box_b = _box_object_xml(3, "shaft_coupler_male_2stud", 0, 0, 0, 22, 22, 6)
    if nested:
        asm = """    <object id="4" name="SubKit" type="model">
      <components>
        <component objectid="2" transform="1 0 0 0 1 0 0 0 1 0 0 0" />
        <component objectid="3" transform="1 0 0 0 1 0 0 0 1 38 0 0" />
      </components>
    </object>
    <object id="5" name="CouplerKit" type="model">
      <components>
        <component objectid="4" />
      </components>
    </object>"""
        build = '<item objectid="5" transform="1 0 0 0 1 0 0 0 1 80 100 0" />'
    else:
        asm = """    <object id="4" name="CouplerKit" type="model">
      <components>
        <component objectid="2" transform="1 0 0 0 1 0 0 0 1 0 0 0" />
        <component objectid="3" transform="1 0 0 0 1 0 0 0 1 38 0 0" />
      </components>
    </object>"""
        build = '<item objectid="4" transform="1 0 0 0 1 0 0 0 1 80 100 0" />'
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">
  <resources>
{box_a}
{box_b}
{asm}
  </resources>
  <build>
    {build}
  </build>
</model>
"""


def _separate_items_xml() -> str:
    box_a = _box_object_xml(2, "shaft_coupler_d3175", 0, 0, 0, 22, 22, 6)
    box_b = _box_object_xml(3, "shaft_coupler_male_2stud", 38, 0, 0, 22, 22, 6)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">
  <resources>
{box_a}
{box_b}
  </resources>
  <build>
    <item objectid="2" transform="1 0 0 0 1 0 0 0 1 80 100 0" />
    <item objectid="3" transform="1 0 0 0 1 0 0 0 1 80 100 0" />
  </build>
</model>
"""


def _sample_intent(
    *,
    global_walls: int = 4,
    global_infill: int = 20,
    regions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if regions is None:
        regions = [
            {
                "label": "coupler_male",
                "selector": {"type": "body", "name": "shaft_coupler_male_2stud"},
                "requirement": {"min_wall_loops": 6, "min_infill_pct": 100.0, "solid": True},
            }
        ]
    return {
        "schema_version": "1.0",
        "part": {"name": "coupler_kit"},
        "tolerances": {"baked_in": True, "profile_name": "fdm_standard", "xy_compensation_policy": "preserve_zero"},
        "structural": {
            "min_wall_loops": global_walls,
            "min_infill_pct": global_infill,
            "preferred_infill_patterns": ["gyroid"],
            "reinforced_regions": regions,
        },
    }


def _make_fake_settings(tmp_path: Path) -> Settings:
    ws = tmp_path / "ws"
    for kind in ("machine", "process", "filament"):
        (ws / "presets" / kind).mkdir(parents=True, exist_ok=True)
        (tmp_path / "sys" / "BBL" / kind).mkdir(parents=True, exist_ok=True)

    (tmp_path / "sys" / "BBL" / "machine" / "Bambu Lab P1S 0.4 nozzle.json").write_text(
        json.dumps({"name": "Bambu Lab P1S 0.4 nozzle", "type": "machine", "instantiation": "true"}),
        encoding="utf-8",
    )
    (tmp_path / "sys" / "BBL" / "process" / "0.20mm Standard @BBL X1C.json").write_text(
        json.dumps({
            "name": "0.20mm Standard @BBL X1C",
            "type": "process",
            "instantiation": "true",
            "wall_loops": "2",
            "sparse_infill_density": "15%",
            "sparse_infill_pattern": "grid",
            "compatible_printers": ["Bambu Lab P1S 0.4 nozzle"],
        }),
        encoding="utf-8",
    )
    (tmp_path / "sys" / "BBL" / "filament" / "Generic PLA @BBL X1C.json").write_text(
        json.dumps({
            "name": "Generic PLA @BBL X1C",
            "type": "filament",
            "instantiation": "true",
            "filament_type": ["PLA"],
            "nozzle_temperature": ["220"],
            "textured_plate_temp": ["55"],
            "compatible_printers": ["Bambu Lab P1S 0.4 nozzle"],
        }),
        encoding="utf-8",
    )
    fake_exe = tmp_path / "fake-orca.exe"
    fake_exe.write_bytes(b"")
    return Settings(
        workspace_root=ws,
        presets_dir=ws / "presets",
        output_dir=tmp_path / "out",
        orca_datadir=tmp_path / "datadir",
        orca_exe=fake_exe,
        orca_profiles_dir=tmp_path / "sys",
        bambu_exe=None,
        bambu_system_dir=None,
        bambu_resources_dir=None,
        default_machine="Bambu Lab P1S 0.4 nozzle",
        default_process="0.20mm Standard @BBL X1C",
    )


def _mid_layer_feature_counts(gcode: str, *, split_x: bool = True) -> dict[str, Any]:
    """Count extrusion segments per feature on a middle layer, optionally split left/right by X."""
    layers = gcode.split("; CHANGE_LAYER")
    mid = layers[len(layers) // 2] if len(layers) > 2 else gcode
    xs_all = [float(x) for x in re.findall(r"^G1 X([\d.]+) Y[\d.]+ E", mid, re.M)]
    assert xs_all, "Expected extrusions in middle layer"
    x_min, x_max = min(xs_all), max(xs_all)
    x_mid = (x_min + x_max) / 2.0

    feature = ""
    cur_x = 0.0
    if not split_x:
        counts: dict[str, int] = {}
        for line in mid.splitlines():
            if line.startswith("; FEATURE:"):
                feature = line.split(":", 1)[1].strip()
            elif line.startswith("G1 "):
                me = re.search(r"E([\d.-]+)", line)
                if me and float(me.group(1)) > 0:
                    counts[feature] = counts.get(feature, 0) + 1
        return {"x_span": round(x_max - x_min, 2), "counts": counts}

    sides: dict[str, dict[str, int]] = {"left": {}, "right": {}}
    for line in mid.splitlines():
        if line.startswith("; FEATURE:"):
            feature = line.split(":", 1)[1].strip()
        elif line.startswith("G1 "):
            mx = re.search(r"X([\d.]+)", line)
            me = re.search(r"E([\d.-]+)", line)
            if mx:
                cur_x = float(mx.group(1))
            if me and float(me.group(1)) > 0:
                side = "left" if cur_x < x_mid else "right"
                sides[side][feature] = sides[side].get(feature, 0) + 1
    return {"x_span": round(x_max - x_min, 2), "x_mid": round(x_mid, 2), "left": sides["left"], "right": sides["right"]}


# ---------------------------------------------------------------------------
# Pure-Python unit tests (always run)
# ---------------------------------------------------------------------------


def test_manifest_resolves_body_vs_non_body_reinforced_regions(tmp_path: Path) -> None:
    model = tmp_path / "part.3mf"
    intent = _sample_intent(
        regions=[
            {
                "label": "coupler_male",
                "selector": {"type": "body", "name": "shaft_coupler_male_2stud"},
                "requirement": {"min_wall_loops": 6, "min_infill_pct": 100.0, "solid": True},
            },
            {
                "label": "bolt_boss",
                "selector": {"type": "cylinder", "center_mm": [0, 0, 5], "radius_mm": 6},
                "requirement": {"min_wall_loops": 5},
            },
        ]
    )
    resolved = resolve_manufacturing_intent(intent, model, model)
    assert len(resolved.reinforced_regions) == 2
    assert any("non-body reinforced_regions (bolt_boss)" in n for n in resolved.notes)
    assert not any("coupler_male" in n and "slice globally" in n for n in resolved.notes)


def test_prepare_3mf_assembly_and_nested_components(tmp_path: Path) -> None:
    for nested, expected_top_id in ((False, "4"), (True, "5")):
        src = _write_3mf(
            tmp_path / f"kit_{nested}.3mf",
            _assembly_kit_xml(nested=nested),
            intent=_sample_intent(),
        )
        orig_bytes = src.read_bytes()
        dst = tmp_path / f"kit_{nested}_mod.3mf"

        prep = threemf.prepare_3mf_for_slicing(
            src,
            dst,
            reinforced_regions=_sample_intent()["structural"]["reinforced_regions"],
            global_process={"wall_loops": "4", "sparse_infill_density": "20%"},
        )
        assert prep.modified is True
        assert src.read_bytes() == orig_bytes  # source never mutated
        assert prep.all_bodies == ["shaft_coupler_d3175", "shaft_coupler_male_2stud"]
        assert len(prep.applied_regions) == 1
        assert prep.applied_regions[0]["body"] == "shaft_coupler_male_2stud"
        assert prep.applied_regions[0]["overrides"] == {
            "wall_loops": "6",
            "sparse_infill_density": "100%",
            "internal_solid_infill_pattern": "rectilinear",
        }

        with zipfile.ZipFile(dst) as zf:
            ms = ET.fromstring(zf.read(threemf.MODEL_SETTINGS_PATH))
            ct = zf.read(threemf.CONTENT_TYPES_PATH).decode("utf-8")
            assert 'Extension="config"' in ct

        objs = ms.findall("./object")
        assert len(objs) == 1 and objs[0].attrib["id"] == expected_top_id
        parts = {p.attrib["id"]: p for p in objs[0].findall("./part")}
        assert set(parts.keys()) == {"2", "3"}

        meta_normal = {m.attrib["key"]: m.attrib["value"] for m in parts["2"].findall("./metadata")}
        meta_reinf = {m.attrib["key"]: m.attrib["value"] for m in parts["3"].findall("./metadata")}
        assert meta_normal == {"name": "shaft_coupler_d3175"}
        assert meta_reinf["name"] == "shaft_coupler_male_2stud"
        assert meta_reinf["wall_loops"] == "6"
        assert meta_reinf["sparse_infill_density"] == "100%"
        assert meta_reinf["internal_solid_infill_pattern"] == "rectilinear"


def test_prepare_3mf_separate_objects_and_stricter_merge_and_clamping(tmp_path: Path) -> None:
    src = _write_3mf(tmp_path / "sep.3mf", _separate_items_xml())
    dst = tmp_path / "sep_mod.3mf"
    regions = [
        {
            "label": "first_pass",
            "selector": {"type": "body", "name": "shaft_coupler_male_2stud"},
            "requirement": {"min_wall_loops": 5, "min_infill_pct": 60, "preferred_infill_patterns": ["cubic"]},
        },
        {
            "label": "stronger_pass",
            "selector": {"type": "body", "name": "shaft_coupler_male_2stud"},
            "requirement": {"min_wall_thickness_mm": 2.8, "solid": True},  # ceil(2.8/0.42)=7 walls
        },
        {
            "label": "weak_region_clamped",
            "selector": {"type": "body", "name": "shaft_coupler_d3175"},
            "requirement": {"min_wall_loops": 2, "min_infill_pct": 10},
        },
        {
            "label": "missing_body",
            "selector": {"type": "body", "name": "nonexistent_part"},
            "requirement": {"min_wall_loops": 8},
        },
    ]
    prep = threemf.prepare_3mf_for_slicing(
        src,
        dst,
        reinforced_regions=regions,
        global_process={"wall_loops": "4", "sparse_infill_density": "25%"},
    )
    assert prep.modified is True
    assert len(prep.unmatched_regions) == 1
    assert prep.unmatched_regions[0]["body"] == "nonexistent_part"
    assert any("not found" in n for n in prep.notes)

    with zipfile.ZipFile(dst) as zf:
        ms = ET.fromstring(zf.read(threemf.MODEL_SETTINGS_PATH))
    objs = {o.attrib["id"]: o for o in ms.findall("./object")}
    meta_2 = {m.attrib["key"]: m.attrib["value"] for m in objs["2"].findall("./metadata")}
    meta_3 = {m.attrib["key"]: m.attrib["value"] for m in objs["3"].findall("./metadata")}
    # Never downgrades below global wall_loops=4 / sparse_infill_density=25%
    assert meta_2["wall_loops"] == "4"
    assert meta_2["sparse_infill_density"] == "25%"
    # Stricter region wins (7 walls, 100% solid rectilinear, sparse_infill_pattern stripped)
    assert meta_3["wall_loops"] == "7"
    assert meta_3["sparse_infill_density"] == "100%"
    assert meta_3["internal_solid_infill_pattern"] == "rectilinear"
    assert "sparse_infill_pattern" not in meta_3


def test_prepare_3mf_production_extension_merges_existing_model_settings_and_prunes_exclusions(tmp_path: Path) -> None:
    ext_model = f"""<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
       xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p">
  <resources>
{_box_object_xml(1, None, 0, 0, 0, 20, 20, 6)}
{_box_object_xml(2, None, 35, 0, 0, 20, 20, 6)}
  </resources>
</model>
"""
    root_model = """<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
       xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p">
  <resources>
    <object id="3" type="model">
      <components>
        <component p:path="/3D/Objects/Kit_1.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 10 10 3" />
        <component p:path="/3D/Objects/Kit_1.model" objectid="2" transform="1 0 0 0 1 0 0 0 1 45 10 3" />
      </components>
    </object>
    <object id="9" name="unused_extra" type="model">
      <mesh>
        <vertices><vertex x="0" y="0" z="0"/><vertex x="5" y="0" z="0"/><vertex x="0" y="5" z="0"/><vertex x="0" y="0" z="5"/></vertices>
        <triangles><triangle v1="0" v2="2" v3="1" paint_color="4"/><triangle v1="0" v2="1" v3="3"/><triangle v1="1" v2="2" v3="3"/><triangle v1="2" v2="0" v3="3"/></triangles>
      </mesh>
    </object>
  </resources>
  <build>
    <item objectid="3" transform="1 0 0 0 1 0 0 0 1 80 100 0" />
    <item objectid="9" transform="1 0 0 0 1 0 0 0 1 150 100 0" />
  </build>
</model>
"""
    existing_ms = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <object id="3" auto_drop="1">
    <metadata key="name" value="Kit"/>
    <metadata key="extruder" value="1"/>
    <part id="1" subtype="normal_part">
      <metadata key="name" value="part_alpha"/>
      <metadata key="matrix" value="1 0 0 10 0 1 0 10 0 0 1 3 0 0 0 1"/>
      <metadata key="extruder" value="2"/>
    </part>
    <part id="2" subtype="normal_part">
      <metadata key="name" value="part_beta"/>
      <metadata key="matrix" value="1 0 0 45 0 1 0 10 0 0 1 3 0 0 0 1"/>
    </part>
  </object>
  <object id="9">
    <metadata key="name" value="unused_extra"/>
    <metadata key="extruder" value="3"/>
  </object>
  <plate>
    <metadata key="plater_id" value="1"/>
    <model_instance><metadata key="object_id" value="3"/></model_instance>
    <model_instance><metadata key="object_id" value="9"/></model_instance>
  </plate>
  <assemble>
    <assemble_item object_id="3" instance_id="0" offset="0 0 0"/>
    <assemble_item object_id="9" instance_id="0" offset="10 0 0"/>
  </assemble>
</config>
"""
    src = _write_3mf(
        tmp_path / "prod.3mf",
        root_model,
        model_settings=existing_ms,
        extra_files={"3D/Objects/Kit_1.model": ext_model},
    )
    dst = tmp_path / "prod_out.3mf"
    prep = threemf.prepare_3mf_for_slicing(
        src,
        dst,
        reinforced_regions=[
            {
                "label": "beta_strong",
                "selector": {"type": "body", "name": "part_beta"},
                "requirement": {"min_wall_loops": 6, "solid": True},
            },
            {
                "label": "alpha_excluded",
                "selector": {"type": "body", "name": "part_alpha"},
                "requirement": {"min_wall_loops": 5},
            },
        ],
        exclude_bodies=["part_alpha", "unused_extra"],
        global_process={"wall_loops": "2", "sparse_infill_density": "15%"},
    )
    assert prep.kept_bodies == ["part_beta"]
    assert set(prep.excluded_bodies) == {"part_alpha", "unused_extra"}
    assert len(prep.applied_regions) == 1 and prep.applied_regions[0]["body"] == "part_beta"
    assert len(prep.skipped_excluded_regions) == 1 and prep.skipped_excluded_regions[0]["body"] == "part_alpha"

    # Filtered 3MF has ONLY slot 1 (slot 2 & 3 excluded, painted object 9 pruned!) and preserves production namespaces + matrix
    assert slicer._filament_slots_used(dst) == {1}
    with zipfile.ZipFile(dst) as zf:
        root_txt = zf.read("3D/3dmodel.model").decode("utf-8")
        assert 'p:path="/3D/Objects/Kit_1.model"' in root_txt
        assert "paint_color" not in root_txt
        ms = ET.fromstring(zf.read(threemf.MODEL_SETTINGS_PATH))

    objs = {o.attrib["id"]: o for o in ms.findall("./object")}
    assert list(objs.keys()) == ["3"]
    parts = {p.attrib["id"]: p for p in objs["3"].findall("./part")}
    assert list(parts.keys()) == ["2"]
    meta_2 = {m.attrib["key"]: m.attrib["value"] for m in parts["2"].findall("./metadata")}
    assert meta_2["matrix"] == "1 0 0 45 0 1 0 10 0 0 1 3 0 0 0 1"
    assert meta_2["wall_loops"] == "6"
    assert meta_2["sparse_infill_density"] == "100%"
    # Plate instance and assemble item for excluded object 9 were pruned
    plate_obj_ids = [
        m.attrib["value"]
        for inst in ms.findall("./plate/model_instance")
        for m in inst.findall("./metadata")
        if m.attrib.get("key") == "object_id"
    ]
    assert plate_obj_ids == ["3"]
    asm_obj_ids = [a.attrib["object_id"] for a in ms.findall("./assemble/assemble_item")]
    assert asm_obj_ids == ["3"]


def test_body_filter_validation_errors_and_override_intent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    s = _make_fake_settings(tmp_path)
    src = _write_3mf(tmp_path / "kit.3mf", _assembly_kit_xml(), intent=_sample_intent())
    stl = tmp_path / "box.stl"
    stl.write_text("solid s\nendsolid s\n", encoding="utf-8")

    # Non-3MF rejected cleanly
    with pytest.raises(ValueError, match="only supported for .3mf"):
        slicer.slice_model(s, model_path=str(stl), filament="Generic PLA @BBL X1C", exclude_bodies=["a"])
    with pytest.raises(ValueError, match="only supported for .3mf"):
        advisor.analyze_model(s, model_path=str(stl), exclude_bodies=["a"])

    # Empty include_bodies rejected
    with pytest.raises(ValueError, match="cannot be empty"):
        threemf.prepare_3mf_for_slicing(src, tmp_path / "x.3mf", include_bodies=[])

    # Typo / unknown body name rejected with available list
    with pytest.raises(ValueError, match="shaft_coupler_d3175"):
        threemf.prepare_3mf_for_slicing(src, tmp_path / "x.3mf", exclude_bodies=["typo_body"])

    # Excluding all bodies rejected
    with pytest.raises(ValueError, match="excluded all bodies"):
        threemf.prepare_3mf_for_slicing(
            src,
            tmp_path / "x.3mf",
            exclude_bodies=["shaft_coupler_d3175", "shaft_coupler_male_2stud"],
        )

    # override_intent=True skips per-body wall_loops only when caller explicitly overrode wall_loops,
    # while still keeping solid/infill if caller didn't override infill
    captured_inputs: list[bytes] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        in_3mf = Path(cmd[-1])
        captured_inputs.append(in_3mf.read_bytes())
        out_dir = Path(cmd[cmd.index("--outputdir") + 1])
        out_name = cmd[cmd.index("--export-3mf") + 1]
        proc_path = Path(cmd[cmd.index("--load-settings") + 1].split(";")[1])
        proc_cfg = json.loads(proc_path.read_text(encoding="utf-8"))
        gcode = (
            "; total layer number: 10\n"
            "; total estimated time: 5m 0s\n"
            "; filament_type = PLA\n"
            "; nozzle_temperature = 220\n"
            "; textured_plate_temp = 55\n"
            f"; wall_loops = {proc_cfg.get('wall_loops', '2')}\n"
            f"; sparse_infill_density = {proc_cfg.get('sparse_infill_density', '15%')}\n"
            f"; sparse_infill_pattern = {proc_cfg.get('sparse_infill_pattern', 'grid')}\n"
            f"; xy_hole_compensation = {proc_cfg.get('xy_hole_compensation', '0')}\n"
            f"; xy_contour_compensation = {proc_cfg.get('xy_contour_compensation', '0')}\n"
            f"; layer_height = {proc_cfg.get('layer_height', '0.2')}\n"
        )
        with zipfile.ZipFile(out_dir / out_name, "w") as zf:
            zf.writestr("Metadata/plate_1.gcode", gcode)
            zf.writestr("Metadata/slice_info.config", '<config><plate><filament id="1" type="PLA" used_g="2.0"/></plate></config>')
            zf.writestr("Metadata/project_settings.config", json.dumps({"filament_settings_id": ["Generic PLA @BBL X1C"]}))

        class _Proc:
            returncode = 0
            stdout = ""
            stderr = ""

        return _Proc()

    monkeypatch.setattr(slicer.subprocess, "run", fake_run)

    # Case 1: override_intent=True with overrides={"wall_loops": 2} -> skips per-body wall_loops, keeps solid 100%
    res1 = slicer.slice_model(
        s,
        model_path=str(src),
        filament="Generic PLA @BBL X1C",
        overrides={"wall_loops": 2},
        override_intent=True,
        advisory_mode="off",
    )
    assert any("skipped per-body reinforced_region 'coupler_male' key(s) ['wall_loops']" in n for n in res1.notes)
    with zipfile.ZipFile(tmp_path / "in1.3mf", "w") as _:
        pass
    (tmp_path / "in1.3mf").write_bytes(captured_inputs[-1])
    with zipfile.ZipFile(tmp_path / "in1.3mf") as zf:
        ms1 = ET.fromstring(zf.read(threemf.MODEL_SETTINGS_PATH))
    part3_meta = {m.attrib["key"]: m.attrib["value"] for m in ms1.find("./object/part[@id='3']").findall("./metadata")}
    assert "wall_loops" not in part3_meta
    assert part3_meta["sparse_infill_density"] == "100%"

    # Case 2: override_intent=True with unrelated override (layer_height=0.16) -> keeps ALL per-body reinforcements!
    res2 = slicer.slice_model(
        s,
        model_path=str(src),
        filament="Generic PLA @BBL X1C",
        overrides={"layer_height": 0.16},
        override_intent=True,
        advisory_mode="off",
    )
    assert any("Applied reinforced_region 'coupler_male'" in n and "wall_loops=6" in n for n in res2.notes)

    # Case 3: analyze_model, compare_slices, open_in_slicer, CLI, and MCP tool signatures expose include/exclude_bodies
    rep = advisor.analyze_model(
        s,
        model_path=str(src),
        filament="Generic PLA @BBL X1C",
        exclude_bodies=["shaft_coupler_d3175"],
    )
    assert rep.geometry["body_count"] == 1
    assert rep.geometry["bodies"][0]["name"] == "shaft_coupler_male_2stud"
    assert any("Applied reinforced_region 'coupler_male'" in n for n in rep.notes)

    cmp_res = slicer.compare_slices(
        s,
        model_path=str(src),
        filament="Generic PLA @BBL X1C",
        variants=[{"name": "only_male", "include_bodies": ["shaft_coupler_male_2stud"]}],
        advisory_mode="off",
    )
    assert any("Filtered 3MF bodies: kept ['shaft_coupler_male_2stud']" in n for n in cmp_res[0]["notes"])

    gui_res = gui.open_in_slicer(
        s,
        model_path=str(src),
        filament="Generic PLA @BBL X1C",
        exclude_bodies=["shaft_coupler_d3175"],
        advisory_mode="off",
        dry_run=True,
    )
    assert any("Filtered 3MF bodies" in n for n in gui_res.notes)

    gui_raw = gui.open_in_slicer(
        s,
        model_path=str(src),
        exclude_bodies=["shaft_coupler_d3175"],
        prepare=False,
        dry_run=True,
    )
    assert any("require pre-slicing" in n for n in gui_raw.notes)

    # Sidecar .intent.json with body reinforced_regions on an .stl logs graceful global fallback note
    stl_intent = tmp_path / "box.intent.json"
    stl_intent.write_text(json.dumps(_sample_intent()), encoding="utf-8")
    res_stl = slicer.slice_model(
        s,
        model_path=str(stl),
        filament="Generic PLA @BBL X1C",
        advisory_mode="off",
    )
    assert any("require a .3mf model" in n for n in res_stl.notes)

    monkeypatch.setattr(cli, "load_settings", lambda: s)
    assert cli.main(["analyze", str(src), "--filament", "Generic PLA @BBL X1C", "--exclude-body", "shaft_coupler_d3175"]) == 0
    assert cli.main(["slice", str(src), "--filament", "Generic PLA @BBL X1C", "--include-body", "shaft_coupler_male_2stud", "--advisory", "off"]) == 0

    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    for tool_name in ("slice_model", "analyze_model", "open_in_slicer", "compare_slices", "app_run_slice", "app_analyze_model"):
        props = tools[tool_name].inputSchema.get("properties", {})
        assert "include_bodies" in props and "exclude_bodies" in props


# ---------------------------------------------------------------------------
# Headless OrcaSlicer CLI integration tests (run whenever orca-slicer is installed)
# ---------------------------------------------------------------------------

_REAL_SETTINGS = load_settings()


@pytest.mark.skipif(_REAL_SETTINGS.orca_exe is None, reason="OrcaSlicer executable not installed")
def test_orca_cli_per_body_reinforced_regions_assembly_and_body_filters(tmp_path: Path) -> None:
    """End-to-end headless OrcaSlicer test: targeted body gets 6 walls + solid infill while sibling keeps global 4 walls."""
    s = replace(_REAL_SETTINGS, output_dir=tmp_path / "out")
    fils = presets.list_presets(s, "filament", source="system", filter_text="Generic PLA")
    fil = next((f for f in fils if "BBL X1C" in f), fils[0])

    # 1. Multi-body <components> assembly 3MF (vibe-cading kit layout)
    asm_3mf = _write_3mf(
        tmp_path / "coupler_kit.3mf",
        _assembly_kit_xml(nested=False),
        intent=_sample_intent(global_walls=4, global_infill=20),
    )
    orig_bytes = asm_3mf.read_bytes()

    res = slicer.slice_model(
        s,
        model_path=str(asm_3mf),
        filament=fil,
        arrange=False,
        advisory_mode="off",
    )
    assert asm_3mf.read_bytes() == orig_bytes
    assert any("Applied reinforced_region 'coupler_male' to body 'shaft_coupler_male_2stud'" in n for n in res.notes)
    assert not any("slice globally" in n or "slicing" in n.lower() and "globally" in n.lower() for n in res.notes)

    with zipfile.ZipFile(res.sliced_file) as zf:
        gcode = zf.read("Metadata/plate_1.gcode").decode("utf-8", "ignore")
        exported_ms = ET.fromstring(zf.read(threemf.MODEL_SETTINGS_PATH))
        assert THREEMF_INTENT_PATH in zf.namelist()

    # Global process header stays at global min_wall_loops=4
    assert "; wall_loops = 4" in gcode

    # Mid-layer toolpath verification:
    # - Left box (shaft_coupler_d3175): global 4 walls -> 1 outer loop + 3 inner loops (3*4 = 12 inner wall segs) + sparse infill
    # - Right box (shaft_coupler_male_2stud): reinforced 6 walls -> 1 outer loop + 5 inner loops (5*4 = 20 inner wall segs) + solid infill
    stats = _mid_layer_feature_counts(gcode, split_x=True)
    assert stats["left"].get("Inner wall", 0) == 12, f"Expected 3 inner wall loops (12 segs) on sibling body, got {stats}"
    assert stats["left"].get("Sparse infill", 0) > 5, f"Expected sparse infill on sibling body, got {stats}"
    assert stats["left"].get("Internal solid infill", 0) <= 2, f"Sibling body should not be solid, got {stats}"

    assert stats["right"].get("Inner wall", 0) == 20, f"Expected 5 inner wall loops (20 segs) on reinforced body, got {stats}"
    assert stats["right"].get("Internal solid infill", 0) > 20, f"Expected 100% solid infill on reinforced body, got {stats}"

    # Exported model_settings.config keeps overrides on reinforced part only
    parts_by_name = {}
    for part_el in exported_ms.findall("./object/part"):
        meta = {m.attrib["key"]: m.attrib["value"] for m in part_el.findall("./metadata")}
        parts_by_name[meta.get("name", "")] = meta
    assert "wall_loops" not in parts_by_name["shaft_coupler_d3175"]
    assert parts_by_name["shaft_coupler_male_2stud"]["wall_loops"] == "6"
    assert parts_by_name["shaft_coupler_male_2stud"]["sparse_infill_density"] == "100%"

    # 2. exclude_bodies skips shaft_coupler_d3175 while retaining reinforced walls + solid infill on shaft_coupler_male_2stud
    res_excl = slicer.slice_model(
        s,
        model_path=str(asm_3mf),
        filament=fil,
        arrange=True,
        exclude_bodies=["shaft_coupler_d3175"],
        advisory_mode="off",
    )
    assert any("Filtered 3MF bodies: kept ['shaft_coupler_male_2stud']; excluded ['shaft_coupler_d3175']" in n for n in res_excl.notes)
    assert res_excl.filament_grams < res.filament_grams
    with zipfile.ZipFile(res_excl.sliced_file) as zf:
        gc_excl = zf.read("Metadata/plate_1.gcode").decode("utf-8", "ignore")
    excl_stats = _mid_layer_feature_counts(gc_excl, split_x=False)
    assert excl_stats["x_span"] < 25.0  # single 22mm box instead of 60mm pair
    assert excl_stats["counts"].get("Inner wall", 0) == 20
    assert excl_stats["counts"].get("Internal solid infill", 0) > 20

    # 3. include_bodies keeps ONLY shaft_coupler_d3175 (skips reinforced_region cleanly, slices at global 4 walls)
    res_inc = slicer.slice_model(
        s,
        model_path=str(asm_3mf),
        filament=fil,
        arrange=True,
        include_bodies=["shaft_coupler_d3175"],
        advisory_mode="off",
    )
    assert any("Skipped reinforced_region 'coupler_male' for excluded body 'shaft_coupler_male_2stud'" in n for n in res_inc.notes)
    assert res_inc.filament_grams < res_excl.filament_grams  # 20% sparse infill weighs less than 100% solid twin
    with zipfile.ZipFile(res_inc.sliced_file) as zf:
        gc_inc = zf.read("Metadata/plate_1.gcode").decode("utf-8", "ignore")
    inc_stats = _mid_layer_feature_counts(gc_inc, split_x=False)
    assert inc_stats["x_span"] < 25.0
    assert inc_stats["counts"].get("Inner wall", 0) == 12
    assert inc_stats["counts"].get("Sparse infill", 0) > 5


@pytest.mark.skipif(_REAL_SETTINGS.orca_exe is None, reason="OrcaSlicer executable not installed")
def test_orca_cli_per_body_reinforced_regions_separate_build_items(tmp_path: Path) -> None:
    """Headless OrcaSlicer test for separate <build><item> objects in 3D/3dmodel.model."""
    s = replace(_REAL_SETTINGS, output_dir=tmp_path / "out")
    fils = presets.list_presets(s, "filament", source="system", filter_text="Generic PLA")
    fil = next((f for f in fils if "BBL X1C" in f), fils[0])

    sep_3mf = _write_3mf(
        tmp_path / "sep_kit.3mf",
        _separate_items_xml(),
        intent=_sample_intent(global_walls=2, global_infill=15),
    )
    res = slicer.slice_model(
        s,
        model_path=str(sep_3mf),
        filament=fil,
        arrange=False,
        advisory_mode="off",
    )
    assert any("Applied reinforced_region 'coupler_male'" in n for n in res.notes)
    with zipfile.ZipFile(res.sliced_file) as zf:
        gcode = zf.read("Metadata/plate_1.gcode").decode("utf-8", "ignore")
    stats = _mid_layer_feature_counts(gcode, split_x=True)
    # Left sibling keeps global 2 walls (1 outer + 1 inner = 4 inner segs); right gets 6 walls (20 inner segs) + solid infill
    assert stats["left"].get("Inner wall", 0) == 4, f"Expected 1 inner wall loop (4 segs) on sibling, got {stats}"
    assert stats["right"].get("Inner wall", 0) == 20, f"Expected 5 inner wall loops (20 segs) on reinforced body, got {stats}"
    assert stats["right"].get("Internal solid infill", 0) > 20


@pytest.mark.skipif(_REAL_SETTINGS.orca_exe is None, reason="OrcaSlicer executable not installed")
def test_orca_cli_per_body_reinforced_regions_nested_assembly(tmp_path: Path) -> None:
    """Headless OrcaSlicer test for 3-level nested <components> assembly (5 -> 4 -> 2,3)."""
    s = replace(_REAL_SETTINGS, output_dir=tmp_path / "out")
    fils = presets.list_presets(s, "filament", source="system", filter_text="Generic PLA")
    fil = next((f for f in fils if "BBL X1C" in f), fils[0])

    nested_3mf = _write_3mf(
        tmp_path / "nested_kit.3mf",
        _assembly_kit_xml(nested=True),
        intent=_sample_intent(global_walls=2, global_infill=15),
    )
    res = slicer.slice_model(
        s,
        model_path=str(nested_3mf),
        filament=fil,
        arrange=False,
        advisory_mode="off",
    )
    assert any("Applied reinforced_region 'coupler_male'" in n for n in res.notes)
    with zipfile.ZipFile(res.sliced_file) as zf:
        gcode = zf.read("Metadata/plate_1.gcode").decode("utf-8", "ignore")
    stats = _mid_layer_feature_counts(gcode, split_x=True)
    assert stats["left"].get("Inner wall", 0) == 4, f"Expected 2 walls (4 inner segs) on sibling, got {stats}"
    assert stats["right"].get("Inner wall", 0) == 20, f"Expected 6 walls (20 inner segs) on reinforced nested part, got {stats}"
    assert stats["right"].get("Internal solid infill", 0) > 20


def test_review_regressions_shared_subassembly_namespaces_slots_and_subtypes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression suite covering adversarial review findings (shared sub-assemblies, name collisions, slots, subtypes, etc.)."""
    s = _make_fake_settings(tmp_path)

    # 1. Shared intermediate sub-assembly referenced by two assemblies (KitA & KitB)
    shared_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">
  <resources>
{_box_object_xml(2, "leaf_one", 0, 0, 0, 10, 10, 5)}
{_box_object_xml(3, "leaf_two", 20, 0, 0, 10, 10, 5)}
    <object id="10" name="SharedSub" type="model">
      <components>
        <component objectid="2" />
        <component objectid="3" />
      </components>
    </object>
    <object id="4" name="KitA" type="model">
      <components><component objectid="10" /></components>
    </object>
    <object id="5" name="KitB" type="model">
      <components><component objectid="10" /></components>
    </object>
  </resources>
  <build>
    <item objectid="4" transform="1 0 0 0 1 0 0 0 1 50 50 0" />
    <item objectid="5" transform="1 0 0 0 1 0 0 0 1 120 50 0" />
  </build>
</model>
"""
    shared_ms = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <object id="4">
    <metadata key="name" value="KitA"/>
    <metadata key="extruder" value="1"/>
    <part id="2" subtype="normal_part"><metadata key="name" value="a_one"/></part>
    <part id="3" subtype="normal_part"><metadata key="name" value="a_two"/></part>
  </object>
  <object id="5">
    <metadata key="name" value="KitB"/>
    <metadata key="extruder" value="1"/>
    <part id="2" subtype="normal_part"><metadata key="name" value="b_one"/></part>
    <part id="3" subtype="normal_part"><metadata key="name" value="b_two"/></part>
  </object>
</config>
"""
    shared_3mf = _write_3mf(tmp_path / "shared.3mf", shared_xml, model_settings=shared_ms)

    # Full exclusion of KitA must NOT mutate shared sub-assembly 10 needed by KitB!
    dst_full = tmp_path / "shared_keep_kitb.3mf"
    prep_full = threemf.prepare_3mf_for_slicing(shared_3mf, dst_full, exclude_bodies=["KitA"])
    assert prep_full.kept_bodies == ["b_one", "b_two"]
    assert [b.name for b in threemf.list_3mf_bodies(dst_full)] == ["b_one", "b_two"]

    # Partial exclusion of a_one in KitA must copy-on-write clone sub-assembly 10 so KitB keeps BOTH b_one & b_two!
    dst_partial = tmp_path / "shared_partial.3mf"
    prep_part = threemf.prepare_3mf_for_slicing(shared_3mf, dst_partial, exclude_bodies=["a_one"])
    assert prep_part.kept_bodies == ["a_two", "b_one", "b_two"]
    assert [b.name for b in threemf.list_3mf_bodies(dst_partial)] == ["a_two", "b_one", "b_two"]

    # 2. Real OrcaSlicer same-name parent <object name="cal_plate"> + <part id="1" name="cal_plate"> + <part id="2" name="cal_plate_2">
    cal_ms = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <object id="4">
    <metadata key="name" value="calibration_plate"/>
    <metadata key="extruder" value="1"/>
    <part id="2" subtype="normal_part"><metadata key="name" value="calibration_plate"/></part>
    <part id="3" subtype="normal_part"><metadata key="name" value="calibration_plate_2"/></part>
  </object>
</config>
"""
    cal_3mf = _write_3mf(tmp_path / "cal.3mf", _assembly_kit_xml(), model_settings=cal_ms)
    prep_cal_excl = threemf.prepare_3mf_for_slicing(cal_3mf, tmp_path / "cal_excl.3mf", exclude_bodies=["calibration_plate"])
    assert prep_cal_excl.kept_bodies == ["calibration_plate_2"]
    prep_cal_inc = threemf.prepare_3mf_for_slicing(cal_3mf, tmp_path / "cal_inc.3mf", include_bodies=["calibration_plate"])
    assert prep_cal_inc.kept_bodies == ["calibration_plate"]

    # 3. External .model paint_color pruning, non-slot-1 kept part under slot-1 object, non-normal_part subtypes,
    #    xmlns:p / xmlns:BambuStudio preservation, and mesh.py / analyze_model name parity + model_path parity!
    ext_model = f"""<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
       xmlns:BambuStudio="http://schemas.bambulab.com/package/2021"
       xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p">
  <metadata name="BambuStudio:3mfVersion">1</metadata>
  <resources>
{_box_object_xml(1, None, 0, 0, 0, 20, 20, 6)}
{_box_object_xml(2, None, 35, 0, 0, 20, 20, 6, extra_tri_attr=' paint_color="4"')}
{_box_object_xml(99, None, 2, 2, 0, 4, 4, 6)}
  </resources>
</model>
"""
    prod_root = f"""<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
       xmlns:BambuStudio="http://schemas.bambulab.com/package/2021"
       xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p">
  <metadata name="BambuStudio:3mfVersion">1</metadata>
  <resources>
    <object id="3" type="model">
      <components>
        <component p:path="/3D/Objects/Kit_1.model" objectid="1" />
        <component p:path="/3D/Objects/Kit_1.model" objectid="2" />
        <component p:path="/3D/Objects/Kit_1.model" objectid="99" />
      </components>
    </object>
{_box_object_xml(7, "inline_bracket", 90, 0, 0, 15, 15, 5)}
  </resources>
  <build>
    <item objectid="3" transform="1 0 0 0 1 0 0 0 1 50 50 0" />
    <item objectid="7" transform="1 0 0 0 1 0 0 0 1 50 50 0" />
  </build>
</model>
"""
    prod_ms = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <object id="3">
    <metadata key="name" value="Kit"/>
    <metadata key="extruder" value="1"/>
    <part id="1" subtype="normal_part">
      <metadata key="name" value="slot2_part"/>
      <metadata key="extruder" value="2"/>
      <metadata key="sparse_infill_pattern" value="gyroid"/>
    </part>
    <part id="2" subtype="normal_part">
      <metadata key="name" value="painted_part"/>
    </part>
    <part id="99" subtype="negative_part">
      <metadata key="name" value="cutout_hole"/>
    </part>
  </object>
  <object id="7">
    <metadata key="name" value="inline_bracket"/>
    <metadata key="extruder" value="1"/>
  </object>
  <plate>
    <metadata key="plater_id" value="1"/>
    <model_instance><metadata key="object_id" value="7"/></model_instance>
  </plate>
  <plate>
    <metadata key="plater_id" value="2"/>
    <model_instance><metadata key="object_id" value="3"/></model_instance>
  </plate>
</config>
"""
    prod_3mf = _write_3mf(
        tmp_path / "prod_ext.3mf",
        prod_root,
        intent=_sample_intent(
            regions=[
                {
                    "label": "solid_slot2",
                    "selector": {"type": "body", "names": ["slot2_part"]},
                    "requirement": {"min_wall_thickness_mm": 1.26, "min_infill_pct": 100.0, "preferred_infill_patterns": ["concentric"], "min_top_shell_layers": 5, "min_bottom_shell_layers": 4},
                },
                {
                    "label": "solid_default_second",
                    "selector": {"type": "body", "name": "slot2_part"},
                    "requirement": {"solid": True},
                },
                {
                    "label": "non_body_region",
                    "selector": {"type": "box", "min_mm": [0, 0, 0], "max_mm": [5, 5, 5]},
                    "requirement": {"min_wall_loops": 5},
                },
            ]
        ),
        model_settings=prod_ms,
        extra_files={"3D/Objects/Kit_1.model": ext_model},
    )

    # mesh.py & threemf.py agree on names AND skip negative_part!
    from vibe_printing import mesh as mesh_mod
    assert [b.name for b in mesh_mod.load_3mf_bodies(prod_3mf)] == ["slot2_part", "painted_part", "inline_bracket"]
    assert [b.name for b in threemf.list_3mf_bodies(prod_3mf)] == ["slot2_part", "painted_part", "inline_bracket"]

    # Excluding painted_part + inline_bracket keeps ONLY slot2_part (slot 2) + its negative_part cutout!
    dst_slot2 = tmp_path / "prod_slot2.3mf"
    prep_slot2 = threemf.prepare_3mf_for_slicing(
        prod_3mf,
        dst_slot2,
        reinforced_regions=resolve_manufacturing_intent(
            json.loads(zipfile.ZipFile(prod_3mf).read(THREEMF_INTENT_PATH)), prod_3mf, prod_3mf
        ).reinforced_regions,
        include_bodies=["slot2_part", "painted_part"],
        exclude_bodies=["painted_part"],
        global_process={"wall_loops": "2", "sparse_infill_density": "15%"},
    )
    assert prep_slot2.kept_bodies == ["slot2_part"]
    # External Kit_1.model had painted object 2 pruned -> _filament_slots_used sees ONLY {2} and NO paint_color!
    assert slicer._filament_slots_used(dst_slot2) == {2}
    with zipfile.ZipFile(dst_slot2) as zf:
        ext_out = zf.read("3D/Objects/Kit_1.model").decode("utf-8")
        assert "paint_color" not in ext_out
        assert 'xmlns:BambuStudio="http://schemas.bambulab.com/package/2021"' in ext_out
        assert 'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06"' in ext_out
        ms_out = ET.fromstring(zf.read(threemf.MODEL_SETTINGS_PATH))
    # negative_part 99 was preserved untouched on kept assembly 3, pre-existing gyroid was stripped,
    # explicit concentric solid pattern was NOT clobbered by second default solid:True, 1.26/0.42 -> 3 walls (no IEEE overshoot),
    # and emptied plate 1 was removed with remaining plate renumbered to plater_id=1!
    parts_3 = {p.attrib["id"]: p for p in ms_out.findall("./object[@id='3']/part")}
    assert set(parts_3.keys()) == {"1", "99"}
    p1_meta = {m.attrib["key"]: m.attrib["value"] for m in parts_3["1"].findall("./metadata")}
    p99_meta = {m.attrib["key"]: m.attrib["value"] for m in parts_3["99"].findall("./metadata")}
    assert p1_meta["wall_loops"] == "3"
    assert p1_meta["sparse_infill_density"] == "100%"
    assert p1_meta["internal_solid_infill_pattern"] == "concentric"
    assert p1_meta["top_shell_layers"] == "5"
    assert p1_meta["bottom_shell_layers"] == "4"
    assert "sparse_infill_pattern" not in p1_meta
    assert "wall_loops" not in p99_meta
    plates_out = ms_out.findall("./plate")
    assert len(plates_out) == 1
    assert any(m.attrib.get("key") == "plater_id" and m.attrib.get("value") == "1" for m in plates_out[0].findall("./metadata"))

    # Excluding all external p:path components while keeping inline_bracket preserves xmlns:p for requiredextensions="p"
    dst_inline = tmp_path / "prod_inline.3mf"
    threemf.prepare_3mf_for_slicing(prod_3mf, dst_inline, include_bodies=["inline_bracket"])
    with zipfile.ZipFile(dst_inline) as zf:
        root_out = zf.read("3D/3dmodel.model").decode("utf-8")
        assert 'requiredextensions="p"' in root_out
        assert 'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06"' in root_out
        assert 'xmlns:BambuStudio="http://schemas.bambulab.com/package/2021"' in root_out
        # Verify valid XML parse
        ET.fromstring(root_out.encode("utf-8"))

    # Excluding all normal_parts while negative_part still exists must STILL raise "excluded all bodies"
    with pytest.raises(ValueError, match="excluded all bodies"):
        threemf.prepare_3mf_for_slicing(
            prod_3mf,
            tmp_path / "none.3mf",
            exclude_bodies=["slot2_part", "painted_part", "inline_bracket"],
        )

    # 4. analyze_model parity: real names, no leaked temp path, includes manifest notes, AND override_intent=True + algorithms works!
    rep_prod = advisor.analyze_model(
        s,
        model_path=str(prod_3mf),
        filament="Generic PLA @BBL X1C",
        include_bodies=["slot2_part"],
        algorithms=["lightweight_lightning"],
        override_intent=True,
    )
    assert rep_prod.geometry["model_path"] == str(prod_3mf.resolve())
    assert [b["name"] for b in rep_prod.geometry["bodies"]] == ["slot2_part"]
    assert any("non-body reinforced_regions (non_body_region)" in n for n in rep_prod.notes)
    assert any("skipped per-body reinforced_region" in n for n in rep_prod.notes)

    # 5. slice_model with override_intent=True + algorithms=["lightweight_lightning"] does NOT crash!
    kit_3mf = _write_3mf(tmp_path / "kit_algo.3mf", _assembly_kit_xml(), intent=_sample_intent())
    captured_ms: list[bytes] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        in_3mf = Path(cmd[-1])
        with zipfile.ZipFile(in_3mf) as zin:
            if threemf.MODEL_SETTINGS_PATH in zin.namelist():
                captured_ms.append(zin.read(threemf.MODEL_SETTINGS_PATH))
        out_dir = Path(cmd[cmd.index("--outputdir") + 1])
        out_name = cmd[cmd.index("--export-3mf") + 1]
        proc_path = Path(cmd[cmd.index("--load-settings") + 1].split(";")[1])
        proc_cfg = json.loads(proc_path.read_text(encoding="utf-8"))
        lines = [
            "; total layer number: 10",
            "; total estimated time: 5m 0s",
            "; filament_type = PLA",
            "; nozzle_temperature = 220",
            "; textured_plate_temp = 55",
        ]
        for k, v in proc_cfg.items():
            if isinstance(v, (str, int, float)):
                lines.append(f"; {k} = {v}")
        with zipfile.ZipFile(out_dir / out_name, "w") as zf:
            zf.writestr("Metadata/plate_1.gcode", "\n".join(lines) + "\n")
            zf.writestr("Metadata/slice_info.config", '<config><plate><filament id="1" type="PLA" used_g="2.0"/></plate></config>')
            zf.writestr("Metadata/project_settings.config", json.dumps({"filament_settings_id": ["Generic PLA @BBL X1C"]}))

        class _Proc:
            returncode = 0
            stdout = ""
            stderr = ""

        return _Proc()

    monkeypatch.setattr(slicer.subprocess, "run", fake_run)
    res_algo_ov = slicer.slice_model(
        s,
        model_path=str(kit_3mf),
        filament="Generic PLA @BBL X1C",
        algorithms=["lightweight_lightning"],
        override_intent=True,
        advisory_mode="off",
    )
    assert any("skipped per-body reinforced_region 'coupler_male'" in n for n in res_algo_ov.notes)

    # 6. Spiral vase protection with reinforced_regions-only intent (no global structural walls/infill)
    reinf_only_intent = {
        "schema_version": "1.0",
        "part": {"name": "vase_blocker"},
        "tolerances": {"baked_in": True, "xy_compensation_policy": "preserve_zero"},
        "structural": {
            "reinforced_regions": [
                {
                    "label": "strong_base",
                    "selector": {"type": "body", "name": "shaft_coupler_male_2stud"},
                    "requirement": {"min_wall_loops": 6, "solid": True},
                }
            ]
        },
    }
    vase_3mf = _write_3mf(tmp_path / "vase_block.3mf", _assembly_kit_xml(), intent=reinf_only_intent)
    plan_blocked = advisor.merge_intent_and_caller_settings(
        manifest_obj=resolve_manufacturing_intent(reinf_only_intent, vase_3mf, vase_3mf),
        caller_algorithms=["spiral_vase"],
        caller_overrides=None,
        override_intent=False,
    )
    assert plan_blocked.combined_overrides.get("spiral_mode") != "1"
    assert any(a.id == "intent_protected_keys" for a in plan_blocked.conflict_advisories)

    # With override_intent=True + raw spiral_mode="1", reinforced_regions are skipped!
    prep_spiral = threemf.prepare_3mf_for_slicing(
        vase_3mf,
        tmp_path / "vase_sp.3mf",
        reinforced_regions=reinf_only_intent["structural"]["reinforced_regions"],
        global_process={"spiral_mode": "1", "wall_loops": "1"},
        caller_overridden_keys={"spiral_mode"},
        override_intent=True,
    )
    assert prep_spiral.modified is False
    assert any("enabled spiral_mode='1'" in n for n in prep_spiral.notes)

    # 7. Edge cases: negative min_infill_pct, inf values, 60% gyroid + 100% no-solid merge, global 100% + gyroid-only,
    #    malformed body selector without name, non-string body filter items, src == dst guard, corrupt model_settings,
    #    and gui.open_in_slicer(file_path=..., exclude_bodies=...) warning!
    assert threemf.resolve_region_overrides({"requirement": {"min_infill_pct": -10, "min_wall_thickness_mm": float("inf")}}) == {}
    prep_edges = threemf.prepare_3mf_for_slicing(
        kit_3mf,
        tmp_path / "edges.3mf",
        reinforced_regions=[
            {"label": "r1", "selector": {"type": "body", "name": "shaft_coupler_male_2stud"}, "requirement": {"min_infill_pct": 60, "preferred_infill_patterns": ["gyroid"]}},
            {"label": "r2", "selector": {"type": "body", "name": "shaft_coupler_male_2stud"}, "requirement": {"min_infill_pct": 100}},
            {"label": "r3", "selector": {"type": "body", "name": "shaft_coupler_d3175"}, "requirement": {"preferred_infill_patterns": ["gyroid"]}},
            {"label": "bad_body_sel", "selector": {"type": "body"}, "requirement": {"min_wall_loops": 5}},
        ],
        global_process={"wall_loops": "2", "sparse_infill_density": "100%"},
    )
    assert any("without a valid non-empty 'name' or 'names'" in n for n in prep_edges.notes)
    with zipfile.ZipFile(tmp_path / "edges.3mf") as zf:
        ms_edges = ET.fromstring(zf.read(threemf.MODEL_SETTINGS_PATH))
    p2_e = {m.attrib["key"]: m.attrib["value"] for m in ms_edges.find("./object/part[@id='2']").findall("./metadata")}
    p3_e = {m.attrib["key"]: m.attrib["value"] for m in ms_edges.find("./object/part[@id='3']").findall("./metadata")}
    assert "sparse_infill_pattern" not in p2_e
    assert p3_e["sparse_infill_density"] == "100%"
    assert "sparse_infill_pattern" not in p3_e

    with pytest.raises(ValueError, match="must be strings"):
        threemf.prepare_3mf_for_slicing(kit_3mf, tmp_path / "bad_t.3mf", exclude_bodies=[None])  # type: ignore[list-item]
    with pytest.raises(ValueError, match="distinct path"):
        threemf.prepare_3mf_for_slicing(kit_3mf, kit_3mf, exclude_bodies=["shaft_coupler_d3175"])

    corrupt_3mf = _write_3mf(tmp_path / "corrupt.3mf", _assembly_kit_xml(), model_settings="<config><unclosed")
    prep_corrupt = threemf.prepare_3mf_for_slicing(
        corrupt_3mf,
        tmp_path / "corrupt_out.3mf",
        reinforced_regions=_sample_intent()["structural"]["reinforced_regions"],
    )
    assert prep_corrupt.modified is True
    assert any("malformed; rebuilt" in n for n in prep_corrupt.notes)

    gui_fp = gui.open_in_slicer(s, file_path=str(kit_3mf), exclude_bodies=["shaft_coupler_d3175"], dry_run=True)
    assert any("ignored when opening file_path directly" in n for n in gui_fp.notes)

