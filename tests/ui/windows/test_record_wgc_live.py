"""Background recording on a real desktop: `record start` copies a window
under another window from its own pixels, through Windows.Graphics.Capture.

The windows come from `window_helper.py` in a process of its own, shown and
placed without activation. The test points `record start` at the helper's
target window in place of an app's main window; the rest (the supervisor,
the capture, ffmpeg on a pipe, `record stop`) is the real path."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
from PIL import Image
from test_window_image_live import BLOCK, WHITE, _has_red, _is_white, _region, _screen_rect

pytestmark = [pytest.mark.ui, pytest.mark.windows("Windows.Graphics.Capture of a Win32 window")]

if sys.platform == "win32":
    import win32gui

    from desktoppilot.core import paths, recording, ui
    from desktoppilot.core.native import auto
    from desktoppilot.core.profiles import Profile
    from desktoppilot.core.registry import AppContext, Registry
    from desktoppilot.core.util import wait_until

HELPER = Path(__file__).with_name("window_helper.py")
SECONDS = 2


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
        import win32con

        live = [hwnd for hwnd in handles.values() if win32gui.IsWindow(hwnd)]
        if live:
            win32gui.PostMessage(live[0], win32con.WM_CLOSE, 0, 0)
        if proc.poll() is None:
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)


def _painted(control, hwnd):
    """A window not yet painted prints all black: wait for its white."""
    white = _screen_rect(hwnd, WHITE)

    def drawn():
        image, origin = ui.window_image(control)
        return _is_white(_region(image, origin, white))

    wait_until(drawn, timeout=5, what="the drawn window")


def _last_frame(video: Path, png: Path) -> Image.Image:
    ffmpeg = str(recording.find_ffmpeg())
    subprocess.run(
        [ffmpeg, "-v", "error", "-y", "-sseof", "-0.5", "-i", str(video), "-frames:v", "1"]
        + [str(png)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=60,
    )
    return Image.open(png).convert("RGB")


def test_record_start_in_background_copies_a_covered_window(windows, tmp_path, monkeypatch):
    target, cover = windows["target"], windows["cover"]
    block = _screen_rect(target, BLOCK)
    centre = ((block[0] + block[2]) // 2, (block[1] + block[3]) // 2)
    wait_until(
        lambda: win32gui.WindowFromPoint(centre) == cover,
        timeout=5,
        what="the red cover on top of the block",
    )
    control = auto.ControlFromHandle(target)
    _painted(control, target)
    monkeypatch.setattr(paths, "SESSION_DIR", tmp_path / "sessions")
    monkeypatch.setattr(recording, "_main_window", lambda ctx: control)
    profile = Profile(name="wgclive", exe=["python.exe"])
    ctx = AppContext(name="wgclive", profile=profile, registry=Registry(), live=False)
    foreground = win32gui.GetForegroundWindow()
    out = tmp_path / "window.mp4"

    started = recording.start(ctx, out=str(out), fps=30)
    try:
        assert started["capture"] == "wgc" and started["covering"] is None
        assert started["minimized_windows"] == []
        assert recording.status(ctx)["capture"] == "wgc"
        time.sleep(SECONDS)
    finally:
        stopped = recording.stop(ctx)

    print(json.dumps(stopped, indent=2))
    width, height = started["target"]["width"], started["target"]["height"]
    assert (width, height) == tuple(ui.capture_origin(control)[2:]), "the window's frame size"
    assert stopped["exit_code"] == 0 and "warning" not in stopped
    assert stopped["capture"] == "wgc"
    video = stopped["video"]
    assert (video["width"], video["height"]) == (width // 2 * 2, height // 2 * 2)
    assert video["codec"] == "h264" and video["fps"] == 30
    assert video["frames"] >= SECONDS * 30 * 0.8
    assert stopped["duration_s"] >= SECONDS * 0.8
    frame = _last_frame(out, tmp_path / "last.png")
    assert frame.size == (video["width"], video["height"])
    assert not _has_red(frame)
    assert frame.getextrema()[0][0] < 30, "the black block is in the frame"
    assert win32gui.GetForegroundWindow() == foreground
