"""`window` (Win32 window state: info, list, wait, move; the taskbar), `logfile` (an app
log after a marker) and `pixel` (screen colours at points)."""

from __future__ import annotations

import time

import typer

from . import apps, logfile, policy, taskbar, ui, winstate
from .commands import SELECTOR_HELP, app_context, run, run_for
from .errors import PilotError
from .profiles import Profile
from .registry import AppContext
from .util import wait_until

SELECTOR_ARG = typer.Argument(
    None,
    metavar="[SELECTOR]",
    help="The element whose nearest window to read; default the app's main window. "
    + SELECTOR_HELP,
)
HWND_OPTION = typer.Option(None, "--hwnd", help="This window exactly.")
FOREGROUND_OPTION = typer.Option(False, "--foreground", help="The foreground window.")
CLASS_OPTION = typer.Option(None, "--class", help="Window class, exact (case ignored).")
TITLE_OPTION = typer.Option(None, "--title", help="Part of the window title (case ignored).")
PID_OPTION = typer.Option(None, "--pid", help="Only this process; repeatable.")
POINTS_ARG = typer.Argument(..., metavar="X,Y...", help="Screen points.")
UNTIL_OPTION = typer.Option(
    None,
    "--until",
    help=f"A condition; repeatable, all must hold: {', '.join(winstate.CONDITIONS)}.",
)
TIMEOUT_OPTION = typer.Option(ui.DEFAULT_TIMEOUT, help="Seconds to wait for the selector.")


def nearest_window(control) -> int:
    """The window of the element, or of its nearest windowed ancestor."""
    while control:
        handle = control.NativeWindowHandle
        if handle:
            return handle
        control = control.GetParentControl()
    raise PilotError("the element has no window of its own, nor any ancestor")


def selector_target(actx: AppContext, selector: str | None, timeout: float):
    if selector is None and actx.profile is None:
        return None
    target = selector or "app"
    return lambda: nearest_window(ui.find(target, actx, timeout=timeout))


