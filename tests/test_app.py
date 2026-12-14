import sys

import pytest
import json

from bambustudio_mcp import app


def _conf(tmp_path, single):
    (tmp_path / "BambuStudio.conf").write_text(
        json.dumps({"app": {"single_instance": single, "language": "en"}}) + "\n# MD5 checksum 00\n",
        encoding="utf-8")
    return str(tmp_path)


def test_single_instance_flag(tmp_path):
    assert app.single_instance_enabled(_conf(tmp_path, False)) is False
    assert app.single_instance_enabled(_conf(tmp_path, True)) is True
    assert app.single_instance_enabled(None) is None


@pytest.mark.skipif(sys.platform != "win32", reason="uses Win32 APIs")
def test_show_refuses_when_second_window_would_open(tmp_path, monkeypatch):
    data = _conf(tmp_path, False)
    exe = tmp_path / "bambu-studio.exe"
    exe.write_text("")
    f = tmp_path / "p.3mf"
    f.write_text("")
    b = app.BambuApp(str(exe), data)

    class _W:
        Name = "x - BambuStudio"

    monkeypatch.setattr(app, "_com", lambda: __import__("contextlib").nullcontext())
    monkeypatch.setattr(b, "window", lambda required=True: _W())
    monkeypatch.setattr(b, "_guard", lambda w: __import__("contextlib").nullcontext())
    monkeypatch.setattr(b, "_session", lambda *a, **k: __import__("contextlib").nullcontext(_W()))
    launched = []
    monkeypatch.setattr(app.subprocess, "Popen", lambda *a, **k: launched.append(a))
    res = b.show(f)
    assert res["shown"] is False and res["reason"] == "single_instance_off"
    assert not launched


def test_parse_progress_from_device_tab():
    job = app.parse_progress(["SH1 Connector Box", "3h55min37s", "104.17g", "100", "%", "-0min",
                              "Layer: 112/112", "Finished"])
    assert job["name"] == "SH1 Connector Box" and job["state"] == "Finished"
    assert job["total_time"] == "3h55min37s" and job["weight"] == "104.17g"
    assert job["progress_percent"] == 100 and job["layer"] == "112/112" and job["time_left"] == "0min"


@pytest.mark.skipif(sys.platform != "win32", reason="uses Win32 APIs")
def test_background_click_never_falls_back_to_foreground(monkeypatch):
    b = app.BambuApp(None, None)
    called = []

    class _C:
        Name = "Slice plate"
        ControlTypeName = "PaneControl"

    monkeypatch.setattr(b, "_post_click", lambda c: called.append("post"))
    monkeypatch.setattr(b, "_keep_in_background", lambda fg, settle=0.4: False)
    monkeypatch.setattr(b, "_front", lambda w: called.append("front"))
    monkeypatch.setattr(app, "_wait", lambda cond, timeout, step=0.2: False)
    import pytest
    with pytest.raises(app.AppError, match="allow_foreground"):
        b._click(_C(), verify=lambda: False)
    assert called == ["post"]
