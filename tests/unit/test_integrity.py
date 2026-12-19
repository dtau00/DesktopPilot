"""Integrity levels and `app launch --medium`, against a faked token API."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from desktoppilot.core import apps, commands, integrity, paths
from desktoppilot.core.errors import PilotError
from desktoppilot.core.profiles import Profile
from desktoppilot.core.registry import Registry

runner = CliRunner()


@pytest.mark.parametrize(
    ("rid", "name"),
    [
        (None, None),
        (0x0000, "untrusted"),
        (0x1000, "low"),
        (0x2000, "medium"),
        (0x2100, "medium-plus"),
        (0x2FFF, "medium-plus"),
        (0x3000, "high"),
        (0x4000, "system"),
        (0x5000, "protected"),
    ],
)
def test_level_name(rid, name):
    assert integrity.level_name(rid) == name


def test_env_block_is_sorted_without_case_and_double_ended():
    block = integrity.env_block({"b": "2", "A": "1", "c": "x=y"})
    assert block == "A=1\0b=2\0c=x=y\0\0"


class FakeNative:
    def __init__(self, rids):
        self.rids = rids
        self.started = []

    def integrity_rid(self, pid):
        return self.rids.get(pid)

    def create_with_shell_token(self, command_line, env_block):
        self.started.append((command_line, env_block))
        return 777


@pytest.fixture
def tokens(monkeypatch):
    native = FakeNative({1: 0x3000, 2: 0x2000, 3: 0x3000, 4: 0x4000})
    monkeypatch.setattr(integrity, "_native", native)
    monkeypatch.setattr(integrity, "WINDOWS", True)
    monkeypatch.setattr(integrity.os, "getpid", lambda: 1)
    return native


def test_level_and_rid(tokens):
    assert integrity.level(2) == "medium" and integrity.rid(4) == 0x4000
    assert integrity.level(99) is None and integrity.level(0) is None


def test_below_us_names_only_lower_levels(tokens):
    assert integrity.below_us([2, 3, 4, 99]) == [2]


def test_nothing_is_below_a_medium_caller(tokens, monkeypatch):
    monkeypatch.setattr(integrity.os, "getpid", lambda: 2)
    assert integrity.below_us([2, 3]) == [] and integrity.needs_drop() is False


def test_an_elevated_caller_needs_the_drop(tokens):
    assert integrity.needs_drop() is True


def test_start_medium_passes_a_quoted_command_line(tokens):
    started = integrity.start_medium([r"C:\Program Files\app.exe", "/n", "a b"], {"X": "1"})
    assert started.pid == 777
    assert tokens.started == [('"C:\\Program Files\\app.exe" /n "a b"', "X=1\0\0")]


def test_off_windows_there_is_no_level_and_no_medium_start(tokens, monkeypatch):
    monkeypatch.setattr(integrity, "WINDOWS", False)
    assert integrity.level(2) is None and integrity.below_us([2]) == []
    with pytest.raises(PilotError, match="Windows only"):
        integrity.start_medium(["app"], {})
    assert tokens.started == []


# ------------------------------------------------------------ app launch --medium


@pytest.fixture
def fake_app(tmp_path, monkeypatch, tokens):
    exe = tmp_path / "fake.exe"
    exe.write_bytes(b"")
    profile = Profile(name="fake", exe=[str(exe)], ready_timeout=0.2)
    running: list[int] = []
    popen = []
    monkeypatch.setattr(paths, "SESSION_DIR", tmp_path / "sessions")
    monkeypatch.setattr(apps, "pids", lambda profile: list(running))
    monkeypatch.setattr(apps, "all_pids", lambda profile: list(running))
    monkeypatch.setattr(apps, "memory", lambda profile, rows=None: dict.fromkeys(running, 0))
    monkeypatch.setattr(apps.procs, "tasklist", lambda image: [])
    monkeypatch.setattr(apps, "_self_and_ancestors", lambda: {1})
    monkeypatch.setattr(apps, "windows", lambda profile, **k: [])
    monkeypatch.setattr(apps, "main_hwnd", lambda profile, **k: 99)
    monkeypatch.setattr(apps.win32process, "GetWindowThreadProcessId", lambda hwnd: (0, 0))
    monkeypatch.setattr(apps, "WINDOWS", True)

    def fake_popen(*a, **k):
        popen.append(a)
        return integrity.Started(555)

    monkeypatch.setattr(apps.subprocess, "Popen", fake_popen)
    tree = commands.build_app_cli("fake", profile, Registry())
    return tree, running, popen


def launch(tree, *args):
    result = runner.invoke(tree, ["app", "launch", "--no-pin-size", *args])
    return result.exit_code, json.loads(result.output)


def test_medium_from_an_elevated_pilot_uses_the_shell_token(fake_app, tokens):
    tree, _, popen = fake_app
    code, payload = launch(tree, "--medium")
    assert code == 0, payload
    assert len(tokens.started) == 1 and popen == []
    assert payload["session"]["pid"] == 777


def test_medium_from_a_medium_pilot_starts_plainly(fake_app, tokens, monkeypatch):
    tree, _, popen = fake_app
    monkeypatch.setattr(integrity.os, "getpid", lambda: 2)
    code, payload = launch(tree, "--medium")
    assert code == 0, payload
    assert tokens.started == [] and len(popen) == 1


def test_without_medium_the_start_is_plain(fake_app, tokens):
    tree, _, popen = fake_app
    code, _ = launch(tree)
    assert code == 0 and tokens.started == [] and len(popen) == 1


def test_medium_off_windows_fails_before_any_kill(fake_app, tokens, monkeypatch):
    tree, running, popen = fake_app
    running.append(3)
    monkeypatch.setattr(apps, "WINDOWS", False)
    code, payload = launch(tree, "--medium", "--fresh")
    assert code == 1 and "Windows only" in payload["message"]
    assert running == [3] and popen == [] and tokens.started == []


def test_status_reports_each_pids_level(fake_app):
    tree, running, _ = fake_app
    running.extend([2, 3, 99])
    result = runner.invoke(tree, ["app", "status"])
    payload = json.loads(result.output)
    assert payload["integrity"] == {"2": "medium", "3": "high", "99": None}
