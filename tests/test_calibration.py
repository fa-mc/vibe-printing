"""Unit and integration tests for Phase 2 Vision Auto-Flow & Pressure Advance calibration."""

from __future__ import annotations

import hashlib
import io
import json
import math
import zipfile
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image, ImageDraw

from vibe_printing import calibration, calibration_cv, camera, cli, inventory, presets, server
from vibe_printing.config import Settings


def _make_settings(tmp_path: Path, *, with_printer: bool = False, camera_url: str = "") -> Settings:
    ws = tmp_path / "ws"
    (ws / "profiles" / "filament").mkdir(parents=True, exist_ok=True)
    (ws / "profiles" / "machine").mkdir(parents=True, exist_ok=True)
    (ws / "profiles" / "process").mkdir(parents=True, exist_ok=True)
    sys_dir = tmp_path / "sys_bbl"
    (sys_dir / "filament").mkdir(parents=True, exist_ok=True)
    (sys_dir / "machine").mkdir(parents=True, exist_ok=True)
    (sys_dir / "process").mkdir(parents=True, exist_ok=True)

    # Minimal concrete system presets for inheritance & cloning tests
    (sys_dir / "filament" / "Generic PLA @BBL X1C.json").write_text(
        json.dumps({
            "type": "filament",
            "name": "Generic PLA @BBL X1C",
            "from": "system",
            "instantiation": "true",
            "filament_type": ["PLA"],
            "filament_flow_ratio": ["0.98"],
            "nozzle_temperature": ["220"],
            "textured_plate_temp": ["55"],
            "enable_pressure_advance": ["0"],
            "pressure_advance": ["0.02"],
        }),
        encoding="utf-8",
    )
    (ws / "profiles" / "filament" / "My PLA - Tuned.json").write_text(
        json.dumps({
            "type": "filament",
            "name": "My PLA - Tuned",
            "inherits": "Generic PLA @BBL X1C",
            "from": "User",
            "instantiation": "true",
            "filament_flow_ratio": ["0.98"],
        }),
        encoding="utf-8",
    )
    (sys_dir / "machine" / "Bambu Lab P1S 0.4 nozzle.json").write_text(
        json.dumps({
            "type": "machine",
            "name": "Bambu Lab P1S 0.4 nozzle",
            "from": "system",
            "instantiation": "true",
            "nozzle_diameter": ["0.4"],
            "printable_area": ["0x0", "256x0", "256x256", "0x256"],
        }),
        encoding="utf-8",
    )
    (sys_dir / "process" / "0.20mm Standard @BBL X1C.json").write_text(
        json.dumps({
            "type": "process",
            "name": "0.20mm Standard @BBL X1C",
            "from": "system",
            "instantiation": "true",
            "layer_height": "0.2",
        }),
        encoding="utf-8",
    )

    return Settings(
        workspace_root=ws,
        presets_dir=ws / "profiles",
        output_dir=ws / ".runtime" / "out",
        orca_datadir=ws / ".runtime" / "orca_datadir",
        orca_exe=None,
        orca_profiles_dir=None,
        bambu_exe=None,
        bambu_system_dir=sys_dir,
        bambu_resources_dir=None,
        printer_ip="192.168.1.50" if with_printer else "",
        printer_serial="01P00A000000001" if with_printer else "",
        access_code="12345678" if with_printer else "",
        default_machine="Bambu Lab P1S 0.4 nozzle",
        default_process="0.20mm Standard @BBL X1C",
        camera_url=camera_url,
    )


def _signed_mesh_volume(verts: list[tuple[float, float, float]], tris: list[tuple[int, int, int]]) -> float:
    vol = 0.0
    for a, b, c in tris:
        x1, y1, z1 = verts[a]
        x2, y2, z2 = verts[b]
        x3, y3, z3 = verts[c]
        vol += (x1 * (y2 * z3 - y3 * z2) - y1 * (x2 * z3 - x3 * z2) + z1 * (x2 * y3 - x3 * y2)) / 6.0
    return vol


def _check_manifold(tris: list[tuple[int, int, int]]) -> None:
    edges: dict[tuple[int, int], int] = {}
    for a, b, c in tris:
        for u, v in ((a, b), (b, c), (c, a)):
            edges[(u, v)] = edges.get((u, v), 0) + 1
    for (u, v), cnt in edges.items():
        assert cnt == 1, f"Duplicate directed edge {(u, v)}"
        assert edges.get((v, u), 0) == 1, f"Non-manifold boundary edge {(u, v)}"


def _boxes_overlap(a: dict[str, float], b: dict[str, float], margin: float = 0.5) -> bool:
    return not (
        a["x_max"] + margin < b["x_min"]
        or b["x_max"] + margin < a["x_min"]
        or a["y_max"] + margin < b["y_min"]
        or b["y_max"] + margin < a["y_min"]
    )


