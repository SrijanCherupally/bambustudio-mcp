"""MCP server exposing Bambu Studio slicing + Bambu Lab printer control as tools."""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import shutil
import sys
from pathlib import Path
from typing import Any, Literal

try:  # mcp >= 2
    from mcp.server.mcpserver import Image, MCPServer as _Server
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server, Image  # type: ignore
    from mcp.server.fastmcp.exceptions import ToolError  # type: ignore

from . import __version__
from . import app as appbridge
from . import camera as cam
from .ams import auto_map
from .config import load_config
from .ftps import PrinterFTP
from .presets import default_library
from .handoff import bambu_connect_installed, send_to_bambu_app
from .printer import FAN_INDEX, SPEED_LEVELS, PrinterPool, check_response
from .slicer import Slicer, keep_colors_after
from .threemf import Project, normalize_color

logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
log = logging.getLogger("bambustudio_mcp")

INSTRUCTIONS = """\
Bambu Lab printing toolkit. Typical flow:
1. list_presets / get_setup_info to find the printer, process and filament preset names.
2. create_project(models=[...stl/3mf/step], printer_preset=..., filament_presets=[...]) -> project .3mf
   (auto-orients and arranges; colors via set_filament_colors; per-object filament via assign_filament).
3. inspect_project to see objects/plates/filaments; transform_object to rotate/scale/move;
   set_project_settings / set_object_settings for any slicer setting (layer_height, sparse_infill_density,
   wall_loops, enable_support, support_type, brim_type, ...). preview_plate to look at it.
4. slice_project -> .gcode.3mf with time/weight per plate.
5. printer_status + ams_status, then start_print(project). In normal mode (default) this hands the sliced
   job to Bambu Connect / Bambu Studio and the user presses Print there; tell them which AMS trays it
   suggests. In developer mode it uploads and starts directly.
While printing: printer_status, camera_snapshot. Control tools (pause/stop/speed/temps/fans/light/gcode)
only work when the printer is in Developer Mode; in normal mode they report that the printer refused.
Always confirm with the user before start_print or stop.

Bambu Studio app bridge (Windows, the app must be running): the app is connected to the printer through
the Bambu cloud, so it works without Developer Mode or a LAN link. show_in_app(path) loads a project into
the open app window (pass show_in_app=true to the edit tools to do this after each change); app_slice()
presses Slice plate; app_status() reads job/progress/temperatures from the Device tab; app_print() opens
the print dialog and reports it; app_print(confirm=true) presses Send, only after the user explicitly
says to print. These tools bring Bambu Studio to the front and briefly use the mouse.
"""

CFG = load_config()
PRESETS = default_library(CFG)
SLICER = Slicer(CFG, PRESETS)
POOL = PrinterPool(CFG)
APP = appbridge.BambuApp(CFG.bambu_studio_path, CFG.bambu_data_dir)

mcp = _Server("bambustudio-mcp", instructions=INSTRUCTIONS)


def threaded(fn):
    """Run blocking tool bodies in a worker thread so the server stays responsive."""

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            return await asyncio.to_thread(fn, *args, **kwargs)
        except ToolError:
            raise
        except Exception as e:  # surface the real reason to the model
            log.debug("tool %s failed", fn.__name__, exc_info=True)
            raise ToolError(f"{type(e).__name__}: {e}") from e

    return wrapper


def tool(fn):
    return mcp.tool()(threaded(fn))


def _path(p: str) -> Path:
    path = Path(p).expanduser()
    if not path.is_absolute():
        path = CFG.work_dir / path
    return path


def _maybe_show(result: Any, path: Path, show: bool) -> Any:
    """Load the file into the open Bambu Studio window after an edit, when asked to."""
    if not show:
        return result
    try:
        shown = APP.show(path, on_unsaved="cancel")
    except Exception as e:  # never fail the edit itself because of the app
        shown = {"shown": False, "error": f"{type(e).__name__}: {e}"}
    if isinstance(result, dict):
        return {**result, "app": shown}
    return {"result": result, "app": shown}


def _out_path(src: Path, output: str | None, suffix: str) -> Path:
    if output:
        return _path(output)
    stem = src.name
    for s in (".gcode.3mf", ".3mf", ".stl", ".step", ".stp", ".obj"):
        if stem.lower().endswith(s):
            stem = stem[: -len(s)]
            break
    return src.with_name(stem + suffix)


