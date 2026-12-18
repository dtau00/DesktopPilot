"""Three plain Win32 windows for the window capture live test, run in its own
process so its message loop paints them while the test captures.

- target: white client with a black block at BLOCK (client coordinates),
  partly beyond the left edge of the virtual screen;
- cover: red, on top of the target's on-screen part and of the block;
- off: a second target, wholly beyond the left edge of the virtual screen.

None is activated. It prints their handles as one JSON line, then runs until
any of them gets WM_CLOSE or LIFETIME seconds pass, and destroys all three.

With the argument `controls` it shows one window of standard controls
instead, for the background safety test: a push button that writes
"clicked" into a label, a one-line edit and a list box long enough to
scroll. It too is never activated, prints its handles and runs as above.

With the argument `drop` it shows one window that takes dropped files the
plain Win32 way (WS_EX_ACCEPTFILES, WM_DROPFILES; OLE answers such a drop
with the copy effect), for the drag-files test. It prints its handle, then
one JSON line per drop: the dropped paths and the client point."""

from __future__ import annotations

import ctypes
import json
import sys

import win32api
import win32con
import win32gui

BLOCK = (300, 100, 400, 160)
LIFETIME = 120
TARGET_SIZE = (700, 500)


def paint(hwnd, hdc):
    left, top, right, bottom = win32gui.GetClientRect(hwnd)
    win32gui.FillRect(
        hdc, (left, top, right, bottom), win32gui.GetStockObject(win32con.WHITE_BRUSH)
    )
    win32gui.FillRect(hdc, BLOCK, win32gui.GetStockObject(win32con.BLACK_BRUSH))


def target_proc(hwnd, message, wparam, lparam):
    if message == win32con.WM_PAINT:
        hdc, info = win32gui.BeginPaint(hwnd)
        paint(hwnd, hdc)
        win32gui.EndPaint(hwnd, info)
        return 0
    if message == win32con.WM_PRINTCLIENT:
        paint(hwnd, wparam)
        return 0
    return common_proc(hwnd, message, wparam, lparam)


def common_proc(hwnd, message, wparam, lparam):
    if message in (win32con.WM_CLOSE, win32con.WM_TIMER):
        win32gui.PostQuitMessage(0)
        return 0
    return win32gui.DefWindowProc(hwnd, message, wparam, lparam)


def register(name, proc, brush):
    wc = win32gui.WNDCLASS()
    wc.hInstance = win32api.GetModuleHandle(None)
    wc.lpszClassName = name
    wc.lpfnWndProc = proc
    wc.hbrBackground = brush
    wc.hCursor = win32gui.LoadCursor(0, win32con.IDC_ARROW)
    return win32gui.RegisterClass(wc)


def create(atom, title, rect):
    left, top, width, height = rect
    hwnd = win32gui.CreateWindowEx(
        win32con.WS_EX_NOACTIVATE,
        atom,
        title,
        win32con.WS_OVERLAPPEDWINDOW,
        left,
        top,
        width,
        height,
        0,
        0,
        win32api.GetModuleHandle(None),
        None,
    )
    win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE)
    return hwnd


def place(hwnd, rect):
    left, top, width, height = rect
    flags = win32con.SWP_NOACTIVATE | win32con.SWP_SHOWWINDOW
    win32gui.SetWindowPos(hwnd, win32con.HWND_TOP, left, top, width, height, flags)


def main():
    # Physical pixels, as the test process sees them.
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    screen_left = win32api.GetSystemMetrics(win32con.SM_XVIRTUALSCREEN)
    screen_top = win32api.GetSystemMetrics(win32con.SM_YVIRTUALSCREEN)
    width, height = TARGET_SIZE
    target_rect = (screen_left - 200, screen_top + 100, width, height)
    cover_rect = (screen_left + 50, screen_top + 150, 500, 400)
    off_rect = (screen_left - width - 400, screen_top + 100, width, height)

    target_class = register("PilotCaptureTarget", target_proc, 0)
    red = win32gui.CreateSolidBrush(win32api.RGB(255, 0, 0))
    cover_class = register("PilotCaptureCover", common_proc, red)
    target = create(target_class, "pilot capture target", target_rect)
    off = create(target_class, "pilot capture off-screen", off_rect)
    cover = create(cover_class, "pilot capture cover", cover_rect)
    place(target, target_rect)
    place(off, off_rect)
    place(cover, cover_rect)
    ctypes.windll.user32.SetTimer(target, 1, LIFETIME * 1000, None)
    print(json.dumps({"target": target, "cover": cover, "off": off}), flush=True)
    win32gui.PumpMessages()
    for hwnd in (cover, off, target):
        win32gui.DestroyWindow(hwnd)
    return 0


CONTROLS_TITLE = "pilot safety target"
CONTROLS_RECT = (80, 80, 520, 260)
BUTTON_ID, LABEL_ID, EDIT_ID, LIST_ID = 101, 102, 103, 104
LIST_ITEMS = tuple(f"item {n}" for n in range(1, 41))
_label = {"hwnd": 0}


