"""Configuration loading.

Config lives OUTSIDE the repo, by default at ``~/.bambustudio-mcp/config.json``
(override with the ``BAMBUSTUDIO_MCP_CONFIG`` env var). Example::

    {
      "printers": {
        "x1c": {"ip": "192.168.1.50", "serial": "00M00A000000000", "access_code": "12345678",
                "model": "X1C"}
      },
      "default_printer": "x1c",
      "bambu_studio_path": "C:/Program Files/Bambu Studio/bambu-studio.exe",
      "work_dir": "C:/Users/me/BambuMCP"
    }

A single printer can also be configured purely with env vars:
``BAMBU_IP``, ``BAMBU_SERIAL``, ``BAMBU_ACCESS_CODE``, ``BAMBU_MODEL``.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class PrinterConfig:
    name: str
    ip: str
    serial: str
    access_code: str
    model: str = ""
    # Override how print files are referenced in the start command. Default works on
    # X1/P1/A1/H2 series: file:///sdcard/<name>
    file_url_prefix: str = "file:///sdcard/"
    # "auto" | "rtsp" (X1/H2/P2 series) | "tcp" (P1/A1 series, port 6000 jpeg stream)
    camera: str = "auto"
    # "normal": printer stays in its normal cloud/LAN mode. Status is read over LAN; prints are
    #           handed to Bambu Connect (or Bambu Studio) for a one-click confirm, because the
    #           firmware rejects third-party print/control commands.
    # "developer": printer is in LAN Only + Developer Mode; everything is sent directly.
    mode: str = "normal"


@dataclass
class Config:
    printers: dict[str, PrinterConfig] = field(default_factory=dict)
    default_printer: str | None = None
    bambu_studio_path: str | None = None
    bambu_data_dir: str | None = None
    profiles_dir: str | None = None
    work_dir: Path = field(default_factory=lambda: Path.home() / "BambuMCP")
    slice_timeout_s: int = 900
    config_path: Path | None = None

    def printer(self, name: str | None = None) -> PrinterConfig:
        if not self.printers:
            raise RuntimeError(
                "No printer configured. Create ~/.bambustudio-mcp/config.json (see README) "
                "or set BAMBU_IP / BAMBU_SERIAL / BAMBU_ACCESS_CODE."
            )
        key = name or self.default_printer or next(iter(self.printers))
        if key not in self.printers:
            raise KeyError(f"Unknown printer '{key}'. Configured: {', '.join(self.printers)}")
        return self.printers[key]


def default_config_path() -> Path:
    env = os.environ.get("BAMBUSTUDIO_MCP_CONFIG")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".bambustudio-mcp" / "config.json"


def load_config(path: Path | None = None) -> Config:
    path = path or default_config_path()
    data: dict[str, Any] = {}
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))

    cfg = Config(config_path=path)
    for name, p in (data.get("printers") or {}).items():
        cfg.printers[name] = PrinterConfig(
            name=name,
            ip=str(p["ip"]),
            serial=str(p["serial"]),
            access_code=str(p["access_code"]),
            model=str(p.get("model", "")),
            file_url_prefix=p.get("file_url_prefix", "file:///sdcard/"),
            camera=p.get("camera", "auto"),
            mode=p.get("mode", "normal"),
        )
    if os.environ.get("BAMBU_IP") and os.environ.get("BAMBU_SERIAL") and os.environ.get("BAMBU_ACCESS_CODE"):
        cfg.printers["env"] = PrinterConfig(
            name="env",
            ip=os.environ["BAMBU_IP"],
            serial=os.environ["BAMBU_SERIAL"],
            access_code=os.environ["BAMBU_ACCESS_CODE"],
            model=os.environ.get("BAMBU_MODEL", ""),
            mode=os.environ.get("BAMBU_MODE", "normal"),
        )
    cfg.default_printer = data.get("default_printer") or (next(iter(cfg.printers)) if cfg.printers else None)
    cfg.bambu_studio_path = os.environ.get("BAMBU_STUDIO_PATH") or data.get("bambu_studio_path") or find_bambu_studio()
    cfg.bambu_data_dir = os.environ.get("BAMBU_DATA_DIR") or data.get("bambu_data_dir") or find_bambu_data_dir()
    cfg.profiles_dir = os.environ.get("BAMBU_PROFILES_DIR") or data.get("profiles_dir")
    if data.get("work_dir") or os.environ.get("BAMBUSTUDIO_MCP_WORKDIR"):
        cfg.work_dir = Path(os.environ.get("BAMBUSTUDIO_MCP_WORKDIR") or data["work_dir"]).expanduser()
    cfg.slice_timeout_s = int(data.get("slice_timeout_s", cfg.slice_timeout_s))
    cfg.work_dir.mkdir(parents=True, exist_ok=True)
    return cfg


def find_bambu_studio() -> str | None:
    system = platform.system()
    candidates: list[str] = []
    if system == "Windows":
        for base in (os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramFiles(x86)", "")):
            if base:
                candidates.append(os.path.join(base, "Bambu Studio", "bambu-studio.exe"))
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(os.path.join(local, "Programs", "Bambu Studio", "bambu-studio.exe"))
    elif system == "Darwin":
        candidates.append("/Applications/BambuStudio.app/Contents/MacOS/BambuStudio")
    else:
        for name in ("bambu-studio", "BambuStudio"):
            found = shutil.which(name)
            if found:
                candidates.append(found)
    for c in candidates:
        if c and os.path.exists(c):
            return c
    return None


def find_bambu_data_dir() -> str | None:
    system = platform.system()
    if system == "Windows":
        base = os.environ.get("APPDATA")
        cand = os.path.join(base, "BambuStudio") if base else None
    elif system == "Darwin":
        cand = os.path.expanduser("~/Library/Application Support/BambuStudio")
    else:
        cand = os.path.expanduser("~/.config/BambuStudio")
    return cand if cand and os.path.isdir(cand) else None
