"""Configuration and environment auto-discovery for vibe-printing."""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path


def _safe_is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _safe_is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _load_dotenv(path: Path) -> None:
    if not _safe_is_file(path):
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _env(primary: str, legacy: str, default: str | None = None) -> str | None:
    """Read *primary* env var, falling back to *legacy* if unset or empty."""
    val = os.environ.get(primary)
    if val:
        return val
    legacy_val = os.environ.get(legacy)
    if legacy_val:
        return legacy_val
    return default


def _find_workspace_root() -> Path:
    if env := _env("VIBE_PRINTING_WORKSPACE", "VIBE_PRINT_WORKSPACE"):
        return Path(env).resolve()
    cwd = Path.cwd().resolve()
    for candidate in (cwd, *cwd.parents):
        if _safe_is_dir(candidate / "presets") or _safe_is_dir(candidate / "profiles") or _safe_is_dir(candidate / ".git"):
            return candidate
    return cwd


def _find_first_file(candidates: list[Path | str | None]) -> Path | None:
    for item in candidates:
        if not item:
            continue
        if isinstance(item, str):
            hit = shutil.which(item)
            if hit:
                return Path(hit)
            p = Path(item)
        else:
            p = item
        if _safe_is_file(p):
            return p.resolve()
    return None


def _find_first_dir(candidates: list[Path | None]) -> Path | None:
    for p in candidates:
        if p and _safe_is_dir(p):
            return p.resolve()
    return None


@dataclass(frozen=True)
class Settings:
    workspace_root: Path
    presets_dir: Path
    output_dir: Path
    orca_datadir: Path
    orca_exe: Path | None
    orca_profiles_dir: Path | None
    bambu_exe: Path | None
    bambu_system_dir: Path | None
    bambu_resources_dir: Path | None
    printer_ip: str = ""
    printer_serial: str = ""
    access_code: str = ""
    print_url_style: str = "sdcard"
    default_machine: str = "Bambu Lab P1S 0.4 nozzle - User"
    default_process: str = "0.20mm Standard @BBL X1C"
    default_engine: str = "orca"
    hms_extra_dirs: tuple[Path, ...] = field(default_factory=tuple)
    data_dir: Path | None = None
    inventory_path: Path | None = None
    spoolman_url: str = ""
    camera_url: str = ""

    def __post_init__(self) -> None:
        dd = self.data_dir if self.data_dir is not None else self.workspace_root
        if self.data_dir is None:
            object.__setattr__(self, "data_dir", dd)
        if self.inventory_path is None:
            object.__setattr__(self, "inventory_path", dd / "inventory" / "spools.json")

    def missing_printer_settings(self) -> list[str]:
        missing = []
        if not self.printer_ip:
            missing.append("BAMBU_PRINTER_IP")
        if not self.printer_serial:
            missing.append("BAMBU_PRINTER_SERIAL")
        if not self.access_code:
            missing.append("BAMBU_ACCESS_CODE")
        return missing

    def hms_dirs(self) -> list[Path]:
        dirs: list[Path] = []
        if self.orca_exe:
            dirs.append(self.orca_exe.parent / "resources" / "hms")
        if self.bambu_exe:
            dirs.append(self.bambu_exe.parent / "resources" / "hms")
        dirs.extend(self.hms_extra_dirs)
        return [d for d in dirs if _safe_is_dir(d)]


