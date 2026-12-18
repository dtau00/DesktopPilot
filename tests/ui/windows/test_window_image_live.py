"""Window capture on a real desktop: a window under another window, and
partly or wholly off the screen, is printed with its own pixels.

The windows come from `window_helper.py` in a process of its own, shown and
placed without activation; this test moves no pointer, sends no key and takes
no focus. The helper closes them at the end, or by itself after its lifetime."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import ImageChops

pytestmark = [pytest.mark.ui, pytest.mark.windows("PrintWindow on Win32 windows")]

if sys.platform == "win32":
    import win32api
    import win32con
    import win32gui

    from desktoppilot.core import ui
    from desktoppilot.core.native import auto
    from desktoppilot.core.util import wait_until

HELPER = Path(__file__).with_name("window_helper.py")
BLOCK = (300, 100, 400, 160)
WHITE = (20, 100, 60, 140)


@pytest.fixture
def windows():
    proc = subprocess.Popen(
        [sys.executable, str(HELPER)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        text=True,
    )
    handles = {}
    try:
        handles = json.loads(proc.stdout.readline())
        yield handles
    finally:
        live = [hwnd for hwnd in handles.values() if win32gui.IsWindow(hwnd)]
        if live:
            win32gui.PostMessage(live[0], win32con.WM_CLOSE, 0, 0)
        if proc.poll() is None:
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)


def _screen_rect(hwnd, client_rect):
    left, top = win32gui.ClientToScreen(hwnd, client_rect[:2])
    right, bottom = win32gui.ClientToScreen(hwnd, client_rect[2:])
    return left, top, right, bottom


def _region(image, origin, screen_rect):
    left, top, right, bottom = screen_rect
    return image.crop((left - origin[0], top - origin[1], right - origin[0], bottom - origin[1]))


def _is_black(image):
    return all(high < 30 for _, high in image.getextrema())


def _is_white(image):
    return all(low > 240 for low, _ in image.getextrema())


def _has_red(image):
    red, green, blue = image.split()
    mask = ImageChops.multiply(
        red.point(lambda v: 255 if v > 200 else 0),
        ImageChops.multiply(
            green.point(lambda v: 255 if v < 80 else 0),
            blue.point(lambda v: 255 if v < 80 else 0),
        ),
    )
    return mask.getbbox() is not None


def test_window_image_prints_a_covered_window_partly_off_screen(windows):
    target, cover = windows["target"], windows["cover"]
    block = _screen_rect(target, BLOCK)
    centre = ((block[0] + block[2]) // 2, (block[1] + block[3]) // 2)
    wait_until(
        lambda: win32gui.WindowFromPoint(centre) == cover,
        timeout=5,
        what="the red cover on top of the block",
    )
    assert win32gui.GetWindowRect(target)[0] < win32api.GetSystemMetrics(win32con.SM_XVIRTUALSCREEN)
    control = auto.ControlFromHandle(target)
    left, top, width, height = ui.capture_origin(control)

    white = _screen_rect(target, WHITE)

    def printed():
        # A window not yet painted prints all black: wait for the white too.
        image, origin = ui.window_image(control)
        drawn = _is_black(_region(image, origin, block)) and _is_white(
            _region(image, origin, white)
        )
        return (image, origin) if drawn else None

    image, origin = wait_until(printed, timeout=5, what="the drawn window in the print")
    assert image.size == (width, height)
    assert origin == (left, top)
    client = _screen_rect(target, win32gui.GetClientRect(target))
    assert not _has_red(_region(image, origin, client))
    assert win32gui.GetForegroundWindow() not in windows.values()


def test_window_image_prints_a_window_wholly_off_screen(windows):
    off = windows["off"]
    assert win32gui.GetWindowRect(off)[2] < win32api.GetSystemMetrics(win32con.SM_XVIRTUALSCREEN)
    control = auto.ControlFromHandle(off)
    left, top, width, height = ui.capture_origin(control)

    block, white = _screen_rect(off, BLOCK), _screen_rect(off, WHITE)

    def printed():
        # A window not yet painted prints all black: wait for the white too.
        image, origin = ui.window_image(control)
        drawn = _is_black(_region(image, origin, block)) and _is_white(
            _region(image, origin, white)
        )
        return (image, origin) if drawn else None

    image, origin = wait_until(printed, timeout=5, what="the drawn window in the print")
    assert image.size == (width, height)
    assert origin == (left, top)
