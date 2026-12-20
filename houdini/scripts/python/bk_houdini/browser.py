"""Dockable Blendkit asset browser."""

import logging
import math
import os
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote, urlsplit

import hou
from qtpy.QtCore import QObject, QPoint, QRect, QRectF, QSize, Qt, QTimer, QUrl, Signal
from qtpy.QtGui import QColor, QDesktopServices, QFont, QIcon, QPainter, QPixmap
from qtpy.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QFrame,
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
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from . import asset_collections, auth, client, settings
from .collections_popup import open_collections, preload

LOG = logging.getLogger(__name__)
ICONS = Path(__file__).parent / "data" / "icons"
VERIFY_ICONS = {
    "ready": "vs_ready.png",
    "on_hold": "vs_on_hold.png",
    "uploaded": "vs_uploaded.png",
    "uploading": "vs_uploading.png",
    "rejected": "vs_rejected.png",
    "deleted": "vs_deleted.png",
}
ASSET_TYPES = (
    ("Models", "model"),
    ("Materials", "material"),
    ("Scenes", "scene"),
    ("HDRIs", "hdr"),
    ("Collections", asset_collections.ASSET_TYPE),
)
PLACEABLE_TYPES = tuple(
    value for _, value in ASSET_TYPES if value != asset_collections.ASSET_TYPE
)
"""Asset types an open collection's assets are searched in."""
COLLECTION_ASSETS = ",".join(PLACEABLE_TYPES)
CLIPBOARD_TYPES = ("model", "material", "scene", "hdr")
WORK_HOURS = {
    "model": (0, 0.5, 1, 2, 3, 4, 5, 6, 8, 10, 15, 20, 30, 50, 100, 150, 200, 250),
    "scene": (0, 0.5, 1, 2, 3, 4, 5, 6, 8, 10, 15, 20, 30, 50, 100, 150, 200, 250),
    "hdr": (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10),
    "material": (0, 0.2, 0.5, 1, 2, 3, 4, 5),
}


def parse_clipboard(text):
    """(asset type, query) from the website's "asset_base_id:... asset_type:..." text."""
    text = str(text or "").strip()
    if not text.startswith("asset_base_id:"):
        return None
    index = text.find("asset_type:")
    if index == -1:
        return None
    words = text[index + len("asset_type:") :].split()
    kind = words[0].lower() if words else ""
    kind = "hdr" if kind.startswith("hdr") else kind
    if kind not in CLIPBOARD_TYPES:
        return None
    query = text[:index].strip()
    if not re.fullmatch(r"asset_base_id:[0-9A-Za-z-]+", query):
        return None
    return kind, query


def asset_categories(categories, asset_type):
    """(label, slug) pairs below the top category of ``asset_type``, two levels deep."""
    root = next(
        (
            category
            for category in categories or []
            if isinstance(category, dict) and category.get("slug") == asset_type
        ),
        None,
    )
    pairs = []
    for child in (root or {}).get("children") or []:
        if not isinstance(child, dict) or not child.get("slug"):
            continue
        pairs.append((str(child.get("name") or child["slug"]), child["slug"]))
        for grandchild in child.get("children") or []:
            if isinstance(grandchild, dict) and grandchild.get("slug"):
                name = str(grandchild.get("name") or grandchild["slug"])
                pairs.append(("    " + name, grandchild["slug"]))
    return pairs


BADGE_SIZE = 20
"""Size of the badges drawn on thumbnails (price, lock, verification, bookmark)."""


# Curled top-left page corner of collection tiles, as in the Blender add-on:
# share of the tile it covers, and where the item count sits on the flap
# (fractions of the corner image).
COLLECTION_CORNER_SIZE = 0.46
COLLECTION_CORNER_TEXT_CENTER = (0.2, 0.21)


def paint_collection_corner(painter, size, count):
    """Paint the curled corner with the collection's item count in the top left."""
    corner = QPixmap(str(ICONS / "collection_corner.png"))
    if corner.isNull():
        return
    side = int(size * COLLECTION_CORNER_SIZE)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setRenderHint(QPainter.SmoothPixmapTransform)
    painter.drawPixmap(0, 0, side, side, corner)
    font = QFont(painter.font())
    font.setBold(True)
    font.setPixelSize(max(9, int(side * 0.2)))
    painter.setFont(font)
    painter.setPen(Qt.white)
    box = side * 0.4
    center_x = side * COLLECTION_CORNER_TEXT_CENTER[0]
    center_y = side * COLLECTION_CORNER_TEXT_CENTER[1]
    painter.drawText(
        QRectF(center_x - box / 2, center_y - box / 2, box, box),
        Qt.AlignCenter,
        str(count),
    )


def collection_icon(collection, path, size):
    """A collection tile: its cover with the curled corner, and price at the bottom."""
    pixmap = QPixmap(str(path))
    loaded = not pixmap.isNull()
    if not loaded:
        pixmap = QPixmap(str(ICONS / "thumbnail_notready.jpg"))
    pixmap = pixmap.scaled(
        size, size, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation
    )
    pixmap = pixmap.copy(
        (pixmap.width() - size) // 2, (pixmap.height() - size) // 2, size, size
    )
    if not loaded:
        return QIcon(pixmap)  # as in Blender, the corner shows once the cover is in
    painter = QPainter(pixmap)
    paint_collection_corner(painter, size, int(collection.get("itemCount") or 0))
    price = asset_collections.price_label(collection)
    if price:
        font = QFont(painter.font())
        font.setPixelSize(12)
        painter.setFont(font)
        width = painter.fontMetrics().horizontalAdvance(price) + 12
        left = (size - width) // 2
        painter.fillRect(left, size - 24, width, 20, QColor("#9620d1"))
        painter.drawText(QRectF(left, size - 24, width, 20), Qt.AlignCenter, price)
    painter.end()
    return QIcon(pixmap)


def thumbnail_icon(asset, path, size):
    if asset.get("assetType") == asset_collections.ASSET_TYPE:
        return collection_icon(asset, path, size)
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


CARD_STYLE = """
QDialog, QScrollArea, QWidget#body { background: #1e1e1e; border: none; }
QLabel { color: #dedede; }
QLabel#title { font-size: 20px; font-weight: bold; }
QLabel#section { font-size: 14px; font-weight: bold; }
QLabel#muted { color: #9a9a9a; }
QLabel#rating { color: #f5c33b; }
QFrame#line { background: #383838; border: none; }
QLineEdit { background: #2a2a2a; color: #dedede; border: 1px solid #444;
            border-radius: 3px; padding: 6px 8px; }
QPushButton { background: #3a3a3a; color: #dedede; border: none;
              border-radius: 4px; padding: 7px 14px; }
QPushButton:hover { background: #4a4a4a; }
QPushButton#link { background: transparent; color: #5aa9e6; padding: 0;
                   text-align: left; }
QPushButton#link:hover { color: #8cc8f5; }
"""
CARD_WIDTH = 600
CARD_MARGIN = 18
LICENSES = {
    "royalty_free": "Royalty Free",
    "cc_zero": "CC0",
    "cc-zero": "CC0",
    "cc0": "CC0",
    "editorial": "Editorial",
    "commercial": "Commercial",
}


