"""`drag-files`: an OS drag of files onto a window, as a user drags them out
of Explorer. Windows only; it imports anywhere.

How it works. A thread of this process, an OLE thread of its own, shows a
small topmost window that never takes the foreground (the drag source), at
a start point near the first waypoint. The real pointer presses on it. The
press makes that thread call DoDragDrop with the shell's data object for the
files (CF_HDROP, plus the shell's own formats, as Explorer gives them), so
the drag is the system's own drag loop and every drop target sees a normal
file drag. The calling thread then moves the real pointer with SendInput, in
steps, through each via point (it holds there, so UI that opens on a hover
can appear) to the target, and releases the button. DoDragDrop returns the
effect the target chose.

The drag source never deletes a file, whatever the effect: a target that
moves files itself (Explorer, on the same volume) moves them, as it does for
a user's drag."""

from __future__ import annotations

import contextlib
import ctypes
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from . import ui
from .errors import PilotError, Timeout
from .native import WINDOWS
from .registry import AppContext

UNSUPPORTED = (
    "drag-files is Windows only: it drives the OLE drag loop (DoDragDrop), "
    "which has no X11 counterpart here"
)

DEFAULT_STEPS = 10
DEFAULT_HOLD_MS = 500
SOURCE_SIZE = 24  # px, the drag source window's side
SOURCE_OFFSET = 150  # px from the first waypoint to the start point
STEP_PAUSE = 0.02  # s between two pointer moves, so each one gets a DragOver
SETTLE = 0.1  # s at the target before the release
READY_TIMEOUT = 10.0
PRESS_TIMEOUT = 5.0
DROP_TIMEOUT = 30.0
CANCEL_TIMEOUT = 2.0

S_OK = 0
E_NOINTERFACE = -2147467262  # 0x80004002
DRAGDROP_S_DROP = 0x00040100
DRAGDROP_S_CANCEL = 0x00040101
DRAGDROP_S_USEDEFAULTCURSORS = 0x00040102
MK_LBUTTON = 0x0001
DROPEFFECT_COPY, DROPEFFECT_MOVE, DROPEFFECT_LINK = 1, 2, 4
EFFECTS = {"copy": DROPEFFECT_COPY, "move": DROPEFFECT_MOVE, "link": DROPEFFECT_LINK}
ALL_EFFECTS = DROPEFFECT_COPY | DROPEFFECT_MOVE | DROPEFFECT_LINK
DEFAULT_EFFECTS = DROPEFFECT_COPY  # a target can copy only, unless the caller allows more

_POINT = re.compile(r"^\s*(-?\d+)\s*,\s*(-?\d+)\s*$")


# ------------------------------------------------------------ pure parts


def ensure_supported() -> None:
    if not WINDOWS:
        raise PilotError(UNSUPPORTED)


def parse_target(text: str) -> tuple[int, int] | str:
    """'X,Y' as a screen point; anything else is a selector."""
    match = _POINT.match(text)
    if match is None:
        if not text.strip():
            raise PilotError("a target is a selector or 'X,Y' screen coordinates; got ''")
        return text
    return int(match.group(1)), int(match.group(2))


def check_files(files: list[str]) -> list[str]:
    """The files as absolute paths. Every one must exist (a folder counts,
    as in Explorer); a missing one fails before anything moves."""
    if not files:
        raise PilotError("give at least one file to drag")
    found = [Path(f).expanduser() for f in files]
    missing = [str(f) for f in found if not f.exists()]
    if missing:
        raise PilotError(f"no such file: {', '.join(missing)}")
    return [str(f.resolve()) for f in found]


def check_options(steps: int, hold_ms: int) -> None:
    if steps < 1:
        raise PilotError(f"--steps is 1 or more; got {steps}")
    if hold_ms < 0:
        raise PilotError(f"--hold-ms is 0 or more; got {hold_ms}")


