"""Unit and integration tests for geometry sensors, hybrid advisory engine, and geometry_auto."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import math
import os
import struct
import zipfile
from pathlib import Path
from typing import Any

import pytest

from vibe_printing import advisor, algorithms, cli, geometry, server, slicer
from vibe_printing.config import load_settings
from vibe_printing.manifest import THREEMF_INTENT_PATH


def _write_binary_stl(path: Path, tris: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]]) -> Path:
    out = bytearray(b"synthetic test stl".ljust(80, b"\0"))
    out += struct.pack("<I", len(tris))
    for v1, v2, v3 in tris:
        ux, uy, uz = v2[0] - v1[0], v2[1] - v1[1], v2[2] - v1[2]
        vx, vy, vz = v3[0] - v1[0], v3[1] - v1[1], v3[2] - v1[2]
        nx = uy * vz - uz * vy
        ny = uz * vx - ux * vz
        nz = ux * vy - uy * vx
        mag = math.sqrt(nx * nx + ny * ny + nz * nz) or 1.0
        out += struct.pack("<12fH", nx / mag, ny / mag, nz / mag, *v1, *v2, *v3, 0)
    path.write_bytes(bytes(out))
    return path


def _cylinder_tris(
    radius: float,
    height: float,
    *,
    segs: int = 64,
    z0: float = 0.0,
    cx: float = 0.0,
    cy: float = 0.0,
) -> list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]]:
    tris = []
    z1 = z0 + height
    pts = [(cx + radius * math.cos(2 * math.pi * i / segs), cy + radius * math.sin(2 * math.pi * i / segs)) for i in range(segs)]
    for i in range(segs):
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % segs]
        # Bottom face (outward normal -Z -> CW from above)
        tris.append(((cx, cy, z0), (x1, y1, z0), (x0, y0, z0)))
        # Top face (outward normal +Z -> CCW from above)
        tris.append(((cx, cy, z1), (x0, y0, z1), (x1, y1, z1)))
        # Side quad
        tris.append(((x0, y0, z0), (x1, y1, z0), (x1, y1, z1)))
        tris.append(((x0, y0, z0), (x1, y1, z1), (x0, y0, z1)))
    return tris


def _ring_tris(
    r_out: float,
    r_in: float,
    height: float,
    *,
    segs: int = 64,
) -> list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]]:
    tris = []
    out_pts = [(r_out * math.cos(2 * math.pi * i / segs), r_out * math.sin(2 * math.pi * i / segs)) for i in range(segs)]
    in_pts = [(r_in * math.cos(2 * math.pi * i / segs), r_in * math.sin(2 * math.pi * i / segs)) for i in range(segs)]
    for i in range(segs):
        j = (i + 1) % segs
        ox0, oy0 = out_pts[i]
        ox1, oy1 = out_pts[j]
        ix0, iy0 = in_pts[i]
        ix1, iy1 = in_pts[j]
        # Bottom annulus (-Z)
        tris.append(((ix0, iy0, 0.0), (ox1, oy1, 0.0), (ox0, oy0, 0.0)))
        tris.append(((ix0, iy0, 0.0), (ix1, iy1, 0.0), (ox1, oy1, 0.0)))
        # Top annulus (+Z)
        tris.append(((ix0, iy0, height), (ox0, oy0, height), (ox1, oy1, height)))
        tris.append(((ix0, iy0, height), (ox1, oy1, height), (ix1, iy1, height)))
        # Outer wall
        tris.append(((ox0, oy0, 0.0), (ox1, oy1, 0.0), (ox1, oy1, height)))
        tris.append(((ox0, oy0, 0.0), (ox1, oy1, height), (ox0, oy0, height)))
        # Inner wall
        tris.append(((ix0, iy0, 0.0), (ix1, iy1, height), (ix1, iy1, 0.0)))
        tris.append(((ix0, iy0, 0.0), (ix0, iy0, height), (ix1, iy1, height)))
    return tris


def _box_tris(
    dx: float,
    dy: float,
    dz: float,
    *,
    x0: float = 0.0,
    y0: float = 0.0,
    z0: float = 0.0,
) -> list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]]:
    x1, y1, z1 = x0 + dx, y0 + dy, z0 + dz
    p000, p100, p110, p010 = (x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0)
    p001, p101, p111, p011 = (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)
    return [
        # Bottom (-Z)
        (p000, p110, p100), (p000, p010, p110),
        # Top (+Z)
        (p001, p101, p111), (p001, p111, p011),
        # Sides
        (p000, p100, p101), (p000, p101, p001),
        (p100, p110, p111), (p100, p111, p101),
        (p110, p010, p011), (p110, p011, p111),
        (p010, p000, p001), (p010, p001, p011),
    ]


def _make_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    ws = tmp_path / "ws"
    for sub in ("machine", "process", "filament"):
        (ws / "presets" / sub).mkdir(parents=True)
    sys_dir = tmp_path / "orca_profiles" / "BBL"
    for sub in ("machine", "process", "filament"):
        (sys_dir / sub).mkdir(parents=True)

    (sys_dir / "machine" / "Bambu Lab P1S 0.4 nozzle.json").write_text(
        json.dumps({
            "name": "Bambu Lab P1S 0.4 nozzle",
            "type": "machine",
            "instantiation": "true",
            "nozzle_diameter": ["0.4"],
            "printable_area": ["0x0", "256x0", "256x256", "0x256"],
            "bed_exclude_area": ["0x0", "18x0", "18x28", "0x28"],
        }),
        encoding="utf-8",
    )
    (sys_dir / "process" / "0.20mm Standard @BBL X1C.json").write_text(
        json.dumps({
            "name": "0.20mm Standard @BBL X1C",
            "type": "process",
            "instantiation": "true",
            "layer_height": "0.2",
            "initial_layer_print_height": "0.2",
            "initial_layer_speed": "50",
            "initial_layer_infill_speed": "105",
            "bottom_surface_pattern": "monotonic",
            "brim_type": "auto_brim",
            "brim_width": "5",
            "enable_support": "0",
            "compatible_printers": ["Bambu Lab P1S 0.4 nozzle"],
        }),
        encoding="utf-8",
    )
    (sys_dir / "process" / "0.20mm Tuned PETG.json").write_text(
        json.dumps({
            "name": "0.20mm Tuned PETG",
            "type": "process",
            "instantiation": "true",
            "initial_layer_print_height": "0.24",
            "initial_layer_speed": ["25", "25"],
            "initial_layer_infill_speed": ["40", "40"],
            "bottom_surface_pattern": "archimedeanchords",
            "brim_type": "no_brim",
            "compatible_printers": ["Bambu Lab P1S 0.4 nozzle"],
        }),
        encoding="utf-8",
    )
    (sys_dir / "filament" / "Stock PETG.json").write_text(
        json.dumps({
            "name": "Stock PETG",
            "type": "filament",
            "instantiation": "true",
            "filament_type": ["PETG"],
            "nozzle_temperature": ["250"],
            "nozzle_temperature_initial_layer": ["250"],
            "nozzle_temperature_range_low": ["230"],
            "nozzle_temperature_range_high": ["255"],
            "textured_plate_temp": ["70"],
            "textured_plate_temp_initial_layer": ["70"],
            "slow_down_layer_time": ["12"],
            "compatible_printers": ["Bambu Lab P1S 0.4 nozzle"],
        }),
        encoding="utf-8",
    )
    (sys_dir / "filament" / "Tuned PETG.json").write_text(
        json.dumps({
            "name": "Tuned PETG",
            "type": "filament",
            "instantiation": "true",
            "filament_type": ["PETG"],
            "nozzle_temperature": ["250", "250"],
            "nozzle_temperature_initial_layer": ["255", "255"],
            "nozzle_temperature_range_low": ["230"],
            "nozzle_temperature_range_high": ["255"],
            "textured_plate_temp": ["80"],
            "textured_plate_temp_initial_layer": ["80"],
            "slow_down_layer_time": ["22"],
            "compatible_printers": ["Bambu Lab P1S 0.4 nozzle"],
        }),
        encoding="utf-8",
    )
    (sys_dir / "filament" / "Stock PLA.json").write_text(
        json.dumps({
            "name": "Stock PLA",
            "type": "filament",
            "instantiation": "true",
            "filament_type": ["PLA"],
            "nozzle_temperature": ["220"],
            "nozzle_temperature_initial_layer": ["220"],
            "textured_plate_temp": ["55"],
            "textured_plate_temp_initial_layer": ["55"],
            "compatible_printers": ["Bambu Lab P1S 0.4 nozzle"],
        }),
        encoding="utf-8",
    )

    monkeypatch.setenv("ORCA_PROFILES_DIR", str(tmp_path / "orca_profiles"))
    monkeypatch.setenv("VIBE_PRINTING_PRESETS_DIR", str(ws / "presets"))
    monkeypatch.setenv("VIBE_PRINTING_DEFAULT_MACHINE", "Bambu Lab P1S 0.4 nozzle")
    monkeypatch.setenv("VIBE_PRINTING_DEFAULT_PROCESS", "0.20mm Standard @BBL X1C")
    return load_settings(ws)


def test_circular_220mm_petg_triggers_archimedean_l1_and_no_brim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    s = _make_settings(tmp_path, monkeypatch)
    stl = _write_binary_stl(tmp_path / "flange_220.stl", _cylinder_tris(110.0, 20.0, segs=72))

    rep = advisor.analyze_model(s, model_path=str(stl), filament="Stock PETG")
    by_id = {a["id"]: a for a in rep.advisories}

    assert rep.blocking_issues == []
    assert "circular_base" in rep.geometry["archetypes"]
    assert "near_bed_limit" in rep.geometry["archetypes"]
    assert by_id["circular_bottom_surface_pattern"]["recommended_overrides"] == {
        "bottom_surface_pattern": "archimedeanchords"
    }
    assert by_id["footprint_near_bed_limit_no_brim"]["recommended_overrides"] == {"brim_type": "no_brim"}
    assert by_id["large_flat_petg_first_layer"]["recommended_overrides"] == {
        "initial_layer_print_height": 0.24,
        "initial_layer_speed": 30,
        "initial_layer_infill_speed": 50,
        "nozzle_temperature_initial_layer": 255,  # clamped to range_high=255
        "textured_plate_temp_initial_layer": 75,
    }
    assert rep.suggested_overrides["bottom_surface_pattern"] == "archimedeanchords"
    assert rep.suggested_overrides["brim_type"] == "no_brim"

    # Already-tuned presets emit zero redundant advisories!
    rep_tuned = advisor.analyze_model(
        s,
        model_path=str(stl),
        filament="Tuned PETG",
        process="0.20mm Tuned PETG",
    )
    assert rep_tuned.advisories == []
    assert rep_tuned.suggested_overrides == {}


def test_square_petg_plate_and_thin_ring_pattern_selection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    s = _make_settings(tmp_path, monkeypatch)
    sq = _write_binary_stl(tmp_path / "patch_150.stl", _box_tris(150.0, 150.0, 1.0))

    rep_sq = advisor.analyze_model(s, model_path=str(sq), filament="Stock PETG")
    ids_sq = {a["id"] for a in rep_sq.advisories}
    assert "large_flat_petg_first_layer" in ids_sq
    assert "circular_bottom_surface_pattern" not in ids_sq
    assert "footprint_near_bed_limit_no_brim" not in ids_sq

    ring = _write_binary_stl(tmp_path / "thin_ring.stl", _ring_tris(100.0, 96.0, 10.0, segs=72))
    rep_ring = advisor.analyze_model(s, model_path=str(ring), filament="Stock PLA")
    by_id_ring = {a["id"]: a for a in rep_ring.advisories}
    assert rep_ring.geometry["bodies"][0]["is_thin_annular_ring"] is True
    assert by_id_ring["circular_bottom_surface_pattern"]["recommended_overrides"] == {
        "bottom_surface_pattern": "concentric"
    }


def test_upside_down_and_multibody_assembly_are_critical_non_auto(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    s = _make_settings(tmp_path, monkeypatch)

    # Upside-down mushroom/flange: tiny 20mm pedestal at Z=0..15 + huge 160mm flange at Z=15..25
    upside_down_tris = _cylinder_tris(10.0, 15.0, segs=48, z0=0.0) + _cylinder_tris(80.0, 10.0, segs=64, z0=15.0)
    ud_stl = _write_binary_stl(tmp_path / "upside_down.stl", upside_down_tris)
    rep_ud = advisor.analyze_model(s, model_path=str(ud_stl), filament="Stock PETG")
    by_id = {a["id"]: a for a in rep_ud.advisories}
    assert "upside_down_orientation" in by_id
    assert by_id["upside_down_orientation"]["severity"] == "critical"
    assert by_id["upside_down_orientation"]["auto_applicable"] is False
    assert len(rep_ud.blocking_issues) == 1
    # Must not falsely trigger large_flat_petg_first_layer on an upside-down body
    assert "large_flat_petg_first_layer" not in by_id

    # Multi-body 3MF with overlapping concentric bodies + floating body
    model_xml = """<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">
  <resources>
    <object id="1" name="outer_body" type="model">
      <mesh>
        <vertices>
          <vertex x="0" y="0" z="0"/><vertex x="40" y="0" z="0"/><vertex x="40" y="40" z="0"/><vertex x="0" y="40" z="0"/>
          <vertex x="0" y="0" z="10"/><vertex x="40" y="0" z="10"/><vertex x="40" y="40" z="10"/><vertex x="0" y="40" z="10"/>
        </vertices>
        <triangles>
          <triangle v1="0" v2="2" v3="1"/><triangle v1="0" v2="3" v3="2"/>
          <triangle v1="4" v2="5" v3="6"/><triangle v1="4" v2="6" v3="7"/>
          <triangle v1="0" v2="1" v3="5"/><triangle v1="0" v2="5" v3="4"/>
          <triangle v1="1" v2="2" v3="6"/><triangle v1="1" v2="6" v3="5"/>
          <triangle v1="2" v2="3" v3="7"/><triangle v1="2" v2="7" v3="6"/>
          <triangle v1="3" v2="0" v3="4"/><triangle v1="3" v2="4" v3="7"/>
        </triangles>
      </mesh>
    </object>
    <object id="2" name="nested_cap" type="model">
      <mesh>
        <vertices>
          <vertex x="10" y="10" z="5"/><vertex x="30" y="10" z="5"/><vertex x="30" y="30" z="5"/><vertex x="10" y="30" z="5"/>
          <vertex x="10" y="10" z="12"/><vertex x="30" y="10" z="12"/><vertex x="30" y="30" z="12"/><vertex x="10" y="30" z="12"/>
        </vertices>
        <triangles>
          <triangle v1="0" v2="2" v3="1"/><triangle v1="0" v2="3" v3="2"/>
          <triangle v1="4" v2="5" v3="6"/><triangle v1="4" v2="6" v3="7"/>
          <triangle v1="0" v2="1" v3="5"/><triangle v1="0" v2="5" v3="4"/>
          <triangle v1="1" v2="2" v3="6"/><triangle v1="1" v2="6" v3="5"/>
          <triangle v1="2" v2="3" v3="7"/><triangle v1="2" v2="7" v3="6"/>
          <triangle v1="3" v2="0" v3="4"/><triangle v1="3" v2="4" v3="7"/>
        </triangles>
      </mesh>
    </object>
  </resources>
  <build>
    <item objectid="1"/>
    <item objectid="2"/>
  </build>