def window_group(profile: Profile | None) -> typer.Typer:
    group = typer.Typer(
        help="Win32 window state: cloaked, topmost, z order, owner, foreground. "
        "info, list and wait read only. Windows only."
    )

    @group.command("info")
    def window_info(
        ctx: typer.Context,
        selector: str = SELECTOR_ARG,
        hwnd: int = HWND_OPTION,
        foreground: bool = FOREGROUND_OPTION,
        at: str = typer.Option(
            None,
            "--at",
            help="'X,Y' screen point: the window a user sees there, and the deepest window.",
        ),
        cls: str = CLASS_OPTION,
        title: str = TITLE_OPTION,
        timeout: float = TIMEOUT_OPTION,
    ):
        """One window's state, read only (no input, no foreground). Name it one way: SELECTOR (its element's nearest window; default the app's main window), --hwnd, --foreground, --at X,Y (the top shown window at the point, the desktop left out) or --class/--title (the top shown top-level window that matches). `pilot desktop` has no default. Windows only. JSON: hwnd, class, title, pid, process, integrity (untrusted|low|medium|medium-plus|high|system|protected|null), visible, cloaked (DWMWA_CLOAKED; 0 = not cloaked), topmost, minimized, maximized, enabled, rect \\[left, top, right, bottom], kind (child|popup|overlapped), parent (a child's parent, else null), root (its top-level window), owner, root_owner, z (root's place in EnumWindows order, 0 = top), z_shown (the same among shown windows; null when root is not shown), foreground (root is the foreground window). With --at instead: point \\[x, y], window (those keys, or null), deepest (hwnd, class, title of the deepest window there, or null)."""

        def body():
            winstate.ensure_supported()
            actx = app_context(ctx)
            if at is not None:
                if selector or hwnd is not None or foreground or cls or title:
                    raise PilotError("--at names the window by itself; drop the other target")
                return winstate.at_point(*winstate.parse_point(at))
            target = winstate.resolve(
                hwnd=hwnd,
                foreground=foreground,
                at=None,
                cls=cls,
                title=title,
                selector_hwnd=selector_target(actx, selector, timeout),
                selector_given=selector is not None,
            )
            return winstate.describe(target)

        run(body)

    @group.command("list")
    def window_list(
        ctx: typer.Context,
        pid: list[int] = PID_OPTION,
        process: str = typer.Option(
            None, "--process", help="Only this image, e.g. notepad.exe ('.exe' optional)."
        ),
        cls: str = CLASS_OPTION,
        title: str = TITLE_OPTION,
        hidden: bool = typer.Option(
            False, "--hidden", help="Also hidden, cloaked and minimized windows."
        ),
        any_app: bool = typer.Option(
            False, "--any-app", help="Every process's windows, not only this app's."
        ),
    ):
        """Top-level windows in z order, top first, read only. Default: the shown ones (visible, not cloaked, not minimized) of this app's processes (`pilot desktop`: of every process). Windows only. JSON: count, windows (each as `window info`)."""

        def body():
            winstate.ensure_supported()
            actx = app_context(ctx)
            pids: set[int] | None = set(pid) if pid else None
            if pids is None and not any_app and actx.profile is not None and not process:
                pids = set(apps.pids(actx.profile))
            found = winstate.listing(
                pids=pids, process=process, cls=cls, title=title, hidden=hidden
            )
            return {"count": len(found), "windows": found}

        run(body)

    @group.command("wait")
    def window_wait(
        ctx: typer.Context,
        selector: str = SELECTOR_ARG,
        until: list[str] = UNTIL_OPTION,
        above: int = typer.Option(
            None, "--above", help="Also wait until it is above this window in z order (an hwnd)."
        ),
        below: int = typer.Option(
            None, "--below", help="Also wait until it is below this window in z order (an hwnd)."
        ),
        hwnd: int = HWND_OPTION,
        foreground: bool = typer.Option(
            False, "--foreground", help="The window that is in the foreground at the start."
        ),
        cls: str = CLASS_OPTION,
        title: str = TITLE_OPTION,
        timeout: float = typer.Option(10.0, help="Seconds to wait for the condition."),
        interval: float = typer.Option(0.05, help="Seconds between two looks."),
    ):
        """Wait until a window meets every --until condition (and, with --above or --below, its top-level window is above or below the other one in z order), read only: an assert with a timeout. The window is named as for `info` (no --at), once at the start; then it polls. shown = visible, not cloaked, not minimized; normal = neither minimized nor maximized; gone = destroyed. A timeout fails with `Timeout`, and its `details` hold the last look (the same keys). Windows only. JSON: window (as `window info`; null when gone), until (the list), waited_s, other (hwnd, z; with --above or --below)."""

        def body():
            winstate.ensure_supported()
            for condition in until or []:
                winstate.check_condition(condition)
            actx = app_context(ctx)
            target = winstate.resolve(
                hwnd=hwnd,
                foreground=foreground,
                at=None,
                cls=cls,
                title=title,
                selector_hwnd=selector_target(actx, selector, ui.DEFAULT_TIMEOUT),
                selector_given=selector is not None,
            )
            return winstate.wait_for(
                target,
                list(until or []),
                timeout=timeout,
                interval=interval,
                above=above,
                below=below,
            )

        run(body)

    @group.command("move")
    def window_move(
        ctx: typer.Context,
        selector: str = SELECTOR_ARG,
        rect: str = typer.Option(
            None, "--rect", help="'X,Y,W,H' in physical screen pixels (not DIPs)."
        ),
        state: str = typer.Option(
            None, "--state", help=f"One of {', '.join(winstate.STATES)}; applied before --rect."
        ),
        hwnd: int = HWND_OPTION,
        cls: str = CLASS_OPTION,
        title: str = TITLE_OPTION,
        timeout: float = TIMEOUT_OPTION,
    ):
        """Move or resize a window, or set its state. The window is named as for `info` (no --at, no --foreground). --rect and --state minimized never take the foreground; --state maximized and normal do (Windows activates the window), with `input: live` and, in background mode, a `warning`. For a size in DIPs use `app resize`. Windows only. JSON: window (as `window info`, after the move), moved, state, input."""

        def body():
            winstate.ensure_supported()
            actx = app_context(ctx)
            box = winstate.parse_rect(rect) if rect is not None else None
            target = winstate.resolve(
                hwnd=hwnd,
                foreground=False,
                at=None,
                cls=cls,
                title=title,
                selector_hwnd=selector_target(actx, selector, timeout),
                selector_given=selector is not None,
            )
            took = winstate.move(target, box, state)
            result = {
                "window": winstate.describe(target),
                "moved": box is not None,
                "state": state,
            }
            if took:
                return policy.note(actx, "window move", result, f"window move --state {state}")
            return policy.note_background(result)

        run_for(ctx, "window move", body)

    @group.command("taskbar")
    def window_taskbar():
        """List the app buttons on the Windows 11 taskbar, read only, over UI Automation. `running` is the window count, 0 for a pinned app that does not run, null when the button name is in a form pilot does not know (another language). The Windows 10 taskbar lists no buttons. Windows only. JSON: buttons (name, app, appid, running, rect)."""
        run(lambda: {"buttons": taskbar.buttons()})

    @group.command("taskbar-click")
    def window_taskbar_click(
        ctx: typer.Context,
        app: str = typer.Argument(
            ...,
            metavar="APP",
            help="The app name on the button (exact wins), or part of it or of its appid.",
        ),
        timeout: float = typer.Option(5.0, help="Seconds to wait for the foreground to change."),
    ):
        """Bring an app's window to the front as a user does: a click on its taskbar button with the real pointer, then a wait until another window is in the foreground. Refuses a pinned app that does not run (a click starts it) and a button with more than one window (a click opens the thumbnails). A click on the button of the app that is already in the front minimizes it. A timeout fails with `Timeout`, and its `details` hold the same keys. Live only: without --live (or PILOT_LIVE=1) it fails and clicks nothing. Windows 11 only. JSON: button (as `window taskbar`), before (the foreground hwnd before), foreground (as `window info`; null when gone), waited_s, input (live)."""

        def body():
            taskbar.ensure_supported()
            actx = app_context(ctx)
            policy.require_live(actx, "window taskbar-click")
            result = taskbar.activate(app, timeout=timeout)
            return policy.note(actx, "window taskbar-click", result, "window taskbar-click")

        run_for(ctx, "window taskbar-click", body)

    return group


