"""Blendkit integration for Houdini."""

import sys
from pathlib import Path

lib_dir = str(Path(__file__).resolve().parent / "lib")
if lib_dir not in sys.path:
    sys.path.insert(0, lib_dir)
