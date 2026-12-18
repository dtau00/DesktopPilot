"""Video frames of one window through Windows.Graphics.Capture.

WGC copies a window's own pixels even when other windows cover it, with no
yellow border and no pointer, so a recording does not need the window in
front. The `windows-capture` package runs the capture on a thread of its own
and calls back with each new frame; that callback only copies the bytes into
a one-slot buffer. `FrameSource.frames()`, on the caller's thread, hands out
frames at a fixed rate for ffmpeg's rawvideo input: the newest frame, or the
last one again when none came (a minimized or idle window sends none), cut
or padded to the size the window had at start, since rawvideo has one fixed
frame size.

Frames are BGRA, 4 bytes a pixel, rows top to bottom with no padding.
`windows_capture` is imported only when a capture starts, so this module
imports on Linux, where the package is not installed.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator

from .errors import PilotError
from .native import WINDOWS
from .util import wait_until

BYTES_PER_PIXEL = 4
# How long start() waits for the first frame, which gives the frame size.
FIRST_FRAME_TIMEOUT = 5.0


def fit(frame: bytes, width: int, height: int, to_width: int, to_height: int) -> bytes:
    """A BGRA frame of width x height as one of to_width x to_height: the
    top-left part is kept, what is past the new size is cut, and what is new
    is black."""
    if (width, height) == (to_width, to_height):
        return frame
    row_in = width * BYTES_PER_PIXEL
    row_out = to_width * BYTES_PER_PIXEL
    keep = min(row_in, row_out)
    pad = bytes(row_out - keep)
    rows = min(height, to_height)
    out = bytearray()
    for y in range(rows):
        start = y * row_in
        out += frame[start : start + keep]
        out += pad
    out += bytes(row_out * (to_height - rows))
    return bytes(out)


def paced[T](
    latest: Callable[[], T | None],
    fps: int,
    stopped: Callable[[], bool],
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], object] = time.sleep,
) -> Iterator[T]:
    """One item each 1/fps seconds until `stopped()`: what `latest()` gives,
    or the last item again when it gives None. Nothing is yielded before the
    first item. A consumer that falls behind gets the missed ticks at once
    (no sleep), so the count of items keeps up with the clock and the video
    keeps the real duration."""
    period = 1.0 / fps
    due = clock()
    last: T | None = None
    while not stopped():
        item = latest()
        if item is not None:
            last = item
        if last is not None:
            yield last
        due += period
        delay = due - clock()
        if delay > 0:
            sleep(delay)


class FrameSource:
    """The frames of the window `hwnd` at `fps`, as BGRA bytes of the size
    the window had when start() returned (`width` x `height`).

    Use it as a context manager, or call start() and then stop(); stop() is
    safe to call more than once and from another thread. Only the capture
    callback runs on another thread, and it calls no UIA or Win32."""

    def __init__(self, hwnd: int, fps: int) -> None:
        self.hwnd = hwnd
        self.fps = fps
        self.width = 0
        self.height = 0
        # Set when the window is gone; the capture sends no more frames.
        self.closed = False
        self._lock = threading.Lock()
        self._slot: tuple[bytes, int, int] | None = None
        self._stopped = threading.Event()
        self._control = None

    # ------------------------------------------------------------ capture thread

    def _on_frame(self, frame, control) -> None:
        """WGC's frame callback: copy the pixels into the slot and return. The
        package's buffer is a view of a mapped texture that is reused after
        this returns, so it is copied (tobytes also drops the row padding)."""
        if self._stopped.is_set():
            control.stop()
            return
        data = frame.frame_buffer.tobytes()
        with self._lock:
            self._slot = (data, frame.width, frame.height)

    def _on_closed(self) -> None:
        self.closed = True

    # ------------------------------------------------------------ caller thread

    def start(self) -> FrameSource:
        """Start the capture and wait for the first frame, which sets the
        frame size. Raises PilotError off Windows, without the package, or
        when no frame comes."""
        if not WINDOWS:
            raise PilotError("window video capture needs Windows")
        try:
            from windows_capture import WindowsCapture
        except ImportError as e:
            raise PilotError(
                f"window video capture needs the windows-capture package ({e}); run: uv sync"
            ) from e
        capture = WindowsCapture(cursor_capture=False, draw_border=False, window_hwnd=self.hwnd)
        # The package's @event decorator matches handlers by function name;
        # setting the attributes it fills is the same and keeps the methods.
        capture.frame_handler = self._on_frame
        capture.closed_handler = self._on_closed
        self._control = capture.start_free_threaded()
        try:
            _, self.width, self.height = wait_until(
                self._peek,
                timeout=FIRST_FRAME_TIMEOUT,
                interval=0.02,
                what=f"a first frame of window {self.hwnd:#x}",
            )
        except BaseException:
            self.stop()
            raise
        return self

    def _peek(self) -> tuple[bytes, int, int] | None:
        with self._lock:
            return self._slot

    def _take(self) -> bytes | None:
        """The newest frame at the start size, once; None when no new one
        came since the last call."""
        with self._lock:
            slot, self._slot = self._slot, None
        if slot is None:
            return None
        data, width, height = slot
        return fit(data, width, height, self.width, self.height)

    def frames(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], object] | None = None,
    ) -> Iterator[bytes]:
        """Frames at the fixed fps until stop(). The default sleep wakes
        early on stop()."""
        return paced(
            self._take,
            self.fps,
            self._stopped.is_set,
            clock=clock,
            sleep=sleep or self._stopped.wait,
        )

    def stop(self) -> None:
        """End frames() and the capture thread."""
        self._stopped.set()
        control, self._control = self._control, None
        if control is not None:
            control.stop()

    close = stop

    def __enter__(self) -> FrameSource:
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()