# =============================================================================== setup / presets
@tool
def get_setup_info() -> dict:
    """Show configuration: printers, Bambu Studio path, preset counts, work directory."""
    idx = PRESETS.index()
    return {
        "version": __version__,
        "config_file": str(CFG.config_path),
        "printers": {n: {"ip": p.ip, "serial": p.serial, "model": p.model, "mode": p.mode} for n, p in CFG.printers.items()},
        "bambu_connect_installed": bambu_connect_installed(),
        "default_printer": CFG.default_printer,
        "bambu_studio_path": CFG.bambu_studio_path,
        "bambu_data_dir": CFG.bambu_data_dir,
        "profile_roots": [str(r) for r in PRESETS.system_roots],
        "user_preset_roots": [str(r) for r in PRESETS.user_roots],
        "preset_counts": {k: len(v) for k, v in idx.items()},
        "work_dir": str(CFG.work_dir),
    }


@tool
def list_presets(kind: Literal["machine", "process", "filament"], query: str = "",
                 printer_preset: str | None = None, limit: int = 100) -> list[dict]:
    """Search Bambu Studio presets (system + your user presets). For process/filament, pass
    printer_preset (e.g. "Bambu Lab X1 Carbon 0.4 nozzle") to only show compatible ones."""
    return PRESETS.list(kind, query, printer_preset, limit=limit)


@tool
def get_preset(kind: Literal["machine", "process", "filament"], name: str,
               keys: list[str] | None = None) -> dict:
    """Fully resolved preset values (inheritance flattened). Pass keys to limit output."""
    cfg = PRESETS.resolve(kind, name)
    if keys:
        return {k: cfg.get(k) for k in keys}
    return cfg


# =============================================================================== projects
@tool
def create_project(models: list[str], printer_preset: str, process_preset: str | None = None,
                   filament_presets: list[str] | None = None, object_filaments: list[int] | None = None,
                   filament_colors: list[str] | None = None, orient: bool = True, arrange: bool = True,
                   allow_rotations: bool = False, scale: float | None = None,
                   settings: dict[str, Any] | None = None, output: str | None = None,
                   show_in_app: bool = False) -> dict:
    """Create a Bambu Studio project (.3mf) from STL/STEP/OBJ/3MF files using the given presets.

    - filament_presets: one preset per filament slot (slot 1, 2, ...).
    - object_filaments: filament slot for each input model, in order (e.g. [1, 2, 2]).
    - filament_colors: "#RRGGBB" or color names per slot.
    - orient: auto-orient for best printability. arrange: auto-arrange on the plate.
    - settings: process setting overrides, e.g. {"layer_height": 0.16, "sparse_infill_density": "20%"}.
    - show_in_app: also load the project into the open Bambu Studio window.
    """
    paths = [_path(m) for m in models]
    for p in paths:
        if not p.exists():
            raise FileNotFoundError(p)
    out = _out_path(paths[0], output, ".3mf") if output or len(paths) == 1 else CFG.work_dir / "project.3mf"
    res = SLICER.create_project([str(p) for p in paths], out, printer=printer_preset, process=process_preset,
                                filaments=filament_presets, object_filaments=object_filaments, orient=orient,
                                arrange=arrange, allow_rotations=allow_rotations, scale=scale,
                                process_overrides=settings)
    if not res.ok:
        return res.as_dict()
    p = Project(out)
    changed = bool(p.repair_for_cli())
    if orient and all(x.suffix.lower() != ".3mf" for x in paths):
        changed = p.prune_object_settings() > 0 or changed  # undo the CLI copying the process into every object
    if filament_colors:
        p.set_filament_colors({i + 1: c for i, c in enumerate(filament_colors)})
        changed = True
    if changed:
        p.save()
    summary = Project(out).summary()
    summary["cli"] = res.as_dict()
    return _maybe_show(summary, out, show_in_app)


@tool
def inspect_project(path: str) -> dict:
    """Objects (ids, names, sizes, positions, filament, overrides), plates, filament slots,
    presets, key settings and slice results of a .3mf / .gcode.3mf."""
    return Project(_path(path)).summary()


