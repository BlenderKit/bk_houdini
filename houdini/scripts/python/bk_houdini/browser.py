"""Dockable Blendkit asset browser."""

import math
import os
import uuid
from pathlib import Path
from urllib.parse import quote, urlsplit

import hou
from qtpy.QtCore import QSize, Qt, QTimer, QUrl, Signal
from qtpy.QtGui import QColor, QDesktopServices, QIcon, QPainter, QPixmap
from qtpy.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from . import client, settings

ICONS = Path(__file__).parent / "data" / "icons"
VERIFY_ICONS = {
    "ready": "vs_ready.png",
    "on_hold": "vs_on_hold.png",
    "uploaded": "vs_uploaded.png",
    "uploading": "vs_uploading.png",
    "rejected": "vs_rejected.png",
    "deleted": "vs_deleted.png",
}


def thumbnail_icon(asset, path, size):
    pixmap = QPixmap(str(path))
    if pixmap.isNull():
        pixmap = QPixmap(str(ICONS / "thumbnail_notready.jpg"))
    pixmap = pixmap.scaled(
        size, size, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation
    )
    painter = QPainter(pixmap)
    price = asset.get("priceExVatFormatted") or asset.get("price")
    if not asset.get("isFree", False) and price:
        text = str(price)
        width = painter.fontMetrics().horizontalAdvance(text) + 10
        painter.fillRect(4, 4, width, 20, QColor("#9620d1"))
        painter.setPen(Qt.white)
        painter.drawText(9, 19, text)
    if asset.get("canDownload", True) == 0:
        painter.drawPixmap(
            size - 24,
            size - 24,
            QPixmap(str(ICONS / "locked.png")).scaled(
                20, 20, Qt.KeepAspectRatio, Qt.SmoothTransformation
            ),
        )
    status = str(asset.get("verificationStatus") or "").lower().replace(" ", "_")
    if status in VERIFY_ICONS:
        painter.drawPixmap(
            size - 24,
            4,
            QPixmap(str(ICONS / VERIFY_ICONS[status])).scaled(
                20, 20, Qt.KeepAspectRatio, Qt.SmoothTransformation
            ),
        )
    painter.end()
    return QIcon(pixmap)


def cached_thumbnail(asset, directory):
    for key in (
        "thumbnailSmallUrlWebp",
        "thumbnailSmallUrl",
        "thumbnailMiddleUrlWebp",
        "thumbnailMiddleUrl",
    ):
        url = asset.get(key) or ""
        name = urlsplit(url).path.rsplit("/", 1)[-1]
        if name:
            for candidate in (name, quote(name, safe="")):
                path = Path(directory) / candidate
                if path.is_file():
                    return path
    return None


