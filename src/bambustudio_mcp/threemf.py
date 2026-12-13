"""Read and edit Bambu Studio 3MF projects directly (fast, no GUI).

Bambu's 3MF layout:
  3D/3dmodel.model                  build items (object placement transforms)
  3D/Objects/object_N.model         meshes (referenced via components)
  Metadata/model_settings.config    per-object / per-part filament + setting overrides, plates
  Metadata/project_settings.config  full slicer config (JSON)
  Metadata/slice_info.config        results after slicing (time, weight, filaments)
  Metadata/plate_N.gcode / .png     sliced gcode and thumbnails

We deliberately edit 3dmodel.model with targeted regex substitutions instead of an XML
round-trip, because Bambu's parser relies on literal namespace prefixes (``p:path``).
"""

from __future__ import annotations

import json
import math
import re
import shutil
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .presets import coerce_like

MODEL_PATH = "3D/3dmodel.model"
MODEL_SETTINGS = "Metadata/model_settings.config"
PROJECT_SETTINGS = "Metadata/project_settings.config"
SLICE_INFO = "Metadata/slice_info.config"

KEY_SETTINGS = [
    "printer_settings_id", "print_settings_id", "filament_settings_id", "nozzle_diameter",
    "layer_height", "initial_layer_print_height", "wall_loops", "top_shell_layers", "bottom_shell_layers",
    "sparse_infill_density", "sparse_infill_pattern", "enable_support", "support_type", "support_style",
    "support_threshold_angle", "brim_type", "brim_width", "curr_bed_type", "enable_prime_tower",
    "print_sequence", "seam_position", "ironing_type", "timelapse_type", "spiral_mode",
]


# --------------------------------------------------------------------------- matrix helpers
Mat = list[list[float]]  # 3x3, column-vector convention: p' = A p + T


def parse_transform(s: str | None) -> tuple[Mat, list[float]]:
    if not s:
        return [[1, 0, 0], [0, 1, 0], [0, 0, 1]], [0.0, 0.0, 0.0]
    m = [float(x) for x in s.split()]
    if len(m) != 12:
        raise ValueError(f"bad 3MF transform: {s}")
    # 3MF row-vector form: x'_i = sum_j p_j * M[j][i] + m[9+i], with M[j][i] = m[3j+i]
    A = [[m[3 * j + i] for j in range(3)] for i in range(3)]
    T = m[9:12]
    return A, T


def format_transform(A: Mat, T: list[float]) -> str:
    vals = []
    for j in range(3):
        for i in range(3):
            vals.append(A[i][j])
    vals.extend(T)
    return " ".join(_fmt(v) for v in vals)


def _fmt(v: float) -> str:
    if abs(v) < 1e-12:
        v = 0.0
    s = f"{v:.9f}".rstrip("0").rstrip(".")
    return s if s not in ("-0", "") else "0"


def matmul(A: Mat, B: Mat) -> Mat:
    return [[sum(A[i][k] * B[k][j] for k in range(3)) for j in range(3)] for i in range(3)]


def matvec(A: Mat, v: list[float]) -> list[float]:
    return [sum(A[i][k] * v[k] for k in range(3)) for i in range(3)]


def rotation(rx: float = 0, ry: float = 0, rz: float = 0) -> Mat:
    """Rotation in degrees applied X, then Y, then Z (extrinsic)."""
    ax, ay, az = (math.radians(a) for a in (rx, ry, rz))
    Rx = [[1, 0, 0], [0, math.cos(ax), -math.sin(ax)], [0, math.sin(ax), math.cos(ax)]]
    Ry = [[math.cos(ay), 0, math.sin(ay)], [0, 1, 0], [-math.sin(ay), 0, math.cos(ay)]]
    Rz = [[math.cos(az), -math.sin(az), 0], [math.sin(az), math.cos(az), 0], [0, 0, 1]]
    return matmul(Rz, matmul(Ry, Rx))


