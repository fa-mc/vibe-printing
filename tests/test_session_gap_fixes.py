"""Tests for ManufacturingIntent feature constraints, copies, elephant-foot advisories, start_print cancellation, and MCP stdio hardening."""

from __future__ import annotations

import asyncio
import io
import json
import struct
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

import pytest

from vibe_printing import advisor, bambu_lan, cli, gui, inventory, server, slicer, threemf
from vibe_printing.config import Settings
from vibe_printing.manifest import THREEMF_INTENT_PATH, resolve_manufacturing_intent

_CONTENT_TYPES_BASE = """<?xml version="1.0" encoding="UTF-8"?>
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


def _box_object_xml(oid: int, name: str, x0: float, y0: float, z0: float, dx: float, dy: float, dz: float) -> str:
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
    t_xml = "\n".join(f'          <triangle v1="{a}" v2="{b}" v3="{c}" />' for a, b, c in tris)
    return f"""    <object id="{oid}" name="{name}" type="model">
      <mesh>
        <vertices>
{v_xml}
        </vertices>
        <triangles>
{t_xml}
        </triangles>
      </mesh>
    </object>"""


def _write_box_3mf(
    path: Path,
    *,
    dx: float = 40.0,
    dy: float = 40.0,
    dz: float = 6.16,
    intent: dict[str, Any] | None = None,
    model_settings: str | None = None,
    layer_config_ranges: str | None = None,
    assembly: bool = False,
) -> Path:
    if assembly:
        box1 = _box_object_xml(2, "tile_a", 0, 0, 0, dx, dy, dz)
        box2 = _box_object_xml(3, "tile_b", dx + 10, 0, 0, dx, dy, dz)
        asm = """    <object id="4" name="KitAssembly" type="model">
      <components>
        <component objectid="2" transform="1 0 0 0 1 0 0 0 1 0 0 0" />
        <component objectid="3" transform="1 0 0 0 1 0 0 0 1 0 0 0" />
      </components>
    </object>"""
        body_xml = f"{box1}\n{box2}\n{asm}"
        build_xml = '<item objectid="4" transform="1 0 0 0 1 0 0 0 1 10 10 0" />'
    else:
        body_xml = _box_object_xml(2, "foosball_half", 0, 0, 0, dx, dy, dz)
        build_xml = '<item objectid="2" transform="1 0 0 0 1 0 0 0 1 10 10 0" />'

    model_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">
  <resources>
{body_xml}
  </resources>
  <build>
    {build_xml}
  </build>
</model>
"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES_BASE)
        zf.writestr("_rels/.rels", _RELS)
        zf.writestr("3D/3dmodel.model", model_xml)
        if intent is not None:
            zf.writestr(THREEMF_INTENT_PATH, json.dumps(intent, indent=2))
        if model_settings is not None:
            zf.writestr(threemf.MODEL_SETTINGS_PATH, model_settings)
        if layer_config_ranges is not None:
            zf.writestr(threemf.LAYER_CONFIG_RANGES_PATH, layer_config_ranges)
    return path


def _write_box_stl(path: Path, dx: float = 20.0, dy: float = 20.0, dz: float = 6.16) -> Path:
    verts = [
        (0.0, 0.0, 0.0),
        (dx, 0.0, 0.0),
        (dx, dy, 0.0),
        (0.0, dy, 0.0),
        (0.0, 0.0, dz),
        (dx, 0.0, dz),
        (dx, dy, dz),
        (0.0, dy, dz),
    ]
    tris = [
        (0, 2, 1), (0, 3, 2),
        (4, 5, 6), (4, 6, 7),
        (0, 1, 5), (0, 5, 4),
        (1, 2, 6), (1, 6, 5),
        (2, 3, 7), (2, 7, 6),
        (3, 0, 4), (3, 4, 7),
    ]
    out = bytearray(b"vibe-printing test box".ljust(80, b"\0"))
    out += struct.pack("<I", len(tris))
    for a, b, c in tris:
        out += struct.pack("<12fH", 0.0, 0.0, 0.0, *verts[a], *verts[b], *verts[c], 0)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(out))
    return path


def _foosball_like_intent(
    *,
    elephant_foot_modeled: bool = False,
    extra_features: list[dict[str, Any]] | None = None,
    supports_policy: str = "none",
) -> dict[str, Any]:
    feats: list[dict[str, Any]] = [
        {
            "id": "living_hinge_zone",
            "label": "Top living-hinge bridges",
            "kind": "living_hinge",
            "selector": {"type": "bbox", "min_mm": [0.0, 0.0, 4.4], "max_mm": [40.0, 40.0, 4.8]},
            "constraints": [
                {"rule": "no_supports", "strength": "must", "reason": "Keep hinges support-free."},
                {"rule": "fine_layers", "strength": "forbid", "reason": "Keep exact 2x0.20mm hinge layers."},
            ],
        },
        {
            "id": "spherical_domes",
            "label": "Curved +Z spherical outer domes",
            "kind": "cosmetic_surface",
            "selector": {"type": "bbox", "min_mm": [0.0, 0.0, 4.8], "max_mm": [40.0, 40.0, 6.16]},
            "constraints": [
                {
                    "rule": "fine_layers",
                    "value": 0.10,
                    "strength": "prefer",
                    "reason": "Use 0.10mm height-range modifier above Z=4.8mm for smooth domes.",
                }
            ],
        },
    ]
    if extra_features:
        feats.extend(extra_features)
    return {
        "schema_version": "1.0",
        "coordinate_frame": "cad_z_up_mm",
        "part": {"name": "foldable_foosball"},
        "tolerances": {
            "baked_in": True,
            "profile_name": "fdm_standard",
            "xy_compensation_policy": "preserve_zero",
            "elephant_foot_relief_modeled": elephant_foot_modeled,
            "design_assumptions": {"nozzle_mm": 0.4, "layer_height_mm": 0.2},
        },
        "structural": {"min_wall_loops": 4, "min_infill_pct": 100.0},
        "features": feats,
        "slicing_hints": {
            "layer_height_mm": {"min": 0.08, "target": 0.2, "max": 0.2},
            "supports": {"policy": supports_policy, "type": "auto"},
            "cooling_note": "Use 0.20mm base layers and 0.10mm domes.",
        },
    }


def _make_fake_settings(tmp_path: Path, *, elefant_foot_comp: str = "0") -> Settings:
    ws = tmp_path / "ws"
    for kind in ("machine", "process", "filament"):
        (ws / "presets" / kind).mkdir(parents=True, exist_ok=True)
        (tmp_path / "sys" / "BBL" / kind).mkdir(parents=True, exist_ok=True)

    (tmp_path / "sys" / "BBL" / "machine" / "Bambu Lab P1S 0.4 nozzle.json").write_text(
        json.dumps({
            "name": "Bambu Lab P1S 0.4 nozzle",
            "type": "machine",
            "instantiation": "true",
            "nozzle_diameter": ["0.4"],
            "min_layer_height": ["0.08"],
            "max_layer_height": ["0.28"],
        }),
        encoding="utf-8",
    )
    (tmp_path / "sys" / "BBL" / "process" / "0.20mm Standard @BBL X1C.json").write_text(
        json.dumps({
            "name": "0.20mm Standard @BBL X1C",
            "type": "process",
            "instantiation": "true",
            "layer_height": "0.2",
            "wall_loops": "2",
            "sparse_infill_density": "15%",
            "sparse_infill_pattern": "grid",
            "elefant_foot_compensation": elefant_foot_comp,
            "compatible_printers": ["Bambu Lab P1S 0.4 nozzle"],
        }),
        encoding="utf-8",
    )
    (tmp_path / "sys" / "BBL" / "filament" / "Generic PETG @BBL X1C.json").write_text(
        json.dumps({
            "name": "Generic PETG @BBL X1C",
            "type": "filament",
            "instantiation": "true",
            "filament_type": ["PETG"],
            "nozzle_temperature": ["245"],
            "textured_plate_temp": ["70"],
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
        printer_ip="192.168.1.50",
        printer_serial="01P00A000000001",
        access_code="12345678",
        default_machine="Bambu Lab P1S 0.4 nozzle",
        default_process="0.20mm Standard @BBL X1C",
    )


def _install_fake_orca_run(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    captured: list[bytes] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        in_file = Path(cmd[-1])
        captured.append(in_file.read_bytes())
        out_dir = Path(cmd[cmd.index("--outputdir") + 1])
        out_name = cmd[cmd.index("--export-3mf") + 1]
        proc_path = Path(cmd[cmd.index("--load-settings") + 1].split(";")[1])
        proc_cfg = json.loads(proc_path.read_text(encoding="utf-8"))
        gcode_lines = [
            "; total layer number: 38",
            "; total estimated time: 45m 0s",
            "; filament_type = PETG",
            "; nozzle_temperature = 245",
            "; textured_plate_temp = 70",
        ]
        for k, v in proc_cfg.items():
            if isinstance(v, (str, int, float)):
                gcode_lines.append(f"; {k} = {v}")
        with zipfile.ZipFile(out_dir / out_name, "w") as zf:
            zf.writestr("Metadata/plate_1.gcode", "\n".join(gcode_lines) + "\n")
            zf.writestr("Metadata/slice_info.config", '<config><plate><filament id="1" type="PETG" used_g="18.5"/></plate></config>')
            zf.writestr("Metadata/project_settings.config", json.dumps({"filament_settings_id": ["Generic PETG @BBL X1C"]}))
            if in_file.suffix.lower() == ".3mf":
                with zipfile.ZipFile(in_file, "r") as zin:
                    if threemf.LAYER_CONFIG_RANGES_PATH in zin.namelist():
                        zf.writestr(threemf.LAYER_CONFIG_RANGES_PATH, zin.read(threemf.LAYER_CONFIG_RANGES_PATH))

        class _Proc:
            returncode = 0
            stdout = ""
            stderr = ""

        return _Proc()

    monkeypatch.setattr(slicer.subprocess, "run", fake_run)
    return captured


# ---------------------------------------------------------------------------
# 1. Per-region ManufacturingIntent.features[*].constraints -> layer_config_ranges.xml
# ---------------------------------------------------------------------------


def test_feature_constraints_generate_layer_config_ranges_and_respect_forbid(tmp_path: Path) -> None:
    intent = _foosball_like_intent()
    src = _write_box_3mf(tmp_path / "foosball.3mf", intent=intent)
    dst = tmp_path / "foosball_staged.3mf"
    orig_bytes = src.read_bytes()

    resolved = resolve_manufacturing_intent(intent, src, src)
    assert len(resolved.features) == 2
    assert resolved.elephant_foot_relief_modeled is False
    assert resolved.design_layer_height_mm == pytest.approx(0.2)
    assert any("Cooling note:" in n for n in resolved.notes)

    prep = threemf.prepare_3mf_for_slicing(
        src,
        dst,
        features=resolved.features,
        global_process={"layer_height": "0.2", "enable_support": "0"},
        machine_cfg={"min_layer_height": ["0.08"], "max_layer_height": ["0.28"]},
        design_layer_height_mm=resolved.design_layer_height_mm,
        layer_height_hints=resolved.layer_height_hints,
    )
    assert prep.modified is True
    assert src.read_bytes() == orig_bytes
    assert prep.unapplied_constraints == []
    assert len(prep.applied_height_ranges) == 1
    assert prep.applied_height_ranges[0]["min_z"] == pytest.approx(4.8)
    assert prep.applied_height_ranges[0]["max_z"] == pytest.approx(6.16)
    assert prep.applied_height_ranges[0]["options"] == {"layer_height": "0.1"}
    # living_hinge_zone constraints (no_supports + fine_layers=forbid) are recorded as satisfied, never silently dropped
    sat_rules = {(c["feature_id"], c["rule"]) for c in prep.satisfied_constraints}
    assert ("living_hinge_zone", "no_supports") in sat_rules
    assert ("living_hinge_zone", "fine_layers") in sat_rules

    with zipfile.ZipFile(dst) as zf:
        assert threemf.LAYER_CONFIG_RANGES_PATH in zf.namelist()
        assert THREEMF_INTENT_PATH in zf.namelist()
        ct = zf.read(threemf.CONTENT_TYPES_PATH).decode("utf-8")
        assert 'Extension="xml"' in ct
        lcr = ET.fromstring(zf.read(threemf.LAYER_CONFIG_RANGES_PATH))

    objs = lcr.findall("./object")
    assert len(objs) == 1 and objs[0].attrib["id"] == "1"
    ranges = objs[0].findall("./range")
    assert len(ranges) == 1
    assert ranges[0].attrib["min_z"] == "4.8"
    assert ranges[0].attrib["max_z"] == "6.16"
    opts = {o.attrib["opt_key"]: o.text for o in ranges[0].findall("./option")}
    assert opts == {"layer_height": "0.1"}


def test_overlapping_forbid_clips_fine_layers_and_pins_finer_global_preset(tmp_path: Path) -> None:
    intent = _foosball_like_intent()
    # Make spherical_domes overlap living_hinge_zone [4.4, 4.8] -> should split into [4.0, 4.4] and [4.8, 6.16]
    intent["features"][1]["selector"] = {"type": "bbox", "min_mm": [0.0, 0.0, 4.0], "max_mm": [40.0, 40.0, 6.16]}
    src = _write_box_3mf(tmp_path / "overlap.3mf", intent=intent)
    dst = tmp_path / "overlap_staged.3mf"

    prep = threemf.prepare_3mf_for_slicing(
        src,
        dst,
        features=intent["features"],
        global_process={"layer_height": "0.12", "enable_support": "0"},  # finer than design 0.20mm!
        machine_cfg={"min_layer_height": ["0.08"], "max_layer_height": ["0.28"]},
        design_layer_height_mm=0.2,
    )
    assert prep.modified is True
    with zipfile.ZipFile(dst) as zf:
        lcr = ET.fromstring(zf.read(threemf.LAYER_CONFIG_RANGES_PATH))
    ranges = [
        (r.attrib["min_z"], r.attrib["max_z"], {o.attrib["opt_key"]: o.text for o in r.findall("./option")})
        for r in lcr.findall("./object[@id='1']/range")
    ]
    assert ranges == [
        ("4", "4.4", {"layer_height": "0.1"}),
        ("4.4", "4.8", {"layer_height": "0.2"}),  # actively pinned to CAD base 0.2mm over finer 0.12mm preset!
        ("4.8", "6.16", {"layer_height": "0.1"}),
    ]


def test_unapplied_feature_constraints_emit_explicit_warning_advisories(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = _make_fake_settings(tmp_path, elefant_foot_comp="0.15")
    _install_fake_orca_run(monkeypatch)
    intent = _foosball_like_intent(
        supports_policy="everywhere",
        extra_features=[
            {
                "id": "mating_bore",
                "label": "Precision bearing bore",
                "kind": "bearing_seat",
                "selector": {"type": "bbox", "min_mm": [10.0, 10.0, 0.0], "max_mm": [18.0, 18.0, 4.0]},
                "constraints": [
                    {"rule": "no_seam", "strength": "must", "reason": "No Z-seam inside bearing race."},
                    {"rule": "solid_region", "strength": "prefer", "reason": "Localized XY boss."},
                ],
            },
            {
                "id": "full_band_solid",
                "label": "Full-layer mounting flange",
                "kind": "mating_plane",
                "selector": {"type": "bbox", "min_mm": [0.0, 0.0, 0.0], "max_mm": [40.0, 40.0, 1.2]},
                "constraints": [
                    {"rule": "solid_region", "strength": "must", "reason": "Solid base flange."},
                ],
            },
        ],
    )
    src = _write_box_3mf(tmp_path / "adv.3mf", intent=intent)

    # Check analyze_model surfaces every unapplied constraint as structured warning advisory
    rep = advisor.analyze_model(s, model_path=str(src), filament="Generic PETG @BBL X1C")
    unapplied_advs = [a for a in rep.advisories if a["id"] == "intent_unapplied_feature_constraint"]
    unapplied_rules = {(a["evidence"]["feature_id"], a["evidence"]["rule"]) for a in unapplied_advs}
    assert ("living_hinge_zone", "no_supports") in unapplied_rules  # supports enabled globally -> cannot block locally
    assert ("mating_bore", "no_seam") in unapplied_rules
    assert ("mating_bore", "solid_region") in unapplied_rules  # localized XY bbox not blindly widened
    # Full-XY flange solid_region WAS auto-applied!
    assert ("full_band_solid", "solid_region") not in unapplied_rules
    assert any(hr["feature_id"] == "full_band_solid" for hr in rep.context["feature_height_ranges"])

    # Even with advisory_mode="off", slice_model STILL surfaces unapplied feature constraints!
    res = slicer.slice_model(s, model_path=str(src), filament="Generic PETG @BBL X1C", advisory_mode="off")
    slice_unapplied = [a for a in res.advisories if a["id"] == "intent_unapplied_feature_constraint"]
    assert len(slice_unapplied) == 3

    # Check layer_config_ranges.xml always includes layer_height even on solid_region range
    with zipfile.ZipFile(res.sliced_file) as zf:
        lcr = ET.fromstring(zf.read(threemf.LAYER_CONFIG_RANGES_PATH))
    for r in lcr.findall("./object/range"):
        opt_keys = {o.attrib["opt_key"] for o in r.findall("./option")}
        assert "layer_height" in opt_keys


# ---------------------------------------------------------------------------
# 2. Native copies parameter across .3mf, .stl, analyze_model, slice_model, CLI, MCP
# ---------------------------------------------------------------------------


def test_copies_duplicates_3mf_items_preserving_intent_modifiers_and_height_ranges(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = _make_fake_settings(tmp_path, elefant_foot_comp="0.15")
    captured = _install_fake_orca_run(monkeypatch)
    intent = _foosball_like_intent()
    intent["structural"]["reinforced_regions"] = [
        {
            "label": "strong_half",
            "selector": {"type": "body", "name": "foosball_half"},
            "requirement": {"min_wall_loops": 6, "solid": True},
        }
    ]
    existing_ms = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <object id="2">
    <metadata key="name" value="foosball_half"/>
    <metadata key="extruder" value="1"/>
  </object>
  <plate>
    <metadata key="plater_id" value="1"/>
    <model_instance>
      <metadata key="object_id" value="2"/>
      <metadata key="identify_id" value="101"/>
    </model_instance>
  </plate>
  <assemble>
    <assemble_item object_id="2" instance_id="0" offset="0 0 0"/>
  </assemble>
</config>
"""
    src = _write_box_3mf(tmp_path / "half.3mf", intent=intent, model_settings=existing_ms)
    orig_bytes = src.read_bytes()

    # analyze_model with copies=2 reports 2 non-overlapping bodies and zero false overlap warnings
    rep = advisor.analyze_model(s, model_path=str(src), filament="Generic PETG @BBL X1C", copies=2)
    assert rep.context["copies"] == 2
    assert rep.geometry["body_count"] == 2
    assert rep.geometry["overlapping_body_pairs"] == []
    assert rep.geometry["fits_on_bed"] is True
    assert not any(a["id"] == "multibody_assembly_detected" for a in rep.advisories)

    # Too many copies accurately triggers bed overflow critical advisory
    rep_big = advisor.analyze_model(s, model_path=str(src), filament="Generic PETG @BBL X1C", copies=40)
    assert rep_big.geometry["fits_on_bed"] is False
    assert any(a["id"] == "exceeds_bed_bounds" and a["severity"] == "critical" for a in rep_big.advisories)

    # slice_model with copies=2
    res = slicer.slice_model(s, model_path=str(src), filament="Generic PETG @BBL X1C", copies=2, advisory_mode="off")
    assert src.read_bytes() == orig_bytes
    assert res.copies == 2
    assert any("2 copies" in n for n in res.notes)

    staged = tmp_path / "captured_staged.3mf"
    staged.write_bytes(captured[-1])
    with zipfile.ZipFile(staged) as zf:
        root_model = ET.fromstring(zf.read("3D/3dmodel.model"))
        ns = "{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}"
        items = root_model.findall(f"./{ns}build/{ns}item")
        assert len(items) == 2
        # Distinct object IDs (copy 2 is lightweight <components> wrapper with zero mesh duplication)
        assert items[0].attrib["objectid"] == "2"
        assert items[1].attrib["objectid"] == "3"
        meshes = root_model.findall(f"./{ns}resources/{ns}object/{ns}mesh")
        assert len(meshes) == 1  # zero mesh duplication!
        # Height-range modifiers apply to BOTH 1-based object indices (id="1" and id="2")
        lcr = ET.fromstring(zf.read(threemf.LAYER_CONFIG_RANGES_PATH))
        lcr_ids = [o.attrib["id"] for o in lcr.findall("./object")]
        assert lcr_ids == ["1", "2"]
        for oid_idx in ("1", "2"):
            r = lcr.find(f"./object[@id='{oid_idx}']/range")
            assert r is not None and r.attrib["min_z"] == "4.8" and r.attrib["max_z"] == "6.16"
            assert r.find("./option[@opt_key='layer_height']").text == "0.1"
        # model_settings.config cloned to copy 2 including plate model_instance & assemble_item
        ms = ET.fromstring(zf.read(threemf.MODEL_SETTINGS_PATH))
        ms_objs = {o.attrib["id"]: o for o in ms.findall("./object")}
        assert set(ms_objs.keys()) == {"2", "3"}
        meta_copy2 = {m.attrib["key"]: m.attrib["value"] for m in ms_objs["3"].findall("./metadata")}
        assert meta_copy2["wall_loops"] == "6"
        assert meta_copy2["sparse_infill_density"] == "100%"
        plate_oids = [
            m.attrib["value"]
            for inst in ms.findall("./plate/model_instance")
            for m in inst.findall("./metadata")
            if m.attrib.get("key") == "object_id"
        ]
        assert plate_oids == ["2", "3"]
        asm_oids = [a.attrib["object_id"] for a in ms.findall("./assemble/assemble_item")]
        assert asm_oids == ["2", "3"]
        assert THREEMF_INTENT_PATH in zf.namelist()

    # Sliced output preserves embedded ManufacturingIntent and layer_config_ranges.xml
    with zipfile.ZipFile(res.sliced_file) as zf:
        assert THREEMF_INTENT_PATH in zf.namelist()
        assert threemf.LAYER_CONFIG_RANGES_PATH in zf.namelist()