def logfile_group() -> typer.Typer:
    group = typer.Typer(
        help="An app's log file after a marker: mark, then since or wait. Any text log."
    )

    @group.command("mark")
    def logfile_mark(
        path: str = typer.Argument(..., metavar="FILE", help="The log file."),
    ):
        """Mark where the log ends now, before the action. Pass the offset to `since` or `wait`. A missing file gives offset 0. JSON: file, offset, exists."""
        run(lambda: logfile.mark(path))

    @group.command("since")
    def logfile_since(
        path: str = typer.Argument(..., metavar="FILE", help="The log file."),
        offset: int = typer.Option(..., "--offset", help="The offset `mark` gave."),
        grep: str = typer.Option(None, "--grep", help="Only lines this regex matches."),
        ignore_case: bool = typer.Option(False, "--ignore-case", "-i", help="Regex ignores case."),
        limit: int = typer.Option(logfile.DEFAULT_LIMIT, help="Keep the last N lines."),
    ):
        """The lines written after the offset; blank lines dropped. A line counts once it ends with a newline. A file now shorter than the offset was rotated or truncated: it is read from the start (reset). UTF-8, or UTF-16 LE with a BOM. JSON: file, offset, end (the next offset), reset, count (all matches), lines (the last --limit), truncated."""
        run(lambda: logfile.since(path, offset, pattern=grep, ignore_case=ignore_case, limit=limit))

    @group.command("wait")
    def logfile_wait(
        path: str = typer.Argument(..., metavar="FILE", help="The log file."),
        offset: int = typer.Option(..., "--offset", help="The offset `mark` gave."),
        grep: str = typer.Option(..., "--grep", help="The regex a new line must match."),
        ignore_case: bool = typer.Option(False, "--ignore-case", "-i", help="Regex ignores case."),
        limit: int = typer.Option(logfile.DEFAULT_LIMIT, help="Keep the last N lines."),
        timeout: float = typer.Option(30.0, help="Seconds to wait."),
    ):
        """Wait until a line after the offset matches --grep; a timeout fails with `Timeout`. JSON: file, offset, end, reset, count, lines, truncated (as `since`), waited_s."""
        run(
            lambda: logfile.wait(
                path,
                offset,
                pattern=grep,
                ignore_case=ignore_case,
                limit=limit,
                timeout=timeout,
            )
        )

    return group


