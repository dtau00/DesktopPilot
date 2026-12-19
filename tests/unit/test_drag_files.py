"""`drag-files`: the parts that need no desktop. Every native call is faked,
so nothing here moves the real pointer or presses a button."""

from __future__ import annotations

import json
import struct
import threading
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from desktoppilot.core import commands, dragdrop, paths, policy, ui
from desktoppilot.core.errors import PilotError
from desktoppilot.core.registry import AppContext, Registry

runner = CliRunner()
SCREEN = (0, 0, 1920, 1080)


@pytest.fixture(autouse=True)
def state_dirs(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "SESSION_DIR", tmp_path / "sessions")
    monkeypatch.delenv(policy.ENV_VAR, raising=False)


@pytest.fixture
def files(tmp_path):
    one = tmp_path / "one.txt"
    one.write_text("1")
    folder = tmp_path / "folder"
    folder.mkdir()
    return [one, folder]


# ------------------------------------------------------------ targets


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("10,20", (10, 20)),
        (" 10 , 20 ", (10, 20)),
        ("-1920,5", (-1920, 5)),
        ("0,-1080", (0, -1080)),
        ("win:'pilot drop target'", "win:'pilot drop target'"),
        ("win:'a,b'//Button", "win:'a,b'//Button"),
        ("10,20,30", "10,20,30"),
        ("10.5,20", "10.5,20"),
        ("Button[name='1,2']", "Button[name='1,2']"),
    ],
)
def test_a_target_is_a_point_or_a_selector(text, expected):
    assert dragdrop.parse_target(text) == expected


@pytest.mark.parametrize("text", ["", "  "])
def test_an_empty_target_is_refused(text):
    with pytest.raises(PilotError, match="selector or 'X,Y'"):
        dragdrop.parse_target(text)


def test_points_resolve_without_a_search(monkeypatch):
    activated = []
    monkeypatch.setattr(ui, "find", lambda *a, **k: pytest.fail("no selector to find"))
    monkeypatch.setattr(ui, "activate_app", lambda ctx, control=None: activated.append(control))
    monkeypatch.setattr(ui, "virtual_screen_rect", lambda: SCREEN)
    actx = AppContext(name="desktop", profile=None, live=True)
    assert dragdrop.resolve_points(["5,6", "7,8"], actx, timeout=1) == [(5, 6), (7, 8)]
    assert activated == [None]


def test_selectors_resolve_to_centres_and_the_drop_window_comes_forward(monkeypatch):
    found, activated = [], []

    class Control:
        def __init__(self, selector):
            self.selector = selector

    def find(selector, actx, timeout):
        found.append(selector)
        return Control(selector)

    centres = {"win:A//Tab": (100, 10), "win:A": (300, 300)}
    monkeypatch.setattr(ui, "find", find)
    monkeypatch.setattr(ui, "_centre", lambda control: centres[control.selector])
    monkeypatch.setattr(ui, "activate_app", lambda ctx, control=None: activated.append(control))
    monkeypatch.setattr(ui, "virtual_screen_rect", lambda: SCREEN)
    actx = AppContext(name="desktop", profile=None, live=True)
    points = dragdrop.resolve_points(["win:A//Tab", "50,60", "win:A"], actx, timeout=1)
    assert points == [(100, 10), (50, 60), (300, 300)]
    assert found == ["win:A//Tab", "win:A"]
    assert [c.selector for c in activated] == ["win:A"]


def test_a_point_off_every_monitor_is_refused_before_anything_moves(monkeypatch):
    monkeypatch.setattr(ui, "activate_app", lambda ctx, control=None: None)
    monkeypatch.setattr(ui, "virtual_screen_rect", lambda: SCREEN)
    actx = AppContext(name="desktop", profile=None, live=True)
    with pytest.raises(PilotError, match="outside the virtual screen"):
        dragdrop.resolve_points(["5,6", "1920,5"], actx, timeout=1)


# ------------------------------------------------------------ files and options


