"""`window`: the window state read from a fake Win32. No desktop: every
native call goes to FakeNative, so nothing moves or takes the foreground."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

import pytest
from typer.testing import CliRunner

from desktoppilot.core import commands, paths, policy, ui, winstate
from desktoppilot.core.errors import PilotError, Timeout
from desktoppilot.core.registry import Registry

runner = CliRunner()

WINDOW_KEYS = [
    "hwnd", "class", "title", "pid", "process", "integrity", "visible", "cloaked",
    "topmost", "minimized", "maximized", "enabled", "rect", "kind", "parent", "root",
    "owner", "root_owner", "z", "z_shown", "foreground",
]  # fmt: skip


@dataclass
class Win:
    cls: str
    title: str = ""
    pid: int = 100
    rect: tuple = (0, 0, 100, 100)
    visible: bool = True
    cloaked: int = 0
    minimized: bool = False
    maximized: bool = False
    style: int = 0
    ex_style: int = 0
    parent: int = 0
    owner: int = 0
    root_owner: int = 0


@dataclass
class FakeNative:
    windows: dict[int, Win] = field(default_factory=dict)
    order: list[int] = field(default_factory=list)
    fg: int = 0
    point_hit: int = 0
    images: dict[int, str] = field(default_factory=dict)
    shown: list = field(default_factory=list)
    placed: list = field(default_factory=list)
    place_ok: bool = True

    def top_level(self):
        return list(self.order)

    def is_window(self, h):
        return h in self.windows

    def visible(self, h):
        return self.windows[h].visible

    def minimized(self, h):
        return self.windows[h].minimized

    def maximized(self, h):
        return self.windows[h].maximized

    def enabled(self, h):
        return True

    def style(self, h):
        return self.windows[h].style

    def ex_style(self, h):
        return self.windows[h].ex_style

    def cloaked(self, h):
        return self.windows[h].cloaked

    def rect(self, h):
        return list(self.windows[h].rect)

    def class_name(self, h):
        return self.windows[h].cls

    def title(self, h):
        return self.windows[h].title

    def pid(self, h):
        return self.windows[h].pid

    def ancestor(self, h, flag):
        w = self.windows[h]
        if flag == winstate.GA_PARENT:
            return w.parent
        if flag == winstate.GA_ROOT:
            while self.windows[h].parent:
                h = self.windows[h].parent
            return h
        return w.root_owner or h

    def owner(self, h):
        return self.windows[h].owner

    def foreground(self):
        return self.fg

    def at_point(self, x, y):
        return self.point_hit

    def process_image(self, pid):
        return self.images.get(pid)

    def integrity(self, pid):
        return "medium"

    def show(self, h, command):
        self.shown.append((h, command))
        if command == winstate.SW_MAXIMIZE:
            self.windows[h].maximized = True
        if command == winstate.SW_SHOWMINNOACTIVE:
            self.windows[h].minimized = True

    def place(self, h, x, y, width, height, flags):
        self.placed.append((h, x, y, width, height, flags))
        if self.place_ok:
            self.windows[h].rect = (x, y, x + width, y + height)
        return self.place_ok


@pytest.fixture
def fake(monkeypatch):
    native = FakeNative(
        windows={
            10: Win("Topmost", "Bar", pid=1, ex_style=winstate.WS_EX_TOPMOST, rect=(0, 0, 50, 50)),
            20: Win("Hidden", pid=2, visible=False, rect=(0, 0, 500, 500)),
            30: Win("Cloaked", pid=2, cloaked=2, rect=(0, 0, 500, 500)),
            40: Win("Notepad", "a.txt - Notepad", pid=3, rect=(100, 100, 400, 400)),
            41: Win("Edit", pid=3, style=winstate.WS_CHILD, parent=40, rect=(110, 110, 390, 390)),
            50: Win("#32770", "Save", pid=3, style=winstate.WS_POPUP, owner=40, root_owner=40),
            60: Win("Notepad", "b.txt - Notepad", pid=4, minimized=True),
            90: Win("Progman", "Program Manager", pid=5, rect=(0, 0, 1920, 1080)),
        },
        order=[10, 20, 30, 40, 50, 60, 90],
        fg=40,
        images={
            1: "bar.exe",
            2: "ghost.exe",
            3: "notepad.exe",
            4: "Notepad.exe",
            5: "explorer.exe",
        },
    )
    monkeypatch.setattr(winstate, "_native", native)
    monkeypatch.setattr(winstate, "WINDOWS", True)
    return native


# ------------------------------------------------------------ describe


def test_describe_reads_every_key(fake):
    state = winstate.describe(40)
    assert list(state) == WINDOW_KEYS
    assert state | {} == {
        "hwnd": 40,
        "class": "Notepad",
        "title": "a.txt - Notepad",
        "pid": 3,
        "process": "notepad.exe",
        "integrity": "medium",
        "visible": True,
        "cloaked": 0,
        "topmost": False,
        "minimized": False,
        "maximized": False,
        "enabled": True,
        "rect": [100, 100, 400, 400],
        "kind": "overlapped",
        "parent": None,
        "root": 40,
        "owner": None,
        "root_owner": 40,
        "z": 3,
        "z_shown": 1,
        "foreground": True,
    }


def test_a_child_reports_its_parent_and_its_root_window_z(fake):
    state = winstate.describe(41)
    assert state["kind"] == "child" and state["parent"] == 40 and state["root"] == 40
    assert state["z"] == 3 and state["foreground"] is True


def test_a_popup_reports_its_owner(fake):
    state = winstate.describe(50)
    assert state["kind"] == "popup" and state["owner"] == 40 and state["foreground"] is False
    assert state["z"] == 4 and state["z_shown"] == 2


@pytest.mark.parametrize(("hwnd", "z_shown"), [(20, None), (30, None), (60, None), (10, 0)])
def test_z_shown_counts_only_shown_windows(fake, hwnd, z_shown):
    assert winstate.describe(hwnd)["z_shown"] == z_shown


def test_topmost_and_cloaked_come_from_the_window(fake):
    assert winstate.describe(10)["topmost"] is True
    assert winstate.describe(30)["cloaked"] == 2


def test_describe_refuses_a_dead_handle(fake):
    with pytest.raises(PilotError, match="no window 999"):
        winstate.describe(999)


@pytest.mark.parametrize(
    ("style", "kind"),
    [(0, "overlapped"), (winstate.WS_POPUP, "popup"), (winstate.WS_CHILD, "child")],
)
def test_kind(style, kind):
    assert winstate.kind(style) == kind


# ------------------------------------------------------------ at a point


@pytest.mark.parametrize(
    ("point", "hwnd"),
    [
        ((10, 10), 10),  # the topmost window, on top of the rest
        ((200, 200), 40),  # hidden, cloaked: skipped
        ((1000, 1000), 0),  # only the desktop there: left out
        ((400, 400), 0),  # right and bottom edges are outside
        ((399, 399), 40),
    ],
)
def test_top_at_takes_the_first_shown_window(fake, point, hwnd):
    assert winstate.top_at(*point) == hwnd


def test_top_at_skips_a_minimized_window(fake):
    fake.windows[60].rect = (0, 0, 2000, 2000)
    fake.order = [60, 40]
    assert winstate.top_at(200, 200) == 40


def test_at_point_gives_the_window_and_the_deepest_one(fake):
    fake.point_hit = 41
    result = winstate.at_point(200, 200)
    assert result["point"] == [200, 200] and result["window"]["hwnd"] == 40
    assert result["deepest"] == {"hwnd": 41, "class": "Edit", "title": ""}


def test_at_point_with_nothing_there(fake):
    assert winstate.at_point(1500, 900) == {"point": [1500, 900], "window": None, "deepest": None}


# ------------------------------------------------------------ list


@pytest.mark.parametrize(
    ("filters", "hwnds"),
    [
        ({}, [10, 40, 50, 90]),
        ({"hidden": True}, [10, 20, 30, 40, 50, 60, 90]),
        ({"pids": {3}}, [40, 50]),
        ({"process": "notepad"}, [40, 50]),
        ({"process": "NOTEPAD.EXE", "hidden": True}, [40, 50, 60]),
        ({"cls": "notepad", "hidden": True}, [40, 60]),
        ({"title": "B.TXT", "hidden": True}, [60]),
        ({"cls": "Notepad", "title": "b.txt"}, []),
    ],
)
def test_listing_filters_in_z_order(fake, filters, hwnds):
    assert [w["hwnd"] for w in winstate.listing(**filters)] == hwnds


def test_first_takes_the_top_shown_match(fake):
    assert winstate.first(cls="Notepad") == 40
    assert winstate.first(cls="Hidden") == 0


# ------------------------------------------------------------ naming a window


def resolve(**kw):
    base = {
        "hwnd": None,
        "foreground": False,
        "at": None,
        "cls": None,
        "title": None,
        "selector_hwnd": None,
    }
    return winstate.resolve(**(base | kw))


def test_resolve_each_way(fake):
    assert resolve(hwnd=50) == 50
    assert resolve(foreground=True) == 40
    assert resolve(at="20,20") == 10
    assert resolve(cls="Notepad") == 40
    assert resolve(title="Bar") == 10
    assert resolve(selector_hwnd=lambda: 41) == 41


@pytest.mark.parametrize(
    "kw",
    [
        {"hwnd": 40, "foreground": True},
        {"hwnd": 40, "cls": "Notepad"},
        {"at": "1,1", "title": "x"},
        {"hwnd": 40, "selector_given": True},
    ],
)
def test_resolve_takes_one_way_only(fake, kw):
    with pytest.raises(PilotError, match="one way"):
        resolve(**kw)


@pytest.mark.parametrize(
    ("kw", "message"),
    [
        ({}, "name a window"),
        ({"hwnd": 999}, "no window 999"),
        ({"at": "1500,900"}, "no window at"),
        ({"cls": "Nope"}, "no shown window"),
        ({"at": "1;2"}, "'X,Y'"),
    ],
)
def test_resolve_failures(fake, kw, message):
    with pytest.raises(PilotError, match=message):
        resolve(**kw)


def test_resolve_with_no_foreground_window(fake):
    fake.fg = 0
    with pytest.raises(PilotError, match="no foreground"):
        resolve(foreground=True)


@pytest.mark.parametrize(
    ("text", "point"), [("1,2", (1, 2)), (" -5 , 7 ", (-5, 7)), ("-1920,-10", (-1920, -10))]
)
def test_parse_point(text, point):
    assert winstate.parse_point(text) == point


@pytest.mark.parametrize("text", ["", "1", "1,2,3", "a,b", "1.5,2"])
def test_parse_point_refuses(text):
    with pytest.raises(PilotError, match="'X,Y'"):
        winstate.parse_point(text)


def test_parse_rect():
    assert winstate.parse_rect("-10, 20,300,200") == (-10, 20, 300, 200)


@pytest.mark.parametrize("text", ["1,2,3", "1,2,0,5", "1,2,5,0", "1,2,-3,4", "x"])
def test_parse_rect_refuses(text):
    with pytest.raises(PilotError, match="--rect"):
        winstate.parse_rect(text)


# ------------------------------------------------------------ conditions and wait

BASE = {"visible": True, "cloaked": 0, "minimized": False, "maximized": False}
BASE |= {"foreground": False, "topmost": False}


@pytest.mark.parametrize(
    ("change", "condition", "expected"),
    [
        ({}, "visible", True),
        ({"visible": False}, "visible", False),
        ({"visible": False}, "hidden", True),
        ({"cloaked": 1}, "cloaked", True),
        ({"cloaked": 1}, "uncloaked", False),
        ({}, "uncloaked", True),
        ({}, "shown", True),
        ({"cloaked": 2}, "shown", False),
        ({"minimized": True}, "shown", False),
        ({"visible": False}, "shown", False),
        ({"foreground": True}, "foreground", True),
        ({}, "foreground", False),
        ({}, "background", True),
        ({"topmost": True}, "topmost", True),
        ({}, "not-topmost", True),
        ({"minimized": True}, "minimized", True),
        ({"maximized": True}, "maximized", True),
        ({}, "normal", True),
        ({"maximized": True}, "normal", False),
        ({"minimized": True}, "normal", False),
        ({}, "gone", False),
    ],
)
def test_holds(change, condition, expected):
    assert winstate.holds(BASE | change, condition) is expected


@pytest.mark.parametrize("condition", [c for c in winstate.CONDITIONS if c != "gone"])
def test_a_gone_window_meets_only_gone(condition):
    assert winstate.holds(None, condition) is False
    assert winstate.holds(None, "gone") is True


def test_wait_returns_once_the_condition_holds(fake):
    looks = []
    real = fake.cloaked

    def cloaked(h):
        looks.append(h)
        return 0 if len(looks) > 6 else real(h) or 1

    fake.cloaked = cloaked
    result = winstate.wait_for(40, "uncloaked", timeout=5, interval=0)
    assert result["until"] == ["uncloaked"] and result["window"]["cloaked"] == 0
    assert result["waited_s"] >= 0 and len(looks) > 6


def test_wait_for_gone_returns_no_window(fake):
    del fake.windows[60]
    assert winstate.wait_for(60, "gone", timeout=0)["window"] is None


def test_wait_times_out(fake):
    with pytest.raises(Timeout, match="to be minimized"):
        winstate.wait_for(40, "minimized", timeout=0)


def test_wait_refuses_an_unknown_condition(fake):
    with pytest.raises(PilotError, match="--until is one of"):
        winstate.wait_for(40, "purple", timeout=0)


# ------------------------------------------------------------ move


def test_move_a_rect_never_activates(fake):
    assert winstate.move(40, (5, 6, 70, 80), None) is False
    flags = winstate.SWP_NOZORDER | winstate.SWP_NOACTIVATE
    assert fake.placed == [(40, 5, 6, 70, 80, flags)] and fake.shown == []
    assert fake.windows[40].rect == (5, 6, 75, 86)


@pytest.mark.parametrize(
    ("state", "command", "took"),
    [
        ("minimized", winstate.SW_SHOWMINNOACTIVE, False),
        ("maximized", winstate.SW_MAXIMIZE, True),
        ("normal", winstate.SW_RESTORE, True),
    ],
)
def test_move_states(fake, state, command, took):
    assert winstate.move(40, None, state) is took
    assert fake.shown == [(40, command)] and fake.placed == []


def test_move_state_comes_before_the_rect(fake):
    winstate.move(40, (1, 2, 3, 4), "normal")
    assert fake.shown and fake.placed


@pytest.mark.parametrize(
    ("hwnd", "rect", "state", "message"),
    [
        (40, None, None, "give --rect"),
        (40, None, "huge", "--state is one of"),
        (999, (1, 2, 3, 4), None, "no window"),
    ],
)
def test_move_refuses(fake, hwnd, rect, state, message):
    with pytest.raises(PilotError, match=message):
        winstate.move(hwnd, rect, state)
    assert fake.placed == [] and fake.shown == []


def test_move_reports_a_failed_place(fake):
    fake.place_ok = False
    with pytest.raises(PilotError, match="cannot move"):
        winstate.move(40, (1, 2, 3, 4), None)


# ------------------------------------------------------------ the commands


@pytest.fixture(autouse=True)
def state_dirs(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "SESSION_DIR", tmp_path / "sessions")
    monkeypatch.delenv(policy.ENV_VAR, raising=False)


def desktop():
    return commands.build_app_cli("desktop", None, Registry())


def invoke(*args):
    result = runner.invoke(desktop(), ["--no-shot", *args])
    return result.exit_code, json.loads(result.output)


def help_text(*args) -> str:
    return runner.invoke(desktop(), [*args, "--help"], env={"COLUMNS": "400"}).output


def contract(command: list[str], payload: dict, keys: list[str]) -> None:
    text = help_text(*command)
    assert [k for k in keys if k not in text] == [], "documented"
    assert [k for k in keys if k not in payload] == [], "emitted"


def test_window_info_contract(fake):
    code, payload = invoke("window", "info", "--hwnd", "40")
    assert code == 0, payload
    contract(["window", "info"], payload, WINDOW_KEYS)


def test_window_info_at_contract(fake):
    code, payload = invoke("window", "info", "--at", "20,20")
    assert code == 0 and payload["window"]["hwnd"] == 10
    contract(["window", "info"], payload, ["point", "window", "deepest"])


def test_window_info_at_refuses_another_target(fake):
    code, payload = invoke("window", "info", "--at", "20,20", "--hwnd", "40")
    assert code == 1 and "--at" in payload["message"]


def test_window_info_takes_a_selectors_nearest_window(fake, monkeypatch):
    windowless = type("C", (), {"NativeWindowHandle": 0})()
    windowless.GetParentControl = lambda: type("W", (), {"NativeWindowHandle": 41})()
    monkeypatch.setattr(ui, "find", lambda selector, ctx, timeout: windowless)
    code, payload = invoke("window", "info", "win:Notepad//Edit")
    assert code == 0 and payload["hwnd"] == 41


def test_window_info_on_the_desktop_needs_a_target(fake):
    code, payload = invoke("window", "info")
    assert code == 1 and "name a window" in payload["message"]


def test_window_list_contract(fake):
    code, payload = invoke("window", "list", "--process", "notepad")
    assert code == 0 and payload["count"] == 2
    contract(["window", "list"], payload, ["count", "windows"])


def test_window_list_by_pid(fake):
    code, payload = invoke("window", "list", "--pid", "1", "--pid", "3", "--hidden")
    assert [w["hwnd"] for w in payload["windows"]] == [10, 40, 50]


def test_window_wait_contract(fake):
    code, payload = invoke("window", "wait", "--hwnd", "40", "--until", "foreground")
    assert code == 0, payload
    contract(["window", "wait"], payload, ["window", "until", "waited_s"])


def test_window_wait_timeout(fake):
    code, payload = invoke(
        "window", "wait", "--class", "Notepad", "--until", "hidden", "--timeout", "0"
    )
    assert code == 1 and payload["error"] == "Timeout"


def test_window_wait_refuses_an_unknown_condition_before_naming(fake):
    code, payload = invoke("window", "wait", "--hwnd", "999", "--until", "purple")
    assert code == 1 and "--until is one of" in payload["message"]


def test_window_move_rect_stays_in_the_background(fake):
    code, payload = invoke("window", "move", "--hwnd", "40", "--rect", "1,2,300,200")
    assert code == 0, payload
    assert payload["input"] == "background" and "warning" not in payload
    assert payload["window"]["rect"] == [1, 2, 301, 202] and payload["moved"] is True
    contract(["window", "move"], payload, ["window", "moved", "state", "input"])


def test_window_move_maximize_warns_in_background(fake):
    code, payload = invoke("window", "move", "--hwnd", "40", "--state", "maximized")
    assert code == 0 and payload["input"] == "live" and "warning" in payload
    assert payload["window"]["maximized"] is True and payload["moved"] is False


def test_window_move_maximize_in_live_mode_has_no_warning(fake):
    code, payload = invoke("--live", "window", "move", "--hwnd", "40", "--state", "maximized")
    assert code == 0 and payload["input"] == "live" and "warning" not in payload


@pytest.mark.parametrize(
    "args",
    [
        ["window", "info", "--hwnd", "40"],
        ["window", "list"],
        ["window", "wait", "--hwnd", "40", "--until", "shown"],
        ["window", "move", "--hwnd", "40", "--rect", "1,2,3,4"],
    ],
)
def test_window_is_unsupported_off_windows(fake, monkeypatch, args):
    monkeypatch.setattr(winstate, "WINDOWS", False)
    code, payload = invoke(*args)
    assert code == 1 and "Windows only" in payload["message"]
    assert fake.placed == [] and fake.shown == []


# ------------------------------------------------------------ wait: all of, z relation


def test_wait_needs_every_condition(fake):
    result = winstate.wait_for(40, ["uncloaked", "not-topmost", "foreground"], timeout=0)
    assert result["until"] == ["uncloaked", "not-topmost", "foreground"]
    with pytest.raises(Timeout):
        winstate.wait_for(40, ["uncloaked", "topmost"], timeout=0)


def test_a_timeout_carries_the_last_look(fake):
    with pytest.raises(Timeout) as caught:
        winstate.wait_for(40, ["minimized"], timeout=0, below=10)
    details = caught.value.details
    assert details["window"]["hwnd"] == 40 and details["until"] == ["minimized"]
    assert details["other"] == {"hwnd": 10, "z": 0} and "waited_s" in details


@pytest.mark.parametrize(
    ("kw", "met"),
    [
        ({"below": 10}, True),  # z 3 under the topmost bar at z 0
        ({"above": 10}, False),
        ({"above": 60}, True),  # over the minimized window at z 5
        ({"below": 60}, False),
        ({"above": 41}, False),  # its own child: the same top-level window
        ({"below": 41}, False),
    ],
)
def test_wait_compares_top_level_z(fake, kw, met):
    if met:
        result = winstate.wait_for(40, [], timeout=0, **kw)
        assert result["other"]["hwnd"] == next(iter(kw.values()))
    else:
        with pytest.raises(Timeout):
            winstate.wait_for(40, [], timeout=0, **kw)


def test_wait_for_a_z_change(fake):
    looks = []
    real = fake.top_level

    def order():
        looks.append(1)
        return [40, 10, 20, 30, 50, 60, 90] if len(looks) > 3 else real()

    fake.top_level = order
    result = winstate.wait_for(40, ["shown"], timeout=5, interval=0, above=10)
    assert result["window"]["z"] == 0 and result["other"]["z"] == 1


def test_a_gone_other_window_never_matches(fake):
    real = fake.is_window
    calls = []

    def is_window(h):
        calls.append(h)
        return real(h) and not (h == 10 and calls.count(10) > 1)

    fake.is_window = is_window
    with pytest.raises(Timeout) as caught:
        winstate.wait_for(40, [], timeout=0, below=10)
    assert caught.value.details["other"] == {"hwnd": 10, "z": None}


@pytest.mark.parametrize(
    ("kw", "message"),
    [
        ({}, "give --until"),
        ({"above": 10, "below": 60}, "not both"),
        ({"below": 999}, "no window 999"),
    ],
)
def test_wait_refuses(fake, kw, message):
    with pytest.raises(PilotError, match=message):
        winstate.wait_for(40, [], timeout=0, **kw)


def test_window_wait_command_with_conditions_and_below(fake):
    code, payload = invoke(
        "window", "wait", "--hwnd", "40", "--until", "uncloaked", "--until", "not-topmost",
        "--below", "10", "--timeout", "0",
    )  # fmt: skip
    assert code == 0, payload
    assert payload["until"] == ["uncloaked", "not-topmost"] and payload["other"]["z"] == 0
    contract(["window", "wait"], payload, ["window", "until", "waited_s", "other"])


def test_window_wait_command_timeout_has_the_last_state(fake):
    code, payload = invoke("window", "wait", "--hwnd", "40", "--above", "10", "--timeout", "0")
    assert code == 1 and payload["error"] == "Timeout"
    assert payload["details"]["window"]["z"] == 3 and payload["details"]["other"]["z"] == 0