@tool
def set_project_settings(path: str, settings: dict[str, Any], filament_slot: int | None = None,
                         show_in_app: bool = False) -> dict:
    """Change any global slicer setting in a project, e.g. {"layer_height": 0.12, "wall_loops": 3,
    "sparse_infill_density": "25%", "sparse_infill_pattern": "gyroid", "enable_support": true,
    "support_type": "tree(auto)", "brim_type": "outer_only", "curr_bed_type": "Textured PEI Plate",
    "enable_prime_tower": true}. For per-filament keys (nozzle_temperature, filament_flow_ratio, ...)
    pass filament_slot to change only that slot. Use get_preset to discover key names/values.
    show_in_app: also load the result into the open Bambu Studio window (Windows app bridge)."""
    p = Project(_path(path))
    changed = p.set_project_settings(settings, filament_slot)
    p.save()
    return _maybe_show({"changed": changed, "note": "re-slice to apply" if p.is_sliced else None}, p.path, show_in_app)


@tool
def set_object_settings(path: str, object: str, settings: dict[str, Any], part: str | None = None,
                        show_in_app: bool = False) -> dict:
    """Per-object (or per-part) setting overrides, e.g. {"sparse_infill_density": "40%",
    "wall_loops": 4, "enable_support": 1}. Pass a value of null to remove an override.
    `object` is the numeric id or name from inspect_project.
    show_in_app: also load the result into the open Bambu Studio window (Windows app bridge)."""
    p = Project(_path(path))
    res = p.set_object_settings(object, settings, part)
    p.save()
    return _maybe_show({"object_overrides": res}, p.path, show_in_app)


@tool
def assign_filament(path: str, object: str, filament_slot: int, part: str | None = None,
                    show_in_app: bool = False) -> dict:
    """Assign a filament slot (color) to a whole object, or to one part of a multi-part object.
    show_in_app: also load the result into the open Bambu Studio window (Windows app bridge)."""
    p = Project(_path(path))
    n = len(p.filaments())
    if filament_slot < 1 or (n and filament_slot > n):
        raise ValueError(f"filament_slot must be 1..{n}. Add slots with set_filament_presets.")
    res = p.set_object_filament(object, filament_slot, part)
    p.save()
    return _maybe_show(res, p.path, show_in_app)


@tool
def set_filament_colors(path: str, colors: dict[str, str], show_in_app: bool = False) -> list[dict] | dict:
    """Set filament slot colors, e.g. {"1": "#FFFFFF", "2": "red"}. Extends the slot list if needed.
    show_in_app: also load the result into the open Bambu Studio window (Windows app bridge)."""
    p = Project(_path(path))
    res = p.set_filament_colors({int(k): normalize_color(v) for k, v in colors.items()})
    p.save()
    return _maybe_show(res, p.path, show_in_app)


@tool
def set_filament_presets(path: str, filament_presets: list[str], keep_colors: bool = True) -> dict:
    """Replace the project's filament presets (one per slot; the list length sets the slot count)."""
    src = _path(path)
    old_colors = [f["color"] for f in Project(src).filaments()]
    res = SLICER.reprocess(src, src, filaments=filament_presets)
    if res.ok and keep_colors:
        keep_colors_after(src, old_colors)
    return {"cli": res.as_dict(), "filaments": Project(src).filaments() if res.ok else None}


@tool
def apply_presets(path: str, printer_preset: str | None = None, process_preset: str | None = None,
                  settings: dict[str, Any] | None = None) -> dict:
    """Switch the project's printer and/or process preset (optionally with process overrides)."""
    src = _path(path)
    res = SLICER.reprocess(src, src, printer=printer_preset, process=process_preset, process_overrides=settings)
    out = {"cli": res.as_dict()}
    if res.ok:
        s = Project(src).summary()
        out.update(printer_preset=s["printer_preset"], process_preset=s["process_preset"], key_settings=s["key_settings"])
    return out


@tool
def transform_object(path: str, object: str, rotate_x: float = 0, rotate_y: float = 0, rotate_z: float = 0,
                     scale: float | None = None, move_x: float = 0, move_y: float = 0,
                     center_x: float | None = None, center_y: float | None = None,
                     drop_to_bed: bool = True, instance: int = 0, show_in_app: bool = False) -> dict:
    """Rotate (degrees, about the object's center), scale (factor), and move (mm) one object.
    center_x/center_y place the object's center at absolute bed coordinates. The object is dropped
    onto the bed afterwards unless drop_to_bed is false.
    show_in_app: also load the result into the open Bambu Studio window (Windows app bridge)."""
    p = Project(_path(path))
    res = p.transform_object(object, rotate_x=rotate_x, rotate_y=rotate_y, rotate_z=rotate_z, scale=scale,
                             move_x=move_x, move_y=move_y, center_x=center_x, center_y=center_y,
                             drop_to_bed=drop_to_bed, instance=instance)
    p.save()
    return _maybe_show(res, p.path, show_in_app)


