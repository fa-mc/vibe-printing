"""Unit tests for vibe-printing presets, manifest contract, and G-code algorithms."""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from vibe_printing import gui, presets, preview, server, slicer
from vibe_printing.algorithms import apply_bricklayers, apply_nonplanar_infill, package_gcode_to_3mf, resolve_algorithm_overrides
from vibe_printing.config import Settings, load_settings
from vibe_printing.manifest import (
    THREEMF_INTENT_PATH,
    check_filament_against_manifest,
    discover_intent_for_model,
    resolve_manifest,
    resolve_manufacturing_intent,
)


def _make_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    ws = tmp_path / "ws"
    (ws / "presets" / "machine").mkdir(parents=True)
    (ws / "presets" / "process").mkdir(parents=True)
    (ws / "presets" / "filament").mkdir(parents=True)
    sys_dir = tmp_path / "orca_profiles" / "BBL"
    (sys_dir / "machine").mkdir(parents=True)
    (sys_dir / "process").mkdir(parents=True)
    (sys_dir / "filament").mkdir(parents=True)

    (sys_dir / "machine" / "Bambu Lab P1S 0.4 nozzle.json").write_text(
        json.dumps({"name": "Bambu Lab P1S 0.4 nozzle", "type": "machine", "instantiation": "true"}),
        encoding="utf-8",
    )
    (sys_dir / "process" / "0.20mm Standard @BBL X1C.json").write_text(
        json.dumps({
            "name": "0.20mm Standard @BBL X1C",
            "type": "process",
            "instantiation": "true",
            "wall_loops": "2",
            "compatible_printers": ["Bambu Lab P1S 0.4 nozzle"],
        }),
        encoding="utf-8",
    )
    (sys_dir / "process" / "abstract_proc.json").write_text(
        json.dumps({"name": "abstract_proc", "type": "process", "instantiation": "false"}),
        encoding="utf-8",
    )
    (sys_dir / "filament" / "Generic PETG.json").write_text(
        json.dumps({
            "name": "Generic PETG",
            "type": "filament",
            "instantiation": "true",
            "nozzle_temperature": ["255"],
            "compatible_printers": ["Bambu Lab P1S 0.4 nozzle"],
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("ORCA_PROFILES_DIR", str(tmp_path / "orca_profiles"))
    monkeypatch.setenv("VIBE_PRINTING_PRESETS_DIR", str(ws / "presets"))
    return load_settings(ws)


def test_preset_crud_diff_and_search(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    s = _make_settings(tmp_path, monkeypatch)

    with pytest.raises(ValueError, match="abstract"):
        presets.create_preset(s, "process", "Bad", "abstract_proc")

    created = presets.create_preset(
        s,
        "filament",
        "My PETG",
        inherits="Generic PETG",
        values={"nozzle_temperature": 245, "filament_flow_ratio": 0.96},
    )
    assert created["data"]["nozzle_temperature"] == ["245"]
    assert created["data"]["filament_flow_ratio"] == ["0.96"]

    presets.update_preset(s, "filament", "My PETG", updates={"nozzle_temperature": 248})
    diff = presets.diff_preset(s, "filament", "My PETG")
    assert diff["changed"]["nozzle_temperature"] == {"base": ["255"], "current": ["248"]}

    cloned = presets.clone_preset(s, "filament", "My PETG", "My PETG - Fast", updates={"filament_max_volumetric_speed": 18})
    assert cloned["data"]["nozzle_temperature"] == ["248"]
    assert cloned["data"]["filament_max_volumetric_speed"] == ["18"]

    hits = presets.search_settings("zaa_enabled")
    assert any(h["key"] == "zaa_enabled" for h in hits)


def test_manifest_prevents_double_compensation(tmp_path: Path) -> None:
    model = tmp_path / "part.stl"
    model.write_text("solid s\nendsolid s\n", encoding="utf-8")
    manifest = tmp_path / "part.print.json"
    manifest.write_text(
        json.dumps({
            "schema_version": "1.0",
            "model": {"path": "part.stl"},
            "cad_tolerances": {"profile": "petg", "avoid_slicer_xy_compensation": True},
            "material": {"filament": "Generic PETG"},
            "algorithms": [{"name": "scarf_seam"}, {"name": "bricklayers", "kind": "post_processor"}],
        }),
        encoding="utf-8",
    )
    resolved = resolve_manifest(manifest)
    assert resolved.overrides["xy_hole_compensation"] == 0
    assert resolved.overrides["xy_contour_compensation"] == 0
    assert len(resolved.native_algorithms) == 1
    assert len(resolved.post_processors) == 1


def test_bricklayers_and_nonplanar_gcode() -> None:
    sample_gcode = "\n".join([
        "M83",
        "; total layer number: 4",
        "; CHANGE_LAYER",
        "; Z_HEIGHT: 0.2",
        "; LAYER_HEIGHT: 0.2",
        "; FEATURE: Inner wall",
        "G1 X10.0 Y10.0 F6000",
        "G1 X20.0 Y10.0 E0.50000",
        "; CHANGE_LAYER",
        "; Z_HEIGHT: 0.4",
        "; LAYER_HEIGHT: 0.2",
        "; FEATURE: Inner wall",
        "G1 X10.0 Y10.0 F6000",
        "G1 X20.0 Y10.0 E0.50000",
        "G1 X11.0 Y11.0 F6000",
        "G1 X19.0 Y11.0 E0.40000",
        "; FEATURE: Internal solid infill",
        "G1 X12.0 Y12.0 F6000",
        "G1 X18.0 Y12.0 E0.30000",
        "; CHANGE_LAYER",
        "; Z_HEIGHT: 0.6",
        "; LAYER_HEIGHT: 0.2",
        "; FEATURE: Inner wall",
        "G1 X10.0 Y10.0 F6000",
        "G1 X20.0 Y10.0 E0.50000",
        "G1 X11.0 Y11.0 F6000",
        "G1 X19.0 Y11.0 E0.40000",
        "; FEATURE: Internal solid infill",
        "G1 X12.0 Y12.0 F6000",
        "G1 X20.0 Y12.0 E0.40000",
        "; CHANGE_LAYER",
        "; Z_HEIGHT: 0.8",
        "; LAYER_HEIGHT: 0.2",
        "; FEATURE: Outer wall",
        "G1 X10.0 Y10.0 F6000",
        "G1 X20.0 Y10.0 E0.50000",
    ]) + "\n"

    bricked, b_stats = apply_bricklayers(sample_gcode, offset_ratio=0.5, extrusion_multiplier=1.05)
    assert b_stats.modified_layers == 2
    assert "Z0.3000" in bricked
    assert "Z0.5000" in bricked

    waved, w_stats = apply_nonplanar_infill(bricked, amplitude_mm=0.1, wavelength_mm=4.0, start_layer=2)
    assert w_stats.modified_layers == 2
    assert w_stats.modulated_moves > 2


def test_package_gcode_to_3mf_and_verify_overrides(tmp_path: Path) -> None:
    out = tmp_path / "custom.gcode.3mf"
    gcode = "M83\nG1 X10 Y10 E0.5\nG1 Z0.4\nG1 X20 Y20 E0.5\n"
    package_gcode_to_3mf(gcode, out, filament_type="PETG", nozzle_temp=245, bed_temp=70)
    with zipfile.ZipFile(out) as z:
        gc_bytes = z.read("Metadata/plate_1.gcode")
        assert z.read("Metadata/plate_1.gcode.md5").decode() == hashlib.md5(gc_bytes).hexdigest().upper()
    summary = slicer.read_sliced_summary(str(out))
    assert summary["filament_type"] == "PETG"
    assert summary["nozzle_temp"] == "245"

    overrides, posts = resolve_algorithm_overrides(["scarf_seam", "bricklayers"])
    assert overrides["seam_slope_type"] == "external"
    assert overrides["enable_arc_fitting"] == "0"
    assert posts[0]["name"] == "bricklayers"
    u2, m2 = slicer.verify_overrides(
        "; enable_arc_fitting = disabled\n; seam_slope_type = external\n",
        {"enable_arc_fitting": "0", "seam_slope_type": "external"},
        None,
    )
    assert u2 == [] and m2 == []


def test_vibe_cading_manufacturing_intent_3mf_and_exclusions(tmp_path: Path) -> None:
    intent = {
        "schema_version": "1.0",
        "coordinate_frame": "cad_z_up_mm",
        "part": {"name": "esc_mount", "title": "ESC Mount"},
        "tolerances": {
            "baked_in": True,
            "process": "fdm",
            "profile_name": "petg",
            "xy_compensation_policy": "preserve_zero",
            "elephant_foot_relief_modeled": True,
        },
        "material": {
            "recommended": [{"family": "PETG", "strength": "prefer", "reason": "Heat"}],
            "excluded": [{"family": "PLA", "strength": "forbid", "reason": "Softens at 55C"}],
            "printer_gates": {"nozzle_hardness": "brass", "drying_recommended": True},
        },
        "orientation": {"adhesion_hint": "mouse_ears"},
        "structural": {"min_wall_loops": 4, "min_infill_pct": 30, "preferred_infill_patterns": ["gyroid"]},
        "slicing_hints": {
            "layer_height_mm": {"target": 0.2},
            "wall_generator": "arachne",
            "wall_order": "inner_outer",
            "seam_policy": "avoid_mating_surfaces",
            "supports": {"policy": "none"},
        },
        "post_processing": [{"kind": "drill_sacrificial_bridge", "description": "3.2 mm drill", "z_mm": 3.2}],
    }

    threemf = tmp_path / "esc_mount.3mf"
    with zipfile.ZipFile(threemf, "w") as zf:
        zf.writestr("3D/3dmodel.model", "<model/>")
        zf.writestr(THREEMF_INTENT_PATH, json.dumps(intent))

    raw, src, origin = discover_intent_for_model(threemf)
    assert origin == "embedded_3mf" and src == threemf and raw is not None
    resolved = resolve_manufacturing_intent(raw, src, threemf)
    assert resolved.overrides["xy_hole_compensation"] == 0
    assert resolved.overrides["xy_contour_compensation"] == 0
    assert resolved.overrides["elefant_foot_compensation"] == 0
    assert resolved.overrides["wall_loops"] == 4
    assert resolved.overrides["sparse_infill_density"] == "30%"
    assert resolved.overrides["sparse_infill_pattern"] == "gyroid"
    assert resolved.overrides["brim_type"] == "brim_ears"
    assert resolved.overrides["seam_position"] == "back"
    assert resolved.overrides["enable_support"] == 0
    assert any(a["name"] == "scarf_seam" for a in resolved.native_algorithms)

    with pytest.raises(ValueError, match="forbid"):
        check_filament_against_manifest({"filament_type": ["PLA"]}, resolved)
    notes = check_filament_against_manifest({"filament_type": ["PETG"]}, resolved)
    assert notes == []


def test_mcp_server_registers_tools_and_legacy_env_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    tools = asyncio.run(server.mcp.list_tools())
    by_name = {t.name: t for t in tools}
    assert "slice_model" in by_name
    assert "open_slicer_ui" in by_name
    assert "open_in_slicer" in by_name

    # Entrypoint + inline UI metadata check
    assert by_name["slice_model"].meta["ui"]["resourceUri"] == server.APP_URI
    pane_meta = by_name["open_slicer_ui"].meta
    assert pane_meta["ui"]["resourceUri"] == server.APP_URI
    eps = pane_meta["com.google.antigravity/ui"]["entrypoints"]
    assert {e["type"] for e in eps} == {"aux_pane", "global"}
    assert any(e["type"] == "aux_pane" and e.get("hideFloatingComposer") is True for e in eps)

    # App-only endpoints must stay hidden from the model
    for app_tool in ("app_workspace_overview", "app_inspect_model", "app_get_gcode_layer", "app_run_slice", "app_inspect_preset", "app_search_settings"):
        assert by_name[app_tool].meta["ui"]["visibility"] == ["app"]

    # Resource check
    resources = asyncio.run(server.mcp.list_resources())
    ui_res = [r for r in resources if str(r.uri) == server.APP_URI]
    assert len(ui_res) == 1
    assert ui_res[0].mimeType == "text/html;profile=mcp-app"
    assert ui_res[0].meta == {"ui": {"prefersBorder": False}}
    html = server.slicer_ui_resource()
    assert "<canvas" in html and len(html) < 10 * 1024 * 1024

    # Default entrypoint call with empty {} succeeds
    monkeypatch.setenv("VIBE_PRINTING_WORKSPACE", str(tmp_path))
    ep_res = server.open_slicer_ui()
    assert ep_res.structuredContent["view"] == "slicer_ui"

    legacy_dir = tmp_path / "legacy_presets"
    legacy_dir.mkdir()
    monkeypatch.delenv("VIBE_PRINTING_PRESETS_DIR", raising=False)
    monkeypatch.setenv("VIBE_PRINT_PRESETS_DIR", str(legacy_dir))
    assert load_settings(tmp_path).presets_dir == legacy_dir.resolve()


def test_pr141_slicing_hints_and_profiles_observed(tmp_path: Path) -> None:
    intent = {
        "schema_version": "1.0",
        "part": {"name": "tpu_belt"},
        "tolerances": {"baked_in": True, "profile_name": "tpu_95a", "xy_compensation_policy": "preserve_zero"},
        "structural": {"preferred_infill_patterns": ["crosshatch", "gyroid"]},
        "slicing_hints": {
            "seam_policy": "avoid_mating_surfaces",
            "scarf_seam": "forbid",
            "max_volumetric_speed_mm3_s": 3.0,
            "avoid_crossing_walls": True,
            "print_sequence": "by_object",
        },
        "extensions": {
            "x-vibe-cading": {
                "profiles_observed": [{"name": "fdm_standard"}, {"name": "tpu_95a"}],
            }
        },
    }
    model = tmp_path / "belt.3mf"
    with zipfile.ZipFile(model, "w") as zf:
        zf.writestr("3D/3dmodel.model", "<model/>")
        zf.writestr(THREEMF_INTENT_PATH, json.dumps(intent))

    resolved = resolve_manufacturing_intent(intent, model, model)
    assert resolved.overrides["sparse_infill_pattern"] == "crosshatch"
    assert resolved.overrides["filament_max_volumetric_speed"] == 3.0
    assert resolved.overrides["reduce_crossing_wall"] == 1
    assert resolved.overrides["print_sequence"] == "by object"
    assert resolved.overrides["seam_slope_type"] == "none"
    assert resolved.native_algorithms == []
    assert any("fdm_standard, tpu_95a" in n for n in resolved.notes)


def test_preview_components_3mf_and_gcode_layers(tmp_path: Path) -> None:
    # Build a multi-body <components> 3MF matching PR #141/#144 + a .gcode.3mf layer test
    model_xml = """<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">
  <resources>
    <basematerials id="1">
      <base name="plate" displaycolor="#4169E1FF" />
      <base name="bumper" displaycolor="#FF8C00FF" />
    </basematerials>
    <object id="2" name="esc_plate" type="model" pid="1" pindex="0">
      <mesh>
        <vertices>
          <vertex x="0" y="0" z="0" /><vertex x="10" y="0" z="0" /><vertex x="0" y="10" z="0" /><vertex x="0" y="0" z="4" />
        </vertices>
        <triangles>
          <triangle v1="0" v2="2" v3="1" /><triangle v1="0" v2="1" v3="3" />
          <triangle v1="1" v2="2" v3="3" /><triangle v1="2" v2="0" v3="3" />
        </triangles>
      </mesh>
    </object>
    <object id="3" name="tpu_bumper" type="model" pid="1" pindex="1">
      <mesh>
        <vertices>
          <vertex x="0" y="0" z="4" /><vertex x="6" y="0" z="4" /><vertex x="0" y="6" z="4" /><vertex x="0" y="0" z="8" />
        </vertices>
        <triangles>
          <triangle v1="0" v2="2" v3="1" /><triangle v1="0" v2="1" v3="3" />
          <triangle v1="1" v2="2" v3="3" /><triangle v1="2" v2="0" v3="3" />
        </triangles>
      </mesh>
    </object>
    <object id="4" name="DualMount" type="model">
      <components>
        <component objectid="2" />
        <component objectid="3" />
      </components>
    </object>
  </resources>
  <build>
    <item objectid="4" transform="1 0 0 0 1 0 0 0 1 100 100 0" />
  </build>
</model>"""
    three_mf = tmp_path / "models" / "dual.3mf"
    three_mf.parent.mkdir(parents=True)
    with zipfile.ZipFile(three_mf, "w") as zf:
        zf.writestr("3D/3dmodel.model", model_xml)

    gcode_3mf = tmp_path / "out" / "dual.gcode.3mf"
    gcode_3mf.parent.mkdir(parents=True)
    sample_gcode = (
        "M83\n"
        "; total layer number: 2\n"
        "; total estimated time: 1m 10s\n"
        "; filament_type = PETG\n"
        "; nozzle_temperature = 245\n"
        "; curr_bed_type = Textured PEI Plate\n"
        "; CHANGE_LAYER\n; Z_HEIGHT: 0.2\n; FEATURE: Outer wall\n"
        "G1 X100 Y100 Z0.2 F3000\nG1 X110 Y100 E0.5\n"
        "; CHANGE_LAYER\n; Z_HEIGHT: 0.4\n; FEATURE: Inner wall\n"
        "G1 X102 Y102 Z0.3 F3000\nG1 X108 Y102 E0.4\n"
    )
    with zipfile.ZipFile(gcode_3mf, "w") as zf:
        zf.writestr("3D/3dmodel.model", model_xml)
        zf.writestr("Metadata/plate_1.gcode", sample_gcode)
        zf.writestr("Metadata/slice_info.config", '<config><plate><filament id="1" type="PETG" color="#4169E1" used_g="1.5"/></plate></config>')

    s = Settings(
        workspace_root=tmp_path,
        presets_dir=tmp_path / "presets",
        output_dir=tmp_path / "out",
        orca_datadir=tmp_path / "datadir",
        orca_exe=None,
        orca_profiles_dir=None,
        bambu_exe=None,
        bambu_system_dir=None,
        bambu_resources_dir=None,
    )
    prev = preview.inspect_preview(s, model_path="models/dual.3mf", sliced_file="out/dual.gcode.3mf")
    assert [m["name"] for m in prev["meshes"]] == ["esc_plate", "tpu_bumper"]
    assert [m["color"] for m in prev["meshes"]] == ["#4169e1", "#ff8c00"]
    assert prev["bbox_mm"]["x_min"] == 100.0
    assert prev["bbox_mm"]["z_max"] == 8.0
    assert prev["sliced"]["layer_count"] == 2
    assert prev["sliced"]["filament_grams"] == 1.5

    layer2 = preview.get_gcode_layer(s, "out/dual.gcode.3mf", 2)
    assert layer2["z_mm"] == 0.4
    assert "Inner wall" in layer2["features"]
    # Verify Bricklayers staggered Z=0.3 is preserved cleanly on layer 2
    assert layer2["features"]["Inner wall"][2] == 0.3


def test_gui_launch_commands_orca_and_bambu(tmp_path: Path) -> None:
    orca = tmp_path / "orca-slicer.exe"
    bambu = tmp_path / "bambu-studio.exe"
    job = tmp_path / "part.gcode.3mf"
    orca.write_text("", encoding="utf-8")
    bambu.write_text("", encoding="utf-8")
    job.write_text("", encoding="utf-8")

    s = Settings(
        workspace_root=tmp_path,
        presets_dir=tmp_path / "presets",
        output_dir=tmp_path / "out",
        orca_datadir=tmp_path / "datadir",
        orca_exe=orca,
        orca_profiles_dir=None,
        bambu_exe=bambu,
        bambu_system_dir=None,
        bambu_resources_dir=None,
    )
    res_orca = gui.open_in_slicer(s, file_path=str(job), engine="orca", isolated_datadir=True, dry_run=True)
    assert res_orca.launched is False and res_orca.engine == "orca"
    assert "--datadir" in res_orca.command and res_orca.command[-1] == str(job.resolve())

    res_bambu = gui.open_in_slicer(s, file_path=str(job), engine="bambu", dry_run=True)
    assert res_bambu.engine == "bambu"
    assert res_bambu.command == [str(bambu), str(job.resolve())]


def test_use_case_native_algorithm_bundles() -> None:
    from vibe_printing.algorithms import (
        NATIVE_ALGORITHMS,
        detect_algorithm_conflicts,
        list_algorithms,
        resolve_algorithm_specs,
    )

    expected = {
        "high_impact",
        "lightweight_lightning",
        "fuzzy_skin",
        "fuzzy_skin_grip",
        "spiral_vase",
        "top_ironing",
    }
    assert expected.issubset(NATIVE_ALGORITHMS.keys())
    listed = {item["name"]: item for item in list_algorithms()}
    assert expected.issubset(listed.keys())
    assert all(listed[n].get("category") for n in listed)
    assert listed["high_impact"]["category"] == "use_case"
    assert listed["fuzzy_skin"]["category"] == "surface"

    # EVERY native bundle key across ALL NATIVE_ALGORITHMS must exist in OrcaSlicer's verified settings catalog
    catalog = presets.load_settings_catalog()
    for name, bundle in NATIVE_ALGORITHMS.items():
        for key in bundle.overrides:
            assert key in catalog, f"Algorithm {name!r} uses unknown OrcaSlicer setting key {key!r}"

    # Verify thickness-based shells (never override top/bottom layer counts downward on 0.08mm presets)
    for name in ("high_impact", "lightweight_lightning"):
        assert "top_shell_layers" not in NATIVE_ALGORITHMS[name].overrides
        assert "bottom_shell_layers" not in NATIVE_ALGORITHMS[name].overrides
        assert "top_shell_thickness" in NATIVE_ALGORITHMS[name].overrides
        assert "bottom_shell_thickness" in NATIVE_ALGORITHMS[name].overrides

    # Verify composition & param override behavior
    ov, posts, adaptive = resolve_algorithm_specs([
        "high_impact",
        {"name": "fuzzy_skin", "params": {"fuzzy_skin_noise_type": "perlin"}},
        "geometry_auto",
    ])
    assert ov["wall_loops"] == "6"
    assert ov["sparse_infill_pattern"] == "gyroid"
    assert ov["sparse_infill_density"] == "45%"
    assert ov["top_shell_thickness"] == "1.2"
    assert ov["bottom_shell_thickness"] == "1.0"
    assert ov["fuzzy_skin"] == "external"
    assert ov["fuzzy_skin_thickness"] == "0.15"
    assert ov["fuzzy_skin_noise_type"] == "perlin"
    assert posts == []
    assert [a["name"] for a in adaptive] == ["geometry_auto"]

    vase_ov, _, _ = resolve_algorithm_specs(["spiral_vase"])
    assert vase_ov["spiral_mode"] == "1"
    assert vase_ov["top_shell_layers"] == "0"
    assert vase_ov["top_shell_thickness"] == "0"
    assert vase_ov["bottom_shell_thickness"] == "1.0"
    assert vase_ov["outer_wall_line_width"] == "150%"
    assert vase_ov["ensure_vertical_shell_thickness"] == "none"
    assert vase_ov["enable_support"] == "0"
    assert vase_ov["timelapse_type"] == "0"

    iron_ov, _, _ = resolve_algorithm_specs(["top_ironing"])
    assert iron_ov["ironing_type"] == "top"
    assert iron_ov["ironing_pattern"] == "rectilinear"

    # Algorithm conflict detection catches unsafe/order-dependent combinations
    assert detect_algorithm_conflicts(["spiral_vase", "bricklayers"])
    assert detect_algorithm_conflicts(["high_impact", "arachne_structural"])
    assert detect_algorithm_conflicts(["high_impact", "fuzzy_skin", "geometry_auto"]) == []

    # verify_overrides must NOT corrupt comma-containing scalar values (e.g. bed_exclude_area)
    u, m = slicer.verify_overrides(
        "; bed_exclude_area = 0x0,18x0,18x28,0x28\n; filament_type = PETG;PLA\n",
        {"bed_exclude_area": "0x0,18x0,18x28,0x28", "filament_type": "PETG"},
        0,
    )
    assert u == [] and m == []

    # Centralized filament-key routing covers Orca filament keys missing from sparse presets
    m_cfg: dict[str, object] = {}
    p_cfg: dict[str, object] = {}
    f_cfg: dict[str, object] = {}
    changed = slicer.apply_overrides(
        {"pressure_advance": 0.04, "additional_cooling_fan_speed": 100, "wall_loops": 4},
        m_cfg,
        p_cfg,
        f_cfg,
    )
    assert "pressure_advance" in changed["filament"] and "additional_cooling_fan_speed" in changed["filament"]
    assert "wall_loops" in changed["process"]


def test_presets_resolve_merges_include_templates(tmp_path: Path) -> None:
    """presets.resolve() must merge 'include' templates (e.g. P1S machine_start_gcode) before layer overrides."""
    sys_machine = tmp_path / "sys" / "BBL" / "machine"
    sys_machine.mkdir(parents=True)
    user_machine = tmp_path / "profiles" / "machine"
    user_machine.mkdir(parents=True)

    (sys_machine / "base_machine.json").write_text(
        json.dumps({
            "type": "machine",
            "name": "base_machine",
            "instantiation": "false",
            "machine_start_gcode": "M109 S205 ; fallback placeholder",
        }),
        encoding="utf-8",
    )
    (sys_machine / "p1s_start_tpl.json").write_text(
        json.dumps({
            "type": "machine",
            "name": "p1s_start_tpl",
            "instantiation": "false",
            "machine_start_gcode": ";===== machine: P1S-0.4 =====\nM109 S[nozzle_temperature_initial_layer]",
        }),
        encoding="utf-8",
    )
    (sys_machine / "Bambu Lab P1S 0.4 nozzle.json").write_text(
        json.dumps({
            "type": "machine",
            "name": "Bambu Lab P1S 0.4 nozzle",
            "inherits": "base_machine",
            "instantiation": "true",
            "include": ["p1s_start_tpl"],
        }),
        encoding="utf-8",
    )
    (user_machine / "P1S User.json").write_text(
        json.dumps({
            "type": "machine",
            "name": "P1S User",
            "inherits": "Bambu Lab P1S 0.4 nozzle",
            "from": "User",
        }),
        encoding="utf-8",
    )

    s = Settings(
        workspace_root=tmp_path,
        presets_dir=tmp_path / "profiles",
        output_dir=tmp_path / "out",
        orca_datadir=tmp_path / "orca_datadir",
        orca_exe=None,
        orca_profiles_dir=tmp_path / "sys",
        bambu_exe=None,
        bambu_system_dir=None,
        bambu_resources_dir=None,
        printer_ip=None,
        printer_serial=None,
        access_code=None,
    )
    resolved = presets.resolve(s, "machine", "P1S User")
    assert "machine: P1S-0.4" in resolved["machine_start_gcode"]
    assert "M109 S205" not in resolved["machine_start_gcode"]
    assert "include" not in resolved


