"""The recording state files as tools outside DesktopPilot see them.

A tool that does not import DesktopPilot (a desktop lock that stops the
recordings of the agent it takes the desktop from) finds a recording by
these names and keys alone, and stops it by touching the stop file. A
rename here breaks that tool with no error, so these tests pin the format.
No ffmpeg runs: a small Python child stands in for it on stdin.
"""

from __future__ import annotations

import importlib.util
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path

import pytest

from desktoppilot.core import native, paths, recording
from desktoppilot.core.registry import AppContext, Registry
from desktoppilot.core.util import wait_until

# An outside tool reads this format without importing DesktopPilot: keep it stable.
STATE_NAME = "{app}.recording.json"
STOP_SUFFIX = ".stop"
SCREEN = {"kind": "screen", "rect": [0, 0, 640, 480]}

# Stands in for ffmpeg: ends 0 when it reads `q`, 3 when stdin closes without it.
FAKE_FFMPEG = "import sys; sys.exit(0 if sys.stdin.readline().strip() == 'q' else 3)"


@pytest.fixture(autouse=True)
def session_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "SESSION_DIR", tmp_path / "sessions")
    return tmp_path / "sessions"


def fresh_paths(monkeypatch, *, windows: bool):
    """paths.py run again as on Windows or as on Linux, with the environment
    the test set; not put in sys.modules, so the real module stays."""
    monkeypatch.setattr(native, "WINDOWS", windows)
    spec = importlib.util.spec_from_file_location(paths.__name__, paths.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def outside_stop(state: Path) -> None:
    """What the outside tool does: create `<state>.stop` by its name."""
    with open(str(state) + STOP_SUFFIX, "a", encoding="utf-8"):
        pass


# ------------------------------------------------------------------ names


def test_outside_tools_find_the_state_file_by_app_name(session_dir):
    path = recording.state_file("word")
    assert path == session_dir / STATE_NAME.format(app="word")
    assert recording.stop_file(path) == session_dir / ("word.recording.json" + STOP_SUFFIX)


def test_outside_tools_find_the_sessions_folder_under_localappdata_on_windows(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    sessions = fresh_paths(monkeypatch, windows=True).SESSION_DIR
    assert sessions == tmp_path / "Local" / "desktoppilot" / "sessions"


@pytest.mark.parametrize("xdg", [None, "", "relative/state"], ids=["unset", "empty", "relative"])
def test_outside_tools_find_the_sessions_folder_in_local_state_on_linux(xdg, monkeypatch):
    if xdg is None:
        monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    else:
        monkeypatch.setenv("XDG_STATE_HOME", xdg)
    sessions = fresh_paths(monkeypatch, windows=False).SESSION_DIR
    assert sessions == Path.home() / ".local" / "state" / "desktoppilot" / "sessions"


def test_outside_tools_find_the_sessions_folder_in_xdg_state_home_on_linux(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    sessions = fresh_paths(monkeypatch, windows=False).SESSION_DIR
    assert sessions == tmp_path / "state" / "desktoppilot" / "sessions"


# ------------------------------------------------------------------- keys


class SnapshotSupervisor:
    """Stands in for the detached supervisor: keeps the state file as `start`
    left it, then does what the real one does when ffmpeg runs."""

    requested: dict | None = None

    def __init__(self, argv, **kwargs):
        path = Path(argv[-1])
        state = recording.read_state(path)
        SnapshotSupervisor.requested = json.loads(path.read_text(encoding="utf-8"))
        Path(state["path"]).write_bytes(b"mp4")
        recording.write_state(path, state | {"pid": 4242, "started": time.time()})
        self.returncode = None

    def poll(self):
        return self.returncode


def test_outside_tools_read_requested_path_and_an_empty_pid_at_request_time(tmp_path, monkeypatch):
    monkeypatch.setattr(recording.subprocess, "Popen", SnapshotSupervisor)
    ctx = AppContext(name="desktop", profile=None, registry=Registry())
    out = tmp_path / "r.mp4"
    before = time.time()

    recording._start(ctx, out, SCREEN, Path("ffmpeg"), fps=30, mic=None, minimized=[])

    state = SnapshotSupervisor.requested
    assert before <= state["requested"] <= time.time()
    assert state["path"] == str(out)
    assert state["pid"] is None and state["started"] is None
    assert "exit_code" not in state


@pytest.fixture
def supervised(tmp_path):
    """A state file as `start` writes it, with a Python child for ffmpeg, and
    the real supervisor running it on a thread."""
    path = recording.state_file("desktop")
    recording.write_state(
        path,
        {
            "app": "desktop",
            "pid": None,
            "supervisor_pid": None,
            "path": str(tmp_path / "r.mp4"),
            "log": str(tmp_path / "r.log"),
            "requested": time.time(),
            "started": None,
            "target": SCREEN,
            "capture": recording.capture_of(SCREEN),
            "argv": [sys.executable, "-c", FAKE_FFMPEG],
        },
    )
    result = {}
    thread = threading.Thread(
        target=lambda: result.setdefault("code", recording.supervise(path)), daemon=True
    )
    thread.start()
    yield path, thread, result
    if thread.is_alive():
        pid = (recording.read_state(path) or {}).get("pid")
        if pid:
            os.kill(pid, signal.SIGTERM)
        thread.join(5)


def running_state(path: Path) -> dict:
    """The state once the supervisor has written ffmpeg's pid."""
    return wait_until(
        lambda: (state := recording.read_state(path)) and state.get("pid") and state,
        timeout=20,
        interval=0.05,
        what="the supervisor to write the pid",
    )


def test_outside_tools_read_pid_and_started_once_ffmpeg_runs(supervised):
    path, thread, _ = supervised

    state = running_state(path)

    assert isinstance(state["pid"], int) and state["pid"] > 0
    assert state["requested"] <= state["started"] <= time.time()
    assert "exit_code" not in state
    outside_stop(path)
    thread.join(20)


def test_a_stop_file_an_outside_tool_creates_ends_ffmpeg_with_q(supervised):
    path, thread, result = supervised
    running_state(path)

    outside_stop(path)
    thread.join(20)

    assert not thread.is_alive(), "the supervisor did not see the stop file"
    assert result["code"] == 0
    state = recording.read_state(path)
    # 0, not 3: the child read `q` on stdin, as ffmpeg would.
    assert state["exit_code"] == 0
    assert isinstance(state["pid"], int) and state["path"].endswith("r.mp4")
    assert not Path(str(path) + STOP_SUFFIX).exists()
