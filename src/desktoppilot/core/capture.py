"""Screen copies: a control's screenshot, where a plain shot sits on screen, a
screen rect as an image, and whether the window is minimized or covered.

On Linux every copy comes from the X root window (`x11.grab`), and a
top-level window's plain shot is its X frame, decorations included."""

from __future__ import annotations

from pathlib import Path

from PIL import Image

from ..linux import x11
from . import ui
from .errors import PilotError
from .native import WINDOWS, auto, win32con, win32gui, win32process
from .registry import AppContext
from .util import wait_until


def window_origin(ctx: AppContext) -> tuple[int, int]:
    """The top-left of a plain shot of the main window - its DWM frame, not
    BoundingRectangle and its invisible resize borders - so a point read off
    that shot clicks where it was read."""
    if ctx is None or ctx.profile is None:
        raise PilotError(
            f"--relative needs an app with a window; {getattr(ctx, 'name', '?')} has none"
        )
    left, top, _, _ = ui.capture_origin(ui.main_window(ctx))
    return left, top


def screenshot(control, path: str | Path, ctx: AppContext | None = None) -> Path:
    """A plain shot of `control` saved as `path`: in background mode the
    window's own pixels (`window_capture`), else a screen copy."""
    target = Path(path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    window, _ = ui.window_capture(ctx, control)
    if window is not None:
        window[0].save(target)
    elif not WINDOWS:
        ui.capture_rect(*ui.capture_origin(control)).save(target)
    elif not control.CaptureToImage(str(target)):
        raise PilotError("screenshot failed: " + str(target))
    wait_until(
        lambda: target.exists() and target.stat().st_size > 0,
        timeout=5.0,
        what="screenshot file",
    )
    return target


def _top_level_handle(control) -> int:
    """The root window of the nearest windowed ancestor-or-self; 0 if none."""
    while control:
        handle = control.NativeWindowHandle
        if handle:
            return win32gui.GetAncestor(handle, win32con.GA_ROOT) or handle
        control = control.GetParentControl()
    return 0


def capture_origin(control) -> tuple[int, int, int, int]:
    """(left, top, width, height) on screen of what a plain shot of `control`
    holds. The rule of uiautomation's Bitmap.FromControl: a control with no
    size is shot as its first sized ancestor, a top-level window as its DWM
    frame, without the invisible resize borders."""
    rect = control.BoundingRectangle
    while rect.width() == 0 or rect.height() == 0:
        control = control.GetParentControl()
        if not control:
            raise PilotError("nothing to capture: the element and its ancestors have no size")
        rect = control.BoundingRectangle
    left, top, right, bottom = rect.left, rect.top, rect.right, rect.bottom
    handle = control.NativeWindowHandle
    if handle and win32gui.GetAncestor(handle, win32con.GA_ROOT) == handle:
        frame = _frame_bounds(handle)
        if frame is not None:
            left, top, right, bottom = frame
    return left, top, right - left, bottom - top


def _frame_bounds(handle: int) -> tuple[int, int, int, int] | None:
    """(left, top, right, bottom) of a top-level window as it shows: its DWM
    frame, or on X11 its window manager frame."""
    if not WINDOWS:
        return x11.frame_rect(handle)
    frame = auto.DwmGetWindowExtendFrameBounds(handle) if auto.DwmIsCompositionEnabled() else None
    return None if frame is None else (frame.left, frame.top, frame.right, frame.bottom)


def capture_rect(left: int, top: int, width: int, height: int) -> Image.Image:
    """A screen rect as a PIL image, copied the way `screenshot` copies it:
    through the root control, whose own origin is taken back out, so any
    virtual-screen coordinate works - negative ones included. On X11 the
    root window is the virtual screen."""
    if not WINDOWS:
        return x11.grab(left, top, width, height)
    root = auto.GetRootControl()
    root_left, root_top, _, _ = ui.capture_origin(root)
    bitmap = auto.Bitmap.FromControl(
        root, x=left - root_left, y=top - root_top, width=width, height=height
    )
    if not bitmap:
        raise PilotError(f"screen capture failed: {width}x{height} at {left},{top}")
    with bitmap:
        size = (bitmap.Width, bitmap.Height)
        # ARGB words, little endian: the bytes run B, G, R, A.
        pixels = bytes(bitmap.GetAllPixelColors())
    return Image.frombuffer("RGBA", size, pixels, "raw", "BGRA", 0, 1).convert("RGB")


BLANK_IMAGE = "window capture returned a blank image"


def is_desktop(control) -> bool:
    """Whether `control` is the desktop itself, which has no window of its own
    to print."""
    handle = control.NativeWindowHandle
    return bool(handle) and handle == win32gui.GetDesktopWindow()


def window_capture(
    ctx: AppContext | None, control
) -> tuple[tuple[Image.Image, tuple[int, int]] | None, str | None]:
    """How a shot of `control` is taken, as (window, warning). In background
    mode `window` is `window_image(control)`; it is None for a screen copy:
    live mode, the desktop, a platform with no window-only copy, or a window
    capture that failed, which also gives a `warning`."""
    from . import policy  # policy imports fallback, which imports ui

    if policy.is_live(ctx) or ui.is_desktop(control):
        return None, None
    try:
        return ui.window_image(control), None
    except PilotError as exc:
        return None, f"window capture failed ({exc}); took a screen copy instead"


def window_image(control) -> tuple[Image.Image, tuple[int, int]] | None:
    """The window's own pixels for what a plain shot of `control` holds, and
    the screen (left, top) of that image: the top-level window printed with
    PrintWindow, so another window on top, or a part off the screen, does not
    show. The image is cut from the window to `capture_origin(control)` and
    clipped to the window. Win32 rects are physical pixels here, because
    `uiautomation` makes the process per-monitor DPI aware on import.

    Raises PilotError if the print is empty or all black. Off Windows there
    is no window-only copy: None."""
    if not WINDOWS:
        return None
    handle = ui._top_level_handle(control)
    if not handle:
        raise PilotError("window capture needs an element in a window")
    window = tuple(win32gui.GetWindowRect(handle))
    box = _crop_box(window, ui.capture_origin(control))
    if box is None:
        raise PilotError(BLANK_IMAGE)
    image = _print_window(handle, window[2] - window[0], window[3] - window[1]).crop(box)
    if _is_blank(image):
        raise PilotError(BLANK_IMAGE)
    return image, (window[0] + box[0], window[1] + box[1])


def _crop_box(
    window: tuple[int, int, int, int], target: tuple[int, int, int, int]
) -> tuple[int, int, int, int] | None:
    """The box (left, top, right, bottom) in a print of the window
    (left, top, right, bottom on screen) that holds the screen rect `target`
    (left, top, width, height), clipped to the window; None if no part of
    `target` is in the window."""
    win_left, win_top, win_right, win_bottom = window
    left, top, width, height = target
    right, bottom = left + width, top + height
    left, top = max(left, win_left), max(top, win_top)
    right, bottom = min(right, win_right), min(bottom, win_bottom)
    if right <= left or bottom <= top:
        return None
    return left - win_left, top - win_top, right - win_left, bottom - win_top


def _is_blank(image: Image.Image) -> bool:
    """Whether a window print holds nothing: no pixels, or every one black,
    which is what PrintWindow gives for a window it could not draw."""
    if image.width == 0 or image.height == 0:
        return True
    return all(high == 0 for _, high in image.convert("RGB").getextrema())


def _print_window(handle: int, width: int, height: int) -> Image.Image:
    """The whole top-level window, resize borders included, as PrintWindow
    with PW_RENDERFULLCONTENT draws it into a 32-bit top-down DIB."""
    import ctypes
    from ctypes import wintypes

    if width <= 0 or height <= 0:
        raise PilotError(BLANK_IMAGE)

    class BitmapInfoHeader(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    # Own DLL objects, so the argtypes set here reach no other caller.
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    user32.GetWindowDC.argtypes = [wintypes.HWND]
    user32.GetWindowDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
    user32.PrintWindow.restype = wintypes.BOOL
    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateDIBSection.argtypes = [
        wintypes.HDC,
        ctypes.c_void_p,
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p),
        wintypes.HANDLE,
        wintypes.DWORD,
    ]
    gdi32.CreateDIBSection.restype = wintypes.HBITMAP
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteDC.argtypes = [wintypes.HDC]

    header = BitmapInfoHeader()
    header.biSize = ctypes.sizeof(BitmapInfoHeader)
    header.biWidth = width
    header.biHeight = -height  # negative: top-down rows
    header.biPlanes = 1
    header.biBitCount = 32
    header.biCompression = 0  # BI_RGB

    window_dc = memory_dc = bitmap = old = None
    try:
        window_dc = user32.GetWindowDC(handle)
        if not window_dc:
            raise PilotError(f"window capture failed: no device context for window {handle}")
        memory_dc = gdi32.CreateCompatibleDC(window_dc)
        bits = ctypes.c_void_p()
        bitmap = gdi32.CreateDIBSection(
            memory_dc, ctypes.byref(header), 0, ctypes.byref(bits), None, 0
        )
        if not memory_dc or not bitmap or not bits:
            raise PilotError(f"window capture failed: no {width}x{height} bitmap")
        old = gdi32.SelectObject(memory_dc, bitmap)
        if not user32.PrintWindow(handle, memory_dc, 2):  # PW_RENDERFULLCONTENT
            raise PilotError(f"window capture failed: PrintWindow refused window {handle}")
        gdi32.GdiFlush()
        pixels = ctypes.string_at(bits, width * height * 4)
    finally:
        if old:
            gdi32.SelectObject(memory_dc, old)
        if bitmap:
            gdi32.DeleteObject(bitmap)
        if memory_dc:
            gdi32.DeleteDC(memory_dc)
        if window_dc:
            user32.ReleaseDC(handle, window_dc)
    # The bytes run B, G, R, A; PrintWindow leaves A unset, so it is dropped.
    return Image.frombuffer("RGB", (width, height), pixels, "raw", "BGRX", 0, 1)


def is_minimized(control) -> bool:
    handle = _top_level_handle(control)
    return bool(handle) and bool(win32gui.IsIconic(handle))


def is_occluded(control, rect: tuple[int, int, int, int]) -> bool:
    """Whether another process's window is on top at the centre or a corner
    (2 px in) of the screen rect. A screen copy captures whatever is on top;
    a menu or popup of the app itself is part of the picture, not in its way."""
    target = _top_level_handle(control)
    if not target or target == win32gui.GetDesktopWindow():
        return False
    _, owner = win32process.GetWindowThreadProcessId(target)
    left, top, width, height = rect
    inset_x, inset_y = min(2, (width - 1) // 2), min(2, (height - 1) // 2)
    right, bottom = left + width - 1 - inset_x, top + height - 1 - inset_y
    points = [
        (left + width // 2, top + height // 2),
        (left + inset_x, top + inset_y),
        (right, top + inset_y),
        (left + inset_x, bottom),
        (right, bottom),
    ]
    for point in points:
        hit = win32gui.WindowFromPoint(point)
        if not hit:
            continue
        root = win32gui.GetAncestor(hit, win32con.GA_ROOT) or hit
        if root != target and win32process.GetWindowThreadProcessId(root)[1] != owner:
            return True
    return False
