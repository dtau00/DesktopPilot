"""`window taskbar` and `window taskbar-click`: the buttons come from a fake
list and the click from a fake pointer, so nothing on the desktop moves."""

from __future__ import annotations

import pytest

from desktoppilot.core import taskbar
from desktoppilot.core.errors import Ambiguous, PilotError, Timeout

from .test_window_state import Win, fake, invoke  # noqa: F401

pytestmark = pytest.mark.windows("the taskbar module refuses other platforms")

BUTTONS = [
    taskbar.parse_button(
        "Notepad - 1 running window", "Appid: Microsoft.WindowsNotepad_8wekyb3d8bbwe!App",
        (100, 720, 144, 768),
    ),
    taskbar.parse_button(
        "Terminal - 5 running windows", "Appid: Microsoft.WindowsTerminal_8wekyb3d8bbwe!App",
        (144, 720, 188, 768),
    ),
    taskbar.parse_button("Word pinned", "Appid: Microsoft.Office.WINWORD.EXE.15", (188, 720, 232, 768)),
    taskbar.parse_button("Notepad++", "Appid: C:\\Tools\\notepad++.exe", (232, 720, 276, 768)),
]  # fmt: skip


@pytest.mark.parametrize(
    ("name", "app", "running"),
    [
        ("Notepad - 1 running window", "Notepad", 1),
        ("Terminal - 5 running windows", "Terminal", 5),
        ("Word pinned", "Word", 0),
        ("Bloc-notes - 1 fenêtre", "Bloc-notes - 1 fenêtre", None),
        ("A - B - 2 running windows", "A - B", 2),
        ("File Explorer - 1 running window pinned", "File Explorer", 1),
        ("Terminal - 3 running windows pinned", "Terminal", 3),
    ],
)
def test_parse_button_name(name, app, running):
    button = taskbar.parse_button(name, "Appid: x.y", (10, 20, 54, 68))
    assert (button["app"], button["running"]) == (app, running)
    assert button["appid"] == "x.y" and button["rect"] == [10, 20, 44, 48]


def test_parse_button_keeps_an_appid_without_the_prefix():
    assert taskbar.parse_button("A", "raw", (0, 0, 1, 1))["appid"] == "raw"


@pytest.mark.parametrize(
    ("query", "app"),
    [
        ("notepad", "Notepad"),  # exact wins over Notepad++
        ("NOTEPAD", "Notepad"),
        ("termin", "Terminal"),
        ("winword", "Word"),  # by appid
        ("notepad++.exe", "Notepad++"),
    ],
)
def test_find(query, app):
    assert taskbar.find(query, BUTTONS)["app"] == app


def test_find_refuses_several_with_the_matches():
    with pytest.raises(Ambiguous) as caught:
        taskbar.find("notepad_", BUTTONS + [dict(BUTTONS[0], app="Notepad 2")])
    assert len(caught.value.details["buttons"]) == 2


@pytest.mark.parametrize("query", ["paint", "  "])
def test_find_refuses_none(query):
    with pytest.raises(PilotError):
        taskbar.find(query, BUTTONS)


@pytest.mark.parametrize(
    ("index", "message"),
    [(1, "thumbnails"), (2, "would start it")],
)
def test_check_clickable_refuses(index, message):
    with pytest.raises(PilotError, match=message):
        taskbar.check_clickable(BUTTONS[index])


@pytest.mark.parametrize("index", [0, 3])
def test_check_clickable_takes_one_window_or_unknown(index):
    taskbar.check_clickable(BUTTONS[index])


@pytest.fixture
def bar(monkeypatch, fake):  # noqa: F811
    clicks = []
    monkeypatch.setattr(taskbar, "read_buttons", lambda: list(BUTTONS))

    def click(x, y):
        clicks.append((x, y))
        fake.fg = 50

    monkeypatch.setattr(taskbar, "click", click)
    return fake, clicks


def test_activate_clicks_the_centre_and_waits_for_the_foreground(bar):
    fake_native, clicks = bar
    result = taskbar.activate("notepad", timeout=1, interval=0)
    assert clicks == [(122, 744)]
    assert result["before"] == 40 and result["foreground"]["hwnd"] == 50
    assert result["button"]["app"] == "Notepad"


def test_activate_ignores_the_taskbar_itself(bar, monkeypatch):
    fake_native, clicks = bar
    fake_native.windows[70] = Win("Shell_TrayWnd", pid=9)
    monkeypatch.setattr(taskbar, "click", lambda x, y: setattr(fake_native, "fg", 70))
    with pytest.raises(Timeout) as caught:
        taskbar.activate("notepad", timeout=0)
    assert caught.value.details["foreground"]["class"] == "Shell_TrayWnd"


def test_activate_times_out_with_the_last_state(bar, monkeypatch):
    monkeypatch.setattr(taskbar, "click", lambda x, y: None)
    with pytest.raises(Timeout) as caught:
        taskbar.activate("notepad", timeout=0)
    details = caught.value.details
    assert details["before"] == 40 and details["foreground"]["hwnd"] == 40


def test_activate_refuses_before_a_click(bar):
    _, clicks = bar
    with pytest.raises(PilotError):
        taskbar.activate("terminal", timeout=0)
    assert clicks == []


def test_taskbar_list_command(bar):
    code, payload = invoke("window", "taskbar")
    assert code == 0 and [b["app"] for b in payload["buttons"]] == [b["app"] for b in BUTTONS]


def test_taskbar_click_needs_live(bar):
    _, clicks = bar
    code, payload = invoke("window", "taskbar-click", "notepad")
    assert code == 1 and "--live" in payload["message"] and clicks == []


def test_taskbar_click_command_live(bar):
    code, payload = invoke("--live", "window", "taskbar-click", "notepad", "--timeout", "1")
    assert code == 0, payload
    assert payload["foreground"]["hwnd"] == 50 and payload["input"] == "live"
    assert set(payload) >= {"button", "before", "foreground", "waited_s"}


def test_activate_restores_a_minimized_foreground_window(bar, monkeypatch):
    fake_native, _ = bar
    fake_native.windows[60].minimized = True
    fake_native.fg = 60
    monkeypatch.setattr(
        taskbar, "click", lambda x, y: setattr(fake_native.windows[60], "minimized", False)
    )
    result = taskbar.activate("notepad", timeout=1, interval=0)
    assert result["before"] == 60 and result["foreground"]["hwnd"] == 60


def test_activate_does_not_count_a_window_that_stays_minimized(bar, monkeypatch):
    fake_native, _ = bar
    fake_native.fg = 60
    monkeypatch.setattr(taskbar, "click", lambda x, y: None)
    with pytest.raises(Timeout):
        taskbar.activate("notepad", timeout=0)


def test_activate_does_not_count_a_minimized_new_foreground(bar, monkeypatch):
    fake_native, _ = bar
    monkeypatch.setattr(taskbar, "click", lambda x, y: setattr(fake_native, "fg", 60))
    with pytest.raises(Timeout):
        taskbar.activate("notepad", timeout=0)
