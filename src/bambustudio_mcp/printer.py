"""Direct LAN control of a Bambu Lab printer over its local MQTT broker (TLS :8883).

The connection is opened once and kept alive; the printer pushes state reports that are
merged into an in-memory snapshot, so status queries are instant.

Requires LAN mode (and, on firmware with Authorization Control, Developer Mode) on the printer.
"""

from __future__ import annotations

import json
import logging
import secrets
import ssl
import threading
import time
from typing import Any

import paho.mqtt.client as mqtt

from .config import PrinterConfig

log = logging.getLogger(__name__)

SPEED_LEVELS = {"silent": 1, "standard": 2, "sport": 3, "ludicrous": 4}
SPEED_NAMES = {v: k for k, v in SPEED_LEVELS.items()}
FAN_INDEX = {"part": 1, "aux": 2, "chamber": 3}
EXTERNAL_SPOOL_ID = 254


def deep_merge(dst: dict, src: dict) -> dict:
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            deep_merge(dst[k], v)
        else:
            dst[k] = v
    return dst


def _to_int(v: Any, default: int | None = None) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _to_float(v: Any, default: float | None = None) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def fan_percent(raw: Any) -> int | None:
    """Bambu reports fan speeds as 0-15 strings; convert to %."""
    v = _to_int(raw)
    if v is None:
        return None
    return round(v / 15 * 100)


class CommandRejected(RuntimeError):
    pass


NORMAL_MODE_HINT = (
    "The printer did not accept this command. In normal (non-Developer) mode Bambu firmware only accepts "
    "control commands from Bambu's own apps. Use Bambu Studio / Handy / Connect for this, or enable "
    "LAN Only + Developer Mode and set \"mode\": \"developer\" in the config."
)


def check_response(resp: dict | None, command: str, mode: str) -> dict:
    """Turn printer replies into clear results. Raises CommandRejected on explicit failure."""
    if resp is None:
        return {
            "sent": command,
            "acknowledged": False,
            "note": "No acknowledgement from the printer. " + (NORMAL_MODE_HINT if mode != "developer" else
                    "It may still have applied it; check printer_status."),
        }
    result = str(resp.get("result", "")).lower()
    if result in ("fail", "failed", "error") or resp.get("err_code") or resp.get("reason") in ("auth", "unauthorized"):
        raise CommandRejected(f"{command} rejected by printer: {resp.get('reason') or resp.get('err_code') or resp}. "
                              + (NORMAL_MODE_HINT if mode != "developer" else ""))
    return {"sent": command, "acknowledged": True, "result": resp.get("result", "ok")}


