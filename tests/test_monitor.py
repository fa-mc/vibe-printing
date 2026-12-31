"""Unit tests for P1S adaptive print monitoring: camera, MQTT bridge, 3MF profiler, CV, and state machine."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import struct
import threading
import time
import zipfile
from pathlib import Path
from typing import Any

import pytest

from vibe_printing import bambu_cam, bambu_lan, monitor, monitor_cv, monitor_profile, server
from vibe_printing.algorithms import package_gcode_to_3mf
from vibe_printing.config import Settings
from vibe_printing.manifest import THREEMF_INTENT_PATH

# Tiny valid 1x1 JPEG bytes for offline tests (works even without Pillow).
MINIMAL_JPEG = bytes.fromhex(
    "ffd8ffe000104a46494600010101004800480000"
    "ffdb004300030202030202030303030403030405"
    "0805050404050a070706080c0a0c0c0b0a0b0b0d"
    "0e12100d0e110e0b0b1016101113141515150c0f"
    "171816141812141514ffc0000b08000100010101"
    "1100ffc400140001000000000000000000000000"
    "00000009ffc40014100100000000000000000000"
    "000000000000ffda0008010100003f00d2cf20ffd9"
)


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        workspace_root=tmp_path,
        presets_dir=tmp_path / "profiles",
        output_dir=tmp_path / ".runtime" / "out",
        orca_datadir=tmp_path / ".runtime" / "orca_datadir",
        orca_exe=None,
        orca_profiles_dir=None,
        bambu_exe=None,
        bambu_system_dir=None,
        bambu_resources_dir=None,
        printer_ip="192.168.1.50",
        printer_serial="01P00A000000001",
        access_code="12345678",
    )


def _make_gcode_3mf(
    path: Path,
    *,
    gcode: str,
    plate_json: dict[str, Any] | None = None,
    slice_info_xml: str | None = None,
    intent: dict[str, Any] | None = None,
    plate_png: bytes | None = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Metadata/plate_1.gcode", gcode)
        if plate_json is not None:
            zf.writestr("Metadata/plate_1.json", json.dumps(plate_json))
        if slice_info_xml is not None:
            zf.writestr("Metadata/slice_info.config", slice_info_xml)
        if intent is not None:
            zf.writestr(THREEMF_INTENT_PATH, json.dumps(intent))
        if plate_png is not None:
            zf.writestr("Metadata/plate_1.png", plate_png)
    return path


# ---------------------------------------------------------------------------
# B3: Port-6000 Camera Protocol Tests
# ---------------------------------------------------------------------------


def test_camera_auth_packet_and_fragmented_stream_parsing() -> None:
    auth = bambu_cam.build_auth_packet("12345678")
    assert len(auth) == 80
    hdr = struct.unpack("<IIII", auth[:16])
    assert hdr == (0x40, 0x3000, 0, 0)
    assert auth[16:48].rstrip(b"\x00") == b"bblp"
    assert auth[48:80].rstrip(b"\x00") == b"12345678"

    # Simulate fragmented TCP stream with: empty heartbeat packet + non-JPEG packet + valid JPEG with trailing nulls.
    payload_with_nulls = MINIMAL_JPEG + b"\x00\x00"
    stream_bytes = (
        struct.pack("<IIII", 0, 0, 0, 0)
        + struct.pack("<IIII", 4, 1, 0, 0) + b"META"
        + struct.pack("<IIII", len(payload_with_nulls), 0, 0, 0) + payload_with_nulls
    )

    s_client, s_server = socket.socketpair()
    try:
        def feeder() -> None:
            # Trickle 7 bytes at a time to force _recv_exact reassembly.
            for i in range(0, len(stream_bytes), 7):
                s_server.sendall(stream_bytes[i : i + 7])
                time.sleep(0.002)

        t = threading.Thread(target=feeder, daemon=True)
        t.start()
        frames = bambu_cam.read_frames_from_stream(s_client, count=1, deadline=time.monotonic() + 5.0)
        t.join(timeout=2.0)
        assert len(frames) == 1
        assert frames[0] == MINIMAL_JPEG
    finally:
        s_client.close()
        s_server.close()


def test_camera_rejects_oversized_and_corrupt_frames() -> None:
    # Oversized header (> 2MB OOM guard)
    s_client, s_server = socket.socketpair()
    try:
        s_server.sendall(struct.pack("<IIII", 50_000_000, 0, 0, 0))
        with pytest.raises(bambu_cam.CameraError) as exc_info:
            bambu_cam.read_frames_from_stream(s_client, count=1, deadline=time.monotonic() + 2.0)
        assert exc_info.value.reason == "corrupt_frame"
    finally:
        s_client.close()
        s_server.close()

    # Closed socket before header completes (wrong access code / busy camera)
    s_client2, s_server2 = socket.socketpair()
    try:
        s_server2.close()
        with pytest.raises(bambu_cam.CameraError) as exc_info2:
            bambu_cam.read_frames_from_stream(s_client2, count=1, deadline=time.monotonic() + 2.0)
        assert exc_info2.value.reason == "auth_or_closed"
    finally:
        s_client2.close()

    # Corrupt JPEG missing EOI
    with pytest.raises(bambu_cam.CameraError) as exc_info3:
        bambu_cam.validate_jpeg_payload(b"\xff\xd8\x00\x01\x02\x03")
    assert exc_info3.value.reason == "corrupt_frame"


# ---------------------------------------------------------------------------
# B1 & B2: MQTT Bridge, Delta Merge, pushall Throttling & Verified Commands
# ---------------------------------------------------------------------------


class _FakePublishInfo:
    def wait_for_publish(self, timeout: float = 5.0) -> None:
        return None


class _FakeMQTTClient:
    def __init__(self, *args, **kwargs) -> None:
        self.client_id = kwargs.get("client_id", "")
        self.published: list[tuple[str, dict[str, Any]]] = []
        self.on_connect = None
        self.on_disconnect = None
        self.on_message = None
        self.auto_responder = None

    def username_pw_set(self, u: str, p: str) -> None:
        pass

    def tls_set_context(self, ctx) -> None:
        pass

    def tls_insecure_set(self, flag: bool) -> None:
        pass

    def reconnect_delay_set(self, **kwargs) -> None:
        pass

    def subscribe(self, topic: str) -> None:
        pass

    def connect(self, host: str, port: int, keepalive: int = 30) -> None:
        pass

    def loop_start(self) -> None:
        if self.on_connect:
            class _RC:
                is_failure = False
            self.on_connect(self, None, None, _RC(), None)

    def loop_stop(self) -> None:
        pass

    def disconnect(self) -> None:
        pass

    def inject_report(self, payload: dict[str, Any]) -> None:
        class _Msg:
            def __init__(self, data: bytes) -> None:
                self.payload = data
        if self.on_message:
            self.on_message(self, None, _Msg(json.dumps(payload).encode("utf-8")))

    def publish(self, topic: str, payload_str: str) -> _FakePublishInfo:
        data = json.loads(payload_str)
        self.published.append((topic, data))
        if self.auto_responder:
            self.auto_responder(self, data)
        return _FakePublishInfo()


def test_mqtt_bridge_pushall_throttle_sparse_delta_and_command_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = _settings(tmp_path)
    created_clients: list[_FakeMQTTClient] = []

    def fake_client(*args, **kwargs):
        c = _FakeMQTTClient(*args, **kwargs)
        created_clients.append(c)

        def responder(client: _FakeMQTTClient, req: dict[str, Any]) -> None:
            if "pushing" in req:
                # First emit a sparse delta that only has gcode_state (must NOT falsely trip hydration!)
                client.inject_report({"print": {"gcode_state": "RUNNING"}})
                # Then emit full status report
                client.inject_report({
                    "print": {
                        "gcode_state": "RUNNING",
                        "mc_print_stage": "2",
                        "stg_cur": 0,
                        "layer_num": 5,
                        "total_layer_num": 50,
                        "mc_percent": 10,
                        "mc_remaining_time": 45,
                        "nozzle_temper": 240.0,
                        "nozzle_target_temper": 240.0,
                        "bed_temper": 70.0,
                        "bed_target_temper": 70.0,
                        "cooling_fan_speed": "15",
                        "big_fan1_speed": "12",
                        "big_fan2_speed": "9",
                        "lights_report": [{"node": "chamber_light", "mode": "off"}],
                        "hms": [],
                    }
                })
            elif req.get("system", {}).get("command") == "ledctrl":
                seq = req["system"]["sequence_id"]
                mode = req["system"]["led_mode"]
                client.inject_report({"system": {"sequence_id": seq, "command": "ledctrl", "result": "SUCCESS"}})
                client.inject_report({"print": {"lights_report": [{"node": "chamber_light", "mode": mode}]}})
            elif req.get("print", {}).get("command") == "pause":
                seq = req["print"]["sequence_id"]
                # Simulate Cloud-mode Authorization Control rejection!
                client.inject_report({"print": {"sequence_id": seq, "command": "pause", "result": "FAIL", "reason": "auth denied"}})
                client.inject_report({"print": {"hms": [{"attr": 0x05000500, "code": 0x00010007}]}})

        c.auto_responder = responder
        return c

    monkeypatch.setattr(bambu_lan.mqtt, "Client", fake_client)
    bambu_lan.close_monitor_bridges()
    try:
        # 1. Hydration + telemetry decoding (fans string 0..15 -> %, stg_cur -> actively printing)
        t1 = bambu_lan.get_monitor_telemetry(s)
        assert t1["is_actively_printing"] is True
        assert t1["fans_commanded_pct"] == {"part": 100, "aux": 80, "chamber": 60}
        assert t1["chamber_light"] == "off"

        # 2. Repeated reads do NOT flood pushall (still only 1 pushall sent!)
        bambu_lan.get_monitor_telemetry(s)
        bambu_lan.get_monitor_telemetry(s)
        pushalls = [p for _, p in created_clients[0].published if "pushing" in p]
        assert len(pushalls) == 1

        # 3. Verified chamber light toggle
        lres = bambu_lan.set_chamber_light(s, True, timeout=2.0)
        assert lres["confirmed"] is True
        assert lres["mode"] == "on"
        assert lres["auth_rejected"] is False

        # 4. Cloud-mode rejected pause MUST return confirmed=False and auth_rejected=True!
        pres = bambu_lan.simple_command(s, "pause", timeout=2.0)
        assert pres["confirmed"] is False
        assert pres["auth_rejected"] is True
        assert pres["state"] == "RUNNING"
        assert pres["warning"] and "Authorization Control" in pres["warning"]
    finally:
        bambu_lan.close_monitor_bridges()


# ---------------------------------------------------------------------------
# B4 & B5: Job Risk Profiler (.gcode.3mf Parsing Across Archetypes)
# ---------------------------------------------------------------------------


def test_profile_wide_flat_petg_auto_brim_and_dark_ams_override(tmp_path: Path) -> None:
    # auto_brim in config WITHOUT '; FEATURE: Brim' must report has_brim=False!
    gcode = "\n".join([
        "M83",
        "; brim_type = auto_brim",
        "; filament_type = PETG",
        "; curr_bed_type = Textured PEI Plate",
        "; CHANGE_LAYER",
        "; Z_HEIGHT: 0.2",
        "; FEATURE: Outer wall",
        "G1 X50 Y50 F1800",
        "G1 X200 Y50 E10.0",
        "G1 X200 Y200 E10.0",
        "G1 X50 Y200 E10.0",
        "G1 X50 Y50 E10.0",
        "; CHANGE_LAYER",
        "; Z_HEIGHT: 0.4",
        "; FEATURE: Top surface",
        "G1 X50 Y50 F3000",
        "G1 X200 Y200 E12.0",
        "; CHANGE_LAYER",
        "; Z_HEIGHT: 0.6",
        "; FEATURE: Top surface",
        "G1 X50 Y50 F3000",
        "G1 X200 Y200 E12.0",
    ]) + "\n"
    f3mf = _make_gcode_3mf(
        tmp_path / "petg_disc.gcode.3mf",
        gcode=gcode,
        plate_json={
            "bbox_all": [50, 50, 200, 200],
            "bbox_objects": [{"area": 22500.0, "bbox": [50, 50, 200, 200], "id": 1, "name": "disc"}],
            "filament_colors": ["#00AE42"],  # dummy green default
            "is_seq_print": False,
        },
        slice_info_xml=(
            '<config><plate>'
            '<metadata key="prediction" value="1200"/>'
            '<metadata key="first_layer_time" value="0.0"/>'  # BambuStudio 02.09 zeroed bug
            '<metadata key="weight" value="18.5"/>'
            '<metadata key="support_used" value="false"/>'
            '<filament id="1" type="PETG" color="#00AE42" used_g="18.5" used_for_object="true"/>'
            '</plate></config>'
        ),
    )
    # Live MQTT AMS reports Space Grey (#3C3E42FF) -> overrides dummy #00AE42 & triggers dark_filament!
    plan = monitor_profile.build_monitor_plan(
        f3mf,
        telemetry={"active_tray": {"type": "PETG", "color": "3C3E42FF"}},
    )
    assert "wide_flat" in plan["archetypes"]
    assert "petg" in plan["archetypes"]
    assert "dark_filament" in plan["archetypes"]
    assert plan["profile"]["has_brim"] is False
    assert plan["profile"]["filament_color"] == "#3C3E42"
    assert plan["profile"]["first_layer_time_s"] > 100.0  # estimated kinematically, not 0.0!
    assert plan["cadence"]["cruise_max_s"] == 1500  # 25 min long backoff for wide flat disc


def test_profile_tall_thin_top_heavy_overhang_clustering_and_intent_pause(tmp_path: Path) -> None:
    # Tall thin tower with tiny 4mm screw-hole overhang (ignored) + real 30mm overhang cluster + top flare + G2 arc.
    lines = ["M83", "; filament_type = PETG"]
    for i in range(1, 121):
        z = round(i * 0.2, 2)
        lines.append("; CHANGE_LAYER")
        lines.append(f"; Z_HEIGHT: {z}")
        if i == 1:
            lines.append("; FEATURE: Brim")
            lines.append("G1 X100 Y100 F1500")
            lines.append("G1 X106 Y100 E0.4")
        lines.append("; FEATURE: Outer wall")
        span = 6.0 if i < 60 else 16.0  # flares wide at upper height -> top_heavy!
        lines.append(f"G1 X100 Y100 F3000")
        lines.append(f"G1 X{100 + span} Y100 E0.8")
        lines.append(f"G2 X{100 + span} Y{100 + span} I0 J{span / 2} E0.8")
        lines.append(f"G1 X100 Y{100 + span} E0.8")
        lines.append(f"G1 X100 Y100 E0.8")
        if i == 10:
            # Tiny 4mm screw-hole overhang -> below 15mm threshold, MUST NOT spam critical_layers!
            lines.append("; FEATURE: Overhang wall")
            lines.append("G1 X100 Y100 F1200")
            lines.append("G1 X104 Y100 E0.2")
        if i in (40, 41, 42, 80):
            # Real 25mm overhangs; 40-42 should merge into ONE cluster!
            lines.append("; FEATURE: Overhang wall")
            lines.append("G1 X100 Y100 F900")
            lines.append("G1 X125 Y100 E1.2")

    f3mf = _make_gcode_3mf(
        tmp_path / "tall_tower.gcode.3mf",
        gcode="\n".join(lines) + "\n",
        plate_json={
            "bbox_all": [100, 100, 106, 106],
            "bbox_objects": [{"area": 36.0, "bbox": [100, 100, 106, 106], "id": 1, "name": "tower"}],
            "is_seq_print": False,
        },
        slice_info_xml=(
            '<config><plate>'
            '<metadata key="prediction" value="1800"/>'
            '<metadata key="weight" value="9.0"/>'
            '<metadata key="support_used" value="false"/>'
            '<filament id="1" type="PETG" color="#1166DD" used_g="9.0" used_for_object="true"/>'
            '</plate></config>'
        ),
        intent={
            "schema_version": "1.0",
            "part": {"name": "tower"},
            "tolerances": {"baked_in": True},
            "post_processing": [{"kind": "insert_magnet", "description": "Drop M3 nut", "z_mm": 12.0}],
        },
    )
    plan = monitor_profile.build_monitor_plan(f3mf)
    assert "tall_thin" in plan["archetypes"]
    assert "top_heavy" in plan["archetypes"]
    assert "fast_layers" in plan["archetypes"]
    assert plan["profile"]["has_brim"] is True
    assert plan["profile"]["top_heavy_ratio"] > 2.0
    assert 10 not in plan["profile"]["overhang_critical_layers"]
    assert plan["profile"]["overhang_critical_layers"] == [40, 80]
    assert 60 in plan["profile"]["planned_pause_layers"]
    assert plan["cadence"]["tall_cruise_max_s"] == 480


def test_profile_fuzzy_skin_lightning_and_spiral_whitelist(tmp_path: Path) -> None:
    # Bust sliced with fuzzy_skin + lightning infill -> vision_brief whitelists both so monitor won't false-positive.
    gcode_bust = (
        "M83\n"
        "; filament_type = PLA\n"
        "; fuzzy_skin = external\n"
        "; sparse_infill_pattern = lightning\n"
        "; spiral_mode = 0\n"
        "; CHANGE_LAYER\n; Z_HEIGHT: 0.2\n; FEATURE: Outer wall\n"
        "G1 X100 Y100 F3000\nG1 X140 Y100 E1.0\nG1 X140 Y140 E1.0\nG1 X100 Y140 E1.0\nG1 X100 Y100 E1.0\n"
    )
    f_bust = _make_gcode_3mf(
        tmp_path / "bust_fuzzy.gcode.3mf",
        gcode=gcode_bust,
        plate_json={"bbox_objects": [{"area": 1600.0, "bbox": [100, 100, 140, 140], "id": 1, "name": "bust"}]},
        slice_info_xml='<config><plate><metadata key="prediction" value="1200"/><filament id="1" type="PLA" color="#EEEEEE" used_g="20.0" used_for_object="true"/></plate></config>',
    )
    plan_bust = monitor_profile.build_monitor_plan(f_bust)
    assert "fuzzy_skin" in plan_bust["archetypes"]
    assert plan_bust["profile"]["fuzzy_skin"] == "external"
    assert plan_bust["profile"]["sparse_infill_pattern"] == "lightning"
    assert "fuzzy skin" in plan_bust["vision_brief"].lower()
    assert "lightning infill" in plan_bust["vision_brief"].lower()

    # Spiral vase with inherited sparse_infill_pattern=lightning & 0% density ->
    # MUST NOT get wide_flat 1500s relaxation and MUST NOT emit contradictory lightning infill whitelist!
    gcode_vase = (
        "M83\n"
        "; filament_type = PLA\n"
        "; fuzzy_skin = none\n"
        "; sparse_infill_pattern = lightning\n"
        "; sparse_infill_density = 0%\n"
        "; spiral_mode = 1\n"
        "; CHANGE_LAYER\n; Z_HEIGHT: 0.2\n; FEATURE: Outer wall\n"
        "G1 X100 Y100 F3000\nG1 X150 Y100 E1.2\nG1 X150 Y150 E1.2\nG1 X100 Y150 E1.2\nG1 X100 Y100 E1.2\n"
    )
    f_vase = _make_gcode_3mf(
        tmp_path / "spiral_vase.gcode.3mf",
        gcode=gcode_vase,
        plate_json={"bbox_objects": [{"area": 2500.0, "bbox": [100, 100, 150, 150], "id": 1, "name": "vase"}]},
        slice_info_xml='<config><plate><metadata key="prediction" value="900"/><filament id="1" type="PLA" color="#DDDDDD" used_g="15.0" used_for_object="true"/></plate></config>',
    )
    plan_vase = monitor_profile.build_monitor_plan(f_vase)
    assert "spiral_vase" in plan_vase["archetypes"]
    assert plan_vase["profile"]["spiral_mode"] is True
    assert "spiral vase" in plan_vase["vision_brief"].lower()
    assert "lightning infill" not in plan_vase["vision_brief"].lower()
    assert plan_vase["cadence"]["cruise_max_s"] <= 660
    assert plan_vase["cadence"]["blind_spot_vision_cap_s"] <= 1200


def test_profile_is_seq_print_by_object_z_drop_and_package_gcode_fallback(tmp_path: Path) -> None:
    # 2 objects x 5 layers = 10 monotonic layers, Z resets from 1.0 -> 0.2 at layer 6!
    lines = ["M83", "; filament_type = TPU;PETG;PLA"]
    for obj in range(2):
        ox = 40 + obj * 90
        for l_idx in range(1, 6):
            lines.append("; CHANGE_LAYER")
            lines.append(f"; Z_HEIGHT: {round(l_idx * 0.2, 2)}")
            lines.append("; FEATURE: Outer wall")
            lines.append(f"G1 X{ox} Y50 F1800")
            lines.append(f"G1 X{ox + 30} Y50 E1.0")
            lines.append(f"G1 X{ox + 30} Y80 E1.0")

    f3mf = _make_gcode_3mf(
        tmp_path / "belts_seq.gcode.3mf",
        gcode="\n".join(lines) + "\n",
        plate_json={
            "bbox_all": [40, 50, 160, 80],
            "bbox_objects": [
                {"area": 250.0, "bbox": [40, 50, 70, 80], "id": 43, "name": "belt_1"},
                {"area": 240.0, "bbox": [130, 50, 160, 80], "id": 44, "name": "belt_2"},
            ],
            "is_seq_print": True,
        },
        slice_info_xml=(
            '<config><plate>'
            '<metadata key="prediction" value="1600"/>'
            '<filament id="1" type="TPU" color="#FFFFFF" used_g="3.6" used_for_object="true"/>'
            '</plate></config>'
        ),
    )
    plan = monitor_profile.build_monitor_plan(f3mf)
    assert plan["profile"]["is_seq_print"] is True
    assert plan["profile"]["object_first_layers"] == [1, 6]
    assert "by_object" in plan["archetypes"]
    assert "tpu_flexible" in plan["archetypes"]
    assert plan["cadence"]["blind_spot_vision_cap_s"] <= 1200

    # Also test minimal package_gcode_to_3mf (no bbox_objects, no plate_1.png)
    pkg_3mf = tmp_path / "packaged.gcode.3mf"
    package_gcode_to_3mf("M83\nG1 X10 Y10 E0.5\nG1 X40 Y40 E1.0\n", pkg_3mf, filament_type="PLA")
    pkg_plan = monitor_profile.build_monitor_plan(pkg_3mf)
    assert pkg_plan["profile"]["source"] == "gcode_3mf"
    assert pkg_plan["profile"]["filament_type"] == "PLA"

    # Also test telemetry-only fallback (sliced_file=None)
    fb_plan = monitor_profile.build_monitor_plan(
        None,
        telemetry={"job": "sdcard_job", "total_layer_num": 80, "remaining_minutes": 90, "active_tray": {"type": "PLA", "color": "FFFFFFFF"}},
    )
    assert fb_plan["profile"]["source"] == "telemetry_fallback"
    assert fb_plan["profile"]["total_layers"] == 80


def test_profile_optional_external_seq_3mf_if_configured() -> None:
    raw = os.environ.get("VIBE_PRINTING_TEST_BELTS_3MF", "").strip()
    if not raw:
        pytest.skip("VIBE_PRINTING_TEST_BELTS_3MF not set")
    real_3mf = Path(raw)
    if not real_3mf.is_file():
        pytest.skip(f"Configured test 3MF not present: {real_3mf}")
    plan = monitor_profile.build_monitor_plan(real_3mf)
    assert plan["profile"]["is_seq_print"] is True
    assert plan["profile"]["total_layers"] == 56
    assert plan["profile"]["object_first_layers"] == [1, 29]
    assert plan["profile"]["filament_type"] == "TPU"
    assert plan["profile"]["first_layer_time_s"] > 10.0


# ---------------------------------------------------------------------------
# Monitor State Machine, CV Fallback, Escalation & Safety Policy
# ---------------------------------------------------------------------------


def test_monitor_state_machine_lifecycle_by_object_strikes_and_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = _settings(tmp_path)

    # Build a 2-object sequential print (Object 1: L1..L5, Object 2: L6..L10)
    lines = ["M83", "; filament_type = PETG"]
    for obj in range(2):
        for l_idx in range(1, 6):
            lines.append("; CHANGE_LAYER")
            lines.append(f"; Z_HEIGHT: {round(l_idx * 0.2, 2)}")
            lines.append("; FEATURE: Outer wall")
            lines.append(f"G1 X{40 + obj * 80} Y40 F2400")
            lines.append(f"G1 X{70 + obj * 80} Y40 E1.0")
    job_3mf = _make_gcode_3mf(
        tmp_path / ".runtime" / "out" / "job1" / "dual_seq.gcode.3mf",
        gcode="\n".join(lines) + "\n",
        plate_json={
            "bbox_all": [40, 40, 150, 70],
            "bbox_objects": [
                {"area": 600.0, "bbox": [40, 40, 70, 70], "id": 1, "name": "a"},
                {"area": 600.0, "bbox": [120, 40, 150, 70], "id": 2, "name": "b"},
            ],
            "is_seq_print": True,
        },
        slice_info_xml='<config><plate><metadata key="prediction" value="600"/><filament id="1" type="PETG" color="#DDDDDD" used_g="5.0" used_for_object="true"/></plate></config>',
    )

    live_state: dict[str, Any] = {
        "state": "RUNNING",
        "mc_print_stage": "2",
        "stg_cur": 1,  # ABL in progress! Must stay in PRE_PRINT despite RUNNING!
        "stage_name": "auto_bed_leveling",
        "is_actively_printing": False,
        "is_prep": True,
        "is_filament_swap": False,
        "pause_kind": None,
        "job": "dual_seq",
        "gcode_file": "/data/Metadata/plate_1.gcode",
        "progress_percent": 0,
        "remaining_minutes": 10,
        "layer_num": 0,
        "total_layer_num": 10,
        "layer": "0/10",
        "nozzle_temp": 140.0,
        "nozzle_target": 240.0,
        "bed_temp": 70.0,
        "bed_target": 70.0,
        "fans_commanded_pct": {"part": 0, "aux": 0, "chamber": 0},
        "chamber_light": "off",
        "active_tray": {"type": "PETG", "color": "DDDDDDFF"},
        "print_error": 0,
        "hms_errors": [],
        "hms_codes": [],
        "ts": time.time(),
    }
    light_calls: list[bool] = []
    cam_calls: list[int] = []

    monkeypatch.setattr(bambu_lan, "get_monitor_telemetry", lambda _s: dict(live_state))

    def fake_light(_s, on: bool, timeout: float = 6.0):
        light_calls.append(on)
        live_state["chamber_light"] = "on" if on else "off"
        return {"requested": "on" if on else "off", "confirmed": True, "mode": live_state["chamber_light"], "auth_rejected": False, "warning": None}

    def fake_capture(_s, out_dir: Path, prefix: str = "snap", count: int = 1, **kwargs):
        cam_calls.append(count)
        out_dir.mkdir(parents=True, exist_ok=True)
        out = []
        for idx in range(count):
            p = out_dir / f"{prefix}_{len(cam_calls)}_{idx}.jpg"
            p.write_bytes(MINIMAL_JPEG)
            out.append({"path": str(p.resolve()), "bytes": len(MINIMAL_JPEG), "captured_at": time.time()})
        return out

    monkeypatch.setattr(bambu_lan, "set_chamber_light", fake_light)
    monkeypatch.setattr(bambu_cam, "capture_to_files", fake_capture)
    monkeypatch.setattr(monitor, "FLASH_AE_SETTLE_S", 0.0)
    monkeypatch.setattr(monitor, "DEBOUNCE_WINDOW_S", 0.0)

    # Start monitor: auto-matches dual_seq.gcode.3mf & turns chamber light ON once (keep_on)
    started = monitor.start_monitor(s, auto_pause=True, light_policy="keep_on", session_id="s1")
    assert started["plan_summary"]["sliced_file"] == str(job_3mf.resolve())
    assert started["phase"] == "PRE_PRINT"
    assert light_calls == [True]
    assert len(cam_calls) == 1  # preflight probe

    # B7: Still in ABL (state=RUNNING, stg_cur=1, layer=0) -> PRE_PRINT sleep, NO camera capture!
    chk0 = monitor.monitor_check(s, session_id="s1")
    assert chk0["decision"] == "sleep"
    assert chk0["phase"] == "PRE_PRINT"
    assert len(cam_calls) == 1

    # Enter active printing Layer 1 -> mandatory Tier-2 inspection!
    live_state.update({"stg_cur": 0, "stage_name": "printing", "is_actively_printing": True, "is_prep": False, "layer_num": 1, "layer": "1/10", "nozzle_temp": 240.0})
    chk1 = monitor.monitor_check(s, session_id="s1")
    assert chk1["decision"] == "inspect_tier2"
    assert chk1["phase"] == "FIRST_LAYER"

    # Occluded verdict -> retry_occluded without strikes, arms 2-frame burst on next check!
    v_occ = monitor.record_verdict(s, verdict="occluded", confidence=0.9, tier=2, session_id="s1")
    assert v_occ["action"] == "retry_occluded"
    assert v_occ["suspect_strikes"] == 0

    chk1b = monitor.monitor_check(s, session_id="s1")
    assert cam_calls[-1] == 2  # requested burst after occlusion!
    v_ok = monitor.record_verdict(s, verdict="ok", confidence=0.95, tier=2, session_id="s1")
    assert v_ok["action"] == "continue"

    # Mid-print AMS filament swap -> transient skip (no camera call)
    before_swap = len(cam_calls)
    live_state.update({"stg_cur": 22, "stage_name": "unloading_filament", "is_actively_printing": False, "is_filament_swap": True, "layer_num": 4, "layer": "4/10"})
    chk_swap = monitor.monitor_check(s, session_id="s1")
    assert chk_swap["decision"] == "sleep"
    assert len(cam_calls) == before_swap

    # B5: Enter Object 2's Layer 1 (layer_num=6) -> MUST reset phase to FIRST_LAYER and clear prev_clean!
    live_state.update({"stg_cur": 0, "stage_name": "printing", "is_actively_printing": True, "is_filament_swap": False, "layer_num": 6, "layer": "6/10"})
    chk_obj2 = monitor.monitor_check(s, session_id="s1")
    assert chk_obj2["phase"] == "FIRST_LAYER"
    assert chk_obj2["decision"] == "inspect_tier2"
    assert chk_obj2["prev_clean_path"] is None

    # Tier-2 fail_critical -> same-wakeup escalate_tier3_now -> Tier-3 confirmed -> auto_pause (never_auto_stop=True!)
    v_crit2 = monitor.record_verdict(s, verdict="fail_critical", confidence=0.90, tier=2, failure_modes=["spaghetti"], session_id="s1")
    assert v_crit2["action"] == "escalate_tier3_now"
    assert v_crit2["next_check_s"] == 0

    v_crit3 = monitor.record_verdict(s, verdict="fail_critical", confidence=0.93, tier=3, failure_modes=["spaghetti"], session_id="s1")
    assert v_crit3["action"] == "auto_pause"
    assert v_crit3["never_auto_stop"] is True

    # Simulate monitor pause confirmed -> subsequent check returns await_user
    monitor.mark_paused_by_monitor(s, session_id="s1")
    live_state.update({"state": "PAUSE", "stg_cur": 16, "stage_name": "paused_by_user", "is_actively_printing": False, "pause_kind": "user"})
    chk_paused = monitor.monitor_check(s, session_id="s1")
    assert chk_paused["decision"] == "await_user"

    # Simulate user resuming -> clears strikes & enters 3-layer post-resume cooldown
    live_state.update({"state": "RUNNING", "stg_cur": 0, "stage_name": "printing", "is_actively_printing": True, "pause_kind": None, "layer_num": 7, "layer": "7/10"})
    monitor.monitor_check(s, session_id="s1", force_vision=True)
    v_cool = monitor.record_verdict(s, verdict="fail_moderate", confidence=0.85, tier=2, failure_modes=["corner_warp"], session_id="s1")
    assert v_cool["action"] == "warn_user"  # downgraded during post-resume cooldown!

    # Terminal FINISH restores chamber light back OFF!
    live_state.update({"state": "FINISH", "is_actively_printing": False})
    chk_done = monitor.monitor_check(s, session_id="s1")
    assert chk_done["decision"] == "stop_monitoring"
    assert light_calls == [True, False]


def test_monitor_debounce_and_two_strike_moderate_escalation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    s = _settings(tmp_path)
    live_state: dict[str, Any] = {
        "state": "RUNNING",
        "stg_cur": 0,
        "stage_name": "printing",
        "is_actively_printing": True,
        "is_prep": False,
        "is_filament_swap": False,
        "pause_kind": None,
        "job": "part",
        "progress_percent": 50,
        "remaining_minutes": 30,
        "layer_num": 20,
        "total_layer_num": 50,
        "layer": "20/50",
        "nozzle_temp": 220.0,
        "nozzle_target": 220.0,
        "bed_temp": 60.0,
        "bed_target": 60.0,
        "fans_commanded_pct": {"part": 100, "aux": 0, "chamber": 0},
        "chamber_light": "on",
        "print_error": 0,
        "hms_errors": [],
        "hms_codes": [],
        "ts": time.time(),
    }
    monkeypatch.setattr(bambu_lan, "get_monitor_telemetry", lambda _s: dict(live_state))
    monkeypatch.setattr(
        bambu_cam,
        "capture_to_files",
        lambda _s, out_dir, prefix="snap", count=1, **kw: [
            {"path": str((out_dir / f"{prefix}.jpg").resolve()), "bytes": len(MINIMAL_JPEG), "captured_at": time.time()}
            for _ in [out_dir.mkdir(parents=True, exist_ok=True), (out_dir / f"{prefix}.jpg").write_bytes(MINIMAL_JPEG)][:1]
        ],
    )

    monitor.start_monitor(s, auto_pause=True, light_policy="manual", session_id="s2")
    chk1 = monitor.monitor_check(s, session_id="s2", force_vision=True)
    assert chk1["decision"] == "inspect_tier2"

    # Immediate duplicate wakeup within 10s must debounce cleanly!
    chk_dup = monitor.monitor_check(s, session_id="s2")
    assert chk_dup.get("debounced") is True
    assert chk_dup["decision"] == "sleep"

    # Strike 1 moderate -> recheck_soon (never pauses on Strike 1!)
    v1 = monitor.record_verdict(s, verdict="fail_moderate", confidence=0.85, tier=2, failure_modes=["overhang_curl"], session_id="s2")
    assert v1["action"] == "recheck_soon"
    assert v1["suspect_strikes"] == 1

    # Bypass debounce for Strike 2 check -> routes straight to inspect_tier3!
    monkeypatch.setattr(monitor, "DEBOUNCE_WINDOW_S", 0.0)
    chk2 = monitor.monitor_check(s, session_id="s2")
    assert chk2["decision"] == "inspect_tier3"

    # Strike 2 Tier-3 confirmed >= 0.80 -> auto_pause!
    v2 = monitor.record_verdict(s, verdict="fail_moderate", confidence=0.84, tier=3, failure_modes=["overhang_curl"], session_id="s2")
    assert v2["action"] == "auto_pause"


def test_cv_graceful_fallback_and_optional_pillow_pipeline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raw = tmp_path / "frame.jpg"
    raw.write_bytes(MINIMAL_JPEG)

    # Test graceful fallback when optional CV deps are missing
    monkeypatch.setattr(monitor_cv, "HAS_CV", False)
    res_no_cv = monitor_cv.analyze_frame(raw)
    assert res_no_cv["cv_available"] is False
    assert res_no_cv["usable"] is True
    sheet_fallback = monitor_cv.build_contact_sheet(tmp_path / "sheet.jpg", raw)
    assert Path(sheet_fallback) == raw.resolve()

    # If Pillow + numpy ARE installed, test real dark-frame, edge-surge & 4-panel contact sheet!
    monkeypatch.undo()
    if not monitor_cv.HAS_CV:
        return
    import numpy as np
    from PIL import Image

    dark_p = tmp_path / "dark.jpg"
    Image.fromarray(np.full((720, 1280, 3), 8, dtype=np.uint8)).save(dark_p)
    assert monitor_cv.analyze_frame(dark_p)["dark_frame"] is True

    # Smooth clean frame vs sudden high-frequency spaghetti noise inside ROI
    clean_arr = np.full((720, 1280, 3), 110, dtype=np.uint8)
    clean_p = tmp_path / "clean.jpg"
    Image.fromarray(clean_arr).save(clean_p)

    rng = np.random.default_rng(42)
    chaos_arr = clean_arr.copy()
    chaos_arr[250:550, 300:950] = rng.integers(20, 240, size=(300, 650, 3), dtype=np.uint8)
    chaos_p = tmp_path / "chaos.jpg"
    Image.fromarray(chaos_arr).save(chaos_p)

    cv_res = monitor_cv.analyze_frame(chaos_p, prev_clean_path=clean_p)
    assert cv_res["dark_frame"] is False
    assert cv_res["trigger_triage"] is True
    assert cv_res["anomaly_score"] > 0.5

    sheet_path = Path(monitor_cv.build_contact_sheet(
        tmp_path / "sheet_4panel.jpg",
        chaos_p,
        prev_clean_path=clean_p,
        ref_path=clean_p,
        hud_text="L12/100 (CRUISE) | PETG | N:240/240C",
    ))
    assert sheet_path.is_file()
    with Image.open(sheet_path) as sheet_im:
        assert sheet_im.size == (1024, 576)


def test_mcp_server_registers_monitor_tools_and_enforces_stop_guardrail() -> None:
    tools = asyncio.run(server.mcp.list_tools())
    names = {t.name for t in tools}
    for expected in (
        "capture_snapshot",
        "set_chamber_light",
        "start_print_monitor",
        "monitor_check",
        "record_monitor_verdict",
        "acknowledge_monitor_issue",
        "stop_print_monitor",
    ):
        assert expected in names

    with pytest.raises(PermissionError, match="Confirm with the user"):
        server.stop_print(user_confirmed=False)


def test_monitor_finishing_phase_acknowledge_issue_and_telemetry_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = _settings(tmp_path)
    live_state: dict[str, Any] = {
        "state": "RUNNING",
        "stg_cur": 0,
        "stage_name": "printing",
        "is_actively_printing": True,
        "is_prep": False,
        "is_filament_swap": False,
        "pause_kind": None,
        "job": "flange",
        "progress_percent": 15,
        "remaining_minutes": 100,
        "layer_num": 5,
        "total_layer_num": 50,
        "layer": "5/50",
        "nozzle_temp": 250.0,
        "nozzle_target": 250.0,
        "bed_temp": 80.0,
        "bed_target": 80.0,
        "fans_commanded_pct": {"part": 47, "aux": 0, "chamber": 73},
        "chamber_light": "on",
        "print_error": 0,
        "hms_errors": [],
        "hms_codes": [],
        "ts": time.time(),
    }
    telemetry_calls = 0

    def fake_telemetry(_s):
        nonlocal telemetry_calls
        telemetry_calls += 1
        return dict(live_state)

    monkeypatch.setattr(bambu_lan, "get_monitor_telemetry", fake_telemetry)
    monkeypatch.setattr(
        bambu_cam,
        "capture_to_files",
        lambda _s, out_dir, prefix="snap", count=1, **kw: [
            {"path": str((out_dir / f"{prefix}.jpg").resolve()), "bytes": len(MINIMAL_JPEG), "captured_at": time.time()}
            for _ in [out_dir.mkdir(parents=True, exist_ok=True), (out_dir / f"{prefix}.jpg").write_bytes(MINIMAL_JPEG)][:1]
        ],
    )
    monkeypatch.setattr(monitor, "DEBOUNCE_WINDOW_S", 0.0)

    monitor.start_monitor(
        s,
        auto_pause=True,
        light_policy="manual",
        known_issues=["  ", "Known corner seam"],
        session_id="s_fin",
    )
    chk = monitor.monitor_check(s, session_id="s_fin", force_vision=True)
    assert chk["decision"] == "inspect_tier2"
    assert "Known corner seam" in chk["inspector_context"]

    # record_verdict within 60s should reuse the fresh telemetry snapshot (no extra MQTT call).
    calls_before_verdict = telemetry_calls
    v1 = monitor.record_verdict(
        s, verdict="fail_moderate", confidence=0.85, tier=2, failure_modes=["surface_roughness"], session_id="s_fin"
    )
    assert telemetry_calls == calls_before_verdict
    assert v1["phase"] == "SUSPECT"
    assert v1["suspect_strikes"] == 1

    # Reject empty/whitespace note; clear_strikes=False must preserve SUSPECT phase & strikes.
    with pytest.raises(ValueError, match="non-empty"):
        monitor.acknowledge_issue(s, "   ", session_id="s_fin")
    ack_keep = monitor.acknowledge_issue(s, "Minor edge fuzz", session_id="s_fin", clear_strikes=False)
    assert ack_keep["phase"] == "SUSPECT"
    assert ack_keep["suspect_strikes"] == 1

    # Acknowledge with clear_strikes=True -> clears strikes, exits SUSPECT, injects into future inspector_context!
    ack = monitor.acknowledge_issue(s, "Approved front-edge L1 ripple between slots", session_id="s_fin")
    assert ack["suspect_strikes"] == 0
    assert ack["phase"] == "CRUISE"
    assert "Approved front-edge L1 ripple between slots" in ack["known_issues"]

    chk_after_ack = monitor.monitor_check(s, session_id="s_fin", force_vision=True)
    assert "Approved front-edge L1 ripple between slots" in chk_after_ack["inspector_context"]

    # Stale telemetry cache (> TELEMETRY_REUSE_WINDOW_S) forces a fresh MQTT fetch in record_verdict.
    sdir, st, _ = monitor._load_session(s, "s_fin")
    st["last_telemetry_ts"] = time.time() - (monitor.TELEMETRY_REUSE_WINDOW_S + 5.0)
    monitor._save_state(sdir, st)
    calls_before_stale = telemetry_calls
    monitor.record_verdict(s, verdict="ok", confidence=0.95, tier=2, session_id="s_fin")
    assert telemetry_calls == calls_before_stale + 1

    # Layer-1 acknowledge_issue must return FIRST_LAYER (not EARLY_STABILIZATION).
    live_state.update({"layer_num": 1, "layer": "1/50"})
    monitor.monitor_check(s, session_id="s_fin", force_vision=True)
    monitor.record_verdict(s, verdict="suspect", confidence=0.7, tier=2, session_id="s_fin")
    ack_l1 = monitor.acknowledge_issue(s, "Minor L1 skirt wisp", session_id="s_fin", clear_strikes=True)
    assert ack_l1["phase"] == "FIRST_LAYER"

    # End G-code fallback branch (prog >= 98 & nozzle off even if layer_num < total_layers) -> FINISHING!
    live_state.update({
        "stg_cur": 255,
        "stage_name": "idle",
        "is_actively_printing": False,
        "layer_num": 49,
        "layer": "49/50",
        "progress_percent": 99,
        "remaining_minutes": 0,
        "nozzle_target": 0.0,
        "bed_target": 0.0,
    })
    chk_fin = monitor.monitor_check(s, session_id="s_fin")
    assert chk_fin["decision"] == "sleep"
    assert chk_fin["phase"] == "FINISHING"
    assert "End G-code" in chk_fin["reason"]

    # FINISHING stays sticky even if firmware resets layer_num=0 and progress=0 before FINISH.
    live_state.update({"layer_num": 0, "progress_percent": 0})
    chk_fin_sticky = monitor.monitor_check(s, session_id="s_fin")
    assert chk_fin_sticky["phase"] == "FINISHING"


def test_critical_layer_clustering_and_cv_delta_layer_relaxation(tmp_path: Path) -> None:
    # Overhang clusters within gap=5 coalesce into one checkpoint without chaining infinitely.
    assert monitor_profile._cluster_critical_layers([15, 21, 56, 59, 61, 81]) == [15, 21, 56, 81]
    assert monitor_profile._cluster_critical_layers([15, 21, 56, 59, 62, 81]) == [15, 21, 56, 62, 81]

    if not monitor_cv.HAS_CV:
        return
    import numpy as np
    from PIL import Image

    # Smooth structural shift (gradual Z growth, zero edge surge) with norm_mad in [0.50, 0.70):
    # must trigger triage at delta_layers=2, and stay below relaxed threshold at delta_layers=30.
    base = np.full((720, 1280, 3), 100, dtype=np.uint8)
    base[420:670, 100:1180] = 160
    shifted = np.full((720, 1280, 3), 100, dtype=np.uint8)
    shifted[350:600, 100:1180] = 160  # smooth vertical shift with norm_mad in [0.50, 0.66)

    p_prev = tmp_path / "prev.jpg"
    p_cur = tmp_path / "cur.jpg"
    Image.fromarray(base).save(p_prev)
    Image.fromarray(shifted).save(p_cur)

    res_short = monitor_cv.analyze_frame(p_cur, prev_clean_path=p_prev, delta_layers=2)
    res_long = monitor_cv.analyze_frame(p_cur, prev_clean_path=p_prev, delta_layers=30)
    assert res_short["norm_mad"] == res_long["norm_mad"]
    assert 0.50 <= res_short["norm_mad"] < 0.70
    assert res_short["trigger_triage"] is True
    assert res_long["trigger_triage"] is False
    assert res_long["anomaly_score"] < res_short["anomaly_score"]

    # High-frequency spaghetti noise must STILL trigger triage even at delta_layers=30 (edge_thresh stays strict).
    rng = np.random.default_rng(7)
    spaghetti = base.copy()
    spaghetti[300:600, 250:1000] = rng.integers(20, 240, size=(300, 750, 3), dtype=np.uint8)
    p_spag = tmp_path / "spaghetti.jpg"
    Image.fromarray(spaghetti).save(p_spag)
    res_spag = monitor_cv.analyze_frame(p_spag, prev_clean_path=p_prev, delta_layers=30)
    assert res_spag["trigger_triage"] is True
    assert any(r.startswith("edge_surge:") for r in res_spag["reasons"])
