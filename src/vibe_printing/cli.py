"""CLI entrypoint for headless slicing, preset management, and print handoff."""

from __future__ import annotations

import argparse
import json
from typing import Any

from . import advisor, algorithms, bambu_connect, bambu_lan, calibration, calibration_cv, camera, gui, inventory, presets, slicer, spoolman
from .config import load_settings


def _parse_kv(items: list[str] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for item in items or []:
        if "=" not in item:
            raise ValueError(f"Expected key=value, got {item!r}")
        k, v = item.split("=", 1)
        try:
            out[k] = json.loads(v)
        except json.JSONDecodeError:
            out[k] = v
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="vibe-printing", description="Headless agentic 3D printing CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("presets", help="List presets")
    p_list.add_argument("--kind", default="filament", choices=presets.KINDS)
    p_list.add_argument("--source", default="user", choices=("user", "system", "all"))
    p_list.add_argument("--filter", default=None)

    p_search = sub.add_parser("search-settings", help="Search OrcaSlicer setting keys")
    p_search.add_argument("query")
    p_search.add_argument("--limit", type=int, default=30)

    p_create = sub.add_parser("create-preset", help="Create a new repo-managed preset")
    p_create.add_argument("kind", choices=presets.KINDS)
    p_create.add_argument("name")
    p_create.add_argument("--inherits", required=True)
    p_create.add_argument("--set", action="append", help="key=value")
    p_create.add_argument("--overwrite", action="store_true")

    p_update = sub.add_parser("update-preset", help="Update a repo-managed preset")
    p_update.add_argument("kind", choices=presets.KINDS)
    p_update.add_argument("name")
    p_update.add_argument("--set", action="append", help="key=value")
    p_update.add_argument("--unset", action="append")

    p_diff = sub.add_parser("diff-preset", help="Diff a preset against its parent")
    p_diff.add_argument("kind", choices=presets.KINDS)
    p_diff.add_argument("name")
    p_diff.add_argument("--against", default=None)

    sub.add_parser("algorithms", help="List available advanced slicing algorithms")

    p_analyze = sub.add_parser("analyze", help="Inspect model geometry + material/presets before slicing")
    p_analyze.add_argument("model_or_manifest")
    p_analyze.add_argument("--filament", default=None)
    p_analyze.add_argument("--process", default=None)
    p_analyze.add_argument("--machine", default=None)
    p_analyze.add_argument("--plate-type", default=None)
    p_analyze.add_argument("--algo", action="append", help="Algorithm name or JSON spec")
    p_analyze.add_argument("--set", action="append", help="key=value override")
    p_analyze.add_argument("--override-intent", action="store_true", help="Allow algorithms/overrides to replace designer ManufacturingIntent / *.print.json settings")
    p_analyze.add_argument("--include-body", action="append", help="Include only named body from a multi-body .3mf (repeatable)")
    p_analyze.add_argument("--exclude-body", action="append", help="Exclude named body from a multi-body .3mf (repeatable)")
    p_analyze.add_argument("--copies", type=int, default=None, help="Number of copies to arrange on the build plate (>= 1)")
    p_analyze.add_argument("--engine", choices=("orca", "bambu"), default=None)

    p_slice = sub.add_parser("slice", help="Slice a model or *.print.json manifest headlessly")
    p_slice.add_argument("model_or_manifest")
    p_slice.add_argument("--filament", default=None)
    p_slice.add_argument("--process", default=None)
    p_slice.add_argument("--machine", default=None)
    p_slice.add_argument("--plate-type", default=None)
    p_slice.add_argument("--algo", action="append", help="Algorithm name or JSON spec")
    p_slice.add_argument("--set", action="append", help="key=value override")
    p_slice.add_argument("--override-intent", action="store_true", help="Allow algorithms/overrides to replace designer ManufacturingIntent / *.print.json settings")
    p_slice.add_argument("--allow-excluded-material", action="store_true", help="Allow slicing with a material excluded by ManufacturingIntent")
    p_slice.add_argument("--include-body", action="append", help="Include only named body from a multi-body .3mf (repeatable)")
    p_slice.add_argument("--exclude-body", action="append", help="Exclude named body from a multi-body .3mf (repeatable)")
    p_slice.add_argument("--copies", type=int, default=None, help="Number of copies to slice on the build plate (>= 1)")
    p_slice.add_argument("--advisory", choices=("suggest", "auto", "off"), default="suggest", help="Geometry advisory mode")
    p_slice.add_argument("--engine", choices=("orca", "bambu"), default=None)
    p_slice.add_argument("--bambu-connect", action="store_true", help="Hand output to Bambu Connect")

    p_open = sub.add_parser("open", help="Open a sliced .gcode.3mf or model in OrcaSlicer/Bambu GUI")
    p_open.add_argument("target", help="Path to .gcode.3mf, .3mf, .stl, or *.print.json")
    p_open.add_argument("--engine", choices=("orca", "bambu"), default="orca")
    p_open.add_argument("--filament", default=None)
    p_open.add_argument("--process", default=None)
    p_open.add_argument("--machine", default=None)
    p_open.add_argument("--plate-type", default=None)
    p_open.add_argument("--algo", action="append", help="Algorithm name or JSON spec")
    p_open.add_argument("--set", action="append", help="key=value override")
    p_open.add_argument("--override-intent", action="store_true", help="Allow algorithms/overrides to replace designer ManufacturingIntent / *.print.json settings")
    p_open.add_argument("--allow-excluded-material", action="store_true", help="Allow preparing with a material excluded by ManufacturingIntent")
    p_open.add_argument("--include-body", action="append", help="Include only named body from a multi-body .3mf (repeatable)")
    p_open.add_argument("--exclude-body", action="append", help="Exclude named body from a multi-body .3mf (repeatable)")
    p_open.add_argument("--copies", type=int, default=None, help="Number of copies to prepare on the build plate (>= 1)")
    p_open.add_argument("--no-slice", action="store_true", help="Open raw file without pre-slicing presets")
    p_open.add_argument("--isolated-datadir", action="store_true", help="Pass --datadir for OrcaSlicer GUI")

    sub.add_parser("status", help="Read Bambu printer status")
    sub.add_parser("ams", help="List loaded AMS filaments")

    p_spools = sub.add_parser("spools", help="Manage local filament spool inventory & health")
    sp_sub = p_spools.add_subparsers(dest="spools_cmd", required=True)

    sp_list = sp_sub.add_parser("list", help="List tracked spools")
    sp_list.add_argument("--material", default=None)
    sp_list.add_argument("--preset", default=None)
    sp_list.add_argument("--status", default="active")
    sp_list.add_argument("--location-kind", default=None)
    sp_list.add_argument("--no-health", action="store_true")

    sp_add = sp_sub.add_parser("add", help="Add a filament spool")
    sp_add.add_argument("--name", required=True)
    sp_add.add_argument("--material", required=True)
    sp_add.add_argument("--brand", default="")
    sp_add.add_argument("--color", default="")
    sp_add.add_argument("--color-hex", default=None)
    sp_add.add_argument("--diameter", type=float, default=1.75)
    sp_add.add_argument("--density", type=float, default=None)
    sp_add.add_argument("--initial-weight", type=float, default=1000.0)
    sp_add.add_argument("--empty-weight", type=float, default=None)
    sp_add.add_argument("--remaining", type=float, default=None)
    sp_add.add_argument("--gross-weight", type=float, default=None)
    sp_add.add_argument("--preset", default=None)
    sp_add.add_argument("--ams-slot", type=int, default=None)
    sp_add.add_argument("--ams-unit", type=int, default=1)
    sp_add.add_argument("--location-kind", default=None)
    sp_add.add_argument("--storage-env", default=None)
    sp_add.add_argument("--rfid-uid", default=None)
    sp_add.add_argument("--lot-number", default=None)
    sp_add.add_argument("--notes", default="")
    sp_add.add_argument("--spool-id", default=None)

    sp_upd = sp_sub.add_parser("update", help="Update a spool")
    sp_upd.add_argument("spool_id")
    sp_upd.add_argument("--name", default=None)
    sp_upd.add_argument("--brand", default=None)
    sp_upd.add_argument("--material", default=None)
    sp_upd.add_argument("--color", default=None)
    sp_upd.add_argument("--color-hex", default=None)
    sp_upd.add_argument("--initial-weight", type=float, default=None)
    sp_upd.add_argument("--empty-weight", type=float, default=None)
    sp_upd.add_argument("--remaining", type=float, default=None)
    sp_upd.add_argument("--gross-weight", type=float, default=None)
    sp_upd.add_argument("--preset", default=None)
    sp_upd.add_argument("--ams-slot", type=int, default=None)
    sp_upd.add_argument("--ams-unit", type=int, default=1)
    sp_upd.add_argument("--unbind", action="store_true")
    sp_upd.add_argument("--location-kind", default=None)
    sp_upd.add_argument("--storage-env", default=None)
    sp_upd.add_argument("--status", default=None)
    sp_upd.add_argument("--rfid-uid", default=None)
    sp_upd.add_argument("--lot-number", default=None)
    sp_upd.add_argument("--notes", default=None)

    sp_bind = sp_sub.add_parser("bind-ams", help="Bind a spool to an AMS slot or external holder (0)")
    sp_bind.add_argument("spool_id")
    sp_bind.add_argument("--slot", type=int, required=True)
    sp_bind.add_argument("--unit", type=int, default=1)
    sp_bind.add_argument("--storage-env", default=None)

    sp_unbind = sp_sub.add_parser("unbind", help="Unbind a spool from AMS/external back to storage")
    sp_unbind.add_argument("spool_id")
    sp_unbind.add_argument("--location-kind", default=None)
    sp_unbind.add_argument("--storage-env", default=None)

    sp_sync = sp_sub.add_parser("sync-ams", help="Reconcile local inventory against live AMS telemetry")
    sp_sync.add_argument("--sync-remain", action="store_true")
    sp_sync.add_argument("--unbind-empty", action="store_true")
    sp_sync.add_argument("--dry-run", action="store_true")

    sp_dry = sp_sub.add_parser("dry", help="Log a spool drying cycle")
    sp_dry.add_argument("spool_id")
    sp_dry.add_argument("--temp", type=float, required=True)
    sp_dry.add_argument("--hours", type=float, required=True)
    sp_dry.add_argument("--notes", default="")

    sp_use = sp_sub.add_parser("use", help="Record filament usage in grams")
    sp_use.add_argument("spool_id")
    sp_use.add_argument("--grams", type=float, required=True)
    sp_use.add_argument("--job-name", default="")
    sp_use.add_argument("--job-id", default=None)

    sp_chk = sp_sub.add_parser("check", help="Check filament sufficiency & moisture for a .gcode.3mf job")
    sp_chk.add_argument("sliced_file")
    sp_chk.add_argument("--spool-id", default=None)
    sp_chk.add_argument("--ams-slot", type=int, default=None)
    sp_chk.add_argument("--ams-unit", type=int, default=1)

    sp_sm = sp_sub.add_parser("sync-spoolman", help="Sync inventory with Spoolman")
    sp_sm.add_argument("--direction", choices=("pull", "push"), default="pull")
    sp_sm.add_argument("--force", action="store_true")

    p_cal = sub.add_parser("calibrate", help="Vision Auto-Flow & Pressure Advance calibration for P1S/X1/A1")
    cal_sub = p_cal.add_subparsers(dest="cal_cmd", required=True)

    cal_sub.add_parser("cameras", help="List available surface-image camera sources")

    cal_gen = cal_sub.add_parser("generate", help="Generate & slice a Flow Ratio / Pressure Advance calibration plate")
    cal_gen.add_argument("--filament", required=True)
    cal_gen.add_argument("--mode", choices=calibration.VALID_MODES, default="both")
    cal_gen.add_argument("--pass-type", choices=("yolo", "fine"), default="yolo")
    cal_gen.add_argument("--flow-deltas", default=None, help="Comma-separated flow deltas, e.g. -0.06,-0.04,-0.02,0,0.02,0.04,0.06")
    cal_gen.add_argument("--k-values", default=None, help="Comma-separated PA K values, e.g. 0.00,0.02,0.04,0.06")
    cal_gen.add_argument("--k-start", type=float, default=calibration.DEFAULT_PA_START)
    cal_gen.add_argument("--k-end", type=float, default=calibration.DEFAULT_PA_END)
    cal_gen.add_argument("--k-step", type=float, default=calibration.DEFAULT_PA_STEP)
    cal_gen.add_argument("--process", default=None)
    cal_gen.add_argument("--machine", default=None)
    cal_gen.add_argument("--plate-type", default="Textured PEI Plate")
    cal_gen.add_argument("--nozzle", type=float, default=None)
    cal_gen.add_argument("--spool-id", default=None)
    cal_gen.add_argument("--engine", choices=("orca", "bambu"), default=None)
    cal_gen.add_argument("--direct-gcode", action="store_true")
    cal_gen.add_argument("--bambu-connect", action="store_true", help="Hand output to Bambu Connect")

    cal_ana = cal_sub.add_parser("analyze", help="Capture/load plate photo, rectify, score chips & build contact sheet")
    cal_ana.add_argument("target", help="Path to calibration .gcode.3mf or *.calibration.json")
    cal_ana.add_argument("--source", choices=camera.VALID_CAMERA_SOURCES, default="auto")
    cal_ana.add_argument("--image", default=None, help="Local photo path (phone or macro camera)")
    cal_ana.add_argument("--camera-url", default=None, help="HTTP(S) snapshot URL")
    cal_ana.add_argument("--usb-index", type=int, default=0)
    cal_ana.add_argument("--no-light", action="store_true", help="Do not toggle P1S chamber LED before capture")
    cal_ana.add_argument("--corners", default=None, help="Explicit normalized TL,TR,BR,BL corners JSON, e.g. '[[0.1,0.2],[0.9,0.2],[0.9,0.9],[0.1,0.9]]'")

    cal_app = cal_sub.add_parser("apply", help="Preview (--dry-run) or apply (--yes) calibrated flow & PA to preset")
    cal_app.add_argument("--preset", required=True, help="Target filament preset name")
    cal_app.add_argument("--flow-ratio", type=float, default=None)
    cal_app.add_argument("--flow-delta", type=float, default=None)
    cal_app.add_argument("--pa", "--pressure-advance", dest="pressure_advance", type=float, default=None)
    cal_app.add_argument("--disable-pa", action="store_true", help="Write enable_pressure_advance=0 when saving pressure_advance")
    cal_app.add_argument("--new-preset", default=None, help="Clone into a new user preset name (required for system presets)")
    cal_app.add_argument("--nozzle", default="0.4")
    cal_app.add_argument("--spool-id", default=None)
    cal_app.add_argument("--sensor", default="vision_camera")
    cal_app.add_argument("--confidence", type=float, default=None)
    cal_app.add_argument("--calibration-id", default=None)
    cal_app.add_argument("--contact-sheet", default=None)
    cal_app.add_argument("--notes", default="")
    cal_app.add_argument("--dry-run", action="store_true")
    cal_app.add_argument("--yes", action="store_true", help="Confirm applying calibration changes to preset")

    args = parser.parse_args(argv)
    s = load_settings()

    if args.cmd == "presets":
        print(json.dumps(presets.list_presets(s, args.kind, source=args.source, filter_text=args.filter), indent=2))
    elif args.cmd == "search-settings":
        print(json.dumps(presets.search_settings(args.query, limit=args.limit), indent=2))
    elif args.cmd == "create-preset":
        print(json.dumps(presets.create_preset(s, args.kind, args.name, args.inherits, _parse_kv(args.set), overwrite=args.overwrite), indent=2))
    elif args.cmd == "update-preset":
        print(json.dumps(presets.update_preset(s, args.kind, args.name, _parse_kv(args.set), unset_keys=args.unset), indent=2))
    elif args.cmd == "diff-preset":
        print(json.dumps(presets.diff_preset(s, args.kind, args.name, against=args.against), indent=2))
    elif args.cmd == "algorithms":
        print(json.dumps(algorithms.list_algorithms(), indent=2))
    elif args.cmd == "analyze":
        is_manifest = args.model_or_manifest.endswith(".print.json")
        algos = [json.loads(a) if a.strip().startswith("{") else a for a in (args.algo or [])]
        rep = advisor.analyze_model(
            s,
            model_path=None if is_manifest else args.model_or_manifest,
            manifest_path=args.model_or_manifest if is_manifest else None,
            filament=args.filament,
            process=args.process,
            machine=args.machine,
            plate_type=args.plate_type,
            overrides=_parse_kv(args.set),
            algorithms=algos or None,
            engine=args.engine,
            override_intent=args.override_intent,
            include_bodies=args.include_body or None,
            exclude_bodies=args.exclude_body or None,
            copies=args.copies,
        )
        print(json.dumps(rep.to_dict(), indent=2))
    elif args.cmd == "slice":
        is_manifest = args.model_or_manifest.endswith(".print.json")
        algos = []
        for a in args.algo or []:
            algos.append(json.loads(a) if a.strip().startswith("{") else a)
        res = slicer.slice_model(
            s,
            model_path=None if is_manifest else args.model_or_manifest,
            manifest_path=args.model_or_manifest if is_manifest else None,
            filament=args.filament,
            process=args.process,
            machine=args.machine,
            plate_type=args.plate_type,
            overrides=_parse_kv(args.set),
            algorithms=algos or None,
            engine=args.engine,
            allow_excluded_material=args.allow_excluded_material,
            override_intent=args.override_intent,
            advisory_mode=args.advisory,
            include_bodies=args.include_body or None,
            exclude_bodies=args.exclude_body or None,
            copies=args.copies,
        )
        out = res.to_dict()
        if args.bambu_connect:
            out["bambu_connect_url"] = bambu_connect.send(res.sliced_file)
        print(json.dumps(out, indent=2))
    elif args.cmd == "open":
        is_manifest = args.target.endswith(".print.json")
        algos = [json.loads(a) if a.strip().startswith("{") else a for a in (args.algo or [])]
        looks_sliced = args.target.lower().endswith(".gcode.3mf")
        res = gui.open_in_slicer(
            s,
            file_path=args.target if (looks_sliced or args.no_slice) and not is_manifest else None,
            model_path=None if (looks_sliced or args.no_slice or is_manifest) else args.target,
            manifest_path=args.target if is_manifest else None,
            filament=args.filament,
            process=args.process,
            machine=args.machine,
            plate_type=args.plate_type,
            overrides=_parse_kv(args.set),
            algorithms=algos or None,
            engine=args.engine,
            prepare=not args.no_slice,
            isolated_datadir=args.isolated_datadir,
            allow_excluded_material=args.allow_excluded_material,
            override_intent=args.override_intent,
            include_bodies=args.include_body or None,
            exclude_bodies=args.exclude_body or None,
            copies=args.copies,
        )
        print(json.dumps(res.to_dict(), indent=2))
    elif args.cmd == "status":
        print(json.dumps(bambu_lan.summarize_status(bambu_lan.get_state(s), s), indent=2))
    elif args.cmd == "ams":
        print(json.dumps(bambu_lan.summarize_ams(bambu_lan.get_state(s)), indent=2))
    elif args.cmd == "spools":
        if args.spools_cmd == "list":
            print(json.dumps(inventory.list_spools(
                s,
                material=args.material,
                preset=args.preset,
                status=args.status,
                location_kind=args.location_kind,
                include_health=not args.no_health,
            ), indent=2))
        elif args.spools_cmd == "add":
            print(json.dumps(inventory.add_spool(
                s,
                name=args.name,
                material_type=args.material,
                brand=args.brand,
                color_name=args.color,
                color_hex=args.color_hex,
                diameter_mm=args.diameter,
                density_g_cm3=args.density,
                initial_weight_g=args.initial_weight,
                empty_spool_weight_g=args.empty_weight,
                remaining_g=args.remaining,
                gross_weight_g=args.gross_weight,
                filament_preset=args.preset,
                ams_slot=args.ams_slot,
                ams_unit=args.ams_unit,
                location_kind=args.location_kind,
                storage_env=args.storage_env,
                rfid_uid=args.rfid_uid,
                lot_number=args.lot_number,
                notes=args.notes,
                spool_id=args.spool_id,
            ), indent=2))
        elif args.spools_cmd == "update":
            print(json.dumps(inventory.update_spool(
                s,
                args.spool_id,
                name=args.name,
                brand=args.brand,
                material_type=args.material,
                color_name=args.color,
                color_hex=args.color_hex,
                initial_weight_g=args.initial_weight,
                empty_spool_weight_g=args.empty_weight,
                remaining_g=args.remaining,
                gross_weight_g=args.gross_weight,
                filament_preset=args.preset,
                ams_slot=args.ams_slot,
                ams_unit=args.ams_unit,
                unbind=args.unbind,
                location_kind=args.location_kind,
                storage_env=args.storage_env,
                status=args.status,
                rfid_uid=args.rfid_uid,
                lot_number=args.lot_number,
                notes=args.notes,
            ), indent=2))
        elif args.spools_cmd == "bind-ams":
            print(json.dumps(inventory.update_spool(
                s,
                args.spool_id,
                ams_slot=args.slot,
                ams_unit=args.unit,
                storage_env=args.storage_env,
            ), indent=2))
        elif args.spools_cmd == "unbind":
            print(json.dumps(inventory.update_spool(
                s,
                args.spool_id,
                unbind=True,
                location_kind=args.location_kind,
                storage_env=args.storage_env,
            ), indent=2))
        elif args.spools_cmd == "sync-ams":
            print(json.dumps(inventory.sync_ams_spools(
                s,
                sync_remain=args.sync_remain,
                unbind_empty=args.unbind_empty,
                dry_run=args.dry_run,
            ), indent=2))
        elif args.spools_cmd == "dry":
            print(json.dumps(inventory.log_spool_drying(
                s,
                args.spool_id,
                temp_c=args.temp,
                duration_h=args.hours,
                notes=args.notes,
            ), indent=2))
        elif args.spools_cmd == "use":
            print(json.dumps(inventory.record_spool_usage(
                s,
                args.spool_id,
                args.grams,
                job_name=args.job_name,
                job_id=args.job_id,
            ), indent=2))
        elif args.spools_cmd == "check":
            print(json.dumps(inventory.check_filament_for_job(
                s,
                args.sliced_file,
                spool_id=args.spool_id,
                ams_slot=args.ams_slot,
                ams_unit=args.ams_unit,
            ), indent=2))
        elif args.spools_cmd == "sync-spoolman":
            print(json.dumps(spoolman.sync_with_spoolman(
                s,
                direction=args.direction,
                force=args.force,
            ), indent=2))
    elif args.cmd == "calibrate":
        if args.cal_cmd == "cameras":
            print(json.dumps(camera.list_camera_sources(s), indent=2))
        elif args.cal_cmd == "generate":
            deltas = [float(x.strip()) for x in args.flow_deltas.split(",") if x.strip()] if args.flow_deltas else None
            ks = [float(x.strip()) for x in args.k_values.split(",") if x.strip()] if args.k_values else None
            res = calibration.generate_calibration_job(
                s,
                filament=args.filament,
                mode=args.mode,
                pass_type=args.pass_type,
                flow_deltas=deltas,
                k_values=ks,
                k_start=args.k_start,
                k_end=args.k_end,
                k_step=args.k_step,
                process=args.process,
                machine=args.machine,
                plate_type=args.plate_type,
                nozzle_diameter=args.nozzle,
                spool_id=args.spool_id,
                engine=args.engine,
                direct_gcode=args.direct_gcode,
            )
            out = res.to_dict()
            if args.bambu_connect:
                out["bambu_connect_url"] = bambu_connect.send(res.sliced_file)
            print(json.dumps(out, indent=2))
        elif args.cal_cmd == "analyze":
            is_json = args.target.lower().endswith(".json")
            corners = json.loads(args.corners) if args.corners else None
            res = calibration_cv.analyze_calibration_capture(
                s,
                sliced_file=None if is_json else args.target,
                manifest_path=args.target if is_json else None,
                camera_source=args.source,
                image_path=args.image,
                camera_url=args.camera_url,
                usb_index=args.usb_index,
                ensure_light=not args.no_light,
                plate_corners_norm=corners,
            )
            print(json.dumps(res, indent=2))
        elif args.cal_cmd == "apply":
            res = calibration.apply_calibration_result(
                s,
                filament_preset=args.preset,
                flow_ratio=args.flow_ratio,
                flow_delta=args.flow_delta,
                pressure_advance=args.pressure_advance,
                enable_pressure_advance=not args.disable_pa,
                new_preset_name=args.new_preset,
                nozzle_diameter=args.nozzle,
                spool_id=args.spool_id,
                sensor=args.sensor,
                confidence=args.confidence,
                calibration_id=args.calibration_id,
                contact_sheet_path=args.contact_sheet,
                notes=args.notes,
                dry_run=args.dry_run,
                user_confirmed=args.yes,
            )
            print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