# ---------------------------------------------------------------------------
# 1. Geometry, Layout & Manifold Mesh Invariants
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode,pass_type,nozzle", [
    ("both", "yolo", 0.4),
    ("flow", "fine", 0.4),
    ("pressure_advance", "yolo", 0.4),
    ("both", "yolo", 0.2),
    ("both", "yolo", 0.6),
    ("both", "yolo", 0.8),
])
def test_layout_geometry_disjoint_and_manifold(mode: str, pass_type: str, nozzle: float) -> None:
    layout, objects = calibration.build_calibration_layout(
        mode=mode,
        pass_type=pass_type,
        nozzle_diameter_mm=nozzle,
        baseline_flow_ratio=0.98,
    )
    pb = layout["plate_bounds_mm"]
    assert 5.0 <= pb["x_min"] < pb["x_max"] <= 251.0
    assert 5.0 <= pb["y_min"] < pb["y_max"] <= 251.0
    assert len(layout["fiducials"]) == 4

    # Check every generated 3MF mesh is closed 2-manifold with strictly positive outward volume
    for name, verts, tris in objects:
        _check_manifold(tris)
        assert _signed_mesh_volume(verts, tris) > 0.0, f"Inverted or degenerate mesh {name}"

    # Verify zero bounding-box overlap between all active chips, chevrons, and fiducials
    all_boxes = (
        [f["bbox_mm"] for f in layout["fiducials"]]
        + [c["bbox_mm"] for c in layout["flow_chips"]]
        + [p["bbox_mm"] for p in layout["pa_chevrons"]]
    )
    for i in range(len(all_boxes)):
        for j in range(i + 1, len(all_boxes)):
            assert not _boxes_overlap(all_boxes[i], all_boxes[j], margin=0.5)


def test_layout_validation_rejects_bad_inputs() -> None:
    with pytest.raises(ValueError, match="mode"):
        calibration.build_calibration_layout(mode="invalid")
    with pytest.raises(ValueError, match="safe range"):
        calibration.build_calibration_layout(mode="flow", flow_deltas=[-0.5, 0.0])
    with pytest.raises(ValueError, match="duplicates"):
        calibration.build_calibration_layout(mode="flow", flow_deltas=[0.0, 0.0])
    with pytest.raises(ValueError, match="safe range"):
        calibration.build_calibration_layout(mode="pressure_advance", k_values=[-0.01, 0.02])


# ---------------------------------------------------------------------------
# 2. Direct Generation, G-code Post-Processing & MD5 Integrity
# ---------------------------------------------------------------------------


def test_generate_calibration_job_direct_gcode_and_postprocess(tmp_path: Path) -> None:
    s = _make_settings(tmp_path)
    res = calibration.generate_calibration_job(
        s,
        filament="My PLA - Tuned",
        mode="both",
        pass_type="yolo",
        k_start=0.00,
        k_end=0.06,
        k_step=0.02,
        direct_gcode=True,
    )
    assert res.generation_mode == "direct_gcode"
    assert len(res.flow_chips) == 7
    assert len(res.pa_chevrons) == 4
    assert all(c["modified_extrusions"] > 0 for c in res.flow_chips)
    assert all(p["m900_injections"] > 0 for p in res.pa_chevrons)

    sliced = Path(res.sliced_file)
    assert sliced.is_file()
    assert Path(res.manifest_path).is_file()
    assert Path(res.model_3mf_path).is_file()

    with zipfile.ZipFile(sliced) as z:
        gcode_bytes = z.read("Metadata/plate_1.gcode")
        md5_stored = z.read("Metadata/plate_1.gcode.md5").decode("utf-8").strip()
        embedded = json.loads(z.read(calibration.THREEMF_CALIBRATION_PATH).decode("utf-8"))

    assert md5_stored == hashlib.md5(gcode_bytes).hexdigest().upper()
    assert embedded["calibration_id"] == res.calibration_id

    gcode_text = gcode_bytes.decode("utf-8")
    for k in (0.00, 0.02, 0.04, 0.06):
        assert f"M900 K{k:.4f} L1000 M10" in gcode_text

    # Verify manifest loader reads both 3MF and sibling JSON identically
    m_3mf = calibration.load_calibration_manifest(s, sliced_file=str(sliced))
    m_json = calibration.load_calibration_manifest(s, manifest_path=res.manifest_path)
    assert m_3mf["calibration_id"] == m_json["calibration_id"] == res.calibration_id


def test_apply_calibration_gcode_layer1_untouched_and_layer2_scaled() -> None:
    layout, _ = calibration.build_calibration_layout(
        mode="flow",
        flow_deltas=[-0.10, 0.10],
        baseline_flow_ratio=1.0,
    )
    c0 = layout["flow_chips"][0]["bbox_mm"]
    c1 = layout["flow_chips"][1]["bbox_mm"]
    cx0, cy0 = 0.5 * (c0["x_min"] + c0["x_max"]), 0.5 * (c0["y_min"] + c0["y_max"])
    cx1, cy1 = 0.5 * (c1["x_min"] + c1["x_max"]), 0.5 * (c1["y_min"] + c1["y_max"])

    pb = layout["plate_bounds_mm"]
    gcode = "\n".join([
        "M83",
        "; CHANGE_LAYER",
        f"G0 X{pb['x_min']:.2f} Y{pb['y_min']:.2f}",
        f"G1 X{pb['x_max']:.2f} Y{pb['y_max']:.2f} E0.01000",
        f"G0 X{cx0 - 2:.2f} Y{cy0:.2f}",
        f"G1 X{cx0 + 2:.2f} Y{cy0:.2f} E1.00000",
        f"G0 X{cx1 - 2:.2f} Y{cy1:.2f}",
        f"G1 X{cx1 + 2:.2f} Y{cy1:.2f} E1.00000",
        "; CHANGE_LAYER",
        f"G0 X{cx0 - 2:.2f} Y{cy0:.2f}",
        f"G1 X{cx0 + 2:.2f} Y{cy0:.2f} E1.00000",
        f"G0 X{cx1 - 2:.2f} Y{cy1:.2f}",
        f"G1 X{cx1 + 2:.2f} Y{cy1:.2f} E1.00000",
    ])

    patched, stats = calibration.apply_calibration_gcode(gcode, layout)
    assert stats["total_flow_extrusions_scaled"] == 2
    layers = patched.split("; CHANGE_LAYER")
    # Layer 1 must remain untouched at E1.00000
    assert layers[1].count("E1.00000") == 2
    # Layer 2 must be scaled to 0.90000 and 1.10000
    assert "E0.90000" in layers[2]
    assert "E1.10000" in layers[2]


