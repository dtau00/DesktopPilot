"""Background mode on a real desktop: each command that has a background route
leaves the user's pointer and foreground window where they were.

The window comes from `window_helper.py controls` in a process of its own,
shown without activation. Each command runs through the real CLI (in this
process) as `pilot desktop --no-live ...`, so its real JSON is checked; the
recording runs through `recording.start`/`stop` against the helper's window,
since `pilot desktop` has no window of its own to record.

The pointer and the foreground are read before and after each command: if
the user moves the pointer or switches windows meanwhile, a test fails."""

from __future__ import annotations

import contextlib
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

pytestmark = [pytest.mark.ui, pytest.mark.windows("UI Automation on Win32 controls")]

if sys.platform == "win32":
    import pywintypes
    import win32api
    import win32con
    import win32gui

    from desktoppilot.cli import build
    from desktoppilot.core import paths, recording, ui
    from desktoppilot.core.errors import PilotError
    from desktoppilot.core.native import auto
    from desktoppilot.core.profiles import Profile
    from desktoppilot.core.registry import AppContext, Registry
    from desktoppilot.core.util import wait_until

HELPER = Path(__file__).with_name("window_helper.py")
WINDOW = "win:'pilot safety target'"
BUTTON = WINDOW + "//Button[name='Go']"
EDIT = WINDOW + "//Edit[id='103']"
LIST = WINDOW + "//List[id='104']"


@pytest.fixture
def window(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "SESSION_DIR", tmp_path / "sessions")
    proc = subprocess.Popen(
        [sys.executable, str(HELPER), "controls"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        text=True,
    )
    handles = {}
    try:
        handles = json.loads(proc.stdout.readline())
        _painted(handles["main"])
        yield handles
    finally:
        if handles and win32gui.IsWindow(handles["main"]):
            win32gui.PostMessage(handles["main"], win32con.WM_CLOSE, 0, 0)
        if proc.poll() is None:
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)


def _painted(hwnd):
    """A window not yet painted prints all black: wait until it prints."""
    control = auto.ControlFromHandle(hwnd)

    def printed():
        try:
            return ui.window_image(control) is not None
        except PilotError:
            return False

    wait_until(printed, timeout=5, what="the drawn window")


def _value(hwnd) -> str:
    """An edit's text as the app holds it; GetWindowText of another process's
    edit returns its caption at creation."""
    return auto.ControlFromHandle(hwnd).GetValuePattern().Value


def _user_state():
    return tuple(win32api.GetCursorPos()), win32gui.GetForegroundWindow()


def pilot(*args) -> dict:
    """Run `pilot desktop --no-live ARGS` and return its JSON; it must succeed
    and leave the pointer and the foreground window as they were."""
    before = _user_state()
    result = CliRunner().invoke(build([]), ["desktop", "--no-live", *args])
    after = _user_state()
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert after == before, f"{args[:2]} moved the pointer or the foreground: {payload}"
    assert "warning" not in payload
    return payload


def test_shot_prints_the_window(window, tmp_path):
    out = tmp_path / "shot.png"
    payload = pilot("shot", str(out), "--selector", WINDOW)
    assert payload["capture"] == "window" and payload["occluded"] is False
    assert out.exists()


def test_click_invokes_the_button(window):
    payload = pilot("ui", "click", BUTTON)
    assert payload["input"] == "background" and payload["via"] == "Invoke"
    wait_until(
        lambda: win32gui.GetWindowText(window["label"]) == "clicked",
        timeout=5,
        what="the label the button writes",
    )


def test_type_sets_the_value(window):
    payload = pilot("ui", "type", " typed", "--into", EDIT)
    assert payload["input"] == "background" and payload["via"] == "Value"
    assert payload["verified"] is True
    assert _value(window["edit"]) == "start typed"


def test_set_value_writes_through_the_pattern(window):
    payload = pilot("ui", "set-value", EDIT, "set by value")
    # set-value only ever uses the Value pattern, so its JSON has no `input`.
    assert payload["verified"] is True and "input" not in payload
    assert _value(window["edit"]) == "set by value"


def test_select_picks_a_list_item(window):
    payload = pilot("ui", "select", LIST, "--item", "item 3")
    assert payload["selected"] == "item 3" and payload["via"] in ("Invoke", "SelectionItem")
    assert win32gui.SendMessage(window["list"], win32con.LB_GETCURSEL, 0, 0) == 2


def test_scroll_moves_the_list(window):
    payload = pilot("ui", "scroll", LIST, "--vertical", "100")
    assert payload["vertical_percent"] == pytest.approx(100, abs=1)
    assert win32gui.SendMessage(window["list"], win32con.LB_GETTOPINDEX, 0, 0) > 0


def test_read_takes_the_value(window):
    payload = pilot("ui", "read", EDIT)
    # A plain read is a UIA property read: it has no real-input route at all.
    assert payload["text"] == "start" and payload["via"] == "uia" and "input" not in payload


def test_read_copy_takes_the_pattern_not_the_clipboard(window):
    payload = pilot("ui", "read", EDIT, "--copy")
    assert payload["text"] == "start" and payload["via"] == "uia"
    assert payload["input"] == "background"


def test_record_copies_the_window(window, tmp_path, monkeypatch):
    control = auto.ControlFromHandle(window["main"])
    monkeypatch.setattr(recording, "_main_window", lambda ctx: control)
    profile = Profile(name="safetylive", exe=["python.exe"])
    ctx = AppContext(name="safetylive", profile=profile, registry=Registry(), live=False)
    before = _user_state()

    started = recording.start(ctx, out=str(tmp_path / "window.mp4"), fps=15)
    try:
        time.sleep(1)
    finally:
        stopped = recording.stop(ctx)

    assert _user_state() == before
    # The recording JSON names its capture, not `input`: wgc is the background route.
    assert started["capture"] == "wgc" and started["minimized_windows"] == []
    assert "warning" not in started and "warning" not in stopped
    assert stopped["exit_code"] == 0 and stopped["video"]["frames"] > 0


def test_hover_falls_back_to_the_pointer_with_a_warning(window):
    """Hover has no background route: it takes the pointer and the
    foreground, says so, and is put back afterwards."""
    pointer, foreground = _user_state()
    try:
        result = CliRunner().invoke(build([]), ["desktop", "--no-live", "ui", "hover", BUTTON])
    finally:
        win32api.SetCursorPos(pointer)
        # Windows may refuse; the helper window closes anyway.
        with contextlib.suppress(pywintypes.error):
            win32gui.SetForegroundWindow(foreground)
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert payload["input"] == "live"
    assert "ui hover" in payload["warning"] and "--live" in payload["warning"]
