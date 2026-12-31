"""MCP server exposing headless OrcaSlicer preset management, advanced algorithms, and printer control."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import contextvars
import errno
import functools
import inspect
import io
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

import anyio
import mcp.types as mcp_types
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from mcp.server.fastmcp import FastMCP
from mcp.shared.message import SessionMessage

from . import advisor, algorithms, bambu_cam, bambu_connect, bambu_lan, calibration, calibration_cv, camera, gui, inventory, monitor, presets, preview, slicer, spoolman
from .config import load_settings

_CURRENT_CANCEL_EVENT: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar(
    "vibe_printing_cancel_event",
    default=None,
)
_CANCEL_LOCK = threading.Lock()
_ACTIVE_CANCEL_EVENTS: dict[tuple[str, Any], threading.Event] = {}
_EARLY_CANCELLED_IDS: collections.deque[tuple[str, Any]] = collections.deque(maxlen=256)
_CRITICAL_CLEANUPS: set[threading.Event] = set()
_BENIGN_PIPE_ERRNOS = frozenset({
    errno.EPIPE,
    errno.EINVAL,
    errno.EBADF,
    errno.ECONNRESET,
    errno.EIO,
    109,  # Windows ERROR_BROKEN_PIPE
    232,  # Windows ERROR_NO_DATA ("The pipe is being closed")
})


def _request_id_key(request_id: Any) -> tuple[str, Any] | None:
    """Normalize a JSON-RPC requestId preserving type so int(42) and str('42') match accurately."""
    if request_id is None:
        return None
    return (type(request_id).__name__, request_id)


def _mark_request_cancelled(request_id: Any) -> None:
    """Signal an in-flight tool thread or record an early cancellation if the tool has not entered yet."""
    key = _request_id_key(request_id)
    if key is None:
        return
    with _CANCEL_LOCK:
        ev = _ACTIVE_CANCEL_EVENTS.get(key)
        if ev is not None:
            ev.set()
        elif key not in _EARLY_CANCELLED_IDS:
            _EARLY_CANCELLED_IDS.append(key)


def _clear_early_cancellations() -> None:
    with _CANCEL_LOCK:
        _EARLY_CANCELLED_IDS.clear()


def _cancel_all_active_requests() -> None:
    """Signal cooperative cancellation to all in-flight worker threads on transport shutdown."""
    with _CANCEL_LOCK:
        for ev in _ACTIVE_CANCEL_EVENTS.values():
            ev.set()


class _CancellableFastMCP(FastMCP):
    """FastMCP subclass that executes sync tools on worker threads with cooperative cancellation."""

    def add_tool(self, fn: Any, **kwargs: Any) -> Any:
        if inspect.iscoroutinefunction(fn):
            return super().add_tool(fn, **kwargs)

        @functools.wraps(fn)
        async def _threaded_tool(*args: Any, **kw: Any) -> Any:
            req_key: tuple[str, Any] | None = None
            try:
                # Read raw request_id (preserving int vs str) instead of FastMCP Context's str-cast property.
                raw_rid = self._mcp_server.request_context.request_id
                req_key = _request_id_key(raw_rid)
            except Exception:  # noqa: BLE001
                req_key = None

            cancel_ev = threading.Event()
            if req_key is not None:
                with _CANCEL_LOCK:
                    if req_key in _EARLY_CANCELLED_IDS:
                        try:
                            _EARLY_CANCELLED_IDS.remove(req_key)
                        except ValueError:
                            pass
                        cancel_ev.set()
                        # Raise a normal Exception (not bare CancelledError) so RequestResponder
                        # always sends an error response and removes itself from BaseSession._in_flight.
                        raise bambu_lan.PrintCancelledError("Request cancelled before execution started.")
                    _ACTIVE_CANCEL_EVENTS[req_key] = cancel_ev

            tok = _CURRENT_CANCEL_EVENT.set(cancel_ev)
            try:
                ctx = contextvars.copy_context()
                return await anyio.to_thread.run_sync(
                    functools.partial(ctx.run, fn, *args, **kw),
                    abandon_on_cancel=True,
                )
            except BaseException:
                cancel_ev.set()
                raise
            finally:
                _CURRENT_CANCEL_EVENT.reset(tok)
                if req_key is not None:
                    with _CANCEL_LOCK:
                        if _ACTIVE_CANCEL_EVENTS.get(req_key) is cancel_ev:
                            _ACTIVE_CANCEL_EVENTS.pop(req_key, None)

        _threaded_tool.__signature__ = inspect.signature(fn)  # type: ignore[attr-defined]
        return super().add_tool(_threaded_tool, **kwargs)


mcp = _CancellableFastMCP("vibe-printing")
IDLE_STATES = {"IDLE", "FINISH", "FAILED"}

APP_URI = "ui://vibe-printing/app.html"
INLINE_UI_META = {"ui": {"resourceUri": APP_URI}}
PANE_UI_META = {
    "ui": {"resourceUri": APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "Slicer UI", "hideFloatingComposer": True},
            {"type": "global", "title": "Vibe Printing"},
        ]
    },
}
APP_ONLY_META = {"ui": {"visibility": ["app"]}}
_BUNDLED_APP_HTML = Path(__file__).resolve().parent / "ui" / "app.html"


def _settings():
    return load_settings()


# --- Preset & setting discovery tools ---------------------------------------


@mcp.tool()
def list_presets(kind: str = "filament", source: str = "user", filter_text: str | None = None) -> list[str]:
    """List machine | process | filament presets. source: 'user' (repo), 'system' (Orca/Bambu), or 'all'."""
    return presets.list_presets(_settings(), kind, source=source, filter_text=filter_text)


@mcp.tool()
def inspect_preset(kind: str, name: str, resolved: bool = False) -> dict[str, Any]:
    """Inspect a preset's inheritance chain, raw overrides, and optionally fully resolved settings."""
    return presets.inspect_preset(_settings(), kind, name, resolved=resolved)


@mcp.tool()
def diff_preset(kind: str, name: str, against: str | None = None) -> dict[str, Any]:
    """Diff a preset against its parent (or another named preset) to see exact changed keys."""
    return presets.diff_preset(_settings(), kind, name, against=against)


@mcp.tool()
def search_settings(query: str, limit: int = 30) -> list[dict[str, str]]:
    """Search OrcaSlicer's 722 setting keys and defaults by substring (e.g. 'scarf', 'zaa', 'overhang')."""
    return presets.search_settings(query, limit=limit)


