# bambustudio-mcp

MCP server that lets Claude (or any MCP client) import, orient, color, configure, slice and print on
Bambu Lab printers **without clicking through the Bambu Studio GUI**.

* **Slicing / project editing** uses the Bambu Studio command line (headless) plus direct edits of the
  `.3mf` project file, so it is fast and deterministic.
* **Printer control** talks to the printer over your LAN: MQTT (TLS :8883) for status and commands, FTPS
  (:990) to upload files, and the camera stream for snapshots. One connection is kept open, so status
  calls return instantly.

## Tools (39)

| Area | Tools |
| --- | --- |
| Setup & presets | `get_setup_info`, `list_presets`, `get_preset` |
| Projects | `create_project`, `inspect_project`, `orient_and_arrange`, `transform_object` (rotate/scale/move), `preview_plate` |
| Colors & filaments | `set_filament_colors`, `assign_filament` (per object or part), `set_filament_presets` |
| Settings | `set_project_settings` (any slicer key), `set_object_settings` (per object/part overrides), `set_plate_settings`, `apply_presets` |
| Slicing | `slice_project` (time, grams and meters per filament, warnings) |
| Printing | `start_print` (auto-slice, then Bambu Connect hand-off or direct start), `open_in_bambu`, `print_control` (pause/resume/stop), `set_print_speed`, `skip_objects` |
| Printer | `printer_status`, `printer_raw_state`, `set_temperature`, `set_fan`, `set_light`, `send_gcode`, `home_axes`, `jog`, `run_calibration`, `clear_print_error`, `camera_snapshot` |
| AMS | `ams_status`, `ams_load_filament`, `ams_unload_filament`, `set_ams_tray` |
| SD card | `list_printer_files`, `upload_to_printer`, `delete_printer_file` |

Typical conversation: *"Print the bracket.stl and lid.stl on the X1C, bracket in black PETG and the lid in
white PLA, 0.16 mm layers, 25% gyroid infill, supports on the bracket only."* Claude runs
`create_project` → `assign_filament` / `set_filament_colors` → `set_project_settings` /
`set_object_settings` → `slice_project` → `start_print` (after asking you).

## Requirements

* Bambu Studio installed (Windows, macOS or Linux). Tested against 2.x.
* Python 3.10+.
* Printer on the same network as the PC. **No Developer Mode needed** (see "Printer modes").
* For X1/H2-series camera snapshots: `ffmpeg` on PATH (`winget install ffmpeg`). P1/A1 cameras need nothing.

## Printer modes

Set `"mode"` per printer in the config.

| | `normal` (default) | `developer` |
| --- | --- | --- |
| Printer setup | Unchanged: cloud, Handy app all keep working | LAN Only + Developer Mode on the printer |
| Slicing, orienting, colors, settings | Yes | Yes |
| Live status, progress, temps, AMS | Yes (read over LAN) | Yes |
| Start a print | Sliced job opens in **Bambu Connect** (or Bambu Studio); you press Print | Fully automatic upload + start |
| Pause/stop, speed, temps, fans, light, G-code | Firmware refuses (tool says so) | Yes |

Bambu's Authorization Control firmware only accepts control commands from Bambu's own apps unless
Developer Mode is on, so `normal` hands the final click to Bambu Connect, Bambu's official route for
third-party tools. Install it from https://bambulab.com/en/software/bambu-connect for the smoothest flow.

## Install

```powershell
git clone https://github.com/SrijanCherupally/bambustudio-mcp.git
cd bambustudio-mcp
py -m venv .venv
.venv\Scripts\pip install -e .
```

## Configure (secrets stay out of the repo)

Create `%USERPROFILE%\.bambustudio-mcp\config.json` (macOS/Linux: `~/.bambustudio-mcp/config.json`).
Copy `config.example.json` and fill in your printer's details. IP, serial and access code are on
the printer screen (Settings → Network / Device).

```json
{
  "printers": {
    "x1c": {"ip": "192.168.1.50", "serial": "00M00A000000000", "access_code": "12345678", "model": "X1C", "mode": "normal"}
  },
  "default_printer": "x1c",
  "work_dir": "C:/Users/you/BambuMCP"
}
```

`bambu_studio_path` is auto-detected (`C:\Program Files\Bambu Studio\bambu-studio.exe`); set it if you
installed elsewhere. Your own presets from `%APPDATA%\BambuStudio\user\...` are picked up automatically.
Env vars `BAMBU_IP`, `BAMBU_SERIAL`, `BAMBU_ACCESS_CODE`, `BAMBU_MODEL` work too.

## Add to Claude

**Claude Desktop / Cowork**: edit `%APPDATA%\Claude\claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "bambustudio": {
      "command": "C:\\path\\to\\bambustudio-mcp\\.venv\\Scripts\\python.exe",
      "args": ["-m", "bambustudio_mcp"]
    }
  }
}
```

Restart Claude Desktop.

**Claude Code**:

```powershell
claude mcp add bambustudio -s user -- C:\path\to\bambustudio-mcp\.venv\Scripts\python.exe -m bambustudio_mcp
```

## Notes and limits

* Relative file paths are resolved against `work_dir`.
* `set_project_settings` accepts any key Bambu Studio uses; `get_preset` shows the key names and current values.
* Face-painting (paint-by-color brush), modifiers and text/emboss still need the GUI. Per-object and
  per-part filament assignment work here.
* `ams_mapping` maps each project filament slot to a tray: AMS1 = 0-3, AMS2 = 4-7, …, external spool = 254.
  `start_print` picks trays automatically (same type, closest color) and reports what it chose.
* H2D dual-nozzle printers may need an explicit mapping; please report issues.

## Development

```bash
pip install -e .[dev]
pytest
```