def test_files_come_back_absolute(files, monkeypatch):
    monkeypatch.chdir(files[0].parent)
    assert dragdrop.check_files(["one.txt", "folder"]) == [str(f.resolve()) for f in files]


def test_a_missing_file_is_named(files):
    missing = str(files[0].parent / "absent.txt")
    with pytest.raises(PilotError, match="no such file") as caught:
        dragdrop.check_files([str(files[0]), missing])
    assert "absent.txt" in str(caught.value) and "one.txt" not in str(caught.value)


def test_no_file_is_refused():
    with pytest.raises(PilotError, match="at least one file"):
        dragdrop.check_files([])


@pytest.mark.parametrize(("steps", "hold_ms"), [(0, 0), (-1, 10), (1, -1)])
def test_bad_options_are_refused(steps, hold_ms):
    with pytest.raises(PilotError, match="--steps|--hold-ms"):
        dragdrop.check_options(steps, hold_ms)


@pytest.mark.parametrize(("steps", "hold_ms"), [(1, 0), (10, 500)])
def test_good_options_pass(steps, hold_ms):
    dragdrop.check_options(steps, hold_ms)


# ------------------------------------------------------------ effect, start, route


@pytest.mark.parametrize(
    ("effect", "name"),
    [(0, "none"), (1, "copy"), (2, "move"), (4, "link"), (3, "move"), (5, "copy"), (8, "none")],
)
def test_effect_names(effect, name):
    assert dragdrop.effect_name(effect) == name


def test_the_default_effects_are_copy_only():
    assert dragdrop.DEFAULT_EFFECTS == dragdrop.DROPEFFECT_COPY
    assert dragdrop.parse_effects("copy") == dragdrop.DEFAULT_EFFECTS


@pytest.mark.parametrize(
    ("text", "mask"),
    [
        ("copy", 1),
        ("move", 2),
        ("link", 4),
        ("copy,move", 3),
        ("move,copy", 3),
        ("copy,link", 5),
        ("copy,move,link", 7),
        ("COPY,Move", 3),
        (" copy , move ", 3),
        ("move,move", 2),
    ],
)
def test_effects_parse_to_a_mask(text, mask):
    assert dragdrop.parse_effects(text) == mask


@pytest.mark.parametrize("text", ["", "  ", ",", " , "])
def test_empty_effects_are_refused(text):
    with pytest.raises(PilotError, match="copy, move, link"):
        dragdrop.parse_effects(text)


@pytest.mark.parametrize("text", ["delete", "copy,delete", "copy,", "copies", "none"])
def test_an_unknown_effect_is_refused_with_the_allowed_words(text):
    with pytest.raises(PilotError, match="copy, move, link"):
        dragdrop.parse_effects(text)


@pytest.mark.parametrize(
    ("mask", "names"),
    [(1, ["copy"]), (2, ["move"]), (6, ["move", "link"]), (7, ["copy", "move", "link"])],
)
def test_allowed_names_come_in_copy_move_link_order(mask, names):
    assert dragdrop.effect_names(mask) == names


def on(screen):
    left, top, width, height = screen
    return lambda x, y: left <= x < left + width and top <= y < top + height


def test_the_start_is_left_of_the_first_point():
    assert dragdrop.start_point((500, 400), on(SCREEN)) == (350, 400)


def test_the_start_moves_right_at_the_left_edge():
    assert dragdrop.start_point((20, 400), on(SCREEN)) == (170, 400)


def test_the_start_moves_up_or_down_when_left_and_right_are_off_screen():
    narrow = (0, 0, 200, 1080)
    assert dragdrop.start_point((100, 400), on(narrow)) == (100, 250)
    assert dragdrop.start_point((100, 20), on(narrow)) == (100, 170)


def test_no_room_for_the_source_is_refused():
    with pytest.raises(PilotError, match="no room"):
        dragdrop.start_point((50, 50), on((0, 0, 100, 100)))