@mcp.tool()
def create_preset(
    kind: str,
    name: str,
    inherits: str,
    values: dict[str, Any] | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Create a new repo-managed preset inheriting from a concrete system/user preset (never deleted by cloud sync)."""
    return presets.create_preset(_settings(), kind, name, inherits, values=values, overwrite=overwrite)


@mcp.tool()
def update_preset(
    kind: str,
    name: str,
    updates: dict[str, Any] | None = None,
    unset_keys: list[str] | None = None,
) -> dict[str, Any]:
    """Update or unset keys on an existing repo-managed user preset."""
    return presets.update_preset(_settings(), kind, name, updates=updates, unset_keys=unset_keys)


@mcp.tool()
def clone_preset(
    kind: str,
    source_name: str,
    new_name: str,
    updates: dict[str, Any] | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Fork an existing system or user preset into a new repo-managed preset with optional updates."""
    return presets.clone_preset(_settings(), kind, source_name, new_name, updates=updates, overwrite=overwrite)


# --- Algorithms, headless slicing & raw G-code packaging ---------------------


@mcp.tool()
def list_algorithms() -> list[dict[str, Any]]:
    """List built-in advanced slicing algorithms (native Orca bundles, adaptive geometry_auto, and G-code post-processors)."""
    return algorithms.list_algorithms()


@mcp.tool()
def analyze_model(
    model_path: str | None = None,
    manifest_path: str | None = None,
    filament: str | None = None,
    process: str | None = None,
    machine: str | None = None,
    plate_type: str | None = None,
    overrides: dict[str, Any] | None = None,
    algorithms: list[str | dict[str, Any]] | None = None,
    engine: str | None = None,
    override_intent: bool = False,
    include_bodies: list[str] | None = None,
    exclude_bodies: list[str] | None = None,
    copies: int | None = None,
) -> dict[str, Any]:
    """Inspect a model's geometry + material/presets before slicing (<200ms) and return objective metrics + slicing advisories.

    When vibe-cading metadata (ManufacturingIntent / *.print.json) is present, designer settings are preserved by default
    (override_intent=False). Pass override_intent=True only when the user explicitly asks to override the designer.
    include_bodies / exclude_bodies: optional body name filters for multi-body .3mf plates.
    copies: number of copies to arrange on the build plate (>= 1; defaults to manifest layout.copies or 1).
    """
    return advisor.analyze_model(
        _settings(),
        model_path=model_path,
        manifest_path=manifest_path,
        filament=filament,
        process=process,
        machine=machine,
        plate_type=plate_type,
        overrides=overrides,
        algorithms=algorithms,
        engine=engine,
        override_intent=override_intent,
        include_bodies=include_bodies,
        exclude_bodies=exclude_bodies,
        copies=copies,
    ).to_dict()


@mcp.resource(
    APP_URI,
    name="Vibe Printing Slicer UI",
    mime_type="text/html;profile=mcp-app",
    meta={"ui": {"prefersBorder": False}},
)
def slicer_ui_resource() -> str:
    """Serve the self-contained Slicer UI HTML bundle."""
    override = os.environ.get("VIBE_PRINTING_APP_HTML")
    html_path = Path(override) if override else _BUNDLED_APP_HTML
    if not html_path.is_file():
        raise FileNotFoundError(
            f"MCP App bundle not found at {html_path}. Run npm run build inside vibe-printing/ui/."
        )
    return html_path.read_text(encoding="utf-8")


def _build_slice_args(
    *,
    model_path: str | None = None,
    filament: str | None = None,
    process: str | None = None,
    machine: str | None = None,
    manifest_path: str | None = None,
    plate_type: str | None = None,
    center_x: float | None = None,
    center_y: float | None = None,
    overrides: dict[str, Any] | None = None,
    algorithms_list: list[str | dict[str, Any]] | None = None,
    arrange: bool | None = None,
    engine: str | None = None,
    allow_excluded_material: bool = False,
    override_intent: bool = False,
    advisory_mode: str = "suggest",
    include_bodies: list[str] | None = None,
    exclude_bodies: list[str] | None = None,
    copies: int | None = None,
) -> dict[str, Any]:
    return slicer.slice_model(
        _settings(),
        model_path=model_path,
        filament=filament,
        process=process,
        machine=machine,
        manifest_path=manifest_path,
        plate_type=plate_type,
        center_x=center_x,
        center_y=center_y,
        overrides=overrides,
        algorithms=algorithms_list,
        arrange=arrange,
        engine=engine,
        allow_excluded_material=allow_excluded_material,
        override_intent=override_intent,
        advisory_mode=advisory_mode,
        include_bodies=include_bodies,
        exclude_bodies=exclude_bodies,
        copies=copies,
    ).to_dict()


@mcp.tool(meta=PANE_UI_META, structured_output=False)
def open_slicer_ui(
    model_path: str | None = None,
    sliced_file: str | None = None,
    filament: str | None = None,
    process: str | None = None,
    machine: str | None = None,
    layer: int | None = None,
) -> mcp_types.CallToolResult:
    """Open the interactive Slicer UI (3D plate + G-code layer viewer, presets, algorithms & OrcaSlicer handoff)."""
    s = _settings()
    ws = preview.workspace_overview(s)
    chosen_sliced = sliced_file
    chosen_model = model_path
    if not chosen_sliced and not chosen_model:
        if ws["sliced_jobs"]:
            chosen_sliced = ws["sliced_jobs"][0]["path"]
        elif ws["models"]:
            chosen_model = ws["models"][0]["path"]

    structured = {
        "view": "slicer_ui",
        "workspace": ws,
        "selected": {
            "model_path": chosen_model,
            "sliced_file": chosen_sliced,
            "filament": filament or ws["presets"]["defaults"].get("filament"),
            "process": process or ws["presets"]["defaults"].get("process"),
            "machine": machine or ws["presets"]["defaults"].get("machine"),
            "plate_type": ws["presets"]["defaults"].get("plate_type", "Textured PEI Plate"),
            "layer": layer,
        },
    }
    text = (
        f"Opened Slicer UI (model={chosen_model or 'none'}, sliced={chosen_sliced or 'none'}, "
        f"{len(ws['models'])} workspace models, {len(ws['sliced_jobs'])} recent jobs)."
    )
    return mcp_types.CallToolResult(
        content=[mcp_types.TextContent(type="text", text=text)],
        structuredContent=structured,
    )


@mcp.tool()
def open_in_slicer(
    file_path: str | None = None,
    model_path: str | None = None,
    manifest_path: str | None = None,
    filament: str | None = None,
    process: str | None = None,
    machine: str | None = None,
    plate_type: str | None = None,
    overrides: dict[str, Any] | None = None,
    algorithms: list[str | dict[str, Any]] | None = None,
    arrange: bool | None = None,
    engine: str = "orca",
    prepare: bool = True,
    isolated_datadir: bool = False,
    allow_excluded_material: bool = False,
    override_intent: bool = False,
    advisory_mode: str = "suggest",
    include_bodies: list[str] | None = None,
    exclude_bodies: list[str] | None = None,
    copies: int | None = None,
) -> dict[str, Any]:
    """Launch desktop OrcaSlicer (primary) or Bambu Studio GUI with a sliced project or pre-loaded model.

    include_bodies / exclude_bodies: optional body name filters applied when pre-slicing a multi-body .3mf (prepare=True).
    copies: optional copy count (>= 1) applied when pre-slicing (prepare=True).
    """
    return gui.open_in_slicer(
        _settings(),
        file_path=file_path,
        model_path=model_path,
        manifest_path=manifest_path,
        filament=filament,
        process=process,
        machine=machine,
        plate_type=plate_type,
        overrides=overrides,
        algorithms=algorithms,
        arrange=arrange,
        engine=engine,
        prepare=prepare,
        isolated_datadir=isolated_datadir,
        allow_excluded_material=allow_excluded_material,
        override_intent=override_intent,
        advisory_mode=advisory_mode,
        include_bodies=include_bodies,
        exclude_bodies=exclude_bodies,
        copies=copies,
    ).to_dict()


@mcp.tool(meta=INLINE_UI_META)
def slice_model(
    model_path: str | None = None,
    filament: str | None = None,
    process: str | None = None,
    machine: str | None = None,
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
) -> dict[str, Any]:
    """Headlessly slice an STL/3MF (or vibe-cading ManufacturingIntent / *.print.json) with OrcaSlicer.

    override_intent: False (default) preserves model designer settings from ManufacturingIntent / *.print.json;
    set True only when the user explicitly asks to deviate from designer metadata (material exclusions remain
    separately gated by allow_excluded_material).
    advisory_mode: 'suggest' (default: return geometry/material advisories without mutating settings) |
    'auto' (auto-apply safe parameter advisories, equivalent to algorithms=['geometry_auto']) | 'off'.
    include_bodies / exclude_bodies: optional body name filters for multi-body .3mf plates.
    copies: number of copies to duplicate and arrange on the build plate (>= 1; defaults to manifest layout.copies or 1),
    preserving embedded ManufacturingIntent, per-body reinforced_regions, and height-range modifiers.
    """
    return _build_slice_args(
        model_path=model_path,
        filament=filament,
        process=process,
        machine=machine,
        manifest_path=manifest_path,
        plate_type=plate_type,
        center_x=center_x,
        center_y=center_y,
        overrides=overrides,
        algorithms_list=algorithms,
        arrange=arrange,
        engine=engine,
        allow_excluded_material=allow_excluded_material,
        override_intent=override_intent,
        advisory_mode=advisory_mode,
        include_bodies=include_bodies,
        exclude_bodies=exclude_bodies,
        copies=copies,
    )


# --- App-only UI backend tools (hidden from model context) ------------------


@mcp.tool(meta=APP_ONLY_META)
def app_workspace_overview() -> dict[str, Any]:
    """Return workspace models, recent jobs, presets, algorithms, and desktop capabilities."""
    return preview.workspace_overview(_settings())


@mcp.tool(meta=APP_ONLY_META)
def app_inspect_model(
    model_path: str | None = None,
    sliced_file: str | None = None,
    max_tris: int = 8000,
) -> dict[str, Any]:
    """Return decimated 3D triangles, ManufacturingIntent metadata, and sliced layer index."""
    return preview.inspect_preview(
        _settings(),
        model_path=model_path,
        sliced_file=sliced_file,
        max_tris=max_tris,
    )


@mcp.tool(meta=APP_ONLY_META)
def app_get_gcode_layer(sliced_file: str, layer: int) -> dict[str, Any]:
    """Return 3D G-code toolpath segments grouped by feature for a single layer."""
    return preview.get_gcode_layer(_settings(), sliced_file=sliced_file, layer=layer)


@mcp.tool(meta=APP_ONLY_META)
def app_analyze_model(
    model_path: str | None = None,
    manifest_path: str | None = None,
    filament: str | None = None,
    process: str | None = None,
    machine: str | None = None,
    plate_type: str | None = None,
    overrides: dict[str, Any] | None = None,
    algorithms: list[str | dict[str, Any]] | None = None,
    override_intent: bool = False,
    include_bodies: list[str] | None = None,
    exclude_bodies: list[str] | None = None,
    copies: int | None = None,
) -> dict[str, Any]:
    """Run fast geometry + material preflight analysis for the Slicer UI."""
    return advisor.analyze_model(
        _settings(),
        model_path=model_path,
        manifest_path=manifest_path,
        filament=filament,
        process=process,
        machine=machine,
        plate_type=plate_type,
        overrides=overrides,
        algorithms=algorithms,
        override_intent=override_intent,
        include_bodies=include_bodies,
        exclude_bodies=exclude_bodies,
        copies=copies,
    ).to_dict()


@mcp.tool(meta=APP_ONLY_META)
def app_run_slice(
    model_path: str | None = None,
    filament: str | None = None,
    process: str | None = None,
    machine: str | None = None,
    manifest_path: str | None = None,
    plate_type: str | None = None,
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
) -> dict[str, Any]:
    """Run headless OrcaSlicer / Bambu slice directly from the Slicer UI."""
    return _build_slice_args(
        model_path=model_path,
        filament=filament,
        process=process,
        machine=machine,
        manifest_path=manifest_path,
        plate_type=plate_type,
        overrides=overrides,
        algorithms_list=algorithms,
        arrange=arrange,
        engine=engine,
        allow_excluded_material=allow_excluded_material,
        override_intent=override_intent,
        advisory_mode=advisory_mode,
        include_bodies=include_bodies,
        exclude_bodies=exclude_bodies,
        copies=copies,
    )


@mcp.tool(meta=APP_ONLY_META)
def app_inspect_preset(kind: str, name: str, diff_only: bool = True) -> dict[str, Any]:
    """Inspect a preset's inheritance diff or full resolved settings for the UI."""
    s = _settings()
    if diff_only:
        return presets.diff_preset(s, kind, name)
    return presets.inspect_preset(s, kind, name, resolved=True)


@mcp.tool(meta=APP_ONLY_META)
def app_search_settings(query: str, limit: int = 30) -> list[dict[str, str]]:
    """Search OrcaSlicer setting keys from the Slicer UI."""
    return presets.search_settings(query, limit=limit)


@mcp.tool(meta=APP_ONLY_META)
def app_generate_calibration_job(
    filament: str,
    mode: str = "both",
    pass_type: str = "yolo",
    process: str | None = None,
    machine: str | None = None,
    plate_type: str = "Textured PEI Plate",
    k_start: float = calibration.DEFAULT_PA_START,
    k_end: float = calibration.DEFAULT_PA_END,
    k_step: float = calibration.DEFAULT_PA_STEP,
    spool_id: str | None = None,
    direct_gcode: bool = False,
) -> dict[str, Any]:
    """Generate a Flow Ratio / Pressure Advance calibration plate directly from the Slicer UI."""
    return calibration.generate_calibration_job(
        _settings(),
        filament=filament,
        mode=mode,
        pass_type=pass_type,
        process=process,
        machine=machine,
        plate_type=plate_type,
        k_start=k_start,
        k_end=k_end,
        k_step=k_step,
        spool_id=spool_id,
        direct_gcode=direct_gcode,
    ).to_dict()


@mcp.tool(meta=APP_ONLY_META)
def app_analyze_calibration_capture(
    sliced_file: str | None = None,
    manifest_path: str | None = None,
    camera_source: str = "auto",
    image_path: str | None = None,
    camera_url: str | None = None,
    ensure_light: bool = True,
) -> dict[str, Any]:
    """Run vision calibration analysis from the Slicer UI."""
    return calibration_cv.analyze_calibration_capture(
        _settings(),
        sliced_file=sliced_file,
        manifest_path=manifest_path,
        camera_source=camera_source,
        image_path=image_path,
        camera_url=camera_url,
        ensure_light=ensure_light,
    )


@mcp.tool(meta=APP_ONLY_META)
def app_apply_calibration_result(
    filament_preset: str,
    flow_ratio: float | None = None,
    pressure_advance: float | None = None,
    new_preset_name: str | None = None,
    nozzle_diameter: str = "0.4",
    spool_id: str | None = None,
    sensor: str = "vision_camera",
    confidence: float | None = None,
    calibration_id: str | None = None,
    contact_sheet_path: str | None = None,
    dry_run: bool = False,
    user_confirmed: bool = False,
) -> dict[str, Any]:
    """Preview or apply calibration results from the Slicer UI (requires explicit user confirmation)."""
    return calibration.apply_calibration_result(
        _settings(),
        filament_preset=filament_preset,
        flow_ratio=flow_ratio,
        pressure_advance=pressure_advance,
        new_preset_name=new_preset_name,
        nozzle_diameter=nozzle_diameter,
        spool_id=spool_id,
        sensor=sensor,
        confidence=confidence,
        calibration_id=calibration_id,
        contact_sheet_path=contact_sheet_path,
        dry_run=dry_run,
        user_confirmed=user_confirmed,
    )


@mcp.tool()
def compare_slices(
    model_path: str,
    filament: str,
    variants: list[dict[str, Any]],
    process: str | None = None,
    machine: str | None = None,
    plate_type: str | None = None,
    engine: str | None = None,
    override_intent: bool = False,
    include_bodies: list[str] | None = None,
    exclude_bodies: list[str] | None = None,
    copies: int | None = None,
) -> list[dict[str, Any]]:
    """Slice a model across multiple algorithm/setting variants side-by-side to compare time and filament.

    include_bodies / exclude_bodies: optional body name filters for multi-body .3mf plates (also overrideable per variant).
    copies: optional copy count (>= 1; also overrideable per variant).
    """
    return slicer.compare_slices(
        _settings(),
        model_path=model_path,
        filament=filament,
        variants=variants,
        process=process,
        machine=machine,
        plate_type=plate_type,
        engine=engine,
        override_intent=override_intent,
        include_bodies=include_bodies,
        exclude_bodies=exclude_bodies,
        copies=copies,
    )


@mcp.tool()
def package_gcode(
    gcode_path: str,
    output_name: str | None = None,
    filament_type: str = "PLA",
    filament_name: str = "Generic PLA @BBL X1C",
    nozzle_temp: int = 220,
    bed_temp: int = 55,
    plate_type: str = "Textured PEI Plate",
) -> dict[str, Any]:
    """Package standalone/FullControl G-code into a Bambu-ready .gcode.3mf for Bambu Connect or LAN start_print."""
    s = _settings()
    src = Path(gcode_path)
    if not src.is_absolute():
        src = (s.workspace_root / src).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"G-code file not found: {gcode_path}")
    out_dir = s.output_dir / time.strftime("%Y%m%d-%H%M%S")
    stem = output_name or src.stem
    out_file = out_dir / f"{stem}.gcode.3mf"
    algorithms.package_gcode_to_3mf(
        src.read_text(encoding="utf-8", errors="ignore"),
        out_file,
        filament_type=filament_type,
        filament_name=filament_name,
        nozzle_temp=nozzle_temp,
        bed_temp=bed_temp,
        plate_type=plate_type,
    )
    return {"sliced_file": str(out_file), "job": slicer.read_sliced_summary(str(out_file))}


