"""Let cairosvg find Homebrew's cairo on macOS.

uv's Python does not search /opt/homebrew/lib, and uv drops DYLD_* variables,
so setting one in the shell does not help. ctypes reads the variable each time
it looks up a library, so setting it here, before cairosvg is imported, works.
"""

import os
import sys
from pathlib import Path

_VAR = "DYLD_FALLBACK_LIBRARY_PATH"
_BREW_LIBS = ("/opt/homebrew/lib", "/usr/local/lib")


def setup() -> None:
    """Add Homebrew's library folders to the search path. No-op off macOS."""
    if sys.platform != "darwin":
        return
    paths = [p for p in os.environ.get(_VAR, "").split(":") if p]
    paths += [p for p in _BREW_LIBS if p not in paths and Path(p).is_dir()]
    os.environ[_VAR] = ":".join(paths)