def parse_effects(text: str) -> int:
    """--effects as a DROPEFFECT mask: a comma list of copy, move and link
    (any case, spaces allowed). Empty or an unknown word is refused."""
    words = [w.strip().lower() for w in text.split(",")]
    allowed = ", ".join(EFFECTS)
    if not any(words):
        raise PilotError(f"--effects names one or more of {allowed}; got {text!r}")
    unknown = [w for w in words if w not in EFFECTS]
    if unknown:
        raise PilotError(
            f"--effects takes {allowed}; unknown: {', '.join(repr(w) for w in unknown)}"
        )
    mask = 0
    for word in words:
        mask |= EFFECTS[word]
    return mask


def effect_names(mask: int) -> list[str]:
    """The effects a mask allows, in copy, move, link order."""
    return [name for name, bit in EFFECTS.items() if mask & bit]


def effect_name(effect: int) -> str:
    """The DROPEFFECT a target returned, as one word. A target sets one bit;
    move wins over copy over link when it sets more."""
    if effect & DROPEFFECT_MOVE:
        return "move"
    if effect & DROPEFFECT_COPY:
        return "copy"
    if effect & DROPEFFECT_LINK:
        return "link"
    return "none"


def start_point(first: tuple[int, int], on_screen) -> tuple[int, int]:
    """Where the drag starts: SOURCE_OFFSET px left of, right of, above or
    below the first waypoint, the first place where the whole source window
    is on a monitor (`on_screen(x, y)`)."""
    x, y = first
    half = SOURCE_SIZE // 2
    for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
        cx, cy = x + dx * SOURCE_OFFSET, y + dy * SOURCE_OFFSET
        corners = [(cx - half, cy - half), (cx + half, cy + half)]
        if all(on_screen(px, py) for px, py in corners):
            return cx, cy
    raise PilotError(
        f"no room for the drag source within {SOURCE_OFFSET} px of {x},{y}: "
        "the point is too close to the screen edges"
    )


def route(
    start: tuple[int, int], waypoints: list[tuple[int, int]], steps: int
) -> list[tuple[tuple[int, int], bool]]:
    """Every point the pointer goes to, in order, and whether it holds there:
    `steps` moves from the start to each waypoint in turn, with a hold at
    each via point (every waypoint but the last, the target)."""
    points: list[tuple[tuple[int, int], bool]] = []
    cx, cy = start
    last = len(waypoints) - 1
    for index, (tx, ty) in enumerate(waypoints):
        for i in range(1, steps + 1):
            point = (round(cx + (tx - cx) * i / steps), round(cy + (ty - cy) * i / steps))
            points.append((point, i == steps and index < last))
        cx, cy = tx, ty
    return points


def resolve_points(
    targets: list[str], actx: AppContext, *, timeout: float
) -> list[tuple[int, int]]:
    """Each target as a screen point, the last one the drop target. Every
    selector is found and every point checked before anything moves. The
    drop target's window comes to the front first (for `pilot desktop`, the
    top-level window of a --to element), so the centres are read after it."""
    parsed = [parse_target(t) for t in targets]
    controls = {
        i: ui.find(t, actx, timeout=timeout) for i, t in enumerate(parsed) if isinstance(t, str)
    }
    ui.activate_app(actx, controls.get(len(parsed) - 1))
    points = [ui._centre(controls[i]) if i in controls else t for i, t in enumerate(parsed)]
    screen = ui.virtual_screen_rect()
    for x, y in points:
        ui.normalise_point(x, y, screen)  # refuses a point no monitor shows
    return points


# ------------------------------------------------------------ Win32 / OLE


_HRESULT = ctypes.c_long
_FUNCTYPE = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_ulong),
        ("Data2", ctypes.c_ushort),
        ("Data3", ctypes.c_ushort),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def _guid(text: str) -> _GUID:
    return _GUID.from_buffer_copy(uuid.UUID(text).bytes_le)


IID_IUNKNOWN = _guid("00000000-0000-0000-C000-000000000046")
IID_IDROPSOURCE = _guid("00000121-0000-0000-C000-000000000046")
IID_IDATAOBJECT = _guid("0000010E-0000-0000-C000-000000000046")
BHID_DATAOBJECT = _guid("B8C0BD9F-ED24-455C-83E6-D5390C4FE8C4")

