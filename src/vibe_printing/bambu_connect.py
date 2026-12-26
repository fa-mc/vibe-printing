"""Hand a sliced .gcode.3mf job to Bambu Connect (cloud-friendly desktop handoff)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

DOWNLOAD_PAGE = "https://wiki.bambulab.com/en/software/bambu-connect"


def is_installed() -> bool:
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r"bambu-connect\shell\open\command"):
                return True
        except OSError:
            return False
    if sys.platform == "darwin":
        return Path("/Applications/Bambu Connect.app").exists()
    return False


def build_url(sliced_file: str, name: str | None = None) -> str:
    path = Path(sliced_file).resolve()
    job_name = name or path.name.removesuffix(".gcode.3mf")
    return (
        "bambu-connect://import-file"
        f"?path={quote(str(path), safe='')}"
        f"&name={quote(job_name, safe='')}"
        "&version=1.0.0"
    )


def send(sliced_file: str, name: str | None = None) -> str:
    path = Path(sliced_file).resolve()
    if not path.is_file() or not path.name.endswith(".gcode.3mf"):
        raise FileNotFoundError(f"Not a sliced .gcode.3mf: {sliced_file}")
    url = build_url(str(path), name)
    if sys.platform == "win32":
        if not is_installed():
            raise RuntimeError(
                f"Bambu Connect isn't installed (no bambu-connect:// handler registered). Get it from {DOWNLOAD_PAGE}."
            )
        os.startfile(url)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.run(["open", url], check=True)
    else:
        subprocess.run(["xdg-open", url], check=True)
    return url
