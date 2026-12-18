"""The live switch: how it is resolved, and how a result is marked."""

from __future__ import annotations

import json

import pytest
import typer
from typer.testing import CliRunner

from desktoppilot.core import commands, fallback, paths, policy, profiles
from desktoppilot.core.errors import PilotError
from desktoppilot.core.profiles import Profile
from desktoppilot.core.registry import AppContext, Registry

from .compat import PLAIN_APP

runner = CliRunner()


@pytest.fixture(autouse=True)
def state_dirs(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "SESSION_DIR", tmp_path / "sessions")
    monkeypatch.delenv(policy.ENV_VAR, raising=False)


def ctx(live: bool) -> AppContext:
    return AppContext(name=PLAIN_APP, profile=None, live=live)


# ------------------------------------------------------------------ resolve


@pytest.mark.parametrize(
    ("option", "env", "profile", "expected"),
    [
        (True, "0", False, True),
        (False, "1", True, False),
        (None, "0", True, False),
        (None, "1", False, True),
        (None, None, False, False),
        (None, None, True, True),
        (None, "", False, False),
        (None, "  ", True, True),
    ],
)
def test_option_beats_env_beats_profile(option, env, profile, expected):
    assert policy.resolve_live(option, env, profile) is expected


def test_nothing_set_gives_the_default():
    assert policy.resolve_live(None, None, None) is policy.DEFAULT_LIVE


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1", True),
        ("true", True),
        ("yes", True),
        ("TRUE", True),
        ("Yes", True),
        (" 1 ", True),
        ("0", False),
        ("false", False),
        ("no", False),
        ("FALSE", False),
        ("No", False),
    ],
)
def test_env_values(value, expected):
    assert policy.resolve_live(None, value, not expected) is expected


@pytest.mark.parametrize("value", ["2", "on", "off", "live", "y", "n"])
def test_a_bad_env_value_is_refused(value):
    with pytest.raises(PilotError, match="PILOT_LIVE"):
        policy.resolve_live(None, value, None)


def test_the_option_skips_a_bad_env_value():
    assert policy.resolve_live(True, "bogus", None) is True


def test_no_context_counts_as_live():
    assert policy.is_live(None) is True
    assert policy.is_live(ctx(True)) is True
    assert policy.is_live(ctx(False)) is False


def test_the_context_defaults_to_live():
    assert AppContext(name="x", profile=None).live is True


# ------------------------------------------------------------------ note


def test_note_in_background_warns_and_journals():
    result = policy.note(ctx(False), "ui hover", {"ok": True}, "hover")

    assert result["input"] == "live"
    assert "hover" in result["warning"]
    assert "--live" in result["warning"]
    events = fallback.events(PLAIN_APP)
    assert len(events) == 1
    assert (events[0]["kind"], events[0]["command"], events[0]["detail"]) == (
        "live_input",
        "ui hover",
        "hover",
    )


def test_note_in_background_keeps_an_earlier_warning():
    result = policy.note(ctx(False), "ui hover", {"warning": "slow"}, "hover")
    assert result["warning"].startswith("slow; ")


def test_note_in_live_mode_adds_no_warning_and_no_journal_line():
    result = policy.note(ctx(True), "ui hover", {"ok": True}, "hover")

    assert result == {"ok": True, "input": "live"}
    assert fallback.events(PLAIN_APP) == []


def test_note_without_a_context_counts_as_live():
    assert policy.note(None, "ui hover", {}, "hover") == {"input": "live"}


def test_note_background_marks_the_input():
    assert policy.note_background({"ok": True}) == {"ok": True, "input": "background"}


def test_require_live_refuses_background_and_names_the_switch():
    with pytest.raises(PilotError, match=r"--live .*PILOT_LIVE=1") as caught:
        policy.require_live(ctx(False), "drag-files")
    assert "drag-files" in str(caught.value)


@pytest.mark.parametrize("context", [ctx(True), None])
def test_require_live_lets_live_mode_and_no_context_pass(context):
    policy.require_live(context, "drag-files")


# ------------------------------------------------------------------ profile


def _plugin_profile(tmp_path, monkeypatch, name: str, body: str):
    plugin = tmp_path / "plugins" / name
    plugin.mkdir(parents=True, exist_ok=True)
    (plugin / "profile.toml").write_text(body, encoding="utf-8")
    monkeypatch.setattr(profiles, "PLUGINS_DIR", tmp_path / "plugins")
    monkeypatch.setattr(profiles, "USER_DIR", tmp_path / "nope")


def test_profile_live_defaults_to_unset():
    assert Profile(name="ghost").live is None


@pytest.mark.parametrize(("text", "expected"), [("true", True), ("false", False)])
def test_profile_live_loads(tmp_path, monkeypatch, text, expected):
    _plugin_profile(tmp_path, monkeypatch, "widget", f'exe = ["w.exe"]\nlive = {text}\n')
    assert profiles.load("widget").live is expected