_QUERY = _FUNCTYPE(_HRESULT, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))
_COUNT = _FUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)
_CONTINUE = _FUNCTYPE(_HRESULT, ctypes.c_void_p, ctypes.c_int, ctypes.c_ulong)
_FEEDBACK = _FUNCTYPE(_HRESULT, ctypes.c_void_p, ctypes.c_ulong)


class _DropSourceVtbl(ctypes.Structure):
    _fields_ = [
        ("QueryInterface", _QUERY),
        ("AddRef", _COUNT),
        ("Release", _COUNT),
        ("QueryContinueDrag", _CONTINUE),
        ("GiveFeedback", _FEEDBACK),
    ]


class _DropSourceObject(ctypes.Structure):
    _fields_ = [("vtbl", ctypes.POINTER(_DropSourceVtbl))]


class DropSource:
    """IDropSource in ctypes. The drag goes on while the left button is
    down, drops when it comes up, and is cancelled by Esc or by `cancel`.
    The object lives as long as this Python object: AddRef and Release
    count nothing, and the caller keeps it until DoDragDrop returns."""

    def __init__(self, cancel: threading.Event):
        self.cancel = cancel
        self._vtbl = _DropSourceVtbl(
            _QUERY(self._query),
            _COUNT(lambda this: 1),
            _COUNT(lambda this: 1),
            _CONTINUE(self._continue),
            _FEEDBACK(lambda this, effect: DRAGDROP_S_USEDEFAULTCURSORS),
        )
        self._object = _DropSourceObject(ctypes.pointer(self._vtbl))
        self.pointer = ctypes.cast(ctypes.pointer(self._object), ctypes.c_void_p)

    def _query(self, this, riid, ppv) -> int:
        asked = ctypes.string_at(riid, ctypes.sizeof(_GUID))
        if asked in (bytes(IID_IUNKNOWN), bytes(IID_IDROPSOURCE)):
            ppv[0] = this
            return S_OK
        ppv[0] = None
        return E_NOINTERFACE

    def _continue(self, this, escape: int, keys: int) -> int:
        if escape or self.cancel.is_set():
            return DRAGDROP_S_CANCEL
        if not keys & MK_LBUTTON:
            return DRAGDROP_S_DROP
        return S_OK

    def query_continue(self, escape: bool, keys: int) -> int:
        """QueryContinueDrag through the vtable, as OLE calls it."""
        return self._object.vtbl.contents.QueryContinueDrag(self.pointer, int(escape), keys)


if WINDOWS:
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _ole32 = ctypes.WinDLL("ole32")
    _shell32 = ctypes.WinDLL("shell32")
    _kernel32 = ctypes.WinDLL("kernel32")
else:
    _user32 = _ole32 = _shell32 = _kernel32 = None


class _POINTSTRUCT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _MSG(ctypes.Structure):
    _fields_ = [
        ("hWnd", ctypes.c_void_p),
        ("message", ctypes.c_uint),
        ("wParam", ctypes.c_size_t),
        ("lParam", ctypes.c_ssize_t),
        ("time", ctypes.c_ulong),
        ("pt", _POINTSTRUCT),
        ("lPrivate", ctypes.c_ulong),
    ]


class _WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("style", ctypes.c_uint),
        ("lpfnWndProc", ctypes.c_void_p),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", ctypes.c_void_p),
        ("hIcon", ctypes.c_void_p),
        ("hCursor", ctypes.c_void_p),
        ("hbrBackground", ctypes.c_void_p),
        ("lpszMenuName", ctypes.c_wchar_p),
        ("lpszClassName", ctypes.c_wchar_p),
        ("hIconSm", ctypes.c_void_p),
    ]