@tool
def orient_and_arrange(path: str, orient: bool = True, arrange: bool = True, allow_rotations: bool = False,
                       show_in_app: bool = False) -> dict:
    """Run Bambu Studio's auto-orient and/or auto-arrange on an existing project.
    show_in_app: also load the result into the open Bambu Studio window (Windows app bridge)."""
    src = _path(path)
    before = Project(src).object_overrides()
    res = SLICER.reprocess(src, src, orient=orient, arrange=arrange, allow_rotations=allow_rotations)
    if res.ok and orient:
        p = Project(src)
        if p.prune_object_settings(keep=before):
            p.save()
    out = {"cli": res.as_dict(), "objects": Project(src).objects() if res.ok else None}
    return _maybe_show(out, src, show_in_app and res.ok)


@tool
def set_plate_settings(path: str, plate: int, settings: dict[str, Any]) -> dict:
    """Per-plate settings such as {"curr_bed_type": "Cool Plate", "print_sequence": "by object",
    "plater_name": "Lid"}."""
    p = Project(_path(path))
    res = p.set_plate_settings(plate, settings)
    p.save()
    return res


@tool
def preview_plate(path: str, plate: int = 1):
    """Return an image of the plate (sliced thumbnail if available, otherwise rendered by Bambu Studio)."""
    src = _path(path)
    p = Project(src)
    data = p.thumbnail(plate) if p.is_sliced else None
    if data is None:
        # --export-png is rejected by current Bambu Studio builds. Re-exporting a copy without the old
        # plate renders makes the CLI draw fresh thumbnails of the current state.
        tmp = SLICER.new_tmp()
        try:
            out = tmp / "preview.3mf"
            res = SLICER.reprocess(src, out)
            if res.ok:
                data = Project(out).thumbnail(plate)
            if data is None:
                data = p.thumbnail(plate)  # last saved thumbnail (may predate recent edits)
            if data is None:
                return {"error": "could not render preview", "cli": res.as_dict()}
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    return Image(data=data, format="png")


@tool
def slice_project(path: str, plate: int = 0, output: str | None = None,
                  settings: dict[str, Any] | None = None, show_in_app: bool = False) -> dict:
    """Slice a project (plate 0 = all plates) into a .gcode.3mf ready to print. Returns print time,
    filament usage (g / m per slot), and warnings per plate. Optional one-off setting overrides.
    show_in_app: also load the sliced file into the open Bambu Studio window."""
    src = _path(path)
    work_src = src
    if settings:
        tmp = SLICER.new_tmp()
        work_src = tmp / src.name
        p = Project(src)
        p.set_project_settings(settings)
        p.save(work_src)
    out = _out_path(src, output, ".gcode.3mf")
    res = SLICER.slice(work_src, out, plate=plate)
    if settings:
        shutil.rmtree(work_src.parent, ignore_errors=True)
    result = {"cli": res.as_dict()}
    if res.ok:
        result["output"] = str(out)
        result["plates"] = Project(out).slice_info()
    return _maybe_show(result, out, show_in_app and res.ok)


# =============================================================================== printer
def _printer(name: str | None):
    return POOL.get(name)


def _send(printer: str | None, label: str, call) -> dict:
    p = _printer(printer)
    return check_response(call(p), label, p.cfg.mode)


@tool
def printer_status(printer: str | None = None) -> dict:
    """Live printer status: state, job, progress, remaining time, layer, temps, fans, speed, AMS, errors."""
    return _printer(printer).status_summary()


@tool
def printer_raw_state(printer: str | None = None, keys: list[str] | None = None) -> dict:
    """The raw state reported by the printer (all fields, or only `keys`)."""
    p = _printer(printer)
    s = p.snapshot()
    if keys:
        s = {k: s.get(k) for k in keys}
    return {"state": s, "firmware": p.info.get("module") if p.info else None}


@tool
def print_control(action: Literal["pause", "resume", "stop"], printer: str | None = None) -> dict:
    """Pause, resume, or stop (cancel) the current print. Confirm with the user before stop."""
    return _send(printer, action, lambda p: {"pause": p.pause, "resume": p.resume, "stop": p.stop}[action]())