def test_the_route_holds_at_via_points_only():
    steps = dragdrop.route((0, 0), [(10, 0), (10, 20)], 2)
    assert steps == [((5, 0), False), ((10, 0), True), ((10, 10), False), ((10, 20), False)]


def test_one_step_jumps_to_each_point():
    assert dragdrop.route((0, 0), [(7, 9)], 1) == [((7, 9), False)]


def test_the_route_goes_left_and_up():
    steps = dragdrop.route((0, 0), [(-10, -10)], 3)
    assert [p for p, _ in steps] == [(-3, -3), (-7, -7), (-10, -10)]


# ------------------------------------------------------------ the drag, faked


@pytest.fixture
def fake_drag(monkeypatch):
    """drag_files with its source thread and SendInput faked. `log` gets
    ("move", x, y), ("down"|"up", x, y) and ("sleep", s)."""
    log: list[tuple] = []
    behaviour = {"hresult": dragdrop.DRAGDROP_S_DROP, "effect": 1, "press": True, "ours": True}

    def source(drag):
        behaviour["allowed"] = drag.effects
        drag.hwnd = 77
        drag.ready.set()
        while not drag.cancel.is_set():
            if any(e[0] == "down" for e in log) and behaviour["press"]:
                drag.pressed.set()
                if any(e[0] == "up" for e in log):
                    drag.hresult = behaviour["hresult"]
                    drag.effect = behaviour["effect"]
                    break
            drag.cancel.wait(0.001)
        drag.done.set()

    def send(inputs):
        for item in inputs:
            flags = item.u.mi.dwFlags
            kind = "down" if flags & ui.MOUSEEVENTF_LEFTDOWN else "up"
            log.append((kind, item.u.mi.dx, item.u.mi.dy))

    monkeypatch.setattr(dragdrop, "WINDOWS", True)
    monkeypatch.setattr(dragdrop, "_source_thread", source)
    monkeypatch.setattr(dragdrop, "on_a_monitor", on(SCREEN))
    monkeypatch.setattr(dragdrop, "_window_at", lambda x, y: 77 if behaviour["ours"] else 5)
    monkeypatch.setattr(dragdrop, "PRESS_TIMEOUT", 0.3)
    monkeypatch.setattr(ui, "virtual_screen_rect", lambda: SCREEN)
    monkeypatch.setattr(ui, "_send_input", send)
    monkeypatch.setattr(ui, "move_point", lambda x, y: log.append(("move", x, y)))
    monkeypatch.setattr(dragdrop.time, "sleep", lambda s: log.append(("sleep", s)))
    return log, behaviour


def test_the_drag_presses_moves_holds_and_releases(fake_drag):
    log, _ = fake_drag
    done = dragdrop.drag_files(["a"], [(600, 400), (900, 500)], hold_ms=250, steps=2)
    assert done == {"effect": "copy", "from": [450, 400]}
    moves = [e[1:] for e in log if e[0] == "move"]
    assert moves == [(450, 400), (525, 400), (600, 400), (750, 450), (900, 500)]
    assert [e[0] for e in log if e[0] in ("down", "up")] == ["down", "up"]
    assert ("sleep", 0.25) in log and log.index(("move", 600, 400)) + 1 == log.index(
        ("sleep", 0.25)
    )
    down = next(e for e in log if e[0] == "down")
    up = next(e for e in log if e[0] == "up")
    assert down[1:] == ui.normalise_point(450, 400, SCREEN)
    assert up[1:] == ui.normalise_point(900, 500, SCREEN)


def test_the_drag_allows_copy_only_by_default(fake_drag):
    _, behaviour = fake_drag
    dragdrop.drag_files(["a"], [(600, 400)], hold_ms=0, steps=1)
    assert behaviour["allowed"] == dragdrop.DROPEFFECT_COPY


@pytest.mark.parametrize("mask", [2, 3, 7])
def test_the_drag_passes_the_effects_mask_on(fake_drag, mask):
    _, behaviour = fake_drag
    behaviour["effect"] = 2
    done = dragdrop.drag_files(["a"], [(600, 400)], hold_ms=0, steps=1, effects=mask)
    assert behaviour["allowed"] == mask and done["effect"] == "move"