SOURCE_CLASS = "DesktopPilotDragSource"
WS_POPUP = 0x80000000
WS_EX_TOPMOST, WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE = 0x8, 0x80, 0x08000000
SW_SHOWNOACTIVATE = 4
HWND_TOPMOST = -1
SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE, SWP_SHOWWINDOW = 0x1, 0x2, 0x10, 0x40
WM_LBUTTONDOWN = 0x0201
PM_REMOVE = 0x1
QS_ALLINPUT = 0x04FF
IDC_ARROW = 32512
COLOR_HIGHLIGHT = 13
GA_ROOT = 2
ERROR_CLASS_ALREADY_EXISTS = 1410
MONITOR_DEFAULTTONULL = 0
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4


def _prototypes() -> None:
    """argtypes on the private handles, so pointers keep their 64 bits."""
    u, o, s = _user32, _ole32, _shell32
    u.DefWindowProcW.restype = ctypes.c_ssize_t
    u.DefWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
    u.RegisterClassExW.restype = ctypes.c_ushort
    u.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
    u.LoadCursorW.restype = ctypes.c_void_p
    u.LoadCursorW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    u.CreateWindowExW.restype = ctypes.c_void_p
    u.CreateWindowExW.argtypes = [
        ctypes.c_ulong,
        ctypes.c_wchar_p,
        ctypes.c_wchar_p,
        ctypes.c_ulong,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    u.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    u.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p] + [ctypes.c_int] * 4
    u.SetWindowPos.argtypes += [ctypes.c_uint]
    u.DestroyWindow.argtypes = [ctypes.c_void_p]
    u.MsgWaitForMultipleObjects.argtypes = [
        ctypes.c_ulong,
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_ulong,
        ctypes.c_ulong,
    ]
    u.PeekMessageW.argtypes = [
        ctypes.POINTER(_MSG),
        ctypes.c_void_p,
        ctypes.c_uint,
        ctypes.c_uint,
        ctypes.c_uint,
    ]
    u.TranslateMessage.argtypes = [ctypes.POINTER(_MSG)]
    u.DispatchMessageW.argtypes = [ctypes.POINTER(_MSG)]
    u.DispatchMessageW.restype = ctypes.c_ssize_t
    u.WindowFromPoint.restype = ctypes.c_void_p
    u.WindowFromPoint.argtypes = [_POINTSTRUCT]
    u.GetAncestor.restype = ctypes.c_void_p
    u.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    u.MonitorFromPoint.restype = ctypes.c_void_p
    u.MonitorFromPoint.argtypes = [_POINTSTRUCT, ctypes.c_ulong]
    _kernel32.GetModuleHandleW.restype = ctypes.c_void_p
    _kernel32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
    o.OleInitialize.argtypes = [ctypes.c_void_p]
    o.OleInitialize.restype = _HRESULT
    o.DoDragDrop.restype = _HRESULT
    o.DoDragDrop.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong),
    ]
    o.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    s.SHParseDisplayName.restype = _HRESULT
    s.SHParseDisplayName.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_ulong,
        ctypes.c_void_p,
    ]
    s.SHCreateShellItemArrayFromIDLists.restype = _HRESULT
    s.SHCreateShellItemArrayFromIDLists.argtypes = [
        ctypes.c_uint,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]


if WINDOWS:
    _prototypes()


def _method(obj: ctypes.c_void_p, index: int, restype, *argtypes):
    """Slot `index` of a COM object's vtable, callable with the object first."""
    vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    return _FUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtbl[index])


def release(obj: ctypes.c_void_p) -> None:
    if obj:
        _method(obj, 2, ctypes.c_ulong)(obj)


def _check(hr: int, what: str) -> None:
    if hr < 0:
        raise PilotError(f"{what} (HRESULT 0x{hr & 0xFFFFFFFF:08X})")


