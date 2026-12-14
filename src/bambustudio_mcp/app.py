"""Bridge to the running Bambu Studio app (Windows): drive its window with UI Automation.

Bambu Studio has no API, but it is the one program the printer still accepts jobs from (through the
Bambu cloud) without Developer Mode. This module finds Bambu Studio's main window, locates controls by
their UI Automation name, and clicks them by the centre of their rectangle (most Bambu Studio controls
are custom-drawn panes without an Invoke pattern). The mouse is put back where it was after each click.

Requirements / limits:
- Windows only, Bambu Studio running (it is started if needed for show()).
- Preferences -> "Allow only one instance" must be on, otherwise opening a file starts a second window.
- Clicks bring Bambu Studio to the front and take over the mouse for a moment.
- The 3D view, Preview results, object list, AMS display and filament colours are drawn by the app
  itself and cannot be read; slice results come from the CLI-sliced file instead.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import sys
import time
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from typing import Any, Callable

IS_WINDOWS = sys.platform == "win32"
try:  # optional dependency, Windows only
    import uiautomation as auto  # type: ignore
except Exception:  # pragma: no cover - non-Windows or missing package
    auto = None  # type: ignore

MAIN_TITLE_RE = r"^(.+ - )?BambuStudio$"
TABS = ("Prepare", "Preview", "Device", "Project", "Calibration", "Filament Manager")
WM_CLOSE = 0x0010


class AppError(RuntimeError):
    pass


def available() -> bool:
    return IS_WINDOWS and auto is not None


@contextmanager
def _com():
    """UI Automation needs COM initialised on the calling thread (tools run in worker threads)."""
    if auto is None:
        raise AppError("The app bridge needs Windows and the 'uiautomation' package (pip install uiautomation).")
    with auto.UIAutomationInitializerInThread(debug=False):
        yield


def read_app_config(data_dir: str | None) -> dict:
    """The 'app' section of BambuStudio.conf (read-only)."""
    if not data_dir:
        return {}
    p = Path(data_dir) / "BambuStudio.conf"
    if not p.exists():
        return {}
    text = re.sub(r"^#.*$", "", p.read_text(encoding="utf-8", errors="replace"), flags=re.M)
    try:
        return json.loads(text).get("app", {})
    except Exception:
        return {}


def single_instance_enabled(data_dir: str | None) -> bool | None:
    v = read_app_config(data_dir).get("single_instance")
    if v is None:
        return None
    return str(v).lower() in ("1", "true")


def _find_toplevel(class_name: str, title_re: str) -> int | None:
    """First visible top-level window with this class and a matching title (plain Win32: fast and
    unaffected by windows appearing/disappearing while UI Automation walks the desktop)."""
    user32 = ctypes.windll.user32
    found: list[int] = []
    buf = ctypes.create_unicode_buffer(512)
    cls = ctypes.create_unicode_buffer(256)

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def cb(hwnd, _):
        if user32.IsWindowVisible(hwnd):
            user32.GetClassNameW(hwnd, cls, 256)
            if cls.value == class_name:
                user32.GetWindowTextW(hwnd, buf, 512)
                if re.match(title_re, buf.value):
                    found.append(hwnd)
                    return False
        return True

    user32.EnumWindows(cb, 0)
    return found[0] if found else None


def _pid_of(hwnd: int) -> int:
    pid = ctypes.c_ulong()
    ctypes.windll.user32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(pid))
    return pid.value


def _wait(cond: Callable[[], bool], timeout: float, step: float = 0.2) -> bool:
    end = time.time() + timeout
    while True:
        try:
            if cond():
                return True
        except Exception:
            pass
        if time.time() >= end:
            return False
        time.sleep(step)


def _find_child(parent: int, class_name: str) -> int | None:
    """First visible descendant window of this class."""
    user32 = ctypes.windll.user32
    found: list[int] = []
    cls = ctypes.create_unicode_buffer(256)

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def cb(hwnd, _):
        user32.GetClassNameW(hwnd, cls, 256)
        if cls.value == class_name and user32.IsWindowVisible(hwnd):
            found.append(hwnd)
            return False
        return True

    user32.EnumChildWindows(parent, cb, 0)
    return found[0] if found else None


def _children(parent: int, class_name: str) -> list[int]:
    """All descendant windows of this class (shown or not), in creation order."""
    user32 = ctypes.windll.user32
    found: list[int] = []
    cls = ctypes.create_unicode_buffer(256)

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def cb(hwnd, _):
        user32.GetClassNameW(hwnd, cls, 256)
        if cls.value == class_name:
            found.append(hwnd)
        return True

    user32.EnumChildWindows(parent, cb, 0)
    return found


def escape_strings_cstyle(strs: list[str]) -> str:
    """Bambu Studio's (libslic3r) escape_strings_cstyle: ';'-joined, strings with special characters quoted."""
    out = []
    for s in strs:
        quote = (len(strs) == 1 and s == "") or any(c in s for c in " ;\t\\\"\r\n")
        if quote:
            s = s.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "\\r").replace("\n", "\\n")
            s = f'"{s}"'
        out.append(s)
    return ";".join(out)


class _COPYDATASTRUCT(ctypes.Structure):
    _fields_ = [("dwData", ctypes.c_size_t), ("cbData", wintypes.DWORD), ("lpData", ctypes.c_void_p)]


def send_copydata(hwnd: int, message: str, timeout_ms: int = 5000) -> bool:
    """Send Bambu Studio's running instance the message its second instance would send when you open a
    file (WM_COPYDATA, dwData=1, UTF-16 command line). No new process is started, so nothing gets the right
    to take the foreground."""
    u = ctypes.windll.user32
    buf = ctypes.create_unicode_buffer(message)
    cds = _COPYDATASTRUCT(1, ctypes.sizeof(buf), ctypes.cast(buf, ctypes.c_void_p))
    res = ctypes.c_size_t()
    u.SendMessageTimeoutW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p,
                                      ctypes.c_uint, ctypes.c_uint, ctypes.POINTER(ctypes.c_size_t)]
    ok = u.SendMessageTimeoutW(ctypes.c_void_p(hwnd), 0x004A, None, ctypes.byref(cds), 0x0002, timeout_ms,
                               ctypes.byref(res))
    return bool(ok)