@pytest.mark.parametrize("mask", [0, 8, 9])
def test_a_bad_effects_mask_presses_nothing(fake_drag, mask):
    log, _ = fake_drag
    with pytest.raises(PilotError, match="effects"):
        dragdrop.drag_files(["a"], [(600, 400)], hold_ms=0, steps=1, effects=mask)
    assert log == []


@pytest.mark.parametrize("mask", [1, 3, 7])
def test_the_source_thread_gives_the_mask_to_do_drag_drop(monkeypatch, mask):
    """The real source thread with OLE and user32 faked: the mask the drag
    carries is the one DoDragDrop gets."""
    calls: list = []

    def peek(msg_ref, *args):
        msg = msg_ref._obj
        if calls:
            return 0
        msg.message, msg.hWnd = dragdrop.WM_LBUTTONDOWN, 77
        calls.append("peek")
        return 1

    def do_drag_drop(data, source, effects, effect_ref):
        calls.append(("DoDragDrop", effects))
        effect_ref._obj.value = 1
        return dragdrop.DRAGDROP_S_DROP

    user32 = SimpleNamespace(
        SetThreadDpiAwarenessContext=lambda *a: 1,
        MsgWaitForMultipleObjects=lambda *a: 0,
        PeekMessageW=peek,
        TranslateMessage=lambda *a: 0,
        DispatchMessageW=lambda *a: 0,
        DestroyWindow=lambda *a: 1,
    )
    ole32 = SimpleNamespace(
        OleInitialize=lambda *a: 0, OleUninitialize=lambda: None, DoDragDrop=do_drag_drop
    )
    monkeypatch.setattr(dragdrop, "_user32", user32)
    monkeypatch.setattr(dragdrop, "_ole32", ole32)
    monkeypatch.setattr(dragdrop, "shell_data_object", lambda paths: None)
    monkeypatch.setattr(dragdrop, "_source_window", lambda start: 77)
    monkeypatch.setattr(dragdrop, "DropSource", lambda cancel: SimpleNamespace(pointer=None))
    monkeypatch.setattr(dragdrop, "release", lambda obj: None)
    drag = dragdrop._Drag(paths=["a"], start=(1, 2), effects=mask)
    dragdrop._source_thread(drag)
    assert drag.error is None
    assert calls == ["peek", ("DoDragDrop", mask)]
    assert (drag.hresult, drag.effect) == (dragdrop.DRAGDROP_S_DROP, 1)


def test_a_refused_drop_is_effect_none(fake_drag):
    _, behaviour = fake_drag
    behaviour["hresult"] = dragdrop.DRAGDROP_S_CANCEL
    done = dragdrop.drag_files(["a"], [(600, 400)], hold_ms=0, steps=1)
    assert done["effect"] == "none"


def test_a_failed_drag_loop_is_an_error(fake_drag):
    _, behaviour = fake_drag
    behaviour["hresult"] = -2147467259  # E_FAIL
    with pytest.raises(PilotError, match="the drag failed"):
        dragdrop.drag_files(["a"], [(600, 400)], hold_ms=0, steps=1)


def test_a_covered_start_point_presses_nothing(fake_drag):
    log, behaviour = fake_drag
    behaviour["ours"] = False
    with pytest.raises(PilotError, match="another window is over the drag start point"):
        dragdrop.drag_files(["a"], [(600, 400)], hold_ms=0, steps=1)
    assert [e for e in log if e[0] in ("down", "up")] == []


def test_a_press_that_misses_the_source_lets_the_button_up(fake_drag):
    log, behaviour = fake_drag
    behaviour["press"] = False
    with pytest.raises(PilotError, match="did not reach the drag source"):
        dragdrop.drag_files(["a"], [(600, 400)], hold_ms=0, steps=1)
    assert [e[0] for e in log if e[0] in ("down", "up")] == ["down", "up"]
    assert [e for e in log if e[0] == "move"] == [("move", 450, 400)]


