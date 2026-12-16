"""Windows-only test helper: press keys in, read the screen of, or close another process's console.

Usage: python win_console.py <pid> ctrl-c | type <text> | screen | close

It runs as its own process because attaching to another console replaces the
caller's own. `type` sends the text followed by Enter.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import sys

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32 = ctypes.WinDLL("user32", use_last_error=True)

GENERIC_READ_WRITE = 0x80000000 | 0x40000000
FILE_SHARE_READ_WRITE = 0x1 | 0x2
OPEN_EXISTING = 3
KEY_EVENT = 0x0001
VK_RETURN = 0x0D
WM_CLOSE = 0x0010

kernel32.CreateFileW.restype = wt.HANDLE
kernel32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE]
kernel32.GetConsoleWindow.restype = wt.HWND


class KEY_EVENT_RECORD(ctypes.Structure):
    _fields_ = [
        ("bKeyDown", wt.BOOL),
        ("wRepeatCount", wt.WORD),
        ("wVirtualKeyCode", wt.WORD),
        ("wVirtualScanCode", wt.WORD),
        ("UnicodeChar", wt.WCHAR),
        ("dwControlKeyState", wt.DWORD),
    ]


class INPUT_RECORD(ctypes.Structure):
    class _Event(ctypes.Union):
        _fields_ = [("KeyEvent", KEY_EVENT_RECORD), ("_pad", ctypes.c_byte * 16)]

    _fields_ = [("EventType", wt.WORD), ("Event", _Event)]


class COORD(ctypes.Structure):
    _fields_ = [("X", wt.SHORT), ("Y", wt.SHORT)]


class SMALL_RECT(ctypes.Structure):
    _fields_ = [("Left", wt.SHORT), ("Top", wt.SHORT), ("Right", wt.SHORT), ("Bottom", wt.SHORT)]


class CONSOLE_SCREEN_BUFFER_INFO(ctypes.Structure):
    _fields_ = [
        ("dwSize", COORD),
        ("dwCursorPosition", COORD),
        ("wAttributes", wt.WORD),
        ("srWindow", SMALL_RECT),
        ("dwMaximumWindowSize", COORD),
    ]


kernel32.ReadConsoleOutputCharacterW.argtypes = [wt.HANDLE, wt.LPWSTR, wt.DWORD, COORD, ctypes.POINTER(wt.DWORD)]


def _fail(what: str) -> None:
    raise OSError("%s failed: %s" % (what, ctypes.WinError(ctypes.get_last_error())))


def _open(name: str):
    handle = kernel32.CreateFileW(name, GENERIC_READ_WRITE, FILE_SHARE_READ_WRITE, None, OPEN_EXISTING, 0, None)
    if handle in (None, wt.HANDLE(-1).value):
        _fail("open " + name)
    return handle


def attach(pid: int) -> None:
    kernel32.FreeConsole()
    if not kernel32.AttachConsole(pid):
        _fail("AttachConsole")


def ctrl_c() -> None:
    kernel32.SetConsoleCtrlHandler(None, True)  # this helper ignores the Ctrl+C it sends
    if not kernel32.GenerateConsoleCtrlEvent(0, 0):
        _fail("GenerateConsoleCtrlEvent")


def type_line(text: str) -> None:
    keys = text + "\r"
    records = (INPUT_RECORD * (2 * len(keys)))()
    for index, char in enumerate(keys):
        for half, down in enumerate((True, False)):
            record = records[2 * index + half]
            record.EventType = KEY_EVENT
            event = record.Event.KeyEvent
            event.bKeyDown = down
            event.wRepeatCount = 1
            event.wVirtualKeyCode = VK_RETURN if char == "\r" else 0
            event.UnicodeChar = char
    written = wt.DWORD(0)
    if not kernel32.WriteConsoleInputW(_open("CONIN$"), records, len(records), ctypes.byref(written)):
        _fail("WriteConsoleInputW")


def screen() -> str:
    handle = _open("CONOUT$")
    info = CONSOLE_SCREEN_BUFFER_INFO()
    if not kernel32.GetConsoleScreenBufferInfo(handle, ctypes.byref(info)):
        _fail("GetConsoleScreenBufferInfo")
    width = info.dwSize.X
    rows = []
    for row in range(info.dwCursorPosition.Y + 1):
        buffer = ctypes.create_unicode_buffer(width + 1)
        got = wt.DWORD(0)
        if not kernel32.ReadConsoleOutputCharacterW(handle, buffer, width, COORD(0, row), ctypes.byref(got)):
            _fail("ReadConsoleOutputCharacterW")
        rows.append(buffer.value[: got.value])
    # a line wider than the buffer wraps without a newline, so pad-free rows are joined back together
    return "".join(row if len(row.rstrip()) == width else row.rstrip() + "\n" for row in rows)


def close_window() -> None:
    hwnd = kernel32.GetConsoleWindow()
    if not hwnd:
        _fail("GetConsoleWindow")
    kernel32.FreeConsole()  # or closing the window would close this helper too
    if not user32.PostMessageW(hwnd, WM_CLOSE, 0, 0):
        _fail("PostMessageW")


def main(argv) -> int:
    pid, action = int(argv[1]), argv[2]
    attach(pid)
    if action == "ctrl-c":
        ctrl_c()
    elif action == "type":
        type_line(argv[3])
    elif action == "screen":
        sys.stdout.buffer.write(screen().encode("utf-8", "replace"))
    elif action == "close":
        close_window()
    else:
        raise SystemExit("unknown action %r" % action)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