def shell_data_object(paths: list[str]) -> ctypes.c_void_p:
    """The shell's IDataObject for the files, as Explorer drags them:
    CF_HDROP and the shell's own formats; the files may sit in different
    folders. The caller releases it, on the thread that made it."""
    pidls: list[ctypes.c_void_p] = []
    try:
        for path in paths:
            pidl = ctypes.c_void_p()
            hr = _shell32.SHParseDisplayName(path, None, ctypes.byref(pidl), 0, None)
            _check(hr, f"the shell cannot parse {path}")
            pidls.append(pidl)
        array = ctypes.c_void_p()
        ids = (ctypes.c_void_p * len(pidls))(*[p.value for p in pidls])
        hr = _shell32.SHCreateShellItemArrayFromIDLists(len(pidls), ids, ctypes.byref(array))
        _check(hr, "the shell cannot make an item array of the files")
        try:
            data = ctypes.c_void_p()
            guid = ctypes.POINTER(_GUID)
            bind = _method(array, 3, _HRESULT, ctypes.c_void_p, guid, guid, ctypes.c_void_p)
            hr = bind(
                array,
                None,
                ctypes.byref(BHID_DATAOBJECT),
                ctypes.byref(IID_IDATAOBJECT),
                ctypes.byref(data),
            )
            _check(hr, "the shell gives no data object for the files")
            return data
        finally:
            release(array)
    finally:
        for pidl in pidls:
            _ole32.CoTaskMemFree(pidl)


def on_a_monitor(x: int, y: int) -> bool:
    return bool(_user32.MonitorFromPoint(_POINTSTRUCT(x, y), MONITOR_DEFAULTTONULL))


def _window_at(x: int, y: int) -> int:
    hwnd = _user32.WindowFromPoint(_POINTSTRUCT(x, y))
    if not hwnd:
        return 0
    return _user32.GetAncestor(hwnd, GA_ROOT) or 0


@dataclass
class _Drag:
    """What the drag-source thread and the input thread share."""

    paths: list[str]
    start: tuple[int, int]
    effects: int = DEFAULT_EFFECTS
    ready: threading.Event = field(default_factory=threading.Event)
    pressed: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    cancel: threading.Event = field(default_factory=threading.Event)
    hwnd: int = 0
    hresult: int | None = None
    effect: int = 0
    error: str | None = None


def _register_class(instance) -> None:
    wc = _WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
    wc.lpfnWndProc = ctypes.cast(_user32.DefWindowProcW, ctypes.c_void_p).value
    wc.hInstance = instance
    wc.hCursor = _user32.LoadCursorW(None, ctypes.c_void_p(IDC_ARROW))
    wc.hbrBackground = COLOR_HIGHLIGHT + 1
    wc.lpszClassName = SOURCE_CLASS
    if not _user32.RegisterClassExW(ctypes.byref(wc)):
        code = ctypes.get_last_error()
        if code != ERROR_CLASS_ALREADY_EXISTS:
            raise PilotError(f"cannot register the drag source window class (error {code})")


def _source_window(start: tuple[int, int]) -> int:
    """The drag source: a small topmost window that never takes the
    foreground, centred on the start point."""
    instance = _kernel32.GetModuleHandleW(None)
    _register_class(instance)
    half = SOURCE_SIZE // 2
    hwnd = _user32.CreateWindowExW(
        WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
        SOURCE_CLASS,
        "pilot drag source",
        WS_POPUP,
        start[0] - half,
        start[1] - half,
        SOURCE_SIZE,
        SOURCE_SIZE,
        None,
        None,
        instance,
        None,
    )
    if not hwnd:
        raise PilotError(f"cannot create the drag source window (error {ctypes.get_last_error()})")
    _user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
    flags = SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE | SWP_SHOWWINDOW
    _user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, flags)
    return hwnd