# --------------------------------------------------------------------------- project class
@dataclass
class ObjectRef:
    id: int
    name: str


class Project:
    """In-memory view of a 3MF. Call save() to write changes."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        if not self.path.exists():
            raise FileNotFoundError(self.path)
        with zipfile.ZipFile(self.path) as z:
            self._infos = {i.filename: i for i in z.infolist()}
            self._files: dict[str, bytes] = {n: z.read(n) for n in z.namelist()}
        self._dirty: set[str] = set()
        self._settings_tree: ET.ElementTree | None = None
        self._project_cfg: dict | None = None

    # ------------------------------------------------------------- raw access
    def names(self) -> list[str]:
        return list(self._files)

    def read(self, name: str) -> bytes | None:
        return self._files.get(name)

    def write(self, name: str, data: bytes) -> None:
        self._files[name] = data
        self._dirty.add(name)

    _THUMB_RE = re.compile(r"Metadata/(plate|plate_no_light|top|pick)_\d+(_small)?\.png")

    def drop_plate_thumbnails(self) -> int:
        """Remove plate renders so the CLI draws fresh ones (it keeps stale ones otherwise)."""
        names = [n for n in self._files if self._THUMB_RE.fullmatch(n)]
        for n in names:
            del self._files[n]
        if names:
            self._dirty.add("__thumbnails__")
        return len(names)

    @property
    def is_sliced(self) -> bool:
        return any(re.fullmatch(r"Metadata/plate_\d+\.gcode", n) for n in self._files)

    # ------------------------------------------------------------- project settings (JSON)
    @property
    def project_settings(self) -> dict:
        if self._project_cfg is None:
            raw = self._files.get(PROJECT_SETTINGS)
            self._project_cfg = json.loads(raw) if raw else {}
        return self._project_cfg

    def set_project_settings(self, values: dict[str, Any], filament_slot: int | None = None) -> dict:
        cfg = self.project_settings
        changed = {}
        for k, v in values.items():
            old = cfg.get(k)
            if filament_slot is not None and isinstance(old, list):
                idx = filament_slot - 1
                if not 0 <= idx < len(old):
                    raise IndexError(f"filament slot {filament_slot} out of range for {k} (has {len(old)})")
                new = list(old)
                new[idx] = coerce_like("", v)
            else:
                new = coerce_like(old, v)
            cfg[k] = new
            changed[k] = {"old": old, "new": new}
            self._mark_different(k)
        self._project_cfg = cfg
        self._dirty.add(PROJECT_SETTINGS)
        return changed

    # Per-filament keys the CLI leaves at length 1 when it loads several filaments from files.
    _PER_FILAMENT_KEYS = ("default_filament_colour", "filament_change_length_nc", "filament_colour", "filament_map",
                          "filament_map_2", "filament_is_mixed", "filament_mixed_gradient",
                          "filament_mixed_gradient_curve", "filament_mixed_gradient_per_part", "filament_nozzle_map",
                          "filament_volume_map", "filament_multi_colour", "filament_colour_type")

    def repair_for_cli(self) -> list[str]:
        """Fix config the Bambu Studio CLI writes inconsistently, so the project slices.

        - ``extruder_nozzle_stats`` empty (CLI export without slicing) -> slicing fails with -100 on
          multi-nozzle printers (H2D/X2D).
        - With several filaments, a few per-filament lists stay at length 1 and the flush matrix has the
          wrong size -> slicing fails with -100 as soon as the filaments differ.
        Returns the keys changed."""
        cfg = self.project_settings
        if not cfg:
            return []
        changed: list[str] = []
        n_fil = len(cfg.get("filament_settings_id") or [])
        n_ext = len(cfg.get("nozzle_diameter") or []) or 1
        if not cfg.get("extruder_nozzle_stats") and cfg.get("nozzle_volume_type"):
            cfg["extruder_nozzle_stats"] = [f"{t}#1" for t in cfg["nozzle_volume_type"]]
            changed.append("extruder_nozzle_stats")
        if n_fil > 1:
            for k in self._PER_FILAMENT_KEYS:
                v = cfg.get(k)
                if isinstance(v, list) and 0 < len(v) < n_fil:
                    cfg[k] = v + [v[-1]] * (n_fil - len(v))
                    changed.append(k)
            if isinstance(cfg.get("flush_multiplier"), list) and len(cfg["flush_multiplier"]) < n_ext:
                fm = cfg["flush_multiplier"]
                cfg["flush_multiplier"] = fm + [fm[-1]] * (n_ext - len(fm))
                changed.append("flush_multiplier")
            m = cfg.get("flush_volumes_matrix")
            if isinstance(m, list) and len(m) != n_ext * n_fil * n_fil:
                off = next((x for x in m if x not in ("0", "0.0")), "280")
                cfg["flush_volumes_matrix"] = ["0" if i == j else off
                                               for _ in range(n_ext) for i in range(n_fil) for j in range(n_fil)]
                changed.append("flush_volumes_matrix")
            vec = cfg.get("flush_volumes_vector")
            if isinstance(vec, list) and len(vec) != n_ext * n_fil:
                cfg["flush_volumes_vector"] = [vec[0] if vec else "140"] * (n_ext * n_fil)
                changed.append("flush_volumes_vector")
        if changed:
            self._dirty.add(PROJECT_SETTINGS)
        return changed

    def _mark_different(self, key: str) -> None:
        """Record the key in different_settings_to_system so Bambu Studio shows it as modified."""
        cfg = self.project_settings
        diff = cfg.get("different_settings_to_system")
        if not isinstance(diff, list) or not diff:
            return
        # index 0 = process; we only track process-level keys here
        parts = [p for p in diff[0].split(";") if p]
        if key not in parts and not key.startswith("filament_"):
            parts.append(key)
            diff[0] = ";".join(parts)

    def filaments(self) -> list[dict]:
        cfg = self.project_settings
        colours = cfg.get("filament_colour") or []
        types = cfg.get("filament_type") or []
        presets = cfg.get("filament_settings_id") or []
        vendors = cfg.get("filament_vendor") or []
        n = max(len(colours), len(types), len(presets))
        out = []
        for i in range(n):
            out.append({
                "slot": i + 1,
                "color": colours[i] if i < len(colours) else None,
                "type": types[i] if i < len(types) else None,
                "preset": presets[i] if i < len(presets) else None,
                "vendor": vendors[i] if i < len(vendors) else None,
            })
        return out

    def set_filament_colors(self, colors: dict[int, str]) -> list[dict]:
        cfg = self.project_settings
        col = list(cfg.get("filament_colour") or [])
        for slot, c in colors.items():
            c = normalize_color(c)
            while len(col) < slot:
                col.append(col[-1] if col else "#FFFFFF")
            col[slot - 1] = c
        cfg["filament_colour"] = col
        if "filament_multi_colour" in cfg and isinstance(cfg["filament_multi_colour"], list):
            mc = list(cfg["filament_multi_colour"])
            for slot, c in colors.items():
                while len(mc) < slot:
                    mc.append(mc[-1] if mc else "#FFFFFF")
                mc[slot - 1] = normalize_color(c)
            cfg["filament_multi_colour"] = mc
        self._dirty.add(PROJECT_SETTINGS)
        return self.filaments()

    # ------------------------------------------------------------- model_settings.config (XML)
    @property
    def settings_root(self) -> ET.Element:
        if self._settings_tree is None:
            raw = self._files.get(MODEL_SETTINGS)
            if raw is None:
                root = ET.Element("config")
                self._settings_tree = ET.ElementTree(root)
            else:
                try:
                    root = ET.fromstring(raw)
                except ET.ParseError:
                    root = ET.fromstring(_repair_metadata_quotes(raw))
                self._settings_tree = ET.ElementTree(root)
        return self._settings_tree.getroot()

    def object_overrides(self) -> dict[str, set[str]]:
        """Object id -> keys of its object-level setting overrides."""
        return {o.get("id"): set(self._meta(o)) - {"name", "extruder"} for o in self.settings_root.findall("object")}

    def prune_object_settings(self, keep: dict[str, set[str]] | None = None) -> int:
        """Drop object-level metadata that duplicates global config keys, except keys listed in keep.

        The Bambu Studio CLI copies the whole process config into every object when --orient is used,
        which would silently pin every setting per object (later global changes would not apply)."""
        keep = keep or {}
        config_keys = set(self.project_settings) | {"compatible_printers", "compatible_printers_condition",
                                                    "compatible_prints", "compatible_prints_condition", "inherits"}
        removed = 0
        for o in self.settings_root.findall("object"):
            kept = keep.get(o.get("id"), set())
            for m in list(o.findall("metadata")):
                k = m.get("key")
                if k in config_keys and k not in ("name", "extruder") and k not in kept:
                    o.remove(m)
                    removed += 1
        if removed:
            self._touch_settings()
        return removed

    def _touch_settings(self):
        self._dirty.add(MODEL_SETTINGS)

    @staticmethod
    def _meta(el: ET.Element) -> dict[str, str]:
        return {m.get("key"): m.get("value") for m in el.findall("metadata") if m.get("key")}

    @staticmethod
    def _set_meta(el: ET.Element, key: str, value: str | None) -> None:
        for m in el.findall("metadata"):
            if m.get("key") == key:
                if value is None:
                    el.remove(m)
                else:
                    m.set("value", value)
                return
        if value is not None:
            m = ET.Element("metadata", {"key": key, "value": value})
            # keep metadata before parts
            parts = [i for i, c in enumerate(list(el)) if c.tag != "metadata"]
            if parts:
                el.insert(parts[0], m)
            else:
                el.append(m)

    def _object_el(self, obj: int | str) -> ET.Element:
        objs = self.settings_root.findall("object")
        for o in objs:
            if str(o.get("id")) == str(obj):
                return o
        matches = [o for o in objs if self._meta(o).get("name") == str(obj)]
        if not matches:
            matches = [o for o in objs if str(obj).lower() in (self._meta(o).get("name") or "").lower()]
        if len(matches) == 1:
            return matches[0]
        names = [f"{o.get('id')}:{self._meta(o).get('name')}" for o in objs]
        if not matches:
            raise KeyError(f"No object '{obj}'. Objects: {names}")
        raise KeyError(f"Object '{obj}' is ambiguous. Use the numeric id. Objects: {names}")

    def objects(self) -> list[dict]:
        plates = self.plates()
        obj_plate = {}
        for p in plates:
            for oid in p["object_ids"]:
                obj_plate.setdefault(oid, p["index"])
        items = self._build_items()
        out = []
        for o in self.settings_root.findall("object"):
            meta = self._meta(o)
            oid = int(o.get("id"))
            overrides = {k: v for k, v in meta.items() if k not in ("name", "extruder")}
            parts = []
            for p in o.findall("part"):
                pm = self._meta(p)
                parts.append({
                    "id": int(p.get("id")),
                    "name": pm.get("name"),
                    "type": p.get("subtype", "normal_part"),
                    "filament": int(pm["extruder"]) if pm.get("extruder") else None,
                    "overrides": {k: v for k, v in pm.items() if k not in ("name", "extruder", "matrix", "source_file",
                                  "source_object_id", "source_volume_id", "source_offset_x", "source_offset_y",
                                  "source_offset_z", "mesh_stat")} or None,
                })
            entry = {
                "id": oid,
                "name": meta.get("name"),
                "filament": int(meta["extruder"]) if meta.get("extruder") else 1,
                "plate": obj_plate.get(oid),
                "instances": items.get(oid, {}).get("count", 0),
                "setting_overrides": overrides or None,
                "parts": parts if len(parts) > 1 or any(p["filament"] for p in parts) else None,
            }
            try:
                bb = self.object_bounds(oid)
                entry["size_mm"] = [round(bb[1][i] - bb[0][i], 2) for i in range(3)]
                entry["position_mm"] = [round((bb[1][i] + bb[0][i]) / 2, 2) for i in range(2)] + [round(bb[0][2], 3)]
            except Exception:
                pass
            out.append({k: v for k, v in entry.items() if v is not None})
        return out

    def plates(self) -> list[dict]:
        out = []
        for p in self.settings_root.findall("plate"):
            meta = self._meta(p)
            ids = []
            for mi in p.findall("model_instance"):
                m = self._meta(mi)
                if m.get("object_id"):
                    ids.append(int(m["object_id"]))
            idx = int(meta.get("plater_id", len(out) + 1))
            out.append({
                "index": idx,
                "name": meta.get("plater_name") or None,
                "object_ids": sorted(set(ids)),
                "settings": {k: v for k, v in meta.items() if k not in ("plater_id", "plater_name", "thumbnail_file",
                             "thumbnail_no_light_file", "top_file", "pick_file", "pattern_bbox_file", "pattern_file",
                             "gcode_file", "locked")} or None,
                "sliced": f"Metadata/plate_{idx}.gcode" in self._files,
            })
        return out

    def set_object_filament(self, obj: int | str, filament: int, part: int | str | None = None) -> dict:
        o = self._object_el(obj)
        if part is None:
            self._set_meta(o, "extruder", str(filament))
            # parts inherit object filament unless they have their own; clear part-level overrides
            for p in o.findall("part"):
                if p.get("subtype", "normal_part") == "normal_part":
                    self._set_meta(p, "extruder", None)
        else:
            p = self._part_el(o, part)
            self._set_meta(p, "extruder", str(filament))
        self._touch_settings()
        return {"object": o.get("id"), "part": part, "filament": filament}

    def _part_el(self, o: ET.Element, part: int | str) -> ET.Element:
        parts = o.findall("part")
        for p in parts:
            if str(p.get("id")) == str(part) or self._meta(p).get("name") == str(part):
                return p
        raise KeyError(f"No part '{part}'. Parts: {[(p.get('id'), self._meta(p).get('name')) for p in parts]}")

    def set_object_settings(self, obj: int | str, values: dict[str, Any], part: int | str | None = None) -> dict:
        o = self._object_el(obj)
        el = self._part_el(o, part) if part is not None else o
        global_cfg = self.project_settings
        for k, v in values.items():
            if v is None:
                self._set_meta(el, k, None)
            else:
                existing = global_cfg.get(k)
                val = coerce_like(existing if not isinstance(existing, list) else "", v)
                self._set_meta(el, k, val if isinstance(val, str) else ",".join(val))
        self._touch_settings()
        return {k: v for k, v in self._meta(el).items() if k not in ("name", "matrix", "source_file")}

    def set_plate_settings(self, plate: int, values: dict[str, Any]) -> dict:
        for p in self.settings_root.findall("plate"):
            if self._meta(p).get("plater_id") == str(plate):
                for k, v in values.items():
                    self._set_meta(p, k, None if v is None else coerce_like("", v))
                self._touch_settings()
                return self._meta(p)
        raise KeyError(f"No plate {plate}")

    # ------------------------------------------------------------- geometry
    def _model_xml(self) -> str:
        return self._files[MODEL_PATH].decode("utf-8")

    _ITEM_RE = re.compile(r"<item\b[^>]*?/?>", re.S)

    def _build_items(self) -> dict[int, dict]:
        out: dict[int, dict] = {}
        for m in self._ITEM_RE.finditer(self._model_xml()):
            tag = m.group(0)
            oid = re.search(r'objectid="(\d+)"', tag)
            if not oid:
                continue
            tr = re.search(r'transform="([^"]*)"', tag)
            d = out.setdefault(int(oid.group(1)), {"count": 0, "transforms": []})
            d["count"] += 1
            d["transforms"].append(tr.group(1) if tr else None)
        return out

    def _set_item_transform(self, oid: int, transform: str, instance: int = 0) -> None:
        xml = self._model_xml()
        n = -1

        def repl(m: re.Match) -> str:
            nonlocal n
            tag = m.group(0)
            if re.search(rf'objectid="{oid}"', tag):
                n += 1
                if n == instance:
                    if 'transform="' in tag:
                        return re.sub(r'transform="[^"]*"', f'transform="{transform}"', tag)
                    return tag.replace(f'objectid="{oid}"', f'objectid="{oid}" transform="{transform}"', 1)
            return tag

        new = self._ITEM_RE.sub(repl, xml)
        if n < instance:
            raise KeyError(f"object {oid} instance {instance} not found in build")
        self.write(MODEL_PATH, new.encode("utf-8"))

    def _object_vertices(self, oid: int) -> list[tuple[float, float, float]]:
        """All vertices of object `oid` in object space (component transforms applied)."""
        xml = self._model_xml()
        obj_re = re.compile(rf'<object\b[^>]*\bid="{oid}"[^>]*>(.*?)</object>', re.S)
        m = obj_re.search(xml)
        if not m:
            raise KeyError(f"object {oid} not in 3dmodel.model")
        body = m.group(1)
        verts: list[tuple[float, float, float]] = []
        if "<mesh" in body:
            verts.extend(_vertices_from(body))
        for c in re.finditer(r"<component\b[^>]*/?>", body):
            tag = c.group(0)
            path = re.search(r'(?:p:)?path="([^"]*)"', tag)
            cid = re.search(r'objectid="(\d+)"', tag)
            tr = re.search(r'transform="([^"]*)"', tag)
            A, T = parse_transform(tr.group(1) if tr else None)
            if path:
                sub = self._files.get(path.group(1).lstrip("/"))
                if sub is None:
                    continue
                sub_xml = sub.decode("utf-8")
                sm = re.search(rf'<object\b[^>]*\bid="{cid.group(1)}"[^>]*>(.*?)</object>', sub_xml, re.S) if cid else None
                src = sm.group(1) if sm else sub_xml
                pts = _vertices_from(src)
            else:
                pts = self._object_vertices(int(cid.group(1))) if cid else []
            for p in pts:
                q = matvec(A, list(p))
                verts.append((q[0] + T[0], q[1] + T[1], q[2] + T[2]))
        return verts

    def object_bounds(self, oid: int, instance: int = 0) -> tuple[list[float], list[float]]:
        items = self._build_items().get(oid)
        if not items:
            raise KeyError(f"object {oid} has no build item")
        A, T = parse_transform(items["transforms"][instance])
        verts = self._object_vertices(oid)
        if not verts:
            raise ValueError("object has no vertices")
        lo = [math.inf] * 3
        hi = [-math.inf] * 3
        for v in verts:
            w = matvec(A, list(v))
            for i in range(3):
                x = w[i] + T[i]
                lo[i] = min(lo[i], x)
                hi[i] = max(hi[i], x)
        return lo, hi

    def transform_object(self, obj: int | str, *, rotate_x: float = 0, rotate_y: float = 0, rotate_z: float = 0,
                         scale: float | list[float] | None = None, move_x: float = 0, move_y: float = 0,
                         center_x: float | None = None, center_y: float | None = None,
                         drop_to_bed: bool = True, instance: int = 0) -> dict:
        el = self._object_el(obj)
        oid = int(el.get("id"))
        items = self._build_items()[oid]
        A, T = parse_transform(items["transforms"][instance])
        lo, hi = self.object_bounds(oid, instance)
        c = [(lo[i] + hi[i]) / 2 for i in range(3)]
        M = [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
        if scale is not None:
            s = scale if isinstance(scale, list) else [scale] * 3
            M = matmul([[s[0], 0, 0], [0, s[1], 0], [0, 0, s[2]]], M)
        if rotate_x or rotate_y or rotate_z:
            M = matmul(rotation(rotate_x, rotate_y, rotate_z), M)
        # p_world' = M (A p + T - c) + c
        A2 = matmul(M, A)
        Tc = [T[i] - c[i] for i in range(3)]
        T2 = [v + c[i] for i, v in enumerate(matvec(M, Tc))]
        T2[0] += move_x
        T2[1] += move_y
        self._set_item_transform(oid, format_transform(A2, T2), instance)
        lo2, hi2 = self.object_bounds(oid, instance)
        dx = dy = dz = 0.0
        if center_x is not None:
            dx = center_x - (lo2[0] + hi2[0]) / 2
        if center_y is not None:
            dy = center_y - (lo2[1] + hi2[1]) / 2
        if drop_to_bed:
            dz = -lo2[2]
        if dx or dy or dz:
            T2 = [T2[0] + dx, T2[1] + dy, T2[2] + dz]
            self._set_item_transform(oid, format_transform(A2, T2), instance)
        lo3, hi3 = self.object_bounds(oid, instance)
        return {
            "object": oid,
            "size_mm": [round(hi3[i] - lo3[i], 2) for i in range(3)],
            "center_xy": [round((hi3[i] + lo3[i]) / 2, 2) for i in range(2)],
            "min_z": round(lo3[2], 4),
        }

    # ------------------------------------------------------------- slice results
    def slice_info(self) -> list[dict]:
        raw = self._files.get(SLICE_INFO)
        if not raw:
            return []
        root = ET.fromstring(raw)
        out = []
        for plate in root.findall("plate"):
            meta = self._meta(plate)
            secs = int(float(meta.get("prediction", 0) or 0))
            fil = []
            for f in plate.findall("filament"):
                fil.append({
                    "slot": int(f.get("id")),
                    "type": f.get("type"),
                    "color": f.get("color"),
                    "used_m": float(f.get("used_m", 0) or 0),
                    "used_g": float(f.get("used_g", 0) or 0),
                    "tray_info_idx": f.get("tray_info_idx"),
                })
            objs = [{"identify_id": o.get("identify_id"), "name": o.get("name"), "skipped": o.get("skipped") == "true"}
                    for o in plate.findall("object")]
            warnings = [{"msg": w.get("msg"), "level": w.get("level")} for w in plate.findall("warning")]
            out.append({
                "plate": int(meta.get("index", len(out) + 1)),
                "print_time": _hms(secs),
                "print_time_s": secs,
                "weight_g": float(meta.get("weight", 0) or 0),
                "nozzle_diameter": meta.get("nozzle_diameters"),
                "printer_model_id": meta.get("printer_model_id"),
                "support_used": meta.get("support_used"),
                "filaments": fil,
                "objects": objs,
                "warnings": warnings or None,
            })
        return out

    def thumbnail(self, plate: int = 1) -> bytes | None:
        for name in (f"Metadata/plate_{plate}.png", f"Metadata/top_{plate}.png", "Metadata/thumbnail.png",
                     "Auxiliaries/.thumbnails/thumbnail_middle.png"):
            if name in self._files:
                return self._files[name]
        return None

    # ------------------------------------------------------------- summary + save
    def summary(self) -> dict:
        cfg = self.project_settings
        settings = {}
        for k in KEY_SETTINGS:
            if k in cfg:
                v = cfg[k]
                settings[k] = v[0] if isinstance(v, list) and len(v) and k not in ("filament_settings_id",) and len(set(v)) == 1 else v
        return {
            "path": str(self.path),
            "sliced": self.is_sliced,
            "printer_preset": cfg.get("printer_settings_id"),
            "process_preset": cfg.get("print_settings_id"),
            "filaments": self.filaments(),
            "plates": self.plates(),
            "objects": self.objects(),
            "key_settings": settings,
            "slice_info": self.slice_info() or None,
        }

    def save(self, out_path: str | Path | None = None) -> Path:
        if self._settings_tree is not None and MODEL_SETTINGS in self._dirty:
            ET.indent(self._settings_tree, space="  ")
            self._files[MODEL_SETTINGS] = (b'<?xml version="1.0" encoding="UTF-8"?>\n'
                                           + ET.tostring(self._settings_tree.getroot(), encoding="utf-8"))
        if self._project_cfg is not None and PROJECT_SETTINGS in self._dirty:
            self._files[PROJECT_SETTINGS] = json.dumps(self._project_cfg, indent=4).encode("utf-8")
        target = Path(out_path) if out_path else self.path
        fd, tmp = tempfile.mkstemp(suffix=".3mf", dir=str(target.parent))
        import os
        os.close(fd)
        try:
            with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as z:
                for name, data in self._files.items():
                    info = self._infos.get(name)
                    if info is not None:
                        zi = zipfile.ZipInfo(name, date_time=info.date_time)
                        zi.compress_type = info.compress_type
                        zi.external_attr = info.external_attr
                    else:
                        zi = zipfile.ZipInfo(name)
                        zi.compress_type = zipfile.ZIP_DEFLATED
                    z.writestr(zi, data)
            shutil.move(tmp, target)
        finally:
            if Path(tmp).exists():
                Path(tmp).unlink()
        self._dirty.clear()
        self.path = target
        return target


_META_LINE_RE = re.compile(rb'^(\s*<metadata\b[^\n]*?\bvalue=")(.*)("\s*/>\s*)$', re.M)


def _repair_metadata_quotes(raw: bytes) -> bytes:
    """Bambu Studio writes some values with unescaped quotes, e.g.
    value=""Bambu Lab X2D 0.4 nozzle"" (string lists). Escape them so the XML parses."""
    return _META_LINE_RE.sub(lambda m: m.group(1) + m.group(2).replace(b'"', b"&quot;") + m.group(3), raw)


_VERTEX_RE = re.compile(r'<vertex\b[^>]*?x="([^"]+)"[^>]*?y="([^"]+)"[^>]*?z="([^"]+)"')


def _vertices_from(xml: str) -> list[tuple[float, float, float]]:
    return [(float(a), float(b), float(c)) for a, b, c in _VERTEX_RE.findall(xml)]


def _hms(secs: int) -> str:
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h {m:02d}m" if h else f"{m}m {s:02d}s"


NAMED_COLORS = {
    "white": "#FFFFFF", "black": "#000000", "red": "#C12E1F", "green": "#00AE42", "blue": "#0A2989",
    "yellow": "#F4EE2A", "orange": "#FF6A13", "purple": "#5E43B7", "pink": "#F55A74", "grey": "#8E9089",
    "gray": "#8E9089", "silver": "#A6A9AA", "gold": "#E4BD68", "brown": "#9D432C", "cyan": "#0086D6",
    "magenta": "#EC008C", "beige": "#F7E6DE", "transparent": "#FFFFFF00", "clear": "#FFFFFF00",
}


def normalize_color(c: str) -> str:
    c = c.strip()
    if c.lower() in NAMED_COLORS:
        return NAMED_COLORS[c.lower()]
    if not c.startswith("#"):
        c = "#" + c
    if not re.fullmatch(r"#[0-9a-fA-F]{6}([0-9a-fA-F]{2})?", c):
        raise ValueError(f"Bad color '{c}'. Use #RRGGBB or a basic color name.")
    return c.upper()
