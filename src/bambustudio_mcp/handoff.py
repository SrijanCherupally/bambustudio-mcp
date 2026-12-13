"""Hand a sliced file to Bambu's own apps (normal mode, no Developer Mode needed).

Bambu Connect is Bambu's official bridge for third-party software: it opens with the job loaded and
the user confirms with one click. If it is not installed we open the file in Bambu Studio.
"""

from __future__ import annotations

import os
import platform
import subprocess
from pathlib import Path
from urllib.parse import quote


def bambu_connect_url(path: Path, name: str | None = None) -> str:
    p = str(Path(path).resolve())
    n = name or Path(path).name.removesuffix(".gcode.3mf").removesuffix(".3mf")
    return f"bambu-connect://import-file?path={quote(p, safe='')}&name={quote(n, safe='')}&version=1.0.0"


def bambu_connect_installed() -> bool:
    system = platform.system()
    if system == "Windows":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, "bambu-connect"):
                return True
        except OSError:
            pass
        local = os.environ.get("LOCALAPPDATA", "")
        for cand in (Path(local) / "Programs" / "Bambu Connect", Path(os.environ.get("ProgramFiles", "")) / "Bambu Connect"):
            if cand.exists():
                return True
        return False
    if system == "Darwin":
        return Path("/Applications/Bambu Connect.app").exists()
    return False


def _open_url(url: str) -> None:
    system = platform.system()
    if system == "Windows":
        os.startfile(url)  # type: ignore[attr-defined]
    elif system == "Darwin":
        subprocess.Popen(["open", url])
    else:
        subprocess.Popen(["xdg-open", url])


def send_to_bambu_app(path: Path, bambu_studio_path: str | None, prefer: str = "connect") -> dict:
    path = Path(path).resolve()
    if prefer == "connect" and bambu_connect_installed():
        url = bambu_connect_url(path)
        _open_url(url)
        return {
            "handed_off_to": "Bambu Connect",
            "file": str(path),
            "next_step": "Bambu Connect is open with this job. Pick the printer, check the AMS slots, and press Print.",
        }
    if bambu_studio_path and os.path.exists(bambu_studio_path):
        subprocess.Popen([bambu_studio_path, str(path)])
        return {
            "handed_off_to": "Bambu Studio",
            "file": str(path),
            "next_step": "Bambu Studio is opening this file. Go to the Preview tab and press 'Print plate'.",
            "tip": "Install Bambu Connect (bambulab.com/en/software/bambu-connect) for a quicker one-click hand-off.",
        }
    raise RuntimeError("Neither Bambu Connect nor Bambu Studio was found to hand the print to.")