def test_apply_calibration_gcode_rejects_absolute_extrusion() -> None:
    layout, _ = calibration.build_calibration_layout(mode="flow", flow_deltas=[-0.04, 0.04])
    with pytest.raises(ValueError, match="relative extrusion"):
        calibration.apply_calibration_gcode("M82\n; CHANGE_LAYER\nG1 X10 Y10 E1.0\n", layout)


# ---------------------------------------------------------------------------
# 3. Pluggable Camera Source (file, http, bambu_lan light restore, auto)
# ---------------------------------------------------------------------------


def test_camera_source_resolution_and_validation(tmp_path: Path) -> None:
    s_empty = _make_settings(tmp_path, with_printer=False)
    with pytest.raises(camera.CameraSourceError, match="No camera source"):
        camera.resolve_camera_source(s_empty, source="auto")
    assert camera.resolve_camera_source(s_empty, source="auto", image_path="photo.jpg") == "file"

    s_http = _make_settings(tmp_path, camera_url="http://192.168.1.99/capture")
    assert camera.resolve_camera_source(s_http, source="auto") == "http"

    s_lan = _make_settings(tmp_path, with_printer=True)
    assert camera.resolve_camera_source(s_lan, source="auto") == "bambu_lan"

    with pytest.raises(camera.CameraSourceError, match="http://"):
        camera.capture_surface_image(s_empty, tmp_path / "out", source="http", camera_url="file:///etc/passwd")


def test_camera_http_and_bambu_lan_light_restore(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    s = _make_settings(tmp_path, with_printer=True)
    buf = io.BytesIO()
    Image.new("RGB", (120, 90), (40, 60, 80)).save(buf, format="JPEG")
    jpg_bytes = buf.getvalue()

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n=-1):
            return jpg_bytes[:n] if n > 0 else jpg_bytes

    monkeypatch.setattr(camera, "_urlopen_validated", lambda req, timeout=10: _FakeResp())
    cap_http = camera.capture_surface_image(s, tmp_path / "http_out", source="http", camera_url="http://cam.local/snap.jpg")
    assert cap_http.source == "http"
    assert cap_http.width == 120 and cap_http.height == 90

    # Verify bambu_lan turns light on and restores off even when capture raises
    light_calls: list[bool] = []
    monkeypatch.setattr(camera.bambu_lan, "get_monitor_telemetry", lambda _s: {"chamber_light": "off"})
    monkeypatch.setattr(
        camera.bambu_lan,
        "set_chamber_light",
        lambda _s, on: (light_calls.append(on), {"confirmed": True})[1],
    )

    def _boom(*args, **kwargs):
        raise camera.bambu_cam.CameraError("busy", reason="auth_or_closed")

    monkeypatch.setattr(camera.bambu_cam, "capture_to_files", _boom)
    with pytest.raises(camera.CameraSourceError, match="busy"):
        camera.capture_surface_image(s, tmp_path / "lan_out", source="bambu_lan", ensure_light=True)
    assert light_calls == [True, False]


# ---------------------------------------------------------------------------
# 4. Synthetic Perspective Vision & CV Ranking Verification
# ---------------------------------------------------------------------------


