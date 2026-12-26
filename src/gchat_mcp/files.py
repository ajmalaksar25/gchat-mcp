"""File locks, atomic replace and reads that behave the same on macOS, Linux and Windows."""
import os
import time
from pathlib import Path

WINDOWS = os.name == "nt"

if WINDOWS:
    from .windows import lock
else:
    import fcntl

    def lock(fd: int, shared: bool = False, wait: bool = True) -> None:
        """Lock an open file until it is closed; BlockingIOError when it is taken and `wait` is off."""
        fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | (0 if wait else fcntl.LOCK_NB))


def _again(do):
    """Windows refuses to open, replace or delete a file while another process does something else with it. That lasts
    a moment: try again for 2 seconds."""
    stop = time.monotonic() + 2
    while True:
        try:
            return do()
        except PermissionError:
            if not WINDOWS or time.monotonic() > stop:
                raise
            time.sleep(0.01)


def replace(tmp: Path, path: Path) -> None:
    _again(lambda: os.replace(tmp, path))


def unlink(path: Path) -> None:
    _again(lambda: path.unlink(missing_ok=True))


def read_text(path: Path) -> str:
    """The text of a file that others may replace at any time."""
    return _again(lambda: path.read_text(encoding="utf-8"))
