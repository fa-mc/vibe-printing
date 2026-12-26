"""Comprehensive unit & integration tests for Phase 1 Filament Inventory & Health."""

from __future__ import annotations

import asyncio
import json
import math
import re
import struct
import subprocess
import sys
import threading
import urllib.error
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from vibe_printing import (
    advisor,
    bambu_cam,
    bambu_connect,
    bambu_lan,
    cli,
    inventory,
    monitor,
    monitor_profile,
    server,
    slicer,
    spoolman,
)
from vibe_printing.config import Settings, load_settings


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _settings(tmp_path: Path, *, spoolman_url: str = "", printer_serial: str = "01P00A000000001") -> Settings:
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
        printer_serial=printer_serial,
        access_code="12345678",
        spoolman_url=spoolman_url,
    )


def _write_box_stl(path: Path, sx: float = 40.0, sy: float = 40.0, sz: float = 20.0) -> Path:
    """Write a tiny valid binary STL box resting on Z=0."""
    x0, x1 = 0.0, sx
    y0, y1 = 0.0, sy
    z0, z1 = 0.0, sz
    v = [
        (x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
        (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1),
    ]
    tris = [
        (0, 2, 1), (0, 3, 2),
        (4, 5, 6), (4, 6, 7),
        (0, 1, 5), (0, 5, 4),
        (2, 3, 7), (2, 7, 6),
        (0, 4, 7), (0, 7, 3),
        (1, 2, 6), (1, 6, 5),
    ]
    out = bytearray(b"test box".ljust(80, b"\0"))
    out += struct.pack("<I", len(tris))
    for a, b, c in tris:
        out += struct.pack("<12fH", 0.0, 0.0, 0.0, *v[a], *v[b], *v[c], 0)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(out))
    return path


def _make_gcode_3mf(
    path: Path,
    *,
    gcode: str,
    slice_info_xml: str | None = None,
    plate_json: dict[str, Any] | None = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Metadata/plate_1.gcode", gcode)
        if slice_info_xml is not None:
            zf.writestr("Metadata/slice_info.config", slice_info_xml)
        if plate_json is not None:
            zf.writestr("Metadata/plate_1.json", json.dumps(plate_json))
    return path


def _sample_single_3mf(
    path: Path,
    *,
    used_g: float = 42.5,
    filament_type: str = "PETG",
    filament_preset: str = "PolyLite PETG - Blue",
    flushed_g: float = 0.0,
) -> Path:
    gcode = "\n".join([
        "M83",
        f"; filament_type = {filament_type}",
        f'; filament_settings_id = "{filament_preset}"',
        "; curr_bed_type = Textured PEI Plate",
        "; nozzle_temperature = 250",
        "; total estimated time: 1h 20m",
        "; total layer number: 50",
        f"; total flush weight [g] : {flushed_g}" if flushed_g else "",
        "; CHANGE_LAYER",
        "; Z_HEIGHT: 0.2",
        "G1 X10 Y10 E1.0 F1200",
    ])
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<config><plate>"
        '<metadata key="index" value="1"/>'
        f'<metadata key="prediction" value="4800"/>'
        f'<metadata key="weight" value="{used_g}"/>'
        f'<filament id="1" type="{filament_type}" color="#1B5EBF" used_g="{used_g}" used_for_object="true"/>'
        "</plate></config>"
    )
    return _make_gcode_3mf(path, gcode=gcode, slice_info_xml=xml)


# ---------------------------------------------------------------------------
# Group 1: Settings & Isolation
# ---------------------------------------------------------------------------