def controls_proc(hwnd, message, wparam, lparam):
    if message == win32con.WM_COMMAND:
        if win32api.LOWORD(wparam) == BUTTON_ID and win32api.HIWORD(wparam) == win32con.BN_CLICKED:
            win32gui.SetWindowText(_label["hwnd"], "clicked")
        return 0
    return common_proc(hwnd, message, wparam, lparam)


def child(parent, cls, text, style, rect, control_id):
    left, top, width, height = rect
    return win32gui.CreateWindowEx(
        0,
        cls,
        text,
        win32con.WS_CHILD | win32con.WS_VISIBLE | style,
        left,
        top,
        width,
        height,
        parent,
        control_id,
        win32api.GetModuleHandle(None),
        None,
    )


def controls_main():
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    white = win32gui.GetStockObject(win32con.WHITE_BRUSH)
    atom = register("PilotSafetyTarget", controls_proc, white)
    left, top, width, height = CONTROLS_RECT
    screen_left = win32api.GetSystemMetrics(win32con.SM_XVIRTUALSCREEN)
    screen_top = win32api.GetSystemMetrics(win32con.SM_YVIRTUALSCREEN)
    rect = (screen_left + left, screen_top + top, width, height)
    window = create(atom, CONTROLS_TITLE, rect)
    button = child(window, "BUTTON", "Go", win32con.BS_PUSHBUTTON, (10, 10, 100, 30), BUTTON_ID)
    _label["hwnd"] = child(window, "STATIC", "idle", 0, (120, 15, 200, 20), LABEL_ID)
    edit_style = win32con.WS_BORDER | win32con.ES_AUTOHSCROLL
    edit = child(window, "EDIT", "start", edit_style, (10, 50, 300, 24), EDIT_ID)
    list_style = win32con.WS_BORDER | win32con.WS_VSCROLL | win32con.LBS_NOTIFY
    listbox = child(window, "LISTBOX", "", list_style, (330, 10, 150, 150), LIST_ID)
    for item in LIST_ITEMS:
        win32gui.SendMessage(listbox, win32con.LB_ADDSTRING, 0, item)
    place(window, rect)
    ctypes.windll.user32.SetTimer(window, 1, LIFETIME * 1000, None)
    handles = {"main": window, "button": button, "label": _label["hwnd"]}
    print(json.dumps(handles | {"edit": edit, "list": listbox}), flush=True)
    win32gui.PumpMessages()
    win32gui.DestroyWindow(window)
    return 0


DROP_TITLE = "pilot drop target"
DROP_RECT = (120, 120, 480, 320)
WM_DROPFILES = 0x0233
WS_EX_ACCEPTFILES = 0x10

if sys.platform == "win32":
    _shell32 = ctypes.WinDLL("shell32")
    _shell32.DragQueryFileW.restype = ctypes.c_uint
    _shell32.DragQueryFileW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint,
        ctypes.c_wchar_p,
        ctypes.c_uint,
    ]
    _shell32.DragQueryPoint.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _shell32.DragFinish.argtypes = [ctypes.c_void_p]


def dropped_files(hdrop) -> dict:
    count = _shell32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)
    names = []
    for index in range(count):
        size = _shell32.DragQueryFileW(hdrop, index, None, 0) + 1
        buffer = ctypes.create_unicode_buffer(size)
        _shell32.DragQueryFileW(hdrop, index, buffer, size)
        names.append(buffer.value)
    point = (ctypes.c_long * 2)()
    _shell32.DragQueryPoint(hdrop, point)
    _shell32.DragFinish(hdrop)
    return {"dropped": names, "point": list(point)}


def drop_proc(hwnd, message, wparam, lparam):
    if message == WM_DROPFILES:
        print(json.dumps(dropped_files(wparam)), flush=True)
        return 0
    return common_proc(hwnd, message, wparam, lparam)


def drop_main():
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    white = win32gui.GetStockObject(win32con.WHITE_BRUSH)
    atom = register("PilotDropTarget", drop_proc, white)
    left, top, width, height = DROP_RECT
    screen_left = win32api.GetSystemMetrics(win32con.SM_XVIRTUALSCREEN)
    screen_top = win32api.GetSystemMetrics(win32con.SM_YVIRTUALSCREEN)
    rect = (screen_left + left, screen_top + top, width, height)
    window = create(atom, DROP_TITLE, rect)
    style = win32gui.GetWindowLong(window, win32con.GWL_EXSTYLE)
    win32gui.SetWindowLong(window, win32con.GWL_EXSTYLE, style | WS_EX_ACCEPTFILES)
    place(window, rect)
    ctypes.windll.user32.SetTimer(window, 1, LIFETIME * 1000, None)
    print(json.dumps({"main": window}), flush=True)
    win32gui.PumpMessages()
    win32gui.DestroyWindow(window)
    return 0


MODES = {"controls": controls_main, "drop": drop_main}

if __name__ == "__main__":
    sys.exit(MODES.get(sys.argv[1] if sys.argv[1:] else "", main)())