def instance_window() -> int | None:
    """Bambu Studio's main window, recognised by the property its single-instance code sets."""
    u = ctypes.windll.user32
    u.GetPropW.restype = ctypes.c_void_p
    h = _find_toplevel("wxWindowNR", MAIN_TITLE_RE)
    return h if h and u.GetPropW(ctypes.c_void_p(h), "Instance_Hash_Minor") else None


def _wtext(hwnd: int) -> str:
    """Window text of another process's window (WM_GETTEXT; works for hidden windows too)."""
    buf = ctypes.create_unicode_buffer(1024)
    ctypes.windll.user32.GetWindowTextW(ctypes.c_void_p(hwnd), buf, 1024)
    return buf.value


def _wclass(hwnd: int) -> str:
    cls = ctypes.create_unicode_buffer(64)
    ctypes.windll.user32.GetClassNameW(ctypes.c_void_p(hwnd), cls, 64)
    return cls.value


def _shown_within(hwnd: int, top: int) -> bool:
    """True if hwnd and its parents up to (not including) `top` all have the WS_VISIBLE style, i.e. it would
    be on screen if `top` were shown. Lets us read a hidden tab page as the user would see it."""
    u = ctypes.windll.user32
    u.GetParent.restype = ctypes.c_void_p
    h = hwnd
    while h and h != top:
        if not (u.GetWindowLongW(ctypes.c_void_p(h), -16) & 0x10000000):  # GWL_STYLE & WS_VISIBLE
            return False
        h = u.GetParent(ctypes.c_void_p(h))
    return bool(h)


def _ancestor(hwnd: int, levels: int) -> int:
    u = ctypes.windll.user32
    u.GetParent.restype = ctypes.c_void_p
    for _ in range(levels):
        hwnd = u.GetParent(ctypes.c_void_p(hwnd)) or 0
    return hwnd


def _rect(hwnd: int) -> tuple[int, int, int, int]:
    rc = wintypes.RECT()
    ctypes.windll.user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rc))
    return rc.left, rc.top, rc.right - rc.left, rc.bottom - rc.top


def _visibility_depth(hwnd: int, top: int) -> int:
    """How many of hwnd's ancestors (below `top`) have WS_VISIBLE: the selected printer's page scores highest."""
    u = ctypes.windll.user32
    u.GetParent.restype = ctypes.c_void_p
    n, h = 0, hwnd
    while h and h != top:
        if u.GetWindowLongW(ctypes.c_void_p(h), -16) & 0x10000000:
            n += 1
        h = u.GetParent(ctypes.c_void_p(h))
    return n


TEMP_LABELS = {1: ["nozzle"], 2: ["nozzle", "bed"], 3: ["nozzle", "bed", "chamber"],
               4: ["nozzle_left", "nozzle_right", "bed", "chamber"]}


def read_device_page(main: int) -> dict | None:
    """Read Bambu Studio's Device tab from its native child windows, whichever tab is showing.
    Returns None if the Device page isn't there."""
    labels = [h for h in _children(main, "Static") if _wtext(h) == "Printing Progress"]
    if not labels:
        return None
    label = max(labels, key=lambda h: _visibility_depth(h, main))
    card, page = _ancestor(label, 2), _ancestor(label, 3)
    if not card or not page:
        return None
    texts = [_wtext(h).strip() for h in _children(card, "Static") if _shown_within(h, card)]
    texts = [t for t in texts if t and t != "Printing Progress"]
    job = parse_progress(texts)
    temps = []
    for h in _children(page, "wxWindowNR"):
        name = _wtext(h).strip()
        if not re.fullmatch(r"-?\d+", name) or not _shown_within(h, page):
            continue
        edits = [e for e in _children(h, "Edit")]
        if not edits:
            continue
        try:  # the edit's real value (its window text is only a placeholder)
            target = _num(auto.ControlFromHandle(edits[0]).GetValuePattern().Value)
        except Exception:
            target = _num(_wtext(edits[0]).strip())
        if not isinstance(target, (int, float)):
            target = None
        x, y, _, _ = _rect(h)
        temps.append((y, x, int(name), target))
    temps.sort()
    labels_ = TEMP_LABELS.get(len(temps), [f"heater_{i + 1}" for i in range(len(temps))])
    temperatures = {labels_[i]: {"current": cur, "target": tgt if tgt is not None else 0}
                    for i, (_, _, cur, tgt) in enumerate(temps)}
    return {"job": job, "temperatures": temperatures,
            "note": "Read from Bambu Studio's Device tab. Heater labels are by position (best effort); "
                    "AMS and fan readouts are not readable from the app."}


_CLOAK_PROP = "bambustudio_mcp_exstyle"
WS_EX_LAYERED, WS_EX_NOACTIVATE = 0x00080000, 0x08000000


def _exstyle(hwnd: int) -> int:
    u = ctypes.windll.user32
    u.GetWindowLongW.restype = ctypes.c_long
    return u.GetWindowLongW(ctypes.c_void_p(hwnd), -20) & 0xFFFFFFFF


def _set_exstyle(hwnd: int, ex: int) -> None:
    u = ctypes.windll.user32
    u.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_long]
    u.SetWindowLongW(ctypes.c_void_p(hwnd), -20, ctypes.c_long(ex if ex < 0x80000000 else ex - 0x100000000))


def make_transparent(hwnd: int) -> None:
    """Make a window fully transparent (layered, alpha 0): even if Windows brings it forward, nothing is
    drawn. The original ex-style is remembered in a window property so it can always be restored."""
    u = ctypes.windll.user32
    u.GetPropW.restype = ctypes.c_void_p
    if u.GetPropW(ctypes.c_void_p(hwnd), _CLOAK_PROP):
        return
    ex = _exstyle(hwnd)
    u.SetPropW(ctypes.c_void_p(hwnd), _CLOAK_PROP, ctypes.c_void_p(ex + 1))  # +1: never store 0
    _set_exstyle(hwnd, ex | WS_EX_LAYERED)
    u.SetLayeredWindowAttributes(ctypes.c_void_p(hwnd), 0, 0, 2)  # LWA_ALPHA, alpha 0