class AssetDetailDialog(QDialog):
    """Non-modal asset details, following Maya's thumbnail and metadata layout."""

    author_requested = Signal(object)
    view_requested = Signal()
    actions_requested = Signal(object)

    def __init__(self, asset, parent=None, thumb_path=""):
        super().__init__(parent)
        self.asset = asset
        self.setWindowTitle(str(asset.get("name") or "Asset details"))
        self.setWindowModality(Qt.NonModal)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setMinimumWidth(420)
        self.resize(520, 460)
        root = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        body = QWidget()
        content = QVBoxLayout(body)
        header = QHBoxLayout()
        self.thumbnail = QLabel()
        self.thumbnail.setFixedSize(128, 128)
        self.thumbnail.setAlignment(Qt.AlignCenter)
        self._set_thumbnail(thumb_path)
        header.addWidget(self.thumbnail, 0, Qt.AlignTop)
        self.info = QFormLayout()
        self.fields = {}
        author = asset.get("author") or {}

        def row(label, value):
            widget = QLabel(str(value) if value not in (None, "") else "Not available")
            widget.setTextFormat(Qt.PlainText)
            widget.setWordWrap(True)
            widget.setTextInteractionFlags(
                Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard
            )
            self.fields[label] = widget
            self.info.addRow(label, widget)

        row("Name", asset.get("name"))
        row("Author", author.get("fullName") or asset.get("authorUsername"))
        row("Type", str(asset.get("assetType") or "").capitalize())
        row(
            "Price",
            "FREE"
            if asset.get("isFree")
            else asset.get("priceExVatFormatted") or asset.get("price"),
        )
        license_name = str(asset.get("license") or "").lower()
        row(
            "License",
            {
                "royalty_free": "Royalty Free",
                "cc_zero": "CC0",
                "cc-zero": "CC0",
                "cc0": "CC0",
                "editorial": "Editorial",
                "commercial": "Commercial",
            }.get(license_name, license_name.replace("_", " ").title()),
        )
        row("Downloads", asset.get("downloadCount"))
        average = asset.get("ratingsAverage")
        count = asset.get("ratingsCount")
        quality = average.get("quality") if isinstance(average, dict) else average
        count = count.get("quality") if isinstance(count, dict) else count
        if quality is None:
            rating = "Not rated"
        elif (
            isinstance(quality, (int, float))
            and math.isfinite(quality)
            and 0 <= quality <= 10
        ):
            filled = round(quality)
            rating = "\u2605" * filled + "\u2606" * (10 - filled)
            rating += f"  {quality:.1f}/10 ({count or 0})"
        else:
            rating = "Unavailable (invalid rating)"
        row("Rating", rating)
        self.fields["Rating"].setStyleSheet("color: #f5c33b;")
        header.addLayout(self.info, 1)
        content.addLayout(header)
        for label, value in (
            ("Description", asset.get("description")),
            ("Tags", ", ".join(str(tag) for tag in asset.get("tags") or [])),
        ):
            if value:
                content.addWidget(QLabel(label))
                widget = QLabel(str(value))
                widget.setTextFormat(Qt.PlainText)
                widget.setWordWrap(True)
                widget.setTextInteractionFlags(
                    Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard
                )
                self.fields[label] = widget
                content.addWidget(widget)
        content.addStretch()
        scroll.setWidget(body)
        root.addWidget(scroll, 1)
        buttons = QHBoxLayout()
        if author.get("id"):
            more = QPushButton("More by this author")
            more.clicked.connect(lambda: self.author_requested.emit(author["id"]))
            buttons.addWidget(more)
        view = QPushButton("View on Blendkit.com")
        view.setEnabled(bool(asset.get("assetBaseId") or asset.get("id")))
        view.clicked.connect(self.view_requested)
        buttons.addWidget(view)
        actions = QPushButton("Actions...")
        actions.clicked.connect(
            lambda: self.actions_requested.emit(
                actions.mapToGlobal(actions.rect().bottomLeft())
            )
        )
        buttons.addWidget(actions)
        close = QPushButton("Close")
        close.clicked.connect(self.close)
        buttons.addWidget(close)
        root.addLayout(buttons)
        margins = root.contentsMargins()
        content_width = 520 - margins.left() - margins.right() - 2 * scroll.frameWidth()
        height = (
            content.totalHeightForWidth(content_width)
            + buttons.sizeHint().height()
            + margins.top()
            + margins.bottom()
            + root.spacing()
            + 2 * scroll.frameWidth()
        )
        self.resize(520, height)

    def _set_thumbnail(self, path):
        pixmap = QPixmap(str(path or ""))
        if pixmap.isNull():
            pixmap = QPixmap(str(ICONS / "thumbnail_notready.jpg"))
        self.thumbnail.setPixmap(
            pixmap.scaled(
                128, 128, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation
            )
        )

    def _thumbnail(self, asset_id, path):
        if str(asset_id) in {
            str(self.asset.get("id") or ""),
            str(self.asset.get("assetBaseId") or ""),
        }:
            self._set_thumbnail(path)

    def show_near(self, position):
        screen = QApplication.screenAt(position)
        x, y = position.x() + 12, position.y() + 12
        if screen:
            available = screen.availableGeometry()
            self.resize(
                min(self.width(), available.width()),
                min(self.height(), available.height()),
            )
            x = max(available.left(), min(x, available.right() - self.width() + 1))
            y = max(available.top(), min(y, available.bottom() - self.height() + 1))
        self.move(x, y)
        self.show()