# --- Printer status, AMS & print handoff ------------------------------------


@mcp.tool()
def printer_status() -> dict[str, Any]:
    """Current printer state, progress, temperatures, commanded fans, chamber light, stage, and decoded HMS errors."""
    s = _settings()
    return bambu_lan.summarize_monitor_telemetry(bambu_lan.get_state(s), s)


@mcp.tool()
def list_ams() -> list[dict[str, Any]]:
    """Filaments currently loaded in each AMS slot and the external spool holder."""
    return bambu_lan.summarize_ams(bambu_lan.get_state(_settings()))


@mcp.tool()
def send_to_bambu_connect(
    sliced_file: str,
    name: str | None = None,
    spool_id: str | None = None,
    ams_slot: int | None = None,
    ams_unit: int = 1,
) -> dict[str, Any]:
    """Open a sliced .gcode.3mf in Bambu Connect so the user can press Print in cloud mode."""
    s = _settings()
    inv_check: dict[str, Any] | None = None
    try:
        inv_check = inventory.check_filament_for_job(
            s,
            sliced_file,
            spool_id=spool_id,
            ams_slot=ams_slot,
            ams_unit=ams_unit,
        )
    except Exception as exc:  # noqa: BLE001
        inv_check = {"error": str(exc), "warnings": [f"Pre-print inventory check skipped: {exc}"]}
    url = bambu_connect.send(sliced_file, name)
    return {
        "opened_in_bambu_connect": True,
        "file": str(Path(sliced_file).resolve()),
        "url": url,
        "job": slicer.read_sliced_summary(sliced_file),
        "inventory_check": inv_check,
    }


