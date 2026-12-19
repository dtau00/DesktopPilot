"""The Windows 11 taskbar's app buttons, read over UI Automation, and a click
on one with the real pointer to bring its window to the front.

Each running or pinned app has one button (class
`Taskbar.TaskListButtonAutomationPeer`) under `Shell_TrayWnd`. Its name is
the app's name plus, on an English system, " pinned" or " - N running
window(s)"; its AutomationId is "Appid: <AppUserModelID or path>". The
Windows 10 taskbar has no such buttons: it reads as no buttons.
"""

from __future__ import annotations

import re
import sys
import time

from . import winstate
from .errors import Ambiguous, PilotError, Timeout
from .native import auto
from .util import wait_until

BUTTON_CLASS = "Taskbar.TaskListButtonAutomationPeer"
TRAY_CLASS = "Shell_TrayWnd"
_RUNNING = re.compile(r"^(?P<app>.*?) - (?P<n>\d+) running windows?$")
_PINNED = " pinned"
_APPID = "Appid: "


def ensure_supported() -> None:
    if sys.platform != "win32":
        raise PilotError("the taskbar is Windows only")


def parse_button(name: str, automation_id: str, rect: tuple[int, int, int, int]) -> dict:
    """One button as JSON. `running` is the window count, 0 for a pinned app
    that does not run, None when the name is in a form this does not know
    (another language)."""
    pinned = name.endswith(_PINNED)
    base = name[: -len(_PINNED)] if pinned else name
    found = _RUNNING.match(base)
    if found:
        app, running = found["app"], int(found["n"])
    elif pinned:
        app, running = base, 0
    else:
        app, running = name, None
    appid = automation_id[len(_APPID) :] if automation_id.startswith(_APPID) else automation_id
    left, top, right, bottom = rect
    return {
        "name": name,
        "app": app,
        "appid": appid,
        "running": running,
        "rect": [left, top, right - left, bottom - top],
    }


def _read_buttons() -> list[dict]:
    tray = auto.PaneControl(searchDepth=1, ClassName=TRAY_CLASS)
    if not tray.Exists(1):
        raise PilotError("no taskbar (Shell_TrayWnd) on this desktop")
    found = []
    for control, _depth in auto.WalkControl(tray, maxDepth=6):
        if control.ClassName != BUTTON_CLASS:
            continue
        r = control.BoundingRectangle
        found.append(
            parse_button(
                control.Name or "", control.AutomationId or "", (r.left, r.top, r.right, r.bottom)
            )
        )
    return found


def _click(x: int, y: int) -> None:
    from . import input as real_input

    real_input.click_point(x, y)


# Replaced in tests.
read_buttons = _read_buttons
click = _click


def buttons() -> list[dict]:
    ensure_supported()
    return read_buttons()


def find(query: str, items: list[dict]) -> dict:
    """The one button whose app name is `query` (case ignored); else the one
    whose app name or appid contains it. None or several fail."""
    key = query.strip().lower()
    if not key:
        raise PilotError("name the app: part of its taskbar name or appid")
    exact = [b for b in items if b["app"].lower() == key]
    hits = exact or [b for b in items if key in b["app"].lower() or key in b["appid"].lower()]
    if not hits:
        known = ", ".join(b["app"] for b in items) or "none"
        raise PilotError(f"no taskbar button matches {query!r}; buttons: {known}")
    if len(hits) > 1:
        error = Ambiguous(f"{len(hits)} taskbar buttons match {query!r}: name one exactly")
        error.details = {"buttons": hits}
        raise error
    return hits[0]


def check_clickable(button: dict) -> None:
    """A click activates a window only on a button with one running window:
    on a pinned app it starts the app, on a group it opens the thumbnails."""
    if button["running"] == 0:
        raise PilotError(f"{button['app']} is pinned but not running: a click would start it")
    if button["running"] is not None and button["running"] > 1:
        raise PilotError(
            f"{button['app']} has {button['running']} windows: a click opens the thumbnails, "
            "not a window; use `window move --state normal` on the window instead"
        )


def activate(query: str, *, timeout: float, interval: float = 0.05) -> dict:
    """Click the app's button with the real pointer, then wait until a window
    that is not minimized is in the foreground: another one than before, or
    the one before when it was minimized (a minimized window can keep the
    foreground, and the click restores it). Returns button, before
    (hwnd), foreground (as `window info`), waited_s; a timeout carries the
    same keys in its details."""
    ensure_supported()
    button = find(query, read_buttons())
    check_clickable(button)
    n = winstate.native()
    before = n.foreground()
    was_minimized = bool(before) and n.is_window(before) and n.minimized(before)
    x, y, w, h = button["rect"]
    started = time.monotonic()
    click(x + w // 2, y + h // 2)
    now: list[int] = [before]

    def moved() -> bool:
        now[0] = n.foreground()
        if not now[0] or not n.is_window(now[0]) or n.minimized(now[0]):
            return False
        return (now[0] != before or was_minimized) and n.class_name(now[0]) != TRAY_CLASS

    def result() -> dict:
        return {
            "button": button,
            "before": before,
            "foreground": winstate.describe(now[0]) if now[0] and n.is_window(now[0]) else None,
            "waited_s": round(time.monotonic() - started, 3),
        }

    try:
        wait_until(
            moved, timeout=timeout, interval=interval, what=f"{button['app']} to come to the front"
        )
    except Timeout as exc:
        exc.details = result()
        raise
    return result()