def test_drag_files_off_windows_is_unsupported(monkeypatch):
    monkeypatch.setattr(dragdrop, "WINDOWS", False)
    with pytest.raises(PilotError, match="Windows only"):
        dragdrop.drag_files(["a"], [(600, 400)])


# ------------------------------------------------------------ the command


def desktop():
    return commands.build_app_cli("desktop", None, Registry())


def invoke(*args):
    result = runner.invoke(desktop(), ["--no-shot", *args])
    return result.exit_code, json.loads(result.output)


@pytest.fixture
def fake_command(monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(dragdrop, "WINDOWS", True)
    monkeypatch.setattr(ui, "activate_app", lambda ctx, control=None: None)
    monkeypatch.setattr(ui, "virtual_screen_rect", lambda: SCREEN)
    monkeypatch.setattr(ui, "find", lambda *a, **k: pytest.fail("found a selector"))

    def drag(paths, points, *, hold_ms, steps, effects):
        seen.update(paths=paths, points=points, hold_ms=hold_ms, steps=steps, effects=effects)
        return {"effect": "copy", "from": [1, 2]}

    monkeypatch.setattr(dragdrop, "drag_files", drag)
    return seen


def test_the_command_drags_in_live_mode(files, fake_command):
    code, payload = invoke(
        "--live", "drag-files", *map(str, files), "--to", "300,200", "--via", "10,20",
        "--via", "30,40", "--hold-ms", "100", "--steps", "3",
    )  # fmt: skip
    assert code == 0, payload
    assert payload == {
        "effect": "copy",
        "allowed": ["copy"],
        "from": [1, 2],
        "to": [300, 200],
        "via": [[10, 20], [30, 40]],
        "files": 2,
        "input": "live",
    }
    assert fake_command["points"] == [(10, 20), (30, 40), (300, 200)]
    assert (fake_command["hold_ms"], fake_command["steps"]) == (100, 3)
    assert fake_command["effects"] == dragdrop.DROPEFFECT_COPY


@pytest.mark.parametrize(
    ("text", "mask", "allowed"),
    [
        ("copy", 1, ["copy"]),
        ("move", 2, ["move"]),
        ("copy,move", 3, ["copy", "move"]),
        ("Link, MOVE ,copy", 7, ["copy", "move", "link"]),
    ],
)
def test_the_command_passes_effects_through(files, fake_command, text, mask, allowed):
    code, payload = invoke("--live", "drag-files", str(files[0]), "--to", "1,1", "--effects", text)
    assert code == 0, payload
    assert fake_command["effects"] == mask and payload["allowed"] == allowed


@pytest.mark.parametrize("text", ["", "delete", "copy,nope"])
def test_the_command_refuses_bad_effects_before_any_target(files, fake_command, monkeypatch, text):
    resolved = []
    monkeypatch.setattr(dragdrop, "resolve_points", lambda *a, **k: resolved.append(a))
    code, payload = invoke("--live", "drag-files", str(files[0]), "--to", "1,1", "--effects", text)
    assert code == 1 and "copy, move, link" in payload["message"]
    assert resolved == [] and fake_command == {}


def test_the_command_takes_live_mode_from_the_env(files, fake_command, monkeypatch):
    monkeypatch.setenv(policy.ENV_VAR, "1")
    code, payload = invoke("drag-files", str(files[0]), "--to", "300,200")
    assert code == 0 and payload["via"] == [] and payload["files"] == 1


@pytest.mark.parametrize("live", [[], ["--no-live"]])
def test_the_command_refuses_background_mode_and_moves_nothing(files, fake_command, live):
    code, payload = invoke(*live, "drag-files", str(files[0]), "--to", "300,200")
    assert code == 1 and payload["error"] == "PilotError"
    assert "--live" in payload["message"]
    assert fake_command == {}


def test_the_command_refuses_a_missing_file_before_any_target(files, fake_command, monkeypatch):
    resolved = []
    monkeypatch.setattr(dragdrop, "resolve_points", lambda *a, **k: resolved.append(a))
    missing = str(files[0].parent / "gone.txt")
    code, payload = invoke("--live", "drag-files", str(files[0]), missing, "--to", "1,1")
    assert code == 1 and "no such file" in payload["message"]
    assert resolved == [] and fake_command == {}


def test_the_command_refuses_bad_steps(files, fake_command):
    code, payload = invoke("--live", "drag-files", str(files[0]), "--to", "1,1", "--steps", "0")
    assert code == 1 and "--steps" in payload["message"]


def test_the_command_is_unsupported_off_windows(files, fake_command, monkeypatch):
    """Linux refuses first, in live mode or not, before any check."""
    monkeypatch.setattr(dragdrop, "WINDOWS", False)
    for live in ("--live", "--no-live"):
        code, payload = invoke(live, "drag-files", "gone.txt", "--to", "1,1")
        assert code == 1 and "Windows only" in payload["message"]
    assert fake_command == {}


def test_the_command_needs_a_target(files):
    result = runner.invoke(desktop(), ["--live", "drag-files", str(files[0])])
    assert result.exit_code != 0


# ------------------------------------------------------------ the real OLE parts


@pytest.mark.windows("the shell's data object and an IDropSource vtable, through OLE")
def test_the_shell_data_object_carries_the_files_as_cf_hdrop(files):
    import pythoncom
    import win32con

    pythoncom.OleInitialize()
    expected = dragdrop.check_files([str(f) for f in files])
    data = dragdrop.shell_data_object(expected)
    try:
        wrapped = pythoncom.ObjectFromAddress(data.value, pythoncom.IID_IDataObject)
        fmt = (win32con.CF_HDROP, None, pythoncom.DVASPECT_CONTENT, -1, pythoncom.TYMED_HGLOBAL)
        raw = wrapped.GetData(fmt).data
        (offset,) = struct.unpack("<I", raw[:4])
        names = [n for n in raw[offset:].decode("utf-16-le").split("\x00") if n]
        assert [n.lower() for n in names] == [p.lower() for p in expected]
        del wrapped
    finally:
        dragdrop.release(data)


@pytest.mark.windows("the shell parses the path")
def test_the_shell_data_object_refuses_a_path_it_cannot_parse(tmp_path):
    import pythoncom

    pythoncom.OleInitialize()
    with pytest.raises(PilotError, match="cannot parse"):
        dragdrop.shell_data_object([str(tmp_path / "gone.txt")])


def test_the_drop_source_drops_on_release_and_cancels_on_esc():
    cancel = threading.Event()
    source = dragdrop.DropSource(cancel)
    assert source.query_continue(False, dragdrop.MK_LBUTTON) == dragdrop.S_OK
    assert source.query_continue(False, 0) == dragdrop.DRAGDROP_S_DROP
    assert source.query_continue(True, dragdrop.MK_LBUTTON) == dragdrop.DRAGDROP_S_CANCEL
    cancel.set()
    assert source.query_continue(False, dragdrop.MK_LBUTTON) == dragdrop.DRAGDROP_S_CANCEL


def test_the_drop_source_answers_only_its_own_interfaces():
    import ctypes

    source = dragdrop.DropSource(threading.Event())
    query = source._object.vtbl.contents.QueryInterface
    out = ctypes.c_void_p()
    for iid in (dragdrop.IID_IDROPSOURCE, dragdrop.IID_IUNKNOWN):
        assert query(source.pointer, ctypes.addressof(iid), ctypes.byref(out)) == dragdrop.S_OK
        assert out.value == source.pointer.value
    refused = query(source.pointer, ctypes.addressof(dragdrop.IID_IDATAOBJECT), ctypes.byref(out))
    assert refused == dragdrop.E_NOINTERFACE and out.value is None
