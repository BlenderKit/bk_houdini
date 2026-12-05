"""Preferences for the Blendkit browser."""

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

import hou
from qtpy.QtCore import QObject, Signal
from qtpy.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

SEARCH_ORDERS = (
    ("", "Default"),
    ("-created", "Newest"),
    ("created", "Oldest"),
    ("-bookmarks", "Bookmarks: High to Low"),
    ("bookmarks", "Bookmarks: Low to High"),
    ("-score", "Score: High to Low"),
    ("score", "Score: Low to High"),
    ("-working_hours", "Complexity: High to Low"),
    ("working_hours", "Complexity: Low to High"),
    ("-quality", "Quality: High to Low"),
    ("quality", "Quality: Low to High"),
)
FILTER_CHOICES = {
    "license": (
        ("ANY", "Any"),
        ("royalty_free", "Royalty Free"),
        ("cc_zero", "Creative Commons Zero"),
    ),
    "modelStyle": (
        ("ANY", "Any"),
        ("REALISTIC", "Realistic"),
        ("PAINTERLY", "Painterly"),
        ("LOWPOLY", "Lowpoly"),
        ("ANIME", "Anime"),
        ("2D_VECTOR", "2D Vector"),
        ("3D_GRAPHICS", "3D Graphics"),
        ("OTHER", "Other"),
    ),
    "condition": (
        ("UNSPECIFIED", "Any"),
        ("NEW", "New"),
        ("USED", "Used"),
        ("OLD", "Old"),
        ("DESOLATE", "Desolate"),
    ),
}
# Labels, API prefix, UI limits/defaults, unit multiplier, applicable asset types.
FILTER_RANGES = (
    (
        "Texture resolution",
        "textureResolutionMax",
        64,
        16384,
        256,
        4096,
        " px",
        1,
        ("model", "material"),
    ),
    ("Polygon count", "faceCount", 0, 100000000, 0, 1000000, "", 1, ("model",)),
    (
        "File size",
        "files_size",
        0,
        100000,
        0,
        1000,
        " MB",
        1024 * 1024,
        ("model", "material", "scene"),
    ),
    ("Design year", "designYear", 1900, 2100, 1900, 2100, "", 1, ("model",)),
)


def validate_search_options(order, filters):
    if not isinstance(order, str) or order not in dict(SEARCH_ORDERS):
        raise ValueError("Invalid search result order.")
    if not isinstance(filters, dict):
        raise TypeError("Search filters must be an object.")
    valid_keys = {"quality_gte", "animated", "modifiers", *FILTER_CHOICES}
    for _, prefix, lower, upper, _, _, _, scale, _ in FILTER_RANGES:
        keys = (prefix + "_gte", prefix + "_lte")
        valid_keys.update(keys)
        for key in keys:
            if key in filters and (
                type(filters[key]) is not int
                or not lower * scale <= filters[key] <= upper * scale
            ):
                raise ValueError(f"Invalid search filter: {key}")
        if all(key in filters for key in keys) and filters[keys[0]] > filters[keys[1]]:
            raise ValueError(f"Search minimum exceeds maximum: {prefix}")
    if filters.keys() - valid_keys:
        raise ValueError("Unknown search filter.")
    for key, choices in FILTER_CHOICES.items():
        if key in filters and filters[key] not in dict(choices):
            raise ValueError(f"Invalid search filter: {key}")
    if "quality_gte" in filters and (
        type(filters["quality_gte"]) is not int or not 0 <= filters["quality_gte"] <= 10
    ):
        raise ValueError("Minimum quality must be between 0 and 10.")
    if "animated" in filters and filters["animated"] is not True:
        raise ValueError("Invalid animated search filter.")
    if "modifiers" in filters and filters["modifiers"] != "nodes":
        raise ValueError("Invalid Geometry Nodes search filter.")


@dataclass
class Preferences:
    thumbnail_size: int = 128
    global_dir: str = ""
    search_free_only: bool = False
    blender_exe: str = ""
    max_resolution: str = "2048"
    search_order: str = ""
    search_filters: dict[str, str | int | bool] = field(default_factory=dict)
    obj_unpack_original_materials: bool = True

    def cache_dir(self):
        return self.global_dir or str(
            Path(os.environ.get("XDG_DATA_HOME") or Path.home()) / "blenderkit_data"
        )


def _path():
    return Path(hou.getenv("HOUDINI_USER_PREF_DIR")) / "blendkit_prefs.json"


def load():
    path = _path()
    if not path.exists():
        return Preferences()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise TypeError(f"Invalid Blendkit preferences: {path}")
    prefs = Preferences(
        **{key: data[key] for key in Preferences.__dataclass_fields__ if key in data}
    )
    if (
        type(prefs.thumbnail_size) is not int
        or not 48 <= prefs.thumbnail_size <= 256
        or not isinstance(prefs.global_dir, str)
        or type(prefs.search_free_only) is not bool
        or type(prefs.obj_unpack_original_materials) is not bool
        or not isinstance(prefs.blender_exe, str)
        or not isinstance(prefs.max_resolution, str)
        or prefs.max_resolution
        not in {"512", "1024", "2048", "4096", "8192", "ORIGINAL"}
    ):
        raise ValueError(f"Invalid Blendkit preferences: {path}")
    validate_search_options(prefs.search_order, prefs.search_filters)
    return prefs