def parse_rgb(text: str) -> tuple[int, int, int]:
    raw = text.strip().lstrip("#")
    try:
        if "," in raw:
            parts = tuple(int(p) for p in raw.split(","))
        elif len(raw) == 6:
            parts = tuple(int(raw[i : i + 2], 16) for i in (0, 2, 4))
        else:
            parts = ()
    except ValueError:
        parts = ()
    if len(parts) != 3 or not all(0 <= p <= 255 for p in parts):
        raise PilotError(f"a colour is 'R,G,B' (0-255) or '#RRGGBB'; got {text!r}")
    return parts  # type: ignore[return-value]


def read_pixel(x: int, y: int) -> tuple[int, int, int]:
    return ui.capture_rect(x, y, 1, 1).getpixel((0, 0))[:3]


def pixel_entry(x: int, y: int, rgb: tuple[int, int, int]) -> dict:
    return {"point": [x, y], "rgb": list(rgb), "hex": "#{:02x}{:02x}{:02x}".format(*rgb)}


def add_pixel_command(root: typer.Typer) -> None:
    @root.command("pixel", short_help="Screen colour at points; or wait for one to change.")
    def pixel_cmd(
        points: list[str] = POINTS_ARG,
        until: str = typer.Option(
            None, "--until", help="Wait until the (one) point shows this colour: R,G,B or #RRGGBB."
        ),
        until_not: str = typer.Option(
            None, "--until-not", help="Wait until the (one) point no longer shows this colour."
        ),
        timeout: float = typer.Option(5.0, help="Seconds to wait with --until or --until-not."),
        interval: float = typer.Option(0.01, help="Seconds between two looks."),
    ):
        """The colour of the screen at each point, as a user sees it (a screen copy: a window on top shows). Read only. With --until or --until-not it polls one point, to time a visual change (e.g. a panel that closes); a timeout fails with `Timeout`. JSON: pixels (each point \\[x, y], rgb \\[r, g, b], hex); with a wait also waited_ms."""

        def body():
            parsed = [winstate.parse_point(p) for p in points]
            if until is not None and until_not is not None:
                raise PilotError("give --until or --until-not, not both")
            if until is None and until_not is None:
                return {"pixels": [pixel_entry(x, y, read_pixel(x, y)) for x, y in parsed]}
            if len(parsed) != 1:
                raise PilotError("a wait watches one point; give one X,Y")
            (x, y) = parsed[0]
            want = parse_rgb(until or until_not)
            seen: list[tuple[int, int, int]] = []
            started = time.monotonic()

            def look() -> bool:
                rgb = read_pixel(x, y)
                seen[:] = [rgb]
                return (rgb == want) if until is not None else (rgb != want)

            wanted = f"#{want[0]:02x}{want[1]:02x}{want[2]:02x}"
            what = f"{x},{y} to {'show' if until else 'stop showing'} {wanted}"
            wait_until(look, timeout=timeout, interval=interval, what=what)
            return {
                "pixels": [pixel_entry(x, y, seen[0])],
                "waited_ms": round((time.monotonic() - started) * 1000),
            }

        run(body)
