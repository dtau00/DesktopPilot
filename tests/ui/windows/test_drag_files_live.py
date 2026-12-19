"""`drag-files` on a real desktop: an OS drag of files with the real pointer
lands on a window that takes dropped files.

The window comes from `window_helper.py drop` in a process of its own; it
prints the paths of every drop it gets. The command runs through the real
CLI (in this process) as `pilot desktop --live drag-files ...`. It moves the
real pointer, presses its button and brings the target to the front, so it
runs only with PILOT_TEST_ACTIVATE set, when no other agent drives the
desktop."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from typer.testing import CliRunner

pytestmark = [
    pytest.mark.ui,
    pytest.mark.windows("an OLE drag with SendInput onto a Win32 window"),
    pytest.mark.skipif(
        not os.environ.get("PILOT_TEST_ACTIVATE"),
        reason="moves the real pointer and activates its window "
        "(set PILOT_TEST_ACTIVATE=1 when no other agent drives the desktop)",
    ),
]

if sys.platform == "win32":
    import win32api
    import win32con
    import win32gui

    from desktoppilot.cli import build
    from desktoppilot.core import paths

HELPER = Path(__file__).with_name("window_helper.py")
WINDOW = "win:'pilot drop target'"
DROP_TIMEOUT = 15


@pytest.fixture
def target(tmp_path, monkeypatch):
    """The drop window's handle and a queue of the drops it reports."""
    monkeypatch.setattr(paths, "SESSION_DIR", tmp_path / "sessions")
    proc = subprocess.Popen(
        [sys.executable, str(HELPER), "drop"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    handle = 0
    drops: queue.Queue = queue.Queue()
    try:
        handle = json.loads(proc.stdout.readline())["main"]

        def read():
            for line in proc.stdout:
                drops.put(json.loads(line))

        threading.Thread(target=read, daemon=True).start()
        yield handle, drops
    finally:
        if handle and win32gui.IsWindow(handle):
            win32gui.PostMessage(handle, win32con.WM_CLOSE, 0, 0)
        if proc.poll() is None:
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)


@pytest.fixture
def files(tmp_path):
    folder = tmp_path / "drag me"
    folder.mkdir()
    made = [folder / "one.txt", folder / "zwei ä.txt", tmp_path / "three.txt"]
    for path in made:
        path.write_text(path.stem, encoding="utf-8")
    return made


def pilot(*args) -> dict:
    result = CliRunner().invoke(build([]), ["desktop", "--live", *args])
    payload = json.loads(result.stdout)
    assert result.exit_code == 0, payload
    return payload


def _inside(handle) -> tuple[int, int]:
    """A point in the left part of the window's client area."""
    left, top, right, bottom = win32gui.GetClientRect(handle)
    return win32gui.ClientToScreen(handle, (left + 40, (top + bottom) // 2))


def test_the_files_land_on_the_window_with_the_copy_effect(target, files):
    handle, drops = target
    via = "{},{}".format(*_inside(handle))
    payload = pilot(
        "drag-files", *map(str, files), "--to", WINDOW, "--via", via, "--hold-ms", "200"
    )
    drop = drops.get(timeout=DROP_TIMEOUT)
    assert [Path(p).resolve() for p in drop["dropped"]] == [f.resolve() for f in files]
    assert payload["effect"] == "copy"
    assert payload["files"] == len(files) and payload["input"] == "live"
    assert payload["via"] == [list(_inside(handle))]
    left, top, right, bottom = win32gui.GetWindowRect(handle)
    x, y = payload["to"]
    assert left <= x < right and top <= y < bottom
    assert drop["point"] == list(win32gui.ScreenToClient(handle, (x, y)))
    assert all(f.exists() for f in files)


def test_a_point_target_drops_there(target, files):
    handle, drops = target
    left, top, right, bottom = win32gui.GetWindowRect(handle)
    x, y = right - 40, (top + bottom) // 2
    payload = pilot("drag-files", str(files[0]), "--to", f"{x},{y}", "--steps", "4")
    drop = drops.get(timeout=DROP_TIMEOUT)
    assert drop["dropped"] == [str(files[0].resolve())]
    assert drop["point"] == list(win32gui.ScreenToClient(handle, (x, y)))
    assert payload["effect"] == "copy" and payload["to"] == [x, y] and payload["via"] == []


def test_effects_move_lets_the_window_choose_and_keeps_the_files(target, files):
    """With move allowed too, the effect is the window's choice (it answers
    copy); either way it moves no file on disk."""
    handle, drops = target
    payload = pilot("drag-files", str(files[0]), "--to", WINDOW, "--effects", "copy,move")
    drop = drops.get(timeout=DROP_TIMEOUT)
    assert drop["dropped"] == [str(files[0].resolve())]
    assert payload["allowed"] == ["copy", "move"]
    assert payload["effect"] in ("copy", "move")
    assert all(f.exists() for f in files)


def test_background_mode_refuses_and_moves_nothing(target, files):
    handle, drops = target
    before = win32api.GetCursorPos()
    result = CliRunner().invoke(
        build([]), ["desktop", "--no-live", "drag-files", str(files[0]), "--to", WINDOW]
    )
    assert result.exit_code == 1 and "--live" in json.loads(result.stdout)["message"]
    assert win32api.GetCursorPos() == before
    with pytest.raises(queue.Empty):
        drops.get(timeout=1)
