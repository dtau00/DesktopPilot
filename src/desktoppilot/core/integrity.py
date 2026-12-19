"""Process integrity levels, and a launch at the shell's (medium) level.

Windows only; it imports anywhere. Windows blocks input and drops from a
lower integrity level into a higher one (UIPI). An agent that runs elevated
starts the app elevated too, so a file dragged out of Explorer (medium) never
lands in it. `start_medium` starts the app with the token of the desktop
shell instead, the way Explorer starts it, so the app runs at medium as a
user's app does.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
from ctypes import wintypes

from .errors import PilotError
from .native import WINDOWS

UNSUPPORTED = "integrity levels are Windows only"

# The mandatory label's RID, low to high, and the name the JSON gives it.
LEVELS = (
    (0x0000, "untrusted"),
    (0x1000, "low"),
    (0x2000, "medium"),
    (0x2100, "medium-plus"),
    (0x3000, "high"),
    (0x4000, "system"),
    (0x5000, "protected"),
)
MEDIUM_RID = 0x2000

PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_ASSIGN_PRIMARY = 0x0001
TOKEN_DUPLICATE = 0x0002
TOKEN_QUERY = 0x0008
TOKEN_ADJUST_DEFAULT = 0x0080
TOKEN_ADJUST_SESSIONID = 0x0100
TOKEN_INTEGRITY_LEVEL = 25  # TOKEN_INFORMATION_CLASS
SECURITY_IMPERSONATION = 2
TOKEN_PRIMARY = 1
CREATE_UNICODE_ENVIRONMENT = 0x00000400
CREATE_DEFAULT_ERROR_MODE = 0x04000000


def level_name(rid: int | None) -> str | None:
    """The name of the highest level at or below `rid`; None for no answer."""
    if rid is None:
        return None
    name = LEVELS[0][1]
    for floor, label in LEVELS:
        if rid >= floor:
            name = label
    return name


class _StartupInfo(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _ProcessInformation(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


class _Native:
    """The Win32 calls, in one object a test can replace."""

    def __init__(self) -> None:
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        k, a, u = self.kernel32, self.advapi32, self.user32
        k.OpenProcess.restype = wintypes.HANDLE
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        a.OpenProcessToken.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.HANDLE),
        ]
        a.GetTokenInformation.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        a.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
        a.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
        a.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)
        a.GetSidSubAuthority.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        a.DuplicateTokenEx.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.POINTER(wintypes.HANDLE),
        ]
        a.CreateProcessWithTokenW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPCWSTR,
            wintypes.LPWSTR,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.LPCWSTR,
            ctypes.POINTER(_StartupInfo),
            ctypes.POINTER(_ProcessInformation),
        ]
        u.GetShellWindow.restype = wintypes.HWND
        u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]

    def _token(self, pid: int, process_access: int, token_access: int) -> int | None:
        process = self.kernel32.OpenProcess(process_access, False, pid)
        if not process:
            return None
        try:
            token = wintypes.HANDLE()
            if not self.advapi32.OpenProcessToken(process, token_access, ctypes.byref(token)):
                return None
            return token.value
        finally:
            self.kernel32.CloseHandle(process)

    def integrity_rid(self, pid: int) -> int | None:
        """The RID of the process's mandatory label; None when it cannot be read."""
        token = self._token(pid, PROCESS_QUERY_LIMITED_INFORMATION, TOKEN_QUERY)
        if token is None:
            return None
        try:
            size = wintypes.DWORD()
            self.advapi32.GetTokenInformation(
                token, TOKEN_INTEGRITY_LEVEL, None, 0, ctypes.byref(size)
            )
            if not size.value:
                return None
            buffer = ctypes.create_string_buffer(size.value)
            if not self.advapi32.GetTokenInformation(
                token, TOKEN_INTEGRITY_LEVEL, buffer, size, ctypes.byref(size)
            ):
                return None
            # TOKEN_MANDATORY_LABEL starts with SID_AND_ATTRIBUTES: the SID pointer first.
            sid = ctypes.c_void_p.from_buffer(buffer).value
            count = self.advapi32.GetSidSubAuthorityCount(sid).contents.value
            return self.advapi32.GetSidSubAuthority(sid, count - 1).contents.value
        finally:
            self.kernel32.CloseHandle(token)

    def shell_pid(self) -> int:
        hwnd = self.user32.GetShellWindow()
        if not hwnd:
            raise PilotError("no desktop shell window: Explorer is not running")
        pid = wintypes.DWORD()
        self.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return pid.value

    def create_with_shell_token(self, command_line: str, env_block: str) -> int:
        """Start `command_line` with a copy of the shell's token; returns the pid."""
        shell = self.shell_pid()
        token = self._token(shell, PROCESS_QUERY_INFORMATION, TOKEN_DUPLICATE)
        if token is None:
            raise PilotError(f"cannot open the shell's token (error {ctypes.get_last_error()})")
        primary = wintypes.HANDLE()
        try:
            access = (
                TOKEN_QUERY
                | TOKEN_ASSIGN_PRIMARY
                | TOKEN_DUPLICATE
                | TOKEN_ADJUST_DEFAULT
                | TOKEN_ADJUST_SESSIONID
            )
            if not self.advapi32.DuplicateTokenEx(
                token, access, None, SECURITY_IMPERSONATION, TOKEN_PRIMARY, ctypes.byref(primary)
            ):
                raise PilotError(f"cannot copy the shell's token (error {ctypes.get_last_error()})")
        finally:
            self.kernel32.CloseHandle(token)
        try:
            startup = _StartupInfo(cb=ctypes.sizeof(_StartupInfo))
            info = _ProcessInformation()
            line = ctypes.create_unicode_buffer(command_line)
            env = ctypes.create_unicode_buffer(env_block)
            flags = CREATE_UNICODE_ENVIRONMENT | CREATE_DEFAULT_ERROR_MODE
            if not self.advapi32.CreateProcessWithTokenW(
                primary, 0, None, line, flags, env, None, ctypes.byref(startup), ctypes.byref(info)
            ):
                raise PilotError(
                    "cannot start the app with the shell's token "
                    f"(error {ctypes.get_last_error()}); it needs SeImpersonatePrivilege"
                )
            self.kernel32.CloseHandle(info.hThread)
            self.kernel32.CloseHandle(info.hProcess)
            return info.dwProcessId
        finally:
            self.kernel32.CloseHandle(primary)