def card_button(text, name=""):
    """Button for the asset card; Enter in a text field never presses it."""
    button = QPushButton(text)
    button.setObjectName(name)
    button.setAutoDefault(False)
    button.setCursor(Qt.PointingHandCursor)
    return button


def card_label(text, name=""):
    label = QLabel(str(text))
    label.setObjectName(name)
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    label.setTextInteractionFlags(
        Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard
    )
    return label


def asset_facts(asset):
    """Type, price, license and downloads, leaving out what is not known."""
    license_name = str(asset.get("license") or "").lower()
    price = asset.get("priceExVatFormatted") or asset.get("price") or ""
    downloads = asset.get("downloadCount")
    facts = (
        str(asset.get("assetType") or "").capitalize(),
        "Free" if asset.get("isFree") else str(price),
        LICENSES.get(license_name, license_name.replace("_", " ").title()),
        f"{downloads} downloads" if downloads else "",
    )
    return "  \u00b7  ".join(fact for fact in facts if fact)


def rating_text(asset):
    average = asset.get("ratingsAverage")
    count = asset.get("ratingsCount")
    quality = average.get("quality") if isinstance(average, dict) else average
    count = (count.get("quality") if isinstance(count, dict) else count) or 0
    if not quality:
        return "Not rated yet"
    if (
        not isinstance(quality, (int, float))
        or not math.isfinite(quality)
        or not 0 <= quality <= 10
    ):
        return "Unavailable (invalid rating)"
    plural = "" if count == 1 else "s"
    return f"\u2605 {quality:.1f} / 10   ({count} rating{plural})"


