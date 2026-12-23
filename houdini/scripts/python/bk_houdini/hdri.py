"""Blendkit HDRIs as a Solaris Dome Light or an OBJ Environment Light.

HDRIs are plain images, so they need no Blender conversion. As in Blender,
where a new HDRI replaces the world texture, a new HDRI replaces the image of
the Blendkit light already in the network instead of adding a second one.
"""

import logging
from pathlib import Path

import hou
from pxr import Tf
from qtpy.QtCore import QObject

from . import settings
from .download import AssetDownload
from .import_usd import _asset_metadata, _label_asset_node, _merge_asset_branch

DOME_TEXTURE_PARM = "xn__inputstexturefile_r3ah"
DOME_TEXTURE_CONTROL = "xn__inputstexturefile_control_shbh"
# Half-float images top out at 65,504. The viewport overflows near that and lights
# the scene green and black, so brighter pixels (often infinite) are lowered.
MAX_RADIANCE = 60_000.0
VIEWPORT_SUFFIX = ".viewport.exr"
LOG = logging.getLogger(__name__)
_jobs = set()


def viewport_image(path):
    """Path of an image the viewport can light with: *path*, or a lowered copy of it.

    Only images with pixels above ``MAX_RADIANCE`` get a copy, saved next to them.
    """
    source = Path(path)
    if source.suffix.lower() not in {".exr", ".hdr", ".hdri"}:
        return str(path)
    copy = source.with_name(source.stem + VIEWPORT_SUFFIX)
    try:
        if copy.is_file() and copy.stat().st_mtime >= source.stat().st_mtime:
            return str(copy)
        import numpy as np
        import OpenImageIO as oiio

        image = oiio.ImageBuf(str(source))
        pixels = image.get_pixels(oiio.FLOAT)
        if image.has_error or pixels is None:
            raise RuntimeError(image.geterror())
        if not (pixels > MAX_RADIANCE).any() and np.isfinite(pixels).all():
            return str(path)
        pixels = np.nan_to_num(pixels, nan=0.0, posinf=MAX_RADIANCE, neginf=0.0)
        spec = oiio.ImageSpec(image.spec())
        # The lossy compressions can round the brightest pixels up again.
        spec.attribute("compression", "zip")
        lowered = oiio.ImageBuf(spec)
        lowered.set_pixels(spec.roi, np.minimum(pixels, MAX_RADIANCE))
        if not lowered.write(str(copy)):
            raise RuntimeError(lowered.geterror())
    except (ImportError, OSError, RuntimeError) as exc:
        LOG.warning("Could not check the brightness of %s: %s", path, exc)
        return str(path)
    return str(copy)


def dome_texture_parm(node):
    parm = node.parm(DOME_TEXTURE_PARM)
    if parm is not None:
        return parm
    return next(
        (
            parm
            for parm in node.parms()
            if "texturefile" in parm.name() and "_control" not in parm.name()
        ),
        None,
    )


def _existing_light(parent, kind):
    for node in parent.children():
        if (
            node.type().name().split("::")[0] == kind
            and node.userData("blendkit.asset_type") == "hdr"
        ):
            return node
    return None


def _set_dome_texture(node, path):
    control = node.parm(DOME_TEXTURE_CONTROL)
    if control is not None:
        control.set("set")
    parm = dome_texture_parm(node)
    if parm is None:
        raise RuntimeError("This Dome Light has no texture file parameter.")
    parm.set(path)


