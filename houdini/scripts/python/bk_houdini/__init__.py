"""Blendkit integration for Houdini."""

import sys
from pathlib import Path

lib_dir = str(Path(__file__).resolve().parent / "lib")
if lib_dir not in sys.path:
    sys.path.insert(0, lib_dir)

try:
    from ._build_version import VERSION as __version__
except ModuleNotFoundError as exc:
    if exc.name != __name__ + "._build_version":
        raise
    __version__ = "dev"
