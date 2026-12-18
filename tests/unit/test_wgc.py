"""Window video frames through Windows.Graphics.Capture: the pure parts
(fit to the start size, pacing) and FrameSource against a fake
`windows_capture`, so none of it needs a desktop."""

from __future__ import annotations

import importlib
import sys
import types

import pytest

from desktoppilot.core import wgc
from desktoppilot.core.errors import PilotError


def frame(width: int, height: int, fill: int = 1) -> bytes:
    """A BGRA frame whose pixel (x, y) is (x, y, fill, 255)."""
    out = bytearray()
    for y in range(height):
        for x in range(width):
            out += bytes((x, y, fill, 255))
    return bytes(out)


def pixel(data: bytes, width: int, x: int, y: int) -> tuple[int, ...]:
    i = (y * width + x) * 4
    return tuple(data[i : i + 4])


BLACK = (0, 0, 0, 0)


# ------------------------------------------------------------------ fit


def test_a_frame_of_the_start_size_is_unchanged():
    data = frame(3, 2)
    assert wgc.fit(data, 3, 2, 3, 2) is data


def test_a_wider_frame_is_cut_on_the_right():
    out = wgc.fit(frame(5, 2), 5, 2, 3, 2)
    assert len(out) == 3 * 2 * 4
    assert pixel(out, 3, 2, 1) == (2, 1, 1, 255)


def test_a_narrower_frame_is_padded_black_on_the_right():
    out = wgc.fit(frame(2, 2), 2, 2, 4, 2)
    assert len(out) == 4 * 2 * 4
    assert pixel(out, 4, 1, 1) == (1, 1, 1, 255)
    assert pixel(out, 4, 2, 0) == BLACK and pixel(out, 4, 3, 1) == BLACK


def test_a_taller_frame_is_cut_at_the_bottom():
    out = wgc.fit(frame(2, 5), 2, 5, 2, 3)
    assert len(out) == 2 * 3 * 4
    assert pixel(out, 2, 1, 2) == (1, 2, 1, 255)


def test_a_shorter_frame_is_padded_black_at_the_bottom():
    out = wgc.fit(frame(2, 1), 2, 1, 2, 3)
    assert len(out) == 2 * 3 * 4
    assert pixel(out, 2, 1, 0) == (1, 0, 1, 255)
    assert pixel(out, 2, 0, 1) == BLACK and pixel(out, 2, 1, 2) == BLACK


def test_wider_and_shorter_at_once():
    out = wgc.fit(frame(4, 1), 4, 1, 2, 2)
    assert len(out) == 2 * 2 * 4
    assert pixel(out, 2, 1, 0) == (1, 0, 1, 255)
    assert pixel(out, 2, 0, 1) == BLACK


# ------------------------------------------------------------------ pacing


class Clock:
    """A clock that moves only when the code sleeps (or work takes time)."""

    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def take(iterator, count):
    return [next(iterator) for _ in range(count)]


def test_frames_come_once_per_period():
    clock = Clock()
    feed = iter(["a", "b", "c", "d"])
    out = wgc.paced(lambda: next(feed), 10, lambda: False, clock=clock, sleep=clock.sleep)
    assert take(out, 4) == ["a", "b", "c", "d"]
    assert clock.sleeps == pytest.approx([0.1, 0.1, 0.1])


def test_the_last_frame_repeats_when_no_new_one_came():
    clock = Clock()
    feed = iter(["a", None, None, "b", None])
    out = wgc.paced(lambda: next(feed), 30, lambda: False, clock=clock, sleep=clock.sleep)
    assert take(out, 5) == ["a", "a", "a", "b", "b"]


def test_nothing_comes_before_the_first_frame():
    clock = Clock()
    feed = iter([None, None, "a"])
    out = wgc.paced(lambda: next(feed), 10, lambda: False, clock=clock, sleep=clock.sleep)
    assert next(out) == "a"
    assert clock.now == pytest.approx(100.2)


def test_a_slow_consumer_gets_the_missed_ticks_without_sleeping():
    clock = Clock()
    out = wgc.paced(lambda: "a", 10, lambda: False, clock=clock, sleep=clock.sleep)
    next(out)
    clock.now += 0.35
    take(out, 3)
    assert clock.sleeps == []
    next(out)
    assert clock.sleeps == pytest.approx([0.05])


