"""A window's own print: the box cut from it, what counts as blank, and that
there is no window-only copy off Windows."""

from __future__ import annotations

import pytest
from PIL import Image

from desktoppilot.core import capture, ui
from desktoppilot.core.errors import PilotError

# A top-level window at (100, 200)-(1100, 1000) with 7 px invisible resize
# borders left, right and bottom: its DWM frame is (107, 200)-(1093, 993).
WINDOW = (100, 200, 1100, 1000)
FRAME = (107, 200, 986, 793)


def test_a_control_inside_the_window_is_cut_at_its_offset():
    assert capture._crop_box(WINDOW, (300, 400, 50, 20)) == (200, 200, 250, 220)


def test_a_control_at_the_frame_edge_keeps_its_edge_pixels():
    assert capture._crop_box(WINDOW, (107, 200, 30, 10)) == (7, 0, 37, 10)


def test_the_frame_cut_takes_out_the_invisible_resize_borders():
    assert capture._crop_box(WINDOW, FRAME) == (7, 0, 993, 793)


def test_the_whole_window_is_the_whole_print():
    assert capture._crop_box(WINDOW, (100, 200, 1000, 800)) == (0, 0, 1000, 800)


def test_a_control_partly_off_the_window_is_clipped_to_it():
    assert capture._crop_box(WINDOW, (1050, 950, 100, 100)) == (950, 750, 1000, 800)
    assert capture._crop_box(WINDOW, (50, 150, 100, 100)) == (0, 0, 50, 50)


@pytest.mark.parametrize(
    "target",
    [(2000, 400, 50, 20), (300, 1000, 50, 20), (40, 400, 60, 20), (300, 400, 0, 20)],
    ids=["right of", "just below", "touching the left edge", "no width"],
)
def test_a_control_with_no_part_in_the_window_has_no_box(target):
    assert capture._crop_box(WINDOW, target) is None


def test_an_all_black_image_is_blank():
    assert capture._is_blank(Image.new("RGB", (40, 30), "black"))


@pytest.mark.parametrize("size", [(0, 0), (0, 10), (10, 0)])
def test_an_image_with_no_pixels_is_blank(size):
    assert capture._is_blank(Image.new("RGB", size))


def test_one_non_black_pixel_is_not_blank():
    image = Image.new("RGB", (40, 30), "black")
    image.putpixel((39, 29), (0, 0, 1))
    assert not capture._is_blank(image)


@pytest.mark.parametrize("colour", ["white", "red"])
def test_an_image_all_one_other_colour_is_not_blank(colour):
    assert not capture._is_blank(Image.new("RGB", (40, 30), colour))


class Window:
    NativeWindowHandle = 5


@pytest.fixture
def printed(monkeypatch):
    """window_image on Windows, with the window rect, the target rect and the
    print faked: the print is red with a white cell at window (207, 0)."""
    monkeypatch.setattr(capture, "WINDOWS", True)
    monkeypatch.setattr(ui, "_top_level_handle", lambda control: 5)
    monkeypatch.setattr(capture.win32gui, "GetWindowRect", lambda handle: WINDOW, raising=False)
    target = {"rect": FRAME}
    monkeypatch.setattr(ui, "capture_origin", lambda control: target["rect"])
    prints = {"image": Image.new("RGB", (1000, 800), "red")}
    prints["image"].putpixel((207, 0), (255, 255, 255))

    def fake_print(handle, width, height):
        assert (handle, width, height) == (5, 1000, 800)
        return prints["image"]

    monkeypatch.setattr(capture, "_print_window", fake_print)
    return target, prints


def test_the_print_is_cut_to_the_frame_and_placed_at_its_origin(printed):
    image, origin = ui.window_image(Window())
    assert image.size == (986, 793)
    assert origin == (107, 200)
    assert image.getpixel((200, 0)) == (255, 255, 255)


def test_a_clipped_control_is_placed_at_the_clipped_origin(printed):
    target, _ = printed
    target["rect"] = (50, 150, 100, 100)
    image, origin = ui.window_image(Window())
    assert (image.size, origin) == ((50, 50), (100, 200))


def test_a_black_print_raises_the_blank_error(printed):
    _, prints = printed
    prints["image"] = Image.new("RGB", (1000, 800), "black")
    with pytest.raises(PilotError, match="window capture returned a blank image"):
        ui.window_image(Window())


def test_a_control_outside_the_window_raises_the_blank_error(printed):
    target, _ = printed
    target["rect"] = (2000, 400, 50, 20)
    with pytest.raises(PilotError, match="window capture returned a blank image"):
        ui.window_image(Window())


def test_an_element_with_no_window_raises(printed, monkeypatch):
    monkeypatch.setattr(ui, "_top_level_handle", lambda control: 0)
    with pytest.raises(PilotError, match="needs an element in a window"):
        ui.window_image(Window())


def test_off_windows_there_is_no_window_copy(monkeypatch):
    monkeypatch.setattr(capture, "WINDOWS", False)

    def fail(*args):
        raise AssertionError("no Win32 call off Windows")

    monkeypatch.setattr(ui, "_top_level_handle", fail)
    monkeypatch.setattr(capture, "_print_window", fail)
    assert ui.window_image(Window()) is None