def test_copies_stl_and_exclude_bodies_and_validation_and_surfaces(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = _make_fake_settings(tmp_path, elefant_foot_comp="0.15")
    captured = _install_fake_orca_run(monkeypatch)

    # 1. STL + sidecar .intent.json + copies=2
    stl = _write_box_stl(tmp_path / "dome.stl", dx=30.0, dy=30.0, dz=6.16)
    (tmp_path / "dome.intent.json").write_text(json.dumps(_foosball_like_intent()), encoding="utf-8")

    rep_stl = advisor.analyze_model(s, model_path=str(stl), filament="Generic PETG @BBL X1C", copies=2)
    assert rep_stl.context["copies"] == 2
    assert rep_stl.geometry["body_count"] == 2
    assert rep_stl.geometry["overlapping_body_pairs"] == []

    res_stl = slicer.slice_model(s, model_path=str(stl), filament="Generic PETG @BBL X1C", copies=2, advisory_mode="off")
    assert res_stl.copies == 2
    staged_stl = tmp_path / "stl_staged.3mf"
    staged_stl.write_bytes(captured[-1])
    with zipfile.ZipFile(staged_stl) as zf:
        lcr = ET.fromstring(zf.read(threemf.LAYER_CONFIG_RANGES_PATH))
        assert [o.attrib["id"] for o in lcr.findall("./object")] == ["1", "2"]

    # 2. Validation errors
    with pytest.raises(ValueError, match="positive integer"):
        slicer.slice_model(s, model_path=str(stl), filament="Generic PETG @BBL X1C", copies=0)
    with pytest.raises(ValueError, match="positive integer"):
        advisor.analyze_model(s, model_path=str(stl), copies=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="copies=1"):
        slicer.slice_model(s, model_path=str(stl), filament="Generic PETG @BBL X1C", copies=2, center_x=100.0)

    # 3. Assembly 3MF + exclude_bodies + copies=2 + pre-existing layer_config_ranges.xml
    pre_lcr = """<?xml version="1.0" encoding="UTF-8"?>
<objects>
  <object id="1">
    <range min_z="1" max_z="2">
      <option opt_key="layer_height">0.12</option>
    </range>
  </object>
</objects>
"""
    asm = _write_box_3mf(tmp_path / "kit.3mf", assembly=True, layer_config_ranges=pre_lcr)
    res_asm = slicer.slice_model(
        s,
        model_path=str(asm),
        filament="Generic PETG @BBL X1C",
        exclude_bodies=["tile_a"],
        copies=2,
        advisory_mode="off",
    )
    assert res_asm.copies == 2
    staged_asm = tmp_path / "asm_staged.3mf"
    staged_asm.write_bytes(captured[-1])
    with zipfile.ZipFile(staged_asm) as zf:
        lcr_asm = ET.fromstring(zf.read(threemf.LAYER_CONFIG_RANGES_PATH))
        assert [o.attrib["id"] for o in lcr_asm.findall("./object")] == ["1", "2"]
        assert lcr_asm.find("./object[@id='2']/range/option[@opt_key='layer_height']").text == "0.12"

    # 4. compare_slices, open_in_slicer, CLI --copies, and MCP tool schemas
    cmp_out = slicer.compare_slices(
        s,
        model_path=str(asm),
        filament="Generic PETG @BBL X1C",
        variants=[{"name": "two_up", "copies": 2}],
        advisory_mode="off",
    )
    assert cmp_out[0]["copies"] == 2

    gui_res = gui.open_in_slicer(
        s,
        model_path=str(asm),
        filament="Generic PETG @BBL X1C",
        copies=2,
        advisory_mode="off",
        dry_run=True,
    )
    assert any("2 copies" in n for n in gui_res.notes)

    monkeypatch.setattr(cli, "load_settings", lambda: s)
    assert cli.main(["analyze", str(asm), "--filament", "Generic PETG @BBL X1C", "--copies", "2"]) == 0
    assert cli.main(["slice", str(asm), "--filament", "Generic PETG @BBL X1C", "--copies", "2", "--advisory", "off"]) == 0

    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    for tname in ("slice_model", "analyze_model", "compare_slices", "open_in_slicer", "app_run_slice", "app_analyze_model"):
        assert "copies" in tools[tname].inputSchema.get("properties", {})


# ---------------------------------------------------------------------------
# 3. Structured elephant_foot_relief_modeled: false handling
# ---------------------------------------------------------------------------


def test_elephant_foot_relief_modeled_false_advisory_and_geometry_auto(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = _write_box_3mf(tmp_path / "ef.3mf", intent=_foosball_like_intent(elephant_foot_modeled=False))

    # Case A: Process preset has elefant_foot_compensation = 0 -> warning advisory + auto-apply 0.15
    s_zero = _make_fake_settings(tmp_path / "zero", elefant_foot_comp="0")
    _install_fake_orca_run(monkeypatch)
    rep_zero = advisor.analyze_model(s_zero, model_path=str(src), filament="Generic PETG @BBL X1C")
    ef_advs = [a for a in rep_zero.advisories if a["id"] == "elephant_foot_compensation_recommended"]
    assert len(ef_advs) == 1
    assert ef_advs[0]["severity"] == "warning"
    assert ef_advs[0]["auto_applicable"] is True
    assert ef_advs[0]["recommended_overrides"] == {"elefant_foot_compensation": 0.15}
    assert rep_zero.suggested_overrides.get("elefant_foot_compensation") == 0.15

    res_auto = slicer.slice_model(
        s_zero,
        model_path=str(src),
        filament="Generic PETG @BBL X1C",
        advisory_mode="auto",
    )
    assert "elephant_foot_compensation_recommended" in res_auto.applied_advisories
    assert "elefant_foot_compensation" in res_auto.overrides.get("process", [])

    # Explicit user lock (elefant_foot_compensation=0) is respected with conflict note
    rep_locked = advisor.analyze_model(
        s_zero,
        model_path=str(src),
        filament="Generic PETG @BBL X1C",
        overrides={"elefant_foot_compensation": 0},
    )
    ef_locked = [a for a in rep_locked.advisories if a["id"] == "elephant_foot_compensation_recommended"]
    assert len(ef_locked) == 1
    assert ef_locked[0]["auto_applicable"] is False
    assert ef_locked[0]["conflicts_with"]

    # Case B: Process preset already has elefant_foot_compensation = 0.15 -> structured info advisory, no clobber
    s_active = _make_fake_settings(tmp_path / "active", elefant_foot_comp="0.15")
    rep_active = advisor.analyze_model(s_active, model_path=str(src), filament="Generic PETG @BBL X1C")
    ef_info = [a for a in rep_active.advisories if a["id"] == "elephant_foot_compensation_active"]
    assert len(ef_info) == 1
    assert ef_info[0]["severity"] == "info"
    assert ef_info[0]["current_values"] == {"elefant_foot_compensation": "0.15"}


# ---------------------------------------------------------------------------
# 4. In-flight start_print cancellation safety (bambu_lan + MCP)
# ---------------------------------------------------------------------------


def test_start_print_cancellation_before_mqtt_and_emergency_stop_after_dispatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = _make_fake_settings(tmp_path)
    gcode_3mf = tmp_path / "part.gcode.3mf"
    gcode_3mf.write_bytes(b"PK\x05\x06" + b"\x00" * 18)

    # Case 1: Cancelled during FTPS upload -> aborts upload, NEVER connects MQTT or publishes project_file
    mqtt_opened: list[bool] = []
    published_cmds: list[dict[str, Any]] = []

    class FakeSession:
        def __init__(self, settings: Settings, *, cancel_event: threading.Event | None = None) -> None:
            self.cancel_event = cancel_event
            self._lock = threading.Lock()
            self.state: dict[str, Any] = {"print": {"gcode_state": "IDLE"}}

        def __enter__(self) -> "FakeSession":
            mqtt_opened.append(True)
            bambu_lan._check_cancelled(self.cancel_event, "mqtt_connect")
            return self

        def __exit__(self, *exc: Any) -> None:
            return None

        def refresh(self, timeout: float = 10, *, cancel_event: threading.Event | None = None) -> dict[str, Any]:
            bambu_lan._check_cancelled(cancel_event or self.cancel_event, "mqtt_refresh")
            return self.state

        def publish(self, payload: dict[str, Any]) -> None:
            published_cmds.append(payload)

        def wait_for(self, predicate: Any, timeout: float, *, cancel_event: threading.Event | None = None) -> dict[str, Any]:
            ev = cancel_event or self.cancel_event
            if ev is not None and ev.wait(0.2):
                raise bambu_lan.PrintCancelledError("cancelled in wait")
            return self.state

    monkeypatch.setattr(bambu_lan, "PrinterSession", FakeSession)

    ev_post_upload = threading.Event()

    def fake_upload_then_cancel(settings: Settings, local_file: str, remote_name: str, *, cancel_event: threading.Event | None = None) -> None:
        # Simulate cancellation arriving right as FTPS upload finishes (before MQTT start trigger!)
        if cancel_event is not None:
            cancel_event.set()

    monkeypatch.setattr(bambu_lan, "upload", fake_upload_then_cancel)
    with pytest.raises(bambu_lan.PrintCancelledError, match="post_upload_pre_mqtt"):
        bambu_lan.start_print(s, str(gcode_3mf), tray_index=0, cancel_event=ev_post_upload)
    assert mqtt_opened == []
    assert published_cmds == []

    # Case 2: Cancelled mid-chunk inside _ImplicitFTPS.storbinary_noshutdown
    class DummyConn:
        def __init__(self) -> None:
            self.chunks = 0

        def __enter__(self) -> "DummyConn":
            return self

        def __exit__(self, *exc: Any) -> None:
            return None

        def sendall(self, data: bytes) -> None:
            self.chunks += 1
            ev_chunk.set()

    ev_chunk = threading.Event()
    ftp_obj = object.__new__(bambu_lan._ImplicitFTPS)
    conn = DummyConn()
    ftp_obj.voidcmd = lambda cmd: "200 OK"  # type: ignore[assignment]
    ftp_obj.transfercmd = lambda cmd: conn  # type: ignore[assignment]
    ftp_obj.voidresp = lambda: "226 Done"  # type: ignore[assignment]
    with pytest.raises(bambu_lan.PrintCancelledError, match="ftps_upload"):
        ftp_obj.storbinary_noshutdown("STOR test.gcode.3mf", io.BytesIO(b"x" * 200_000), blocksize=65536, cancel_event=ev_chunk)
    assert conn.chunks == 1  # stopped immediately before sending chunk 2!

    # Case 3: Cancelled right AFTER MQTT project_file dispatch -> emergency MQTT stop sent automatically!
    mqtt_opened.clear()
    published_cmds.clear()
    ev_after_dispatch = threading.Event()
    monkeypatch.setattr(bambu_lan, "upload", lambda *a, **kw: None)

    class CancelRightAfterDispatchSession(FakeSession):
        def publish(self, payload: dict[str, Any]) -> None:
            super().publish(payload)
            cmd = payload.get("print", {}).get("command")
            if cmd == "project_file":
                # Simulate cancellation arriving 10ms after dispatch and printer entering PREPARE
                ev_after_dispatch.set()
                with self._lock:
                    self.state = {"print": {"gcode_state": "PREPARE"}}
            elif cmd == "stop":
                with self._lock:
                    self.state = {"print": {"gcode_state": "FAILED"}}

    monkeypatch.setattr(bambu_lan, "PrinterSession", CancelRightAfterDispatchSession)
    t0 = time.monotonic()
    with pytest.raises(bambu_lan.PrintCancelledError, match="confirmed stopped"):
        bambu_lan.start_print(s, str(gcode_3mf), tray_index=0, cancel_event=ev_after_dispatch)
    assert (time.monotonic() - t0) < 3.0, "Expected fast confirmed stop without sleeping full watch_s"
    cmds = [p["print"]["command"] for p in published_cmds]
    assert cmds[0] == "project_file"
    assert "stop" in cmds[1:]

    # Case 4: Printer transitions to RUNNING during FTPS upload -> refuses dispatch and never sends stop
    published_cmds.clear()

    class ActiveAfterUploadSession(FakeSession):
        def refresh(self, timeout: float = 10, *, cancel_event: threading.Event | None = None) -> dict[str, Any]:
            return {"print": {"gcode_state": "RUNNING", "subtask_name": "other_job"}}

    monkeypatch.setattr(bambu_lan, "PrinterSession", ActiveAfterUploadSession)
    with pytest.raises(RuntimeError, match="refusing to dispatch or disturb active print"):
        bambu_lan.start_print(s, str(gcode_3mf), tray_index=0, cancel_event=threading.Event())
    assert published_cmds == []

    # Case 5: P1S SD unzip lag — printer is still IDLE when initial stop fires, enters PREPARE 0.35s later ->
    # _abort_dispatched_print immediately sends follow-up stop upon ACTIVE transition and confirms FAILED!
    published_cmds.clear()
    ev_lag = threading.Event()

    class DelayedPrepareSession(FakeSession):
        def publish(self, payload: dict[str, Any]) -> None:
            super().publish(payload)
            cmd = payload.get("print", {}).get("command")
            if cmd == "project_file":
                ev_lag.set()
                # Printer stays IDLE while unzipping, then enters PREPARE after 0.35s
                def _enter_prepare() -> None:
                    time.sleep(0.35)
                    with self._lock:
                        self.state = {"print": {"gcode_state": "PREPARE"}}

                threading.Thread(target=_enter_prepare, daemon=True).start()
            elif cmd == "stop":
                with self._lock:
                    if self.state.get("print", {}).get("gcode_state") == "PREPARE":
                        self.state = {"print": {"gcode_state": "FAILED"}}

    monkeypatch.setattr(bambu_lan, "PrinterSession", DelayedPrepareSession)
    with pytest.raises(bambu_lan.PrintCancelledError, match="confirmed stopped"):
        bambu_lan.start_print(s, str(gcode_3mf), tray_index=0, cancel_event=ev_lag)
    lag_cmds = [p["print"]["command"] for p in published_cmds]
    assert lag_cmds[0] == "project_file"
    assert lag_cmds.count("stop") >= 2


# ---------------------------------------------------------------------------
# 5. MCP server stdio / cancellation hardening & AGENTS.md guardrail
# ---------------------------------------------------------------------------


def test_mcp_stdio_survives_mid_call_cancel_and_abrupt_pipe_close(tmp_path: Path) -> None:
    """Subprocess test verifying mid-call cancellation keeps server alive and broken pipes exit with code 0."""
    gcode_3mf = tmp_path / "job.gcode.3mf"
    with zipfile.ZipFile(gcode_3mf, "w") as zf:
        zf.writestr("Metadata/plate_1.gcode", "; filament_type = PETG\n; nozzle_temperature = 245\n; total estimated time: 10m\n")
        zf.writestr("Metadata/slice_info.config", '<config><plate><filament id="1" type="PETG" used_g="12.0"/></plate></config>')

    driver = f"""
import time
from vibe_printing import inventory, server

_orig_check = inventory.check_filament_for_job
def _slow_check(*a, **kw):
    ev = server._CURRENT_CANCEL_EVENT.get()
    for _ in range(40):
        if ev is not None and ev.is_set():
            break
        time.sleep(0.025)
    return _orig_check(*a, **kw)
inventory.check_filament_for_job = _slow_check
server.main()
"""

    def send(proc: subprocess.Popen[str], obj: dict[str, Any]) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()

    # Sub-test A: Interrupt check_filament_for_job mid-call via notifications/cancelled -> server stays healthy!
    p = subprocess.Popen(
        [sys.executable, "-c", driver],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert p.stdout is not None and p.stdin is not None
    send(p, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}})
    init_resp = json.loads(p.stdout.readline())
    assert init_resp["id"] == 1
    send(p, {"jsonrpc": "2.0", "method": "notifications/initialized"})

    send(p, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "check_filament_for_job", "arguments": {"sliced_file": str(gcode_3mf)}}})
    time.sleep(0.1)
    send(p, {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2, "reason": "user message"}})
    cancel_resp = json.loads(p.stdout.readline())
    assert cancel_resp["id"] == 2
    assert "error" in cancel_resp

    # Subsequent call on the exact same server process succeeds cleanly
    send(p, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_algorithms", "arguments": {}}})
    next_resp = json.loads(p.stdout.readline())
    assert next_resp["id"] == 3
    assert "result" in next_resp and next_resp["result"].get("isError") is False

    p.stdin.close()
    _, err = p.communicate(timeout=5)
    assert p.returncode == 0, f"Expected clean exit 0, got {p.returncode}: {err}"

    # Sub-test B: Abrupt stdout + stdin close mid-call exits cleanly with return code 0 (never 1 or 120)
    p2 = subprocess.Popen(
        [sys.executable, "-c", driver],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert p2.stdout is not None and p2.stdin is not None
    send(p2, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}})
    p2.stdout.readline()
    send(p2, {"jsonrpc": "2.0", "method": "notifications/initialized"})
    send(p2, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "check_filament_for_job", "arguments": {"sliced_file": str(gcode_3mf)}}})
    time.sleep(0.08)
    p2.stdout.close()
    p2.stdin.close()
    err2 = p2.stderr.read() if p2.stderr else ""
    rc2 = p2.wait(timeout=5)
    assert rc2 == 0, f"Expected exit code 0 on broken pipe, got {rc2}: {err2}"
    assert "Traceback" not in err2


