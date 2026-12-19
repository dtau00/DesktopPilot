"""`logfile`: the lines an app wrote to a log file after a marker.

`mark` gives the file's size now (the offset); `since` reads from that
offset. The file is opened shared, so an app that keeps it open for writing
is not disturbed. A file that is shorter than the offset was rotated or
truncated: `since` then reads it from the start and says `reset`.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

from .errors import PilotError
from .util import wait_until

DEFAULT_LIMIT = 200
POLL = 0.1


def mark(path: str) -> dict:
    """file, offset (the size now; 0 when it does not exist yet), exists."""
    file = Path(path)
    exists = file.is_file()
    return {
        "file": str(file),
        "offset": file.stat().st_size if exists else 0,
        "exists": exists,
    }


def compile_pattern(pattern: str | None, *, ignore_case: bool) -> re.Pattern | None:
    if pattern is None:
        return None
    try:
        return re.compile(pattern, re.IGNORECASE if ignore_case else 0)
    except re.error as exc:
        raise PilotError(f"--grep is not a valid regular expression: {exc}") from exc


UTF16_BOM = b"\xff\xfe"


def _read_from(file: Path, offset: int) -> tuple[str, int, bool]:
    """(the text from offset to the last line end, the end offset, reset)."""
    if not file.is_file():
        return "", 0, False
    size = file.stat().st_size
    reset = offset > size
    start = 0 if reset else offset
    with open(file, "rb") as handle:  # Python opens files shared for read and write
        wide = handle.read(2) == UTF16_BOM
        handle.seek(start)
        data = handle.read()
    newline = b"\n\x00" if wide else b"\n"
    cut = data.rfind(newline)
    while wide and cut >= 0 and (start + cut) % 2:
        cut = data.rfind(newline, 0, cut)
    # A line counts once it ends, so the next read never splits it.
    data = data[: cut + len(newline)] if cut >= 0 else b""
    if wide:
        text = data.decode("utf-16-le", errors="replace").lstrip("\ufeff")
    else:
        text = data.decode("utf-8-sig" if start == 0 else "utf-8", errors="replace")
    return text, start + len(data), reset


def since(
    path: str,
    offset: int,
    *,
    pattern: str | None = None,
    ignore_case: bool = False,
    limit: int = DEFAULT_LIMIT,
) -> dict:
    """The lines after `offset` (only those `pattern` matches, when given),
    the last `limit` of them. JSON: file, offset, end, reset, count, lines,
    truncated."""
    if offset < 0:
        raise PilotError(f"--offset is 0 or more; got {offset}")
    if limit < 1:
        raise PilotError(f"--limit is 1 or more; got {limit}")
    regex = compile_pattern(pattern, ignore_case=ignore_case)
    file = Path(path)
    text, end, reset = _read_from(file, offset)
    lines = [line for line in text.splitlines() if line.strip()]
    if regex is not None:
        lines = [line for line in lines if regex.search(line)]
    return {
        "file": str(file),
        "offset": offset,
        "end": end,
        "reset": reset,
        "count": len(lines),
        "lines": lines[-limit:],
        "truncated": len(lines) > limit,
    }


def wait(
    path: str,
    offset: int,
    *,
    pattern: str,
    ignore_case: bool = False,
    limit: int = DEFAULT_LIMIT,
    timeout: float = 30.0,
) -> dict:
    """Poll `since` until a line after `offset` matches; adds waited_s."""
    compile_pattern(pattern, ignore_case=ignore_case)
    started = time.monotonic()
    found: list[dict] = []

    def look() -> bool:
        result = since(path, offset, pattern=pattern, ignore_case=ignore_case, limit=limit)
        found[:] = [result]
        return result["count"] > 0

    wait_until(look, timeout=timeout, interval=POLL, what=f"a line matching {pattern!r} in {path}")
    return found[0] | {"waited_s": round(time.monotonic() - started, 3)}
