"""Drive the Bambu Studio command line (headless) for orienting, arranging, preset loading,
filament assignment and slicing."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import Config
from .presets import PresetLibrary
from .threemf import Project

CLI_ERRORS_HINT = {
    -1: "invalid arguments", -2: "config file error", -3: "data file (model) error",
    -5: "out of memory", -12: "no objects on plate / plate empty", -17: "object outside plate or collides",
    -50: "slicing failed", -51: "gcode path conflicts / exceeds printable area", -100: "no valid nozzle",
}


@dataclass
class CliResult:
    ok: bool
    return_code: int
    error: str | None
    output_file: Path | None
    duration_s: float
    log_tail: str
    result_json: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        d = {
            "ok": self.ok,
            "return_code": self.return_code,
            "output": str(self.output_file) if self.output_file else None,
            "duration_s": round(self.duration_s, 1),
        }
        if not self.ok:
            d["error"] = self.error
            d["log_tail"] = self.log_tail
        return d


class Slicer:
    def __init__(self, cfg: Config, presets: PresetLibrary):
        self.cfg = cfg
        self.presets = presets

    @property
    def exe(self) -> str:
        if not self.cfg.bambu_studio_path or not os.path.exists(self.cfg.bambu_studio_path):
            raise RuntimeError(
                "Bambu Studio executable not found. Set bambu_studio_path in the config or BAMBU_STUDIO_PATH."
            )
        return self.cfg.bambu_studio_path

    def _run(self, args: list[str], inputs: list[str], output_name: str | None, out_dir: Path,
             timeout: int | None = None) -> CliResult:
        out_dir.mkdir(parents=True, exist_ok=True)
        cmd = [self.exe, "--debug", "2", "--outputdir", str(out_dir), *args]
        if output_name:
            cmd += ["--export-3mf", output_name]
        cmd += [str(Path(i).resolve()) for i in inputs]
        start = time.time()
        creationflags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=timeout or self.cfg.slice_timeout_s,
                                  cwd=str(out_dir), creationflags=creationflags)
            rc = proc.returncode
            log = (proc.stdout + proc.stderr).decode(errors="replace")
        except subprocess.TimeoutExpired as e:
            rc = -999
            log = ((e.stdout or b"") + (e.stderr or b"")).decode(errors="replace") + "\nTIMEOUT"
        duration = time.time() - start
        result_json: dict = {}
        rj = out_dir / "result.json"
        if rj.exists():
            try:
                result_json = json.loads(rj.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                pass
        rc_json = result_json.get("return_code", rc)
        out_file = (out_dir / output_name) if output_name else None
        ok = (rc == 0 or rc_json == 0) and (out_file is None or out_file.exists())
        if rc > 2**31:  # Windows reports negative codes as unsigned
            rc -= 2**32
        err = result_json.get("error_string") or (CLI_ERRORS_HINT.get(rc) if rc else None)
        if not ok and not err:
            err = f"Bambu Studio CLI exited with {rc}"
        tail = "\n".join([l for l in log.splitlines() if l.strip()][-25:])
        return CliResult(ok, rc, err, out_file if ok else None, duration, tail, result_json)

    # ----------------------------------------------------------------- helpers
    def _settings_args(self, tmp: Path, printer: str | None, process: str | None,
                       filaments: list[str] | None, process_overrides: dict | None) -> list[str]:
        args: list[str] = []
        files = []
        if printer:
            files.append(str(self.presets.write_resolved("machine", printer, tmp)))
        if process:
            files.append(str(self.presets.write_resolved("process", process, tmp, process_overrides)))
        if files:
            args += ["--load-settings", ";".join(files)]
        if filaments:
            ff = [str(self.presets.write_resolved("filament", f, tmp / f"slot{i + 1}")) for i, f in enumerate(filaments)]
            args += ["--load-filaments", ";".join(ff)]
        return args

    def new_tmp(self) -> Path:
        base = self.cfg.work_dir / ".tmp"
        base.mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(dir=base))

    # ----------------------------------------------------------------- operations
    def create_project(self, models: list[str], output: Path, *, printer: str, process: str | None,
                       filaments: list[str] | None, object_filaments: list[int] | None = None,
                       orient: bool = True, arrange: bool = True, allow_rotations: bool = False,
                       scale: float | None = None, rotate_z: float | None = None,
                       process_overrides: dict | None = None, slice_plate: int | None = None) -> CliResult:
        if not process:
            machine = self.presets.resolve("machine", printer)
            process = machine.get("default_print_profile")
        if not filaments:
            machine = self.presets.resolve("machine", printer)
            default = machine.get("default_filament_profile") or []
            filaments = [default[0]] if default else None
        tmp = self.new_tmp()
        try:
            args = self._settings_args(tmp, printer, process, filaments, process_overrides)
            if object_filaments:
                args += ["--load-filament-ids", ",".join(str(i) for i in object_filaments)]
            if orient:
                args += ["--orient", "1"]
            args += ["--arrange", "1" if arrange else "0"]
            if allow_rotations:
                args += ["--allow-rotations"]
            if scale:
                args += ["--scale", str(scale)]
            if rotate_z:
                args += ["--rotate", str(rotate_z)]
            if slice_plate is not None:
                args += ["--slice", str(slice_plate)]
            out_dir = output.parent
            res = self._run(args, models, output.name, out_dir)
            return res
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def reprocess(self, project: Path, output: Path, *, printer: str | None = None, process: str | None = None,
                  filaments: list[str] | None = None, orient: bool = False, arrange: bool = False,
                  allow_rotations: bool = False, slice_plate: int | None = None,
                  process_overrides: dict | None = None, export_png: int | None = None) -> CliResult:
        tmp = self.new_tmp()
        try:
            args = self._settings_args(tmp, printer, process, filaments, process_overrides)
            if orient:
                args += ["--orient", "1"]
            if arrange:
                args += ["--arrange", "1"]
                if allow_rotations:
                    args += ["--allow-rotations"]
            if slice_plate is not None:
                args += ["--slice", str(slice_plate)]
            if export_png is not None:
                args += ["--export-png", str(export_png)]
            same = project.resolve() == output.resolve()
            src = project
            # Work on a copy: repair CLI-written config so it slices, and drop old plate renders so the
            # output gets thumbnails of the current state. Also never lets the CLI read and write one file.
            fixed = Project(project)
            fixed.repair_for_cli()
            fixed.drop_plate_thumbnails()
            src = tmp / ("input_" + project.name)
            fixed.save(src)
            return self._run(args, [str(src)], output.name, output.parent)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def slice(self, project: Path, output: Path, plate: int = 0, **kw) -> CliResult:
        return self.reprocess(project, output, slice_plate=plate, **kw)

    def version(self) -> str:
        try:
            proc = subprocess.run([self.exe, "--help"], capture_output=True, timeout=60,
                                  creationflags=0x08000000 if os.name == "nt" else 0)
            text = (proc.stdout + proc.stderr).decode(errors="replace")
            for line in text.splitlines():
                if "BambuStudio" in line or "Bambu Studio" in line:
                    return line.strip()
            return text.strip().splitlines()[0] if text.strip() else "unknown"
        except Exception as e:  # pragma: no cover
            return f"error: {e}"


def keep_colors_after(project_path: Path, colors: list[str]) -> None:
    """Re-apply filament colors (the CLI resets them to preset defaults when loading filaments)."""
    if not colors:
        return
    p = Project(project_path)
    current = p.project_settings.get("filament_colour") or []
    p.set_filament_colors({i + 1: c for i, c in enumerate(colors[: len(current)]) if c})
    p.save()


def summarize_cli(res: CliResult, extra: dict[str, Any] | None = None) -> dict:
    d = res.as_dict()
    if extra:
        d.update(extra)
    return d
