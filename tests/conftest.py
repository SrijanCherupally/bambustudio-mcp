import json
import zipfile
from pathlib import Path

import pytest

CUBE_VERTS = [(x, y, z) for x in (0, 20) for y in (0, 10) for z in (0, 5)]


def _mesh(verts):
    v = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in verts)
    return f"<mesh><vertices>{v}</vertices><triangles><triangle v1=\"0\" v2=\"1\" v3=\"2\"/></triangles></mesh>"


def make_bambu_3mf(path: Path) -> Path:
    """A minimal Bambu-Studio-shaped project: 2 objects, components in a sub-model file."""
    objects = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
        '<resources>'
        f'<object id="1" type="model">{_mesh(CUBE_VERTS)}</object>'
        f'<object id="3" type="model">{_mesh(CUBE_VERTS)}</object>'
        '</resources></model>'
    )
    model = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
        'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06">'
        '<resources>'
        '<object id="2" p:UUID="a" type="model"><components>'
        '<component p:path="/3D/Objects/object_1.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 -10 -5 -2.5"/>'
        '</components></object>'
        '<object id="4" p:UUID="b" type="model"><components>'
        '<component p:path="/3D/Objects/object_1.model" objectid="3" transform="1 0 0 0 1 0 0 0 1 -10 -5 -2.5"/>'
        '</components></object>'
        '</resources><build p:UUID="c">'
        '<item objectid="2" p:UUID="d" transform="1 0 0 0 1 0 0 0 1 100 100 2.5" printable="1"/>'
        '<item objectid="4" p:UUID="e" transform="1 0 0 0 1 0 0 0 1 150 100 2.5" printable="1"/>'
        '</build></model>'
    )
    settings = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <object id="2">
    <metadata key="name" value="Body.stl"/>
    <metadata key="extruder" value="1"/>
    <part id="1" subtype="normal_part">
      <metadata key="name" value="Body.stl"/>
      <metadata key="matrix" value="1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"/>
    </part>
  </object>
  <object id="4">
    <metadata key="name" value="Lid.stl"/>
    <metadata key="extruder" value="1"/>
    <part id="1" subtype="normal_part">
      <metadata key="name" value="Lid.stl"/>
    </part>
  </object>
  <plate>
    <metadata key="plater_id" value="1"/>
    <metadata key="plater_name" value=""/>
    <model_instance>
      <metadata key="object_id" value="2"/>
      <metadata key="instance_id" value="0"/>
      <metadata key="identify_id" value="101"/>
    </model_instance>
    <model_instance>
      <metadata key="object_id" value="4"/>
      <metadata key="instance_id" value="0"/>
      <metadata key="identify_id" value="102"/>
    </model_instance>
  </plate>
</config>
"""
    project = {
        "printer_settings_id": "Bambu Lab X1 Carbon 0.4 nozzle",
        "print_settings_id": "0.20mm Standard @BBL X1C",
        "filament_settings_id": ["Bambu PLA Basic @BBL X1C", "Bambu PLA Basic @BBL X1C"],
        "filament_colour": ["#FFFFFF", "#000000"],
        "filament_type": ["PLA", "PLA"],
        "layer_height": "0.2",
        "wall_loops": "2",
        "sparse_infill_density": "15%",
        "nozzle_temperature": ["220", "220"],
        "different_settings_to_system": ["", "", "", ""],
    }
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("3D/3dmodel.model", model)
        z.writestr("3D/Objects/object_1.model", objects)
        z.writestr("Metadata/model_settings.config", settings)
        z.writestr("Metadata/project_settings.config", json.dumps(project))
    return path


@pytest.fixture
def project_file(tmp_path):
    return make_bambu_3mf(tmp_path / "proj.3mf")


@pytest.fixture
def preset_root(tmp_path):
    root = tmp_path / "BBL"
    for kind in ("machine", "process", "filament"):
        (root / kind).mkdir(parents=True)
    w = lambda kind, name, data: (root / kind / f"{name}.json").write_text(json.dumps({"name": name, **data}))
    w("machine", "fdm_machine_common", {"type": "machine", "instantiation": "false", "nozzle_diameter": ["0.4"], "gcode_flavor": "marlin", "printable_height": "250"})
    w("machine", "Test Printer 0.4 nozzle", {"type": "machine", "inherits": "fdm_machine_common", "from": "system", "instantiation": "true",
                                             "printable_height": "256", "default_print_profile": "0.20mm Test", "default_filament_profile": ["Test PLA"]})
    w("machine", "Test Printer", {"type": "machine_model"})
    w("process", "fdm_process_common", {"type": "process", "instantiation": "false", "layer_height": "0.2", "wall_loops": "2", "inner_wall_speed": ["100", "200"]})
    w("process", "0.20mm Test", {"type": "process", "inherits": "fdm_process_common", "from": "system", "instantiation": "true",
                                 "inner_wall_speed": ["nil", "300"], "compatible_printers": ["Test Printer 0.4 nozzle"]})
    w("filament", "fdm_filament_template", {"type": "filament", "instantiation": "false", "filament_flow_ratio": ["0.95"], "slow_down_layer_time": ["4"]})
    w("filament", "Test PLA @base", {"type": "filament", "instantiation": "false", "filament_id": "GFX01", "filament_type": ["PLA"], "nozzle_temperature": ["210"]})
    w("filament", "Test PLA", {"type": "filament", "inherits": "Test PLA @base", "from": "system", "instantiation": "true",
                               "include": ["fdm_filament_template"], "nozzle_temperature": ["220"], "compatible_printers": ["Other Printer"]})
    user = tmp_path / "user" / "123"
    (user / "filament").mkdir(parents=True)
    (user / "filament" / "My PLA.json").write_text(json.dumps({"name": "My PLA", "from": "User", "inherits": "Test PLA", "nozzle_temperature": ["230"]}))
    return root, user
