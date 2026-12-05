"""Preferences for the Blendkit browser."""

import json
import os
import platform
from dataclasses import asdict, dataclass, field
from pathlib import Path

import hou
from qtpy.QtCore import QObject, Qt, QUrl, Signal
from qtpy.QtGui import QDesktopServices
from qtpy.QtWidgets import (
    QApplication,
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
        ("model", "material", "hdr"),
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
        ("model", "material", "scene", "hdr"),
    ),
    ("Design year", "designYear", 1900, 2100, 1900, 2100, "", 1, ("model",)),
)


def validate_search_options(order, filters):
    if not isinstance(order, str) or order not in dict(SEARCH_ORDERS):
        raise ValueError("Invalid search result order.")
    if not isinstance(filters, dict):
        raise TypeError("Search filters must be an object.")
    valid_keys = {
        "quality_gte",
        "animated",
        "modifiers",
        "trueHDR",
        "bookmarks_rating",
        *FILTER_CHOICES,
    }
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
    if "trueHDR" in filters and filters["trueHDR"] is not True:
        raise ValueError("Invalid true HDR search filter.")
    if "bookmarks_rating" in filters and filters["bookmarks_rating"] != 1:
        raise ValueError("Invalid bookmarks search filter.")


PROXY_CHOICES = (
    ("SYSTEM", "System proxy"),
    ("ENVIRONMENT", "Environment variables"),
    ("NONE", "No proxy"),
    ("CUSTOM", "Custom address"),
)
SSL_CHOICES = (
    ("ENABLED", "Verify certificates (recommended)"),
    ("DISABLED", "Do not verify certificates"),
)
ISSUES_URL = "https://github.com/BlenderKit/bk_houdini/issues/new"
RELEASES_API = "https://api.github.com/repos/BlenderKit/bk_houdini/releases?per_page=20"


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
    proxy_which: str = "SYSTEM"
    proxy_address: str = ""
    trusted_ca_certs: str = ""
    ssl_context: str = "ENABLED"
    clipboard_scan: bool = True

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
        or prefs.proxy_which not in dict(PROXY_CHOICES)
        or prefs.ssl_context not in dict(SSL_CHOICES)
        or not isinstance(prefs.proxy_address, str)
        or not isinstance(prefs.trusted_ca_certs, str)
        or type(prefs.clipboard_scan) is not bool
    ):
        raise ValueError(f"Invalid Blendkit preferences: {path}")
    validate_search_options(prefs.search_order, prefs.search_filters)
    return prefs


def client_options(prefs):
    """Options used when Houdini has to start the shared Blendkit Client."""
    return {
        "global_dir": prefs.cache_dir(),
        "proxy_which": prefs.proxy_which,
        "proxy_address": prefs.proxy_address,
        "trusted_ca_certs": prefs.trusted_ca_certs,
        "ssl_context": prefs.ssl_context,
    }


def validate_network(prefs):
    if prefs.proxy_which not in dict(PROXY_CHOICES):
        raise ValueError("Invalid proxy setting.")
    if prefs.ssl_context not in dict(SSL_CHOICES):
        raise ValueError("Invalid SSL setting.")
    if prefs.proxy_which == "CUSTOM" and not prefs.proxy_address.startswith(
        ("http://", "https://")
    ):
        raise ValueError("A custom proxy address must start with http:// or https://")
    if prefs.trusted_ca_certs and not Path(prefs.trusted_ca_certs).is_file():
        raise ValueError(f"Certificate file not found: {prefs.trusted_ca_certs}")


def environment_info():
    from . import __version__, client

    return "\n".join(
        (
            f"Blendkit for Houdini: {__version__}",
            f"Houdini: {hou.applicationVersionString()}",
            f"Platform: {platform.platform()}",
            f"Python: {platform.python_version()}",
            f"Client log: {client.client_log_path()}",
        )
    )


