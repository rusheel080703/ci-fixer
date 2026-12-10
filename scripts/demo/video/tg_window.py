"""HITL evidence for the demo video: put the Telegram Desktop window on camera for a few seconds
when a black-17 approval request arrives.

Screen only. The window is pinned on top without being activated (SWP_NOACTIVATE), held, then
released and sent to the back of the z-order. Nothing is clicked or typed, and keyboard focus
stays in the terminal, so no input can reach Telegram."""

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


def pick(windows: list[tuple[int, str, str]]) -> int | None:
    """windows: (hwnd, exe name, title). The first titled Telegram Desktop window, else None."""
    for hwnd, exe, title in windows:
        if exe.lower() == PROCESS and title.strip():
            return hwnd
    return None


def _exe_name(hwnd: int) -> str:
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    h = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if not kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return ""
        return PureWindowsPath(buf.value).name
    finally:
        kernel32.CloseHandle(h)


def windows() -> list[tuple[int, str, str]]:
    """Visible top-level windows as (hwnd, exe name, title)."""
    user32 = ctypes.windll.user32
    found: list[tuple[int, str, str]] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd: int, _lp: int) -> bool:
        if user32.IsWindowVisible(hwnd):
            n = user32.GetWindowTextLengthW(hwnd)
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            found.append((int(hwnd), _exe_name(hwnd), buf.value))
        return True

    user32.EnumWindows(cb, 0)
    return found


def find() -> int | None:
    return pick(windows())


def _pos(hwnd: int, after: int, extra: int = 0) -> None:
    flags = _SWP_NOSIZE | _SWP_NOMOVE | _SWP_NOACTIVATE | extra
    if not ctypes.windll.user32.SetWindowPos(hwnd, after, 0, 0, 0, 0, flags):
        raise OSError(f"SetWindowPos failed for window {hwnd}")


def show_on_top(hwnd: int, seconds: float = 4.0) -> None:
    """Pin the window on top for `seconds` (never activated), then send it to the back."""
    user32 = ctypes.windll.user32
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, _SW_SHOWNOACTIVATE)
    _pos(hwnd, _HWND_TOPMOST, _SWP_SHOWWINDOW)
    try:
        time.sleep(seconds)
    finally:
        _pos(hwnd, _HWND_NOTOPMOST)
        _pos(hwnd, _HWND_BOTTOM)
