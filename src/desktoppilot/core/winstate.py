"""`window`: what Win32 and DWM say about one window, read only.

Windows only; it imports anywhere. Every native call goes through one
`Native` object (`native()`), so a test replaces it whole. Z order is the
order of EnumWindows: 0 is the top-level window on top.
"""

from __future__ import annotations

import ctypes
import re
import time
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path

from . import integrity
from .errors import PilotError, Timeout
from .native import WINDOWS
from .util import wait_until

UNSUPPORTED = (
    "window is Windows only: it reads Win32 and DWM state (cloaking, extended "
    "styles, z order), which has no X11 counterpart here"
)

GWL_STYLE = -16
GWL_EXSTYLE = -20
WS_CHILD = 0x40000000
WS_POPUP = 0x80000000
WS_EX_TOPMOST = 0x00000008
DWMWA_CLOAKED = 14
GA_PARENT = 1
GA_ROOT = 2
GA_ROOTOWNER = 3
GW_OWNER = 4
SW_SHOWMINNOACTIVE = 7
SW_MAXIMIZE = 3
SW_RESTORE = 9
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
# The desktop itself is never "the window on top" at a point.
DESKTOP_CLASSES = ("Progman", "WorkerW")

CONDITIONS = (
    "visible",
    "hidden",
    "cloaked",
    "uncloaked",
    "shown",
    "foreground",
    "background",
    "topmost",
    "not-topmost",
    "minimized",
    "maximized",
    "normal",
    "gone",
)
STATES = ("maximized", "minimized", "normal")


def ensure_supported() -> None:
    if not WINDOWS:
        raise PilotError(UNSUPPORTED)