@mcp.tool()
def start_print(
    sliced_file: str,
    ams_slot: int,
    ams_unit: int = 1,
    user_confirmed: bool = False,
    allow_filament_mismatch: bool = False,
    allow_low_filament: bool = False,
    spool_id: str | None = None,
    bed_leveling: bool = True,
) -> dict[str, Any]:
    """Upload a .gcode.3mf over FTPS and start printing (requires user_confirmed=True + LAN/Developer mode)."""
    cancel_ev = _CURRENT_CANCEL_EVENT.get()
    bambu_lan._check_cancelled(cancel_ev, "pre_validation")
    if not user_confirmed:
        raise PermissionError("Refusing to start: get the user's explicit yes in chat first, then pass user_confirmed=True.")
    path = Path(sliced_file).resolve()
    if not path.is_file() or not path.name.endswith(".gcode.3mf"):
        raise FileNotFoundError(f"Not a sliced .gcode.3mf: {sliced_file}")
    summary = slicer.read_sliced_summary(str(path))
    s = _settings()

    if ams_slot == 0:
        tray_index = 254
    elif 1 <= ams_slot <= 4 and ams_unit >= 1:
        tray_index = (ams_unit - 1) * 4 + (ams_slot - 1)
    else:
        raise ValueError("ams_slot must be 1-4, or 0 for the external spool")

    bambu_lan._check_cancelled(cancel_ev, "pre_inventory_check")
    inv_check = inventory.check_filament_for_job(
        s,
        str(path),
        spool_id=spool_id,
        tray_index=tray_index,
    )
    if (
        inv_check.get("match_source") in {"spool_id", "tray_binding"}
        and not inv_check.get("is_multi_filament")
        and inv_check.get("sufficient") is False
        and not allow_low_filament
    ):
        raise ValueError(
            f"Insufficient filament on spool {inv_check['spool_id']!r}: "
            f"{inv_check['remaining_g']:.1f}g remaining, but job requires {inv_check['required_g']:.1f}g "
            f"(short by {inv_check['shortfall_g']:.1f}g). Pass allow_low_filament=True to override."
        )

    bambu_lan._check_cancelled(cancel_ev, "pre_printer_state")
    if cancel_ev is not None:
        gs_sig = inspect.signature(bambu_lan.get_state)
        if "cancel_event" in gs_sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in gs_sig.parameters.values()
        ):
            state = bambu_lan.get_state(s, cancel_event=cancel_ev)
        else:
            state = bambu_lan.get_state(s)
    else:
        state = bambu_lan.get_state(s)
    status = bambu_lan.summarize_status(state, s)
    if status["state"] not in IDLE_STATES:
        raise RuntimeError(f"Printer is {status['state']} (job {status['job']!r}); not starting another print.")

    trays = {t["tray_index"]: t for t in bambu_lan.summarize_ams(state)}
    tray = trays.get(tray_index)
    if tray is None:
        raise ValueError(f"No slot with tray index {tray_index}. Loaded: {list(trays.values())}")
    loaded = (tray["type"] or "").upper()
    wanted = (summary["filament_type"] or "").upper()
    if loaded != wanted and not allow_filament_mismatch:
        raise ValueError(
            f"Slot {ams_slot} holds {tray['type']!r} ({tray['name']}), but job was sliced for {summary['filament_type']!r}."
        )

    bambu_lan._check_cancelled(cancel_ev, "pre_start_print")
    done_ev = threading.Event()
    with _CANCEL_LOCK:
        _CRITICAL_CLEANUPS.add(done_ev)
    try:
        if cancel_ev is not None:
            sig = inspect.signature(bambu_lan.start_print)
            if "cancel_event" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                result = bambu_lan.start_print(
                    s,
                    str(path),
                    tray_index,
                    bed_leveling=bed_leveling,
                    cancel_event=cancel_ev,
                )
            else:
                result = bambu_lan.start_print(s, str(path), tray_index, bed_leveling=bed_leveling)
        else:
            result = bambu_lan.start_print(s, str(path), tray_index, bed_leveling=bed_leveling)
    finally:
        done_ev.set()
        with _CANCEL_LOCK:
            _CRITICAL_CLEANUPS.discard(done_ev)
    return {"job": summary, "slot": tray, "printer": result, "inventory_check": inv_check}