def _render_synthetic_calibration_photo(
    manifest: dict[str, Any],
    *,
    best_flow_idx: int,
    best_pa_idx: int,
    add_glare: bool = False,
    perspective_tilt: bool = True,
) -> tuple[Image.Image, list[list[float]]]:
    """Synthesize a realistic calibration plate image with controllable flow & PA quality profiles."""
    pb = manifest["plate_bounds_mm"]
    ppm = 8.0
    pw = int(round((pb["x_max"] - pb["x_min"]) * ppm))
    ph = int(round((pb["y_max"] - pb["y_min"]) * ppm))
    plate = Image.new("RGB", (pw, ph), (28, 30, 34))  # Dark Textured PEI
    draw = ImageDraw.Draw(plate)

    # Draw 4 bright corner L-fiducials
    for fid in manifest["fiducials"]:
        b = fid["bbox_mm"]
        box = calibration_cv._bbox_to_rect_box(b, pb, ppm, pw, ph)
        draw.rectangle(box, fill=(215, 220, 226))

    # Draw Flow Ratio chips with realistic visual signatures
    rng = np.random.default_rng(42)
    arr = np.asarray(plate, dtype=np.float32)
    for chip in manifest["flow_chips"]:
        idx = chip["index"]
        box = calibration_cv._bbox_to_rect_box(chip["bbox_mm"], pb, ppm, pw, ph)
        x0, y0, x1, y1 = box
        ch, cw = y1 - y0, x1 - x0
        tile = np.full((ch, cw, 3), 185.0, dtype=np.float32)

        dist = idx - best_flow_idx
        if dist == 0:
            # Ideal smooth monotonic top surface
            tile += rng.normal(0.0, 1.2, size=(ch, cw, 1))
        elif dist < 0:
            # Under-extruded: dark periodic inter-line grooves across core
            severity = min(3, abs(dist))
            for row in range(6, ch - 6, 4):
                tile[row : row + 1, 6 : cw - 6, :] -= 42.0 * severity
        else:
            # Over-extruded: rough plowed surface + bright/dark raised perimeter lip
            severity = min(3, dist)
            tile += rng.normal(0.0, 10.0 * severity, size=(ch, cw, 1))
            # Strong perimeter lip buildup along outer wall transition
            tile[4:12, 4 : cw - 4, :] += 55.0
            tile[ch - 12 : ch - 4, 4 : cw - 4, :] += 55.0
            tile[4 : ch - 4, 4:12, :] -= 55.0
            tile[4 : ch - 4, cw - 12 : cw - 4, :] -= 55.0

        if add_glare and idx == best_flow_idx:
            tile[10 : ch - 10, 10 : cw - 10, :] = 255.0

        arr[y0:y1, x0:x1] = np.clip(tile, 0, 255)

    plate = Image.fromarray(arr.astype(np.uint8), mode="RGB")
    draw = ImageDraw.Draw(plate)

    # Draw PA chevrons using the exact 6-vertex 90-degree chevron geometry:
    # ideal crisp apex vs outer bulge (K too low) vs pinched apex void (K too high)
    inv_sqrt2 = 1.0 / math.sqrt(2.0)
    d_px = 12.0 * inv_sqrt2 * ppm
    s_px = 2.0 * inv_sqrt2 * ppm
    for chev in manifest["pa_chevrons"]:
        idx = chev["index"]
        apx, apy = calibration_cv._bed_to_rect_px(chev["apex_mm"]["x"], chev["apex_mm"]["y"], pb, ppm)
        poly = [
            (apx, apy),
            (apx - d_px, apy + d_px),
            (apx - d_px + s_px, apy + d_px + s_px),
            (apx, apy + 2.0 * s_px),
            (apx + d_px - s_px, apy + d_px + s_px),
            (apx + d_px, apy + d_px),
        ]
        draw.polygon(poly, fill=(205, 210, 218))
        if idx < best_pa_idx:
            # K too low: outer overshoot blob bulging above the ideal 90-deg apex
            r = int(7 + 3 * (best_pa_idx - idx))
            draw.ellipse([apx - r, apy - r - 3, apx + r, apy + 3], fill=(215, 220, 226))
        elif idx > best_pa_idx:
            # K too high: pinched gap/void right at the apex corner
            r = int(9 + 3 * (idx - best_pa_idx))
            draw.ellipse([apx - r, apy - 1, apx + r, apy + r + 8], fill=(28, 30, 34))

    # Place onto a larger dark bed frame with optional perspective tilt
    frame_w, frame_h = 1280, 960
    if perspective_tilt:
        dst_quad = [(240.0, 130.0), (1040.0, 155.0), (1110.0, 845.0), (170.0, 825.0)]
    else:
        dst_quad = [(180.0, 120.0), (1100.0, 120.0), (1100.0, 840.0), (180.0, 840.0)]

    src_quad = [(0.0, 0.0), (float(pw), 0.0), (float(pw), float(ph)), (0.0, float(ph))]
    # Inverse coeffs: frame pixel -> plate pixel
    inv_coeffs = calibration_cv._solve_perspective_coeffs(dst_quad, src_quad)
    warped = plate.transform((frame_w, frame_h), Image.Transform.PERSPECTIVE, inv_coeffs, resample=Image.Resampling.BICUBIC)
    bg = Image.new("RGB", (frame_w, frame_h), (24, 26, 30))
    mask = Image.new("L", (pw, ph), 255).transform((frame_w, frame_h), Image.Transform.PERSPECTIVE, inv_coeffs)
    bg.paste(warped, (0, 0), mask)

    corners_norm = [[x / frame_w, y / frame_h] for x, y in dst_quad]
    return bg, corners_norm


