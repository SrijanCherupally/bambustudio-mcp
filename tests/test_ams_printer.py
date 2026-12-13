import json
from types import SimpleNamespace

from bambustudio_mcp.ams import auto_map
from bambustudio_mcp.config import PrinterConfig
from bambustudio_mcp.printer import BambuPrinter

REPORT = {
    "print": {
        "command": "push_status", "msg": 0, "gcode_state": "RUNNING", "mc_percent": 42, "mc_remaining_time": 63,
        "layer_num": 10, "total_layer_num": 100, "nozzle_temper": 219.5, "nozzle_target_temper": 220,
        "bed_temper": 55, "bed_target_temper": 55, "cooling_fan_speed": "15", "spd_lvl": 2,
        "subtask_name": "benchy", "lights_report": [{"node": "chamber_light", "mode": "on"}],
        "ams": {"tray_now": "1", "ams": [{"id": "0", "humidity": "4", "temp": "24", "tray": [
            {"id": "0", "tray_type": "PLA", "tray_color": "FFFFFFFF", "remain": 80},
            {"id": "1", "tray_type": "PLA", "tray_color": "C12E1FFF", "remain": 50},
            {"id": "2", "tray_type": "PETG", "tray_color": "000000FF", "remain": 90},
            {"id": "3"},
        ]}]},
        "vt_tray": {"tray_type": "TPU", "tray_color": "00FF00FF"},
    }
}


def make_printer():
    p = BambuPrinter(PrinterConfig("p", "1.2.3.4", "SN", "code", "X1C"))
    p._on_message(None, None, SimpleNamespace(payload=json.dumps(REPORT).encode()))
    return p


def test_state_merge_and_summary():
    p = make_printer()
    assert p.got_full_state.is_set()
    p._on_message(None, None, SimpleNamespace(payload=json.dumps({"print": {"command": "push_status", "mc_percent": 43}}).encode()))
    s = p.status_summary()
    assert s["progress_pct"] == 43 and s["state"] == "RUNNING"
    assert s["layer"] == "10/100" and s["speed"] == "standard"
    assert s["fans_pct"]["part"] == 100
    assert s["lights"] == {"chamber_light": "on"}
    trays = s["ams"]["units"][0]["trays"]
    assert trays[1]["color"] == "#C12E1F" and trays[3]["empty"]


def test_auto_map():
    p = make_printer()
    mapping, notes = auto_map(
        [{"slot": 1, "type": "PLA", "color": "#FF0000"}, {"slot": 3, "type": "PETG", "color": "#111111"},
         {"slot": 4, "type": "TPU", "color": "#00FF00"}],
        p.ams_summary())
    assert mapping == [1, -1, 2, 254]


def test_start_print_payload(monkeypatch):
    p = make_printer()
    sent = {}
    monkeypatch.setattr(p, "publish", lambda payload, wait_response=0: sent.update(payload) or {"result": "success"})
    p.start_print("my part.gcode.3mf", 2, ams_mapping=[1, -1])
    cmd = sent["print"]
    assert cmd["command"] == "project_file"
    assert cmd["param"] == "Metadata/plate_2.gcode"
    assert cmd["url"] == "file:///sdcard/my part.gcode.3mf"
    assert cmd["ams_mapping"] == [1, -1] and cmd["use_ams"] is True


def test_check_response_and_handoff_url():
    import pytest
    from bambustudio_mcp.handoff import bambu_connect_url
    from bambustudio_mcp.printer import CommandRejected, check_response

    assert check_response({"result": "success"}, "pause", "normal")["acknowledged"]
    assert not check_response(None, "pause", "normal")["acknowledged"]
    with pytest.raises(CommandRejected):
        check_response({"result": "fail", "reason": "no permission"}, "pause", "normal")
    url = bambu_connect_url("/tmp/my cube.gcode.3mf")
    from pathlib import Path
    from urllib.parse import quote

    expected_path = quote(str(Path("/tmp/my cube.gcode.3mf").resolve()), safe="")  # C:\tmp\... on Windows
    assert url == f"bambu-connect://import-file?path={expected_path}&name=my%20cube&version=1.0.0"
