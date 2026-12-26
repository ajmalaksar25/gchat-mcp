"""What Windows needs its own calls for: file locks, the real path of an open file, the console. Standard library only.

Imported on Windows only (`files`, `safefile`, `tui`).
"""
import codecs
import ctypes
import msvcrt
import os
import sys
import time
from ctypes import wintypes as w
from pathlib import Path

k32 = ctypes.WinDLL("kernel32", use_last_error=True)


def _api(name: str, result, *args):
    f = getattr(k32, name)
    f.restype, f.argtypes = result, args
    return f


class _Overlapped(ctypes.Structure):
    _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t), ("Offset", w.DWORD),
                ("OffsetHigh", w.DWORD), ("hEvent", w.HANDLE)]


class _Key(ctypes.Structure):
    """INPUT_RECORD, read as a KEY_EVENT_RECORD (the only kind used here)."""
    _fields_ = [("type", w.WORD), ("_", w.WORD), ("down", w.BOOL), ("repeat", w.WORD), ("vk", w.WORD),
                ("scan", w.WORD), ("char", w.WORD), ("control", w.DWORD)]


_LockFileEx = _api("LockFileEx", w.BOOL, w.HANDLE, w.DWORD, w.DWORD, w.DWORD, w.DWORD, ctypes.POINTER(_Overlapped))
_FinalPath = _api("GetFinalPathNameByHandleW", w.DWORD, w.HANDLE, w.LPWSTR, w.DWORD, w.DWORD)
_GetMode = _api("GetConsoleMode", w.BOOL, w.HANDLE, ctypes.POINTER(w.DWORD))
_SetMode = _api("SetConsoleMode", w.BOOL, w.HANDLE, w.DWORD)
_ReadInput = _api("ReadConsoleInputW", w.BOOL, w.HANDLE, ctypes.POINTER(_Key), w.DWORD, ctypes.POINTER(w.DWORD))
_Wait = _api("WaitForMultipleObjects", w.DWORD, w.DWORD, ctypes.POINTER(w.HANDLE), w.BOOL, w.DWORD)
_CreateEvent = _api("CreateEventW", w.HANDLE, ctypes.c_void_p, w.BOOL, w.BOOL, w.LPCWSTR)
_SetEvent = _api("SetEvent", w.BOOL, w.HANDLE)

FAIL_IMMEDIATELY, EXCLUSIVE, LOCK_VIOLATION = 1, 2, 33


def lock(fd: int, shared: bool = False, wait: bool = True) -> None:
    """Lock an open file until it is closed; BlockingIOError when it is taken and `wait` is off.

    A lock here also keeps others from reading the locked bytes, so it is on one byte far past the end."""
    where = _Overlapped(OffsetHigh=0x7FFFFFFF)
    flags = (0 if shared else EXCLUSIVE) | (0 if wait else FAIL_IMMEDIATELY)
    if not _LockFileEx(msvcrt.get_osfhandle(fd), flags, 0, 1, 0, ctypes.byref(where)):
        code = ctypes.get_last_error()
        raise BlockingIOError("locked") if code == LOCK_VIOLATION else ctypes.WinError(code)


def fd_path(fd: int) -> Path:
    """The real path of an open file: links, short names and letter case resolved."""
    buf = ctypes.create_unicode_buffer(32768)
    if not _FinalPath(msvcrt.get_osfhandle(fd), buf, len(buf), 0):
        raise ctypes.WinError(ctypes.get_last_error())
    s = buf.value
    return Path("\\\\" + s[8:] if s.startswith("\\\\?\\UNC\\") else s.removeprefix("\\\\?\\"))


KEY_EVENT, RESIZE_EVENT, VK_MENU, TIMEOUT, FAILED = 1, 4, 0x12, 0x102, 0xFFFFFFFF


class Terminal:
    """The console in raw mode, with the interface of `tui.Terminal`. OSError when there is no console."""

    def __init__(self):
        self.stdin, self.stdout = (msvcrt.get_osfhandle(s.fileno()) for s in (sys.stdin, sys.stdout))
        self.old = [(h, self._mode(h)) for h in (self.stdin, self.stdout)]
        self.event = _CreateEvent(None, False, False, None)
        self.decode = codecs.getincrementaldecoder("utf-16-le")("ignore").decode

    @staticmethod
    def _mode(handle) -> int:
        mode = w.DWORD()
        if not _GetMode(handle, ctypes.byref(mode)):
            raise ctypes.WinError(ctypes.get_last_error())
        return mode.value

    def raw(self) -> None:
        (_, given), (_, shown) = self.old
        # no line editing, echo or Ctrl-C handling; window sizes reported; keys as the sequences other systems send
        for handle, mode in ((self.stdin, given & ~0x7 | 0x8 | 0x200), (self.stdout, shown | 0x1 | 0x4)):
            if not _SetMode(handle, mode):
                raise ctypes.WinError(ctypes.get_last_error())

    def restore(self) -> None:
        for handle, mode in self.old:
            _SetMode(handle, mode)

    def wake(self, *_) -> None:
        _SetEvent(self.event)

    def read(self, seconds: float, wakes: bool = True) -> str | None:
        stop, handles = time.monotonic() + seconds, (w.HANDLE * 2)(self.stdin, self.event)
        records, got = (_Key * 1024)(), w.DWORD()
        while True:
            left = max(0, int((stop - time.monotonic()) * 1000))
            ready = _Wait(2 if wakes else 1, handles, False, left)
            if ready == FAILED:
                raise ctypes.WinError(ctypes.get_last_error())
            if ready:  # nothing typed in time, or woken
                return ""
            if not _ReadInput(self.stdin, records, len(records), ctypes.byref(got)):
                return None
            seen = records[:got.value]
            # releasing Alt carries a character that was typed or pasted as its number
            text = self.decode(b"".join(k.char.to_bytes(2, "little") * max(1, k.repeat) for k in seen
                                        if k.type == KEY_EVENT and k.char and (k.down or k.vk == VK_MENU)))
            if text or wakes and any(k.type == RESIZE_EVENT for k in seen):
                return text


def powershell() -> str:
    return os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), r"System32\WindowsPowerShell\v1.0\powershell.exe")