def test_analyze_calibration_capture_identifies_best_flow_and_pa(tmp_path: Path) -> None:
    s = _make_settings(tmp_path)
    job = calibration.generate_calibration_job(
        s,
        filament="My PLA - Tuned",
        mode="both",
        pass_type="yolo",
        k_start=0.00,
        k_end=0.06,
        k_step=0.02,
        direct_gcode=True,
    )
    manifest = calibration.load_calibration_manifest(s, sliced_file=job.sliced_file)

    # Index 2 is -2% (0.9604 flow); index 2 for PA is K=0.04
    photo, corners = _render_synthetic_calibration_photo(manifest, best_flow_idx=2, best_pa_idx=2, perspective_tilt=True)
    photo_path = tmp_path / "phone_plate.jpg"
    photo.save(photo_path, format="JPEG", quality=95)

    # 1. Explicit corner rectification
    res = calibration_cv.analyze_calibration_capture(
        s,
        sliced_file=job.sliced_file,
        image_path=str(photo_path),
        plate_corners_norm=corners,
    )
    assert res["cv_available"] is True
    assert res["rectification"]["method"] == "explicit_corners"
    assert Path(res["contact_sheet_path"]).is_file()
    assert Path(res["rectified_path"]).is_file()

    rec = res["cv_recommendation"]
    assert rec["recommended_flow_delta"] == pytest.approx(-0.02, abs=1e-4)
    assert rec["recommended_flow_ratio"] == pytest.approx(0.98 * 0.98, abs=1e-3)
    assert rec["recommended_pressure_advance"] == pytest.approx(0.04, abs=1e-4)
    assert rec["glare_warning"] is False

    # 2. Automatic fiducial quad detection (without passing plate_corners_norm)
    res_auto = calibration_cv.analyze_calibration_capture(
        s,
        sliced_file=job.sliced_file,
        image_path=str(photo_path),
    )
    assert res_auto["rectification"]["method"] == "auto_fiducial_quad"
    assert res_auto["cv_recommendation"]["recommended_flow_delta"] == pytest.approx(-0.02, abs=1e-4)
    assert res_auto["cv_recommendation"]["recommended_pressure_advance"] == pytest.approx(0.04, abs=1e-4)


def test_analyze_calibration_flags_glare(tmp_path: Path) -> None:
    s = _make_settings(tmp_path)
    job = calibration.generate_calibration_job(s, filament="My PLA - Tuned", mode="flow", direct_gcode=True)
    manifest = calibration.load_calibration_manifest(s, sliced_file=job.sliced_file)
    photo, corners = _render_synthetic_calibration_photo(manifest, best_flow_idx=3, best_pa_idx=0, add_glare=True, perspective_tilt=False)
    p = tmp_path / "glare.jpg"
    photo.save(p, format="JPEG", quality=95)

    res = calibration_cv.analyze_calibration_capture(s, sliced_file=job.sliced_file, image_path=str(p), plate_corners_norm=corners)
    assert res["cv_recommendation"]["glare_warning"] is True
    assert any("glare" in w.lower() for w in res["warnings"])


# ---------------------------------------------------------------------------
# 5. Closed-Loop Apply, Safety Gates, Per-Nozzle Merge & Ledger
# ---------------------------------------------------------------------------


def test_apply_calibration_gates_bounds_merge_and_ledger(tmp_path: Path) -> None:
    s = _make_settings(tmp_path)
    sp = inventory.add_spool(
        s,
        name="Test PLA White",
        material_type="PLA",
        filament_preset="My PLA - Tuned",
        spool_id="test-pla-01",
    )
    # Seed pre-existing nozzle calibration field to verify deep-merge preservation
    inventory.update_spool(
        s,
        sp["spool_id"],
        calibration={"by_nozzle": {"0.4": {"filament_shrink": 99.8}}},
    )

    # Gate 1: refuses mutation without user_confirmed=True
    with pytest.raises(PermissionError, match="user_confirmed=True"):
        calibration.apply_calibration_result(s, filament_preset="My PLA - Tuned", flow_ratio=0.96, user_confirmed=False)

    # Gate 2: safety bounds
    with pytest.raises(ValueError, match="safety bounds"):
        calibration.apply_calibration_result(s, filament_preset="My PLA - Tuned", flow_ratio=1.50, dry_run=True)
    with pytest.raises(ValueError, match="safety bounds"):
        calibration.apply_calibration_result(s, filament_preset="My PLA - Tuned", pressure_advance=0.40, dry_run=True)

    # Gate 3: refuses direct system preset mutation without new_preset_name
    with pytest.raises(ValueError, match="read-only system preset"):
        calibration.apply_calibration_result(s, filament_preset="Generic PLA @BBL X1C", flow_ratio=0.96, dry_run=True)

    # Dry run computes diff cleanly without mutating files
    preview = calibration.apply_calibration_result(
        s,
        filament_preset="My PLA - Tuned",
        flow_delta=-0.02,
        pressure_advance=0.035,
        dry_run=True,
    )
    assert preview["applied"] is False
    assert preview["diff"]["filament_flow_ratio"]["after"] == pytest.approx(0.9604, abs=1e-4)
    assert preview["diff"]["pressure_advance"]["after"] == pytest.approx(0.035, abs=1e-4)

    # Confirmed apply updates user preset, deep-merges spool calibration, and writes JSONL ledger
    applied = calibration.apply_calibration_result(
        s,
        filament_preset="My PLA - Tuned",
        flow_ratio=0.9604,
        pressure_advance=0.035,
        nozzle_diameter="0.4",
        spool_id="test-pla-01",
        sensor="phone_photo",
        confidence=0.88,
        user_confirmed=True,
    )
    assert applied["applied"] is True
    assert applied["spool_updated"] is True

    updated_preset = presets.resolve(s, "filament", "My PLA - Tuned", flatten_for_cli=False)
    assert updated_preset["filament_flow_ratio"] == ["0.9604"]
    assert updated_preset["pressure_advance"] == ["0.0350"]
    assert updated_preset["enable_pressure_advance"] == ["1"]

    sp_after = inventory.get_spool(s, "test-pla-01")
    noz = sp_after["calibration"]["by_nozzle"]["0.4"]
    assert noz["filament_shrink"] == 99.8  # Preserved via deep merge!
    assert noz["flow_ratio"] == 0.9604
    assert noz["pressure_advance"] == 0.035
    assert noz["sensor"] == "phone_photo"

    ledger_lines = Path(applied["ledger_path"]).read_text(encoding="utf-8").strip().splitlines()
    assert len(ledger_lines) == 1
    assert json.loads(ledger_lines[0])["flow_ratio_after"] == 0.9604

    # Cloning a system preset via new_preset_name works cleanly
    cloned = calibration.apply_calibration_result(
        s,
        filament_preset="Generic PLA @BBL X1C",
        new_preset_name="Generic PLA - P1S Calibrated",
        flow_ratio=0.97,
        pressure_advance=0.025,
        user_confirmed=True,
    )
    assert cloned["action"] == "clone_preset"
    assert "Generic PLA - P1S Calibrated" in presets.list_presets(s, "filament", source="user")


