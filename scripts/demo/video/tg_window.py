"""HITL evidence for the demo video: put the Telegram Desktop window on camera for a few seconds
when a black-17 approval request arrives.

Screen only. The window is pinned on top without being activated (SWP_NOACTIVATE), held, then
released and sent to the back of the z-order. Nothing is clicked or typed, and keyboard focus
stays in the terminal, so no input can reach Telegram.

Every user32/kernel32 function used here has argtypes/restype declared: without them ctypes
passed HWND_TOPMOST (-1) as a 32-bit int and SetWindowPos failed with ERROR_INVALID_WINDOW_HANDLE
(1400), which crashed the live run on 2026-12-10 18:02:09."""

from __future__ import annotations

import ctypes
import time
from ctypes import wintypes
from pathlib import PureWindowsPath

PROCESS = "telegram.exe"

_HWND_TOPMOST, _HWND_NOTOPMOST, _HWND_BOTTOM = -1, -2, 1
_SWP_NOSIZE, _SWP_NOMOVE, _SWP_NOACTIVATE, _SWP_SHOWWINDOW = 0x1, 0x2, 0x10, 0x40
_SW_SHOWNOACTIVATE = 4
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

_user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                 ctypes.c_int, ctypes.c_int, wintypes.UINT]  # fmt: skip
_user32.SetWindowPos.restype = wintypes.BOOL
_user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.ShowWindow.restype = wintypes.BOOL
_user32.IsIconic.argtypes = [wintypes.HWND]
_user32.IsIconic.restype = wintypes.BOOL
_user32.IsWindowVisible.argtypes = [wintypes.HWND]
_user32.IsWindowVisible.restype = wintypes.BOOL
_user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
_user32.GetWindowTextLengthW.restype = ctypes.c_int
_user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_user32.GetWindowTextW.restype = ctypes.c_int
_user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
_user32.GetWindowThreadProcessId.restype = wintypes.DWORD
_user32.EnumWindows.argtypes = [_EnumProc, wintypes.LPARAM]
_user32.EnumWindows.restype = wintypes.BOOL
_kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_kernel32.OpenProcess.restype = wintypes.HANDLE
_kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                 ctypes.POINTER(wintypes.DWORD)]  # fmt: skip
_kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL


def pick(windows: list[tuple[int, str, str]]) -> int | None:
    """windows: (hwnd, exe name, title). The first titled Telegram Desktop window, else None."""
    for hwnd, exe, title in windows:
        if exe.lower() == PROCESS and title.strip():
            return hwnd
    return None


def _exe_name(hwnd: int) -> str:
    pid = wintypes.DWORD()
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    h = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if not _kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return ""
        return PureWindowsPath(buf.value).name
    finally:
        _kernel32.CloseHandle(h)


def windows() -> list[tuple[int, str, str]]:
    """Visible top-level windows as (hwnd, exe name, title)."""
    found: list[tuple[int, str, str]] = []

    @_EnumProc
    def cb(hwnd: int, _lp: int) -> bool:
        if _user32.IsWindowVisible(hwnd):
            n = _user32.GetWindowTextLengthW(hwnd)
            buf = ctypes.create_unicode_buffer(n + 1)
            _user32.GetWindowTextW(hwnd, buf, n + 1)
            found.append((int(hwnd), _exe_name(hwnd), buf.value))
        return True

    _user32.EnumWindows(cb, 0)
    return found


def find() -> int | None:
    return pick(windows())


def _pos(hwnd: int, after: int, extra: int = 0) -> None:
    flags = _SWP_NOSIZE | _SWP_NOMOVE | _SWP_NOACTIVATE | extra
    if not _user32.SetWindowPos(hwnd, wintypes.HWND(after), 0, 0, 0, 0, flags):
        raise OSError(f"SetWindowPos failed for window {hwnd} (error {ctypes.get_last_error()})")


def show_on_top(hwnd: int, seconds: float = 4.0) -> None:
    """Pin the window on top for `seconds` (never activated), then send it to the back."""
    if _user32.IsIconic(hwnd):
        _user32.ShowWindow(hwnd, _SW_SHOWNOACTIVATE)
    _pos(hwnd, _HWND_TOPMOST, _SWP_SHOWWINDOW)
    try:
        time.sleep(seconds)
    finally:
        _pos(hwnd, _HWND_NOTOPMOST)
        _pos(hwnd, _HWND_BOTTOM)
