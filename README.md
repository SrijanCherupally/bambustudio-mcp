# bambustudio-mcp

MCP server that lets Claude (or any MCP client) import, orient, color, configure, slice and print on
Bambu Lab printers **without clicking through the Bambu Studio GUI**.

* **Slicing / project editing** uses the Bambu Studio command line (headless) plus direct edits of the
  `.3mf` project file, so it is fast and deterministic.
* **Printer control** talks to the printer over your LAN: MQTT (TLS :8883) for status and commands, FTPS
  (:990) to upload files, and the camera stream for snapshots. One connection is kept open, so status
  calls return instantly.

## Tools (44)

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
| Bambu Studio app (Windows) | `show_in_app`, `app_switch_tab`, `app_slice`, `app_status`, `app_print` |

Typical conversation: *"Print the bracket.stl and lid.stl on the X1C, bracket in black PETG and the lid in
white PLA, 0.16 mm layers, 25% gyroid infill, supports on the bracket only."* Claude runs
`create_project` â†’ `assign_filament` / `set_filament_colors` â†’ `set_project_settings` /
`set_object_settings` â†’ `slice_project` â†’ `start_print` (after asking you).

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

### Bambu Studio app bridge (normal mode, Windows)

If your PC can't reach the printer over the LAN (different network, VPN, locked-down firmware), the
MCP can work **through the running Bambu Studio app**, which is already connected to the printer via the
Bambu cloud. It drives the app window with Windows UI Automation (finds controls by name, clicks them):

| Tool | What it does in Bambu Studio |
| --- | --- |
| `show_in_app(path)` | Loads a project / sliced file into the open window. Every edit tool also takes `show_in_app=true` to do this after the change. |
| `app_switch_tab(tab)` | Prepare / Preview / Device / Project / Calibration / Filament Manager |
| `app_slice()` | Presses **Slice plate** and waits until slicing finishes |
| `app_status()` | Reads the **Device** tab: job, state, progress %, layer, time left, weight, temperatures |
| `app_print(confirm=False)` | Presses **Print plate**, reads the *Send print job* dialog (job, time, weight, printer, options) and closes it. `confirm=True` presses **Send**: Claude only does this after you say so. |

`start_print` uses this path automatically in normal mode when Bambu Studio is running with single
instance on (`confirm=true` to actually send).

Requirements and limits:

* **Preferences â†’ "Allow only one instance" must be on** in Bambu Studio. Otherwise opening a file starts a
  second Bambu Studio window, and `show_in_app` refuses and tells you to turn it on.
* If the open project has unsaved changes, Bambu Studio asks first; `show_in_app` cancels by default (nothing
  is lost) and reports it, so Claude can ask whether to save or discard.
* Everything runs in the background: clicks are posted straight to Bambu Studio's controls, so it never
  comes to the front and the mouse is not used. If Bambu Studio grabs the focus while loading a file, the
  focus goes straight back to the window you were in. A minimized Bambu Studio is restored behind your
  other windows for the action and minimized again afterwards.
* Files are handed to the running app directly (the same message its second instance would send), so
  no new process starts. Bambu Studio still raises itself when it loads a file, starts slicing, opens
  the print dialog or shows the Device tab, so for those actions its window is made fully transparent
  (and put back afterwards): nothing is drawn, and the focus goes straight back to your window.
* Known limit: during those four actions Bambu Studio's own code still takes the keyboard focus for a
  few milliseconds (invisibly) before it is handed back. It is not caused by the bridge (all its window
  calls are non-activating and it injects no input) and it is not stopped by LockSetForegroundWindow or
  WS_EX_NOACTIVATE; a key pressed in exactly that instant could reach Bambu Studio.
* `app_status` reads the Device page in place (even while another tab is showing or the app is
  minimized), so it doesn't touch the app at all.
* Dialogs Bambu Studio opens during an action (print dialog, "Drop project file", questions) are moved
  off-screen the moment they appear and handled there; any still open afterwards are put back.
* If a background click has no effect, the tool returns an error rather than taking over the screen; only
  `allow_foreground=true` (ask the user first) lets it bring the app forward and click for real.
* Not readable from the app (drawn by the app itself): the 3D view, slice results in Preview (use
  `slice_project` / `inspect_project`), the object list, filament colours, the AMS display, fan readouts,
  and the filament-to-AMS mapping in the print dialog. Heater labels in `app_status` are by position.
* Changing presets or individual settings is done on the project file (CLI), not by clicking in the app.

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
the printer screen (Settings â†’ Network / Device).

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
* `ams_mapping` maps each project filament slot to a tray: AMS1 = 0-3, AMS2 = 4-7, â€¦, external spool = 254.
  `start_print` picks trays automatically (same type, closest color) and reports what it chose.
* H2D dual-nozzle printers may need an explicit mapping; please report issues.

## Development

```bash
pip install -e .[dev]
pytest
```
