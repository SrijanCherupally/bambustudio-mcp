from bambustudio_mcp.presets import PresetLibrary, coerce_like


def lib(preset_root):
    root, user = preset_root
    return PresetLibrary([root], [user])


def test_index_skips_machine_models(preset_root):
    names = [p["name"] for p in lib(preset_root).list("machine")]
    assert names == ["Test Printer 0.4 nozzle"]


def test_resolve_inheritance_and_nil(preset_root):
    cfg = lib(preset_root).resolve("process", "0.20mm Test")
    assert cfg["inner_wall_speed"] == ["100", "300"]
    assert cfg["wall_loops"] == "2"
    assert cfg["from"] == "system" and cfg["type"] == "process"
    assert "inherits" not in cfg and "instantiation" not in cfg


def test_resolve_include_and_user(preset_root):
    l = lib(preset_root)
    sys_cfg = l.resolve("filament", "Test PLA")
    assert sys_cfg["filament_flow_ratio"] == ["0.95"]
    assert sys_cfg["filament_id"] == "GFX01"
    user_cfg = l.resolve("filament", "My PLA")
    assert user_cfg["from"] == "User"
    assert user_cfg["inherits"] == "Test PLA"
    assert user_cfg["nozzle_temperature"] == ["230"]
    assert user_cfg["type"] == "filament"


def test_compat_filter(preset_root):
    l = lib(preset_root)
    assert [p["name"] for p in l.list("process", printer="Test Printer 0.4 nozzle")] == ["0.20mm Test"]
    assert l.list("filament", "Test", printer="Test Printer 0.4 nozzle") == []


def test_fuzzy_find(preset_root):
    assert lib(preset_root).find("process", "0.20mm").name == "0.20mm Test"


def test_coerce_like():
    assert coerce_like(["1", "2"], 5) == ["5", "5"]
    assert coerce_like("0", True) == "1"
    assert coerce_like(None, 0.16) == "0.16"


def test_nil_without_parent_value_stays_nil():
    # Nullable filament options ("nil" = use printer value) must not become "" (CLI rejects that).
    from bambustudio_mcp.presets import _merge_values

    assert _merge_values(None, ["nil", "nil"]) == ["nil", "nil"]
    assert _merge_values(["1"], ["nil", "2"]) == ["1", "2"]