@tool
def set_print_speed(level: Literal["silent", "standard", "sport", "ludicrous"], printer: str | None = None) -> dict:
    """Change the speed profile of the running print."""
    return _send(printer, f"speed {level}", lambda p: p.set_speed(SPEED_LEVELS[level]))


@tool
def set_temperature(heater: Literal["nozzle", "bed"], celsius: int, printer: str | None = None) -> dict:
    """Set nozzle or bed target temperature (0 to turn off)."""
    code = f"M104 S{celsius}" if heater == "nozzle" else f"M140 S{celsius}"
    return _send(printer, code, lambda p: p.gcode(code))


@tool
def set_fan(fan: Literal["part", "aux", "chamber"], percent: int, printer: str | None = None) -> dict:
    """Set a fan speed in percent (part cooling, auxiliary, chamber)."""
    pwm = max(0, min(255, round(percent * 255 / 100)))
    code = f"M106 P{FAN_INDEX[fan]} S{pwm}"
    return _send(printer, code, lambda p: p.gcode(code))


@tool
def set_light(on: bool, light: Literal["chamber_light", "work_light", "chamber_light2"] = "chamber_light",
              printer: str | None = None) -> dict:
    """Turn the chamber (or work) light on/off."""
    return _send(printer, f"{light} {'on' if on else 'off'}", lambda p: p.set_light(light, on))


@tool
def send_gcode(gcode: str, printer: str | None = None) -> dict:
    """Send raw G-code lines (newline separated). Use with care; do not move axes while printing."""
    return _send(printer, "gcode", lambda p: p.gcode(gcode))


@tool
def home_axes(printer: str | None = None) -> dict:
    """Home all axes (G28). Only when idle."""
    return _send(printer, "G28", lambda p: p.gcode("G28"))


@tool
def jog(axis: Literal["X", "Y", "Z"], distance_mm: float, feedrate: int = 3000, printer: str | None = None) -> dict:
    """Move an axis relative to its current position. Only when idle and homed."""
    code = f"G91\nG1 {axis}{distance_mm} F{feedrate}\nG90"
    return _send(printer, code, lambda p: p.gcode(code))


@tool
def ams_status(printer: str | None = None) -> dict:
    """AMS units and trays: filament type, color, remaining %, humidity; plus the external spool."""
    return _printer(printer).ams_summary()


@tool
def ams_load_filament(tray: int, nozzle_temp: int = 220, printer: str | None = None) -> dict:
    """Load filament from a tray. tray = global index (AMS1 slots 0-3, AMS2 slots 4-7, ...; 254 = external)."""
    return _send(printer, f"load tray {tray}", lambda p: p.ams_change_filament(tray, nozzle_temp, nozzle_temp))


@tool
def ams_unload_filament(nozzle_temp: int = 220, printer: str | None = None) -> dict:
    """Unload the currently loaded filament."""
    return _send(printer, "unload", lambda p: p.ams_change_filament(255, nozzle_temp, nozzle_temp))


@tool
def set_ams_tray(ams_id: int, slot: int, filament_type: str, color: str, nozzle_temp_min: int = 190,
                 nozzle_temp_max: int = 240, filament_id: str = "", printer: str | None = None) -> dict:
    """Tell the printer what filament is in an AMS slot (ams_id 0-based, slot 0-3; ams_id 255 + slot 254 =
    external spool). filament_id is the Bambu code (e.g. GFA00 for Bambu PLA Basic) if known."""
    rgba = normalize_color(color).lstrip("#")
    rgba = (rgba + "FF")[:8]
    return _send(printer, "ams_filament_setting", lambda p: p.ams_set_filament(
        ams_id, slot, filament_type, rgba, nozzle_temp_min, nozzle_temp_max, filament_id))


@tool
def skip_objects(object_ids: list[int], printer: str | None = None) -> dict:
    """Skip objects in the running print (ids are the identify_id values from inspect_project slice_info)."""
    return _send(printer, "skip_objects", lambda p: p.skip_objects(object_ids))


@tool
def run_calibration(bed_leveling: bool = True, vibration: bool = False, motor_noise: bool = False,
                    printer: str | None = None) -> dict:
    """Start printer self-calibration routines."""
    return _send(printer, "calibration", lambda p: p.calibrate(bed_leveling, vibration, motor_noise))


@tool
def clear_print_error(printer: str | None = None) -> dict:
    """Clear the current print error / HMS prompt on the printer."""
    _printer(printer).clean_print_error()
    return {"ok": True}


