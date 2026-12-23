"""Blendkit assets already in the hip file: reuse, resolution changes, usage reports."""

import json
import logging
import time
import uuid
from pathlib import Path

import hou
from qtpy.QtCore import QObject

from . import settings
from .download import RESOLUTION_BY_PATH, RESOLUTIONS, AssetDownload

ROOTS = ("/stage", "/obj", "/mat")
SCENE_UUID_KEY = "blendkit.scene_uuid"
SAVE_REPORT_HEARTBEAT_SECONDS = 3600
LOG = logging.getLogger(__name__)
_last_reports = {}
_callback_registered = False
_jobs = set()


def blendkit_nodes():
    """Every node carrying Blendkit asset metadata in the usual networks."""
    for root_path in ROOTS:
        root = hou.node(root_path)
        if root is None:
            continue
        for node in root.allSubChildren(recurse_in_locked_nodes=False):
            if node.userData("blendkit.asset_base_id"):
                yield node


def asset_from_node(node):
    """The search result stored on an imported node (or one of its parents)."""
    while node is not None:
        data = node.userData("blendkit.asset_data")
        if data:
            try:
                asset = json.loads(data)
            except ValueError:
                return None
            return asset if isinstance(asset, dict) else None
        node = node.parent()
    return None


def existing_source(asset, resolution):
    """A file already imported for this asset version at this resolution, if any."""
    asset_id = str(asset.get("id") or "")
    if not asset_id:
        return None
    for node in blendkit_nodes():
        if (
            node.userData("blendkit.asset_id") == asset_id
            and node.userData("blendkit.resolution") == resolution
        ):
            path = Path(node.userData("blendkit.source_usd") or "")
            if path.is_file():
                RESOLUTION_BY_PATH[str(path.resolve())] = resolution
                return str(path)
    return None


def _is_instance(node):
    """Whether a labelled node is one use of the asset (not a helper node)."""
    kind = node.type().name().split("::")[0]
    category = node.type().category()
    if node.userData("blendkit.asset_type") == "material":
        if category == hou.lopNodeTypeCategory():
            return kind == "assignmaterial"
        return category == hou.sopNodeTypeCategory() and kind == "material"
    if category == hou.lopNodeTypeCategory():
        return kind in {"reference", "domelight"}
    if category == hou.objNodeTypeCategory():
        return kind in {"geo", "envlight"}
    return False


def _active(node):
    try:
        return not node.isBypassed()
    except AttributeError:
        return True


def collect_present_assets():
    counts = {}
    for node in blendkit_nodes():
        if _is_instance(node) and _active(node):
            asset_id = node.userData("blendkit.asset_base_id")
            counts[asset_id] = counts.get(asset_id, 0) + 1
    return counts


def scene_uuid(create=True):
    root = hou.node("/")
    value = root.userData(SCENE_UUID_KEY)
    if not value and create:
        value = str(uuid.uuid4())
        root.setUserData(SCENE_UUID_KEY, value)
    return value or ""


def build_report(event, counts, now=None):
    """Presence report in the Blender add-on's format, or None when not due."""
    now = time.monotonic() if now is None else now
    scene_id = scene_uuid(create=bool(counts))
    if not scene_id:
        return None
    last = _last_reports.get((event, scene_id))
    if (
        last is not None
        and last[1] == counts
        and now - last[0] < SAVE_REPORT_HEARTBEAT_SECONDS
    ):
        return None
    _last_reports[(event, scene_id)] = (now, dict(counts))
    return {
        "scene": scene_id,
        "event": event,
        "assetusageSet": [
            {"asset": asset_id, "usageCount": count, "proximitySet": []}
            for asset_id, count in sorted(counts.items())
        ],
    }


def report_usage(event="save"):
    from . import auth

    try:
        report = build_report(event, collect_present_assets())
        if report is not None:
            auth.account().report_usages(report)
    except hou.Error as exc:
        LOG.warning("Blendkit usage report failed: %s", exc)


def _hip_event(event_type):
    if event_type == hou.hipFileEventType.AfterSave:
        report_usage("save")


def register_callbacks():
    """Report the Blendkit assets present in the file on every save."""
    global _callback_registered
    if _callback_registered:
        return
    hou.hipFile.addEventCallback(_hip_event)
    _callback_registered = True