class AssetDetailDialog(QDialog):
    """Non-modal asset card: what the asset is, actions, your rating, comments."""

    author_requested = Signal(object)
    view_requested = Signal()
    actions_requested = Signal(object)

    def __init__(self, asset, parent=None, thumb_path=""):
        super().__init__(parent)
        self.asset = asset
        self.account = auth.account()
        self.asset_id = str(asset.get("id") or "")
        self.base_id = str(asset.get("assetBaseId") or "")
        self.updating = False
        self.fields = {}
        self.setWindowTitle("Asset details")
        self.setWindowModality(Qt.NonModal)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setStyleSheet(CARD_STYLE)
        self.setMinimumWidth(CARD_WIDTH)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        body = QWidget()
        body.setObjectName("body")
        self.content = QVBoxLayout(body)
        self.content.setContentsMargins(
            CARD_MARGIN, CARD_MARGIN, CARD_MARGIN, CARD_MARGIN
        )
        self.content.setSpacing(12)
        self._add_header(thumb_path)
        self._add_actions()
        self._add_description()
        if self.account.logged_in:
            self._add_rating()
        self._add_comments()
        scroll.setWidget(body)
        root.addWidget(scroll)
        self._fit()
        self.account.comments_changed.connect(self._comments_changed)
        self.account.message.connect(self._account_message)
        self.account.request_comments(self.base_id)

    def _fit(self):
        """Make the window as tall as its content, within the screen."""
        width = max(self.width(), CARD_WIDTH) if self.isVisible() else CARD_WIDTH
        self.content.invalidate()
        height = self.content.totalHeightForWidth(width)
        screen = QApplication.screenAt(self.pos()) if self.isVisible() else None
        if screen:
            # 36 px for the title bar, which is not part of the window's size.
            available = screen.availableGeometry()
            height = min(height, available.height() - 36)
            top = min(self.y(), available.bottom() - height - 36)
            self.move(self.x(), max(available.top(), top))
        self.resize(width, height)

    def _add_header(self, thumb_path):
        """Thumbnail with the name, author and key facts beside it."""
        header = QHBoxLayout()
        header.setSpacing(16)
        self.thumbnail = QLabel()
        self.thumbnail.setFixedSize(150, 150)
        self.thumbnail.setAlignment(Qt.AlignCenter)
        self._set_thumbnail(thumb_path)
        header.addWidget(self.thumbnail, 0, Qt.AlignTop)
        info = QVBoxLayout()
        info.setSpacing(6)
        author = self.asset.get("author") or {}
        author_name = author.get("fullName") or self.asset.get("authorUsername")
        rating = rating_text(self.asset)
        self.fields = {
            "Name": card_label(self.asset.get("name") or "Unnamed asset", "title"),
            "Facts": card_label(asset_facts(self.asset)),
            "Rating": card_label(
                rating, "rating" if rating.startswith("\u2605") else "muted"
            ),
        }
        info.addWidget(self.fields["Name"])
        if author.get("id"):
            self.author = card_button(
                f"by {author_name or 'this author'}".replace("&", "&&"), "link"
            )
            self.author.setToolTip("Show more from this author")
            self.author.clicked.connect(
                lambda: self.author_requested.emit(author["id"])
            )
            info.addWidget(self.author, 0, Qt.AlignLeft)
        else:
            self.author = card_label(f"by {author_name or 'unknown author'}", "muted")
            info.addWidget(self.author)
        info.addSpacing(4)
        info.addWidget(self.fields["Facts"])
        info.addWidget(self.fields["Rating"])
        info.addStretch()
        header.addLayout(info, 1)
        self.content.addLayout(header)

    def _add_actions(self):
        """Bookmark, collections, the web page and placement, in one row."""
        row = QHBoxLayout()
        row.setSpacing(8)
        if self.account.logged_in:
            self.bookmark = card_button("Bookmark")
            self.bookmark.setCheckable(True)
            self.bookmark.toggled.connect(self._show_bookmark)
            self.bookmark.toggled.connect(self._send_bookmark)
            self._show_bookmark(False)
            row.addWidget(self.bookmark)
            self.collect = card_button("Add to collection  \u25be")
            self.collect.setToolTip(
                "Add this asset to your collections, or remove it from them"
            )
            self.collect.setEnabled(bool(self.base_id))
            self.collect.clicked.connect(self._open_collections)
            row.addWidget(self.collect)
            if self.base_id:
                self.preload = preload(self.asset, self._collections_loaded)
        row.addStretch()
        view = card_button("View on Blendkit.com")
        view.setEnabled(bool(self.base_id or self.asset_id))
        view.clicked.connect(self.view_requested)
        row.addWidget(view)
        actions = card_button("Actions  \u25be")
        actions.clicked.connect(
            lambda: self.actions_requested.emit(
                actions.mapToGlobal(actions.rect().bottomLeft())
            )
        )
        row.addWidget(actions)
        self.content.addLayout(row)

    def _show_bookmark(self, marked):
        name = "bookmark_full.png" if marked else "bookmark_empty.png"
        self.bookmark.setIcon(QIcon(str(ICONS / name)))
        self.bookmark.setText("Bookmarked" if marked else "Bookmark")

    def _open_collections(self):
        popup = open_collections(self.asset, self.collect)
        popup.counted.connect(self._show_collection_count)

    def _collections_loaded(self, entries, _message):
        self._show_collection_count(sum(entry["contains"] for entry in entries))

    def _show_collection_count(self, count):
        text = "Add to collection"
        if count:
            text = f"In {count} collection{'' if count == 1 else 's'}"
        self.collect.setText(f"{text}  \u25be")

    def _add_line(self):
        line = QFrame()
        line.setObjectName("line")
        line.setFixedHeight(1)
        self.content.addWidget(line)

    def _add_description(self):
        description = str(self.asset.get("description") or "")
        tags = ", ".join(str(tag) for tag in self.asset.get("tags") or [])
        if description or tags:
            self._add_line()
        if description.strip():
            self.fields["Description"] = card_label(description)
            self.content.addWidget(self.fields["Description"])
        if tags:
            self.fields["Tags"] = card_label(f"Tags: {tags}", "muted")
            self.content.addWidget(self.fields["Tags"])

    def _add_rating(self):
        self._add_line()
        title_row = QHBoxLayout()
        title_row.addWidget(card_label("Your rating", "section"), 1)
        self.didnt_use = card_button("I didn't use this...", "link")
        self.didnt_use.clicked.connect(self._didnt_use_menu)
        title_row.addWidget(self.didnt_use)
        self.content.addLayout(title_row)
        form = QFormLayout()
        form.setHorizontalSpacing(14)
        form.setFieldGrowthPolicy(QFormLayout.FieldsStayAtSizeHint)
        form.setVerticalSpacing(8)
        self.quality = QComboBox()
        self.quality.addItem("Not rated", 0)
        for stars in range(1, 11):
            self.quality.addItem("\u2605" * stars, stars)
        self.quality.currentIndexChanged.connect(self._send_quality)
        form.addRow("Quality", self.quality)
        self.work_hours = QComboBox()
        self.work_hours.addItem("Not rated", 0)
        hours_choices = WORK_HOURS.get(str(self.asset.get("assetType")), ())[1:]
        for hours in hours_choices:
            self.work_hours.addItem(f"{hours:g} h", hours)
        self.work_hours.currentIndexChanged.connect(self._send_work_hours)
        if hours_choices:
            form.addRow("Complexity", self.work_hours)
        self.content.addLayout(form)
        self.account.rating_changed.connect(self._rating_changed)
        self.account.request_rating(self.asset_id)
        self._rating_changed(self.asset_id)

    def _add_comments(self):
        self._add_line()
        self.comments_title = card_label("Comments", "section")
        self.content.addWidget(self.comments_title)
        self.comments = card_label("Loading comments...")
        self.comments.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self.content.addWidget(self.comments, 1)  # takes the spare height
        if self.account.logged_in:
            row = QHBoxLayout()
            self.comment_text = QLineEdit()
            self.comment_text.setPlaceholderText("Write a comment")
            post = card_button("Post")
            post.clicked.connect(self._post_comment)
            self.comment_text.returnPressed.connect(self._post_comment)
            row.addWidget(self.comment_text, 1)
            row.addWidget(post)
            self.content.addLayout(row)
        else:
            login = card_button("Log in to rate, bookmark and comment")
            login.clicked.connect(lambda: self.account.login())
            self.content.addWidget(login, 0, Qt.AlignLeft)

    def _account_message(self, text):
        self.setToolTip(text)

    def _rating_changed(self, asset_id):
        if asset_id != self.asset_id:
            return
        ratings = self.account.ratings.get(asset_id, {})
        self.updating = True
        try:
            quality = ratings.get("quality") or 0
            index = self.quality.findData(round(quality))
            self.quality.setCurrentIndex(max(index, 0))
            hours = ratings.get("working_hours") or 0
            index = min(
                range(self.work_hours.count()),
                key=lambda i: abs(float(self.work_hours.itemData(i)) - float(hours)),
            )
            self.work_hours.setCurrentIndex(index)
            self.bookmark.setChecked(self.account.is_bookmarked(asset_id))
        finally:
            self.updating = False

    def _send(self, rating_type, value):
        if self.updating:
            return
        try:
            self.account.send_rating(self.asset_id, rating_type, value)
        except (RuntimeError, ValueError) as exc:
            self.setToolTip(str(exc))

    def _send_quality(self):
        self._send("quality", self.quality.currentData())

    def _send_work_hours(self):
        self._send("working_hours", self.work_hours.currentData())

    def _send_bookmark(self, checked):
        self._send("bookmarks", 1 if checked else 0)

    def _didnt_use_menu(self):
        show_didnt_use_menu(
            self, self.asset_id, self.didnt_use.mapToGlobal(QPoint(0, 0))
        )

    def _comments_changed(self, asset_id):
        if asset_id != self.base_id:
            return
        lines = []
        for comment in self.account.comments.get(asset_id, []):
            if not isinstance(comment, dict) or comment.get("isRemoved"):
                continue
            indent = "    " * int(comment.get("level") or 0)
            when = str(comment.get("submitDate") or "")[:10]
            header = f"{comment.get('userName') or 'User'} - {when}"
            lines.append(f"{indent}{header}\n{indent}{comment.get('comment') or ''}")
        self.comments.setText("\n\n".join(lines) or "No comments yet.")
        self.comments_title.setText(f"Comments ({len(lines)})" if lines else "Comments")
        self._fit()

    def _post_comment(self):
        try:
            self.account.post_comment(self.base_id, self.comment_text.text())
        except (RuntimeError, ValueError) as exc:
            self.comments.setToolTip(str(exc))
            return
        self.comment_text.clear()

    def _set_thumbnail(self, path):
        pixmap = QPixmap(str(path or ""))
        if pixmap.isNull():
            pixmap = QPixmap(str(ICONS / "thumbnail_notready.jpg"))
        self.thumbnail.setPixmap(
            pixmap.scaled(
                150, 150, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation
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


def show_didnt_use_menu(parent, asset_id, position):
    """Ask why an asset was not used, with the server's shared reason list."""
    account = auth.account()
    menu = QMenu(parent)
    reasons = account.not_used_reasons
    if not reasons:
        account.request_not_used_reasons()
        loading = menu.addAction("Loading reasons... (try again)")
        loading.setEnabled(False)
    for reason in reasons:
        action = menu.addAction(str(reason.get("label") or reason["id"]))
        action.triggered.connect(
            lambda _=False, rid=reason["id"]: account.send_didnt_use(asset_id, rid)
        )
    menu.addSeparator()
    menu.addAction("No reason").triggered.connect(
        lambda: account.send_didnt_use(asset_id)
    )
    menu.exec(position)


def bookmark_badge_rect(decoration):
    """Bottom-left badge area of a thumbnail drawn in *decoration* (a QRect)."""
    return QRect(
        decoration.left() + 4,
        decoration.bottom() - BADGE_SIZE - 3,
        BADGE_SIZE,
        BADGE_SIZE,
    )


class BookmarkBadgeDelegate(QStyledItemDelegate):
    """Draws the bookmark badge over each thumbnail, as in the Maya and Unreal bars.

    A bookmarked asset shows a filled bookmark; hovering any asset shows the
    empty outline so it can be bookmarked with one click.
    """

    def __init__(self, is_bookmarked, can_bookmark, parent=None):
        super().__init__(parent)
        self.is_bookmarked = is_bookmarked
        self.can_bookmark = can_bookmark
        self.icons = {}
        for marked in (True, False):
            name = "bookmark_full.png" if marked else "bookmark_empty.png"
            self.icons[marked] = QPixmap(str(ICONS / name)).scaled(
                BADGE_SIZE, BADGE_SIZE, Qt.KeepAspectRatio, Qt.SmoothTransformation
            )

    def badge_rect(self, option, index):
        view = QStyleOptionViewItem(option)
        self.initStyleOption(view, index)
        widget = view.widget
        style = widget.style() if widget is not None else QApplication.style()
        decoration = style.subElementRect(
            QStyle.SE_ItemViewItemDecoration, view, widget
        )
        return bookmark_badge_rect(decoration)

    def paint(self, painter, option, index):
        super().paint(painter, option, index)
        asset = index.data(Qt.UserRole)
        if not isinstance(asset, dict) or not asset.get("id"):
            return
        if asset.get("assetType") == asset_collections.ASSET_TYPE:
            return
        if not self.can_bookmark():
            return
        marked = self.is_bookmarked(asset["id"])
        if marked or option.state & QStyle.State_MouseOver:
            painter.drawPixmap(self.badge_rect(option, index), self.icons[marked])


def is_collection(item):
    asset = item.data(Qt.UserRole) if item is not None else None
    return (
        isinstance(asset, dict)
        and asset.get("assetType") == asset_collections.ASSET_TYPE
    )


def thumbnail_dirs(cache_dir, asset):
    """Thumbnail caches an asset's thumbnail may be in: its type's, then collections'."""
    root = Path(cache_dir)
    return (
        root / f"{asset.get('assetType') or 'model'}_search",
        root / f"{client.search_cache_name(COLLECTION_ASSETS)}_search",
    )


def find_thumbnail(cache_dir, asset):
    for directory in thumbnail_dirs(cache_dir, asset):
        found = cached_thumbnail(asset, directory)
        if found:
            return found
    return None


class _CollectionSignals(QObject):
    """Delivers collection listings and covers from worker threads to the UI thread."""

    listed = Signal(
        str, object
    )  # (request id, (collections, count, next url) or error text)
    cover = Signal(str, str)  # (collection uuid, file path)


_collection_pool = ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="bk_collections"
)


class AssetGrid(QListWidget):
    drag_requested = Signal(object)
    bookmark_clicked = Signal(object)
    asset_clicked = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.press_position = None
        self.press_item = None
        self.setMouseTracking(True)

    def bookmark_badge_rect(self, item):
        """Where the bookmark badge of *item* is drawn, in viewport coordinates."""
        delegate = self.itemDelegate()
        if not isinstance(delegate, BookmarkBadgeDelegate):
            return QRect()
        option = QStyleOptionViewItem()
        # The view's own options carry its icon-mode layout (icon above text).
        if hasattr(self, "initViewItemOption"):
            self.initViewItemOption(option)
        else:
            option = self.viewOptions()
        option.rect = self.visualItemRect(item)
        return delegate.badge_rect(option, self.indexFromItem(item))

    def bookmark_badge_at(self, position):
        """The item whose bookmark badge is under *position*, or None."""
        item = self.itemAt(position)
        if item is not None and is_collection(item):
            return None
        if item is not None and self.bookmark_badge_rect(item).contains(position):
            return item
        return None

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            badge = self.bookmark_badge_at(event.pos())
            if badge is not None:
                # The badge is a button: no selection and no drag start.
                self.press_position = None
                self.press_item = None
                self.bookmark_clicked.emit(badge)
                event.accept()
                return
            self.press_position = event.pos()
            self.press_item = self.itemAt(event.pos())
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        # A quick second click on the badge toggles again, not "open asset".
        if event.button() == Qt.LeftButton:
            badge = self.bookmark_badge_at(event.pos())
            if badge is not None:
                self.bookmark_clicked.emit(badge)
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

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
        # press_item is cleared once a drag starts, so this is a plain click.
        clicked = (
            self.press_item
            if event.button() == Qt.LeftButton
            and self.press_item is not None
            and self.itemAt(event.pos()) is self.press_item
            else None
        )
        if clicked is not None and is_collection(clicked):
            clicked = None  # collections open through itemClicked
        self.press_position = None
        self.press_item = None
        super().mouseReleaseEvent(event)
        if clicked is not None:
            self.asset_clicked.emit(clicked)


# Same look as the Maya panel, so the DCC add-ons feel like one product.
BRAND_BLUE = "#2a6bd6"
STRIP_NAVY = "#334066"
HEADER_STYLE = (
    f"QWidget#BKBrandHeader {{ background-color: {BRAND_BLUE};"
    " border-bottom: 1px solid #1d4f9e; }"
    "QLabel#BKBrandText { color: white; font-size: 13px; font-weight: 600; }"
    "QToolButton#BKHeaderButton, QPushButton#BKHeaderButton { color: white;"
    " border: none; background: transparent; padding: 0 4px; }"
    "QToolButton#BKHeaderButton:hover, QPushButton#BKHeaderButton:hover"
    " { color: #d6e4ff; }"
    "QToolButton#BKHeaderButton::menu-indicator { image: none; }"
)
PILL_STYLE = (
    "QPushButton { border: 1px solid #555; border-radius: 11px; padding: 0 8px;"
    " color: #aaa; font-size: 11px; background: transparent; }"
    "QPushButton:checked { background: #0078d4; border-color: #0078d4;"
    " color: white; }"
)
FILTER_TOGGLE_STYLE = (
    "QPushButton { text-align: left; padding: 3px 8px; color: #c8d0e0;"
    f" font-size: 11px; border: none; background: {STRIP_NAVY}; }}"
    "QPushButton:hover { color: #ffffff; }"
)
GRID_STYLE = (
    "QListWidget { background: #1e1e1e; border: none; }"
    "QListWidget::item { background: #252525; border-radius: 4px;"
    " color: #dedede; }"
    "QListWidget::item:hover { background: #2f2f2f; }"
    "QListWidget::item:selected { background: #2f3d5c; color: white; }"
)


class BrandHeader(QWidget):
    """Blue title strip with the Blendkit logo, as at the top of the Maya panel."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("BKBrandHeader")
        self.setFixedHeight(36)
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setStyleSheet(HEADER_STYLE)
        row = QHBoxLayout(self)
        row.setContentsMargins(10, 4, 10, 4)
        row.setSpacing(8)
        logo = QLabel()
        pixmap = QPixmap(str(ICONS / "blendkit_logo.png"))
        if not pixmap.isNull():
            logo.setPixmap(
                pixmap.scaled(24, 24, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            )
        row.addWidget(logo)
        text = QLabel("Blendkit")
        text.setObjectName("BKBrandText")
        row.addWidget(text)
        row.addStretch()
        self.account_button = QToolButton()
        self.account_button.setObjectName("BKHeaderButton")
        self.account_button.setPopupMode(QToolButton.InstantPopup)
        self.account_button.setCursor(Qt.PointingHandCursor)
        row.addWidget(self.account_button)
        self.settings_button = QPushButton("\u2699")
        self.settings_button.setObjectName("BKHeaderButton")
        self.settings_button.setToolTip("Open Blendkit settings")
        self.settings_button.setCursor(Qt.PointingHandCursor)
        self.settings_button.setFixedSize(24, 24)
        self.settings_button.setStyleSheet("font-size: 16px;")
        row.addWidget(self.settings_button)


class TypePills(QWidget):
    """Asset-type pill buttons with the small QComboBox API the browser uses."""

    currentIndexChanged = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.row = QHBoxLayout(self)
        self.row.setContentsMargins(0, 0, 0, 0)
        self.row.setSpacing(4)
        self.row.addStretch()
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        self.group.idToggled.connect(self._toggled)
        self.values = []

    def addItem(self, label, value):
        pill = QPushButton(label)
        pill.setCheckable(True)
        pill.setFixedHeight(22)
        pill.setCursor(Qt.PointingHandCursor)
        pill.setStyleSheet(PILL_STYLE)
        index = len(self.values)
        self.values.append(value)
        self.group.addButton(pill, index)
        self.row.insertWidget(index, pill)
        if index == 0:
            pill.setChecked(True)

    def count(self):
        return len(self.values)

    def currentIndex(self):
        return self.group.checkedId()

    def currentData(self):
        index = self.currentIndex()
        return self.values[index] if 0 <= index < len(self.values) else None

    def itemData(self, index):
        return self.values[index]

    def findData(self, value):
        return self.values.index(value) if value in self.values else -1

    def setCurrentIndex(self, index):
        button = self.group.button(index)
        if button is not None and not button.isChecked():
            button.setChecked(True)

    def _toggled(self, index, checked):
        if checked and not self.signalsBlocked():
            self.currentIndexChanged.emit(index)


class SearchFilters(QWidget):
    changed = Signal()

    def __init__(self, values, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.toggle = QPushButton()
        self.toggle.setCheckable(True)
        self.toggle.setFlat(True)
        self.toggle.setStyleSheet(FILTER_TOGGLE_STYLE)
        layout.addWidget(self.toggle)
        self.body = QWidget()
        self.body.setObjectName("BKFiltersBody")
        self.body.setAttribute(Qt.WA_StyledBackground, True)
        self.body.setStyleSheet("QWidget#BKFiltersBody { background: #252525; }")
        self.form = QFormLayout(self.body)
        self.form.setContentsMargins(12, 6, 12, 8)
        layout.addWidget(self.body)
        self.body.hide()
        self.toggle.toggled.connect(self.body.setVisible)
        self.toggle.toggled.connect(self._update_label)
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
        self.true_hdr = QCheckBox("True HDR only")
        self.true_hdr.setToolTip("Only HDRIs with real high dynamic range data.")
        self.true_hdr.setChecked(values.get("trueHDR", False))
        self.bookmarked = QCheckBox("Bookmarked only")
        self.bookmarked.setChecked(values.get("bookmarks_rating") == 1)
        self.logged_in = False
        for checkbox in (self.animated, self.nodes, self.true_hdr, self.bookmarked):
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
        if self.true_hdr.isChecked():
            values["trueHDR"] = True
        if self.bookmarked.isChecked() and self.logged_in:
            values["bookmarks_rating"] = 1
        for prefix, (enabled, low, high, _, scale, _) in self.ranges.items():
            if enabled.isChecked():
                values[prefix + "_gte"] = low.value() * scale
                values[prefix + "_lte"] = high.value() * scale
        return values

    def set_logged_in(self, logged_in):
        self.logged_in = bool(logged_in)
        self.form.setRowVisible(self.bookmarked, self.logged_in)
        self._update_label()

    def set_asset_type(self, asset_type):
        self.form.setRowVisible(
            self.choices["modelStyle"], asset_type not in {"scene", "hdr"}
        )
        for widget in (self.choices["condition"], self.animated, self.nodes):
            self.form.setRowVisible(widget, asset_type == "model")
        self.form.setRowVisible(self.true_hdr, asset_type == "hdr")
        self.form.setRowVisible(self.bookmarked, self.logged_in)
        for _, _, _, row, _, types in self.ranges.values():
            self.form.setRowVisible(row, asset_type in types)
        self._update_label()

    def _update_label(self, *_args):
        count = int(self.quality.value() > 0)
        count += sum(
            combo.currentIndex() > 0 and self.form.isRowVisible(combo)
            for combo in self.choices.values()
        )
        count += sum(
            checkbox.isChecked() and self.form.isRowVisible(checkbox)
            for checkbox in (self.animated, self.nodes, self.true_hdr, self.bookmarked)
        )
        count += sum(
            enabled.isChecked() and self.form.isRowVisible(row)
            for enabled, _, _, row, _, _ in self.ranges.values()
        )
        arrow = "\u25bc" if self.toggle.isChecked() else "\u25b6"
        suffix = f"  ({count} active)" if count else ""
        self.toggle.setText(f"{arrow}  Filters{suffix}")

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
        self.true_hdr.setChecked(False)
        self.bookmarked.setChecked(False)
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
        self.account = auth.account()
        self.account.changed.connect(self._account_changed)
        self.account.message.connect(self._account_message)
        self.account.categories_changed.connect(self._update_categories)
        self.history = []
        self.history_index = -1
        self.navigating = False
        # Collections tab: the collection whose assets are shown (None lists them).
        self.open_collection = None
        self.search_asset_type = "model"
        self.collection_signals = _CollectionSignals(self)
        self.collection_signals.listed.connect(self._collections_listed)
        self.collection_signals.cover.connect(self._collection_cover)
        self.last_clipboard = ""
        self.hdri_jobs = []
        try:
            from . import scene_assets

            scene_assets.register_callbacks()
        except (ImportError, hou.Error) as exc:
            self.prefs_error = str(exc)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.header = BrandHeader()
        self.header.settings_button.clicked.connect(settings.open_settings)
        self.account_button = self.header.account_button
        layout.addWidget(self.header)

        # Plain panel background, as in Maya: only the Filters strip is navy.
        search_strip = QWidget()
        strip_layout = QVBoxLayout(search_strip)
        strip_layout.setContentsMargins(6, 6, 6, 4)
        strip_layout.setSpacing(4)
        search_row = QHBoxLayout()
        self.back = QPushButton("\u25c0")
        self.back.setToolTip("Previous search")
        self.back.clicked.connect(lambda: self._navigate(-1))
        self.forward = QPushButton("\u25b6")
        self.forward.setToolTip("Next search")
        self.forward.clicked.connect(lambda: self._navigate(1))
        for button in (self.back, self.forward):
            button.setFixedWidth(24)
            search_row.addWidget(button)
        self.query = QLineEdit()
        self.query.setPlaceholderText("Search Blendkit assets\u2026")
        self.query.returnPressed.connect(self.search)
        search_row.addWidget(self.query, 1)
        search_button = QPushButton("Search")
        search_button.setFixedWidth(62)
        search_button.clicked.connect(self.search)
        search_row.addWidget(search_button)
        strip_layout.addLayout(search_row)
        self.asset_type = TypePills()
        for label, value in ASSET_TYPES:
            self.asset_type.addItem(label, value)
        strip_layout.addWidget(self.asset_type)
        layout.addWidget(search_strip)

        self.filters = SearchFilters(self.prefs.search_filters)
        layout.addWidget(self.filters)

        options_row = QHBoxLayout()
        options_row.setContentsMargins(8, 4, 8, 4)
        order_label = QLabel("Order")
        options_row.addWidget(order_label)
        self.order = QComboBox()
        for value, label in settings.SEARCH_ORDERS:
            self.order.addItem(label, value)
        self.order.setCurrentIndex(self.order.findData(self.prefs.search_order))
        self.order.setToolTip(
            "Default uses relevance for keywords and recent uploads otherwise."
        )
        order_label.setBuddy(self.order)
        options_row.addWidget(self.order, 1)
        self.free_first = QCheckBox("Free first")
        self.free_first.setToolTip(
            "Show free assets first, as in Blender; paid assets are not excluded."
        )
        self.free_first.setChecked(self.prefs.search_free_only)
        options_row.addWidget(self.free_first)
        layout.addLayout(options_row)

        self.category_row = QWidget()
        category_layout = QHBoxLayout(self.category_row)
        category_layout.setContentsMargins(8, 0, 8, 4)
        category_label = QLabel("Category")
        category_layout.addWidget(category_label)
        self.category = QComboBox()
        self.category.setToolTip("Narrow results to a Blendkit category")
        category_label.setBuddy(self.category)
        category_layout.addWidget(self.category, 1)
        layout.addWidget(self.category_row)

        separator = QFrame()
        separator.setFrameShape(QFrame.HLine)
        separator.setStyleSheet("color: #333;")
        layout.addWidget(separator)
        self.filter_timer = QTimer(self)
        self.filter_timer.setSingleShot(True)
        self.filter_timer.setInterval(300)
        self.filter_timer.timeout.connect(self._apply_search_options)
        self.filters.changed.connect(self._search_options_changed)
        self.order.currentIndexChanged.connect(self._search_options_changed)
        self.free_first.toggled.connect(self._search_options_changed)
        self.asset_type.currentIndexChanged.connect(self._asset_type_changed)
        self.filters.set_asset_type(self.asset_type.currentData())
        self.filters.set_logged_in(self.account.logged_in)
        self._update_categories()
        self.category.currentIndexChanged.connect(self._category_changed)
        self._update_account()
        QApplication.clipboard().dataChanged.connect(self._check_clipboard)

        self.collection_header = QWidget()
        collection_row = QHBoxLayout(self.collection_header)
        collection_row.setContentsMargins(6, 4, 6, 4)
        self.collection_back = QPushButton("\u25c0 Collections")
        self.collection_back.setToolTip("Back to the list of collections")
        self.collection_back.clicked.connect(lambda: self._set_collection(None))
        collection_row.addWidget(self.collection_back)
        self.collection_title = QLabel()
        self.collection_title.setStyleSheet("color: #dedede; font-weight: bold;")
        collection_row.addWidget(self.collection_title, 1)
        self.collection_header.hide()
        layout.addWidget(self.collection_header)

        self.grid = AssetGrid()
        self.grid.setItemDelegate(
            BookmarkBadgeDelegate(
                self.account.is_bookmarked,
                lambda: self.account.logged_in,
                self.grid,
            )
        )
        self.grid.bookmark_clicked.connect(self._toggle_bookmark)
        self.grid.setViewMode(QListView.IconMode)
        self.grid.setResizeMode(QListView.Adjust)
        self.grid.setMovement(QListView.Static)
        self.grid.setWordWrap(True)
        self.grid.setSpacing(6)
        self.grid.setStyleSheet(GRID_STYLE)
        self.grid.drag_requested.connect(self._drag_asset)
        self.grid.setContextMenuPolicy(Qt.CustomContextMenu)
        self.grid.customContextMenuRequested.connect(self._show_details)
        self.grid.asset_clicked.connect(self._spawn_asset)
        self.grid.itemClicked.connect(self._item_clicked)
        self.load_timer = QTimer(self)
        self.load_timer.setSingleShot(True)
        self.load_timer.timeout.connect(self._check_scroll_threshold)
        scrollbar = self.grid.verticalScrollBar()
        scrollbar.valueChanged.connect(self._schedule_load_more)
        scrollbar.rangeChanged.connect(self._schedule_load_more)
        layout.addWidget(self.grid, 1)
        bottom = QHBoxLayout()
        bottom.setContentsMargins(8, 4, 8, 6)
        self.status = QLabel(
            "Solaris / MaterialX is recommended. OBJ supports basic USD geometry and materials."
        )
        self.status.setWordWrap(True)
        self.status.setStyleSheet("color: #888;")
        bottom.addWidget(self.status, 1)
        self.more = QPushButton("Load more")
        self.more.setEnabled(False)
        self.more.clicked.connect(self._load_more)
        bottom.addWidget(self.more)
        layout.addLayout(bottom)
        self._resize_grid()
        self.search()

    # Account, categories, history, clipboard -------------------------------

    def _update_account(self):
        menu = QMenu(self.account_button)
        if self.account.logged_in:
            self.account_button.setText(self.account.display_name())
            if self.account.user_id:
                menu.addAction("My assets").triggered.connect(self._my_assets)
            menu.addAction("Bookmarked assets").triggered.connect(self._bookmarks)
            menu.addSeparator()
            menu.addAction("Log out").triggered.connect(self.account.logout)
        else:
            self.account_button.setText("Log in")
            menu.addAction("Log in").triggered.connect(
                lambda: self.account.login(signup=False)
            )
            menu.addAction("Sign up").triggered.connect(
                lambda: self.account.login(signup=True)
            )
        self.account_button.setMenu(menu)

    def _account_changed(self):
        self._update_account()
        was = self.filters.logged_in
        self.filters.set_logged_in(self.account.logged_in)
        if was != self.account.logged_in:
            # Prices, locks and bookmarks depend on the account.
            self.search()
        else:
            self._refresh_icons()

    def _account_message(self, text):
        if text:
            self.status.setText(text)

    def _my_assets(self):
        if self.account.user_id:
            self._search_author(self.account.user_id)

    def _bookmarks(self):
        self.filters.bookmarked.setChecked(True)
        self.filters.toggle.setChecked(True)

    def _update_categories(self):
        current = self.category.currentData()
        self.category.blockSignals(True)
        self.category.clear()
        self.category.addItem("All categories", "")
        for label, slug in asset_categories(
            self.account.categories, self.asset_type.currentData()
        ):
            self.category.addItem(label, slug)
        index = self.category.findData(current)
        self.category.setCurrentIndex(max(index, 0))
        self.category_row.setVisible(self.category.count() > 1)
        self.category.blockSignals(False)

    def _category_changed(self):
        self.search()

    def _state(self):
        return (
            self.query.text().strip(),
            self.asset_type.currentData(),
            self.category.currentData() or "",
        )

    def _push_history(self):
        state = self._state()
        if self.navigating or (
            self.history_index >= 0 and self.history[self.history_index] == state
        ):
            return
        del self.history[self.history_index + 1 :]
        self.history.append(state)
        self.history = self.history[-50:]
        self.history_index = len(self.history) - 1
        self._update_history_buttons()

    def _update_history_buttons(self):
        self.back.setEnabled(self.history_index > 0)
        self.forward.setEnabled(self.history_index < len(self.history) - 1)

    def _navigate(self, step):
        index = self.history_index + step
        if not 0 <= index < len(self.history):
            return
        self.history_index = index
        query, asset_type, category = self.history[index]
        self.navigating = True
        try:
            for widget in (self.asset_type, self.category):
                widget.blockSignals(True)
            self.query.setText(query)
            self.asset_type.setCurrentIndex(self.asset_type.findData(asset_type))
            self.filters.set_asset_type(asset_type)
            self._update_categories()
            self.category.setCurrentIndex(max(self.category.findData(category), 0))
            for widget in (self.asset_type, self.category):
                widget.blockSignals(False)
            self.search()
        finally:
            self.navigating = False
        self._update_history_buttons()

    def _check_clipboard(self):
        if not self.prefs.clipboard_scan:
            return
        text = QApplication.clipboard().text()
        if text == self.last_clipboard:
            return
        self.last_clipboard = text
        parsed = parse_clipboard(text)
        if parsed is None:
            return
        asset_type, query = parsed
        self.asset_type.blockSignals(True)
        self.asset_type.setCurrentIndex(self.asset_type.findData(asset_type))
        self.asset_type.blockSignals(False)
        self.filters.set_asset_type(asset_type)
        self._update_categories()
        self.category.setCurrentIndex(0)
        self.query.setText(query)
        self.search()

    def _refresh_icons(self):
        for item in self.items.values():
            asset = item.data(Qt.UserRole)
            if is_collection(item):
                path = asset.get("cover") or ""
            else:
                path = find_thumbnail(self.prefs.cache_dir(), asset) or ""
            item.setIcon(thumbnail_icon(asset, path, self.prefs.thumbnail_size))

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
        self._close_collection()
        self.filters.set_asset_type(self.asset_type.currentData())
        self.category.blockSignals(True)
        self.category.setCurrentIndex(0)
        self.category.blockSignals(False)
        self._update_categories()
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
            "category": self.category.currentData() or "",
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
            self._push_history()
        asset_type = self.asset_type.currentData()
        if asset_type == asset_collections.ASSET_TYPE:
            if self.open_collection is None:
                self.search_asset_type = asset_type
                self._list_collections(append)
                return
            # An open collection: its assets of every type Houdini can place.
            asset_type = COLLECTION_ASSETS
            options["category"] = ""
            options["filters"] = {
                **options["filters"],
                **asset_collections.search_filters(self.open_collection["id"]),
            }
        self.search_asset_type = asset_type
        self.client.search_requested.emit(
            self.request_id,
            self.query.text().strip(),
            asset_type,
            options,
            self.prefs.cache_dir(),
            self.next_url if append else "",
        )

    # Collections -------------------------------------------------------------

    def _list_collections(self, append):
        """List collections on a worker thread: all of them, or the bookmarked ones."""
        bookmarked = self.filters.bookmarked.isChecked()
        if bookmarked and not self.account.logged_in:
            self.loading = False
            self.status.setText("Log in to see your bookmarked collections.")
            return
        if append:
            url = asset_collections.page_url(self.next_url)
        else:
            url = asset_collections.list_url(
                "bookmarked" if bookmarked else "all", self.query.text()
            )
        self.status.setText("Loading collections...")
        request_id = self.request_id
        api_key = client.api_key()
        signals = self.collection_signals

        def run():
            try:
                result = asset_collections.fetch_listing(url, api_key)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                result = str(exc)
            try:
                signals.listed.emit(request_id, result)
            except RuntimeError:
                pass  # the browser was closed meanwhile

        _collection_pool.submit(run)

    def _collections_listed(self, request_id, result):
        if request_id != self.request_id:
            return
        self.loading = False
        if isinstance(result, str):
            self.auto_load = False
            self.status.setText(f"Could not load collections: {result}")
            self.more.setEnabled(bool(self.next_url))
            return
        collections, count, next_url = result
        api_key = client.api_key()
        for collection in collections:
            name = collection["name"]
            item = QListWidgetItem(name)
            item.setData(Qt.UserRole, collection)
            item.setToolTip(
                asset_collections.tooltip(collection) + "\n\nClick to open."
            )
            item.setIcon(thumbnail_icon(collection, "", self.prefs.thumbnail_size))
            self.grid.addItem(item)
            self.items[collection["id"]] = item
            _collection_pool.submit(self._fetch_cover, collection["id"], api_key)
        self.next_url = next_url
        self.more.setEnabled(bool(next_url))
        self.status.setText(
            f"{count} collections. Click one to see its assets."
            if self.grid.count()
            else "No collections found."
        )
        self._schedule_load_more()

    def _fetch_cover(self, collection_id, api_key):
        """Worker thread: download a collection cover."""
        directory = Path(self.prefs.cache_dir()) / "collection_search"
        try:
            path = asset_collections.fetch_cover(
                collection_id, str(directory), PLACEABLE_TYPES, api_key
            )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            LOG.debug("Collection cover failed for %s: %s", collection_id, exc)
            return
        if path:
            try:
                self.collection_signals.cover.emit(collection_id, path)
            except RuntimeError:
                pass

    def _collection_cover(self, collection_id, path):
        item = self.items.get(collection_id)
        if item is not None and is_collection(item):
            collection = item.data(Qt.UserRole)
            item.setData(Qt.UserRole, {**collection, "cover": path})
            item.setIcon(thumbnail_icon(collection, path, self.prefs.thumbnail_size))

    def _item_clicked(self, item):
        if is_collection(item):
            self._set_collection(item.data(Qt.UserRole))

    def _close_collection(self):
        self.open_collection = None
        self.collection_header.hide()

    def _set_collection(self, collection):
        """Show a collection's assets, or with None the list of collections."""
        if collection is None:
            self._close_collection()
        else:
            self.open_collection = collection
            self.collection_title.setText(collection.get("name", ""))
            self.collection_header.show()
        self.query.clear()
        self.search()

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
        asset_type = self.search_asset_type
        directory = (
            Path(self.prefs.cache_dir())
            / f"{client.search_cache_name(asset_type)}_search"
        )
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
        if self.open_collection is not None and not self.grid.count():
            self.status.setText(
                "This collection has no assets that can be used in Houdini."
                if not self.query.text().strip()
                else "No results in this collection."
            )
        else:
            self.status.setText(
                f"{result.get('count', self.grid.count())} results. Click to add at the origin, drag to place; right-click for details."
            )
        self._schedule_load_more()

    def _thumbnail(self, asset_id, path):
        item = self.items.get(str(asset_id))
        if item:
            asset = item.data(Qt.UserRole)
            item.setIcon(
                thumbnail_icon(
                    asset,
                    path,
                    self.prefs.thumbnail_size,
                )
            )

    def _error(self, request_id, message):
        if request_id == self.request_id:
            self.loading = False
            self.auto_load = False
            self.status.setText(f"Blendkit search failed: {message}")
            self.more.setEnabled(bool(self.next_url))

    def _open_asset(self, item):
        if is_collection(item):
            return  # a single click already opened it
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

    def _import_hdri(self, item, context="solaris"):
        from . import hdri

        try:
            self.hdri_jobs.append(
                hdri.start(item.data(Qt.UserRole), context, self.status.setText)
            )
        except (OSError, ValueError, RuntimeError, hou.Error) as exc:
            self.status.setText(f"Blendkit HDRI import failed: {exc}")
            hou.ui.displayMessage(str(exc), severity=hou.severityType.Error)

    def _place_asset(self, item, dragging=False, context="solaris"):
        from . import placement
        from .download import BlenderConfigurationError

        if item.data(Qt.UserRole).get("assetType") == "hdr":
            if context is None:
                viewer = hou.ui.curDesktop().paneTabOfType(hou.paneTabType.SceneViewer)
                obj = viewer and viewer.pwd().childTypeCategory() == (
                    hou.objNodeTypeCategory()
                )
                context = "obj" if obj else "solaris"
            self._import_hdri(item, context)
            return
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

    def _spawn_asset(self, item):
        """A plain click places the asset at the world origin, as in Blender."""
        from . import placement
        from .download import BlenderConfigurationError

        asset = item.data(Qt.UserRole)
        if asset.get("assetType") == "hdr":
            self._place_asset(item, context=None)
            return
        if asset.get("assetType") == "material":
            self.status.setText("Drag the material onto a model to assign it.")
            return
        try:
            placement.place_at_origin(asset, status=self.status.setText)
        except BlenderConfigurationError:
            self._place_asset(item)  # shows the Blender setup prompt
        except (OSError, ValueError, RuntimeError, hou.Error) as exc:
            self.status.setText(f"Blendkit placement failed: {exc}")
            hou.ui.displayMessage(str(exc), severity=hou.severityType.Error)

    def _drag_asset(self, item):
        if is_collection(item):
            return  # collections are opened, not placed
        self._place_asset(item, dragging=True, context=None)

    def _collection_menu(self, item, position):
        collection = item.data(Qt.UserRole)
        menu = QMenu(self)
        open_action = menu.addAction("Open Collection")
        menu.setDefaultAction(open_action)
        open_action.triggered.connect(lambda: self._set_collection(collection))
        view = menu.addAction("View on Blendkit.com")
        view.triggered.connect(
            lambda: QDesktopServices.openUrl(
                QUrl(asset_collections.page_on_website(collection["id"]))
            )
        )
        menu.exec(self.grid.viewport().mapToGlobal(position))

    def _show_details(self, position):
        item = self.grid.itemAt(position)
        if item is None:
            return
        if is_collection(item):
            self._collection_menu(item, position)
            return
        asset = item.data(Qt.UserRole)
        dialog = AssetDetailDialog(
            asset, self, find_thumbnail(self.prefs.cache_dir(), asset) or ""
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
        labels = {
            "material": (
                "Assign Material in Solaris (Recommended)",
                "Assign Basic Material in OBJ",
            ),
            "hdr": (
                "Add as Dome Light in Solaris (Recommended)",
                "Add as Environment Light in OBJ",
            ),
        }.get(
            asset["assetType"],
            ("Place in Solaris (Recommended)", "Place in OBJ (Basic)"),
        )
        place = menu.addAction(labels[0])
        menu.setDefaultAction(place)
        place.setEnabled(asset.get("canDownload", True) != 0)
        place.triggered.connect(lambda: self._place_asset(item))
        obj_place = menu.addAction(labels[1])
        obj_place.setEnabled(asset.get("canDownload", True) != 0)
        obj_place.triggered.connect(lambda: self._place_asset(item, context="obj"))
        menu.addSeparator()
        view = menu.addAction("View on Blendkit.com")
        view.triggered.connect(lambda: self._open_asset(item))
        author = asset.get("author") or {}
        if author.get("id"):
            more = menu.addAction("More by this author")
            more.triggered.connect(lambda: self._search_author(author["id"]))
        account = auth.account()
        if account.logged_in and asset.get("id"):
            bookmarked = account.is_bookmarked(asset["id"])
            bookmark = menu.addAction("Remove Bookmark" if bookmarked else "Bookmark")
            bookmark.triggered.connect(
                lambda: self._set_bookmark(asset["id"], not bookmarked)
            )
            if asset.get("assetBaseId"):
                collect = menu.addAction("Add to Collection...")
                spot = QRect(self.grid.viewport().mapToGlobal(position), QSize(1, 1))
                collect.triggered.connect(lambda: open_collections(asset, self, spot))
            didnt_use = menu.addAction("I didn't use this...")
            didnt_use.triggered.connect(
                lambda: show_didnt_use_menu(
                    self, asset["id"], self.grid.viewport().mapToGlobal(position)
                )
            )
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

    def _set_bookmark(self, asset_id, bookmarked):
        try:
            self.account.set_bookmark(asset_id, bookmarked)
        except (RuntimeError, ValueError) as exc:
            self.status.setText(str(exc))
            return
        self.grid.viewport().update()

    def _toggle_bookmark(self, item):
        asset = item.data(Qt.UserRole)
        if isinstance(asset, dict) and asset.get("id"):
            marked = self.account.is_bookmarked(asset["id"])
            self._set_bookmark(asset["id"], not marked)

    def _search_author(self, author_id):
        if self.asset_type.currentData() == asset_collections.ASSET_TYPE:
            # Author searches list assets, not collections.
            self._close_collection()
            self.asset_type.blockSignals(True)
            self.asset_type.setCurrentIndex(self.asset_type.findData("model"))
            self.asset_type.blockSignals(False)
            self.filters.set_asset_type("model")
            self._update_categories()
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