def _source_thread(drag: _Drag) -> None:
    """Show the source window, wait for the press on it, run DoDragDrop."""
    data = ctypes.c_void_p()
    ole = False
    try:
        with contextlib.suppress(AttributeError, OSError):  # before Windows 10 1607
            _user32.SetThreadDpiAwarenessContext(
                ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
            )
        _check(_ole32.OleInitialize(None), "OLE does not start on the drag thread")
        ole = True
        data = shell_data_object(drag.paths)
        drag.hwnd = _source_window(drag.start)
        drag.ready.set()
        source = DropSource(drag.cancel)
        msg = _MSG()
        while not drag.cancel.is_set():
            _user32.MsgWaitForMultipleObjects(0, None, False, 50, QS_ALLINPUT)
            while _user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
                if msg.message == WM_LBUTTONDOWN and (msg.hWnd or 0) == drag.hwnd:
                    drag.pressed.set()
                    effect = ctypes.c_ulong(0)
                    drag.hresult = _ole32.DoDragDrop(
                        data, source.pointer, drag.effects, ctypes.byref(effect)
                    )
                    drag.effect = effect.value
                    return
                _user32.TranslateMessage(ctypes.byref(msg))
                _user32.DispatchMessageW(ctypes.byref(msg))
    except Exception as exc:  # noqa: BLE001 - handed to the input thread as its error
        drag.error = str(exc)
    finally:
        if drag.hwnd:
            _user32.DestroyWindow(drag.hwnd)
        release(data)
        if ole:
            _ole32.OleUninitialize()
        drag.ready.set()
        drag.done.set()


def _press(x: int, y: int, *, down: bool) -> None:
    nx, ny = ui.normalise_point(x, y, ui.virtual_screen_rect())
    flag = ui.MOUSEEVENTF_LEFTDOWN if down else ui.MOUSEEVENTF_LEFTUP
    ui._send_input([ui._mouse(ui._AT_POINT | flag, nx, ny)])


def drag_files(
    paths: list[str],
    waypoints: list[tuple[int, int]],
    *,
    hold_ms: int = DEFAULT_HOLD_MS,
    steps: int = DEFAULT_STEPS,
    effects: int = DEFAULT_EFFECTS,
) -> dict:
    """Drag the files with the real pointer through `waypoints` (via points,
    then the drop target) and drop them on the last one. `effects` is the
    DROPEFFECT mask the target may choose from (default copy only). Returns
    effect (copy | move | link | none) and from (the start point)."""
    ensure_supported()
    check_options(steps, hold_ms)
    if not effects or effects & ~ALL_EFFECTS:
        raise PilotError(f"effects is a mask of copy, move and link bits; got {effects}")
    start = start_point(waypoints[0], on_a_monitor)
    drag = _Drag(paths=paths, start=start, effects=effects)
    worker = threading.Thread(target=_source_thread, args=(drag,), daemon=True)
    worker.start()
    pressed = released = False
    at = start
    try:
        if not drag.ready.wait(READY_TIMEOUT):
            raise Timeout(f"the drag source did not start in {READY_TIMEOUT:g} s")
        if drag.error:
            raise PilotError(drag.error)
        ui.move_point(*start)
        if _window_at(*start) != drag.hwnd:
            raise PilotError(
                f"another window is over the drag start point {start[0]},{start[1]} "
                "(a topmost or elevated window); move it and retry"
            )
        _press(*start, down=True)
        pressed = True
        if not drag.pressed.wait(PRESS_TIMEOUT):
            raise PilotError(
                drag.error
                or f"the press at {start[0]},{start[1]} did not reach the drag source window"
            )
        time.sleep(STEP_PAUSE)
        for point, hold in route(start, waypoints, steps):
            ui.move_point(*point)
            at = point
            time.sleep(hold_ms / 1000 if hold else STEP_PAUSE)
        time.sleep(SETTLE)
        _press(*waypoints[-1], down=False)
        released = True
        if not drag.done.wait(DROP_TIMEOUT):
            raise Timeout(
                f"the drop target has not returned from the drop in {DROP_TIMEOUT:g} s; "
                "it may show a dialog"
            )
    finally:
        if not released:
            drag.cancel.set()  # Esc for the drag loop, before the button comes up
            drag.done.wait(CANCEL_TIMEOUT)
            if pressed:
                with contextlib.suppress(PilotError):
                    _press(*at, down=False)
    if drag.error:
        raise PilotError(drag.error)
    if drag.hresult is None:
        raise PilotError("the drag loop never ran")
    if drag.hresult not in (DRAGDROP_S_DROP, DRAGDROP_S_CANCEL):
        _check(drag.hresult, "the drag failed")
    effect = drag.effect if drag.hresult == DRAGDROP_S_DROP else 0
    return {"effect": effect_name(effect), "from": list(start)}