def test_pacing_ends_when_stopped():
    clock = Clock()
    stop = []
    out = wgc.paced(lambda: "a", 10, lambda: bool(stop), clock=clock, sleep=clock.sleep)
    assert next(out) == "a"
    stop.append(True)
    assert list(out) == []


# ------------------------------------------------------------------ import


def test_the_module_imports_without_the_capture_package(monkeypatch):
    monkeypatch.setitem(sys.modules, "windows_capture", None)
    monkeypatch.delitem(sys.modules, "desktoppilot.core.wgc")
    fresh = importlib.import_module("desktoppilot.core.wgc")
    assert fresh.FrameSource(1, 30).fps == 30


def test_start_without_the_package_says_how_to_install_it(monkeypatch):
    monkeypatch.setattr(wgc, "WINDOWS", True)
    monkeypatch.setitem(sys.modules, "windows_capture", None)
    with pytest.raises(PilotError, match="windows-capture"):
        wgc.FrameSource(1, 30).start()


def test_start_off_windows_says_so(monkeypatch):
    monkeypatch.setattr(wgc, "WINDOWS", False)
    with pytest.raises(PilotError, match="needs Windows"):
        wgc.FrameSource(1, 30).start()


# ------------------------------------------------------------------ FrameSource


class FakeFrame:
    def __init__(self, width: int, height: int, fill: int) -> None:
        self.width, self.height = width, height
        self.frame_buffer = types.SimpleNamespace(tobytes=lambda: frame(width, height, fill))


class FakeControl:
    def __init__(self) -> None:
        self.stops = 0

    def stop(self) -> None:
        self.stops += 1


class FakeCapture:
    """windows_capture.WindowsCapture: start sends one frame of 3x2."""

    made: list[FakeCapture] = []

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        self.frame_handler = self.closed_handler = None
        self.control = FakeControl()
        FakeCapture.made.append(self)

    def send(self, width: int, height: int, fill: int) -> None:
        self.frame_handler(FakeFrame(width, height, fill), self.control)

    def start_free_threaded(self):
        self.send(3, 2, 1)
        return self.control


@pytest.fixture
def fake_capture(monkeypatch):
    FakeCapture.made = []
    monkeypatch.setattr(wgc, "WINDOWS", True)
    module = types.SimpleNamespace(WindowsCapture=FakeCapture)
    monkeypatch.setitem(sys.modules, "windows_capture", module)
    return FakeCapture


def test_capture_is_by_handle_with_no_border_and_no_pointer(fake_capture):
    with wgc.FrameSource(0x1234, 30) as source:
        assert (source.width, source.height) == (3, 2)
    assert fake_capture.made[0].kwargs == {
        "cursor_capture": False,
        "draw_border": False,
        "window_hwnd": 0x1234,
    }


def test_frames_keep_the_start_size_and_repeat_when_idle(fake_capture):
    clock = Clock()
    source = wgc.FrameSource(1, 30).start()
    capture = fake_capture.made[0]
    out = source.frames(clock=clock, sleep=clock.sleep)
    first = next(out)
    assert first == frame(3, 2, 1)
    assert next(out) == first
    capture.send(5, 1, 2)
    grown = next(out)
    assert len(grown) == 3 * 2 * 4
    assert pixel(grown, 3, 2, 0) == (2, 0, 2, 255) and pixel(grown, 3, 0, 1) == BLACK
    source.stop()
    assert list(out) == []


def test_stop_ends_the_capture_once_and_twice_is_harmless(fake_capture):
    source = wgc.FrameSource(1, 30).start()
    control = fake_capture.made[0].control
    source.stop()
    source.close()
    assert control.stops == 1


def test_a_frame_after_stop_stops_the_capture_and_is_dropped(fake_capture):
    source = wgc.FrameSource(1, 30).start()
    capture = fake_capture.made[0]
    source.stop()
    capture.send(3, 2, 9)
    assert capture.control.stops == 2
    assert source._take() == frame(3, 2, 1)


def test_the_window_closing_is_noted(fake_capture):
    source = wgc.FrameSource(1, 30).start()
    fake_capture.made[0].closed_handler()
    assert source.closed


def test_no_first_frame_stops_the_capture_and_times_out(fake_capture, monkeypatch):
    monkeypatch.setattr(fake_capture, "start_free_threaded", lambda self: self.control)
    monkeypatch.setattr(wgc, "FIRST_FRAME_TIMEOUT", 0)
    with pytest.raises(PilotError):
        wgc.FrameSource(1, 30).start()
    assert fake_capture.made[0].control.stops == 1