@mcp.tool()
def pause_print(by_monitor: bool = False, session_id: str | None = None) -> dict[str, Any]:
    """Pause the current print (verifies MQTT ACK + PAUSE post-state; detects Cloud-mode rejection)."""
    s = _settings()
    res = bambu_lan.simple_command(s, "pause")
    if by_monitor:
        if res.get("confirmed"):
            monitor.mark_paused_by_monitor(s, session_id=session_id)
        elif res.get("auth_rejected"):
            monitor.mark_write_control_rejected(s, session_id=session_id)
    return res


@mcp.tool()
def resume_print() -> dict[str, Any]:
    """Resume a paused print (verifies MQTT ACK + RUNNING/PREPARE post-state)."""
    return bambu_lan.simple_command(_settings(), "resume")


@mcp.tool()
def stop_print(user_confirmed: bool = False) -> dict[str, Any]:
    """Cancel the current print (requires user_confirmed=True; never call autonomously)."""
    if not user_confirmed:
        raise PermissionError("Confirm with the user before cancelling, then pass user_confirmed=True.")
    return bambu_lan.simple_command(_settings(), "stop")


# --- Live camera, chamber light & adaptive print monitoring -----------------


@mcp.tool()
def capture_snapshot(
    save_path: str | None = None,
    frames: int = 1,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Capture 1-5 live JPEG frame(s) from the Bambu P1S LAN camera (port 6000) and close socket cleanly."""
    s = _settings()
    out_dir = s.workspace_root / ".runtime" / "monitor" / "snapshots"
    explicit = None
    if save_path:
        p = Path(save_path)
        explicit = p.resolve() if p.is_absolute() else (s.workspace_root / p).resolve()
    saved = bambu_cam.capture_to_files(
        s,
        out_dir,
        prefix="snapshot",
        count=frames,
        timeout=timeout,
        spacing_s=2.0 if frames > 1 else 0.0,
        save_path=explicit,
    )
    telemetry: dict[str, Any] | None = None
    try:
        telemetry = bambu_lan.get_monitor_telemetry(s)
    except Exception:  # noqa: BLE001
        pass
    return {"frames": saved, "telemetry": telemetry}


@mcp.tool()
def set_chamber_light(on: bool) -> dict[str, Any]:
    """Turn the P1S chamber LED on or off via MQTT ledctrl and verify lights_report."""
    return bambu_lan.set_chamber_light(_settings(), on=on)


@mcp.tool()
def start_print_monitor(
    sliced_file: str | None = None,
    auto_pause: bool = True,
    light_policy: str = "keep_on",
    session_id: str | None = None,
    notes: str | None = None,
    known_issues: list[str] | None = None,
    spool_id: str | None = None,
    ams_slot: int | None = None,
    ams_unit: int = 1,
) -> dict[str, Any]:
    """Start an adaptive print monitoring session (pre-flight probes + 3MF risk profile + cadence plan).

    light_policy: 'keep_on' (default, turn on once & restore at end) | 'flash_and_restore' | 'manual'.
    """
    return monitor.start_monitor(
        _settings(),
        sliced_file=sliced_file,
        auto_pause=auto_pause,
        light_policy=light_policy,
        session_id=session_id,
        notes=notes,
        known_issues=known_issues,
        spool_id=spool_id,
        ams_slot=ams_slot,
        ams_unit=ams_unit,
    )


@mcp.tool()
def monitor_check(
    session_id: str | None = None,
    force_vision: bool = False,
) -> dict[str, Any]:
    """Run one adaptive Tier-0 (MQTT) + Tier-1 (Camera + local CV) check and return next decision & composite path."""
    return monitor.monitor_check(_settings(), session_id=session_id, force_vision=force_vision)


@mcp.tool()
def record_monitor_verdict(
    verdict: str,
    confidence: float,
    tier: int,
    failure_modes: list[str] | None = None,
    evidence: str = "",
    session_id: str | None = None,
) -> dict[str, Any]:
    """Record a vision subagent verdict ('ok'|'occluded'|'warn'|'suspect'|'fail_moderate'|'fail_critical') and get next action."""
    return monitor.record_verdict(
        _settings(),
        verdict=verdict,
        confidence=confidence,
        tier=tier,
        failure_modes=failure_modes,
        evidence=evidence,
        session_id=session_id,
    )


@mcp.tool()
def acknowledge_monitor_issue(
    note: str,
    session_id: str | None = None,
    clear_strikes: bool = True,
) -> dict[str, Any]:
    """Record a user-approved cosmetic defect so future vision checks don't re-flag it unless worsening."""
    return monitor.acknowledge_issue(
        _settings(),
        note=note,
        session_id=session_id,
        clear_strikes=clear_strikes,
    )


@mcp.tool()
def stop_print_monitor(
    session_id: str | None = None,
    restore_light: bool = True,
) -> dict[str, Any]:
    """End an active print monitoring session, optionally restoring the chamber light, and return a summary."""
    return monitor.stop_monitor(_settings(), session_id=session_id, restore_light=restore_light)


# --- Filament spool inventory, hygroscopic health & Spoolman sync -----------


@mcp.tool()
def list_spools(
    material: str | None = None,
    preset: str | None = None,
    status: str | None = "active",
    location_kind: str | None = None,
    include_health: bool = True,
) -> list[dict[str, Any]]:
    """List tracked filament spools with optional filtering and hygroscopic moisture health."""
    return inventory.list_spools(
        _settings(),
        material=material,
        preset=preset,
        status=status,
        location_kind=location_kind,
        include_health=include_health,
    )


@mcp.tool()
def add_spool(
    name: str,
    material_type: str,
    brand: str = "",
    color_name: str = "",
    color_hex: str | None = None,
    diameter_mm: float = 1.75,
    density_g_cm3: float | None = None,
    initial_weight_g: float = 1000.0,
    empty_spool_weight_g: float | None = None,
    remaining_g: float | None = None,
    gross_weight_g: float | None = None,
    filament_preset: str | None = None,
    ams_slot: int | None = None,
    ams_unit: int = 1,
    location_kind: str | None = None,
    location_label: str | None = None,
    storage_env: str | None = None,
    rfid_uid: str | None = None,
    lot_number: str | None = None,
    notes: str = "",
    spool_id: str | None = None,
    spoolman_id: int | None = None,
) -> dict[str, Any]:
    """Add a filament spool to local inventory (supports scale gross_weight_g, AMS binding, RFID, and storage_env)."""
    return inventory.add_spool(
        _settings(),
        name=name,
        material_type=material_type,
        brand=brand,
        color_name=color_name,
        color_hex=color_hex,
        diameter_mm=diameter_mm,
        density_g_cm3=density_g_cm3,
        initial_weight_g=initial_weight_g,
        empty_spool_weight_g=empty_spool_weight_g,
        remaining_g=remaining_g,
        gross_weight_g=gross_weight_g,
        filament_preset=filament_preset,
        ams_slot=ams_slot,
        ams_unit=ams_unit,
        location_kind=location_kind,
        location_label=location_label,
        storage_env=storage_env,
        rfid_uid=rfid_uid,
        lot_number=lot_number,
        notes=notes,
        spool_id=spool_id,
        spoolman_id=spoolman_id,
    )


@mcp.tool()
def update_spool(
    spool_id: str,
    name: str | None = None,
    brand: str | None = None,
    material_type: str | None = None,
    color_name: str | None = None,
    color_hex: str | None = None,
    diameter_mm: float | None = None,
    density_g_cm3: float | None = None,
    initial_weight_g: float | None = None,
    empty_spool_weight_g: float | None = None,
    remaining_g: float | None = None,
    gross_weight_g: float | None = None,
    filament_preset: str | None = None,
    rfid_uid: str | None = None,
    lot_number: str | None = None,
    status: str | None = None,
    notes: str | None = None,
    ams_slot: int | None = None,
    ams_unit: int = 1,
    unbind: bool = False,
    location_kind: str | None = None,
    location_label: str | None = None,
    storage_env: str | None = None,
) -> dict[str, Any]:
    """Update spool metadata, scale weigh-in (gross_weight_g), AMS binding/unbinding, storage_env, or status."""
    return inventory.update_spool(
        _settings(),
        spool_id,
        name=name,
        brand=brand,
        material_type=material_type,
        color_name=color_name,
        color_hex=color_hex,
        diameter_mm=diameter_mm,
        density_g_cm3=density_g_cm3,
        initial_weight_g=initial_weight_g,
        empty_spool_weight_g=empty_spool_weight_g,
        remaining_g=remaining_g,
        gross_weight_g=gross_weight_g,
        filament_preset=filament_preset,
        rfid_uid=rfid_uid,
        lot_number=lot_number,
        status=status,
        notes=notes,
        ams_slot=ams_slot,
        ams_unit=ams_unit,
        unbind=unbind,
        location_kind=location_kind,
        location_label=location_label,
        storage_env=storage_env,
    )


@mcp.tool()
def sync_ams_spools(
    sync_remain: bool = False,
    unbind_empty: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Reconcile live Bambu AMS RFID/slots/humidity telemetry with local spool inventory."""
    return inventory.sync_ams_spools(
        _settings(),
        sync_remain=sync_remain,
        unbind_empty=unbind_empty,
        dry_run=dry_run,
    )


@mcp.tool()
def log_spool_drying(
    spool_id: str,
    temp_c: float,
    duration_h: float,
    notes: str = "",
) -> dict[str, Any]:
    """Log a filament drying cycle and reset the spool's accumulated moisture exposure ratio to 0."""
    return inventory.log_spool_drying(
        _settings(),
        spool_id,
        temp_c=temp_c,
        duration_h=duration_h,
        notes=notes,
    )


@mcp.tool()
def record_spool_usage(
    spool_id: str,
    grams_used: float,
    job_name: str = "",
    job_id: str | None = None,
) -> dict[str, Any]:
    """Deduct consumed filament grams from a spool with optional job_id idempotency and Spoolman write-through."""
    return inventory.record_spool_usage(
        _settings(),
        spool_id,
        grams_used,
        job_name=job_name,
        job_id=job_id,
    )


@mcp.tool()
def check_filament_for_job(
    sliced_file: str,
    spool_id: str | None = None,
    ams_slot: int | None = None,
    ams_unit: int = 1,
) -> dict[str, Any]:
    """Check whether a target spool or AMS slot has enough filament and healthy moisture for a .gcode.3mf job."""
    return inventory.check_filament_for_job(
        _settings(),
        sliced_file,
        spool_id=spool_id,
        ams_slot=ams_slot,
        ams_unit=ams_unit,
    )


@mcp.tool()
def sync_spoolman(
    direction: str = "pull",
    force: bool = False,
) -> dict[str, Any]:
    """Synchronize local spool inventory with a configured Spoolman server ('pull' or 'push')."""
    return spoolman.sync_with_spoolman(_settings(), direction=direction, force=force)


# --- Vision Auto-Calibration (Flow Ratio & Pressure Advance) ----------------


@mcp.tool()
def list_camera_sources() -> list[dict[str, Any]]:
    """List available surface_image camera sources (Bambu P1S LAN port-6000, HTTP snapshot, USB macro, local photo)."""
    return camera.list_camera_sources(_settings())


@mcp.tool(meta=INLINE_UI_META)
def generate_calibration_job(
    filament: str,
    mode: str = "both",
    pass_type: str = "yolo",
    flow_deltas: list[float] | None = None,
    k_values: list[float] | None = None,
    k_start: float = calibration.DEFAULT_PA_START,
    k_end: float = calibration.DEFAULT_PA_END,
    k_step: float = calibration.DEFAULT_PA_STEP,
    process: str | None = None,
    machine: str | None = None,
    plate_type: str = "Textured PEI Plate",
    nozzle_diameter: float | None = None,
    spool_id: str | None = None,
    engine: str | None = None,
    direct_gcode: bool = False,
) -> dict[str, Any]:
    """Generate and slice a Flow Ratio (YOLO/Fine) and/or Pressure Advance (K chevron) calibration .gcode.3mf for P1S/X1/A1.

    mode: 'both' (default) | 'flow' | 'pressure_advance'.
    pass_type: 'yolo' (-6%..+6% in 2% steps) | 'fine' (-4%..+4% in 1% steps) | 'custom' (with flow_deltas).
    """
    return calibration.generate_calibration_job(
        _settings(),
        filament=filament,
        mode=mode,
        pass_type=pass_type,
        flow_deltas=flow_deltas,
        k_values=k_values,
        k_start=k_start,
        k_end=k_end,
        k_step=k_step,
        process=process,
        machine=machine,
        plate_type=plate_type,
        nozzle_diameter=nozzle_diameter,
        spool_id=spool_id,
        engine=engine,
        direct_gcode=direct_gcode,
    ).to_dict()


@mcp.tool()
def analyze_calibration_capture(
    sliced_file: str | None = None,
    manifest_path: str | None = None,
    camera_source: str = "auto",
    image_path: str | None = None,
    camera_url: str | None = None,
    usb_index: int = 0,
    ensure_light: bool = True,
    plate_corners_norm: list[list[float]] | None = None,
    timeout: float = 12.0,
) -> dict[str, Any]:
    """Capture or load a photo of a printed calibration plate, rectify, score Flow & PA candidates, and build a contact sheet.

    camera_source: 'auto' | 'bambu_lan' | 'file' | 'http' | 'usb'.
    Inspect the returned contact_sheet_path visually before confirming preset changes with apply_calibration_result.
    """
    return calibration_cv.analyze_calibration_capture(
        _settings(),
        sliced_file=sliced_file,
        manifest_path=manifest_path,
        camera_source=camera_source,
        image_path=image_path,
        camera_url=camera_url,
        usb_index=usb_index,
        ensure_light=ensure_light,
        plate_corners_norm=plate_corners_norm,
        timeout=timeout,
    )


@mcp.tool()
def apply_calibration_result(
    filament_preset: str,
    flow_ratio: float | None = None,
    flow_delta: float | None = None,
    pressure_advance: float | None = None,
    enable_pressure_advance: bool = True,
    new_preset_name: str | None = None,
    nozzle_diameter: str = "0.4",
    spool_id: str | None = None,
    sensor: str = "vision_camera",
    confidence: float | None = None,
    calibration_id: str | None = None,
    contact_sheet_path: str | None = None,
    notes: str = "",
    dry_run: bool = False,
    user_confirmed: bool = False,
) -> dict[str, Any]:
    """Preview (dry_run=True) or apply (user_confirmed=True) calibrated flow_ratio & pressure_advance to a filament preset and spool inventory.

    System presets are never mutated directly; pass new_preset_name to clone into user profiles.
    """
    return calibration.apply_calibration_result(
        _settings(),
        filament_preset=filament_preset,
        flow_ratio=flow_ratio,
        flow_delta=flow_delta,
        pressure_advance=pressure_advance,
        enable_pressure_advance=enable_pressure_advance,
        new_preset_name=new_preset_name,
        nozzle_diameter=nozzle_diameter,
        spool_id=spool_id,
        sensor=sensor,
        confidence=confidence,
        calibration_id=calibration_id,
        contact_sheet_path=contact_sheet_path,
        notes=notes,
        dry_run=dry_run,
        user_confirmed=user_confirmed,
    )


def _is_benign_stdio_error(exc: BaseException) -> bool:
    """Return True if *exc* (or every leaf of a BaseExceptionGroup) is a clean transport/cancel shutdown."""
    if isinstance(exc, BaseExceptionGroup):
        return bool(exc.exceptions) and all(_is_benign_stdio_error(sub) for sub in exc.exceptions)
    if isinstance(
        exc,
        (
            BrokenPipeError,
            EOFError,
            ConnectionError,
            KeyboardInterrupt,
            anyio.ClosedResourceError,
            anyio.BrokenResourceError,
            anyio.get_cancelled_exc_class(),
        ),
    ):
        return True
    if isinstance(exc, OSError):
        err_no = getattr(exc, "errno", None)
        win_err = getattr(exc, "winerror", None)
        if err_no in _BENIGN_PIPE_ERRNOS or win_err in _BENIGN_PIPE_ERRNOS:
            return True
    return False


def _write_stdout_bytes(buf: Any, data: bytes) -> None:
    buf.write(data)
    buf.flush()


@contextlib.asynccontextmanager
async def _hardened_stdio_server(
    stdin: anyio.AsyncFile[str] | None = None,
    stdout: anyio.AsyncFile[str] | None = None,
):
    """Hardened MCP stdio transport resilient to mid-call cancellation and abrupt Windows/POSIX pipe closes."""
    raw_stdin_buf = sys.stdin.buffer if stdin is None else None
    raw_stdout_buf = sys.stdout.buffer if stdout is None else None

    read_stream_writer: MemoryObjectSendStream[SessionMessage | Exception]
    read_stream: MemoryObjectReceiveStream[SessionMessage | Exception]
    write_stream: MemoryObjectSendStream[SessionMessage]
    write_stream_reader: MemoryObjectReceiveStream[SessionMessage]

    read_stream_writer, read_stream = anyio.create_memory_object_stream(0)
    write_stream, write_stream_reader = anyio.create_memory_object_stream(0)

    _clear_early_cancellations()

    line_queue: asyncio.Queue[bytes | BaseException] | None = None
    stop_pump = threading.Event()
    if stdin is None:
        assert raw_stdin_buf is not None
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is not None:
            line_queue = asyncio.Queue()

            def _stdin_pump() -> None:
                assert raw_stdin_buf is not None
                assert line_queue is not None
                raw_fd: int | None = None
                try:
                    raw_fd = sys.stdin.fileno()
                except (AttributeError, io.UnsupportedOperation, OSError, ValueError):
                    raw_fd = None

                if raw_fd is not None:
                    # Read directly from the OS file descriptor so interpreter shutdown never hits
                    # Python 3.13's _enter_buffered_busy abort on a locked BufferedReader when stdout closes first.
                    buf = bytearray()
                    while not stop_pump.is_set():
                        try:
                            chunk = os.read(raw_fd, 65536)
                        except BaseException as pump_exc:  # noqa: BLE001
                            with contextlib.suppress(RuntimeError):
                                running_loop.call_soon_threadsafe(line_queue.put_nowait, pump_exc)
                            return
                        if not chunk:
                            if buf:
                                with contextlib.suppress(RuntimeError):
                                    running_loop.call_soon_threadsafe(line_queue.put_nowait, bytes(buf))
                                buf.clear()
                            with contextlib.suppress(RuntimeError):
                                running_loop.call_soon_threadsafe(line_queue.put_nowait, b"")
                            return
                        buf.extend(chunk)
                        while True:
                            nl = buf.find(b"\n")
                            if nl < 0:
                                break
                            line_bytes = bytes(buf[: nl + 1])
                            del buf[: nl + 1]
                            with contextlib.suppress(RuntimeError):
                                running_loop.call_soon_threadsafe(line_queue.put_nowait, line_bytes)
                    return

                while not stop_pump.is_set():
                    try:
                        raw_line = raw_stdin_buf.readline()
                    except BaseException as pump_exc:  # noqa: BLE001
                        with contextlib.suppress(RuntimeError):
                            running_loop.call_soon_threadsafe(line_queue.put_nowait, pump_exc)
                        return
                    with contextlib.suppress(RuntimeError):
                        running_loop.call_soon_threadsafe(line_queue.put_nowait, raw_line)
                    if not raw_line:
                        return

            # Daemon thread ensures a blocked stdin.readline() never prevents process exit if stdout closes first.
            threading.Thread(target=_stdin_pump, name="vibe-printing-stdin", daemon=True).start()

    async def _next_stdin_line() -> str:
        if stdin is not None:
            return await stdin.readline()
        if line_queue is not None:
            item = await line_queue.get()
            if isinstance(item, BaseException):
                raise item
            return item.decode("utf-8", errors="replace") if item else ""
        assert raw_stdin_buf is not None
        raw = await anyio.to_thread.run_sync(raw_stdin_buf.readline, abandon_on_cancel=True)
        return raw.decode("utf-8", errors="replace") if raw else ""

    async def _emit_stdout_line(payload: str) -> None:
        if stdout is not None:
            await stdout.write(payload + "\n")
            await stdout.flush()
            return
        assert raw_stdout_buf is not None
        await anyio.to_thread.run_sync(
            _write_stdout_bytes,
            raw_stdout_buf,
            (payload + "\n").encode("utf-8"),
            abandon_on_cancel=True,
        )

    try:
        async with anyio.create_task_group() as tg:
            async def stdin_reader() -> None:
                try:
                    async with read_stream_writer:
                        while True:
                            line = await _next_stdin_line()
                            if not line:
                                break
                            if not line.strip():
                                continue
                            try:
                                message = mcp_types.JSONRPCMessage.model_validate_json(line)
                            except Exception as exc:  # noqa: BLE001
                                try:
                                    await read_stream_writer.send(exc)
                                except (anyio.ClosedResourceError, anyio.BrokenResourceError):
                                    break
                                continue

                            root_msg = message.root
                            if (
                                isinstance(root_msg, mcp_types.JSONRPCNotification)
                                and root_msg.method == "notifications/cancelled"
                                and isinstance(root_msg.params, dict)
                            ):
                                _mark_request_cancelled(root_msg.params.get("requestId"))

                            try:
                                await read_stream_writer.send(SessionMessage(message))
                            except (anyio.ClosedResourceError, anyio.BrokenResourceError):
                                break
                except (
                    anyio.ClosedResourceError,
                    anyio.BrokenResourceError,
                    BrokenPipeError,
                    EOFError,
                    OSError,
                    ValueError,
                ):
                    await anyio.lowlevel.checkpoint()
                finally:
                    _cancel_all_active_requests()

            async def stdout_writer() -> None:
                try:
                    async with write_stream_reader:
                        async for session_message in write_stream_reader:
                            try:
                                payload = session_message.message.model_dump_json(by_alias=True, exclude_none=True)
                            except Exception as ser_exc:  # noqa: BLE001
                                try:
                                    sys.stderr.write(f"vibe-printing-mcp: failed to serialize JSON-RPC response: {ser_exc}\n")
                                    sys.stderr.flush()
                                except (OSError, ValueError):
                                    pass
                                continue
                            await _emit_stdout_line(payload)
                except (
                    anyio.ClosedResourceError,
                    anyio.BrokenResourceError,
                    BrokenPipeError,
                    OSError,
                    ValueError,
                ):
                    _cancel_all_active_requests()
                    tg.cancel_scope.cancel()
                    await anyio.lowlevel.checkpoint()

            tg.start_soon(stdin_reader)
            tg.start_soon(stdout_writer)
            try:
                yield read_stream, write_stream
            finally:
                _cancel_all_active_requests()
                tg.cancel_scope.cancel()
    finally:
        stop_pump.set()
        _clear_early_cancellations()


async def _run_stdio_hardened() -> None:
    async with _hardened_stdio_server() as (read_stream, write_stream):
        await mcp._mcp_server.run(
            read_stream,
            write_stream,
            mcp._mcp_server.create_initialization_options(),
        )


def _drain_critical_cleanups(timeout_s: float = 10.5) -> None:
    """Wait briefly for any in-flight start_print cancellation rollback before process exit."""
    with _CANCEL_LOCK:
        pending = list(_CRITICAL_CLEANUPS)
    if not pending:
        return
    deadline = time.monotonic() + timeout_s
    for ev in pending:
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        ev.wait(rem)


def main() -> None:
    s = _settings()
    s.output_dir.mkdir(parents=True, exist_ok=True)
    try:
        anyio.run(_run_stdio_hardened)
    except BaseException as exc:
        if not _is_benign_stdio_error(exc):
            raise
    finally:
        _cancel_all_active_requests()
        _drain_critical_cleanups(timeout_s=10.5)
        bambu_lan.close_monitor_bridges()
        # Prevent Python interpreter teardown from printing noisy OSError on a broken Windows stdout pipe.
        try:
            sys.stdout.flush()
        except (OSError, ValueError):
            try:
                sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
            except OSError:
                pass


if __name__ == "__main__":
    main()
