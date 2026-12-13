import json
import zipfile

import pytest

from bambustudio_mcp.threemf import Project, normalize_color, parse_transform, format_transform


def test_summary(project_file):
    s = Project(project_file).summary()
    assert [o["name"] for o in s["objects"]] == ["Body.stl", "Lid.stl"]
    body = s["objects"][0]
    assert body["size_mm"] == [20, 10, 5]
    assert body["position_mm"] == [100, 100, 0]
    assert s["plates"][0]["object_ids"] == [2, 4]
    assert s["filaments"][1]["color"] == "#000000"
    assert s["key_settings"]["layer_height"] == "0.2"


def test_assign_filament_and_object_settings(project_file):
    p = Project(project_file)
    p.set_object_filament("Lid", 2)
    p.set_object_settings(2, {"sparse_infill_density": "40%", "wall_loops": 4})
    p.save()
    s = Project(project_file).summary()
    lid = next(o for o in s["objects"] if o["name"] == "Lid.stl")
    body = next(o for o in s["objects"] if o["name"] == "Body.stl")
    assert lid["filament"] == 2
    assert body["setting_overrides"] == {"sparse_infill_density": "40%", "wall_loops": "4"}
    # remove an override
    p = Project(project_file)
    p.set_object_settings(2, {"wall_loops": None})
    p.save()
    body = next(o for o in Project(project_file).objects() if o["id"] == 2)
    assert body["setting_overrides"] == {"sparse_infill_density": "40%"}


def test_project_settings_and_colors(project_file):
    p = Project(project_file)
    p.set_project_settings({"layer_height": 0.12, "nozzle_temperature": 230})
    p.set_project_settings({"nozzle_temperature": 250}, filament_slot=2)
    p.set_filament_colors({1: "red", 3: "#00ff00"})
    p.save()
    with zipfile.ZipFile(project_file) as z:
        cfg = json.loads(z.read("Metadata/project_settings.config"))
    assert cfg["layer_height"] == "0.12"
    assert cfg["nozzle_temperature"] == ["230", "250"]
    assert cfg["filament_colour"] == ["#C12E1F", "#000000", "#00FF00"]
    assert "layer_height" in cfg["different_settings_to_system"][0]


def test_rotate_drops_to_bed(project_file):
    p = Project(project_file)
    r = p.transform_object("Body", rotate_x=90)
    p.save()
    assert r["size_mm"] == [20, 5, 10]
    assert r["min_z"] == 0
    assert r["center_xy"] == [100, 100]
    # namespaced attributes preserved byte-for-byte
    with zipfile.ZipFile(project_file) as z:
        model = z.read("3D/3dmodel.model").decode()
    assert 'p:path="/3D/Objects/object_1.model"' in model
    assert 'p:UUID="d"' in model


def test_scale_and_center(project_file):
    p = Project(project_file)
    r = p.transform_object(4, scale=2, center_x=128, center_y=50)
    assert r["size_mm"] == [40, 20, 10]
    assert r["center_xy"] == [128, 50]
    assert r["min_z"] == 0


def test_transform_roundtrip():
    s = "0 -1 0 1 0 0 0 0 1 5 6 7"
    A, T = parse_transform(s)
    assert format_transform(A, T) == s


def test_ambiguous_object(project_file):
    with pytest.raises(KeyError):
        Project(project_file).set_object_filament(".stl", 2)


def test_colors():
    assert normalize_color("ff0000") == "#FF0000"
    with pytest.raises(ValueError):
        normalize_color("notacolor")


def test_slice_info(tmp_path, project_file):
    info = """<?xml version="1.0" encoding="UTF-8"?>
<config><plate>
<metadata key="index" value="1"/><metadata key="prediction" value="3725"/><metadata key="weight" value="12.5"/>
<object identify_id="101" name="Body.stl" skipped="false"/>
<filament id="1" tray_info_idx="GFA00" type="PLA" color="#FFFFFF" used_m="4.1" used_g="12.5"/>
</plate></config>"""
    with zipfile.ZipFile(project_file, "a") as z:
        z.writestr("Metadata/slice_info.config", info)
        z.writestr("Metadata/plate_1.gcode", "G28")
        z.writestr("Metadata/plate_1.png", b"\x89PNG")
    p = Project(project_file)
    assert p.is_sliced
    si = p.slice_info()[0]
    assert si["print_time"] == "1h 02m" and si["weight_g"] == 12.5
    assert si["filaments"][0]["used_g"] == 12.5
    assert p.thumbnail(1) == b"\x89PNG"


def test_repair_unescaped_quotes_in_model_settings():
    from bambustudio_mcp.threemf import _repair_metadata_quotes

    raw = b'<config>\n  <object id="2">\n    <metadata key="compatible_printers" value=""Bambu Lab X2D 0.4 nozzle""/>\n  </object>\n</config>\n'
    import xml.etree.ElementTree as ET

    root = ET.fromstring(_repair_metadata_quotes(raw))
    assert root.find("object/metadata").get("value") == '"Bambu Lab X2D 0.4 nozzle"'


def test_prune_object_settings_and_repair_for_cli(project_file):
    p = Project(project_file)
    p.set_object_settings(2, {"layer_height": 0.2, "wall_loops": 4})
    removed = p.prune_object_settings(keep={"2": {"wall_loops"}})
    assert removed == 1
    assert next(o for o in p.objects() if o["id"] == 2)["setting_overrides"] == {"wall_loops": "4"}

    cfg = p.project_settings
    cfg["filament_settings_id"] = ["A", "B"]
    cfg["filament_colour"] = ["#FFFFFF"]
    cfg["filament_map"] = ["1"]
    cfg["nozzle_diameter"] = ["0.4", "0.4"]
    cfg["nozzle_volume_type"] = ["Standard", "Standard"]
    cfg["extruder_nozzle_stats"] = []
    cfg["flush_volumes_matrix"] = ["0", "280", "280", "0"] * 4
    cfg["flush_volumes_vector"] = ["140"] * 8
    changed = p.repair_for_cli()
    assert {"extruder_nozzle_stats", "filament_colour", "filament_map", "flush_volumes_matrix"} <= set(changed)
    assert cfg["extruder_nozzle_stats"] == ["Standard#1", "Standard#1"]
    assert cfg["filament_colour"] == ["#FFFFFF", "#FFFFFF"]
    assert len(cfg["flush_volumes_matrix"]) == 8 and len(cfg["flush_volumes_vector"]) == 4
    assert p.repair_for_cli() == []
