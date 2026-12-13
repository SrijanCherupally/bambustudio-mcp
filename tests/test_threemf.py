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