class AssetGrid(QListWidget):
    drag_requested = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.press_position = None
        self.press_item = None

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.press_position = event.pos()
            self.press_item = self.itemAt(event.pos())
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if (
            self.press_item is not None
            and self.press_position is not None
            and event.buttons() & Qt.LeftButton
            and (event.pos() - self.press_position).manhattanLength()
            >= QApplication.startDragDistance()
        ):
            item = self.press_item
            self.press_position = None
            self.press_item = None
            self.drag_requested.emit(item)
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self.press_position = None
        self.press_item = None
        super().mouseReleaseEvent(event)


class SearchFilters(QWidget):
    changed = Signal()

    def __init__(self, values, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.toggle = QPushButton("Filters")
        self.toggle.setCheckable(True)
        layout.addWidget(self.toggle)
        self.body = QWidget()
        self.form = QFormLayout(self.body)
        layout.addWidget(self.body)
        self.body.hide()
        self.toggle.toggled.connect(self.body.setVisible)
        self.quality = QSpinBox()
        self.quality.setRange(0, 10)
        self.quality.setSpecialValueText("Any")
        self.quality.setValue(values.get("quality_gte", 0))
        self.form.addRow("Minimum quality", self.quality)
        self.quality.valueChanged.connect(self._changed)
        self.choices = {}
        for key, label in (
            ("license", "License"),
            ("modelStyle", "Style"),
            ("condition", "Condition"),
        ):
            combo = QComboBox()
            for value, text in settings.FILTER_CHOICES[key]:
                combo.addItem(text, value)
            combo.setCurrentIndex(combo.findData(values.get(key, combo.itemData(0))))
            self.form.addRow(label, combo)
            self.choices[key] = combo
            combo.currentIndexChanged.connect(self._changed)
        self.animated = QCheckBox("Animated assets only")
        self.animated.setChecked(values.get("animated", False))
        self.nodes = QCheckBox("Uses Geometry Nodes")
        self.nodes.setChecked(values.get("modifiers") == "nodes")
        for checkbox in (self.animated, self.nodes):
            self.form.addRow(checkbox)
            checkbox.toggled.connect(self._changed)
        self.ranges = {}
        for (
            label,
            prefix,
            lower,
            upper,
            default_min,
            default_max,
            suffix,
            scale,
            types,
        ) in settings.FILTER_RANGES:
            row = QWidget()
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            enabled = QCheckBox(label)
            enabled.setChecked(prefix + "_gte" in values or prefix + "_lte" in values)
            row_layout.addWidget(enabled)
            spins = []
            for ending, default, text in (
                ("_gte", default_min, "Min"),
                ("_lte", default_max, "Max"),
            ):
                row_layout.addWidget(QLabel(text))
                spin = QSpinBox()
                spin.setRange(lower, upper)
                spin.setSuffix(suffix)
                spin.setValue(values.get(prefix + ending, default * scale) // scale)
                spin.setEnabled(enabled.isChecked())
                enabled.toggled.connect(spin.setEnabled)
                spin.valueChanged.connect(self._changed)
                row_layout.addWidget(spin)
                spins.append(spin)
            self.ranges[prefix] = (enabled, *spins, row, scale, types)
            self.form.addRow(row)
            enabled.toggled.connect(self._changed)
        self.reset = QPushButton("Reset filters")
        self.reset.clicked.connect(self._reset)
        self.form.addRow(self.reset)
        self._update_label()

    def values(self):
        values = {}
        if self.quality.value():
            values["quality_gte"] = self.quality.value()
        for key, combo in self.choices.items():
            if combo.currentIndex() > 0:
                values[key] = combo.currentData()
        if self.animated.isChecked():
            values["animated"] = True
        if self.nodes.isChecked():
            values["modifiers"] = "nodes"
        for prefix, (enabled, low, high, _, scale, _) in self.ranges.items():
            if enabled.isChecked():
                values[prefix + "_gte"] = low.value() * scale
                values[prefix + "_lte"] = high.value() * scale
        return values

    def set_asset_type(self, asset_type):
        self.form.setRowVisible(self.choices["modelStyle"], asset_type != "scene")
        for widget in (self.choices["condition"], self.animated, self.nodes):
            self.form.setRowVisible(widget, asset_type == "model")
        for _, _, _, row, _, types in self.ranges.values():
            self.form.setRowVisible(row, asset_type in types)
        self._update_label()

    def _update_label(self):
        count = int(self.quality.value() > 0)
        count += sum(
            combo.currentIndex() > 0 and self.form.isRowVisible(combo)
            for combo in self.choices.values()
        )
        count += sum(
            checkbox.isChecked() and self.form.isRowVisible(checkbox)
            for checkbox in (self.animated, self.nodes)
        )
        count += sum(
            enabled.isChecked() and self.form.isRowVisible(row)
            for enabled, _, _, row, _, _ in self.ranges.values()
        )
        self.toggle.setText(f"Filters ({count} active)" if count else "Filters")

    def _changed(self):
        self._update_label()
        self.changed.emit()

    def _reset(self):
        self.blockSignals(True)
        self.quality.setValue(0)
        for combo in self.choices.values():
            combo.setCurrentIndex(0)
        self.animated.setChecked(False)
        self.nodes.setChecked(False)
        for enabled, *_ in self.ranges.values():
            enabled.setChecked(False)
        self.blockSignals(False)
        self._changed()


class Browser(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.prefs = settings.load()
        self.request_id = ""
        self.next_url = ""
        self.append = False
        self.loading = False
        self.auto_load = True
        self.items = {}
        self.client = client.bridge()
        self.client.results.connect(self._results)
        self.client.thumbnail.connect(self._thumbnail)
        self.client.error.connect(self._error)
        settings.events.changed.connect(self._settings_changed)

        layout = QVBoxLayout(self)
        search_row = QHBoxLayout()
        self.query = QLineEdit()
        self.query.setPlaceholderText("Search Blendkit")
        self.query.returnPressed.connect(self.search)
        search_row.addWidget(self.query, 1)
        self.asset_type = QComboBox()
        for label, value in (
            ("Models", "model"),
            ("Materials", "material"),
            ("Scenes", "scene"),
        ):
            self.asset_type.addItem(label, value)
        search_row.addWidget(self.asset_type)
        search_button = QPushButton("Search")
        search_button.clicked.connect(self.search)
        search_row.addWidget(search_button)
        settings_button = QPushButton("Settings")
        settings_button.clicked.connect(settings.open_settings)
        search_row.addWidget(settings_button)
        layout.addLayout(search_row)

        options_row = QHBoxLayout()
        options_row.addWidget(QLabel("Order"))
        self.order = QComboBox()
        for value, label in settings.SEARCH_ORDERS:
            self.order.addItem(label, value)
        self.order.setCurrentIndex(self.order.findData(self.prefs.search_order))
        self.order.setToolTip(
            "Default uses relevance for keywords and recent uploads otherwise."
        )
        options_row.addWidget(self.order, 1)
        self.free_first = QCheckBox("Free first")
        self.free_first.setToolTip(
            "Show free assets first, as in Blender; paid assets are not excluded."
        )
        self.free_first.setChecked(self.prefs.search_free_only)
        options_row.addWidget(self.free_first)
        layout.addLayout(options_row)
        self.filters = SearchFilters(self.prefs.search_filters)
        layout.addWidget(self.filters)
        self.filter_timer = QTimer(self)
        self.filter_timer.setSingleShot(True)
        self.filter_timer.setInterval(300)
        self.filter_timer.timeout.connect(self._apply_search_options)
        self.filters.changed.connect(self._search_options_changed)
        self.order.currentIndexChanged.connect(self._search_options_changed)
        self.free_first.toggled.connect(self._search_options_changed)
        self.asset_type.currentIndexChanged.connect(self._asset_type_changed)
        self.filters.set_asset_type(self.asset_type.currentData())

        self.grid = AssetGrid()
        self.grid.setViewMode(QListView.IconMode)
        self.grid.setResizeMode(QListView.Adjust)
        self.grid.setMovement(QListView.Static)
        self.grid.setWordWrap(True)
        self.grid.drag_requested.connect(self._drag_asset)
        self.grid.setContextMenuPolicy(Qt.CustomContextMenu)
        self.grid.customContextMenuRequested.connect(self._show_details)
        self.grid.itemDoubleClicked.connect(self._open_asset)
        self.load_timer = QTimer(self)
        self.load_timer.setSingleShot(True)
        self.load_timer.timeout.connect(self._check_scroll_threshold)
        scrollbar = self.grid.verticalScrollBar()
        scrollbar.valueChanged.connect(self._schedule_load_more)
        scrollbar.rangeChanged.connect(self._schedule_load_more)
        layout.addWidget(self.grid, 1)
        bottom = QHBoxLayout()
        self.status = QLabel(
            "Solaris / MaterialX is recommended. OBJ supports basic USD geometry and materials."
        )
        self.status.setWordWrap(True)
        self.status.setWordWrap(True)
        bottom.addWidget(self.status, 1)
        self.more = QPushButton("Load more")
        self.more.setEnabled(False)
        self.more.clicked.connect(self._load_more)
        bottom.addWidget(self.more)
        layout.addLayout(bottom)
        self._resize_grid()
        self.search()

    def _resize_grid(self):
        size = self.prefs.thumbnail_size
        self.grid.setIconSize(QSize(size, size))
        self.grid.setGridSize(QSize(size + 20, size + 48))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "load_timer"):
            self._schedule_load_more()

    def showEvent(self, event):
        super().showEvent(event)
        if hasattr(self, "load_timer"):
            self._schedule_load_more()

    def _schedule_load_more(self, *_args):
        self.load_timer.start(0)

    def _check_scroll_threshold(self):
        if (
            not self.isVisible()
            or self.loading
            or not self.auto_load
            or not self.next_url
        ):
            return
        self.grid.doItemsLayout()
        scrollbar = self.grid.verticalScrollBar()
        maximum = scrollbar.maximum()
        if maximum == 0 or scrollbar.value() >= maximum * 0.8:
            self._load_more()

    def _settings_changed(self):
        try:
            self.prefs = settings.load()
            self.free_first.blockSignals(True)
            self.free_first.setChecked(self.prefs.search_free_only)
            self.free_first.blockSignals(False)
            self._resize_grid()
            self.search()
        except (OSError, ValueError, TypeError) as exc:
            self.status.setText(f"Settings error: {exc}")

    def search(self):
        self.filter_timer.stop()
        self._request(False)

    def _asset_type_changed(self):
        self.filters.set_asset_type(self.asset_type.currentData())
        self.search()

    def _search_options_changed(self):
        self.load_timer.stop()
        self.auto_load = False
        self.next_url = ""
        self.request_id = ""
        self.loading = False
        self.more.setEnabled(False)
        self.filter_timer.start()

    def _apply_search_options(self):
        self._request(False)

    def _load_more(self):
        if self.next_url and not self.loading:
            self._request(True)

    def _request(self, append):
        options = {
            "free_first": self.free_first.isChecked(),
            "order": self.order.currentData(),
            "filters": self.filters.values(),
        }
        try:
            settings.validate_search_options(options["order"], options["filters"])
            if not append:
                prefs = settings.load()
                prefs.search_order = options["order"]
                prefs.search_filters = options["filters"]
                prefs.search_free_only = options["free_first"]
                settings.save(prefs)
                self.prefs = prefs
        except (OSError, ValueError, TypeError) as exc:
            self.auto_load = False
            self.more.setEnabled(False)
            self.status.setText(f"Search options error: {exc}")
            return
        self.request_id = str(uuid.uuid4())
        self.append = append
        self.loading = True
        self.auto_load = True
        self.status.setText("Searching Blendkit...")
        self.more.setEnabled(False)
        if not append:
            self.grid.clear()
            self.items.clear()
            self.next_url = ""
        self.client.search_requested.emit(
            self.request_id,
            self.query.text().strip(),
            self.asset_type.currentData(),
            options,
            self.prefs.cache_dir(),
            self.next_url if append else "",
        )

    def _results(self, request_id, result):
        if request_id != self.request_id:
            return
        if not isinstance(result, dict) or not isinstance(result.get("results"), list):
            self._error(request_id, "Invalid search response from Blendkit Client.")
            return
        next_url = result.get("next") or ""
        if self.append and (
            next_url == self.next_url or (next_url and not result["results"])
        ):
            self._error(request_id, "Blendkit returned an invalid next page.")
            return
        self.loading = False
        asset_type = self.asset_type.currentData()
        directory = Path(self.prefs.cache_dir()) / f"{asset_type}_search"
        for asset in result["results"]:
            if not isinstance(asset, dict):
                continue
            asset = {**asset, "assetType": asset.get("assetType") or asset_type}
            asset_id = asset.get("assetBaseId") or asset.get("id")
            name = asset.get("name") or asset.get("displayName") or "Unnamed"
            item = QListWidgetItem(name)
            item.setData(Qt.UserRole, asset)
            item.setToolTip(name)
            item.setIcon(
                thumbnail_icon(
                    asset,
                    cached_thumbnail(asset, directory) or "",
                    self.prefs.thumbnail_size,
                )
            )
            self.grid.addItem(item)
            if asset_id:
                self.items[str(asset_id)] = item
        self.next_url = next_url
        self.more.setEnabled(bool(self.next_url))
        self.status.setText(
            f"{result.get('count', self.grid.count())} results. Drag to place; right-click for details."
        )
        self._schedule_load_more()

    def _thumbnail(self, asset_id, path):
        item = self.items.get(str(asset_id))
        if item:
            item.setIcon(
                thumbnail_icon(item.data(Qt.UserRole), path, self.prefs.thumbnail_size)
            )

    def _error(self, request_id, message):
        if request_id == self.request_id:
            self.loading = False
            self.auto_load = False
            self.status.setText(f"Blendkit search failed: {message}")
            self.more.setEnabled(bool(self.next_url))

    def _open_asset(self, item):
        asset = item.data(Qt.UserRole)
        asset_id = asset.get("assetBaseId") or asset.get("id")
        if not asset_id:
            self.status.setText("No Blendkit asset page is available.")
            return
        api_url = urlsplit(asset.get("url") or "")
        server = (
            f"{api_url.scheme}://{api_url.netloc}"
            if api_url.scheme in {"http", "https"} and api_url.netloc
            else os.environ.get("BLENDKIT_SERVER", "https://www.blendkit.com").rstrip(
                "/"
            )
        )
        url = f"{server}/asset-gallery-detail/{quote(str(asset_id), safe='')}/"
        if not QDesktopServices.openUrl(QUrl(url)):
            self.status.setText("Could not open the Blendkit asset page.")

    def _place_asset(self, item, dragging=False, context="solaris"):
        from . import placement
        from .download import BlenderConfigurationError

        try:
            placement.start(
                item.data(Qt.UserRole),
                source=self.grid if dragging else None,
                item=item,
                context=context,
            )
        except BlenderConfigurationError as exc:
            self.status.setText("Configure Blender before placing assets.")
            choice = hou.ui.displayMessage(
                str(exc),
                buttons=("Open Settings", "Cancel"),
                default_choice=0,
                close_choice=1,
                severity=hou.severityType.Warning,
                title="Blendkit - Blender Required",
            )
            if choice == 0:
                settings.open_settings()
        except (OSError, ValueError, RuntimeError, hou.Error) as exc:
            self.status.setText(f"Blendkit placement failed: {exc}")
            hou.ui.displayMessage(str(exc), severity=hou.severityType.Error)

    def _drag_asset(self, item):
        self._place_asset(item, dragging=True, context=None)

    def _show_details(self, position):
        item = self.grid.itemAt(position)
        if item is None:
            return
        asset = item.data(Qt.UserRole)
        directory = (
            Path(self.prefs.cache_dir()) / f"{asset.get('assetType') or 'model'}_search"
        )
        dialog = AssetDetailDialog(
            asset, self, cached_thumbnail(asset, directory) or ""
        )
        # Keep dialog actions independent of tiles deleted by subsequent searches.
        dialog.item = QListWidgetItem()
        dialog.item.setData(Qt.UserRole, asset)
        dialog.view_requested.connect(lambda: self._open_asset(dialog.item))

        def search_author(author_id):
            self._search_author(author_id)
            dialog.close()

        dialog.author_requested.connect(search_author)
        dialog.actions_requested.connect(
            lambda global_position: self._context_menu(
                self.grid.viewport().mapFromGlobal(global_position), item=dialog.item
            )
        )
        self.client.thumbnail.connect(dialog._thumbnail)
        dialog.show_near(self.grid.viewport().mapToGlobal(position))

    def _context_menu(self, position, *, item=None):
        item = item if item is not None else self.grid.itemAt(position)
        if item is None:
            return
        asset = item.data(Qt.UserRole)
        menu = QMenu(self)
        place = menu.addAction(
            "Assign Material in Solaris (Recommended)"
            if asset["assetType"] == "material"
            else "Place in Solaris (Recommended)"
        )
        menu.setDefaultAction(place)
        place.setEnabled(asset.get("canDownload", True) != 0)
        place.triggered.connect(lambda: self._place_asset(item))
        obj_place = menu.addAction(
            "Assign Basic Material in OBJ"
            if asset["assetType"] == "material"
            else "Place in OBJ (Basic)"
        )
        obj_place.setEnabled(asset.get("canDownload", True) != 0)
        obj_place.triggered.connect(lambda: self._place_asset(item, context="obj"))
        menu.addSeparator()
        view = menu.addAction("View on Blendkit.com")
        view.triggered.connect(lambda: self._open_asset(item))
        author = asset.get("author") or {}
        if author.get("id"):
            more = menu.addAction("More by this author")
            more.triggered.connect(lambda: self._search_author(author["id"]))
        copy_id = menu.addAction("Copy Asset ID")
        copy_id.triggered.connect(
            lambda: QApplication.clipboard().setText(
                str(asset.get("assetBaseId") or asset.get("id") or "")
            )
        )
        from . import placement

        if placement._active:
            menu.addSeparator()
            cancel = menu.addAction("Cancel Current Placement / Download")
            cancel.triggered.connect(placement.cancel)
        menu.exec(self.grid.viewport().mapToGlobal(position))

    def _search_author(self, author_id):
        self.query.setText(f"author_id:{author_id}")
        self.search()


def open_browser():
    for pane in hou.ui.paneTabs():
        if pane.type() == hou.paneTabType.PythonPanel:
            interface = pane.activeInterface()
            if interface and interface.name() == "blendkit_browser":
                pane.setIsCurrentTab()
                return
    hou.ui.curDesktop().createFloatingPanel(
        hou.paneTabType.PythonPanel, python_panel_interface="blendkit_browser"
    )