def load_settings(workspace_root: Path | None = None) -> Settings:
    explicit_ws = workspace_root is not None
    ws = (workspace_root or _find_workspace_root()).resolve()
    env_candidates: list[Path | None] = [
        Path(env_file) if (env_file := _env("VIBE_PRINTING_ENV", "VIBE_PRINT_ENV")) else None,
        ws / ".env",
        ws / "tools" / "bambu_agent" / ".env",
    ]
    if not explicit_ws:
        env_candidates.append(Path.cwd() / ".env")
    for env_candidate in env_candidates:
        if env_candidate:
            _load_dotenv(env_candidate)

    local_appdata = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local")))
    appdata = Path(os.environ.get("APPDATA", str(Path.home() / "AppData/Roaming")))

    orca_exe = _find_first_file([
        os.environ.get("ORCA_SLICER_EXE"),
        ws / ".runtime" / "orcaslicer" / "orca-slicer.exe",
        Path(r"C:\Program Files\OrcaSlicer\orca-slicer.exe") if sys.platform == "win32" else None,
        local_appdata / "Programs" / "OrcaSlicer" / "orca-slicer.exe" if sys.platform == "win32" else None,
        Path("/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer") if sys.platform == "darwin" else None,
        "orca-slicer",
        "orcaslicer",
    ])

    bambu_exe = _find_first_file([
        os.environ.get("BAMBU_STUDIO_EXE"),
        Path(r"C:\Program Files\Bambu Studio\bambu-studio.exe") if sys.platform == "win32" else None,
        Path("/Applications/BambuStudio.app/Contents/MacOS/BambuStudio") if sys.platform == "darwin" else None,
        "bambu-studio",
    ])

    orca_profiles_dir = _find_first_dir([
        Path(os.environ["ORCA_PROFILES_DIR"]) if os.environ.get("ORCA_PROFILES_DIR") else None,
        ws / ".runtime" / "orca_profiles_src" / "resources" / "profiles",
        (orca_exe.parent / "resources" / "profiles") if orca_exe else None,
    ])

    data_dir_env = _env("VIBE_PRINTING_DATA_DIR", "VIBE_PRINT_DATA_DIR")
    data_dir = Path(data_dir_env).resolve() if data_dir_env else ws

    if override := _env("VIBE_PRINTING_PRESETS_DIR", "VIBE_PRINT_PRESETS_DIR"):
        presets_dir = Path(override)
    elif data_dir_env:
        presets_dir = data_dir / "presets" if _safe_is_dir(data_dir / "presets") else data_dir / "profiles"
    else:
        presets_dir = ws / "presets" if _safe_is_dir(ws / "presets") else ws / "profiles"

    inv_override = _env("VIBE_PRINTING_INVENTORY_PATH", "VIBE_PRINT_INVENTORY_PATH")
    inventory_path = Path(inv_override) if inv_override else (data_dir / "inventory" / "spools.json")
    spoolman_url = os.environ.get("SPOOLMAN_URL", "").strip()
    camera_url = (_env("VIBE_PRINTING_CAMERA_URL", "VIBE_PRINT_CAMERA_URL", "") or "").strip()

    output_dir = Path(_env("VIBE_PRINTING_OUTPUT_DIR", "VIBE_PRINT_OUTPUT_DIR", str(ws / ".runtime" / "out")))
    orca_datadir = Path(_env("VIBE_PRINTING_DATADIR", "VIBE_PRINT_DATADIR", str(ws / ".runtime" / "orca_datadir")))

    bambu_system_dir = _find_first_dir([appdata / "BambuStudio/system/BBL"])
    bambu_resources_dir = _find_first_dir([
        Path(os.environ["BAMBU_RESOURCES_DIR"]) if os.environ.get("BAMBU_RESOURCES_DIR") else None,
        (bambu_exe.parent / "resources" / "profiles" / "BBL") if bambu_exe else None,
    ])

    return Settings(
        workspace_root=ws,
        presets_dir=presets_dir.resolve(),
        output_dir=output_dir.resolve(),
        orca_datadir=orca_datadir.resolve(),
        orca_exe=orca_exe,
        orca_profiles_dir=orca_profiles_dir,
        bambu_exe=bambu_exe,
        bambu_system_dir=bambu_system_dir,
        bambu_resources_dir=bambu_resources_dir,
        printer_ip=os.environ.get("BAMBU_PRINTER_IP", ""),
        printer_serial=os.environ.get("BAMBU_PRINTER_SERIAL", ""),
        access_code=os.environ.get("BAMBU_ACCESS_CODE", ""),
        print_url_style=os.environ.get("BAMBU_PRINT_URL_STYLE", "sdcard"),
        default_machine=_env("VIBE_PRINTING_DEFAULT_MACHINE", "VIBE_PRINT_DEFAULT_MACHINE", "Bambu Lab P1S 0.4 nozzle - User") or "Bambu Lab P1S 0.4 nozzle - User",
        default_process=_env("VIBE_PRINTING_DEFAULT_PROCESS", "VIBE_PRINT_DEFAULT_PROCESS", "0.20mm Standard @BBL X1C") or "0.20mm Standard @BBL X1C",
        default_engine=_env("VIBE_PRINTING_DEFAULT_ENGINE", "VIBE_PRINT_DEFAULT_ENGINE", "orca" if orca_exe else "bambu") or ("orca" if orca_exe else "bambu"),
        data_dir=data_dir,
        inventory_path=inventory_path.resolve(),
        spoolman_url=spoolman_url,
        camera_url=camera_url,
    )