</model>"""
    asm = tmp_path / "asm.3mf"
    with zipfile.ZipFile(asm, "w") as zf:
        zf.writestr("3D/3dmodel.model", model_xml)

    rep_asm = advisor.analyze_model(s, model_path=str(asm), filament="Stock PLA")
    by_id_asm = {a["id"]: a for a in rep_asm.advisories}
    assert "multibody_assembly_detected" in by_id_asm
    assert by_id_asm["multibody_assembly_detected"]["severity"] == "critical"
    assert by_id_asm["multibody_assembly_detected"]["auto_applicable"] is False
    assert len(rep_asm.geometry["overlapping_body_pairs"]) == 1
    assert len(rep_asm.geometry["floating_bodies"]) == 1


def test_tall_thin_petg_and_lock_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    s = _make_settings(tmp_path, monkeypatch)

    # Tall thin 12x12x80mm PETG post
    post = _write_binary_stl(tmp_path / "tall_post.stl", _box_tris(12.0, 12.0, 80.0))
    rep_post = advisor.analyze_model(
        s,
        model_path=str(post),
        filament="Stock PETG",
        overrides={"brim_type": "no_brim"},
    )
    by_id_post = {a["id"]: a for a in rep_post.advisories}
    assert "tall_thin_stability" in by_id_post
    # brim_type was explicitly locked by caller -> should report conflict, not clobber, while still tuning slow_down_layer_time
    assert any("brim_type" in c for c in by_id_post["tall_thin_stability"]["conflicts_with"])
    assert "brim_type" not in by_id_post["tall_thin_stability"]["recommended_overrides"]
    assert by_id_post["tall_thin_stability"]["recommended_overrides"] == {"slow_down_layer_time": 20}

    # Explicit override on circular bottom pattern is respected as a conflict
    disk = _write_binary_stl(tmp_path / "disk.stl", _cylinder_tris(110.0, 10.0, segs=72))
    rep_locked = advisor.analyze_model(
        s,
        model_path=str(disk),
        filament="Stock PETG",
        overrides={"bottom_surface_pattern": "monotonic"},
    )
    by_id_l = {a["id"]: a for a in rep_locked.advisories}
    assert "bottom_surface_pattern" not in rep_locked.suggested_overrides
    assert by_id_l["circular_bottom_surface_pattern"]["auto_applicable"] is False
    assert any("explicit_override" in c for c in by_id_l["circular_bottom_surface_pattern"]["conflicts_with"])


def test_layer1_gcode_short_stroke_diagnostics() -> None:
    lines = ["M83", "; CHANGE_LAYER", "; Z_HEIGHT: 0.2", "; FEATURE: Bottom surface", "G0 X10 Y10"]
    y = 10.0
    for i in range(60):
        x_target = 12.0 if i % 2 == 0 else 10.0
        lines.append(f"G1 X{x_target:.2f} Y{y:.2f} E0.1")
        y += 0.42
        lines.append(f"G1 X{x_target:.2f} Y{y:.2f} E0.02")
    lines.append("; CHANGE_LAYER")
    gcode = "\n".join(lines) + "\n"

    stats = geometry.analyze_layer1_gcode(gcode)
    assert stats["bottom_surface_moves"] == 120
    assert stats["stroke_count"] == 60
    assert stats["short_stroke_fraction"] > 0.9
    assert stats["rapid_reversal_count"] >= 50

    adv = advisor.evaluate_layer1_gcode_advisory(
        stats,
        bottom_surface_pattern="monotonic",
        material_family="PETG",
    )
    assert adv is not None
    assert adv.id == "layer1_short_stroke_plowing_risk"
    assert adv.severity == "warning"

    # Switching to archimedeanchords suppresses the rectilinear warning
    assert advisor.evaluate_layer1_gcode_advisory(
        stats,
        bottom_surface_pattern="archimedeanchords",
        material_family="PETG",
    ) is None

    # Regression: a smooth discretized spiral (many 1.5mm G1 chords at 5 deg turns)
    # must merge into ONE continuous stroke with 0 short strokes and 0 reversals.
    spiral_lines = ["M83", "; CHANGE_LAYER", "; Z_HEIGHT: 0.2", "; FEATURE: Bottom surface"]
    r = 30.0
    spiral_lines.append(f"G0 X{r:.3f} Y0.000")
    for step in range(1, 73):
        ang = math.radians(step * 5.0)
        rr = r + step * 0.05
        spiral_lines.append(f"G1 X{rr * math.cos(ang):.3f} Y{rr * math.sin(ang):.3f} E0.05")
    spiral_lines.append("; CHANGE_LAYER")
    spiral_stats = geometry.analyze_layer1_gcode("\n".join(spiral_lines) + "\n")
    assert spiral_stats["bottom_surface_moves"] == 72
    assert spiral_stats["stroke_count"] == 1
    assert spiral_stats["short_stroke_count"] == 0
    assert spiral_stats["rapid_reversal_count"] == 0

    with pytest.raises(ValueError, match="min_severity"):
        advisor.collect_auto_overrides([], min_severity="warn")


def test_slice_model_suggest_vs_geometry_auto_and_mcp_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    s = _make_settings(tmp_path, monkeypatch)
    fake_orca = tmp_path / "orca-slicer.exe"
    fake_orca.write_text("", encoding="utf-8")
    monkeypatch.setenv("ORCA_SLICER_EXE", str(fake_orca))
    s = load_settings(s.workspace_root)

    stl = _write_binary_stl(tmp_path / "flange.stl", _cylinder_tris(110.0, 15.0, segs=72))
    captured_process_cfgs: list[dict[str, Any]] = []

    def fake_run(cmd: list[str], **kwargs: Any):
        load_idx = cmd.index("--load-settings")
        _, proc_path = cmd[load_idx + 1].split(";", 1)
        fil_idx = cmd.index("--load-filaments")
        fil_path = cmd[fil_idx + 1]
        out_dir = Path(cmd[cmd.index("--outputdir") + 1])
        out_name = cmd[cmd.index("--export-3mf") + 1]

        proc_cfg = json.loads(Path(proc_path).read_text(encoding="utf-8"))
        fil_cfg = json.loads(Path(fil_path).read_text(encoding="utf-8"))
        captured_process_cfgs.append(proc_cfg)

        def _val(d: dict[str, Any], k: str, default: str = "") -> str:
            v = d.get(k, default)
            return str(v[0] if isinstance(v, list) and v else v)

        gcode = "\n".join([
            "M83",
            "; total layer number: 75",
            "; total estimated time: 1h 20m",
            "; filament_type = PETG",
            f"; nozzle_temperature = {_val(fil_cfg, 'nozzle_temperature', '250')}",
            f"; nozzle_temperature_initial_layer = {_val(fil_cfg, 'nozzle_temperature_initial_layer', '250')}",
            f"; textured_plate_temp = {_val(fil_cfg, 'textured_plate_temp', '70')}",
            f"; textured_plate_temp_initial_layer = {_val(fil_cfg, 'textured_plate_temp_initial_layer', '70')}",
            f"; bottom_surface_pattern = {_val(proc_cfg, 'bottom_surface_pattern', 'monotonic')}",
            f"; brim_type = {_val(proc_cfg, 'brim_type', 'auto_brim')}",
            f"; initial_layer_print_height = {_val(proc_cfg, 'initial_layer_print_height', '0.2')}",
            f"; initial_layer_speed = {_val(proc_cfg, 'initial_layer_speed', '50')}",
            f"; initial_layer_infill_speed = {_val(proc_cfg, 'initial_layer_infill_speed', '105')}",
            "; CHANGE_LAYER",
            "; Z_HEIGHT: 0.24",
            "; FEATURE: Bottom surface",
            "G1 X20 Y20 E0.5",
            "G1 X220 Y20 E4.0",
        ]) + "\n"
        with zipfile.ZipFile(out_dir / out_name, "w") as zf:
            zf.writestr("Metadata/plate_1.gcode", gcode)
            zf.writestr("Metadata/project_settings.config", json.dumps({"filament_settings_id": ["Stock PETG"]}))
            zf.writestr(
                "Metadata/slice_info.config",
                '<config><plate><filament id="1" type="PETG" color="#0000FF" used_g="42.5"/></plate></config>',
            )

        class _Proc:
            returncode = 0
            stdout = ""
            stderr = ""

        return _Proc()

    monkeypatch.setattr(slicer.subprocess, "run", fake_run)

    # 1. Default advisory_mode='suggest': does NOT mutate preset, DOES return advisories
    res_suggest = slicer.slice_model(s, model_path=str(stl), filament="Stock PETG")
    assert captured_process_cfgs[-1]["bottom_surface_pattern"] == "monotonic"
    assert res_suggest.applied_advisories == []
    assert any(a["id"] == "circular_bottom_surface_pattern" and a["applied"] is False for a in res_suggest.advisories)
    assert res_suggest.layer1_diagnostics["bottom_surface_moves"] == 2

    # 2. Opt-in via algorithms=['geometry_auto'] (respecting an explicit override!)
    res_auto = slicer.slice_model(
        s,
        model_path=str(stl),
        filament="Stock PETG",
        algorithms=["geometry_auto"],
        overrides={"initial_layer_speed": 25},
    )
    assert captured_process_cfgs[-1]["bottom_surface_pattern"] == "archimedeanchords"
    assert captured_process_cfgs[-1]["brim_type"] == "no_brim"
    assert captured_process_cfgs[-1]["initial_layer_print_height"] == "0.24"
    assert captured_process_cfgs[-1]["initial_layer_speed"] == "25"  # explicit override won!
    assert "circular_bottom_surface_pattern" in res_auto.applied_advisories
    assert "footprint_near_bed_limit_no_brim" in res_auto.applied_advisories
    assert "large_flat_petg_first_layer" in res_auto.applied_advisories
    assert all(a["applied"] is True for a in res_auto.advisories if a["id"] in res_auto.applied_advisories)

    # 3. advisory_mode='off': skips preflight completely
    res_off = slicer.slice_model(s, model_path=str(stl), filament="Stock PETG", advisory_mode="off")
    assert res_off.advisories == []
    assert res_off.applied_advisories == []

    # 4. MCP tool registration & algorithm catalog check
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    assert "analyze_model" in tools
    assert tools["app_analyze_model"].meta["ui"]["visibility"] == ["app"]
    algos = {a["name"]: a for a in algorithms.list_algorithms()}
    assert algos["geometry_auto"]["kind"] == "adaptive"

    # 5. CLI analyze smoke test
    assert cli.main(["analyze", str(stl), "--filament", "Stock PETG"]) == 0


def test_optional_workspace_models_if_configured() -> None:
    raw_dir = os.environ.get("VIBE_PRINTING_TEST_WORKSPACE_MODELS_DIR", "").strip()
    if not raw_dir:
        pytest.skip("VIBE_PRINTING_TEST_WORKSPACE_MODELS_DIR not set")
    models_dir = Path(raw_dir)
    flange = models_dir / os.environ.get("VIBE_PRINTING_TEST_FLANGE_STL", "flange.stl")
    asm = models_dir / os.environ.get("VIBE_PRINTING_TEST_ASSEMBLY_3MF", "assembly.3mf")
    if not flange.is_file() or not asm.is_file():
        pytest.skip("Configured workspace sample models not present")

    s = load_settings(models_dir.parent)
    rep_flange = advisor.analyze_model(
        s,
        model_path=str(flange),
        filament="Overture PETG Basic @Bambu Lab P1S 0.4 nozzle",
        process="0.20mm Standard @BBL X1C",
    )
    ids_flange = {a["id"] for a in rep_flange.advisories}
    assert rep_flange.blocking_issues == []
    assert "circular_bottom_surface_pattern" in ids_flange
    assert "large_flat_petg_first_layer" in ids_flange
    assert "footprint_near_bed_limit_no_brim" in ids_flange
    assert "slotted_first_layer_flow_comp" in ids_flange
    assert rep_flange.suggested_overrides["bottom_surface_pattern"] == "archimedeanchords"

    rep_asm = advisor.analyze_model(
        s,
        model_path=str(asm),
        filament="Overture PETG Basic @Bambu Lab P1S 0.4 nozzle",
        process="0.20mm Standard @BBL X1C",
    )
    ids_asm = {a["id"] for a in rep_asm.advisories}
    assert "upside_down_orientation" in ids_asm
    assert "multibody_assembly_detected" in ids_asm
    assert len(rep_asm.blocking_issues) == 2

    # Spiral vase on hollow/slotted real pot triggers spiral_vase_incompatible_geometry warning
    rep_spiral = advisor.analyze_model(
        s,
        model_path=str(flange),
        filament="Overture PETG Basic @Bambu Lab P1S 0.4 nozzle",
        process="0.20mm Standard @BBL X1C",
        algorithms=["spiral_vase"],
    )
    assert any(a["id"] == "spiral_vase_incompatible_geometry" and a["severity"] == "warning" for a in rep_spiral.advisories)


def _hollow_cup_tris(
    r_out: float,
    r_in: float,
    height: float,
    floor_h: float,
    *,
    segs: int = 48,
) -> list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]]:
    """Solid flat-bottom cup (1 loop at Z=0, 2 concentric loops for Z > floor_h)."""
    tris = []
    out_pts = [(r_out * math.cos(2 * math.pi * i / segs), r_out * math.sin(2 * math.pi * i / segs)) for i in range(segs)]
    in_pts = [(r_in * math.cos(2 * math.pi * i / segs), r_in * math.sin(2 * math.pi * i / segs)) for i in range(segs)]
    for i in range(segs):
        j = (i + 1) % segs
        ox0, oy0 = out_pts[i]
        ox1, oy1 = out_pts[j]
        ix0, iy0 = in_pts[i]
        ix1, iy1 = in_pts[j]
        # Solid bottom disk at Z=0
        tris.append(((0.0, 0.0, 0.0), (ox1, oy1, 0.0), (ox0, oy0, 0.0)))
        # Inner floor disk at Z=floor_h
        tris.append(((0.0, 0.0, floor_h), (ix0, iy0, floor_h), (ix1, iy1, floor_h)))
        # Top rim annulus at Z=height
        tris.append(((ix0, iy0, height), (ox0, oy0, height), (ox1, oy1, height)))
        tris.append(((ix0, iy0, height), (ox1, oy1, height), (ix1, iy1, height)))
        # Outer wall 0 -> height
        tris.append(((ox0, oy0, 0.0), (ox1, oy1, 0.0), (ox1, oy1, height)))
        tris.append(((ox0, oy0, 0.0), (ox1, oy1, height), (ox0, oy0, height)))
        # Inner cavity wall floor_h -> height
        tris.append(((ix0, iy0, floor_h), (ix1, iy1, height), (ix1, iy1, floor_h)))
        tris.append(((ix0, iy0, floor_h), (ix0, iy0, height), (ix1, iy1, height)))
    return tris


def test_spiral_vase_ironing_cautions_and_intent_conflict_warnings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    s = _make_settings(tmp_path, monkeypatch)
    # Add TPU filament preset to test TPU ironing warning severity
    tpu_fil = tmp_path / "orca_profiles" / "BBL" / "filament" / "Stock TPU.json"
    tpu_fil.write_text(
        json.dumps({
            "name": "Stock TPU",
            "type": "filament",
            "instantiation": "true",
            "filament_type": ["TPU"],
            "compatible_printers": ["Bambu Lab P1S 0.4 nozzle"],
        }),
        encoding="utf-8",
    )

    # 1. Hollow ring (2 loops at Z=0) -> incompatible with spiral_vase
    ring_stl = _write_binary_stl(tmp_path / "ring.stl", _ring_tris(40.0, 34.0, 20.0, segs=48))
    rep_ring = advisor.analyze_model(s, model_path=str(ring_stl), filament="Stock PLA", algorithms=["spiral_vase"])
    assert any(a["id"] == "spiral_vase_incompatible_geometry" and a["severity"] == "warning" for a in rep_ring.advisories)

    # 2. Solid-bottom hollow cup (1 loop at Z=0, 2 concentric loops at mid-Z!) -> MUST be caught too!
    cup_stl = _write_binary_stl(tmp_path / "cup.stl", _hollow_cup_tris(35.0, 30.0, 50.0, floor_h=3.0, segs=48))
    rep_cup = advisor.analyze_model(s, model_path=str(cup_stl), filament="Stock PLA", algorithms=["spiral_vase"])
    assert rep_cup.geometry["bodies"][0]["bottom_loop_count"] == 1
    assert rep_cup.geometry["bodies"][0]["max_section_loop_count"] == 2
    assert any(a["id"] == "spiral_vase_incompatible_geometry" and a["severity"] == "warning" for a in rep_cup.advisories)

    # 3. Multi-body 3MF -> incompatible with spiral_vase
    m3mf = tmp_path / "two_cyls.3mf"
    model_xml = """<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">
  <resources>
    <object id="1" name="a" type="model"><mesh>
      <vertices><vertex x="0" y="0" z="0"/><vertex x="20" y="0" z="0"/><vertex x="0" y="20" z="0"/><vertex x="0" y="0" z="20"/></vertices>
      <triangles><triangle v1="0" v2="2" v3="1"/><triangle v1="0" v2="1" v3="3"/><triangle v1="1" v2="2" v3="3"/><triangle v1="2" v2="0" v3="3"/></triangles>
    </mesh></object>
    <object id="2" name="b" type="model"><mesh>
      <vertices><vertex x="40" y="0" z="0"/><vertex x="60" y="0" z="0"/><vertex x="40" y="20" z="0"/><vertex x="40" y="0" z="20"/></vertices>
      <triangles><triangle v1="0" v2="2" v3="1"/><triangle v1="0" v2="1" v3="3"/><triangle v1="1" v2="2" v3="3"/><triangle v1="2" v2="0" v3="3"/></triangles>
    </mesh></object>
  </resources>
  <build><item objectid="1"/><item objectid="2"/></build>