@tool
def list_printer_files(path: str = "/", printer: str | None = None) -> list[dict]:
    """List files on the printer's SD card."""
    return PrinterFTP(CFG.printer(printer)).list(path)


@tool
def delete_printer_file(remote_path: str, printer: str | None = None) -> dict:
    """Delete a file from the printer's SD card."""
    PrinterFTP(CFG.printer(printer)).delete(remote_path)
    return {"deleted": remote_path}


@tool
def upload_to_printer(local_path: str, remote_name: str | None = None, printer: str | None = None) -> dict:
    """Upload a file (e.g. a .gcode.3mf) to the printer's SD card."""
    return PrinterFTP(CFG.printer(printer)).upload(_path(local_path), remote_name)


@tool
def start_print(path: str, plate: int = 1, ams_mapping: list[int] | None = None, use_ams: bool = True,
                timelapse: bool = False, bed_leveling: bool = True, flow_calibration: bool = True,
                vibration_calibration: bool = True, already_on_printer: bool = False,
                printer: str | None = None, confirm: bool = False) -> dict:
    """Start a print. `path` is a local .3mf/.gcode.3mf (sliced automatically if needed).

    Normal mode (default, no Developer Mode): if Bambu Studio is running with "Allow only one instance" on,
    the sliced file is loaded into it and its print dialog is opened and read; with confirm=False the dialog
    is closed again so you can show the user the details, and confirm=True presses Send (only after the user
    explicitly says to print). Otherwise the file is handed to Bambu Connect (or Bambu Studio) and the user
    presses Print there. Developer mode: uploads over LAN and starts directly;
    ams_mapping = one entry per filament slot -> tray (AMS1 0-3, AMS2 4-7, external 254, -1 unused),
    omitted = auto-match by type and nearest color. ALWAYS confirm with the user first."""
    pc = CFG.printer(printer) if CFG.printers else None
    developer = pc is not None and pc.mode == "developer"
    notes: dict[str, Any] = {}
    if already_on_printer:
        if not developer:
            raise ValueError("Starting files already on the SD card needs Developer Mode; start it from the printer screen.")
        remote = path.lstrip("/")
        if ams_mapping is None and use_ams:
            raise ValueError("Pass ams_mapping explicitly for files already on the printer.")
        resp = POOL.get(printer).start_print(remote, plate, use_ams=use_ams, ams_mapping=ams_mapping or [],
                                             timelapse=timelapse, bed_leveling=bed_leveling,
                                             flow_cali=flow_calibration, vibration_cali=vibration_calibration)
        notes.update(started=remote, plate=plate, result=check_response(resp, "project_file", "developer"))
        return notes

    src = _path(path)
    proj = Project(src)
    if not proj.is_sliced or f"Metadata/plate_{plate}.gcode" not in proj.names():
        out = _out_path(src, None, ".gcode.3mf")
        res = SLICER.slice(src, out, plate=plate)
        if not res.ok:
            return {"error": "slicing failed", "cli": res.as_dict()}
        src = out
        proj = Project(src)
        notes["sliced"] = str(src)
    info = next((pl for pl in proj.slice_info() if pl["plate"] == plate), None)
    if info:
        notes["plate"] = {k: info[k] for k in ("print_time", "weight_g", "filaments")}

    if not developer and _app_bridge_ready():
        # Through the running Bambu Studio (cloud-connected): load, open the print dialog, send only if confirmed.
        shown = APP.show(src, on_unsaved="cancel")
        notes["app"] = shown
        if not shown.get("shown"):
            return notes
        notes["print"] = APP.print_job(confirm=confirm)
        return notes
    if not developer:
        if pc is not None and use_ams:
            try:  # suggest which AMS trays to pick in Connect
                mapping, explanation = auto_map(info["filaments"] if info else proj.filaments(),
                                                POOL.get(printer).ams_summary())
                notes["suggested_ams_trays"] = explanation
            except Exception as e:  # status is optional here
                notes["ams_note"] = f"could not read AMS: {e}"
        notes.update(send_to_bambu_app(src, CFG.bambu_studio_path))
        return notes

    p = POOL.get(printer)
    if use_ams and ams_mapping is None:
        used = info["filaments"] if info else proj.filaments()
        ams_mapping, explanation = auto_map(used, p.ams_summary())
        notes["ams_mapping_explained"] = explanation
    remote = src.name.replace(" ", "_")
    up = PrinterFTP(pc).upload(src, remote)
    notes["uploaded"] = up
    resp = p.start_print(remote, plate, use_ams=use_ams, ams_mapping=ams_mapping or [], timelapse=timelapse,
                         bed_leveling=bed_leveling, flow_cali=flow_calibration, vibration_cali=vibration_calibration,
                         md5=up["md5"])
    notes.update(started=remote, plate=plate, ams_mapping=ams_mapping, result=check_response(resp, "project_file", pc.mode))
    return notes


