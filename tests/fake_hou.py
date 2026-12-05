"""A minimal stand-in for Houdini's ``hou`` module, for CI runs without Houdini.

``tests/test_houdini.py`` imports it as ``hou`` when the real module is
missing. It covers what the browser, Client, login, settings and download
code touch outside node creation: preference paths, version strings, error
classes and the UI hooks (``hou.ui`` / ``hou.qt``), which do nothing here.
Tests that build Solaris or OBJ nodes are skipped (see ``needs_houdini``).
"""

import os
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock

IS_FAKE = True

_PREFS = tempfile.mkdtemp(prefix="bk_houdini_prefs_")
_ENV = {"HOUDINI_USER_PREF_DIR": _PREFS, "HIP": _PREFS}


class Error(Exception):
    """Base of Houdini's exceptions."""


class OperationFailed(Error):
    pass


class PermissionError(Error):
    pass


class NotAvailable(Error):
    pass


class InvalidInput(Error):
    pass


class ObjectWasDeleted(Error):
    pass


def getenv(name, default=None):
    return _ENV.get(name, os.environ.get(name, default))


def applicationVersion():
    return (22, 0, 466)


def applicationVersionString():
    return "22.0.466"


def node(path):
    return None


def selectedNodes():
    return ()


severityType = SimpleNamespace(
    Message="Message",
    ImportantMessage="ImportantMessage",
    Warning="Warning",
    Error="Error",
)
qt = SimpleNamespace(mainWindow=lambda: None, styleSheet=lambda: "")
ui = MagicMock(name="hou.ui")
paneTabType = MagicMock(name="hou.paneTabType")


def __getattr__(name):
    # Anything else (node categories, enums) is an inert placeholder.
    value = MagicMock(name=f"hou.{name}")
    globals()[name] = value
    return value