def save(prefs):
    validate_search_options(prefs.search_order, prefs.search_filters)
    if type(prefs.obj_unpack_original_materials) is not bool:
        raise ValueError("OBJ unpack and original material setting must be a boolean.")
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(prefs), indent=2), encoding="utf-8")


class _Events(QObject):
    changed = Signal()


events = _Events()


class SettingsDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Blendkit Settings")
        self.setMinimumWidth(440)
        prefs = load()
        layout = QVBoxLayout(self)
        tabs = QTabWidget()
        layout.addWidget(tabs)

        general = QWidget()
        general_form = QFormLayout(general)
        workflow = QLabel(
            "Recommended/default workflow: Solaris with USD/MaterialX.\n"
            "OBJ is a basic alternative using native geometry and USD Preview Surface materials."
        )
        workflow.setWordWrap(True)
        general_form.addRow(workflow)
        self.obj_unpack_original_materials = QCheckBox(
            "Unpack and assign original materials in OBJ"
        )
        self.obj_unpack_original_materials.setChecked(
            prefs.obj_unpack_original_materials
        )
        self.obj_unpack_original_materials.setToolTip(
            "Enabled by default for new OBJ model/scene imports. Uses more memory. "
            "Original per-part USD Preview materials are restored; unsupported "
            "materials are reported. Disable to keep imports packed. "
            "Solaris remains the recommended/default workflow."
        )
        general_form.addRow("OBJ imports", self.obj_unpack_original_materials)
        self.thumbnail_size = QSpinBox()
        self.thumbnail_size.setRange(48, 256)
        self.thumbnail_size.setSuffix(" px")
        self.thumbnail_size.setValue(prefs.thumbnail_size)
        general_form.addRow("Thumbnail size", self.thumbnail_size)
        tabs.addTab(general, "General")

        files = QWidget()
        files_form = QFormLayout(files)
        self.directory = QLineEdit(prefs.global_dir)
        self.directory.setPlaceholderText(prefs.cache_dir())
        browse = QPushButton("Browse...")
        browse.clicked.connect(self._browse)
        row = QHBoxLayout()
        row.addWidget(self.directory)
        row.addWidget(browse)
        files_form.addRow("Download directory", row)
        files_form.addRow(
            QLabel(
                "Used for assets, converted USD and thumbnails. Empty uses the Blendkit default."
            )
        )
        tabs.addTab(files, "Files")

        self.blender_exe = QLineEdit(prefs.blender_exe)
        self.blender_exe.setPlaceholderText(
            "Use BLENDER_PATH or the Client's stored Blender"
        )
        blender_browse = QPushButton("Browse...")
        blender_browse.clicked.connect(self._browse_blender)
        blender_row = QHBoxLayout()
        blender_row.addWidget(self.blender_exe)
        blender_row.addWidget(blender_browse)
        files_form.addRow("Blender 5+ executable", blender_row)
        self.max_resolution = QComboBox()
        self.max_resolution.addItems(
            ["512", "1024", "2048", "4096", "8192", "ORIGINAL"]
        )
        self.max_resolution.setCurrentText(prefs.max_resolution)
        files_form.addRow("Maximum texture resolution", self.max_resolution)

        search = QWidget()
        search_form = QFormLayout(search)
        self.free_first = QCheckBox("Show free assets first")
        self.free_first.setChecked(prefs.search_free_only)
        search_form.addRow(self.free_first)
        tabs.addTab(search, "Search")
        self.search_order = prefs.search_order
        self.search_filters = prefs.search_filters

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _browse(self):
        directory = QFileDialog.getExistingDirectory(
            self, "Blendkit Download Directory", self.directory.text()
        )
        if directory:
            self.directory.setText(directory)

    def _save(self):
        prefs = Preferences(
            thumbnail_size=self.thumbnail_size.value(),
            global_dir=self.directory.text().strip(),
            search_free_only=self.free_first.isChecked(),
            blender_exe=self.blender_exe.text().strip(),
            max_resolution=self.max_resolution.currentText(),
            search_order=self.search_order,
            search_filters=self.search_filters,
            obj_unpack_original_materials=self.obj_unpack_original_materials.isChecked(),
        )
        try:
            if prefs.blender_exe:
                from .download import validate_blender_executable

                prefs.blender_exe = validate_blender_executable(prefs.blender_exe)
            save(prefs)
        except (OSError, ValueError) as exc:
            QMessageBox.critical(self, "Blendkit Settings", str(exc))
            return
        events.changed.emit()
        self.accept()

    def _browse_blender(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Blender 5+ Executable", self.blender_exe.text()
        )
        if path:
            self.blender_exe.setText(path)


def open_settings():
    try:
        SettingsDialog(hou.qt.mainWindow()).exec()
    except (OSError, ValueError, TypeError) as exc:
        hou.ui.displayMessage(str(exc), severity=hou.severityType.Error)
