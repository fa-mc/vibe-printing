"""Desktop slicer GUI handoff for OrcaSlicer (primary) and Bambu Studio (lightweight)."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import slicer, threemf
from .config import Settings


@dataclass
class GuiLaunchResult:
    launched: bool
    engine: str
    file: str
    command: list[str]
    pid: int | None = None
    prepared_from: str | None = None
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _resolve_existing_file(settings: Settings, raw_path: str) -> Path:
    p = Path(raw_path)
    resolved = p.resolve() if p.is_absolute() else (settings.workspace_root / p).resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"File not found: {raw_path}")
    return resolved


def build_launch_command(
    settings: Settings,
    target_file: Path,
    *,
    engine: str = "orca",
    isolated_datadir: bool = False,
) -> tuple[list[str], list[str]]:
    """Build the desktop GUI command line for OrcaSlicer or Bambu Studio."""
    chosen = (engine or settings.default_engine or "orca").lower()
    notes: list[str] = []
    if chosen == "orca":
        if not settings.orca_exe:
            raise FileNotFoundError(
                "OrcaSlicer executable not found. Set ORCA_SLICER_EXE or place portable OrcaSlicer under .runtime/orcaslicer/."
            )
        cmd = [str(settings.orca_exe)]
        # Only pass --datadir when isolated_datadir is explicitly requested or already initialized,
        # so an empty datadir doesn't trap the user in OrcaSlicer's first-run setup wizard.
        conf_exists = (settings.orca_datadir / "OrcaSlicer.conf").is_file()
        if isolated_datadir and conf_exists:
            cmd += ["--datadir", str(settings.orca_datadir)]
        elif isolated_datadir:
            settings.orca_datadir.mkdir(parents=True, exist_ok=True)
            cmd += ["--datadir", str(settings.orca_datadir)]
            notes.append("Using isolated --datadir for OrcaSlicer GUI.")
        cmd.append(str(target_file))
        return cmd, notes

    if chosen == "bambu":
        if not settings.bambu_exe:
            raise FileNotFoundError(
                "Bambu Studio executable not found. Set BAMBU_STUDIO_EXE or install Bambu Studio."
            )
        notes.append(
            "Opened directly in Bambu Studio (preset sync uses project_settings.config inside the .3mf)."
        )
        return [str(settings.bambu_exe), str(target_file)], notes

    raise ValueError(f"Unsupported slicer engine {engine!r}; expected 'orca' or 'bambu'.")


def _spawn_detached(cmd: list[str], cwd: Path) -> int | None:
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    return proc.pid


def open_in_slicer(
    settings: Settings,
    *,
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
    dry_run: bool = False,
) -> GuiLaunchResult:
    """Open a sliced .gcode.3mf or CAD model in OrcaSlicer GUI (primary) or Bambu Studio.

    When opening an unsliced model/manifest with presets or overrides (and ``prepare=True``),
    slices a project ``.gcode.3mf`` first so machine/process/filament settings, overrides,
    and ``different_settings_to_system`` arrive pre-loaded inside the slicer UI ready for seam
    or support painting.
    """
    chosen = (engine or settings.default_engine or "orca").lower()
    if copies is not None:
        copies = threemf.validate_copies(copies)
    notes: list[str] = []
    prepared_from: str | None = None

    if file_path:
        target = _resolve_existing_file(settings, file_path)
        if include_bodies is not None or exclude_bodies is not None or (copies is not None and copies > 1):
            notes.append(
                "include_bodies/exclude_bodies/copies are ignored when opening file_path directly without pre-slicing; "
                "pass model_path with filament (or manifest) and prepare=True to filter or duplicate copies."
            )
    elif model_path or manifest_path:
        has_explicit_slice = bool(filament) or bool(manifest_path) or bool(overrides) or bool(algorithms) or process is not None or machine is not None
        if prepare and (bool(filament) or bool(manifest_path)):
            res = slicer.slice_model(
                settings,
                model_path=model_path,
                filament=filament,
                process=process,
                machine=machine,
                manifest_path=manifest_path,
                plate_type=plate_type,
                overrides=overrides,
                algorithms=algorithms,
                arrange=arrange,
                engine=chosen,
                allow_excluded_material=allow_excluded_material,
                override_intent=override_intent,
                advisory_mode=advisory_mode,
                include_bodies=include_bodies,
                exclude_bodies=exclude_bodies,
                copies=copies,
            )
            target = Path(res.sliced_file).resolve()
            prepared_from = res.model
            notes.extend(res.notes)
            notes.append(
                f"Prepared project {target.name} ({res.layers} layers, {res.print_time}) before opening {chosen} UI."
            )
        else:
            if not model_path:
                raise ValueError("Provide file_path or model_path (with filament to pre-load presets).")
            if prepare and has_explicit_slice:
                notes.append("No filament specified for pre-slice; opened raw geometry directly.")
            else:
                notes.append("Opened raw geometry without preset pre-slice.")
            if include_bodies is not None or exclude_bodies is not None or (copies is not None and copies > 1):
                notes.append(
                    "include_bodies/exclude_bodies/copies require pre-slicing (provide filament or manifest with prepare=True); "
                    "opened unmodified raw geometry."
                )
            target = _resolve_existing_file(settings, model_path)
    else:
        raise ValueError("Provide file_path (e.g. .gcode.3mf / .3mf / .stl) or model_path / manifest_path.")

    cmd, cmd_notes = build_launch_command(
        settings,
        target,
        engine=chosen,
        isolated_datadir=isolated_datadir,
    )
    notes.extend(cmd_notes)

    pid: int | None = None
    if not dry_run:
        pid = _spawn_detached(cmd, cwd=target.parent)

    return GuiLaunchResult(
        launched=not dry_run,
        engine=chosen,
        file=str(target),
        command=cmd,
        pid=pid,
        prepared_from=prepared_from,
        notes=notes,
    )