def test_profile_live_is_inherited(tmp_path, monkeypatch):
    _plugin_profile(tmp_path, monkeypatch, "parent", 'exe = ["p.exe"]\nlive = false\n')
    _plugin_profile(tmp_path, monkeypatch, "child", 'extends = "parent"\n')
    assert profiles.load("child").live is False


@pytest.mark.parametrize("text", ['"yes"', "1", "0"])
def test_profile_live_must_be_a_bool(tmp_path, monkeypatch, text):
    _plugin_profile(tmp_path, monkeypatch, "widget", f'exe = ["w.exe"]\nlive = {text}\n')
    with pytest.raises(PilotError, match="live must be true or false"):
        profiles.load("widget")


# ------------------------------------------------------------------ CLI


def peek(profile: Profile | None, *args: str):
    """Run a command that prints the live switch its context got."""
    tree = commands.build_app_cli("widget", profile, Registry())

    @tree.command("peek")
    def _peek(typer_ctx: typer.Context):
        commands.emit({"live": typer_ctx.obj.live})

    return runner.invoke(tree, [*args, "peek"])


def live_of(result) -> bool:
    assert result.exit_code == 0, result.output
    return json.loads(result.output)["live"]


def test_the_default_is_background():
    assert policy.DEFAULT_LIVE is False


@pytest.mark.parametrize("profile", [None, Profile(name="widget")])
def test_cli_nothing_set_is_background(profile):
    assert live_of(peek(profile)) is False


@pytest.mark.parametrize("option", ["--live", "--no-live"])
def test_cli_option_alone_sets_the_switch(option):
    assert live_of(peek(None, option)) is (option == "--live")


@pytest.mark.parametrize(("env", "expected"), [("1", True), ("0", False), ("", False)])
def test_cli_env_alone_sets_the_switch(monkeypatch, env, expected):
    monkeypatch.setenv(policy.ENV_VAR, env)
    assert live_of(peek(None)) is expected


def test_cli_profile_live_true_is_live():
    assert live_of(peek(Profile(name="widget", live=True))) is True


def test_a_loaded_profile_with_live_true_is_live(tmp_path, monkeypatch):
    _plugin_profile(tmp_path, monkeypatch, "widget", 'exe = ["w.exe"]\nlive = true\n')
    assert live_of(peek(profiles.load("widget"))) is True


def test_cli_option_beats_env_and_profile(monkeypatch):
    monkeypatch.setenv(policy.ENV_VAR, "1")
    assert live_of(peek(Profile(name="widget", live=True), "--no-live")) is False
    monkeypatch.setenv(policy.ENV_VAR, "0")
    assert live_of(peek(Profile(name="widget", live=False), "--live")) is True


def test_cli_env_beats_profile(monkeypatch):
    monkeypatch.setenv(policy.ENV_VAR, "no")
    assert live_of(peek(Profile(name="widget", live=True))) is False


def test_cli_profile_beats_default():
    assert live_of(peek(Profile(name="widget", live=False))) is False


def test_cli_bad_env_value_is_a_json_error(monkeypatch):
    monkeypatch.setenv(policy.ENV_VAR, "maybe")
    result = peek(None)
    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["error"] == "PilotError"
    assert "PILOT_LIVE" in payload["message"]


# ------------------------------------------------------------ pytest option


LIVE_TEST = """
def test_live(pilot):
    assert pilot.live is {expected}
"""


@pytest.mark.parametrize(
    ("option", "env", "expected"),
    [
        ("--pilot-live", "0", True),
        ("--pilot-no-live", "1", False),
        (None, "0", False),
        (None, "1", True),
        (None, None, policy.DEFAULT_LIVE),
    ],
    ids=["live-beats-env", "no-live-beats-env", "env-off", "env-on", "default"],
)
def test_the_pytest_option_sets_the_live_switch(pytester, monkeypatch, option, env, expected):
    from desktoppilot.core import pytest_plugin

    monkeypatch.setattr(pytest_plugin, "_watch", lambda name: None)
    monkeypatch.setattr(pytest_plugin.apps, "pids", lambda profile: [])
    monkeypatch.setattr(pytest_plugin.apps, "launched_here", lambda profile: True)
    monkeypatch.setattr(pytest_plugin.dialogs, "close_all", lambda pids, **k: [])
    if env is not None:
        monkeypatch.setenv(policy.ENV_VAR, env)
    pytester.makepyfile(LIVE_TEST.format(expected=expected))
    args = ["--app", PLAIN_APP, "-p", "no:cacheprovider", *([option] if option else [])]
    pytester.inline_run(*args).assertoutcome(passed=1)


@pytest.mark.parametrize(
    ("option", "expected"), [(None, False), (True, True), (False, False)], ids=str
)
def test_the_pytest_context_falls_back_to_the_profile(monkeypatch, option, expected):
    from desktoppilot.core import pytest_plugin

    profile = Profile(name="myapp", exe=["myapp.exe"], live=False)
    monkeypatch.setattr(pytest_plugin.profiles, "load", lambda name: profile)
    assert pytest_plugin.app_context("myapp", live=option).live is expected