</model>"""
    with zipfile.ZipFile(m3mf, "w") as zf:
        zf.writestr("3D/3dmodel.model", model_xml)
    rep_multi = advisor.analyze_model(s, model_path=str(m3mf), filament="Stock PLA", algorithms=["spiral_vase"])
    assert any(a["id"] == "spiral_vase_incompatible_geometry" for a in rep_multi.advisories)

    # 4. Solid single cylinder -> compatible with spiral_vase (no spiral warning)
    cyl_stl = _write_binary_stl(tmp_path / "vase.stl", _cylinder_tris(30.0, 60.0, segs=48))
    rep_cyl = advisor.analyze_model(s, model_path=str(cyl_stl), filament="Stock PLA", algorithms=["spiral_vase"])
    assert rep_cyl.geometry["bodies"][0]["max_section_loop_count"] == 1
    assert not any(a["id"] == "spiral_vase_incompatible_geometry" for a in rep_cyl.advisories)

    # 5. Incompatible algorithm combination (spiral_vase + bricklayers) surfaces structured warning advisory
    rep_bad_combo = advisor.analyze_model(
        s,
        model_path=str(cyl_stl),
        filament="Stock PLA",
        algorithms=["spiral_vase", "bricklayers"],
    )
    assert any(a["id"] == "algorithm_composition_conflict" and a["severity"] == "warning" for a in rep_bad_combo.advisories)

    # 6. Top ironing caution: suggestion on PETG, warning on TPU, none on PLA
    rep_petg_iron = advisor.analyze_model(s, model_path=str(cyl_stl), filament="Stock PETG", algorithms=["top_ironing"])
    assert any(a["id"] == "ironing_material_caution" and a["severity"] == "suggestion" for a in rep_petg_iron.advisories)
    rep_tpu_iron = advisor.analyze_model(s, model_path=str(cyl_stl), filament="Stock TPU", algorithms=["top_ironing"])
    assert any(a["id"] == "ironing_material_caution" and a["severity"] == "warning" for a in rep_tpu_iron.advisories)
    rep_pla_iron = advisor.analyze_model(s, model_path=str(cyl_stl), filament="Stock PLA", algorithms=["top_ironing"])
    assert not any(a["id"] == "ironing_material_caution" for a in rep_pla_iron.advisories)

    # 7. Manifest's OWN native_algorithms + overrides must NOT self-clobber or emit bogus conflict warnings!
    self_intent = {
        "schema_version": "1.0",
        "part": {"name": "self_consistent"},
        "tolerances": {"baked_in": True, "xy_compensation_policy": "preserve_zero"},
        "structural": {"min_wall_loops": 6, "min_infill_pct": 30},
        "slicing_hints": {"seam_policy": "avoid_mating_surfaces"},
        "extensions": {
            "x-vibe-printing": {
                "algorithms": [{"name": "arachne_structural"}],
                "overrides": {"seam_slope_min_length": "20"},
            }
        },
    }
    self_stl = _write_binary_stl(tmp_path / "self_ok.stl", _box_tris(30.0, 30.0, 10.0))
    (tmp_path / "self_ok.intent.json").write_text(json.dumps(self_intent), encoding="utf-8")
    rep_self = advisor.analyze_model(s, model_path=str(self_stl), filament="Stock PETG")
    assert not any(a["id"] == "intent_override_conflict" for a in rep_self.advisories)
    assert not any("replaced ManufacturingIntent" in n for n in rep_self.notes)

    # 8. Default override_intent=False respects model designer metadata atomically:
    #    - Conflicting bundles (lightweight_lightning, scarf_seam, spiral_vase) are skipped atomically (no leaked keys!)
    #    - Non-conflicting bundles (fuzzy_skin) and non-conflicting overrides still apply cleanly!
    #    - Emits intent_protected_keys warning advisory.
    intent = {
        "schema_version": "1.0",
        "part": {"name": "rc_mount"},
        "tolerances": {"baked_in": True, "xy_compensation_policy": "preserve_zero"},
        "structural": {"min_wall_loops": 4, "min_infill_pct": 30},
        "slicing_hints": {"scarf_seam": "forbid"},
    }
    box_stl = _write_binary_stl(tmp_path / "rc_mount.stl", _box_tris(30.0, 30.0, 10.0))
    (tmp_path / "rc_mount.intent.json").write_text(json.dumps(intent), encoding="utf-8")

    rep_protected = advisor.analyze_model(
        s,
        model_path=str(box_stl),
        filament="Stock PETG",
        algorithms=["spiral_vase", "scarf_seam", "fuzzy_skin"],
        overrides={"wall_loops": 2},
    )
    assert rep_protected.context["override_intent"] is False
    assert any(a["id"] == "intent_protected_keys" and a["severity"] == "warning" for a in rep_protected.advisories)
    # Atomic skip: spiral_vase was blocked, so spiral_vase_incompatible_settings must NOT fire from half-applied spiral_mode=1!
    assert not any(a["id"] == "spiral_vase_incompatible_settings" for a in rep_protected.advisories)
    assert not any(a["id"] == "intent_override_conflict" for a in rep_protected.advisories)

    # Explicit override_intent=True allows user-requested overrides and logs intent_override_conflict
    rep_conflict = advisor.analyze_model(
        s,
        model_path=str(box_stl),
        filament="Stock PETG",
        algorithms=["lightweight_lightning", "scarf_seam"],
        override_intent=True,
    )
    assert rep_conflict.context["override_intent"] is True
    assert any(a["id"] == "intent_override_conflict" and a["severity"] == "warning" for a in rep_conflict.advisories)
    assert any("wall_loops" in n and "ManufacturingIntent" in n for n in rep_conflict.notes)
    assert any("seam_slope_type" in n and "ManufacturingIntent" in n for n in rep_conflict.notes)

    # Explicit override restoring manifest's wall_loops suppresses stale conflict when override_intent=True
    rep_restored = advisor.analyze_model(
        s,
        model_path=str(box_stl),
        filament="Stock PETG",
        algorithms=["lightweight_lightning"],
        overrides={"wall_loops": 4, "sparse_infill_density": "30%"},
        override_intent=True,
    )
    assert not any(a["id"] == "intent_override_conflict" for a in rep_restored.advisories)

    # 9. Verify slicer.slice_model enforces designer-first default AND supports explicit override_intent=True
    fake_orca = tmp_path / "orca-slicer.exe"
    fake_orca.write_text("", encoding="utf-8")
    s = dataclasses.replace(s, orca_exe=fake_orca)
    captured_procs: list[dict[str, Any]] = []

    def fake_run(cmd: list[str], **kwargs: Any):
        out_dir = Path(cmd[cmd.index("--outputdir") + 1])
        out_name = cmd[cmd.index("--export-3mf") + 1]
        proc_json = Path(cmd[cmd.index("--load-settings") + 1].split(";")[1])
        p_data = json.loads(proc_json.read_text(encoding="utf-8"))
        captured_procs.append(p_data)
        gcode = (
            "M83\n; total layer number: 5\n; total estimated time: 5m\n; filament_type = PETG\n"
            + "".join(f"; {k} = {v[0] if isinstance(v, list) else v}\n" for k, v in p_data.items() if isinstance(v, (str, list)))
            + "; CHANGE_LAYER\n; Z_HEIGHT: 0.2\n; FEATURE: Outer wall\nG1 X10 Y10 E0.5\n"
        )
        with zipfile.ZipFile(out_dir / out_name, "w") as zf:
            zf.writestr("Metadata/plate_1.gcode", gcode)
            zf.writestr("Metadata/project_settings.config", json.dumps({"filament_settings_id": ["Stock PETG"], "different_settings_to_system": ["", "", ""]}))
            zf.writestr("Metadata/slice_info.config", '<config><plate><filament id="1" type="PETG" used_g="2.0"/></plate></config>')

        class _P:
            returncode = 0
            stdout = ""
            stderr = ""
        return _P()

    monkeypatch.setattr(slicer.subprocess, "run", fake_run)

    # Manifest self-consistency in slice_model: wall_loops=6 wins over manifest's own arachne_structural (4) with zero conflict!
    res_self = slicer.slice_model(s, model_path=str(self_stl), filament="Stock PETG")
    assert captured_procs[-1]["wall_loops"] == "6"
    assert captured_procs[-1]["seam_slope_min_length"] == "20"
    assert not any(a["id"] in {"intent_override_conflict", "intent_protected_keys"} for a in res_self.advisories)

    # Default override_intent=False in slice_model preserves designer's wall_loops=4 & seam_slope_type='none',
    # atomically skips conflicting spiral_vase (no spiral_mode leak!), and still applies non-conflicting fuzzy_skin!
    res_prot = slicer.slice_model(
        s,
        model_path=str(box_stl),
        filament="Stock PETG",
        algorithms=["spiral_vase", "scarf_seam", "fuzzy_skin"],
        overrides={"wall_loops": 2, "brim_type": "no_brim"},
    )
    assert captured_procs[-1]["wall_loops"] == "4"
    assert captured_procs[-1]["seam_slope_type"] == "none"
    assert captured_procs[-1].get("spiral_mode") != "1"
    assert captured_procs[-1]["fuzzy_skin"] == "external"
    assert captured_procs[-1]["brim_type"] == "no_brim"
    assert any(a["id"] == "intent_protected_keys" and a["severity"] == "warning" for a in res_prot.advisories)

    # Explicit override_intent=True in slice_model lets user-requested lightweight_lightning replace designer wall_loops
    res_conf = slicer.slice_model(
        s,
        model_path=str(box_stl),
        filament="Stock PETG",
        algorithms=["lightweight_lightning"],
        override_intent=True,
    )
    assert captured_procs[-1]["wall_loops"] == "2"
    assert any(a["id"] == "intent_override_conflict" and a["severity"] == "warning" for a in res_conf.advisories)
    assert any("replaced ManufacturingIntent" in n for n in res_conf.notes)

    # CLI --override-intent smoke check
    assert cli.main(["analyze", str(box_stl), "--filament", "Stock PETG", "--algo", "lightweight_lightning", "--override-intent"]) == 0

    # 10. Preset/layout protection (process, plate_type, arrange=False) + PrintManifest (*.print.json) + compare_slices
    pm_stl = _write_binary_stl(tmp_path / "custom_part.stl", _box_tris(25.0, 25.0, 10.0))
    pm_json = tmp_path / "custom_part.print.json"
    pm_json.write_text(
        json.dumps({
            "schema_version": "1.0",
            "model": {"path": "custom_part.stl"},
            "target": {"plate_type": "High Temp Plate"},
            "material": {"filament": "Stock PETG"},
            "process": {"preset": "0.20mm Tuned PETG", "overrides": {"wall_loops": 5}},
            "layout": {"arrange": False},
            "algorithms": [{"name": "bricklayers", "kind": "post_processor"}],
        }),
        encoding="utf-8",
    )
    # Default override_intent=False preserves designer process, plate_type, arrange=False, and deduplicates bricklayers!
    res_pm = slicer.slice_model(
        s,
        model_path=str(pm_stl),
        filament="Stock PETG",
        process="0.20mm Standard @BBL X1C",
        plate_type="Textured PEI Plate",
        arrange=True,
        algorithms=["bricklayers", "spiral_vase"],
        overrides={"spiral_mode": "1"},
    )
    assert res_pm.process == "0.20mm Tuned PETG"
    assert res_pm.plate_type == "High Temp Plate"
    assert res_pm.arranged is False
    assert captured_procs[-1]["wall_loops"] == "5"
    assert captured_procs[-1].get("spiral_mode") != "1"
    # Duplicate bricklayers was deduplicated to run ONCE, never twice!
    assert len(res_pm.post_processors) == 1 and res_pm.post_processors[0]["name"] == "bricklayers"
    assert any(a["id"] == "intent_protected_keys" for a in res_pm.advisories)

    # compare_slices with default plate_type=None preserves manifest's High Temp Plate cleanly (no bogus protection warning)
    cmp_res = slicer.compare_slices(
        s,
        model_path=str(pm_stl),
        filament="Stock PETG",
        variants=[{"name": "designer_default"}],
    )
    assert cmp_res[0]["plate_type"] == "High Temp Plate"
    assert cmp_res[0]["process"] == "0.20mm Tuned PETG"
    assert not any(a["id"] == "intent_protected_keys" for a in cmp_res[0]["advisories"])

    # override_intent=True allows switching from manifest's bricklayers to spiral_vase (dropping incompatible manifest bricklayers!)
    res_pm_ov = slicer.slice_model(
        s,
        model_path=str(pm_stl),
        filament="Stock PETG",
        process="0.20mm Standard @BBL X1C",
        plate_type="Textured PEI Plate",
        arrange=True,
        algorithms=["spiral_vase"],
        override_intent=True,
    )
    assert res_pm_ov.process == "0.20mm Standard @BBL X1C"
    assert res_pm_ov.plate_type == "Textured PEI Plate"
    assert res_pm_ov.arranged is True
    assert captured_procs[-1]["spiral_mode"] == "1"
    assert res_pm_ov.post_processors == []  # incompatible manifest bricklayers dropped!
    assert any(a["id"] == "intent_override_conflict" for a in res_pm_ov.advisories)

    # 11. Bidirectional spiral_vase protection: manifest has spiral_vase -> blocks top_ironing, scarf_seam, overhang_printable, raw wall_loops
    sp_stl = _write_binary_stl(tmp_path / "spiral_part.stl", _cylinder_tris(25.0, 50.0, segs=48))
    (tmp_path / "spiral_part.print.json").write_text(
        json.dumps({
            "schema_version": "1.0",
            "model": {"path": "spiral_part.stl"},
            "material": {"filament": "Stock PLA"},
            "algorithms": [{"name": "spiral_vase"}, {"name": "geometry_auto", "params": {"min_severity": "warning"}}],
        }),
        encoding="utf-8",
    )
    plan_sp = advisor.merge_intent_and_caller_settings(
        manifest_obj=advisor.resolve_manifest(tmp_path / "spiral_part.print.json", model_override=sp_stl),
        caller_algorithms=["top_ironing", "scarf_seam", "overhang_printable", {"name": "geometry_auto", "params": {"min_severity": "suggestion"}}],
        caller_overrides={"ironing_type": "top", "fuzzy_skin": "external"},
        override_intent=False,
    )
    assert plan_sp.combined_overrides.get("ironing_type") is None
    assert plan_sp.combined_overrides.get("seam_slope_type") is None
    assert plan_sp.combined_overrides.get("extra_perimeters_on_overhangs") is None
    assert plan_sp.combined_overrides["fuzzy_skin"] == "external"  # compatible override still allowed!
    assert plan_sp.adaptive_specs == [{"name": "geometry_auto", "params": {"min_severity": "warning"}}]
    assert any(a.id == "intent_protected_keys" for a in plan_sp.conflict_advisories)

    # Reverse direction: manifest has scarf_seam only (no wall_loops/infill) -> caller spiral_vase is still blocked!
    sc_stl = _write_binary_stl(tmp_path / "scarf_only.stl", _cylinder_tris(25.0, 50.0, segs=48))
    (tmp_path / "scarf_only.print.json").write_text(
        json.dumps({
            "schema_version": "1.0",
            "model": {"path": "scarf_only.stl"},
            "material": {"filament": "Stock PLA"},
            "algorithms": [{"name": "scarf_seam"}],
        }),
        encoding="utf-8",
    )
    plan_rev = advisor.merge_intent_and_caller_settings(
        manifest_obj=advisor.resolve_manifest(tmp_path / "scarf_only.print.json", model_override=sc_stl),
        caller_algorithms=["spiral_vase"],
        caller_overrides={"spiral_mode": "1"},
        override_intent=False,
    )
    assert plan_rev.combined_overrides.get("spiral_mode") is None
    assert any(a.id == "intent_protected_keys" for a in plan_rev.conflict_advisories)

    # gui.open_in_slicer propagates override_intent cleanly
    from vibe_printing import gui as gui_mod
    res_gui = gui_mod.open_in_slicer(
        s,
        model_path=str(pm_stl),
        filament="Stock PETG",
        process="0.20mm Standard @BBL X1C",
        override_intent=False,
        dry_run=True,
    )
    assert any("Preserved PrintManifest" in n for n in res_gui.notes)





