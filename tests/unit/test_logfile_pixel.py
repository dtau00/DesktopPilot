"""`logfile` (a log after a marker) and `pixel` (screen colours). Plain files
and a faked screen read; no desktop."""

from __future__ import annotations

import json
import threading

import pytest
from typer.testing import CliRunner

from desktoppilot.core import cmd_window, commands, logfile, paths, policy
from desktoppilot.core.errors import PilotError, Timeout
from desktoppilot.core.registry import Registry

runner = CliRunner()


@pytest.fixture(autouse=True)
def state_dirs(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "SESSION_DIR", tmp_path / "sessions")
    monkeypatch.delenv(policy.ENV_VAR, raising=False)


@pytest.fixture
def log(tmp_path):
    path = tmp_path / "app.log"
    path.write_bytes(b"old INFO one\nold ERROR two\n")
    return path


def append(path, text: str) -> None:
    with open(path, "ab") as handle:
        handle.write(text.encode("utf-8"))


# ------------------------------------------------------------ logfile


def test_mark_is_the_size_now(log):
    assert logfile.mark(str(log)) == {
        "file": str(log),
        "offset": log.stat().st_size,
        "exists": True,
    }


def test_mark_of_a_missing_file_is_zero(tmp_path):
    missing = tmp_path / "none.log"
    assert logfile.mark(str(missing)) == {"file": str(missing), "offset": 0, "exists": False}


def test_since_reads_only_what_came_after_the_mark(log):
    offset = logfile.mark(str(log))["offset"]
    append(log, "new INFO three\n\nnew ERROR four\n")
    result = logfile.since(str(log), offset)
    assert result["lines"] == ["new INFO three", "new ERROR four"]
    assert result["count"] == 2 and result["reset"] is False and result["truncated"] is False
    assert result["end"] == log.stat().st_size and result["offset"] == offset


@pytest.mark.parametrize(
    ("pattern", "ignore_case", "lines"),
    [
        ("ERROR", False, ["new ERROR four"]),
        ("error", False, []),
        ("error", True, ["new ERROR four"]),
        (r"t\w+e", False, ["new INFO three"]),
    ],
)
def test_since_greps(log, pattern, ignore_case, lines):
    offset = logfile.mark(str(log))["offset"]
    append(log, "new INFO three\nnew ERROR four\n")
    assert (
        logfile.since(str(log), offset, pattern=pattern, ignore_case=ignore_case)["lines"] == lines
    )


def test_since_holds_back_a_line_that_has_not_ended(log):
    offset = logfile.mark(str(log))["offset"]
    append(log, "done\nhalf")
    first = logfile.since(str(log), offset)
    assert first["lines"] == ["done"]
    append(log, " a line\n")
    assert logfile.since(str(log), first["end"])["lines"] == ["half a line"]


def test_since_reads_a_shorter_file_from_the_start(log):
    offset = logfile.mark(str(log))["offset"]
    log.write_bytes(b"rotated\n")
    result = logfile.since(str(log), offset)
    assert result["reset"] is True and result["lines"] == ["rotated"]


def test_since_keeps_the_last_lines_and_counts_all(log):
    append(log, "".join(f"line {i}\n" for i in range(5)))
    result = logfile.since(str(log), 0, pattern="line", limit=2)
    assert result["lines"] == ["line 3", "line 4"]
    assert result["count"] == 5 and result["truncated"] is True


def test_since_reads_utf16_with_a_bom(tmp_path):
    path = tmp_path / "wide.log"
    path.write_bytes("first\nsecond\n".encode("utf-16"))
    assert logfile.since(str(path), 0)["lines"] == ["first", "second"]


def test_since_reads_utf16_after_a_mark(tmp_path):
    path = tmp_path / "wide.log"
    path.write_bytes("first\n".encode("utf-16"))
    offset = logfile.mark(str(path))["offset"]
    with open(path, "ab") as handle:
        handle.write("second\nthi".encode("utf-16-le"))
    result = logfile.since(str(path), offset)
    assert result["lines"] == ["second"]
    with open(path, "ab") as handle:
        handle.write("rd\n".encode("utf-16-le"))
    assert logfile.since(str(path), result["end"])["lines"] == ["third"]


def test_since_on_a_missing_file_is_empty(tmp_path):
    result = logfile.since(str(tmp_path / "none.log"), 0)
    assert result["lines"] == [] and result["end"] == 0 and result["reset"] is False


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"offset": -1}, "--offset"),
        ({"offset": 0, "limit": 0}, "--limit"),
        ({"offset": 0, "pattern": "("}, "regular expression"),
    ],
)
def test_since_refuses(log, kwargs, message):
    offset = kwargs.pop("offset")
    with pytest.raises(PilotError, match=message):
        logfile.since(str(log), offset, **kwargs)


def test_wait_returns_when_a_matching_line_comes(log):
    offset = logfile.mark(str(log))["offset"]
    timer = threading.Timer(0.2, append, (log, "noise\nREADY now\n"))
    timer.start()
    try:
        result = logfile.wait(str(log), offset, pattern="READY", timeout=5)
    finally:
        timer.cancel()
    assert result["lines"] == ["READY now"] and result["waited_s"] > 0