def newer_release(current, releases):
    """The newest release tag newer than ``current`` (X.Y.STAMP), or None."""

    def key(tag):
        parts = str(tag).lstrip("v").split("-")[0].split(".")
        return (
            tuple(int(part) for part in parts)
            if all(part.isdigit() for part in parts)
            else None
        )

    current_key = key(current)
    best = None
    for release in releases:
        if not isinstance(release, dict) or release.get("draft"):
            continue
        tag = release.get("tag_name")
        tag_key = key(tag)
        if tag_key is None or (current_key is not None and tag_key <= current_key):
            continue
        if best is None or tag_key > key(best["tag_name"]):
            best = release
    return best


def check_for_updates():
    """Ask GitHub for a newer release; returns (message, release URL or "")."""
    import urllib.request

    from . import __version__

    if __version__ == "dev":
        return "This is a development checkout; updates are not checked.", ""
    request = urllib.request.Request(
        RELEASES_API,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "bk_houdini"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        releases = json.loads(response.read())
    if not isinstance(releases, list):
        raise TypeError("Unexpected response from GitHub.")
    if "alpha" not in __version__:
        releases = [r for r in releases if not r.get("prerelease")]
    release = newer_release(__version__, releases)
    if release is None:
        return f"Blendkit for Houdini {__version__} is up to date.", ""
    return (
        f"Version {release['tag_name']} is available (installed: {__version__}).",
        str(release.get("html_url") or ""),
    )


def open_path(path, *, is_file=False):
    path = Path(path)
    if is_file and not path.is_file():
        raise OSError(
            f"{path} does not exist yet. It is created when the Client starts."
        )
    if not is_file:
        path.mkdir(parents=True, exist_ok=True)
    if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
        raise OSError(f"Could not open {path}")


def save(prefs):
    validate_search_options(prefs.search_order, prefs.search_filters)
    validate_network(prefs)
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
        tabs = self.tabs = QTabWidget()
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
        self.clipboard_scan = QCheckBox("Search asset IDs copied from blendkit.com")
        self.clipboard_scan.setToolTip(
            "When the clipboard contains asset_base_id:<id> (the website's "
            "'Copy to clipboard' button), the browser searches for that asset."
        )
        self.clipboard_scan.setChecked(prefs.clipboard_scan)
        search_form.addRow(self.clipboard_scan)
        tabs.addTab(search, "Search")

        tabs.addTab(self._account_tab(), "Account")

        network = QWidget()
        network_form = QFormLayout(network)
        self.proxy_which = QComboBox()
        for value, label in PROXY_CHOICES:
            self.proxy_which.addItem(label, value)
        self.proxy_which.setCurrentIndex(self.proxy_which.findData(prefs.proxy_which))
        network_form.addRow("Proxy", self.proxy_which)
        self.proxy_address = QLineEdit(prefs.proxy_address)
        self.proxy_address.setPlaceholderText("http://ip:port")
        network_form.addRow("Proxy address", self.proxy_address)
        self.proxy_which.currentIndexChanged.connect(
            lambda: self.proxy_address.setEnabled(
                self.proxy_which.currentData() == "CUSTOM"
            )
        )
        self.proxy_address.setEnabled(prefs.proxy_which == "CUSTOM")
        self.trusted_ca_certs = QLineEdit(prefs.trusted_ca_certs)
        self.trusted_ca_certs.setPlaceholderText("Optional PEM certificate bundle")
        network_form.addRow("Trusted CA certificates", self.trusted_ca_certs)
        self.ssl_context = QComboBox()
        for value, label in SSL_CHOICES:
            self.ssl_context.addItem(label, value)
        self.ssl_context.setCurrentIndex(self.ssl_context.findData(prefs.ssl_context))
        network_form.addRow("SSL", self.ssl_context)
        note = QLabel(
            "Used when Houdini starts the Blendkit Client. A Client already started "
            "by Blender keeps Blender's network settings until it restarts."
        )
        note.setWordWrap(True)
        network_form.addRow(note)
        tabs.addTab(network, "Network")

        tabs.addTab(self._support_tab(prefs), "Support")
        self.search_order = prefs.search_order
        self.search_filters = prefs.search_filters

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _account_tab(self):
        from . import auth

        widget = QWidget()
        form = QVBoxLayout(widget)
        self.account = auth.account()
        self.account_label = QLabel()
        self.account_label.setWordWrap(True)
        form.addWidget(self.account_label)
        row = QHBoxLayout()
        self.login_button = QPushButton("Log in")
        self.login_button.clicked.connect(lambda: self.account.login(signup=False))
        self.signup_button = QPushButton("Sign up")
        self.signup_button.clicked.connect(lambda: self.account.login(signup=True))
        self.logout_button = QPushButton("Log out")
        self.logout_button.clicked.connect(self.account.logout)
        for button in (self.login_button, self.signup_button, self.logout_button):
            row.addWidget(button)
        form.addLayout(row)
        info = QLabel(
            "Login opens blendkit.com in your web browser. The session is shared "
            "with the Blender add-on through the Blendkit Client."
        )
        info.setWordWrap(True)
        form.addWidget(info)
        form.addStretch()
        self.account.changed.connect(self._update_account)
        self.account.message.connect(self.account_label.setText)
        self._update_account()
        return widget

    def _update_account(self):
        logged_in = self.account.logged_in
        self.account_label.setText(
            f"Logged in as {self.account.display_name()}."
            if logged_in
            else "Not logged in. Free assets are available without an account."
        )
        self.login_button.setVisible(not logged_in)
        self.signup_button.setVisible(not logged_in)
        self.logout_button.setVisible(logged_in)

    def _support_tab(self, prefs):
        from . import __version__, client

        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.addWidget(QLabel(f"Blendkit for Houdini {__version__}"))
        self.support_status = QLabel()
        self.support_status.setWordWrap(True)
        self.support_status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        for label, action in (
            (
                "Open Client log",
                lambda: open_path(client.client_log_path(), is_file=True),
            ),
            ("Open download directory", lambda: open_path(prefs.cache_dir())),
            ("Copy environment info", self._copy_environment),
            ("Report a bug", self._report_bug),
            ("Check for updates", self._check_updates),
        ):
            button = QPushButton(label)
            button.clicked.connect(lambda _=False, a=action: self._support(a))
            layout.addWidget(button)
        layout.addWidget(self.support_status)
        layout.addStretch()
        return widget

    def _support(self, action):
        try:
            action()
        except (OSError, ValueError, TypeError, KeyError) as exc:
            self.support_status.setText(str(exc))

    def _copy_environment(self):
        QApplication.clipboard().setText(environment_info())
        self.support_status.setText(
            "Environment info copied. Remove private information before sharing logs."
        )

    def _report_bug(self):
        if not QDesktopServices.openUrl(QUrl(ISSUES_URL)):
            raise OSError(f"Open {ISSUES_URL} to report a bug.")
        self.support_status.setText(
            "Paste the environment info and the Client log's last lines into the report."
        )

    def _check_updates(self):
        message, url = check_for_updates()
        self.support_status.setText(message)
        if url:
            QDesktopServices.openUrl(QUrl(url))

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
            proxy_which=self.proxy_which.currentData(),
            proxy_address=self.proxy_address.text().strip(),
            trusted_ca_certs=self.trusted_ca_certs.text().strip(),
            ssl_context=self.ssl_context.currentData(),
            clipboard_scan=self.clipboard_scan.isChecked(),
        )
        try:
            if prefs.blender_exe:
                from .download import validate_blender_executable

                prefs.blender_exe = validate_blender_executable(prefs.blender_exe)
            save(prefs)
        except (OSError, ValueError) as exc:
            QMessageBox.critical(self, "Blendkit Settings", str(exc))
            return
        from . import client

        client.bridge().configure(client_options(prefs))
        events.changed.emit()
        self.accept()

    def _browse_blender(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Blender 5+ Executable", self.blender_exe.text()
        )
        if path:
            self.blender_exe.setText(path)


def open_settings(*, tab=None):
    try:
        dialog = SettingsDialog(hou.qt.mainWindow())
        for index in range(dialog.tabs.count()):
            if dialog.tabs.tabText(index) == tab:
                dialog.tabs.setCurrentIndex(index)
        dialog.exec()
    except (OSError, ValueError, TypeError) as exc:
        hou.ui.displayMessage(str(exc), severity=hou.severityType.Error)