def restore_opacity(hwnd: int) -> None:
    u = ctypes.windll.user32
    u.GetPropW.restype = ctypes.c_void_p
    u.RemovePropW.restype = ctypes.c_void_p
    stored = u.GetPropW(ctypes.c_void_p(hwnd), _CLOAK_PROP)
    if not stored:
        return
    ex = int(stored) - 1
    if ex & WS_EX_LAYERED:
        u.SetLayeredWindowAttributes(ctypes.c_void_p(hwnd), 0, 255, 2)
    _set_exstyle(hwnd, ex)
    u.RemovePropW(ctypes.c_void_p(hwnd), _CLOAK_PROP)
    u.RedrawWindow(ctypes.c_void_p(hwnd), None, None, 0x0001 | 0x0004 | 0x0080 | 0x0100)  # INVALIDATE|ERASE|ALLCHILDREN|FRAME


@contextmanager
def transparent(hwnd: int):
    make_transparent(hwnd)
    try:
        yield
    finally:
        time.sleep(0.25)  # let any late raise/activation happen while still invisible
        restore_opacity(hwnd)


class FocusGuard:
    """While active, keep Bambu Studio out of the user's way:
    * any dialog Bambu Studio opens (print dialog, "Drop project file", questions) is moved off-screen the
      moment it appears, so it never pops up; it is still read and clicked there in the background;
    * if Bambu Studio takes the foreground, the previous window gets it back immediately and Bambu Studio
      goes behind everything.
    Works with a WinEvent hook (out of context, own thread), so it reacts within milliseconds.
    Dialogs still open when the guard ends (e.g. an error the user should see) are moved back on-screen,
    without activating them."""

    OFF = -32000

    def __init__(self, pid: int, main_hwnd: int):
        self.pid, self.main = pid, main_hwnd
        self.user_fg = 0
        self.moved: dict[int, tuple[int, int]] = {}
        self.events = {"focus_returned": 0, "dialogs_hidden": 0}
        self._thread_id = 0
        self._ready = None

    def _is_dialog(self, hwnd: int) -> bool:
        u = ctypes.windll.user32
        cls = ctypes.create_unicode_buffer(64)
        u.GetClassNameW(ctypes.c_void_p(hwnd), cls, 64)
        return cls.value == "#32770" and hwnd != self.main

    def _hide(self, hwnd: int) -> None:
        u = ctypes.windll.user32
        if hwnd in self.moved or not self._is_dialog(hwnd):
            return
        rc = wintypes.RECT()
        u.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rc))
        if rc.left <= self.OFF + 100:
            return
        self.moved[hwnd] = (rc.left, rc.top)
        make_transparent(hwnd)
        u.SetWindowPos(ctypes.c_void_p(hwnd), None, self.OFF, self.OFF, 0, 0, 0x0001 | 0x0004 | 0x0010)
        self.events["dialogs_hidden"] += 1

    def _on_event(self, hook, event, hwnd, id_object, id_child, thread, time_ms):
        if not hwnd or id_object != 0:  # OBJID_WINDOW only
            return
        try:
            if _pid_of(hwnd) != self.pid:
                if event == 3:  # the user moved to another window: that's the one to give focus back to
                    self.user_fg = hwnd
                return
            u = ctypes.windll.user32
            if event in (0x8000, 0x8002, 3):  # EVENT_OBJECT_CREATE / SHOW / EVENT_SYSTEM_FOREGROUND
                self._hide(hwnd)
            if event == 3 and self.user_fg and u.IsWindow(ctypes.c_void_p(self.user_fg)):
                u.SetWindowPos(ctypes.c_void_p(self.main), ctypes.c_void_p(1), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
                _force_foreground(self.user_fg)
                self.events["focus_returned"] += 1
        except Exception:
            pass

    def _run(self):
        import threading
        u = ctypes.windll.user32
        self._thread_id = ctypes.windll.kernel32.GetCurrentThreadId()
        proc = _WINEVENTPROC(self._on_event)
        hooks = [u.SetWinEventHook(3, 3, None, proc, 0, 0, 0),  # foreground changes, all processes
                 u.SetWinEventHook(0x8000, 0x8000, None, proc, self.pid, 0, 0),  # windows created by Bambu
                 u.SetWinEventHook(0x8002, 0x8002, None, proc, self.pid, 0, 0)]  # windows shown by Bambu
        self._ready.set()
        msg = wintypes.MSG()
        while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            u.TranslateMessage(ctypes.byref(msg))
            u.DispatchMessageW(ctypes.byref(msg))
        for h in hooks:
            u.UnhookWinEvent(h)
        del proc

    def __enter__(self):
        import threading
        fg = ctypes.windll.user32.GetForegroundWindow()
        self.user_fg = fg if fg and _pid_of(fg) != self.pid else 0
        for h in _dialog_hwnds(self.main):  # dialogs already open
            self._hide(h)
        self._ready = threading.Event()
        threading.Thread(target=self._run, daemon=True, name="bambu-focus-guard").start()
        self._ready.wait(2)
        return self

    def __exit__(self, *exc):
        u = ctypes.windll.user32
        time.sleep(0.3)  # catch a late focus grab
        if self._thread_id:
            u.PostThreadMessageW(self._thread_id, 0x0012, 0, 0)  # WM_QUIT
        for hwnd, (x, y) in self.moved.items():
            if u.IsWindow(ctypes.c_void_p(hwnd)) and u.IsWindowVisible(ctypes.c_void_p(hwnd)):
                restore_opacity(hwnd)
                u.SetWindowPos(ctypes.c_void_p(hwnd), None, x, y, 0, 0, 0x0001 | 0x0004 | 0x0010)
        return False


_WINEVENTPROC = ctypes.WINFUNCTYPE(None, ctypes.c_void_p, wintypes.DWORD, wintypes.HWND, wintypes.LONG,
                                   wintypes.LONG, wintypes.DWORD, wintypes.DWORD) if IS_WINDOWS else None


def _force_foreground(hwnd: int) -> None:
    """Give the foreground back to the user's window. Windows only allows that from the process that got
    the last input, so attach to the current foreground thread's input queue for the call."""
    u, k = ctypes.windll.user32, ctypes.windll.kernel32
    if u.GetForegroundWindow() == hwnd:
        return
    fg_thread = u.GetWindowThreadProcessId(ctypes.c_void_p(u.GetForegroundWindow()), None)
    me = k.GetCurrentThreadId()
    attached = bool(fg_thread) and fg_thread != me and u.AttachThreadInput(me, fg_thread, True)
    try:
        u.SetWindowPos(ctypes.c_void_p(hwnd), ctypes.c_void_p(0), 0, 0, 0, 0, 0x0001 | 0x0002)  # HWND_TOP
        u.SetForegroundWindow(ctypes.c_void_p(hwnd))
    finally:
        if attached:
            u.AttachThreadInput(me, fg_thread, False)


def _dialog_hwnds(owner: int) -> list[int]:
    """Visible top-level dialogs (#32770) owned by the main window."""
    user32 = ctypes.windll.user32
    out: list[int] = []
    cls = ctypes.create_unicode_buffer(256)
    user32.GetWindow.restype = ctypes.c_void_p

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def cb(hwnd, _):
        if user32.IsWindowVisible(hwnd) and user32.GetWindow(ctypes.c_void_p(hwnd), 4) == owner:  # GW_OWNER
            user32.GetClassNameW(hwnd, cls, 256)
            if cls.value not in ("tooltips_class32", "SysShadow", "wxTLWHiddenParent"):
                out.append(hwnd)
        return True

    user32.EnumWindows(cb, 0)
    return out


def _cpu_seconds(pid: int) -> float:
    """Total CPU time of a process (for 'is it still busy' checks)."""
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    h = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return 0.0
    try:
        ft = [ctypes.c_ulonglong() for _ in range(4)]
        ctypes.windll.kernel32.GetProcessTimes(h, *[ctypes.byref(f) for f in ft])
        return (ft[2].value + ft[3].value) / 1e7
    finally:
        ctypes.windll.kernel32.CloseHandle(h)


class BambuApp:
    def __init__(self, exe: str | None, data_dir: str | None, title_re: str = MAIN_TITLE_RE):
        self.exe = exe
        self.data_dir = data_dir
        self.title_re = title_re
        self._hwnd: int | None = None
        self._canvas_tab: dict[int, str] = {}  # 3D canvas window -> "Prepare" / "Preview"

    # ------------------------------------------------------------------ window + low-level helpers
    def window(self, required: bool = True):
        if self._hwnd and ctypes.windll.user32.IsWindow(self._hwnd):
            w = auto.ControlFromHandle(self._hwnd)
            if w and re.match(self.title_re, w.Name or ""):
                return w
        self._hwnd = None
        hwnd = _find_toplevel("wxWindowNR", self.title_re)
        if hwnd:
            self._hwnd = hwnd
            restore_opacity(hwnd)  # in case an earlier run was killed while the window was transparent
            return auto.ControlFromHandle(hwnd)
        if required:
            raise AppError("Bambu Studio is not running (no 'BambuStudio' window found).")
        return None

    def running(self) -> bool:
        with _com():
            return self.window(required=False) is not None

    # Clicks are delivered in the background: mouse messages posted straight to the control's own window,
    # so Bambu Studio is not brought to the front and the real mouse pointer never moves. Only with
    # allow_foreground=True (per call) do we fall back to bringing the app forward and clicking for real.
    allow_foreground = False

    def _ctrl_hwnd(self, ctrl) -> tuple[int, Any]:
        c = ctrl
        for _ in range(12):
            if c is None:
                break
            h = c.NativeWindowHandle
            if h:
                return h, c
            c = c.GetParentControl()
        raise AppError(f"'{ctrl.Name}' has no window handle to send a background click to.")

    def _post_click(self, ctrl) -> None:
        user32 = ctypes.windll.user32
        hwnd, owner = self._ctrl_hwnd(ctrl)
        if owner is ctrl:  # the control is its own window: click the middle of its client area
            rc = wintypes.RECT()
            user32.GetClientRect(hwnd, ctypes.byref(rc))
            x, y = rc.right // 2, rc.bottom // 2
        else:  # windowless child: translate its screen position into the parent window's coordinates
            r = ctrl.BoundingRectangle
            pt = wintypes.POINT((r.left + r.right) // 2, (r.top + r.bottom) // 2)
            user32.ScreenToClient(hwnd, ctypes.byref(pt))
            x, y = pt.x, pt.y
        lp = (y << 16) | (x & 0xFFFF)
        for msg, wp in ((0x0200, 0), (0x0201, 0x0001), (0x0202, 0)):  # MOUSEMOVE, LBUTTONDOWN, LBUTTONUP
            user32.PostMessageW(hwnd, msg, wp, lp)
            time.sleep(0.04)

    def _keep_in_background(self, prev_fg: int, settle: float = 0.4) -> bool:
        """If Bambu Studio (or one of its dialogs) grabbed the focus, give it back to the window the user
        was in and send Bambu Studio behind it. Returns True if focus had to be restored."""
        user32 = ctypes.windll.user32
        if not prev_fg or self.allow_foreground:
            return False
        bambu_pid = self._pid()
        time.sleep(settle)
        fg = user32.GetForegroundWindow()
        if not fg or fg == prev_fg or _pid_of(fg) != bambu_pid or _pid_of(prev_fg) == bambu_pid:
            return False
        SWP = 0x0001 | 0x0002 | 0x0010  # NOSIZE | NOMOVE | NOACTIVATE
        user32.SetWindowPos(ctypes.c_void_p(self._hwnd), ctypes.c_void_p(1), 0, 0, 0, 0, SWP)  # HWND_BOTTOM
        user32.SetForegroundWindow(ctypes.c_void_p(prev_fg))
        return True

    def _pid(self) -> int:
        return _pid_of(self._hwnd) if self._hwnd else 0

    def _front(self, w) -> None:
        user32 = ctypes.windll.user32
        hwnd = w.NativeWindowHandle
        desk = user32.OpenInputDesktop(0, False, 0x0100)  # fails while the lock screen is up
        if desk:
            user32.CloseDesktop(desk)
        if not desk and not user32.GetForegroundWindow():
            raise AppError("Windows is locked (or the screen is off), so Bambu Studio can't be clicked. "
                           "Unlock the PC and try again.")
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        for _ in range(3):
            if user32.GetForegroundWindow() == hwnd:
                break
            # Windows only lets the process that got the last input change the foreground window;
            # a synthetic Alt tap counts as input.
            user32.keybd_event(0x12, 0, 0, 0)
            user32.keybd_event(0x12, 0, 2, 0)
            user32.SetForegroundWindow(hwnd)
            time.sleep(0.25)
        if user32.GetForegroundWindow() != hwnd:
            raise AppError("Could not bring Bambu Studio to the front (another window holds the focus).")
        time.sleep(0.15)

    def _find(self, parent, name: str | None = None, regex: str | None = None, ctype: str = "Control",
              depth: int = 12, timeout: float = 0):
        kw: dict[str, Any] = {"searchDepth": depth}
        if name is not None:
            kw["Name"] = name
        if regex is not None:
            kw["RegexName"] = regex
        c = getattr(parent, ctype)(**kw)
        return c if c.Exists(timeout, 0.2) else None

    def _click(self, ctrl, verify: Callable[[], bool] | None = None, what: str = "") -> None:
        """Click a control in the background. `verify` (optional) checks that the click took effect;
        if it did not, fall back to a real foreground click only when allow_foreground is set."""
        user32 = ctypes.windll.user32
        prev_fg = user32.GetForegroundWindow()
        done = False
        try:
            if ctrl.ControlTypeName == "ButtonControl" and ctrl.GetPattern(auto.PatternId.InvokePattern):
                ctrl.GetInvokePattern().Invoke()
                done = True
        except Exception:
            done = False
        if not done:
            self._post_click(ctrl)
        self._keep_in_background(prev_fg)
        if verify is None or _wait(verify, 4.0):
            return
        if not self.allow_foreground:
            raise AppError(f"Background click on '{what or ctrl.Name}' had no effect. Retry with "
                           "allow_foreground=true to let the tool bring Bambu Studio to the front and click.")
        w = self.window()
        self._front(w)
        r = ctrl.BoundingRectangle
        pos = auto.GetCursorPos()
        try:
            auto.Click((r.left + r.right) // 2, (r.top + r.bottom) // 2, waitTime=0.1)
        finally:
            auto.SetCursorPos(*pos)
        if not _wait(verify, 4.0):
            raise AppError(f"Clicking '{what or ctrl.Name}' had no effect, even in the foreground.")

    @staticmethod
    def _visible(c) -> bool:
        """Shown (has a size). Not IsOffscreen: that is also true for everything while the app is minimized."""
        try:
            r = c.BoundingRectangle
            return r.width() > 0 and r.height() > 0
        except Exception:
            return False

    def _dialogs(self, w) -> list:
        """Dialogs owned by the main window (found with Win32, so this stays fast while the app is busy)."""
        out = []
        for h in _dialog_hwnds(w.NativeWindowHandle):
            c = auto.ControlFromHandle(h)
            if c is not None and (c.Name or "").strip():
                out.append(c)
        return out

    @staticmethod
    def _describe(dlg) -> dict:
        texts, buttons = [], []
        for c, _ in auto.WalkControl(dlg, includeTop=False, maxDepth=20):
            n = (c.Name or "").strip()
            if not n or not BambuApp._visible(c):
                continue
            if c.ControlTypeName == "ButtonControl" or (c.ControlTypeName == "PaneControl" and len(n) < 30
                                                         and c.ClassName == "wxWindowNR" and n != "panel"):
                if n not in ("System", "Close", "panel", "control"):
                    buttons.append(n)
            elif c.ControlTypeName == "TextControl":
                texts.append(n)
        return {"title": dlg.Name, "texts": texts, "buttons": buttons}

    def _canvas_id(self, w) -> int | None:
        """Handle of the visible 3D canvas (Prepare and Preview each have their own). Plain Win32 so it
        stays fast while the app is busy slicing."""
        return _find_child(w.NativeWindowHandle, "wxGLCanvas")

    # ------------------------------------------------------------------ tabs
    def _tab(self, w, tab: str):
        t = self._find(w, name=" " + tab, ctype="PaneControl", depth=4)
        if t is None:
            raise AppError(f"Tab '{tab}' not found. Tabs: {', '.join(TABS)}")
        return t

    def _on_device(self, w) -> bool:
        return self._find(w, name="Printing Progress", ctype="TextControl", depth=12) is not None

    def _state(self, w) -> tuple:
        return (self._canvas_id(w), self._on_device(w))

    def current_tab(self, w) -> str | None:
        if self._on_device(w):
            return "Device"
        cid = self._canvas_id(w)
        if cid not in self._canvas_tab:
            # Bambu Studio creates the Prepare 3D view first and the Preview one second
            gl = _children(w.NativeWindowHandle, "wxGLCanvas")
            if len(gl) >= 2:
                self._canvas_tab.setdefault(gl[0], "Prepare")
                self._canvas_tab.setdefault(gl[1], "Preview")
        return self._canvas_tab.get(cid)

    def _switch(self, w, tab: str, settle: float = 0.6) -> None:
        if self.current_tab(w) == tab:
            return
        before = self._state(w)
        self._click(self._tab(w, tab), verify=lambda: self._state(w) != before, what=f"{tab} tab")
        time.sleep(settle)
        if tab in ("Prepare", "Preview"):
            cid = self._canvas_id(w)
            if cid:
                self._canvas_tab[cid] = tab

    def _unminimize(self, w) -> bool:
        """A minimized Bambu Studio has no on-screen controls to read or click. Restore it without
        activating it and keep it behind every other window. Returns True if it was minimized."""
        user32 = ctypes.windll.user32
        hwnd = w.NativeWindowHandle
        if not user32.IsIconic(hwnd):
            return False
        prev_fg = user32.GetForegroundWindow()
        user32.ShowWindow(ctypes.c_void_p(hwnd), 4)  # SW_SHOWNOACTIVATE
        user32.SetWindowPos(ctypes.c_void_p(hwnd), ctypes.c_void_p(1), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
        if prev_fg and user32.GetForegroundWindow() != prev_fg:
            user32.SetForegroundWindow(ctypes.c_void_p(prev_fg))
        time.sleep(0.8)  # let it lay out its controls
        return True

    @staticmethod
    def _reminimize(hwnd: int) -> None:
        ctypes.windll.user32.ShowWindow(ctypes.c_void_p(hwnd), 7)  # SW_SHOWMINNOACTIVE

    def _guard(self, w):
        if self.allow_foreground or w is None:
            return contextmanager(lambda: (yield None))()
        g = FocusGuard(w.ProcessId, w.NativeWindowHandle)
        self.last_guard = g
        return g

    @contextmanager
    def _session(self, allow_foreground: bool = False, invisible: bool = False):
        """invisible=True: for actions after which Bambu Studio forces itself forward (loading a file, the
        print dialog, the Device tab): the window is made fully transparent for the duration."""
        with _com():
            old = self.allow_foreground
            self.allow_foreground = allow_foreground
            w = self.window()
            hwnd = w.NativeWindowHandle
            # a minimized window is restored (behind everything) for the action: keep that invisible too
            invisible = invisible or bool(ctypes.windll.user32.IsIconic(ctypes.c_void_p(hwnd)))
            cloak = transparent(hwnd) if invisible and not allow_foreground else contextmanager(lambda: (yield))()
            try:
                with cloak:
                    was_min = self._unminimize(w)
                    try:
                        with self._guard(w):
                            yield w
                    finally:
                        if was_min:
                            self._reminimize(hwnd)
            finally:
                self.allow_foreground = old

    def switch_tab(self, tab: str, allow_foreground: bool = False) -> dict:
        tab = next((t for t in TABS if t.lower() == tab.strip().lower()), tab)
        # clicking the Device tab makes Bambu Studio activate itself: do that one invisibly
        with self._session(allow_foreground, invisible=(tab == "Device")) as w:
            self._switch(w, tab)
            return {"tab": tab, "window": w.Name}

    # ------------------------------------------------------------------ open a file
    def show(self, path: Path, on_unsaved: str = "cancel", timeout: float = 90,
             allow_foreground: bool = False) -> dict:
        """Open `path` in the running app (or start the app with it), keeping it in the background:
        if Bambu Studio grabs the focus, it goes back to the window the user was in."""
        with _com():
            running = self.window(required=False) is not None
        if not running:
            if not allow_foreground:
                return {"shown": False, "reason": "app_not_running",
                        "message": "Bambu Studio isn't running. Starting it would put it on screen, so ask the user to "
                                   "open Bambu Studio (or call again with allow_foreground=true if they agree)."}
            old = self.allow_foreground
            self.allow_foreground = True
            try:
                return self._show(Path(path), on_unsaved, timeout)
            finally:
                self.allow_foreground = old
        # Loading a file makes Bambu Studio bring itself forward: keep it fully transparent meanwhile.
        with self._session(allow_foreground, invisible=True):
            return self._show(Path(path), on_unsaved, timeout)

    def _show(self, path: Path, on_unsaved: str, timeout: float) -> dict:
        path = Path(path).resolve()
        if not path.exists():
            raise FileNotFoundError(path)
        if not self.exe or not os.path.exists(self.exe):
            raise AppError("Bambu Studio executable not found (set bambu_studio_path in the config).")
        with _com():
            w = self.window(required=False)
            if w is not None and single_instance_enabled(self.data_dir) is False:
                return {
                    "shown": False,
                    "reason": "single_instance_off",
                    "message": ("Bambu Studio's 'Allow only one instance' setting is off, so opening the file would "
                                "start a second Bambu Studio window instead of loading it into the open one. "
                                "Ask the user to turn on Preferences -> 'Allow only one instance' in Bambu Studio "
                                "(then restart Bambu Studio once), and try again."),
                }
            before = w.Name if w is not None else None
            target = instance_window() if w is not None else None
            if target and send_copydata(target, escape_strings_cstyle([self.exe, str(path)])):
                pass  # handed straight to the running app, as its second instance would; no new process
            elif w is not None and not self.allow_foreground:
                raise AppError("Couldn't hand the file to the running Bambu Studio directly; opening it another way "
                               "would bring the app to the front. Retry with allow_foreground=true if the user agrees.")
            else:
                subprocess.Popen([self.exe, str(path)], close_fds=True,
                                 creationflags=0x00000008 if IS_WINDOWS else 0)  # DETACHED_PROCESS
            stem = path.name
            for suf in (".gcode.3mf", ".3mf", ".stl", ".step", ".stp", ".obj"):
                if stem.lower().endswith(suf):
                    stem = stem[: -len(suf)]
                    break
            t0 = time.time()
            handled = None
            while time.time() - t0 < timeout:
                w = self.window(required=False)
                if w is not None:
                    # if this file was already open, the title matches from the start: then wait for the
                    # app's "Drop project file" question (it comes within a second or two) before returning
                    reopening = before is not None and (before.startswith(stem + " - ") or before.startswith(stem + "*"))
                    ready = handled is not None or not reopening or time.time() - t0 > 8
                    if ready and ((w.Name or "").startswith(stem + " - ") or (w.Name or "").startswith(stem + "*")):
                        res = {"shown": True, "window": w.Name, "seconds": round(time.time() - t0, 1)}
                        if handled:
                            res["dialog"] = handled
                        return res
                    for dlg in self._dialogs(w):
                        info = self._describe(dlg)
                        if "Open as project" in info["texts"] or "Open as project" in info["buttons"]:
                            # "Drop project file": open it as a project (not geometry only), then OK.
                            # Any unsaved-changes question about the current project comes after this.
                            opt = self._find(dlg, name="Open as project", depth=10)
                            if opt is not None:
                                self._click(opt)
                                time.sleep(0.3)
                            ok = self._find(dlg, name="OK", depth=10)
                            if ok is None:
                                raise AppError(f"No OK button in Bambu Studio's dialog: {info}")
                            dh = dlg.NativeWindowHandle
                            self._click(ok, verify=lambda: not ctypes.windll.user32.IsWindowVisible(dh),
                                        what="OK in the 'Drop project file' dialog")
                            handled = {**info, "answered": "Open as project + OK"}
                            time.sleep(0.8)
                            continue
                        choice = self._answer(dlg, info, on_unsaved)
                        handled = {**info, "answered": choice}
                        if choice in ("Cancel", "closed"):
                            return {"shown": False, "reason": "unsaved_changes_kept",
                                    "message": "Bambu Studio asked about the currently open project. I cancelled, so "
                                               "nothing was lost. Ask the user whether to save or discard it, then "
                                               "call show_in_app again with on_unsaved='save' or 'discard'.",
                                    "dialog": handled, "window": w.Name}
                time.sleep(0.5)
            return {"shown": False, "reason": "timeout", "window": before,
                    "message": f"Bambu Studio did not show '{path.name}' within {timeout:.0f}s.", "dialog": handled}

    def _answer(self, dlg, info: dict, on_unsaved: str) -> str:
        wanted = {
            "save": [r"^Save$", r"^Yes$"],
            "discard": [r"^Don'?t save$", r"^Discard", r"^No$", r"^Do not save$"],
            "cancel": [r"^Cancel$"],
        }.get(on_unsaved, [r"^Cancel$"])
        for pat in wanted:
            for c, _ in auto.WalkControl(dlg, includeTop=False, maxDepth=20):
                name = (c.Name or "").strip()
                if name and re.match(pat, name, re.I) and self._visible(c):
                    dh = dlg.NativeWindowHandle
                    self._click(c, verify=lambda: not ctypes.windll.user32.IsWindowVisible(dh),
                                what=f"{name} in '{info.get('title')}'")  # the dialog is gone afterwards
                    time.sleep(0.5)
                    return name
        if on_unsaved == "cancel":
            ctypes.windll.user32.PostMessageW(dlg.NativeWindowHandle, WM_CLOSE, 0, 0)
            return "closed"
        raise AppError(f"Could not find a '{on_unsaved}' button in Bambu Studio's dialog: {info}")

    # ------------------------------------------------------------------ slice
    def slice(self, timeout: float = 900, allow_foreground: bool = False) -> dict:
        # Bambu Studio activates itself when slicing starts: keep it transparent until slicing is done
        with self._session(allow_foreground, invisible=True) as w:
            self._switch(w, "Prepare", settle=0.5)
            prepare_canvas = self._canvas_id(w)
            btn = self._find(w, name="Slice plate", ctype="PaneControl", depth=6)
            if btn is None:
                raise AppError("'Slice plate' button not found.")
            pid = w.ProcessId
            hw = w.NativeWindowHandle
            # Bambu Studio switches to Preview as soon as slicing starts (or shows a dialog)
            self._click(btn, verify=lambda: _find_child(hw, "wxGLCanvas") != prepare_canvas or bool(self._dialogs(w)),
                        what="Slice plate")
            t0 = time.time()
            switched = False
            quiet_since = None
            last_cpu = _cpu_seconds(pid)
            while time.time() - t0 < timeout:
                time.sleep(0.5)
                w = self.window()
                for dlg in self._dialogs(w):
                    return {"sliced": False, "dialog": self._describe(dlg), "seconds": round(time.time() - t0, 1)}
                cid = self._canvas_id(w)
                switched = switched or (cid is not None and cid != prepare_canvas)
                cpu = _cpu_seconds(pid)
                busy = (cpu - last_cpu) > 0.25  # >50% of one core in the last 0.5 s
                last_cpu = cpu
                if switched and not busy:
                    quiet_since = quiet_since or time.time()
                    if time.time() - quiet_since > 2.0:
                        if cid:
                            self._canvas_tab[cid] = "Preview"
                        return {"sliced": True, "tab": "Preview", "seconds": round(time.time() - t0, 1),
                                "note": "Slice results (time, grams) are drawn in the 3D view and cannot be read; "
                                        "use slice_project / inspect_project on the file for numbers."}
                else:
                    quiet_since = None
            return {"sliced": False, "reason": "timeout", "seconds": round(time.time() - t0, 1)}

    # ------------------------------------------------------------------ device status
    _TEMP_LABELS = {1: ["nozzle"], 2: ["nozzle", "bed"], 3: ["nozzle", "bed", "chamber"],
                    4: ["nozzle_left", "nozzle_right", "bed", "chamber"]}

    def status(self, return_to_previous: bool = True, allow_foreground: bool = False) -> dict:
        """Read the Device tab. Normally read straight from its (hidden) native windows, so the app is not
        touched at all: no tab switch, no click, no focus change. Only if that page doesn't exist yet
        (Device tab never built) does it fall back to switching tabs in the background."""
        with _com():
            w = self.window()
            out = read_device_page(w.NativeWindowHandle)
        if out is not None:
            out["method"] = "read in place (no tab switch)"
            return out
        with self._session(allow_foreground) as w:
            prev_canvas = self._canvas_id(w)
            on_device = self._on_device(w)
            if not on_device:
                self._switch(w, "Device", settle=1.5)
            out = self._read_device(w)
            if return_to_previous and not on_device:
                prev_tab = self._canvas_tab.get(prev_canvas)
                self._switch(w, prev_tab or "Prepare", settle=0.4)
                if prev_tab is None and prev_canvas and self._canvas_id(w) != prev_canvas:
                    self._switch(w, "Preview", settle=0.4)
                out["returned_to"] = self.current_tab(w)
            return out

    def _read_device(self, w) -> dict:
        prog = self._find(w, name="Printing Progress", ctype="TextControl", depth=12, timeout=5)
        if prog is None:
            raise AppError("Device tab did not show 'Printing Progress' (is a printer selected in Bambu Studio?).")
        card = prog.GetParentControl().GetParentControl()
        texts = [c.Name.strip() for c, _ in auto.WalkControl(card, includeTop=False, maxDepth=8)
                 if c.ControlTypeName == "TextControl" and (c.Name or "").strip() and c.Name.strip() != "Printing Progress"]
        job = parse_progress(texts)
        # temperatures: panes named with the current value that contain an Edit holding the target
        temps = []
        for c, _ in auto.WalkControl(w, includeTop=False, maxDepth=12):
            if c.ControlTypeName == "PaneControl" and re.fullmatch(r"-?\d+", (c.Name or "").strip()) and self._visible(c):
                edits = [e for e in c.GetChildren() if e.ControlTypeName == "EditControl"]
                if edits:
                    try:
                        target = edits[0].GetValuePattern().Value
                    except Exception:
                        target = None
                    r = c.BoundingRectangle
                    temps.append((r.top, r.left, int(c.Name.strip()), target))
        temps.sort()
        labels = self._TEMP_LABELS.get(len(temps), [f"heater_{i + 1}" for i in range(len(temps))])
        temperatures = {labels[i]: {"current": cur, "target": _num(tgt)} for i, (_, _, cur, tgt) in enumerate(temps)}
        camera = next((c.Name for c, _ in auto.WalkControl(w, includeTop=False, maxDepth=10)
                       if c.ControlTypeName == "TextControl" and "closed" in (c.Name or "").lower()), None)
        res = {"job": job, "temperatures": temperatures,
               "note": "Read from Bambu Studio's Device tab. Heater labels are by position (best effort); "
                       "AMS and fan readouts are not readable from the app."}
        if camera:
            res["camera"] = camera
        return res

    # ------------------------------------------------------------------ print
    def print_job(self, confirm: bool = False, timeout: float = 600, allow_foreground: bool = False) -> dict:
        prev_fg = ctypes.windll.user32.GetForegroundWindow()
        with self._session(allow_foreground, invisible=True) as w:  # the print dialog activates the app
            res = self._print_job(w, confirm, timeout)
            if self._keep_in_background(prev_fg, settle=0.3):
                res["focus_restored"] = True
            return res

    def _print_job(self, w, confirm: bool, timeout: float) -> dict:
            btn = self._find(w, name="Print plate", ctype="PaneControl", depth=6)
            if btn is None:
                raise AppError("'Print plate' button not found.")
            canvas0 = self._canvas_id(w)
            # the print dialog opens (or the app first slices and switches to Preview)
            try:
                self._click(btn, verify=lambda: bool(self._dialogs(w)) or self._canvas_id(w) != canvas0,
                            what="Print plate")
            except AppError as e:
                raise AppError("Pressing Print plate did nothing. The plate probably isn't sliced in the app yet "
                               "(loading or editing a project clears the slice): call app_slice first. "
                               f"({e})") from None
            t0 = time.time()
            dlg = None
            while time.time() - t0 < timeout:
                w = self.window()
                dlgs = self._dialogs(w)
                dlg = next((d for d in dlgs if "print" in (d.Name or "").lower() or "send" in (d.Name or "").lower()), None)
                if dlg is not None:
                    break
                if dlgs:  # some other dialog (error / warning)
                    return {"printed": False, "dialog": self._describe(dlgs[0]),
                            "message": "Bambu Studio showed a different dialog instead of the print dialog."}
                time.sleep(0.5)
            if dlg is None:
                return {"printed": False, "reason": "timeout", "message": "The print dialog did not open."}
            time.sleep(2.0)  # let it load printer / AMS info
            info = self._read_print_dialog(dlg)
            if not confirm:
                ctypes.windll.user32.PostMessageW(dlg.NativeWindowHandle, WM_CLOSE, 0, 0)
                return {"printed": False, "dialog": info,
                        "message": "Print dialog checked and closed without sending. Show this to the user and "
                                   "call app_print(confirm=True) only after they explicitly say to print."}
            send = self._find(dlg, regex=r"^(Send|Print)$", depth=8)
            if send is None:
                raise AppError(f"No Send/Print button in the print dialog: {info['buttons']}")
            self._click(send)
            t1 = time.time()
            while time.time() - t1 < 60:
                time.sleep(1)
                w = self.window()
                still = [d for d in self._dialogs(w) if d.NativeWindowHandle == dlg.NativeWindowHandle]
                if not still:
                    return {"printed": True, "dialog": info,
                            "message": "Sent to the printer from Bambu Studio. Check app_status for progress."}
                cur = self._describe(still[0])
                errs = [t for t in cur["texts"] if t not in info["texts"]]
                if errs and time.time() - t1 > 5:
                    return {"printed": False, "dialog": cur, "new_messages": errs}
            return {"printed": None, "message": "Pressed Send; the dialog is still open after 60 s.",
                    "dialog": self._describe(dlg)}

    def _read_print_dialog(self, dlg) -> dict:
        d = self._describe(dlg)
        texts = d["texts"]
        info: dict[str, Any] = {"title": d["title"], "buttons": d["buttons"]}
        info["job"] = texts[0] if texts else None
        info["time"] = next((t for t in texts if re.fullmatch(r"(\d+d)?(\d+h)?(\d+m(in)?)?(\d+s)?", t) and t), None)
        info["weight"] = next((t for t in texts if re.fullmatch(r"[\d.]+\s?g", t)), None)
        printers = [c.Name for c, _ in auto.WalkControl(dlg, includeTop=False, maxDepth=12)
                    if c.ControlTypeName == "PaneControl" and (c.Name or "") not in ("", "panel", "Send")
                    and c.ClassName == "wxWindowNR"]
        info["printer"] = printers[0] if printers else None
        options = ("Timelapse", "Auto Bed Leveling", "Flow Dynamics Calibration", "Nozzle Offset Calibration",
                   "Bed Leveling", "Use AMS")
        info["options"] = [t for t in texts if t in options]
        info["other_text"] = [t for t in texts if t not in info["options"] and t not in
                              (info["job"], info["time"], info["weight"], "Printer", "Filament")]
        info["note"] = ("Filament-to-AMS mapping and the option values are drawn by the app and cannot be read; "
                        "the user should check them in the dialog.")
        return info


def parse_progress(texts: list[str]) -> dict:
    """Make sense of the texts in the Device tab's 'Printing Progress' card, e.g.
    ['SH1 Connector Box', '3h55min37s', '104.17g', '100', '%', '-0min', 'Layer: 112/112', 'Finished']."""
    job: dict[str, Any] = {"raw": texts}
    rest = []
    for i, t in enumerate(texts):
        if (re.fullmatch(r"(\d+d)?(\d+h)?(\d+min)?(\d+s)?", t) and any(ch.isdigit() for ch in t)
                and "total_time" not in job):
            job["total_time"] = t
        elif re.fullmatch(r"[\d.]+\s?g", t):
            job["weight"] = t
        elif re.fullmatch(r"\d{1,3}", t) and i + 1 < len(texts) and texts[i + 1] == "%":
            job["progress_percent"] = int(t)
        elif t == "%":
            continue
        elif t.lower().startswith("layer"):
            job["layer"] = t.split(":", 1)[-1].strip()
        elif t.startswith("-") and re.search(r"\d", t):
            job["time_left"] = t.lstrip("-")
        else:
            rest.append(t)
    if rest:
        job["name"] = rest[0]
    if len(rest) > 1:
        job["state"] = rest[-1]
    return job


def _num(v: Any) -> Any:
    try:
        return int(str(v).strip())
    except Exception:
        return v


__all__ = ["BambuApp", "AppError", "available", "single_instance_enabled", "read_app_config", "TABS"]