def test_override_intent_and_print_json_layout_copies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = _make_fake_settings(tmp_path, elefant_foot_comp="0.15")
    captured = _install_fake_orca_run(monkeypatch)
    src = _write_box_3mf(tmp_path / "foosball.3mf", intent=_foosball_like_intent())

    # override_intent=True with explicit layer_height skips fine_layers height-range modifiers
    res_ov = slicer.slice_model(
        s,
        model_path=str(src),
        filament="Generic PETG @BBL X1C",
        overrides={"layer_height": 0.16},
        override_intent=True,
        advisory_mode="off",
    )
    assert any("override_intent=True skipped feature" in n for n in res_ov.notes)
    staged_ov = tmp_path / "staged_ov.3mf"
    staged_ov.write_bytes(captured[-1])
    with zipfile.ZipFile(staged_ov) as zf:
        assert threemf.LAYER_CONFIG_RANGES_PATH not in zf.namelist()

    # *.print.json layout.copies is honored automatically and overridable by explicit copies=
    stl = _write_box_stl(tmp_path / "clip.stl")
    manifest = tmp_path / "clip.print.json"
    manifest.write_text(
        json.dumps({
            "schema_version": "1.0",
            "model": {"path": "clip.stl"},
            "material": {"filament": "Generic PETG @BBL X1C"},
            "layout": {"arrange": True, "copies": 3},
        }),
        encoding="utf-8",
    )
    res_man = slicer.slice_model(s, manifest_path=str(manifest), advisory_mode="off")
    assert res_man.copies == 3
    res_man_ov = slicer.slice_model(s, manifest_path=str(manifest), copies=2, advisory_mode="off")
    assert res_man_ov.copies == 2