def test_settings_backward_compat_and_data_dir_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Direct Settings(...) constructor without Phase 1 fields still populates defaults via __post_init__.
    legacy = Settings(
        workspace_root=tmp_path,
        presets_dir=tmp_path / "profiles",
        output_dir=tmp_path / ".runtime" / "out",
        orca_datadir=tmp_path / ".runtime" / "orca_datadir",
        orca_exe=None,
        orca_profiles_dir=None,
        bambu_exe=None,
        bambu_system_dir=None,
        bambu_resources_dir=None,
    )
    assert legacy.data_dir == tmp_path
    assert legacy.inventory_path == tmp_path / "inventory" / "spools.json"
    assert legacy.spoolman_url == ""

    # Clear env vars that might interfere.
    for key in (
        "VIBE_PRINTING_DATA_DIR",
        "VIBE_PRINT_DATA_DIR",
        "VIBE_PRINTING_PRESETS_DIR",
        "VIBE_PRINT_PRESETS_DIR",
        "VIBE_PRINTING_INVENTORY_PATH",
        "VIBE_PRINT_INVENTORY_PATH",
        "VIBE_PRINTING_ENV",
        "VIBE_PRINT_ENV",
        "SPOOLMAN_URL",
        "BAMBU_PRINTER_IP",
    ):
        monkeypatch.delenv(key, raising=False)

    # Create a poisoned CWD .env that MUST NOT leak when explicit workspace_root is passed.
    cwd_dir = tmp_path / "cwd_poison"
    cwd_dir.mkdir()
    (cwd_dir / ".env").write_text(
        "SPOOLMAN_URL=http://poison.local:9999\nBAMBU_PRINTER_IP=10.99.99.99\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(cwd_dir)

    ws = tmp_path / "ws"
    (ws / "presets").mkdir(parents=True)
    s_iso = load_settings(ws)
    assert s_iso.spoolman_url == ""
    assert s_iso.printer_ip == ""
    assert s_iso.inventory_path == (ws / "inventory" / "spools.json").resolve()

    # VIBE_PRINTING_DATA_DIR precedence: presets_dir stays under data_dir (never silently falls back to ws/presets).
    data_dir = tmp_path / "user_data"
    data_dir.mkdir()
    monkeypatch.setenv("VIBE_PRINTING_DATA_DIR", str(data_dir))
    s_data = load_settings(ws)
    assert s_data.data_dir == data_dir.resolve()
    assert s_data.presets_dir == (data_dir / "profiles").resolve()
    assert s_data.inventory_path == (data_dir / "inventory" / "spools.json").resolve()


# ---------------------------------------------------------------------------
# Group 2: CRUD, Locking & Weigh-In
# ---------------------------------------------------------------------------


def test_crud_zero_side_effect_weigh_in_overfill_locking_and_usage(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    inv_file = s.inventory_path
    assert inv_file is not None

    # Zero side effect on missing spools.json for read-only operations.
    assert inventory.list_spools(s) == []
    assert advisor.evaluate_inventory_advisories(s, filament_name="PolyLite PETG") == []
    sync_empty = inventory.sync_ams_spools(s, ams_rows=[])
    assert sync_empty["persisted"] is False
    assert not inv_file.exists()
    assert not inv_file.parent.exists()

    # Weigh-in validation errors.
    with pytest.raises(ValueError, match="not both"):
        inventory.add_spool(s, name="Bad", material_type="PETG", remaining_g=500.0, gross_weight_g=640.0, empty_spool_weight_g=140.0)
    with pytest.raises(ValueError, match="empty_spool_weight_g"):
        inventory.add_spool(s, name="Bad2", material_type="PETG", gross_weight_g=640.0)

    # Add with scale weigh-in, overfill > initial_weight_g allowed, color & all-zero RFID normalized.
    r1 = inventory.add_spool(
        s,
        name="PolyLite PETG Blue",
        brand="Polymaker",
        material_type="PETG",
        color_name="Blue",
        color_hex="1b5ebfff",
        initial_weight_g=1000.0,
        empty_spool_weight_g=140.0,
        gross_weight_g=1155.0,  # 1015g net overfill!
        rfid_uid="00000000000000000000000000000000",
        filament_preset="PolyLite PETG - Blue",
    )
    sp1 = r1["spool"]
    assert sp1["spool_id"] == "polymaker-petg-blue-01"
    assert sp1["remaining_g"] == 1015.0
    assert sp1["color_hex"] == "#1B5EBF"
    assert sp1["rfid_uid"] is None
    assert sp1["usage_log"][0]["source"] == "weigh_in"

    # Unique auto-incrementing slug for second identical spool.
    r2 = inventory.add_spool(
        s,
        name="PolyLite PETG Blue #2",
        brand="Polymaker",
        material_type="PETG",
        color_name="Blue",
    )
    assert r2["spool_id"] == "polymaker-petg-blue-02"
    with pytest.raises(ValueError, match="already exists"):
        inventory.add_spool(s, name="Dup", material_type="PLA", spool_id="polymaker-petg-blue-01")

    # Verify sort_keys=True diff-friendly JSON output.
    raw_text = inv_file.read_text(encoding="utf-8")
    parsed = json.loads(raw_text)
    assert raw_text == json.dumps(parsed, indent=2, sort_keys=True) + "\n"

    # Usage validation: reject <=0, NaN, inf.
    for bad_g in (0.0, -5.0, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            inventory.record_spool_usage(s, sp1["spool_id"], bad_g)

    # Idempotent job_id deduction & auto-empty at 0g + restore to active on remaining_g > 0.
    u1 = inventory.record_spool_usage(s, sp1["spool_id"], 500.0, job_name="partA", job_id="job-1")
    assert u1["deduplicated"] is False
    assert u1["remaining_g"] == 515.0
    u1_dup = inventory.record_spool_usage(s, sp1["spool_id"], 500.0, job_name="partA", job_id="job-1")
    assert u1_dup["deduplicated"] is True
    assert u1_dup["remaining_g"] == 515.0

    u_empty = inventory.record_spool_usage(s, sp1["spool_id"], 600.0, job_id="job-2")
    assert u_empty["remaining_g"] == 0.0
    assert u_empty["status"] == "empty"

    restored = inventory.update_spool(s, sp1["spool_id"], gross_weight_g=390.0)
    assert restored["spool"]["remaining_g"] == 250.0
    assert restored["spool"]["status"] == "active"

    # Naive UTC coercion & negative elapsed clamp.
    t_future = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
    t_earlier = datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc)
    assert inventory._parse_utc("2026-12-26T12:00:00") == t_future
    assert inventory._elapsed_hours(t_future, t_earlier) == 0.0

    # Concurrent threads recording usage safely under _inventory_lock without losing updates.
    r_conc = inventory.add_spool(s, name="Concurrent PLA", material_type="PLA", initial_weight_g=1000.0, remaining_g=1000.0)
    cid = r_conc["spool_id"]
    errs: list[Exception] = []

    def worker(i: int) -> None:
        try:
            inventory.record_spool_usage(s, cid, 10.0, job_id=f"c-{i}")
        except Exception as exc:  # noqa: BLE001
            errs.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)
    assert not errs
    assert inventory.get_spool(s, cid)["remaining_g"] == 900.0

    # Bounded 200-entry usage_log preserves job_id entries when pruning manual entries.
    sp_prune = {"usage_log": [{"job_id": "keep-me", "grams_used": 1.0, "source": "monitor_finish"}]}
    for i in range(210):
        inventory._append_usage_entry(sp_prune, {"job_id": None, "grams_used": 1.0, "source": "manual", "seq": i})
    assert len(sp_prune["usage_log"]) == inventory.MAX_USAGE_LOG_ENTRIES
    assert any(e.get("job_id") == "keep-me" for e in sp_prune["usage_log"])

    # Schema file parses as valid draft 2020-12 JSON Schema with required Phase 1 extensions.
    schema_path = Path(__file__).resolve().parents[1] / "schemas" / "spools.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    spool_props = schema["$defs"]["spool"]["properties"]
    assert spool_props["calibration"]["properties"]["by_nozzle"]["additionalProperties"] is True
    assert "lot_number" in spool_props
    assert "printer_id" in spool_props["location"]["properties"]
    for m_key in ("accumulated_exposure_ratio", "last_state_change_at", "last_observed_temp_c", "last_observed_source"):
        assert m_key in spool_props["moisture"]["properties"]
    for e_key in ("spoolman_id", "spoolman_last_synced_remaining_g"):
        assert e_key in spool_props["external_refs"]["properties"]


# ---------------------------------------------------------------------------
# Group 3: AMS Binding, summarize_ams & Two-Pass sync_ams_spools
# ---------------------------------------------------------------------------


def test_ams_binding_displacement_summarize_and_two_pass_sync(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    t0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(hours=36)  # 36h out of 72h PETG ambient = 0.50 banked ratio

    # Test null-safe bambu_lan.summarize_ams with ams=None, stringified numbers, and AMS HT unit_id >= 128.
    assert bambu_lan.summarize_ams({"print": {"ams": None}}) == []
    ht_state = {
        "print": {
            "task_id": "987654",
            "subtask_id": "111222",
            "gcode_state": "IDLE",
            "ams": {
                "ams": [
                    {
                        "id": "0",
                        "humidity": "5",
                        "humidity_raw": "18",
                        "temp": "26.5",
                        "dry_time": "0",
                        "tray": [
                            {
                                "id": "0",
                                "tray_type": "PETG",
                                "tray_sub_brands": "Bambu PETG HF",
                                "tray_color": "1B5EBFFF",
                                "remain": -1,
                                "tray_uuid": "00000000000000000000000000000000",
                                "tray_weight": "1000",
                                "tray_diameter": "1.75",
                            }
                        ],
                    },
                    {
                        "id": "128",
                        "humidity": "4",
                        "humidity_raw": "22",
                        "temp": "30.0",
                        "tray": [
                            {
                                "id": "0",
                                "tray_type": "PA-CF",
                                "tray_sub_brands": "PAHT-CF",
                                "tray_color": "000000FF",
                                "remain": "80",
                                "tray_uuid": "AABBCCDD11223344",
                                "tray_weight": "",
                                "tray_diameter": "0.0",
                            }
                        ],
                    },
                ]
            },
            "vt_tray": {"tray_type": "TPU", "tray_sub_brands": "TPU 95A", "tray_color": "FF0000FF"},
        }
    }
    rows = bambu_lan.summarize_ams(ht_state)
    assert len(rows) == 3
    assert set(rows[0].keys()) == set(rows[1].keys()) == set(rows[2].keys())
    assert rows[0]["ams_unit"] == 1 and rows[0]["tray_index"] == 0 and rows[0]["tray_uuid"] is None
    assert rows[0]["ams_humidity_index"] == 5 and rows[0]["ams_humidity_rh_pct"] == 18.0
    assert rows[1]["ams_unit"] is None and rows[1]["tray_index"] == 128 and rows[1]["tray_uuid"] == "AABBCCDD11223344"
    assert rows[1]["tray_weight_g"] is None and rows[1]["tray_diameter_mm"] is None
    assert rows[2]["slot"] == "external" and rows[2]["tray_index"] == 254

    telem = bambu_lan.summarize_monitor_telemetry(ht_state, s)
    assert telem["task_id"] == "987654"
    assert telem["subtask_id"] == "111222"

    # Add sealed spool -> loading into AMS auto-sets opened_at; binding another spool displaces first & banks exposure.
    sealed = inventory.add_spool(s, name="Sealed PETG", material_type="PETG", storage_env="sealed", now=t0)
    assert sealed["spool"]["moisture"]["opened_at"] is None
    bound1 = inventory.update_spool(s, sealed["spool_id"], ams_slot=1, ams_unit=1, now=t0)
    assert bound1["spool"]["moisture"]["opened_at"] is not None
    assert bound1["spool"]["location"]["tray_index"] == 0
    assert bound1["spool"]["moisture"]["storage_env"] == "ams"

    # Bind second spool to same AMS 1 Slot 1 at t1 -> displaces first to shelf/ambient with banked exposure!
    sp2 = inventory.add_spool(s, name="PLA White", material_type="PLA", ams_slot=1, ams_unit=1, rfid_uid="RFID-AAA", now=t1)
    assert sp2["displaced_spool_id"] == sealed["spool_id"]
    old_sp = inventory.get_spool(s, sealed["spool_id"])
    assert old_sp["location"]["kind"] == "shelf"
    assert old_sp["location"]["tray_index"] is None
    assert old_sp["moisture"]["storage_env"] == "ambient"
    assert old_sp["moisture"]["accumulated_exposure_ratio"] > 0.0

    # Add second RFID spool on slot 2 and a non-RFID PETG spool on slot 3, plus a spool on slot 4.
    sp3 = inventory.add_spool(s, name="RFID PETG", material_type="PETG", ams_slot=2, ams_unit=1, rfid_uid="RFID-BBB", remaining_g=900.0, now=t1)
    sp4 = inventory.add_spool(s, name="Slot3 PETG", material_type="PETG", ams_slot=3, ams_unit=1, remaining_g=700.0, now=t1)
    sp5 = inventory.add_spool(s, name="Slot4 PLA", material_type="PLA", ams_slot=4, ams_unit=1, remaining_g=800.0, now=t1)

    # Two-pass sync:
    # - RFID-AAA & RFID-BBB swapped slots (slot 1 <-> slot 2) -> NO false mismatch or displacement!
    # - Slot 3 reports PLA while tracked spool is PETG -> mismatched_trays, NOT clobbered!
    # - Slot 4 is empty -> reported in empty_bound_slots (not unbound when unbind_empty=False).
    # - External slot (254) has untracked TPU -> reported in untracked_trays.
    # - RFID-BBB reports remain=-1 -> remaining_g untouched!
    ams_payload = [
        {"ams_unit": 1, "slot": 1, "tray_index": 0, "type": "PETG", "name": "Bambu PETG", "color": "1B5EBFFF",
         "remain_percent": -1, "tray_uuid": "RFID-BBB", "tray_weight_g": 1000.0, "tray_diameter_mm": 1.75,
         "ams_humidity_index": 5, "ams_humidity_rh_pct": 18.0, "ams_temp_c": 26.0, "ams_dry_time_min": 0},
        {"ams_unit": 1, "slot": 2, "tray_index": 1, "type": "PLA", "name": "Bambu PLA", "color": "FFFFFFFF",
         "remain_percent": 65, "tray_uuid": "RFID-AAA", "tray_weight_g": 1000.0, "tray_diameter_mm": 1.75,
         "ams_humidity_index": 5, "ams_humidity_rh_pct": 18.0, "ams_temp_c": 26.0, "ams_dry_time_min": 0},
        {"ams_unit": 1, "slot": 3, "tray_index": 2, "type": "PLA", "name": "Wrong Mat", "color": "FF0000FF",
         "remain_percent": -1, "tray_uuid": None, "tray_weight_g": None, "tray_diameter_mm": None,
         "ams_humidity_index": 5, "ams_humidity_rh_pct": 18.0, "ams_temp_c": 26.0, "ams_dry_time_min": 0},
        {"ams_unit": 1, "slot": 4, "tray_index": 3, "type": "(empty)", "name": "", "color": "",
         "remain_percent": None, "tray_uuid": None, "tray_weight_g": None, "tray_diameter_mm": None,
         "ams_humidity_index": 5, "ams_humidity_rh_pct": 18.0, "ams_temp_c": 26.0, "ams_dry_time_min": 0},
        {"ams_unit": None, "slot": "external", "tray_index": 254, "type": "TPU", "name": "TPU 95A", "color": "00FF00FF",
         "remain_percent": None, "tray_uuid": None, "tray_weight_g": None, "tray_diameter_mm": None,
         "ams_humidity_index": None, "ams_humidity_rh_pct": None, "ams_temp_c": None, "ams_dry_time_min": None},
    ]

    sync1 = inventory.sync_ams_spools(s, sync_remain=True, unbind_empty=False, ams_rows=ams_payload, now=t1 + timedelta(hours=1))
    assert sync1["persisted"] is True
    assert len(sync1["moved_rfid_spools"]) == 2
    assert len(sync1["mismatched_trays"]) == 1 and sync1["mismatched_trays"][0]["spool_id"] == sp4["spool_id"]
    assert len(sync1["empty_bound_slots"]) == 1 and sync1["empty_bound_slots"][0]["unbound"] is False
    assert len(sync1["untracked_trays"]) == 1 and sync1["untracked_trays"][0]["tray_index"] == 254
    # RFID-BBB had remain=-1 so 900g stays untouched; RFID-AAA had remain=65 with sync_remain=True -> 650g.
    assert inventory.get_spool(s, sp3["spool_id"])["remaining_g"] == 900.0
    assert inventory.get_spool(s, sp3["spool_id"])["location"]["tray_index"] == 0
    assert inventory.get_spool(s, sp2["spool_id"])["remaining_g"] == 650.0
    assert inventory.get_spool(s, sp2["spool_id"])["location"]["tray_index"] == 1
    assert inventory.get_spool(s, sp4["spool_id"])["material_family"] == "PETG"  # not clobbered!

    # No-op write skipping: 20 minutes later with 19.0% RH (delta 1% < 2%, same index 5) -> persisted=False!
    ams_noisy = json.loads(json.dumps(ams_payload))
    for row in ams_noisy[:4]:
        row["ams_humidity_rh_pct"] = 19.0
    sync2 = inventory.sync_ams_spools(s, sync_remain=False, unbind_empty=False, ams_rows=ams_noisy, now=t1 + timedelta(hours=1, minutes=20))
    assert sync2["persisted"] is False

    # unbind_empty=True unbinds slot 4 spool to shelf/ambient.
    sync3 = inventory.sync_ams_spools(s, unbind_empty=True, ams_rows=ams_noisy, now=t1 + timedelta(hours=1, minutes=25))
    assert sync3["persisted"] is True
    assert sync3["empty_bound_slots"][0]["unbound"] is True
    assert inventory.get_spool(s, sp5["spool_id"])["location"]["kind"] == "shelf"


# ---------------------------------------------------------------------------
# Group 4: Exposure-Banking Moisture Model & Advisories
# ---------------------------------------------------------------------------


def test_exposure_banking_moisture_model_and_advisories(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = _settings(tmp_path)
    t0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)

    # PVA / BVOH mapping before PA; PA-CF still maps to NYLON.
    assert advisor.normalize_material_family("PVA") == "PVA"
    assert advisor.normalize_material_family("BVOH Support") == "PVA"
    assert advisor.normalize_material_family("PA-CF") == "NYLON"

    # Sealed spool stays dry even after 1000 hours.
    sealed = inventory.add_spool(s, name="Sealed PA", material_type="PA-CF", storage_env="sealed", now=t0)
    h_sealed = inventory.evaluate_spool_health(sealed["spool"], now=t0 + timedelta(hours=1000))
    assert h_sealed["status"] == "dry"
    assert h_sealed["exposure_ratio"] == 0.0

    # Wet shelf PETG (120h ambient => 120/72 = 1.667 => "wet") moved into dry AMS does NOT magically dry!
    petg = inventory.add_spool(s, name="Shelf PETG", material_type="PETG", storage_env="ambient", now=t0)
    t_wet = t0 + timedelta(hours=120)
    assert inventory.evaluate_spool_health(petg["spool"], now=t_wet)["status"] == "wet"

    moved = inventory.update_spool(s, petg["spool_id"], ams_slot=1, ams_unit=1, now=t_wet)
    assert moved["spool"]["moisture"]["accumulated_exposure_ratio"] >= 1.6
    # Even after syncing a dry AMS (15% RH, index 5), it STILL stays wet until dried!
    inventory.sync_ams_spools(
        s,
        ams_rows=[{
            "ams_unit": 1, "slot": 1, "tray_index": 0, "type": "PETG", "name": "PETG", "color": "1B5EBFFF",
            "remain_percent": -1, "tray_uuid": None, "tray_weight_g": None, "tray_diameter_mm": None,
            "ams_humidity_index": 5, "ams_humidity_rh_pct": 15.0, "ams_temp_c": 25.0, "ams_dry_time_min": 0,
        }],
        now=t_wet + timedelta(hours=1),
    )
    still_wet = inventory.evaluate_spool_health(inventory.get_spool(s, petg["spool_id"]), now=t_wet + timedelta(hours=2))
    assert still_wet["status"] == "wet"

    # Only log_spool_drying resets accumulated_exposure_ratio to 0.0!
    dried = inventory.log_spool_drying(s, petg["spool_id"], temp_c=65, duration_h=6, now=t_wet + timedelta(hours=8))
    assert dried["spool"]["moisture"]["accumulated_exposure_ratio"] == 0.0
    assert dried["health"]["status"] == "dry"

    # AMS Lite uses ambient hours (72h for PETG) vs enclosed AMS dry hours (1080h).
    lite = inventory.add_spool(s, name="AMS Lite PETG", material_type="PETG", ams_slot=2, ams_unit=1, storage_env="ams_lite", now=t0)
    assert inventory.evaluate_spool_health(lite["spool"], now=t0 + timedelta(hours=80))["status"] == "dry_recommended"

    # Wet AMS index (1..2) triggers immediate wet-environment alert for hygroscopic filament!
    tpu = inventory.add_spool(s, name="AMS TPU", material_type="TPU", ams_slot=3, ams_unit=1, now=t0)
    inventory.sync_ams_spools(
        s,
        ams_rows=[{
            "ams_unit": 1, "slot": 3, "tray_index": 2, "type": "TPU", "name": "TPU", "color": "FF0000FF",
            "remain_percent": -1, "tray_uuid": None, "tray_weight_g": None, "tray_diameter_mm": None,
            "ams_humidity_index": 1, "ams_humidity_rh_pct": 65.0, "ams_temp_c": 26.0, "ams_dry_time_min": 0,
        }],
        now=t0 + timedelta(hours=1),
    )
    h_tpu = inventory.evaluate_spool_health(inventory.get_spool(s, tpu["spool_id"]), now=t0 + timedelta(hours=2))
    assert h_tpu["wet_environment_alert"] is True
    assert h_tpu["status"] == "wet"

    # Duplicate loaded presets: wettest loaded spool wins in BOTH analyze_model and slice_model!
    preset_name = "Test PETG Preset"
    now_ref = datetime.now(timezone.utc)
    # Spool A: freshly dried, loaded in AMS slot 1.
    sp_a = inventory.add_spool(s, name="Dry Pair", material_type="PETG", filament_preset=preset_name, ams_slot=1, ams_unit=1, now=now_ref)
    # Spool B: wet (opened 200h ago on shelf, then loaded in AMS slot 2), shares same preset!
    sp_b = inventory.add_spool(s, name="Wet Pair", material_type="PETG", filament_preset=preset_name, storage_env="ambient", now=now_ref - timedelta(hours=200))
    inventory.update_spool(s, sp_b["spool_id"], ams_slot=2, ams_unit=1, now=now_ref - timedelta(hours=1))

    # Minimal system + user presets for analyze_model + slice_model.
    sys_dir = tmp_path / "orca_profiles" / "BBL"
    (sys_dir / "machine").mkdir(parents=True, exist_ok=True)
    (sys_dir / "process").mkdir(parents=True, exist_ok=True)
    (sys_dir / "filament").mkdir(parents=True, exist_ok=True)
    (sys_dir / "machine" / "TestMachine.json").write_text(
        json.dumps({"name": "TestMachine", "type": "machine", "instantiation": "true", "nozzle_diameter": ["0.4"]}),
        encoding="utf-8",
    )
    (sys_dir / "process" / "TestProc.json").write_text(
        json.dumps({"name": "TestProc", "type": "process", "instantiation": "true", "compatible_printers": ["TestMachine"]}),
        encoding="utf-8",
    )
    (s.presets_dir / "filament").mkdir(parents=True, exist_ok=True)
    (s.presets_dir / "filament" / f"{preset_name}.json").write_text(
        json.dumps({
            "name": preset_name,
            "type": "filament",
            "instantiation": "true",
            "filament_type": ["PETG"],
            "compatible_printers": ["TestMachine"],
        }),
        encoding="utf-8",
    )
    stl = _write_box_stl(tmp_path / "models" / "box.stl")
    s_with_sys = Settings(
        workspace_root=s.workspace_root,
        presets_dir=s.presets_dir,
        output_dir=s.output_dir,
        orca_datadir=s.orca_datadir,
        orca_exe=None,
        orca_profiles_dir=tmp_path / "orca_profiles",
        bambu_exe=None,
        bambu_system_dir=None,
        bambu_resources_dir=None,
        printer_serial=s.printer_serial,
        inventory_path=s.inventory_path,
    )

    rep = advisor.analyze_model(
        s_with_sys,
        model_path=str(stl),
        filament=preset_name,
        process="TestProc",
        machine="TestMachine",
    )
    moist_advs = [a for a in rep.advisories if a["id"] == "filament_moisture_risk"]
    assert len(moist_advs) == 1
    assert moist_advs[0]["category"] == "material"
    assert moist_advs[0]["severity"] == "warning"
    assert moist_advs[0]["evidence"]["spool_id"] == sp_b["spool_id"]
    assert moist_advs[0]["evidence"]["loaded_matching_count"] == 2

    # Also verify slice_model emits filament_moisture_risk (using a mocked Orca executable).
    fake_exe = tmp_path / "fake-orca.exe"
    fake_exe.write_bytes(b"")
    s_orca = Settings(
        workspace_root=s.workspace_root,
        presets_dir=s.presets_dir,
        output_dir=s.output_dir,
        orca_datadir=s.orca_datadir,
        orca_exe=fake_exe,
        orca_profiles_dir=tmp_path / "orca_profiles",
        bambu_exe=None,
        bambu_system_dir=None,
        bambu_resources_dir=None,
        printer_serial=s.printer_serial,
        inventory_path=s.inventory_path,
    )

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        out_dir = Path(cmd[cmd.index("--outputdir") + 1])
        out_name = cmd[cmd.index("--export-3mf") + 1]
        _sample_single_3mf(out_dir / out_name, used_g=25.0, filament_type="PETG", filament_preset=preset_name)

        class _Proc:
            returncode = 0
            stdout = ""
            stderr = ""

        return _Proc()

    monkeypatch.setattr(slicer.subprocess, "run", fake_run)
    slice_res = slicer.slice_model(
        s_orca,
        model_path=str(stl),
        filament=preset_name,
        process="TestProc",
        machine="TestMachine",
    )
    slice_moist = [a for a in slice_res.advisories if a["id"] == "filament_moisture_risk"]
    assert len(slice_moist) == 1
    assert slice_moist[0]["evidence"]["spool_id"] == sp_b["spool_id"]

    # PLA dry_recommended emits severity="info".
    pla_preset = "Test PLA Preset"
    inventory.add_spool(s, name="Old PLA", material_type="PLA", filament_preset=pla_preset, storage_env="ambient", now=now_ref - timedelta(hours=400))
    pla_advs = advisor.evaluate_inventory_advisories(s, filament_name=pla_preset, material_family="PLA", now=now_ref)
    assert len(pla_advs) == 1 and pla_advs[0].severity == "info"


# ---------------------------------------------------------------------------
# Group 5: Multi-Filament .gcode.3mf & Pre-Print Guard
# ---------------------------------------------------------------------------


def test_multi_filament_parsing_and_pre_print_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = _settings(tmp_path)

    # Multi-filament XML with unused slot (used_g=0) + flush weight subset that MUST NOT be double-counted.
    multi_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<config><plate>"
        '<metadata key="index" value="1"/>'
        '<metadata key="weight" value="65.0"/>'
        '<metadata key="flushed_weight" value="12.5"/>'
        '<filament id="1" type="PLA" color="#FFFFFF" used_g="40.0"/>'
        '<filament id="2" type="PLA" color="#000000" used_g="25.0"/>'
        '<filament id="3" type="PETG" color="#0000FF" used_g="0.0"/>'
        "</plate></config>"
    )
    multi_gcode = "\n".join([
        "; filament_type = PLA;PLA;PETG",
        '; filament_settings_id = "PLA White";"PLA Black";"PETG Blue"',
        "; total estimated time: 2h 0m",
    ])
    multi_3mf = _make_gcode_3mf(tmp_path / "multi.gcode.3mf", gcode=multi_gcode, slice_info_xml=multi_xml)
    msum = slicer.read_sliced_summary(str(multi_3mf))
    assert msum["filament_grams"] == 65.0  # NOT 77.5 (flush is informational subset!)
    assert msum["flushed_grams"] == 12.5
    assert msum["per_slot_grams"] == {1: 40.0, 2: 25.0}
    assert msum["is_multi_filament"] is True

    # G-code comma-separated fallback when slice_info.config is absent.
    fb_gcode = "\n".join([
        "; filament_type = PLA;PLA",
        "; filament used [g] = 12.5, 7.5",
        "; total filament weight [g] : 12.5, 7.5",
    ])
    fb_3mf = _make_gcode_3mf(tmp_path / "fallback.gcode.3mf", gcode=fb_gcode)
    fsum = slicer.read_sliced_summary(str(fb_3mf))
    assert fsum["filament_grams"] == 20.0
    assert fsum["per_slot_grams"] == {1: 12.5, 2: 7.5}
    assert fsum["is_multi_filament"] is True

    # Single-filament job needing 100g.
    job_3mf = _sample_single_3mf(tmp_path / "jobs" / "heavy.gcode.3mf", used_g=100.0, filament_type="PETG", filament_preset="PolyLite PETG - Blue")

    # Relative path resolution from workspace_root works.
    chk_empty = inventory.check_filament_for_job(s, "jobs/heavy.gcode.3mf")
    assert chk_empty["match_source"] is None
    assert chk_empty["required_g"] == 100.0
    assert chk_empty["buffered_required_g"] == 105.0

    # Preset-only low spool (NOT bound to AMS slot 1): start_print MUST NOT hard-block!
    shelf_low = inventory.add_spool(
        s,
        name="Shelf Low PETG",
        material_type="PETG",
        filament_preset="PolyLite PETG - Blue",
        remaining_g=30.0,
    )
    ftps_calls: list[str] = []

    monkeypatch.setattr(server, "_settings", lambda: s)
    monkeypatch.setattr(
        bambu_lan,
        "get_state",
        lambda _s: {
            "print": {
                "gcode_state": "IDLE",
                "ams": {
                    "ams": [{
                        "id": "0",
                        "tray": [{"id": "0", "tray_type": "PETG", "tray_sub_brands": "PolyLite", "tray_color": "1B5EBFFF"}],
                    }]
                },
            }
        },
    )
    monkeypatch.setattr(
        bambu_lan,
        "start_print",
        lambda _s, path, tray_index, bed_leveling=True: (ftps_calls.append(path) or {"state": "PREPARE"}),
    )

    res_preset = server.start_print(str(job_3mf), ams_slot=1, user_confirmed=True)
    assert len(ftps_calls) == 1
    assert res_preset["inventory_check"]["match_source"] == "preset_fallback"
    assert res_preset["inventory_check"]["sufficient"] is False

    # Now bind the low spool to AMS 1 Slot 1 -> start_print MUST hard-block BEFORE FTPS upload!
    inventory.update_spool(s, shelf_low["spool_id"], ams_slot=1, ams_unit=1)
    ftps_calls.clear()
    with pytest.raises(ValueError, match="Insufficient filament"):
        server.start_print(str(job_3mf), ams_slot=1, user_confirmed=True)
    assert len(ftps_calls) == 0  # blocked BEFORE FTPS upload!

    # allow_low_filament=True bypasses hard-block cleanly.
    res_bypass = server.start_print(str(job_3mf), ams_slot=1, user_confirmed=True, allow_low_filament=True)
    assert len(ftps_calls) == 1
    assert res_bypass["inventory_check"]["match_source"] == "tray_binding"

    # send_to_bambu_connect attaches non-blocking inventory_check with warning.
    monkeypatch.setattr(bambu_connect, "send", lambda f, n=None: "bambu-connect://open?file=test")
    bc_res = server.send_to_bambu_connect(str(job_3mf), ams_slot=1)
    assert bc_res["opened_in_bambu_connect"] is True
    assert bc_res["inventory_check"]["sufficient"] is False
    assert any("Insufficient filament" in w for w in bc_res["inventory_check"]["warnings"])

    # Multi-filament check does not charge 100% of multi-color mass to one spool.
    chk_multi = inventory.check_filament_for_job(s, str(multi_3mf), spool_id=shelf_low["spool_id"])
    assert chk_multi["is_multi_filament"] is True
    assert chk_multi["sufficient"] is None


# ---------------------------------------------------------------------------
# Group 6: Monitor Auto-Deduction Lifecycle
# ---------------------------------------------------------------------------


def _fake_telemetry(
    *,
    state: str = "RUNNING",
    stg_cur: int = 0,
    layer_num: int = 1,
    total_layers: int = 50,
    progress: int = 10,
    tray_index: int | None = 0,
    task_id: str = "555001",
) -> dict[str, Any]:
    active_tray = (
        {"ams_unit": 1, "slot": tray_index + 1, "tray_index": tray_index, "type": "PETG", "color": "1B5EBFFF"}
        if tray_index is not None
        else None
    )
    return {
        "state": state,
        "stg_cur": stg_cur,
        "stage_name": "printing" if stg_cur == 0 else "prep",
        "is_actively_printing": (state == "RUNNING" and stg_cur == 0 and layer_num >= 1),
        "is_prep": state == "PREPARE",
        "is_filament_swap": False,
        "pause_kind": "user" if state == "PAUSE" else None,
        "job": "widget",
        "gcode_file": "widget.gcode.3mf",
        "task_id": task_id,
        "subtask_id": "",
        "progress_percent": progress,
        "remaining_minutes": 30,
        "layer_num": layer_num,
        "total_layer_num": total_layers,
        "layer": f"{layer_num}/{total_layers}",
        "nozzle_temp": 250.0,
        "nozzle_target": 250.0,
        "bed_temp": 70.0,
        "bed_target": 70.0,
        "fans_commanded_pct": {"part": 50, "aux": 0, "chamber": 0},
        "chamber_light": "on",
        "ams_status": 0,
        "active_tray": active_tray,
        "skipped_objects": [],
        "print_error": 0,
        "hms_errors": [],
        "hms_codes": [],
        "ts": 1000.0,
    }


def test_monitor_auto_deduction_lifecycle_and_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = _settings(tmp_path)
    sp = inventory.add_spool(s, name="Slot1 PETG", material_type="PETG", remaining_g=500.0, ams_slot=1, ams_unit=1)
    sid = sp["spool_id"]
    job_3mf = _sample_single_3mf(tmp_path / "widget.gcode.3mf", used_g=100.0, filament_type="PETG", filament_preset="Other Preset")

    # Disable camera in monitor tests for speed.
    monkeypatch.setattr(bambu_cam, "capture_to_files", lambda *a, **kw: (_ for _ in ()).throw(bambu_cam.CameraError("offline", "no cam")))

    # 1. Stale FINISH (never saw active state) -> zero deduction!
    monkeypatch.setattr(bambu_lan, "get_monitor_telemetry", lambda _s: _fake_telemetry(state="FINISH", stg_cur=-1, layer_num=0, progress=100, tray_index=None, task_id="1001"))
    st_stale = monitor.start_monitor(s, sliced_file=str(job_3mf), session_id="sess_stale")
    chk_stale = monitor.monitor_check(s, session_id=st_stale["session_id"])
    assert chk_stale["inventory_deduction"]["deducted"] is False
    assert chk_stale["inventory_deduction"]["reason"] == "no_active_print_observed"
    assert inventory.get_spool(s, sid)["remaining_g"] == 500.0

    # 2. Lazy tray resolution: PRE_PRINT (tray_now=255 -> active_tray=None) -> RUNNING (tray 0) -> FINISH.
    seq = iter([
        _fake_telemetry(state="PREPARE", stg_cur=7, layer_num=0, progress=0, tray_index=None, task_id="0"),
        _fake_telemetry(state="RUNNING", stg_cur=0, layer_num=5, progress=20, tray_index=0, task_id="777001"),
        _fake_telemetry(state="FINISH", stg_cur=-1, layer_num=50, progress=100, tray_index=None, task_id="777001"),
    ])
    monkeypatch.setattr(bambu_lan, "get_monitor_telemetry", lambda _s: next(seq))
    st1 = monitor.start_monitor(s, sliced_file=str(job_3mf), session_id="sess_lazy")
    # Bypass 10s debounce by resetting last_check_ts via force_vision=True on second check or time shift.
    monitor.monitor_check(s, session_id=st1["session_id"], force_vision=True)
    fin = monitor.monitor_check(s, session_id=st1["session_id"], force_vision=True)
    assert fin["inventory_deduction"]["deducted"] is True
    assert fin["inventory_deduction"]["job_id"] == "bambu:777001"
    assert inventory.get_spool(s, sid)["remaining_g"] == 400.0

    # 3. Restart-safe idempotency: second monitor session observing same bambu task_id="777001" does NOT double-deduct!
    seq_dup = iter([
        _fake_telemetry(state="RUNNING", stg_cur=0, layer_num=45, progress=90, tray_index=0, task_id="777001"),
        _fake_telemetry(state="FINISH", stg_cur=-1, layer_num=50, progress=100, tray_index=None, task_id="777001"),
    ])
    monkeypatch.setattr(bambu_lan, "get_monitor_telemetry", lambda _s: next(seq_dup))
    st_dup = monitor.start_monitor(s, sliced_file=str(job_3mf), session_id="sess_dup")
    fin_dup = monitor.monitor_check(s, session_id=st_dup["session_id"], force_vision=True)
    assert fin_dup["inventory_deduction"]["deduplicated"] is True
    assert inventory.get_spool(s, sid)["remaining_g"] == 400.0

    # 4. FAILED partial deduction with PAUSE progress update + stop_monitor terminal catch!
    seq_fail = iter([
        _fake_telemetry(state="RUNNING", stg_cur=0, layer_num=20, progress=40, tray_index=0, task_id="777002"),
        _fake_telemetry(state="PAUSE", stg_cur=16, layer_num=30, progress=60, tray_index=0, task_id="777002"),
        _fake_telemetry(state="FAILED", stg_cur=-1, layer_num=30, progress=60, tray_index=None, task_id="777002"),
    ])
    monkeypatch.setattr(bambu_lan, "get_monitor_telemetry", lambda _s: next(seq_fail))
    st_fail = monitor.start_monitor(s, sliced_file=str(job_3mf), session_id="sess_fail")
    monitor.monitor_check(s, session_id=st_fail["session_id"], force_vision=True)  # PAUSE at 60%
    stopped = monitor.stop_monitor(s, session_id=st_fail["session_id"])  # live printer now FAILED -> catches 60g partial!
    assert stopped["inventory_deduction"]["deducted"] is True
    assert stopped["inventory_deduction"]["grams_used"] == 60.0
    assert inventory.get_spool(s, sid)["remaining_g"] == 340.0

    # 5. stop_monitor while still RUNNING does NOT deduct.
    monkeypatch.setattr(bambu_lan, "get_monitor_telemetry", lambda _s: _fake_telemetry(state="RUNNING", stg_cur=0, layer_num=10, progress=25, tray_index=0, task_id="777003"))
    st_run = monitor.start_monitor(s, sliced_file=str(job_3mf), session_id="sess_run")
    stopped_run = monitor.stop_monitor(s, session_id=st_run["session_id"])
    assert stopped_run["inventory_deduction"] is None
    assert inventory.get_spool(s, sid)["remaining_g"] == 340.0

    # 6. Multi-filament skip (observed >1 distinct AMS trays during print).
    seq_multi = iter([
        _fake_telemetry(state="RUNNING", stg_cur=0, layer_num=5, progress=10, tray_index=0, task_id="777004"),
        _fake_telemetry(state="RUNNING", stg_cur=0, layer_num=10, progress=30, tray_index=1, task_id="777004"),
        _fake_telemetry(state="FINISH", stg_cur=-1, layer_num=50, progress=100, tray_index=None, task_id="777004"),
    ])
    monkeypatch.setattr(bambu_lan, "get_monitor_telemetry", lambda _s: next(seq_multi))
    st_m = monitor.start_monitor(s, sliced_file=str(job_3mf), session_id="sess_multi")
    monitor.monitor_check(s, session_id=st_m["session_id"], force_vision=True)
    fin_m = monitor.monitor_check(s, session_id=st_m["session_id"], force_vision=True)
    assert fin_m["inventory_deduction"]["deducted"] is False
    assert fin_m["inventory_deduction"]["reason"] == "multi_filament_manual_deduction_required"
    assert inventory.get_spool(s, sid)["remaining_g"] == 340.0

    # 7. I/O fault isolation: inventory crash does not break monitor teardown.
    seq_err = iter([
        _fake_telemetry(state="RUNNING", stg_cur=0, layer_num=10, progress=50, tray_index=0, task_id="777005"),
        _fake_telemetry(state="FINISH", stg_cur=-1, layer_num=50, progress=100, tray_index=None, task_id="777005"),
    ])
    monkeypatch.setattr(bambu_lan, "get_monitor_telemetry", lambda _s: next(seq_err))
    monkeypatch.setattr(inventory, "record_spool_usage", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
    st_e = monitor.start_monitor(s, sliced_file=str(job_3mf), session_id="sess_ioerr")
    fin_e = monitor.monitor_check(s, session_id=st_e["session_id"], force_vision=True)
    assert fin_e["decision"] == "stop_monitoring"
    assert fin_e["inventory_deduction"]["reason"] == "inventory_error"
    assert "disk full" in (fin_e["warning"] or "")


# ---------------------------------------------------------------------------
# Group 7: Spoolman Adapter, MCP Tools & CLI
# ---------------------------------------------------------------------------


def test_spoolman_security_mapping_sync_conflicts_and_offline_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # URL scheme validation & credential redaction.
    with pytest.raises(spoolman.SpoolmanError, match="scheme"):
        spoolman.validate_spoolman_url("file:///etc/passwd")
    with pytest.raises(spoolman.SpoolmanError, match="hostname"):
        spoolman.validate_spoolman_url("http:///no-host")

    redacted = spoolman.redact_url("https://alice:supersecret@spoolman.local:7912/api/v1/spool")
    assert "supersecret" not in redacted
    assert "alice" not in redacted
    assert "***:***@spoolman.local:7912" in redacted

    # Mock urllib.request.urlopen to test pull, preservation, drift conflicts, force, PUT /use, and PATCH.
    remote_db: dict[int, dict[str, Any]] = {
        7: {
            "id": 7,
            "initial_weight": None,  # nullable -> inherits filament.weight (1000)
            "spool_weight": None,    # nullable -> inherits filament.spool_weight (145)
            "remaining_weight": None,  # nullable -> computed from initial - used_weight = 750
            "used_weight": 250.0,
            "lot_nr": "LOT-42",
            "archived": False,
            "filament": {
                "name": "Galaxy Black",
                "material": "PETG",
                "weight": 1000.0,
                "spool_weight": 145.0,
                "color_hex": "111111",
                "diameter": 1.75,
                "density": 1.27,
                "vendor": {"name": "Prusament"},
            },
        }
    }
    calls: list[tuple[str, str, Any]] = []

    class _FakeResp:
        def __init__(self, body: Any) -> None:
            self._data = json.dumps(body).encode("utf-8")

        def read(self, _n: int = -1) -> bytes:
            return self._data

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *exc: Any) -> None:
            return None

    def fake_urlopen(req: Any, timeout: float = 5.0) -> _FakeResp:
        method = req.get_method()
        url = req.full_url
        payload = json.loads(req.data.decode("utf-8")) if req.data else None
        calls.append((method, url, payload))
        if method == "GET" and url.endswith("/api/v1/spool"):
            return _FakeResp(list(remote_db.values()))
        if method == "GET" and "/api/v1/spool/7" in url:
            return _FakeResp(remote_db[7])
        if method == "PUT" and "/api/v1/spool/7/use" in url:
            used = float(payload["use_weight"])
            cur_rem = remote_db[7].get("remaining_weight")
            if cur_rem is None:
                cur_rem = 1000.0 - float(remote_db[7]["used_weight"])
            remote_db[7]["remaining_weight"] = round(cur_rem - used, 2)
            remote_db[7]["used_weight"] = round(float(remote_db[7]["used_weight"]) + used, 2)
            return _FakeResp(remote_db[7])
        if method == "PATCH" and "/api/v1/spool/7" in url:
            remote_db[7]["remaining_weight"] = float(payload["remaining_weight"])
            return _FakeResp(remote_db[7])
        raise AssertionError(f"Unexpected request: {method} {url}")

    monkeypatch.setattr(spoolman.urllib.request, "urlopen", fake_urlopen)
    s = _settings(tmp_path, spoolman_url="http://spoolman.local:7912")

    # Pull creates local spool with resolved nullable/inherited fields.
    pull1 = spoolman.sync_with_spoolman(s, direction="pull")
    assert len(pull1["created"]) == 1
    sid = pull1["created"][0]["spool_id"]
    sp = inventory.get_spool(s, sid)
    assert sp["brand"] == "Prusament"
    assert sp["initial_weight_g"] == 1000.0
    assert sp["empty_spool_weight_g"] == 145.0
    assert sp["remaining_g"] == 750.0
    assert sp["color_hex"] == "#111111"
    assert sp["lot_number"] == "LOT-42"

    # Configure local AMS binding, preset, RFID, and drying state -> second pull MUST preserve them!
    inventory.update_spool(s, sid, ams_slot=2, ams_unit=1, filament_preset="Prusament PETG", rfid_uid="LOCAL-RFID")
    inventory.log_spool_drying(s, sid, temp_c=65, duration_h=6)
    remote_db[7]["remaining_weight"] = 720.0
    pull2 = spoolman.sync_with_spoolman(s, direction="pull")
    assert len(pull2["updated"]) == 1
    sp_after = inventory.get_spool(s, sid)
    assert sp_after["remaining_g"] == 720.0
    assert sp_after["location"]["tray_index"] == 1
    assert sp_after["filament_preset"] == "Prusament PETG"
    assert sp_after["rfid_uid"] == "LOCAL-RFID"
    assert sp_after["moisture"]["last_dried_temp_c"] == 65.0

    # Live write-through during record_spool_usage marks spoolman_synced=True.
    u_live = inventory.record_spool_usage(s, sid, 20.0, job_id="sm-job-1")
    assert u_live["spoolman_synced"] is True
    assert remote_db[7]["remaining_weight"] == 700.0

    # Offline degradation during record_spool_usage leaves spoolman_synced=False and returns warning.
    def offline_urlopen(req: Any, timeout: float = 5.0) -> Any:
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(spoolman.urllib.request, "urlopen", offline_urlopen)
    u_off = inventory.record_spool_usage(s, sid, 30.0, job_id="sm-job-2")
    assert u_off["spoolman_synced"] is False
    assert u_off["spoolman_warning"] is not None
    assert inventory.get_spool(s, sid)["remaining_g"] == 670.0

    # Restore network: pull with unsynced local usage reports conflict unless force=True.
    monkeypatch.setattr(spoolman.urllib.request, "urlopen", fake_urlopen)
    pull_conflict = spoolman.sync_with_spoolman(s, direction="pull")
    assert len(pull_conflict["conflicts"]) == 1
    assert pull_conflict["conflicts"][0]["reason"] == "unsynced_local_usage"

    # Push retries only the unsynced 30g via PUT /use and marks spoolman_synced=True; second push is a no-op!
    push1 = spoolman.sync_with_spoolman(s, direction="push")
    assert len(push1["pushed"]) == 1 and push1["pushed"][0]["grams_pushed"] == 30.0
    assert remote_db[7]["remaining_weight"] == 670.0
    push2 = spoolman.sync_with_spoolman(s, direction="push")
    assert len(push2["pushed"]) == 0 and len(push2["skipped"]) == 1

    # Remote drift conflict on push unless force=True (and scale weigh-in uses PATCH).
    inventory.update_spool(s, sid, gross_weight_g=745.0)  # net 600.0g
    remote_db[7]["remaining_weight"] = 620.0  # drifted remotely from 670.0!
    push_drift = spoolman.sync_with_spoolman(s, direction="push")
    assert len(push_drift["conflicts"]) == 1 and push_drift["conflicts"][0]["reason"] == "remote_weight_drifted"
    push_force = spoolman.sync_with_spoolman(s, direction="push", force=True)
    assert len(push_force["pushed"]) == 1 and push_force["pushed"][0]["method"] == "PATCH"
    assert remote_db[7]["remaining_weight"] == 600.0


def test_mcp_tool_registration_and_cli_spools(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tools = asyncio.run(server.mcp.list_tools())
    names = {t.name for t in tools}
    for expected in (
        "list_spools",
        "add_spool",
        "update_spool",
        "sync_ams_spools",
        "log_spool_drying",
        "record_spool_usage",
        "check_filament_for_job",
        "sync_spoolman",
    ):
        assert expected in names

    # CLI end-to-end smoke test for spools subcommands.
    s = _settings(tmp_path)
    monkeypatch.setattr(cli, "load_settings", lambda: s)

    assert cli.main(["spools", "add", "--name", "CLI PETG", "--material", "PETG", "--remaining", "800"]) == 0
    added = json.loads(capsys.readouterr().out)
    sid = added["spool_id"]

    assert cli.main(["spools", "bind-ams", sid, "--slot", "1", "--unit", "1"]) == 0
    bound = json.loads(capsys.readouterr().out)
    assert bound["spool"]["location"]["tray_index"] == 0

    assert cli.main(["spools", "dry", sid, "--temp", "65", "--hours", "6"]) == 0
    _ = json.loads(capsys.readouterr().out)

    assert cli.main(["spools", "use", sid, "--grams", "50", "--job-id", "cli-1"]) == 0
    used = json.loads(capsys.readouterr().out)
    assert used["remaining_g"] == 750.0

    assert cli.main(["spools", "list", "--material", "PETG"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert len(listed) == 1 and listed[0]["spool_id"] == sid

    assert cli.main(["spools", "unbind", sid]) == 0
    unbound = json.loads(capsys.readouterr().out)
    assert unbound["spool"]["location"]["kind"] == "shelf"

    # CLI unbind with --storage-env drybox infers location_kind='drybox' when --location-kind omitted.
    assert cli.main(["spools", "bind-ams", sid, "--slot", "2", "--unit", "1"]) == 0
    _ = capsys.readouterr()
    assert cli.main(["spools", "unbind", sid, "--storage-env", "drybox"]) == 0
    unbound_dry = json.loads(capsys.readouterr().out)
    assert unbound_dry["spool"]["location"]["kind"] == "drybox"
    assert unbound_dry["spool"]["moisture"]["storage_env"] == "drybox"


# ---------------------------------------------------------------------------
# Audit Additions: Schema Conformance, Empty Spool Block, Stale Sensor Clear,
# RFID Mismatch, Spoolman Resilience, Monitor Edge Cases & Cross-Process Lock
# ---------------------------------------------------------------------------


def _assert_matches_schema(value: Any, schema: dict[str, Any], root: dict[str, Any], path: str = "$") -> None:
    """Lightweight JSON Schema draft 2020-12 validator for spools.schema.json constraints."""
    if "$ref" in schema:
        ref = schema["$ref"]
        assert ref.startswith("#/"), f"Unsupported $ref at {path}: {ref}"
        target: Any = root
        for part in ref[2:].split("/"):
            target = target[part]
        _assert_matches_schema(value, target, root, path)
        return

    if "const" in schema:
        assert value == schema["const"], f"{path}: expected const {schema['const']!r}, got {value!r}"

    if "enum" in schema:
        assert value in schema["enum"], f"{path}: {value!r} not in enum {schema['enum']}"

    if "type" in schema:
        allowed = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        type_ok = False
        for t in allowed:
            if t == "null" and value is None:
                type_ok = True
            elif t == "boolean" and isinstance(value, bool):
                type_ok = True
            elif t == "integer" and isinstance(value, int) and not isinstance(value, bool):
                type_ok = True
            elif t == "number" and isinstance(value, (int, float)) and not isinstance(value, bool):
                type_ok = True
            elif t == "string" and isinstance(value, str):
                type_ok = True
            elif t == "array" and isinstance(value, list):
                type_ok = True
            elif t == "object" and isinstance(value, dict):
                type_ok = True
        assert type_ok, f"{path}: value {value!r} ({type(value).__name__}) failed type {allowed}"

    if isinstance(value, str):
        if "minLength" in schema:
            assert len(value) >= schema["minLength"], f"{path}: len({value!r}) < {schema['minLength']}"
        if "pattern" in schema:
            assert re.search(schema["pattern"], value) is not None, f"{path}: {value!r} failed pattern {schema['pattern']}"

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema:
            assert value >= schema["minimum"], f"{path}: {value} < minimum {schema['minimum']}"
        if "exclusiveMinimum" in schema:
            assert value > schema["exclusiveMinimum"], f"{path}: {value} <= exclusiveMinimum {schema['exclusiveMinimum']}"
        if "maximum" in schema:
            assert value <= schema["maximum"], f"{path}: {value} > maximum {schema['maximum']}"

    if isinstance(value, list) and "items" in schema:
        for i, item in enumerate(value):
            _assert_matches_schema(item, schema["items"], root, f"{path}[{i}]")

    if isinstance(value, dict):
        for req in schema.get("required") or []:
            assert req in value, f"{path}: missing required key {req!r}"
        props = schema.get("properties") or {}
        for k, v in value.items():
            if k in props:
                _assert_matches_schema(v, props[k], root, f"{path}.{k}")


def test_full_schema_conformance_across_all_mutators(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema_path = Path(__file__).resolve().parents[1] / "schemas" / "spools.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    s = _settings(tmp_path, spoolman_url="http://spoolman.local:7912")

    # 1. add_spool
    added = inventory.add_spool(
        s,
        name="Polymaker PETG Blue",
        brand="Polymaker",
        material_type="PETG",
        color_name="Blue",
        color_hex="#1B5EBF",
        initial_weight_g=1000.0,
        empty_spool_weight_g=140.0,
        gross_weight_g=1100.0,
        ams_slot=1,
        ams_unit=1,
        rfid_uid="RFID-SCHEMA-1",
        lot_number="LOT-01",
    )
    sid = added["spool_id"]
    _assert_matches_schema(json.loads(s.inventory_path.read_text(encoding="utf-8")), schema, schema)

    # 2. update_spool + log_spool_drying + record_spool_usage
    inventory.update_spool(s, sid, calibration={"by_nozzle": {"0.4": {"flow_ratio": 0.97, "future_field": True}}})
    inventory.log_spool_drying(s, sid, temp_c=65, duration_h=6, notes="oven")
    inventory.record_spool_usage(s, sid, 45.5, job_name="bracket", job_id="j-schema-1")
    _assert_matches_schema(json.loads(s.inventory_path.read_text(encoding="utf-8")), schema, schema)

    # 3. sync_ams_spools
    inventory.sync_ams_spools(
        s,
        ams_rows=[{
            "ams_unit": 1, "slot": 1, "tray_index": 0, "type": "PETG", "name": "PETG", "color": "1B5EBFFF",
            "remain_percent": 90, "tray_uuid": "RFID-SCHEMA-1", "tray_weight_g": 1000.0, "tray_diameter_mm": 1.75,
            "ams_humidity_index": 5, "ams_humidity_rh_pct": 18.0, "ams_temp_c": 26.5, "ams_dry_time_min": 0,
        }],
        sync_remain=True,
    )
    _assert_matches_schema(json.loads(s.inventory_path.read_text(encoding="utf-8")), schema, schema)

    # 4. spoolman.sync_with_spoolman (including bad density=0, diameter=0, negative remaining_weight)
    class _Resp:
        def __init__(self, body: Any) -> None:
            self._b = json.dumps(body).encode("utf-8")

        def read(self, _n: int = -1) -> bytes:
            return self._b

        def __enter__(self) -> "_Resp":
            return self

        def __exit__(self, *exc: Any) -> None:
            return None

    monkeypatch.setattr(
        spoolman.urllib.request,
        "urlopen",
        lambda req, timeout=5.0: _Resp([{
            "id": 99,
            "initial_weight": 1000.0,
            "remaining_weight": -12.5,  # must clamp to 0.0
            "filament": {
                "name": "ZeroMeta PLA",
                "material": "PLA",
                "density": 0,        # must become None (exclusiveMinimum: 0)
                "diameter": 0,       # must fallback to 1.75
                "color_hex": "00AAFF",
                "vendor": {"name": "TestCo"},
            },
        }]),
    )
    spoolman.sync_with_spoolman(s, direction="pull")
    doc = json.loads(s.inventory_path.read_text(encoding="utf-8"))
    _assert_matches_schema(doc, schema, schema)
    sm_spool = next(sp for sp in doc["spools"] if sp["external_refs"]["spoolman_id"] == 99)
    assert sm_spool["density_g_cm3"] is None
    assert sm_spool["diameter_mm"] == 1.75
    assert sm_spool["remaining_g"] == 0.0


def test_empty_bound_spool_blocks_start_print_and_location_kind_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Start with printer_serial="" (wildcard printer_id=None), bind spool, deplete to empty (0.0g).
    s_no_serial = _settings(tmp_path, printer_serial="")
    sp_empty = inventory.add_spool(
        s_no_serial,
        name="Depleted PETG",
        material_type="PETG",
        remaining_g=10.0,
        ams_slot=1,
        ams_unit=1,
    )
    inventory.record_spool_usage(s_no_serial, sp_empty["spool_id"], 10.0, job_id="deplete-1")
    assert inventory.get_spool(s_no_serial, sp_empty["spool_id"])["status"] == "empty"

    # Now use settings with a real printer_serial -> empty bound spool MUST still match tray_binding & hard-block start_print!
    s = _settings(tmp_path, printer_serial="01P00A000000001")
    job_3mf = _sample_single_3mf(tmp_path / "job.gcode.3mf", used_g=25.0, filament_type="PETG")
    ftps_calls: list[str] = []
    monkeypatch.setattr(server, "_settings", lambda: s)
    monkeypatch.setattr(bambu_lan, "start_print", lambda *a, **kw: ftps_calls.append("called") or {})

    chk = inventory.check_filament_for_job(s, str(job_3mf), ams_slot=1, ams_unit=1)
    assert chk["match_source"] == "tray_binding"
    assert chk["spool_id"] == sp_empty["spool_id"]
    assert chk["sufficient"] is False

    with pytest.raises(ValueError, match="Insufficient filament"):
        server.start_print(str(job_3mf), ams_slot=1, user_confirmed=True)
    assert ftps_calls == []

    # Binding a fresh spool on slot 1 MUST displace the empty wildcard-printer_id spool!
    sp_fresh = inventory.add_spool(s, name="Fresh PETG", material_type="PETG", remaining_g=900.0, ams_slot=1, ams_unit=1)
    assert sp_fresh["displaced_spool_id"] == sp_empty["spool_id"]
    assert inventory.get_spool(s, sp_empty["spool_id"])["location"]["tray_index"] is None

    # location_kind validation & external tray-254 uniqueness enforcement.
    with pytest.raises(ValueError, match="location_kind"):
        inventory.add_spool(s, name="BadLoc", material_type="PLA", location_kind="mars_base")
    with pytest.raises(ValueError, match="ams_slot is required"):
        inventory.add_spool(s, name="NoSlot", material_type="PLA", location_kind="ams")
    with pytest.raises(ValueError, match="location_kind"):
        inventory.update_spool(s, sp_fresh["spool_id"], location_kind="moon_base")
    shelf_sp = inventory.add_spool(s, name="ShelfSp", material_type="PLA")
    with pytest.raises(ValueError, match="ams_slot is required"):
        inventory.update_spool(s, shelf_sp["spool_id"], location_kind="ams")

    ext1 = inventory.add_spool(s, name="Ext TPU 1", material_type="TPU", location_kind="external")
    assert ext1["spool"]["location"]["tray_index"] == 254
    assert ext1["spool"]["location"]["printer_id"] == "01P00A000000001"
    ext2 = inventory.add_spool(s, name="Ext TPU 2", material_type="TPU", location_kind="external")
    assert ext2["displaced_spool_id"] == ext1["spool_id"]
    assert inventory.get_spool(s, ext1["spool_id"])["location"]["kind"] == "shelf"


def test_relocating_clears_stale_wet_ams_observation(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    t0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    sp = inventory.add_spool(s, name="Wet AMS PETG", material_type="PETG", ams_slot=1, ams_unit=1, now=t0)
    sid = sp["spool_id"]

    # Sync a wet AMS (index 1, 65% RH) -> triggers wet_environment_alert.
    inventory.sync_ams_spools(
        s,
        ams_rows=[{
            "ams_unit": 1, "slot": 1, "tray_index": 0, "type": "PETG", "name": "PETG", "color": "1B5EBFFF",
            "remain_percent": -1, "tray_uuid": None, "tray_weight_g": None, "tray_diameter_mm": None,
            "ams_humidity_index": 1, "ams_humidity_rh_pct": 65.0, "ams_temp_c": 26.0, "ams_dry_time_min": 0,
        }],
        now=t0 + timedelta(hours=1),
    )
    assert inventory.evaluate_spool_health(inventory.get_spool(s, sid), now=t0 + timedelta(hours=2))["wet_environment_alert"] is True

    # Dry the spool, then relocate to drybox -> stale wet AMS observation MUST be cleared!
    t_dry = t0 + timedelta(hours=8)
    inventory.log_spool_drying(s, sid, temp_c=65, duration_h=6, now=t_dry)
    moved = inventory.update_spool(s, sid, unbind=True, location_kind="drybox", now=t_dry + timedelta(minutes=10))
    m = moved["spool"]["moisture"]
    assert m["last_observed_ams_index"] is None
    assert m["last_observed_rh_pct"] is None
    assert m["last_observed_temp_c"] is None
    assert m["last_observed_at"] is None
    assert m["last_observed_source"] is None

    h_drybox = inventory.evaluate_spool_health(moved["spool"], now=t_dry + timedelta(hours=2))
    assert h_drybox["wet_environment_alert"] is False
    assert h_drybox["env_tier"] == "drybox_dry"
    assert h_drybox["status"] == "dry"

    # Also verify moving AMS unit 1 -> AMS unit 2 clears unit 1's stale observation.
    inventory.update_spool(s, sid, ams_slot=1, ams_unit=1, now=t_dry + timedelta(hours=3))
    inventory.sync_ams_spools(
        s,
        ams_rows=[{
            "ams_unit": 1, "slot": 1, "tray_index": 0, "type": "PETG", "name": "PETG", "color": "1B5EBFFF",
            "remain_percent": -1, "tray_uuid": None, "tray_weight_g": None, "tray_diameter_mm": None,
            "ams_humidity_index": 2, "ams_humidity_rh_pct": 55.0, "ams_temp_c": 27.0, "ams_dry_time_min": 0,
        }],
        now=t_dry + timedelta(hours=4),
    )
    moved_u2 = inventory.update_spool(s, sid, ams_slot=1, ams_unit=2, now=t_dry + timedelta(hours=5))
    assert moved_u2["spool"]["moisture"]["last_observed_rh_pct"] is None
    assert moved_u2["spool"]["moisture"]["last_observed_ams_index"] is None


def test_sync_ams_pass2_rfid_uid_mismatch_protects_remaining_g(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    sp = inventory.add_spool(
        s,
        name="Tracked Bambu PETG",
        material_type="PETG",
        remaining_g=800.0,
        ams_slot=1,
        ams_unit=1,
        rfid_uid="RFID-KNOWN-AAA",
    )
    # Physical slot 1 now has a DIFFERENT Bambu RFID spool of the same material (PETG) at 15% remaining!
    res = inventory.sync_ams_spools(
        s,
        sync_remain=True,
        ams_rows=[{
            "ams_unit": 1, "slot": 1, "tray_index": 0, "type": "PETG", "name": "Other Bambu PETG", "color": "1B5EBFFF",
            "remain_percent": 15, "tray_uuid": "RFID-FOREIGN-BBB", "tray_weight_g": 1000.0, "tray_diameter_mm": 1.75,
            "ams_humidity_index": 5, "ams_humidity_rh_pct": 18.0, "ams_temp_c": 25.0, "ams_dry_time_min": 0,
        }],
    )
    assert len(res["mismatched_trays"]) == 1
    assert res["mismatched_trays"][0]["reason"] == "rfid_uid_mismatch"
    assert res["mismatched_trays"][0]["expected_rfid_uid"] == "RFID-KNOWN-AAA"
    assert res["mismatched_trays"][0]["ams_rfid_uid"] == "RFID-FOREIGN-BBB"
    assert inventory.get_spool(s, sp["spool_id"])["remaining_g"] == 800.0


def test_spoolman_patch_null_partial_push_recovery_and_ams_rfid_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = _settings(tmp_path, spoolman_url="http://spoolman.local:7912")
    sp = inventory.add_spool(
        s,
        name="Linked PETG",
        material_type="PETG",
        remaining_g=500.0,
        ams_slot=1,
        ams_unit=1,
        spoolman_id=42,
    )
    sid = sp["spool_id"]

    # Record two identical manual entries in the same second while offline (so spoolman_synced=False).
    monkeypatch.setattr(
        spoolman.urllib.request,
        "urlopen",
        lambda req, timeout=5.0: (_ for _ in ()).throw(urllib.error.URLError("offline")),
    )
    same_ts = "2026-12-26T12:00:00Z"
    inventory.record_spool_usage(s, sid, 15.0, job_id=None, now=same_ts)
    inventory.record_spool_usage(s, sid, 15.0, job_id=None, now=same_ts)

    # Mid-push network failure: 1st PUT /use succeeds, 2nd PUT /use fails!
    # The 1st entry MUST be persisted as spoolman_synced=True (and ONLY 1 of the 2 identical entries!).
    put_calls: list[float] = []
    patch_calls: list[float] = []
    remote_rem = {"val": 500.0}

    class _Resp:
        def __init__(self, body: Any) -> None:
            self._b = json.dumps(body).encode("utf-8")

        def read(self, _n: int = -1) -> bytes:
            return self._b

        def __enter__(self) -> "_Resp":
            return self

        def __exit__(self, *exc: Any) -> None:
            return None

    fail_second_put = {"armed": True}

    def flaky_urlopen(req: Any, timeout: float = 5.0) -> _Resp:
        method = req.get_method()
        url = req.full_url
        payload = json.loads(req.data.decode("utf-8")) if req.data else None
        if method == "GET" and "/api/v1/spool/42" in url:
            return _Resp({"id": 42, "initial_weight": 1000.0, "remaining_weight": remote_rem["val"], "filament": {"material": "PETG"}})
        if method == "PUT" and "/api/v1/spool/42/use" in url:
            if len(put_calls) == 1 and fail_second_put["armed"]:
                fail_second_put["armed"] = False
                raise urllib.error.URLError("dropped mid-sync")
            g = float(payload["use_weight"])
            put_calls.append(g)
            remote_rem["val"] = round(remote_rem["val"] - g, 2)
            return _Resp({"id": 42, "remaining_weight": remote_rem["val"]})
        if method == "PATCH" and "/api/v1/spool/42" in url:
            patch_calls.append(float(payload["remaining_weight"]))
            remote_rem["val"] = float(payload["remaining_weight"])
            # Explicitly return remaining_weight: null to verify null-safe handling!
            return _Resp({"id": 42, "remaining_weight": None})
        raise AssertionError(f"Unexpected call: {method} {url}")

    monkeypatch.setattr(spoolman.urllib.request, "urlopen", flaky_urlopen)

    with pytest.raises(spoolman.SpoolmanError, match="dropped mid-sync"):
        spoolman.sync_with_spoolman(s, direction="push")

    # Verify exactly 1 of the 2 identical entries was marked synced!
    after_partial = inventory.get_spool(s, sid)
    synced_flags = [e["spoolman_synced"] for e in after_partial["usage_log"]]
    assert synced_flags == [True, False]
    assert remote_rem["val"] == 485.0

    # Retry push -> sends ONLY the remaining 15g entry (zero double-deduction!).
    retry_res = spoolman.sync_with_spoolman(s, direction="push")
    assert len(put_calls) == 2
    assert retry_res["pushed"][0]["grams_pushed"] == 15.0
    assert remote_rem["val"] == 470.0

    # Sync AMS RFID remain=40% (400g) -> ams_rfid_sync entry MUST be pushed via PATCH (and tolerate null remaining_weight)!
    inventory.sync_ams_spools(
        s,
        sync_remain=True,
        ams_rows=[{
            "ams_unit": 1, "slot": 1, "tray_index": 0, "type": "PETG", "name": "PETG", "color": "1B5EBFFF",
            "remain_percent": 40, "tray_uuid": None, "tray_weight_g": 1000.0, "tray_diameter_mm": 1.75,
            "ams_humidity_index": 5, "ams_humidity_rh_pct": 18.0, "ams_temp_c": 25.0, "ams_dry_time_min": 0,
        }],
    )
    push_rfid = spoolman.sync_with_spoolman(s, direction="push")
    assert push_rfid["pushed"][0]["method"] == "PATCH"
    assert patch_calls == [400.0]
    assert inventory.get_spool(s, sid)["external_refs"]["spoolman_last_synced_remaining_g"] == 400.0


def test_monitor_edge_cases_preset_upgrade_task_id_failed_progress_and_idle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = _settings(tmp_path)
    # Spool A: shelf spool matching preset; Spool B: bound to AMS slot 1 (different preset).
    sp_preset = inventory.add_spool(s, name="Preset Shelf PETG", material_type="PETG", filament_preset="PolyLite PETG - Blue", remaining_g=500.0)
    sp_tray = inventory.add_spool(s, name="Slot1 PETG", material_type="PETG", remaining_g=500.0, ams_slot=1, ams_unit=1)
    job_3mf = _sample_single_3mf(tmp_path / "edge.gcode.3mf", used_g=100.0, filament_type="PETG", filament_preset="PolyLite PETG - Blue")
    monkeypatch.setattr(bambu_cam, "capture_to_files", lambda *a, **kw: (_ for _ in ()).throw(bambu_cam.CameraError("offline", "no cam")))

    # 1. Start during IDLE (stale task_id="OLD_999") -> PREPARE (stale tray_now=1, should NOT latch tray) ->
    #    RUNNING (tray_index=0, new task_id="NEW_1001") upgrades preset_fallback -> observed_tray & updates task_id ->
    #    IDLE at 96% -> deducts full 100g from sp_tray (NOT sp_preset!) with job_id="bambu:NEW_1001".
    seq1 = iter([
        _fake_telemetry(state="IDLE", stg_cur=-1, layer_num=0, progress=100, tray_index=1, task_id="OLD_999"),
        _fake_telemetry(state="PREPARE", stg_cur=7, layer_num=0, progress=0, tray_index=1, task_id="OLD_999"),
        _fake_telemetry(state="RUNNING", stg_cur=0, layer_num=48, progress=96, tray_index=0, task_id="NEW_1001"),
        _fake_telemetry(state="IDLE", stg_cur=-1, layer_num=0, progress=0, tray_index=None, task_id="NEW_1001"),
    ])
    monkeypatch.setattr(bambu_lan, "get_monitor_telemetry", lambda _s: next(seq1))
    st1 = monitor.start_monitor(s, sliced_file=str(job_3mf), session_id="sess_upgrade")
    monitor.monitor_check(s, session_id=st1["session_id"], force_vision=True)  # PREPARE
    monitor.monitor_check(s, session_id=st1["session_id"], force_vision=True)  # RUNNING (tray 0, 96%)
    done1 = monitor.monitor_check(s, session_id=st1["session_id"], force_vision=True)  # IDLE >= 95%
    assert done1["inventory_deduction"]["deducted"] is True
    assert done1["inventory_deduction"]["spool_id"] == sp_tray["spool_id"]
    assert done1["inventory_deduction"]["job_id"] == "bambu:NEW_1001"
    assert inventory.get_spool(s, sp_tray["spool_id"])["remaining_g"] == 400.0
    assert inventory.get_spool(s, sp_preset["spool_id"])["remaining_g"] == 500.0

    # 2. Direct PREPARE(0%) -> FAILED(35%) captures 35% partial deduction!
    seq2 = iter([
        _fake_telemetry(state="PREPARE", stg_cur=7, layer_num=0, progress=0, tray_index=None, task_id="NEW_1002"),
        _fake_telemetry(state="FAILED", stg_cur=-1, layer_num=15, progress=35, tray_index=None, task_id="NEW_1002"),
    ])
    monkeypatch.setattr(bambu_lan, "get_monitor_telemetry", lambda _s: next(seq2))
    st2 = monitor.start_monitor(s, sliced_file=str(job_3mf), ams_slot=1, ams_unit=1, session_id="sess_prep_fail")
    fail2 = monitor.monitor_check(s, session_id=st2["session_id"], force_vision=True)
    assert fail2["inventory_deduction"]["deducted"] is True
    assert fail2["inventory_deduction"]["grams_used"] == 35.0
    assert inventory.get_spool(s, sp_tray["spool_id"])["remaining_g"] == 365.0

    # 3. IDLE with < 95% progress skips deduction.
    seq3 = iter([
        _fake_telemetry(state="RUNNING", stg_cur=0, layer_num=10, progress=40, tray_index=0, task_id="NEW_1003"),
        _fake_telemetry(state="IDLE", stg_cur=-1, layer_num=0, progress=0, tray_index=None, task_id="NEW_1003"),
    ])
    monkeypatch.setattr(bambu_lan, "get_monitor_telemetry", lambda _s: next(seq3))
    st3 = monitor.start_monitor(s, sliced_file=str(job_3mf), ams_slot=1, ams_unit=1, session_id="sess_idle_low")
    idle_low = monitor.monitor_check(s, session_id=st3["session_id"], force_vision=True)
    assert idle_low["inventory_deduction"]["deducted"] is False
    assert inventory.get_spool(s, sp_tray["spool_id"])["remaining_g"] == 365.0

    # 4. Explicit unbound ams_slot=4 does NOT fall through to preset_fallback!
    seq4 = iter([
        _fake_telemetry(state="RUNNING", stg_cur=0, layer_num=10, progress=50, tray_index=3, task_id="NEW_1004"),
        _fake_telemetry(state="FINISH", stg_cur=-1, layer_num=50, progress=100, tray_index=None, task_id="NEW_1004"),
    ])
    monkeypatch.setattr(bambu_lan, "get_monitor_telemetry", lambda _s: next(seq4))
    st4 = monitor.start_monitor(s, sliced_file=str(job_3mf), ams_slot=4, ams_unit=1, session_id="sess_unbound_slot")
    fin4 = monitor.monitor_check(s, session_id=st4["session_id"], force_vision=True)
    assert fin4["inventory_deduction"]["deducted"] is False
    assert inventory.get_spool(s, sp_preset["spool_id"])["remaining_g"] == 500.0


def test_cross_process_file_locking_with_subprocesses(tmp_path: Path) -> None:
    """Spawn two real child Python processes writing concurrently to exercise OS file locking."""
    s = _settings(tmp_path)
    sp = inventory.add_spool(s, name="Shared PLA", material_type="PLA", initial_weight_g=1000.0, remaining_g=1000.0)
    sid = sp["spool_id"]

    worker_code = "\n".join([
        "import sys",
        "from pathlib import Path",
        "from vibe_printing import inventory",
        "from vibe_printing.config import Settings",
        "ws = Path(sys.argv[1])",
        "sid = sys.argv[2]",
        "tag = sys.argv[3]",
        "s = Settings(workspace_root=ws, presets_dir=ws/'profiles', output_dir=ws/'out', orca_datadir=ws/'orca', orca_exe=None, orca_profiles_dir=None, bambu_exe=None, bambu_system_dir=None, bambu_resources_dir=None)",
        "for i in range(10):",
        "    inventory.record_spool_usage(s, sid, 5.0, job_id=f'{tag}-{i}')",
        "inventory.add_spool(s, name=f'Child {tag}', material_type='PLA', remaining_g=250.0)",
    ])

    p1 = subprocess.Popen([sys.executable, "-c", worker_code, str(tmp_path), sid, "p1"])
    p2 = subprocess.Popen([sys.executable, "-c", worker_code, str(tmp_path), sid, "p2"])
    rc1 = p1.wait(timeout=30)
    rc2 = p2.wait(timeout=30)
    assert rc1 == 0 and rc2 == 0

    final_sp = inventory.get_spool(s, sid)
    # 20 deductions x 5.0g = 100.0g deducted cleanly without lost writes!
    assert final_sp["remaining_g"] == 900.0
    assert len(inventory.list_spools(s)) == 3