class BambuPrinter:
    def __init__(self, cfg: PrinterConfig):
        self.cfg = cfg
        self.state: dict[str, Any] = {}
        self.info: dict[str, Any] = {}
        self.last_report: float = 0.0
        self.connected = threading.Event()
        self.got_full_state = threading.Event()
        self._lock = threading.Lock()
        self._seq = 0
        self._last_error: str | None = None
        self._client: mqtt.Client | None = None
        self._responses: dict[str, dict] = {}
        self._resp_cv = threading.Condition()

    # ------------------------------------------------------------------ connection
    @property
    def report_topic(self) -> str:
        return f"device/{self.cfg.serial}/report"

    @property
    def request_topic(self) -> str:
        return f"device/{self.cfg.serial}/request"

    def _make_client(self) -> mqtt.Client:
        client_id = f"bambustudio-mcp-{secrets.token_hex(4)}"
        try:
            client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id, protocol=mqtt.MQTTv311)
        except AttributeError:  # paho < 2
            client = mqtt.Client(client_id=client_id, protocol=mqtt.MQTTv311)
        client.username_pw_set("bblp", self.cfg.access_code)
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE  # printer uses a self-signed cert
        client.tls_set_context(ctx)
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        client.reconnect_delay_set(1, 15)
        return client

    def connect(self, timeout: float = 10.0) -> None:
        if self._client is None:
            self._client = self._make_client()
            self._client.connect_async(self.cfg.ip, 8883, keepalive=30)
            self._client.loop_start()
        if not self.connected.wait(timeout):
            err = self._last_error or "timed out"
            raise ConnectionError(
                f"Could not connect to printer {self.cfg.name} at {self.cfg.ip}:8883 ({err}). "
                "Check the IP, access code, that LAN mode is on, and (on newer firmware) Developer Mode."
            )

    def ensure_ready(self, timeout: float = 10.0) -> None:
        self.connect(timeout)
        if not self.got_full_state.wait(timeout):
            self.request_pushall()
            self.got_full_state.wait(5)

    def close(self) -> None:
        if self._client is not None:
            self._client.loop_stop()
            self._client.disconnect()
            self._client = None
            self.connected.clear()

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        rc = getattr(reason_code, "value", reason_code)
        if rc == 0:
            client.subscribe(self.report_topic)
            self.connected.set()
            self._last_error = None
            self.request_pushall()
            self.publish({"info": {"command": "get_version"}})
        else:
            self._last_error = f"MQTT connect refused: {reason_code} (bad access code?)"
            log.warning(self._last_error)

    def _on_disconnect(self, client, userdata, *args):
        self.connected.clear()

    def _on_message(self, client, userdata, msg):
        try:
            payload = json.loads(msg.payload)
        except Exception:
            return
        with self._lock:
            self.last_report = time.time()
            if "print" in payload:
                p = payload["print"]
                if p.get("command") == "push_status":
                    deep_merge(self.state, p)
                    if p.get("msg") == 0 or "gcode_state" in p and "ams" in p:
                        self.got_full_state.set()
                    elif len(p) > 30:
                        self.got_full_state.set()
            if "info" in payload and payload["info"].get("command") == "get_version":
                self.info = payload["info"]
        # record responses to requests (keyed by sequence_id)
        for section in payload.values():
            if isinstance(section, dict) and "sequence_id" in section:
                with self._resp_cv:
                    self._responses[str(section["sequence_id"])] = section
                    self._resp_cv.notify_all()

    # ------------------------------------------------------------------ publishing
    def _next_seq(self) -> str:
        self._seq += 1
        return str(20000 + self._seq)

    def publish(self, payload: dict, wait_response: float = 0.0) -> dict | None:
        if self._client is None or not self.connected.is_set():
            self.connect()
        section = next(iter(payload.values()))
        seq = self._next_seq()
        section.setdefault("sequence_id", seq)
        seq = str(section["sequence_id"])
        info = self._client.publish(self.request_topic, json.dumps(payload), qos=1)
        info.wait_for_publish(5)
        if wait_response > 0:
            deadline = time.time() + wait_response
            with self._resp_cv:
                while seq not in self._responses and time.time() < deadline:
                    self._resp_cv.wait(deadline - time.time())
                return self._responses.pop(seq, None)
        return None

    def request_pushall(self) -> None:
        if self._client is not None:
            self._client.publish(
                self.request_topic,
                json.dumps({"pushing": {"sequence_id": "0", "command": "pushall", "version": 1, "push_target": 1}}),
            )

    # ------------------------------------------------------------------ commands
    def gcode(self, lines: str) -> dict | None:
        if not lines.endswith("\n"):
            lines += "\n"
        return self.publish({"print": {"command": "gcode_line", "param": lines}}, wait_response=3)

    def pause(self):
        return self.publish({"print": {"command": "pause", "param": ""}}, wait_response=3)

    def resume(self):
        return self.publish({"print": {"command": "resume", "param": ""}}, wait_response=3)

    def stop(self):
        return self.publish({"print": {"command": "stop", "param": ""}}, wait_response=3)

    def set_speed(self, level: int):
        return self.publish({"print": {"command": "print_speed", "param": str(level)}}, wait_response=3)

    def set_light(self, node: str, on: bool):
        return self.publish(
            {
                "system": {
                    "command": "ledctrl",
                    "led_node": node,
                    "led_mode": "on" if on else "off",
                    "led_on_time": 500,
                    "led_off_time": 500,
                    "loop_times": 0,
                    "interval_time": 0,
                }
            },
            wait_response=3,
        )

    def skip_objects(self, ids: list[int]):
        return self.publish({"print": {"command": "skip_objects", "obj_list": ids}}, wait_response=3)

    def calibrate(self, bed_leveling: bool, vibration: bool, motor_noise: bool):
        option = (2 if vibration else 0) | (4 if bed_leveling else 0) | (8 if motor_noise else 0)
        return self.publish({"print": {"command": "calibration", "option": option}}, wait_response=3)

    def ams_change_filament(self, target: int, cur_temp: int = 220, tar_temp: int = 220):
        return self.publish(
            {"print": {"command": "ams_change_filament", "target": target, "curr_temp": cur_temp, "tar_temp": tar_temp}},
            wait_response=3,
        )

    def ams_set_filament(self, ams_id: int, tray_id: int, tray_type: str, color_rgba: str,
                         temp_min: int, temp_max: int, tray_info_idx: str = ""):
        return self.publish(
            {
                "print": {
                    "command": "ams_filament_setting",
                    "ams_id": ams_id,
                    "tray_id": tray_id,
                    "tray_info_idx": tray_info_idx,
                    "tray_color": color_rgba,
                    "nozzle_temp_min": temp_min,
                    "nozzle_temp_max": temp_max,
                    "tray_type": tray_type,
                }
            },
            wait_response=3,
        )

    def ams_control(self, action: str):
        return self.publish({"print": {"command": "ams_control", "param": action}}, wait_response=3)

    def clean_print_error(self):
        return self.publish({"print": {"command": "clean_print_error", "subtask_id": "", "print_error": 0}})

    def start_print(self, remote_name: str, plate: int = 1, *, use_ams: bool = True,
                    ams_mapping: list[int] | None = None, timelapse: bool = False,
                    bed_leveling: bool = True, flow_cali: bool = True, vibration_cali: bool = True,
                    layer_inspect: bool = True, bed_type: str = "auto", md5: str = "",
                    subtask_name: str | None = None):
        url = self.cfg.file_url_prefix + remote_name.lstrip("/")
        payload = {
            "print": {
                "command": "project_file",
                "param": f"Metadata/plate_{plate}.gcode",
                "project_id": "0",
                "profile_id": "0",
                "task_id": "0",
                "subtask_id": "0",
                "subtask_name": subtask_name or remote_name.rsplit("/", 1)[-1].removesuffix(".3mf").removesuffix(".gcode"),
                "url": url,
                "file": remote_name.rsplit("/", 1)[-1],
                "md5": md5,
                "bed_type": bed_type,
                "timelapse": timelapse,
                "bed_leveling": bed_leveling,
                "bed_levelling": bed_leveling,
                "flow_cali": flow_cali,
                "vibration_cali": vibration_cali,
                "layer_inspect": layer_inspect,
                "use_ams": use_ams,
                "ams_mapping": ams_mapping if ams_mapping is not None else [],
            }
        }
        return self.publish(payload, wait_response=5)

    # ------------------------------------------------------------------ state views
    def snapshot(self) -> dict:
        with self._lock:
            return json.loads(json.dumps(self.state))

    def status_summary(self) -> dict:
        s = self.snapshot()
        lights = {l.get("node"): l.get("mode") for l in s.get("lights_report", []) or []}
        summary = {
            "printer": self.cfg.name,
            "model": self.cfg.model or None,
            "state": s.get("gcode_state"),
            "job": s.get("subtask_name") or None,
            "file": s.get("gcode_file") or None,
            "progress_pct": _to_int(s.get("mc_percent")),
            "remaining_min": _to_int(s.get("mc_remaining_time")),
            "layer": f"{s.get('layer_num')}/{s.get('total_layer_num')}" if s.get("total_layer_num") else None,
            "stage": s.get("mc_print_stage"),
            "speed": SPEED_NAMES.get(_to_int(s.get("spd_lvl"), 0)),
            "nozzle_temp": _to_float(s.get("nozzle_temper")),
            "nozzle_target": _to_float(s.get("nozzle_target_temper")),
            "bed_temp": _to_float(s.get("bed_temper")),
            "bed_target": _to_float(s.get("bed_target_temper")),
            "chamber_temp": _to_float(s.get("chamber_temper")),
            "fans_pct": {
                "part": fan_percent(s.get("cooling_fan_speed")),
                "aux": fan_percent(s.get("big_fan1_speed")),
                "chamber": fan_percent(s.get("big_fan2_speed")),
                "heatbreak": fan_percent(s.get("heatbreak_fan_speed")),
            },
            "lights": lights or None,
            "nozzle": {"diameter": s.get("nozzle_diameter"), "type": s.get("nozzle_type")},
            "wifi_signal": s.get("wifi_signal"),
            "print_error": s.get("print_error") or None,
            "hms_errors": s.get("hms") or None,
            "sdcard": s.get("sdcard"),
            "connected": self.connected.is_set(),
            "last_report_age_s": round(time.time() - self.last_report, 1) if self.last_report else None,
        }
        ams = self.ams_summary()
        if ams["units"] or ams["external"]:
            summary["ams"] = ams
        return {k: v for k, v in summary.items() if v is not None}

    def ams_summary(self) -> dict:
        s = self.snapshot()
        ams = s.get("ams") or {}
        units = []
        for unit in ams.get("ams", []) or []:
            trays = []
            for t in unit.get("tray", []) or []:
                tid = _to_int(t.get("id"))
                trays.append({
                    "slot": tid,
                    "global_index": _to_int(unit.get("id"), 0) * 4 + (tid or 0),
                    "type": t.get("tray_type") or None,
                    "name": t.get("tray_sub_brands") or None,
                    "color": ("#" + t["tray_color"][:6]) if t.get("tray_color") else None,
                    "remain_pct": _to_int(t.get("remain")),
                    "nozzle_temp": [t.get("nozzle_temp_min"), t.get("nozzle_temp_max")] if t.get("nozzle_temp_min") else None,
                    "filament_id": t.get("tray_info_idx") or None,
                    "empty": not t.get("tray_type"),
                })
            units.append({
                "ams_id": _to_int(unit.get("id")),
                "humidity": unit.get("humidity"),
                "temp": unit.get("temp"),
                "trays": trays,
            })
        ext = s.get("vt_tray")
        external = None
        if ext:
            external = {
                "global_index": EXTERNAL_SPOOL_ID,
                "type": ext.get("tray_type") or None,
                "color": ("#" + ext["tray_color"][:6]) if ext.get("tray_color") else None,
            }
        return {
            "units": units,
            "external": external,
            "active_tray": _to_int(ams.get("tray_now")),
        }


class PrinterPool:
    """Keeps one live MQTT connection per configured printer."""

    def __init__(self, config):
        self.config = config
        self._printers: dict[str, BambuPrinter] = {}

    def get(self, name: str | None = None, ready: bool = True) -> BambuPrinter:
        pc = self.config.printer(name)
        p = self._printers.get(pc.name)
        if p is None:
            p = BambuPrinter(pc)
            self._printers[pc.name] = p
        if ready:
            p.ensure_ready()
        return p

    def close_all(self):
        for p in self._printers.values():
            p.close()