def test_mcp_stdio_start_print_cancelled_mid_upload_never_dispatches_mqtt(tmp_path: Path) -> None:
    """End-to-end MCP stdio test: cancelling start_print mid-FTPS aborts before MQTT project_file."""
    gcode_3mf = tmp_path / "part.gcode.3mf"
    with zipfile.ZipFile(gcode_3mf, "w") as zf:
        zf.writestr("Metadata/plate_1.gcode", "; filament_type = PETG\n; nozzle_temperature = 245\n; total estimated time: 10m\n")
        zf.writestr("Metadata/slice_info.config", '<config><plate><filament id="1" type="PETG" used_g="12.0"/></plate></config>')
    marker_file = tmp_path / "mqtt_dispatched.txt"
    upload_started_file = tmp_path / "upload_started.txt"

    driver = f"""
import time
from pathlib import Path
from vibe_printing import bambu_lan, server
from vibe_printing.config import Settings

s = Settings(
    workspace_root=Path({str(tmp_path)!r}),
    presets_dir=Path({str(tmp_path)!r}) / "presets",
    output_dir=Path({str(tmp_path)!r}) / "out",
    orca_datadir=Path({str(tmp_path)!r}) / "datadir",
    orca_exe=None,
    orca_profiles_dir=None,
    bambu_exe=None,
    bambu_system_dir=None,
    bambu_resources_dir=None,
    printer_ip="127.0.0.1",
    printer_serial="01P00A000000001",
    access_code="12345678",
)
server._settings = lambda: s
bambu_lan.get_state = lambda _s: {{
    "print": {{
        "gcode_state": "IDLE",
        "ams": {{"ams": [{{"id": "0", "tray": [{{"id": "0", "tray_type": "PETG", "tray_sub_brands": "PolyLite", "tray_color": "0000FFFF"}}]}}]}},
    }}
}}

def _slow_upload(settings, local_file, remote_name, *, cancel_event=None):
    Path({str(upload_started_file)!r}).write_text("started", encoding="utf-8")
    for _ in range(100):
        bambu_lan._check_cancelled(cancel_event, "ftps_upload")
        time.sleep(0.02)

class _TrapSession:
    def __init__(self, *a, **kw):
        pass
    def __enter__(self):
        Path({str(marker_file)!r}).write_text("MQTT_CALLED", encoding="utf-8")
        return self
    def __exit__(self, *exc):
        return None

bambu_lan.upload = _slow_upload
bambu_lan.PrinterSession = _TrapSession
server.main()
"""

    p = subprocess.Popen(
        [sys.executable, "-c", driver],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert p.stdout is not None and p.stdin is not None

    def send(obj: dict[str, Any]) -> None:
        assert p.stdin is not None
        p.stdin.write(json.dumps(obj) + "\n")
        p.stdin.flush()

    send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}})
    assert json.loads(p.stdout.readline())["id"] == 1
    send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    send({
        "jsonrpc": "2.0",
        "id": 42,
        "method": "tools/call",
        "params": {
            "name": "start_print",
            "arguments": {"sliced_file": str(gcode_3mf), "ams_slot": 1, "user_confirmed": True},
        },
    })
    deadline = time.monotonic() + 5.0
    while not upload_started_file.is_file() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert upload_started_file.is_file(), "Expected start_print to enter FTPS upload"

    send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 42, "reason": "user aborted"}})
    cancel_resp = json.loads(p.stdout.readline())
    assert cancel_resp["id"] == 42 and "error" in cancel_resp

    # Wait briefly to verify worker thread aborts cleanly without ever touching MQTT
    time.sleep(0.2)
    assert not marker_file.exists(), "MQTT PrinterSession must NEVER be entered after mid-upload cancellation!"

    # Server remains healthy after cancelling start_print
    send({"jsonrpc": "2.0", "id": 43, "method": "tools/call", "params": {"name": "list_algorithms", "arguments": {}}})
    ok_resp = json.loads(p.stdout.readline())
    assert ok_resp["id"] == 43 and ok_resp["result"].get("isError") is False

    p.stdin.close()
    _, err = p.communicate(timeout=5)
    assert p.returncode == 0, f"Expected exit code 0, got {p.returncode}: {err}"