# File parameters that point at downloaded files, by node type.
FILE_PARMS = {
    "reference": ("filepath1",),
    "usdimport": ("filepath1",),
    "envlight": ("env_map",),
}


def file_parms(node):
    kind = node.type().name().split("::")[0]
    if kind == "domelight":
        from .hdri import dome_texture_parm

        parm = dome_texture_parm(node)
        return (parm.name(),) if parm is not None else ()
    return tuple(name for name in FILE_PARMS.get(kind, ()) if node.parm(name))


def replace_source(old_path, new_path, resolution):
    """Point every node that uses ``old_path`` at ``new_path``; returns their count."""
    from .hdri import viewport_image

    old = str(Path(old_path).resolve())
    new = str(Path(new_path).resolve())
    changed = 0
    with hou.undos.group("Change Blendkit asset resolution"):
        for node in list(blendkit_nodes()):
            if node.userData("blendkit.source_usd") != old:
                continue
            if (
                node.userData("blendkit.asset_type") == "material"
                and node.type().category() != hou.lopNodeTypeCategory()
            ):
                continue  # Basic OBJ materials are translated copies, not references.
            is_light = node.userData("blendkit.asset_type") == "hdr"
            for name in file_parms(node):
                node.parm(name).set(viewport_image(new) if is_light else new)
            node.setUserData("blendkit.source_usd", new)
            node.setUserData("blendkit.resolution", resolution)
            changed += 1
    return changed


def selected_asset_node():
    for node in hou.selectedNodes():
        current = node
        while current is not None:
            if current.userData("blendkit.asset_base_id") and current.userData(
                "blendkit.source_usd"
            ):
                return current
            current = current.parent()
    return None


class ResolutionChange(QObject):
    """Re-download an imported asset at another resolution and repoint its nodes."""

    def __init__(self, node, resolution):
        super().__init__(hou.qt.mainWindow())
        asset = asset_from_node(node)
        if not asset:
            raise ValueError(
                "This node was imported before Blendkit stored asset data; "
                "import the asset again to change its resolution."
            )
        if asset.get("assetType") == "material" and node.type().category() not in (
            hou.lopNodeTypeCategory(),
        ):
            raise ValueError(
                "Resolution changes for basic OBJ materials are not supported; "
                "assign the material again."
            )
        self.old_path = node.userData("blendkit.source_usd")
        self.resolution = resolution
        self.job = AssetDownload(asset, settings.load(), self, resolution=resolution)
        self.job.progress.connect(
            lambda text: hou.ui.setStatusMessage(f"Blendkit: {text}")
        )
        self.job.finished.connect(self._finished)
        self.job.failed.connect(self._failed)

    def start(self):
        _jobs.add(self)
        self.job.start()

    def _done(self):
        _jobs.discard(self)
        self.deleteLater()

    def _finished(self, path):
        try:
            count = replace_source(self.old_path, path, self.resolution)
            hou.ui.setStatusMessage(
                f"Blendkit: switched {count} node(s) to {self.resolution}."
            )
        except hou.Error as exc:
            self._failed(str(exc))
            return
        self._done()

    def _failed(self, message):
        hou.ui.displayMessage(
            f"Blendkit resolution change failed: {message}",
            severity=hou.severityType.Error,
        )
        self._done()


def change_selected_resolution():
    """Menu action: change the texture resolution of the selected Blendkit asset."""
    node = selected_asset_node()
    if node is None:
        hou.ui.displayMessage(
            "Select a node imported from Blendkit first.",
            severity=hou.severityType.Warning,
        )
        return
    choices = list(RESOLUTIONS)
    current = node.userData("blendkit.resolution") or ""
    picked = hou.ui.selectFromList(
        choices,
        default_choices=[choices.index(current)] if current in choices else [],
        exclusive=True,
        title="Blendkit - Change Resolution",
        message=f"Texture resolution for {node.userData('blendkit.asset_name')}"
        + (f" (current: {current})" if current else ""),
    )
    if not picked:
        return
    try:
        ResolutionChange(node, choices[picked[0]]).start()
    except (OSError, ValueError, RuntimeError, hou.Error) as exc:
        hou.ui.displayMessage(str(exc), severity=hou.severityType.Error)