def test_wait_ignores_a_match_before_the_mark(log):
    offset = logfile.mark(str(log))["offset"]
    with pytest.raises(Timeout, match="ERROR"):
        logfile.wait(str(log), offset, pattern="ERROR", timeout=0)


def test_wait_refuses_a_bad_regex_at_once(log):
    with pytest.raises(PilotError, match="regular expression"):
        logfile.wait(str(log), 0, pattern="[", timeout=30)


# ------------------------------------------------------------ pixel

COLOURS = {(1, 2): (255, 255, 255), (3, 4): (0, 128, 255)}


@pytest.mark.parametrize(
    ("text", "rgb"),
    [("255,255,255", (255, 255, 255)), ("#0080ff", (0, 128, 255)), ("0080FF", (0, 128, 255))],
)
def test_parse_rgb(text, rgb):
    assert cmd_window.parse_rgb(text) == rgb


@pytest.mark.parametrize("text", ["", "1,2", "1,2,256", "-1,0,0", "#12345", "#gg0000", "a,b,c"])
def test_parse_rgb_refuses(text):
    with pytest.raises(PilotError, match="R,G,B"):
        cmd_window.parse_rgb(text)


# ------------------------------------------------------------ the commands


def desktop():
    return commands.build_app_cli("desktop", None, Registry())


def invoke(*args):
    result = runner.invoke(desktop(), ["--no-shot", *args])
    return result.exit_code, json.loads(result.output)


def documented(*args) -> str:
    return runner.invoke(desktop(), [*args, "--help"], env={"COLUMNS": "400"}).output


def contract(command, payload, keys):
    text = documented(*command)
    assert [k for k in keys if k not in text] == [], "documented"
    assert [k for k in keys if k not in payload] == [], "emitted"


def test_logfile_commands_contract(log):
    code, marked = invoke("logfile", "mark", str(log))
    assert code == 0
    contract(["logfile", "mark"], marked, ["file", "offset", "exists"])
    append(log, "x ERROR y\n")
    since_keys = ["file", "offset", "end", "reset", "count", "lines", "truncated"]
    code, read = invoke("logfile", "since", str(log), "--offset", str(marked["offset"]))
    assert code == 0 and read["lines"] == ["x ERROR y"]
    contract(["logfile", "since"], read, since_keys)
    code, waited = invoke(
        "logfile", "wait", str(log), "--offset", str(marked["offset"]), "--grep", "error", "-i"
    )
    assert code == 0 and waited["count"] == 1
    contract(["logfile", "wait"], waited, [*since_keys, "waited_s"])


def test_logfile_wait_needs_a_grep(log):
    result = runner.invoke(desktop(), ["logfile", "wait", str(log), "--offset", "0"])
    assert result.exit_code != 0


@pytest.fixture
def screen(monkeypatch):
    seen = []

    def read(x, y):
        seen.append((x, y))
        return COLOURS[(x, y)]

    monkeypatch.setattr(cmd_window, "read_pixel", read)
    return seen


def test_pixel_reads_each_point(screen):
    code, payload = invoke("pixel", "1,2", "3,4")
    assert code == 0, payload
    assert payload == {
        "pixels": [
            {"point": [1, 2], "rgb": [255, 255, 255], "hex": "#ffffff"},
            {"point": [3, 4], "rgb": [0, 128, 255], "hex": "#0080ff"},
        ]
    }
    contract(["pixel"], payload, ["pixels"])
    contract(["pixel"], payload["pixels"][0], ["point", "rgb", "hex"])


@pytest.mark.parametrize(
    ("option", "colour"), [("--until", "0,128,255"), ("--until-not", "#ffffff")]
)
def test_pixel_waits_for_a_change(monkeypatch, option, colour):
    frames = iter([(255, 255, 255)] * 3 + [(0, 128, 255)] * 10)
    monkeypatch.setattr(cmd_window, "read_pixel", lambda x, y: next(frames))
    code, payload = invoke("pixel", "1,2", option, colour, "--interval", "0")
    assert code == 0, payload
    assert payload["pixels"][0]["rgb"] == [0, 128, 255] and payload["waited_ms"] >= 0
    contract(["pixel"], payload, ["pixels", "waited_ms"])


def test_pixel_wait_times_out(screen):
    code, payload = invoke("pixel", "1,2", "--until-not", "255,255,255", "--timeout", "0")
    assert code == 1 and payload["error"] == "Timeout"


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["1,2", "--until", "0,0,0", "--until-not", "1,1,1"], "not both"),
        (["1,2", "3,4", "--until", "0,0,0"], "one point"),
        (["1;2"], "'X,Y'"),
        (["1,2", "--until", "red"], "R,G,B"),
    ],
)
def test_pixel_refuses(screen, args, message):
    code, payload = invoke("pixel", *args)
    assert code == 1 and message in payload["message"]