# ---------------------------------------------------------------------------
# 6. CLI & MCP Server Wiring Smoke Tests
# ---------------------------------------------------------------------------


def test_cli_and_server_calibration_wiring(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    s = _make_settings(tmp_path)
    monkeypatch.setattr(cli, "load_settings", lambda: s)
    monkeypatch.setattr(server, "_settings", lambda: s)

    assert cli.main(["calibrate", "cameras"]) == 0
    cams = json.loads(capsys.readouterr().out)
    assert any(c["source"] == "file" and c["available"] for c in cams)

    assert cli.main(["calibrate", "generate", "--filament", "My PLA - Tuned", "--mode", "flow", "--direct-gcode"]) == 0
    gen_out = json.loads(capsys.readouterr().out)
    assert Path(gen_out["sliced_file"]).is_file()

    assert cli.main(["calibrate", "apply", "--preset", "My PLA - Tuned", "--flow-ratio", "0.965", "--pa", "0.03", "--dry-run"]) == 0
    app_out = json.loads(capsys.readouterr().out)
    assert app_out["dry_run"] is True

    # MCP tool wrappers
    srv_cams = server.list_camera_sources()
    assert isinstance(srv_cams, list)
    srv_job = server.generate_calibration_job(filament="My PLA - Tuned", mode="pressure_advance", direct_gcode=True)
    assert srv_job["mode"] == "pressure_advance"
    srv_prev = server.apply_calibration_result(filament_preset="My PLA - Tuned", pressure_advance=0.028, dry_run=True)
    assert srv_prev["diff"]["pressure_advance"]["after"] == pytest.approx(0.028, abs=1e-4)


# ---------------------------------------------------------------------------
# 7. Adversarial Edge Cases (G-code, Engine Overrides, CV, Security, Atomicity)
# ---------------------------------------------------------------------------


def test_gcode_k_equals_baseline_arcs_g91_comments_and_executable_end() -> None:
    layout, _ = calibration.build_calibration_layout(
        mode="both",
        flow_deltas=[-0.04, 0.04],
        k_values=[0.00, 0.02, 0.04],
        baseline_flow_ratio=1.0,
        baseline_pressure_advance=0.02,
    )
    c0 = layout["flow_chips"][0]["bbox_mm"]
    c1 = layout["flow_chips"][1]["bbox_mm"]
    ch0, ch1, ch2 = layout["pa_chevrons"]
    cx0, cy0 = 0.5 * (c0["x_min"] + c0["x_max"]), 0.5 * (c0["y_min"] + c0["y_max"])
    cx1, cy1 = 0.5 * (c1["x_min"] + c1["x_max"]), 0.5 * (c1["y_min"] + c1["y_max"])

    def _ch_mid(ch: dict[str, Any]) -> tuple[float, float]:
        b = ch["bbox_mm"]
        return 0.5 * (b["x_min"] + b["x_max"]), 0.5 * (b["y_min"] + b["y_max"])

    p0x, p0y = _ch_mid(ch0)
    p1x, p1y = _ch_mid(ch1)
    p2x, p2y = _ch_mid(ch2)

    # Order deliberately visits K=0.00, then flow chip (restoring active_k=0.02), then K=0.02 chevron!
    # Also includes Bambu Studio header CONFIG_BLOCK_START..END, G91 relative XY move, G2 arc extrusion,
    # inline "; E99.0" comment on travel, and EXECUTABLE_BLOCK_END.
    gcode = "\n".join([
        "; CONFIG_BLOCK_START",
        "; fake_key = M82 G91",
        "; CONFIG_BLOCK_END",
        "; EXECUTABLE_BLOCK_START",
        "G90",
        "M83",
        "; CHANGE_LAYER",
        f"G0 X{cx0:.2f} Y{cy0:.2f} ; travel E99.0 should not match",
        "; CHANGE_LAYER",
        f"G0 X{p0x - 1:.2f} Y{p0y:.2f}",
        f"G1 X{p0x + 1:.2f} Y{p0y:.2f} E0.50000",
        f"G0 X{cx0 - 1:.2f} Y{cy0:.2f}",
        f"G2 X{cx0 + 1:.2f} Y{cy0:.2f} I1.0 J0.0 E1.00000 ; arc move",
        f"G0 X{p1x - 1:.2f} Y{p1y:.2f}",
        f"G1 X{p1x + 1:.2f} Y{p1y:.2f} E0.50000",
        "G91",
        f"G0 X{(cx1 - 1) - (p1x + 1):.2f} Y{cy1 - p1y:.2f}",
        "G1 X2.00 Y0.00 E1.00000",
        "G90",
        f"G0 X{p2x - 1:.2f} Y{p2y:.2f}",
        f"G1 X{p2x + 1:.2f} Y{p2y:.2f} E0.50000",
        "; EXECUTABLE_BLOCK_END",
        "; CONFIG_BLOCK_START",
        "; some_key = 1",
    ])
    patched, stats = calibration.apply_calibration_gcode(gcode, layout)
    assert stats["total_flow_extrusions_scaled"] == 2
    assert "E0.96000 ; arc move" in patched
    assert "E1.04000" in patched
    assert "; travel E99.0 should not match" in patched
    assert all(ch["matched_extrusions"] == 1 and ch["m900_injections"] == 1 for ch in layout["pa_chevrons"])
    # Final restore MUST appear BEFORE ; EXECUTABLE_BLOCK_END
    assert patched.index("vibe-cal final restore") < patched.index("; EXECUTABLE_BLOCK_END")


def test_bambu_engine_omits_orca_only_enable_pressure_advance_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    s = _make_settings(tmp_path)
    fake_exe = tmp_path / "bambu-studio.exe"
    fake_exe.write_bytes(b"")
    from dataclasses import replace
    s_bambu = replace(s, bambu_exe=fake_exe, default_engine="bambu")

    captured_overrides: dict[str, Any] = {}

    def _fake_slice(settings, *, model_path, filament, process, machine, plate_type, overrides, arrange, engine, advisory_mode):
        captured_overrides.clear()
        captured_overrides.update(overrides or {})
        out_3mf = Path(model_path).with_name("fake_sliced.gcode.3mf")
        layout, _ = calibration.build_calibration_layout(mode="flow", flow_deltas=[-0.04, 0.04], baseline_flow_ratio=0.98)
        gc = calibration._generate_direct_calibration_gcode(
            layout, nozzle_temp=220, bed_temp=55, layer_height=0.2,
            filament_type="PLA", filament_name=filament, plate_type=plate_type,
        )
        calibration.algorithms.package_gcode_to_3mf(gc, out_3mf)
        return calibration.slicer.SliceResult(
            sliced_file=str(out_3mf), engine=engine, model=str(model_path), machine=machine,
            process=process, filament=filament, filament_type="PLA", plate_type=plate_type,
            nozzle_temp="220", bed_temp="55", layers=4, print_time="8m", filament_grams=3.2,
            bbox_mm={},
        )

    monkeypatch.setattr(calibration.slicer, "slice_model", _fake_slice)
    calibration.generate_calibration_job(s_bambu, filament="My PLA - Tuned", mode="flow", flow_deltas=[-0.04, 0.04], engine="bambu")
    assert "enable_pressure_advance" not in captured_overrides
    assert captured_overrides.get("enable_arc_fitting") == "0"
    assert "outer_wall_speed" not in captured_overrides  # flow-only should not force 180 mm/s


def test_cv_rejects_degenerate_corners_empty_bed_and_handles_missing_cv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    s = _make_settings(tmp_path)
    job = calibration.generate_calibration_job(s, filament="My PLA - Tuned", mode="flow", direct_gcode=True)

    # Empty uniform noisy PEI bed must fall back to fallback_roi (NOT high-confidence auto_fiducial_quad)
    rng = np.random.default_rng(7)
    noisy = np.clip(rng.normal(32.0, 2.5, size=(720, 1280, 3)), 0, 255).astype(np.uint8)
    empty_path = tmp_path / "empty_bed.jpg"
    Image.fromarray(noisy, mode="RGB").save(empty_path, format="JPEG", quality=92)
    res_empty = calibration_cv.analyze_calibration_capture(s, sliced_file=job.sliced_file, image_path=str(empty_path))
    assert res_empty["rectification"]["method"] == "fallback_roi"
    assert res_empty["rectification"]["confidence"] <= 0.3

    # Degenerate (collinear / swapped bowtie) explicit corners must raise ValueError
    with pytest.raises(ValueError, match="convex clockwise"):
        calibration_cv.analyze_calibration_capture(
            s, sliced_file=job.sliced_file, image_path=str(empty_path),
            plate_corners_norm=[[0.1, 0.1], [0.9, 0.9], [0.9, 0.1], [0.1, 0.9]],
        )
    with pytest.raises(ValueError, match="convex clockwise"):
        calibration_cv.analyze_calibration_capture(
            s, sliced_file=job.sliced_file, image_path=str(empty_path),
            plate_corners_norm=[[0.1, 0.1], [0.5, 0.1], [0.9, 0.1], [0.9, 0.9]],
        )

    # Graceful degradation when HAS_CV is False
    monkeypatch.setattr(calibration_cv, "HAS_CV", False)
    res_nocv = calibration_cv.analyze_calibration_capture(s, sliced_file=job.sliced_file, image_path=str(empty_path))
    assert res_nocv["cv_available"] is False
    assert Path(res_nocv["contact_sheet_path"]).is_file()


def test_camera_ssrf_redaction_mjpeg_and_exif(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    s = _make_settings(tmp_path, camera_url="http://user:secretpass@192.168.1.40:8080/snap?token=abc123")
    sources = {c["source"]: c for c in camera.list_camera_sources(s)}
    assert "secretpass" not in sources["http"]["detail"]
    assert "abc123" not in sources["http"]["detail"]
    assert "192.168.1.40:8080/snap?<redacted>" in sources["http"]["detail"]

    # Link-local metadata SSRF block
    with pytest.raises(camera.CameraSourceError, match="Blocked"):
        camera.capture_surface_image(s, tmp_path / "out", source="http", camera_url="http://169.254.169.254/latest/meta-data/")

    # MJPEG multipart stream extracts first JPEG frame cleanly without hanging
    buf = io.BytesIO()
    Image.new("RGB", (80, 60), (90, 120, 150)).save(buf, format="JPEG")
    jpg = buf.getvalue()
    mjpeg_stream = io.BytesIO(b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + jpg + b"\r\n--frame\r\n" + jpg)

    class _FakeMjpegResp:
        headers = {"Content-Type": "multipart/x-mixed-replace; boundary=frame"}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n=-1):
            return mjpeg_stream.read(n)

    monkeypatch.setattr(camera, "_urlopen_validated", lambda req, timeout=10: _FakeMjpegResp())
    cap = camera.capture_surface_image(s, tmp_path / "mjpeg_out", source="http", camera_url="http://192.168.1.40/stream")
    assert cap.width == 80 and cap.height == 60

    # EXIF orientation=6 (90-deg rotated phone photo) gets auto-transposed
    raw_im = Image.new("RGB", (100, 50), (120, 130, 140))
    exif = raw_im.getexif()
    exif[274] = 6  # Orientation: Rotate 90 CW
    rot_path = tmp_path / "rotated.jpg"
    raw_im.save(rot_path, format="JPEG", exif=exif.tobytes())
    cap_file = camera.capture_surface_image(s, tmp_path / "exif_out", source="file", image_path=str(rot_path))
    assert cap_file.width == 50 and cap_file.height == 100


def test_apply_prevalidation_atomicity_and_inventory_null_calibration(tmp_path: Path) -> None:
    s = _make_settings(tmp_path)
    # Invalid spool_id fails on dry_run AND before mutating preset on apply
    with pytest.raises(ValueError, match="Spool not found"):
        calibration.apply_calibration_result(
            s, filament_preset="My PLA - Tuned", flow_ratio=0.95, spool_id="nonexistent-spool", dry_run=True
        )
    with pytest.raises(ValueError, match="Spool not found"):
        calibration.apply_calibration_result(
            s, filament_preset="My PLA - Tuned", flow_ratio=0.95, spool_id="nonexistent-spool", user_confirmed=True
        )
    # Preset must remain untouched at 0.98!
    assert presets.resolve(s, "filament", "My PLA - Tuned", flatten_for_cli=False)["filament_flow_ratio"] == ["0.98"]

    # Same-name or whitespace new_preset_name for system preset must fail even on dry_run
    with pytest.raises(ValueError, match="read-only system preset"):
        calibration.apply_calibration_result(
            s, filament_preset="Generic PLA @BBL X1C", new_preset_name="Generic PLA @BBL X1C", flow_ratio=0.96, dry_run=True
        )
    with pytest.raises(ValueError, match="read-only system preset"):
        calibration.apply_calibration_result(
            s, filament_preset="Generic PLA @BBL X1C", new_preset_name="   ", flow_ratio=0.96, dry_run=True
        )
    # Invalid nozzle_diameter ('nan', negative, 0.0) rejected cleanly
    with pytest.raises(ValueError, match="nozzle_diameter"):
        calibration.apply_calibration_result(s, filament_preset="My PLA - Tuned", flow_ratio=0.96, nozzle_diameter="nan", dry_run=True)
    with pytest.raises(ValueError, match="nozzle_diameter"):
        calibration.generate_calibration_job(s, filament="My PLA - Tuned", mode="flow", nozzle_diameter=0.0, direct_gcode=True)

    # inventory.update_spool handles existing calibration=None and sibling keys alongside by_nozzle
    sp = inventory.add_spool(s, name="Null Cal Spool", material_type="PLA", spool_id="null-cal-01")
    doc = json.loads(s.inventory_path.read_text(encoding="utf-8"))
    doc["spools"][0]["calibration"] = None
    s.inventory_path.write_text(json.dumps(doc), encoding="utf-8")
    inventory.update_spool(
        s, sp["spool_id"],
        calibration={"notes": "calibrated", "by_nozzle": {"0.4": {"flow_ratio": 0.96}}},
    )
    sp_upd = inventory.get_spool(s, sp["spool_id"])
    assert sp_upd["calibration"]["notes"] == "calibrated"
    assert sp_upd["calibration"]["by_nozzle"]["0.4"]["flow_ratio"] == 0.96