_native: _Native | None = None


def native() -> _Native:
    global _native
    if _native is None:
        _native = _Native()
    return _native


def rid(pid: int) -> int | None:
    """The RID of `pid`'s integrity level; None off Windows or when the
    process cannot be read."""
    if not WINDOWS or not pid:
        return None
    try:
        return native().integrity_rid(pid)
    except OSError:
        return None


def level(pid: int) -> str | None:
    """The integrity level of `pid` ("medium", "high", ...); None off Windows
    or when the process cannot be read."""
    return level_name(rid(pid))


def own_rid() -> int | None:
    return rid(os.getpid())


def below_us(pids) -> list[int]:
    """The pids that run at a lower integrity level than this process. COM's
    running object table does not cross that line: GetActiveObject from an
    elevated process cannot see an app started at medium."""
    mine = own_rid()
    if mine is None:
        return []
    return [pid for pid in pids if (theirs := rid(pid)) is not None and theirs < mine]


def env_block(env: dict[str, str]) -> str:
    """A CREATE_UNICODE_ENVIRONMENT block: NAME=value entries, each ended by
    NUL, sorted without case as Windows wants, and one more NUL at the end."""
    entries = sorted((f"{k}={v}" for k, v in env.items()), key=str.casefold)
    return "".join(entry + "\0" for entry in entries) + "\0"


class Started:
    """The part of a Popen the launch reads: the pid."""

    def __init__(self, pid: int) -> None:
        self.pid = pid


def start_medium(args: list[str], env: dict[str, str]) -> Started:
    """Start `args` at the shell's integrity level. A caller already at medium
    or below has nothing to drop, so the caller starts it the plain way."""
    if not WINDOWS:
        raise PilotError(f"--medium: {UNSUPPORTED}")
    command_line = subprocess.list2cmdline(args)
    return Started(native().create_with_shell_token(command_line, env_block(env)))


def needs_drop() -> bool:
    """Whether this process runs above medium, so a plain start would too."""
    rid = own_rid()
    return rid is not None and rid > MEDIUM_RID