def import_solaris(path, parent=None, *, asset=None):
    parent = parent if parent is not None else hou.node("/stage")
    if parent is None or parent.childTypeCategory() != hou.lopNodeTypeCategory():
        raise ValueError("Dome Light import requires a Solaris (LOP) network.")
    metadata = _asset_metadata(path, asset)
    existing = _existing_light(parent, "domelight")
    if existing is not None:
        _set_dome_texture(existing, viewport_image(metadata["blendkit.source_usd"]))
        _label_asset_node(existing, metadata)
        existing.setCurrent(True, clear_all_selected=True)
        return existing
    previous = parent.displayNode()
    name = Tf.MakeValidIdentifier("blendkit_" + metadata["blendkit.asset_name"])
    node = parent.createNode("domelight", name)
    try:
        node.parm("primpath").set(f"/lights/{node.name()}")
        _set_dome_texture(node, viewport_image(metadata["blendkit.source_usd"]))
        _label_asset_node(node, metadata)
        node.stage()
        if node.errors():
            raise RuntimeError("\n".join(node.errors()))
        _merge_asset_branch(parent, previous, node)
        return node
    except Exception:
        node.destroy()
        if previous is not None:
            previous.setDisplayFlag(True)
        raise


def import_obj(path, parent=None, *, asset=None):
    parent = parent if parent is not None else hou.node("/obj")
    if parent is None or parent.childTypeCategory() != hou.objNodeTypeCategory():
        raise ValueError("Environment Light import requires an Objects network.")
    metadata = _asset_metadata(path, asset)
    node = _existing_light(parent, "envlight")
    created = node is None
    if created:
        name = Tf.MakeValidIdentifier("blendkit_" + metadata["blendkit.asset_name"])
        node = parent.createNode("envlight", name)
    try:
        node.parm("env_map").set(viewport_image(metadata["blendkit.source_usd"]))
        _label_asset_node(node, metadata)
        if created:
            node.moveToGoodPosition()
        node.setCurrent(True, clear_all_selected=True)
        return node
    except Exception:
        if created:
            node.destroy()
        raise


def _target_network(context):
    category = (
        hou.lopNodeTypeCategory() if context == "solaris" else hou.objNodeTypeCategory()
    )
    viewer = hou.ui.curDesktop().paneTabOfType(hou.paneTabType.SceneViewer)
    parent = viewer.pwd() if viewer else None
    if parent is None or parent.childTypeCategory() != category:
        parent = hou.node("/stage" if context == "solaris" else "/obj")
    return parent


class HdriImport(QObject):
    """Download an HDRI and light the scene with it."""

    def __init__(self, asset, context="solaris", status=None):
        super().__init__(hou.qt.mainWindow())
        if context not in {"solaris", "obj"}:
            raise ValueError("HDRI context must be 'solaris' or 'obj'.")
        self.asset = asset
        self.context = context
        self.status = status or (lambda text: hou.ui.setStatusMessage(text))
        self.job = AssetDownload(asset, settings.load(), self)
        self.job.progress.connect(lambda text: self.status(f"Blendkit: {text}"))
        self.job.finished.connect(self._finished)
        self.job.failed.connect(self._failed)

    def start(self):
        _jobs.add(self)
        self.job.start()

    def cancel(self):
        self.job.cancel()
        self._done()

    def _done(self):
        _jobs.discard(self)
        self.deleteLater()

    def _finished(self, path):
        try:
            with hou.undos.group("Import Blendkit HDRI"):
                parent = _target_network(self.context)
                if self.context == "solaris":
                    import_solaris(path, parent, asset=self.asset)
                else:
                    import_obj(path, parent, asset=self.asset)
            self.status(f"Blendkit: {self.asset.get('name', 'HDRI')} imported.")
        except (OSError, ValueError, RuntimeError, hou.Error) as exc:
            self._failed(str(exc))
            return
        self._done()

    def _failed(self, message):
        self.status(f"Blendkit HDRI import failed: {message}")
        hou.ui.displayMessage(
            f"Blendkit HDRI import failed: {message}", severity=hou.severityType.Error
        )
        self._done()


def start(asset, context="solaris", status=None):
    from .placement import locked_message

    if asset.get("canDownload", True) == 0:
        raise ValueError(locked_message())
    job = HdriImport(asset, context, status)
    job.start()
    return job