class _Rect(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _Point(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class Native:
    """The Win32 calls `window` makes, one method each."""

    def __init__(self) -> None:
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.dwmapi = ctypes.WinDLL("dwmapi")
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        u = self.user32
        hwnd = wintypes.HWND
        for name in ("IsWindow", "IsWindowVisible", "IsIconic", "IsZoomed", "IsWindowEnabled"):
            getattr(u, name).argtypes = [hwnd]
        u.GetForegroundWindow.restype = hwnd
        u.GetAncestor.restype = hwnd
        u.GetAncestor.argtypes = [hwnd, wintypes.UINT]
        u.GetWindow.restype = hwnd
        u.GetWindow.argtypes = [hwnd, wintypes.UINT]
        u.GetWindowLongW.restype = ctypes.c_long
        u.GetWindowLongW.argtypes = [hwnd, ctypes.c_int]
        u.GetWindowRect.argtypes = [hwnd, ctypes.POINTER(_Rect)]
        u.GetClassNameW.argtypes = [hwnd, wintypes.LPWSTR, ctypes.c_int]
        u.GetWindowTextW.argtypes = [hwnd, wintypes.LPWSTR, ctypes.c_int]
        u.GetWindowTextLengthW.argtypes = [hwnd]
        u.GetWindowThreadProcessId.argtypes = [hwnd, ctypes.POINTER(wintypes.DWORD)]
        u.WindowFromPoint.restype = hwnd
        u.WindowFromPoint.argtypes = [_Point]
        u.ShowWindow.argtypes = [hwnd, ctypes.c_int]
        u.SetWindowPos.argtypes = [hwnd, hwnd] + [ctypes.c_int] * 4 + [wintypes.UINT]
        self.dwmapi.DwmGetWindowAttribute.argtypes = [
            hwnd,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        k = self.kernel32
        k.OpenProcess.restype = wintypes.HANDLE
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]

    def top_level(self) -> list[int]:
        found: list[int] = []
        proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        callback = proto(lambda h, _: found.append(h or 0) or True)
        self.user32.EnumWindows(callback, 0)
        return found

    def is_window(self, h: int) -> bool:
        return bool(self.user32.IsWindow(h))

    def visible(self, h: int) -> bool:
        return bool(self.user32.IsWindowVisible(h))

    def minimized(self, h: int) -> bool:
        return bool(self.user32.IsIconic(h))

    def maximized(self, h: int) -> bool:
        return bool(self.user32.IsZoomed(h))

    def enabled(self, h: int) -> bool:
        return bool(self.user32.IsWindowEnabled(h))

    def style(self, h: int) -> int:
        return self.user32.GetWindowLongW(h, GWL_STYLE) & 0xFFFFFFFF

    def ex_style(self, h: int) -> int:
        return self.user32.GetWindowLongW(h, GWL_EXSTYLE) & 0xFFFFFFFF

    def cloaked(self, h: int) -> int:
        value = wintypes.DWORD()
        hr = self.dwmapi.DwmGetWindowAttribute(
            h, DWMWA_CLOAKED, ctypes.byref(value), ctypes.sizeof(value)
        )
        return value.value if hr == 0 else 0

    def rect(self, h: int) -> list[int]:
        r = _Rect()
        self.user32.GetWindowRect(h, ctypes.byref(r))
        return [r.left, r.top, r.right, r.bottom]

    def class_name(self, h: int) -> str:
        buffer = ctypes.create_unicode_buffer(256)
        self.user32.GetClassNameW(h, buffer, 256)
        return buffer.value

    def title(self, h: int) -> str:
        size = self.user32.GetWindowTextLengthW(h) + 1
        buffer = ctypes.create_unicode_buffer(max(size, 1))
        self.user32.GetWindowTextW(h, buffer, size)
        return buffer.value

    def pid(self, h: int) -> int:
        pid = wintypes.DWORD()
        self.user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
        return pid.value

    def ancestor(self, h: int, flag: int) -> int:
        return self.user32.GetAncestor(h, flag) or 0

    def owner(self, h: int) -> int:
        return self.user32.GetWindow(h, GW_OWNER) or 0

    def foreground(self) -> int:
        return self.user32.GetForegroundWindow() or 0

    def at_point(self, x: int, y: int) -> int:
        return self.user32.WindowFromPoint(_Point(x, y)) or 0

    def process_image(self, pid: int) -> str | None:
        handle = self.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            size = wintypes.DWORD(1024)
            buffer = ctypes.create_unicode_buffer(size.value)
            if not self.kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                return None
            return Path(buffer.value).name
        finally:
            self.kernel32.CloseHandle(handle)

    def integrity(self, pid: int) -> str | None:
        return integrity.level(pid)

    def show(self, h: int, command: int) -> None:
        self.user32.ShowWindow(h, command)

    def place(self, h: int, x: int, y: int, width: int, height: int, flags: int) -> bool:
        return bool(self.user32.SetWindowPos(h, 0, x, y, width, height, flags))


_native: Native | None = None


def native() -> Native:
    global _native
    if _native is None:
        _native = Native()
    return _native


def kind(style: int) -> str:
    if style & WS_CHILD:
        return "child"
    if style & WS_POPUP:
        return "popup"
    return "overlapped"


def is_shown(n: Native, h: int) -> bool:
    """On screen as a user sees it: visible, not cloaked, not minimized."""
    return n.visible(h) and not n.cloaked(h) and not n.minimized(h)


def describe(hwnd: int, *, order: list[int] | None = None) -> dict:
    """The window's state. `order` is the EnumWindows list, when the caller has it."""
    n = native()
    if not n.is_window(hwnd):
        raise PilotError(f"no window {hwnd}")
    order = n.top_level() if order is None else order
    root = n.ancestor(hwnd, GA_ROOT) or hwnd
    style = n.style(hwnd)
    pid = n.pid(hwnd)
    shown = [h for h in order if is_shown(n, h)]
    window_kind = kind(style)
    return {
        "hwnd": hwnd,
        "class": n.class_name(hwnd),
        "title": n.title(hwnd),
        "pid": pid,
        "process": n.process_image(pid),
        "integrity": n.integrity(pid),
        "visible": n.visible(hwnd),
        "cloaked": n.cloaked(root),
        "topmost": bool(n.ex_style(root) & WS_EX_TOPMOST),
        "minimized": n.minimized(root),
        "maximized": n.maximized(root),
        "enabled": n.enabled(hwnd),
        "rect": n.rect(hwnd),
        "kind": window_kind,
        "parent": n.ancestor(hwnd, GA_PARENT) if window_kind == "child" else None,
        "root": root,
        "owner": n.owner(root) or None,
        "root_owner": n.ancestor(root, GA_ROOTOWNER) or None,
        "z": order.index(root) if root in order else None,
        "z_shown": shown.index(root) if root in shown else None,
        "foreground": root == n.foreground(),
    }


def parse_point(text: str) -> tuple[int, int]:
    match = re.fullmatch(r"\s*(-?\d+)\s*,\s*(-?\d+)\s*", text or "")
    if not match:
        raise PilotError(f"a point is 'X,Y' screen coordinates; got {text!r}")
    return int(match.group(1)), int(match.group(2))


def parse_rect(text: str) -> tuple[int, int, int, int]:
    match = re.fullmatch(r"\s*(-?\d+)\s*,\s*(-?\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*", text or "")
    if not match:
        raise PilotError(f"--rect is 'X,Y,W,H' in screen pixels; got {text!r}")
    x, y, width, height = (int(g) for g in match.groups())
    if width == 0 or height == 0:
        raise PilotError(f"--rect needs a width and a height above 0; got {text!r}")
    return x, y, width, height


def top_at(x: int, y: int, order: list[int] | None = None) -> int:
    """The top-level window a user sees at the point: the first shown window
    in z order whose rect holds it, the desktop left out; 0 for none."""
    n = native()
    for h in n.top_level() if order is None else order:
        if not is_shown(n, h) or n.class_name(h) in DESKTOP_CLASSES:
            continue
        left, top, right, bottom = n.rect(h)
        if left <= x < right and top <= y < bottom:
            return h
    return 0


def at_point(x: int, y: int) -> dict:
    """The window on top at a point, and the deepest window there."""
    n = native()
    order = n.top_level()
    top = top_at(x, y, order)
    deepest = n.at_point(x, y)
    return {
        "point": [x, y],
        "window": describe(top, order=order) if top else None,
        "deepest": None
        if not deepest
        else {"hwnd": deepest, "class": n.class_name(deepest), "title": n.title(deepest)},
    }


def matches(
    n: Native,
    h: int,
    *,
    pids: set[int] | None,
    process: str | None,
    cls: str | None,
    title: str | None,
) -> bool:
    if pids is not None and n.pid(h) not in pids:
        return False
    if cls is not None and n.class_name(h).casefold() != cls.casefold():
        return False
    if title is not None and title.casefold() not in n.title(h).casefold():
        return False
    if process is not None:
        image = n.process_image(n.pid(h)) or ""
        wanted = process.casefold()
        if image.casefold() not in (wanted, wanted + ".exe"):
            return False
    return True


def listing(
    *,
    pids: set[int] | None = None,
    process: str | None = None,
    cls: str | None = None,
    title: str | None = None,
    hidden: bool = False,
) -> list[dict]:
    """Top-level windows in z order (top first): shown ones only, unless `hidden`."""
    n = native()
    order = n.top_level()
    return [
        describe(h, order=order)
        for h in order
        if (hidden or is_shown(n, h))
        and matches(n, h, pids=pids, process=process, cls=cls, title=title)
    ]


def first(
    *,
    pids: set[int] | None = None,
    process: str | None = None,
    cls: str | None = None,
    title: str | None = None,
) -> int:
    """The topmost shown top-level window that matches; 0 for none."""
    n = native()
    for h in n.top_level():
        if is_shown(n, h) and matches(n, h, pids=pids, process=process, cls=cls, title=title):
            return h
    return 0


def holds(state: dict | None, condition: str) -> bool:
    """Whether a `describe` result (None: the window is gone) meets the condition."""
    if condition == "gone":
        return state is None
    if state is None:
        return False
    shown = state["visible"] and not state["cloaked"] and not state["minimized"]
    return {
        "visible": state["visible"],
        "hidden": not state["visible"],
        "cloaked": bool(state["cloaked"]),
        "uncloaked": not state["cloaked"],
        "shown": shown,
        "foreground": state["foreground"],
        "background": not state["foreground"],
        "topmost": state["topmost"],
        "not-topmost": not state["topmost"],
        "minimized": state["minimized"],
        "maximized": state["maximized"],
        "normal": not state["minimized"] and not state["maximized"],
    }[condition]


def check_condition(condition: str) -> None:
    if condition not in CONDITIONS:
        raise PilotError(f"--until is one of {', '.join(CONDITIONS)}; got {condition!r}")


def root_z(hwnd: int, order: list[int]) -> int | None:
    """The z of the window's top-level window in `order`; None when it is gone."""
    n = native()
    if not n.is_window(hwnd):
        return None
    root = n.ancestor(hwnd, GA_ROOT) or hwnd
    return order.index(root) if root in order else None


def wait_for(
    hwnd: int,
    conditions: str | list[str],
    *,
    timeout: float,
    interval: float = 0.05,
    above: int | None = None,
    below: int | None = None,
) -> dict:
    """Poll until the window meets every condition, and is above or below
    the other window when one is given. Returns its state (null when it is
    gone), until, waited_s, and `other` (hwnd, z) with above or below. A
    timeout raises Timeout with that same JSON, the last look, in `details`."""
    until = [conditions] if isinstance(conditions, str) else list(conditions)
    if not until and above is None and below is None:
        raise PilotError("give --until, --above or --below")
    for condition in until:
        check_condition(condition)
    if above is not None and below is not None:
        raise PilotError("give --above or --below, not both")
    other = above if above is not None else below
    if other is not None and not native().is_window(other):
        raise PilotError(f"no window {other}")
    started = time.monotonic()
    result: dict = {}

    def look() -> bool:
        n = native()
        order = n.top_level()
        state = describe(hwnd, order=order) if n.is_window(hwnd) else None
        result.clear()
        result.update(window=state, until=until)
        met = all(holds(state, condition) for condition in until)
        if other is not None:
            theirs = root_z(other, order)
            result["other"] = {"hwnd": other, "z": theirs}
            mine = None if state is None else state["z"]
            if mine is None or theirs is None:
                met = False
            else:
                met = met and (mine < theirs if above is not None else mine > theirs)
        return met

    relation = f" above {above}" if above is not None else f" below {below}" if below else ""
    what = f"window {hwnd} to be {', '.join(until) or 'placed'}{relation}"
    try:
        wait_until(look, timeout=timeout, interval=interval, what=what)
    except Timeout as exc:
        exc.details = result | {"waited_s": round(time.monotonic() - started, 3)}
        raise
    return result | {"waited_s": round(time.monotonic() - started, 3)}


def move(hwnd: int, rect: tuple[int, int, int, int] | None, state: str | None) -> bool:
    """Set the window's state, then its rect; never activates for a rect or
    `minimized`. Returns whether the step took the foreground (maximized,
    normal: ShowWindow activates for both)."""
    n = native()
    if not n.is_window(hwnd):
        raise PilotError(f"no window {hwnd}")
    if state is not None and state not in STATES:
        raise PilotError(f"--state is one of {', '.join(STATES)}; got {state!r}")
    if rect is None and state is None:
        raise PilotError("give --rect, --state, or both")
    took_foreground = False
    if state == "minimized":
        n.show(hwnd, SW_SHOWMINNOACTIVE)
    elif state == "maximized":
        n.show(hwnd, SW_MAXIMIZE)
        took_foreground = True
    elif state == "normal":
        n.show(hwnd, SW_RESTORE)
        took_foreground = True
    if rect is not None and not n.place(hwnd, *rect, SWP_NOZORDER | SWP_NOACTIVATE):
        raise PilotError(f"cannot move window {hwnd} (error {ctypes.get_last_error()})")
    return took_foreground


def resolve(
    *,
    hwnd: int | None,
    foreground: bool,
    at: str | None,
    cls: str | None,
    title: str | None,
    selector_hwnd: Callable[[], int] | None,
    selector_given: bool = False,
) -> int:
    """The one window a command names. Exactly one way to name it, else the
    selector (`selector_hwnd`, which may be the app's main window)."""
    given = [
        selector_given,
        hwnd is not None,
        foreground,
        at is not None,
        cls is not None or title is not None,
    ]
    if sum(given) > 1:
        raise PilotError(
            "name the window one way: SELECTOR, --hwnd, --foreground, --at or --class/--title"
        )
    n = native()
    if hwnd is not None:
        if not n.is_window(hwnd):
            raise PilotError(f"no window {hwnd}")
        return hwnd
    if foreground:
        found = n.foreground()
        if not found:
            raise PilotError("no foreground window now")
        return found
    if at is not None:
        found = top_at(*parse_point(at))
        if not found:
            raise PilotError(f"no window at {at}")
        return found
    if cls is not None or title is not None:
        found = first(cls=cls, title=title)
        if not found:
            raise PilotError(f"no shown window with class {cls!r} and title {title!r}")
        return found
    if selector_hwnd is None:
        raise PilotError("name a window: SELECTOR, --hwnd, --foreground, --at or --class/--title")
    return selector_hwnd()
