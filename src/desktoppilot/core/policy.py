"""The live switch: whether a command may use the real pointer and keyboard.

Live mode simulates a real user: real pointer and keys, and a screen copy of
what the user sees. Background mode acts through UI Automation patterns and
captures the window itself, so it does not move the user's pointer, send
keystrokes or take the foreground. Background is the default: only `--live`,
or a fallback that says so in a `warning`, uses the real pointer and keys.

The switch is resolved once per command, in `commands.py`, and travels on
`AppContext.live`. There is no module-level state here.
"""

from __future__ import annotations

from typing import Any

from . import fallback
from .errors import PilotError
from .registry import AppContext

DEFAULT_LIVE = False
ENV_VAR = "PILOT_LIVE"

_TRUE = ("1", "true", "yes")
_FALSE = ("0", "false", "no")


def parse_env(value: str | None) -> bool | None:
    """`PILOT_LIVE` as a bool, None when it is unset or empty."""
    if value is None or not value.strip():
        return None
    text = value.strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise PilotError(f"{ENV_VAR} must be one of {_TRUE + _FALSE} (any case), got {value!r}")


def resolve_live(option: bool | None, env: str | None, profile: bool | None) -> bool:
    """The option wins, then the env value, then the profile, then the default."""
    if option is not None:
        return option
    from_env = parse_env(env)
    if from_env is not None:
        return from_env
    if profile is not None:
        return profile
    return DEFAULT_LIVE


def is_live(ctx: AppContext | None) -> bool:
    """No context counts as live: an internal caller with no command behind
    it acts as it did before the switch. A command always has a context,
    resolved with DEFAULT_LIVE (background)."""
    return ctx is None or getattr(ctx, "live", DEFAULT_LIVE)


def require_live(ctx: AppContext | None, command: str) -> None:
    """Refuse a command that only exists as real input unless live mode is
    on: it has no background route to fall back from."""
    if not is_live(ctx):
        raise PilotError(
            f"{command} moves the real pointer and has no background route: pass --live "
            f"(pilot <app> --live {command} ...) or set {ENV_VAR}=1"
        )


def note(ctx: AppContext | None, command: str, result: dict[str, Any], action: str) -> dict:
    """Mark a result whose action used the real pointer or keyboard.

    In live mode that was asked for: `input` is "live" and nothing else. In
    background mode the action had no background route and fell back: the
    result also gets a `warning`, and the journal gets a `live_input` line.
    """
    result["input"] = "live"
    if is_live(ctx):
        return result
    warning = (
        f"{action} used real input (pointer, keyboard or foreground): it has no background route. "
        "Pass --live to make it explicit."
    )
    previous = result.get("warning")
    result["warning"] = f"{previous}; {warning}" if previous else warning
    fallback.record(ctx, "live_input", command, action)
    return result


def note_background(result: dict[str, Any]) -> dict:
    """Mark a result whose action used no real input."""
    result["input"] = "background"
    return result
