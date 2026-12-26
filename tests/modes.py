"""File modes: Windows has none (its files take the access rights of the user's folder), so there is nothing to check."""
import os
import stat
from pathlib import Path


def has_mode(path, want: int) -> bool:
    return os.name == "nt" or stat.S_IMODE(Path(path).stat().st_mode) == want
