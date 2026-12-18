"""Three plain Win32 windows for the window capture live test, run in its own
process so its message loop paints them while the test captures.

- target: white client with a black block at BLOCK (client coordinates),
  partly beyond the left edge of the virtual screen;
- cover: red, on top of the target's on-screen part and of the block;
- off: a second target, wholly beyond the left edge of the virtual screen.

None is activated. It prints their handles as one JSON line, then runs until
any of them gets WM_CLOSE or LIFETIME seconds pass, and destroys all three."""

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


if __name__ == "__main__":
    sys.exit(main())