def test_agents_md_documents_start_print_cancel_guardrail() -> None:
    agents_md = (Path(__file__).resolve().parent.parent / "AGENTS.md").read_text(encoding="utf-8")
    assert "printer_status" in agents_md
    assert "is_actively_printing" in agents_md
    assert "is_prep" in agents_md
    assert "stop_print" in agents_md


def test_mcp_stdio_early_cancel_id_reuse_and_stdout_only_close(tmp_path: Path) -> None:
    """Verify early notifications/cancelled matches int requestId, never poisons ID reuse, and stdout-only close exits cleanly."""
    tool_ran_marker = tmp_path / "tool_ran.txt"
    driver = f"""
from pathlib import Path
from vibe_printing import algorithms, server

_orig_list = algorithms.list_algorithms
def _marked_list():
    Path({str(tool_ran_marker)!r}).write_text("RAN", encoding="utf-8")
    return _orig_list()
algorithms.list_algorithms = _marked_list
server.main()
"""

    def send(proc: subprocess.Popen[str], obj: dict[str, Any]) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()

    # Sub-test A: Early cancel with int requestId=7 before tools/call(id=7), then reuse id=7 cleanly
    p = subprocess.Popen(
        [sys.executable, "-c", driver],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert p.stdout is not None and p.stdin is not None
    send(p, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}})
    assert json.loads(p.stdout.readline())["id"] == 1
    send(p, {"jsonrpc": "2.0", "method": "notifications/initialized"})

    # Type check: cancelling str "7" must NOT cancel int 7, while cancelling int 7 cancels int 7
    send(p, {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 7, "reason": "early abort"}})
    send(p, {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "list_algorithms", "arguments": {}}})
    resp_cancelled = json.loads(p.stdout.readline())
    assert resp_cancelled["id"] == 7
    # FastMCP turns PrintCancelledError into a completed tool error response (no hang, _in_flight cleaned!)
    assert resp_cancelled.get("result", {}).get("isError") is True or "error" in resp_cancelled
    assert not tool_ran_marker.exists(), "Tool body must not run when early-cancelled"

    # Reusing the exact same integer id=7 MUST succeed (proves early ID was popped and not poisoned)
    send(p, {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "list_algorithms", "arguments": {}}})
    resp_reused = json.loads(p.stdout.readline())
    assert resp_reused["id"] == 7
    assert resp_reused.get("result", {}).get("isError") is False
    assert tool_ran_marker.is_file()

    p.stdin.close()
    _, err = p.communicate(timeout=5)
    assert p.returncode == 0, f"Expected clean exit 0, got {p.returncode}: {err}"

    # Sub-test B: Close stdout ONLY while keeping stdin open -> server exits promptly with RC=0 (no stdin.readline deadlock)
    p2 = subprocess.Popen(
        [sys.executable, "-c", "from vibe_printing import server; server.main()"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert p2.stdout is not None and p2.stdin is not None
    send(p2, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}})
    assert json.loads(p2.stdout.readline())["id"] == 1
    send(p2, {"jsonrpc": "2.0", "method": "notifications/initialized"})

    # Close ONLY stdout, keep stdin open, then send a request so stdout_writer hits broken pipe
    p2.stdout.close()
    send(p2, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list_algorithms", "arguments": {}}})
    rc2 = p2.wait(timeout=5)
    p2.stdin.close()
    err2 = p2.stderr.read() if p2.stderr else ""
    assert rc2 == 0, f"Expected exit code 0 on stdout-only close, got {rc2}: {err2}"
    assert "Traceback" not in err2


def test_copies_production_extension_uuids_assemble_offset_and_bed_centering(tmp_path: Path) -> None:
    """Verify 3MF Production Extension p:UUID regeneration, shifted assemble_item offsets, and bed centering on copies=2."""
    prod_ns = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
    orig_obj_uuid = "11111111-1111-4111-8111-111111111111"
    orig_comp_uuid = "22222222-2222-4222-8222-222222222222"
    orig_item_uuid = "33333333-3333-4333-8333-333333333333"

    ext_model_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" xmlns:p="{prod_ns}">
  <resources>
{_box_object_xml(1, "big_plate", 0, 0, 0, 100.0, 100.0, 6.0)}
  </resources>
  <build />
</model>
"""
    root_model_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" xmlns:p="{prod_ns}">
  <resources>
    <object id="2" name="AssemblyRoot" type="model" p:UUID="{orig_obj_uuid}">
      <components>
        <component p:path="/3D/Objects/object_1.model" objectid="1" p:UUID="{orig_comp_uuid}" transform="1 0 0 0 1 0 0 0 1 0 0 0" />
      </components>
    </object>
  </resources>
  <build p:UUID="44444444-4444-4444-8444-444444444444">
    <item objectid="2" p:UUID="{orig_item_uuid}" transform="1 0 0 0 1 0 0 0 1 78 78 0" />
  </build>
</model>
"""
    ms_xml = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <object id="2">
    <metadata key="name" value="AssemblyRoot"/>
    <part id="1" subtype="normal_part">
      <metadata key="name" value="big_plate"/>
    </part>
  </object>
  <assemble>
    <assemble_item object_id="2" instance_id="0" offset="78 78 0"/>
  </assemble>
</config>
"""
    src = tmp_path / "prod_centered.3mf"
    with zipfile.ZipFile(src, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES_BASE)
        zf.writestr("_rels/.rels", _RELS)
        zf.writestr("3D/3dmodel.model", root_model_xml)
        zf.writestr("3D/Objects/object_1.model", ext_model_xml)
        zf.writestr(threemf.MODEL_SETTINGS_PATH, ms_xml)

    dst = tmp_path / "prod_centered_2up.3mf"
    prep = threemf.prepare_3mf_for_slicing(src, dst, copies=2, bed_size_mm=(256.0, 256.0))
    assert prep.modified is True

    ns = "{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}"
    pns = f"{{{prod_ns}}}"
    with zipfile.ZipFile(dst) as zf:
        root_el = ET.fromstring(zf.read("3D/3dmodel.model"))
        ms_el = ET.fromstring(zf.read(threemf.MODEL_SETTINGS_PATH))

    # 1. Verify regenerated distinct p:UUIDs on cloned object, component, and item, and preserved p:path
    objs = {el.attrib["id"]: el for el in root_el.findall(f"./{ns}resources/{ns}object")}
    assert set(objs.keys()) == {"2", "3"}
    assert objs["3"].attrib[f"{pns}UUID"] != orig_obj_uuid
    comp3 = objs["3"].find(f"./{ns}components/{ns}component")
    assert comp3 is not None
    assert comp3.attrib[f"{pns}path"] == "/3D/Objects/object_1.model"
    assert comp3.attrib[f"{pns}UUID"] != orig_comp_uuid

    items = root_el.findall(f"./{ns}build/{ns}item")
    assert len(items) == 2
    assert items[1].attrib[f"{pns}UUID"] != orig_item_uuid

    # 2. Verify bed centering: 2 copies of 100mm + 6mm gap = 206mm -> centered at X=25 and X=131 (both inside [0, 256]!)
    tx0 = [float(v) for v in items[0].attrib["transform"].split()]
    tx1 = [float(v) for v in items[1].attrib["transform"].split()]
    assert tx0[9] == pytest.approx(25.0)
    assert tx1[9] == pytest.approx(131.0)
    assert tx0[10] == pytest.approx(78.0)
    assert tx1[10] == pytest.approx(78.0)

    # 3. Verify <assemble_item offset> matches the bed-centered copy 0 and shifted copy 2
    asm_by_oid = {
        a.attrib["object_id"]: [float(v) for v in a.attrib["offset"].split()]
        for a in ms_el.findall("./assemble/assemble_item")
    }
    assert asm_by_oid["2"][:2] == pytest.approx([25.0, 78.0])
    assert asm_by_oid["3"][:2] == pytest.approx([131.0, 78.0])


def test_feature_constraints_round1_edge_cases(tmp_path: Path) -> None:
    """Verify strict XY intersection, monotonic extra_perimeters, whole_part/body fine_layers, and forbid over pre-existing XML."""
    # 1. Disjoint XY bbox on excluded body must NOT fall back to unrelated kept object!
    asm = _write_box_3mf(tmp_path / "two_tiles.3mf", assembly=True, dx=40.0, dy=40.0, dz=6.0)
    feats_disjoint = [
        {
            "id": "tile_b_only_dome",
            "label": "Tile B dome",
            "selector": {"type": "bbox", "min_mm": [50.0, 0.0, 3.0], "max_mm": [90.0, 40.0, 6.0]},
            "constraints": [{"rule": "fine_layers", "value": 0.1, "strength": "prefer"}],
        },
        {
            "id": "off_model_zone",
            "label": "Off-model zone",
            "selector": {"type": "bbox", "min_mm": [200.0, 200.0, 1.0], "max_mm": [220.0, 220.0, 3.0]},
            "constraints": [{"rule": "fine_layers", "value": 0.1, "strength": "prefer"}],
        },
        {
            "id": "whole_part_fine",
            "label": "Whole part smooth",
            "selector": {"type": "whole_part"},
            "constraints": [{"rule": "fine_layers", "value": 0.12, "strength": "prefer"}],
        },
    ]
    prep_excl = threemf.prepare_3mf_for_slicing(
        asm,
        tmp_path / "two_tiles_excl.3mf",
        features=feats_disjoint,
        exclude_bodies=["tile_b"],
        global_process={"layer_height": "0.2"},
    )
    applied_fids = {r["feature_id"] for r in prep_excl.applied_height_ranges}
    assert "tile_b_only_dome" not in applied_fids
    assert "off_model_zone" not in applied_fids
    assert "whole_part_fine" in applied_fids
    assert any("excluded geometry" in n for n in prep_excl.notes)
    assert any(u["feature_id"] == "off_model_zone" for u in prep_excl.unapplied_constraints)

    # 2. Multi-part assembly body fine_layers warns about shared Z-band + monotonic extra_perimeters + strength="avoid"
    feats_multi = [
        {
            "id": "body_a_fine",
            "label": "Tile A fine",
            "selector": {"type": "body", "name": "tile_a"},
            "constraints": [{"rule": "fine_layers", "value": 0.12, "strength": "prefer"}],
        },
        {
            "id": "band_walls_1",
            "label": "Add 1 wall",
            "selector": {"type": "bbox", "min_mm": [0.0, 0.0, 0.0], "max_mm": [90.0, 40.0, 2.0]},
            "constraints": [
                {"rule": "extra_perimeters", "value": 1, "strength": "must"},
                {"rule": "no_supports", "strength": "avoid"},
            ],
        },
        {
            "id": "band_walls_2",
            "label": "Add 2 walls",
            "selector": {"type": "bbox", "min_mm": [0.0, 0.0, 2.0], "max_mm": [90.0, 40.0, 4.0]},
            "constraints": [{"rule": "extra_perimeters", "value": 2, "strength": "must"}],
        },
    ]
    prep_multi = threemf.prepare_3mf_for_slicing(
        asm,
        tmp_path / "two_tiles_multi.3mf",
        features=feats_multi,
        global_process={"layer_height": "0.2", "wall_loops": "4", "enable_support": "0"},
    )
    assert any("height-range layer_height applies across the entire assembly object" in n for n in prep_multi.notes)
    wall_by_fid = {r["feature_id"]: r["options"].get("wall_loops") for r in prep_multi.applied_height_ranges}
    assert wall_by_fid["band_walls_1"] == "5"  # 4 + 1
    assert wall_by_fid["band_walls_2"] == "6"  # 4 + 2 (strictly monotonic!)
    sat_avoid = [c for c in prep_multi.satisfied_constraints if c["feature_id"] == "band_walls_1" and c["rule"] == "no_supports"]
    assert sat_avoid and sat_avoid[0]["strength"] == "avoid" and sat_avoid[0]["selector_type"] == "bbox"

    # 3. fine_layers=forbid actively overrides a pre-existing finer layer_config_ranges.xml range!
    pre_lcr = """<?xml version="1.0" encoding="UTF-8"?>
<objects>
  <object id="1">
    <range min_z="0" max_z="6.16">
      <option opt_key="layer_height">0.12</option>
    </range>
  </object>
</objects>
"""
    src_pre = _write_box_3mf(tmp_path / "pre_fine.3mf", layer_config_ranges=pre_lcr)
    dst_pre = tmp_path / "pre_fine_out.3mf"
    prep_forbid = threemf.prepare_3mf_for_slicing(
        src_pre,
        dst_pre,
        features=[
            {
                "id": "hinge_forbid",
                "label": "Hinge forbid",
                "selector": {"type": "bbox", "min_mm": [0.0, 0.0, 4.4], "max_mm": [40.0, 40.0, 4.8]},
                "constraints": [{"rule": "fine_layers", "strength": "forbid"}],
            }
        ],
        global_process={"layer_height": "0.2"},
        design_layer_height_mm=0.2,
    )
    assert prep_forbid.modified is True
    with zipfile.ZipFile(dst_pre) as zf:
        lcr_out = ET.fromstring(zf.read(threemf.LAYER_CONFIG_RANGES_PATH))
    out_ranges = [
        (r.attrib["min_z"], r.attrib["max_z"], r.find("./option[@opt_key='layer_height']").text)
        for r in lcr_out.findall("./object[@id='1']/range")
    ]
    assert out_ranges == [("0", "4.4", "0.12"), ("4.4", "4.8", "0.2"), ("4.8", "6.16", "0.12")]


def test_slicer_advisor_manifest_gui_round1_fixes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover STL+features+center_x/y, resolved global layer_height on staged copies, spiral_vase guard, strict manifest & gui validation."""
    s = _make_fake_settings(tmp_path, elefant_foot_comp="0.15")
    captured = _install_fake_orca_run(monkeypatch)

    # 1. STL + sidecar features + center_x/center_y works cleanly without crashing and emits layer_config_ranges.xml
    stl = _write_box_stl(tmp_path / "placed_dome.stl", dx=30.0, dy=30.0, dz=6.16)
    (tmp_path / "placed_dome.intent.json").write_text(json.dumps(_foosball_like_intent()), encoding="utf-8")
    res_stl_placed = slicer.slice_model(
        s,
        model_path=str(stl),
        filament="Generic PETG @BBL X1C",
        center_x=110.0,
        center_y=120.0,
        advisory_mode="off",
    )
    assert res_stl_placed.copies == 1
    staged_placed = tmp_path / "staged_placed.3mf"
    staged_placed.write_bytes(captured[-1])
    with zipfile.ZipFile(staged_placed) as zf:
        assert threemf.LAYER_CONFIG_RANGES_PATH in zf.namelist()
        root_placed = ET.fromstring(zf.read("3D/3dmodel.model"))
        ns_p = "{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}"
        it_p = root_placed.find(f"./{ns_p}build/{ns_p}item")
        assert it_p is not None
        mat_p = [float(v) for v in it_p.attrib["transform"].split()]
        # 30x30 box centered at (110, 120) => translation (95, 105, 0) while local mesh stays [0..30]
        assert mat_p[9] == pytest.approx(95.0)
        assert mat_p[10] == pytest.approx(105.0)

    # 2. Pre-existing layer_config_ranges.xml (missing layer_height) + copies=2 uses resolved process layer_height (0.16, not 0.2)
    pre_no_lh = """<?xml version="1.0" encoding="UTF-8"?>
<objects>
  <object id="1">
    <range min_z="1" max_z="3">
      <option opt_key="sparse_infill_density">100%</option>
    </range>
  </object>
</objects>
"""
    src_pre = _write_box_3mf(tmp_path / "pre_nolh.3mf", layer_config_ranges=pre_no_lh)
    slicer.slice_model(
        s,
        model_path=str(src_pre),
        filament="Generic PETG @BBL X1C",
        overrides={"layer_height": 0.16},
        copies=2,
        advisory_mode="off",
    )
    staged_pre = tmp_path / "staged_pre.3mf"
    staged_pre.write_bytes(captured[-1])
    with zipfile.ZipFile(staged_pre) as zf:
        lcr_pre = ET.fromstring(zf.read(threemf.LAYER_CONFIG_RANGES_PATH))
    assert [o.attrib["id"] for o in lcr_pre.findall("./object")] == ["1", "2"]
    assert lcr_pre.find("./object[@id='2']/range/option[@opt_key='layer_height']").text == "0.16"

    # 3. advisor blocks spiral_vase when features declare solid_region / extra_perimeters / ironing under override_intent=False
    feat_only_intent = {
        "schema_version": "1.0",
        "part": {"name": "flanged_cup"},
        "features": [
            {
                "id": "base_flange",
                "selector": {"type": "bbox", "min_mm": [0, 0, 0], "max_mm": [40, 40, 1.2]},
                "constraints": [{"rule": "solid_region", "strength": "must"}],
            }
        ],
    }
    res_man = resolve_manufacturing_intent(feat_only_intent, src_pre, src_pre)
    plan = advisor.merge_intent_and_caller_settings(
        manifest_obj=res_man,
        caller_algorithms=["spiral_vase"],
        caller_overrides=None,
        override_intent=False,
    )
    assert plan.combined_overrides.get("spiral_mode") != "1"
    assert any(a.id == "intent_protected_keys" for a in plan.conflict_advisories)

    # 4. Strict manifest validation: string "false" for elephant_foot_relief_modeled warns instead of coercing to True;
    #    non-integer / non-positive copies raises ValueError
    bad_ef = resolve_manufacturing_intent(
        {"schema_version": "1.0", "tolerances": {"elephant_foot_relief_modeled": "false"}},
        src_pre,
        src_pre,
    )
    assert bad_ef.elephant_foot_relief_modeled is None
    assert any("must be a boolean" in n for n in bad_ef.notes)

    with pytest.raises(ValueError, match="positive integer"):
        resolve_manufacturing_intent(
            {"schema_version": "1.0", "extensions": {"x-vibe-printing": {"copies": 1.5}}},
            src_pre,
            src_pre,
        )

    # 5. gui.open_in_slicer validates copies upfront even on file_path shortcut
    with pytest.raises(ValueError, match="positive integer"):
        gui.open_in_slicer(s, file_path=str(src_pre), copies=0, dry_run=True)


def _real_orca_is_executable() -> bool:
    from vibe_printing.config import load_settings as _load_real_settings

    real_s = _load_real_settings()
    if real_s.orca_exe is None:
        return False
    try:
        subprocess.run([str(real_s.orca_exe), "--help"], capture_output=True, timeout=10)
        return True
    except OSError:
        return False


@pytest.mark.skipif(not _real_orca_is_executable(), reason="OrcaSlicer CLI not executable in current environment")
def test_orca_cli_layer_config_ranges_and_copies(tmp_path: Path) -> None:
    """Real headless OrcaSlicer test verifying layer_config_ranges.xml fine_layers + copies=2 produce valid G-code."""
    from dataclasses import replace
    from vibe_printing import presets
    from vibe_printing.config import load_settings as _load_real_settings

    real_s = replace(_load_real_settings(), output_dir=tmp_path / "out")
    fils = presets.list_presets(real_s, "filament", source="system", filter_text="Generic PLA")
    fil = next((f for f in fils if "BBL X1C" in f), fils[0])

    src = _write_box_3mf(tmp_path / "foosball_real.3mf", dx=24.0, dy=24.0, dz=6.0, intent=_foosball_like_intent())
    res = slicer.slice_model(
        real_s,
        model_path=str(src),
        filament=fil,
        copies=2,
        advisory_mode="off",
    )
    assert res.copies == 2
    assert res.layers > 30  # 0..4.8mm at 0.2mm (~24) + 4.8..6.0mm at 0.1mm (~12) => ~36 layers!
    with zipfile.ZipFile(res.sliced_file) as zf:
        gcode = zf.read("Metadata/plate_1.gcode").decode("utf-8", "ignore")
        assert "; LAYER_HEIGHT: 0.1" in gcode
        assert "; LAYER_HEIGHT: 0.2" in gcode
        assert "; Z_HEIGHT: 4.9" in gcode
        assert THREEMF_INTENT_PATH in zf.namelist()
        assert threemf.LAYER_CONFIG_RANGES_PATH in zf.namelist()