# =============================================================================== Bambu Studio app bridge
@tool
def show_in_app(path: str, on_unsaved: Literal["cancel", "save", "discard"] = "cancel",
                allow_foreground: bool = False) -> dict:
    """Load a project / sliced file into the open Bambu Studio window (starts the app if needed), so the
    user sees it there. Needs Bambu Studio's Preferences -> "Allow only one instance" on.
    If the app asks about unsaved changes in the currently open project, on_unsaved decides:
    "cancel" (default: nothing is lost, you are told so) / "save" / "discard". Ask the user before
    choosing "discard". Runs in the background: if the app grabs the focus it is handed back.
    allow_foreground: leave False. Only if a background click fails (the tool then says so) and the user
    agrees, pass True to let Bambu Studio come to the front and use the mouse briefly."""
    return APP.show(_path(path), on_unsaved=on_unsaved, allow_foreground=allow_foreground)


@tool
def app_switch_tab(tab: Literal["Prepare", "Preview", "Device", "Project", "Calibration", "Filament Manager"],
                   allow_foreground: bool = False) -> dict:
    """Switch the Bambu Studio window to a tab, in the background (no focus or mouse use).
    allow_foreground: leave False. Only if a background click fails (the tool then says so) and the user
    agrees, pass True to let Bambu Studio come to the front and use the mouse briefly."""
    return APP.switch_tab(tab, allow_foreground=allow_foreground)


@tool
def app_slice(allow_foreground: bool = False) -> dict:
    """Press "Slice plate" in Bambu Studio and wait until slicing finishes (the app switches to Preview).
    Slice numbers are drawn in the 3D view; use slice_project / inspect_project on the file for time and grams.
    allow_foreground: leave False. Only if a background click fails (the tool then says so) and the user
    agrees, pass True to let Bambu Studio come to the front and use the mouse briefly."""
    return APP.slice(allow_foreground=allow_foreground)


@tool
def app_status(allow_foreground: bool = False) -> dict:
    """Printer status as shown in Bambu Studio's Device tab (works without Developer Mode, through the app's
    cloud connection): job name, state, progress %, layer, time left, weight, temperatures. Read in
    place from the app's Device page without switching tabs, so nothing changes on screen.
    allow_foreground: leave False. Only if a background click fails (the tool then says so) and the user
    agrees, pass True to let Bambu Studio come to the front and use the mouse briefly."""
    return APP.status(allow_foreground=allow_foreground)


@tool
def app_print(confirm: bool = False, allow_foreground: bool = False) -> dict:
    """Press "Print plate" in Bambu Studio and read the "Send print job" dialog (job, time, weight, printer,
    options). With confirm=False (default) the dialog is closed again without printing: show the details to
    the user. Only call with confirm=True after the user has explicitly told you to start this print; it
    presses Send and the printer starts.
    allow_foreground: leave False. Only if a background click fails (the tool then says so) and the user
    agrees, pass True to let Bambu Studio come to the front and use the mouse briefly."""
    return APP.print_job(confirm=confirm, allow_foreground=allow_foreground)


def _app_bridge_ready() -> bool:
    return appbridge.available() and appbridge.single_instance_enabled(CFG.bambu_data_dir) is True and APP.running()


@tool
def open_in_bambu(path: str, app: Literal["connect", "studio"] = "connect") -> dict:
    """Open a project or sliced file in Bambu Connect (to print) or Bambu Studio (to review/edit in the GUI)."""
    return send_to_bambu_app(_path(path), CFG.bambu_studio_path, prefer=app)


@tool
def camera_snapshot(printer: str | None = None):
    """Take a photo with the printer's camera."""
    data = cam.snapshot(CFG.printer(printer))
    return Image(data=data, format="jpeg")


def main() -> None:
    try:
        mcp.run()
    finally:
        POOL.close_all()


if __name__ == "__main__":
    main()
