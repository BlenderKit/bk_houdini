"""Objects/Solaris placement with GPU guides and viewport surface picking."""

import itertools
import logging
import math
import struct
import sys
import uuid
from pathlib import Path

import hou
from pxr import Usd, UsdGeom
from qtpy.QtCore import QEvent, QObject, Qt, QTimer
from qtpy.QtGui import QCursor
from qtpy.QtWidgets import QApplication

from . import client, obj_material, settings
from .bk_proxor import prx_format
from .bk_proxor._maya.draw import (
    prx_to_arrow_segments,
    prx_to_line_segments,
    prx_to_mesh_triangles,
)
from .download import AssetDownload, resolve_blender_executable
from .import_usd import (
    obj_meters_per_unit,
    place_obj_usd,
    place_usd,
    placement_transform,
)

LOG = logging.getLogger(__name__)
STATE_NAME = "blendkit_placement"
OBJ_STATE_NAME = "blendkit_placement_obj"
_registered = False
_active = None
# Override cursors this module pushed. Qt keeps a stack, so a missed pop would
# leave the dragged thumbnail as the mouse cursor for the rest of the session.
_cursor_depth = 0


def push_drag_cursor(pixmap):
    """Show *pixmap* as the mouse cursor while an asset is dragged."""
    global _cursor_depth
    QApplication.setOverrideCursor(QCursor(pixmap, 16, 16))
    _cursor_depth += 1


def restore_drag_cursor(minimum=0):
    """Pop every drag cursor pushed here (at least *minimum*), returning the default cursor."""
    global _cursor_depth
    for _ in range(max(_cursor_depth, minimum)):
        try:
            QApplication.restoreOverrideCursor()
        except RuntimeError:
            LOG.debug("Could not restore the override cursor.", exc_info=True)
            break
    _cursor_depth = 0


def _end_drag_input(session):
    """Detach drag input and return the default cursor; safe to call repeatedly."""
    session.timer.stop()
    if session.dragging:
        session.dragging = False
        try:
            QApplication.instance().removeEventFilter(session)
        except RuntimeError:
            LOG.debug("Could not remove the drag event filter.", exc_info=True)
    if session.cursor_set:
        session.cursor_set = False
        restore_drag_cursor(minimum=1)


BLENDKIT_GREEN = (0.0, 1.0, 0.0)
PROXOR_WIRE = (1.0, 0.92, 0.42)


def cursor_position():
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        point = wintypes.POINT()
        if not ctypes.windll.user32.GetCursorPos(ctypes.byref(point)):
            raise OSError("Could not read the Windows cursor position.")
        # Houdini's pane geometry is in device pixels, unlike Qt's logical cursor.
        return point.x, point.y
    point = QCursor.pos()
    return point.x(), point.y()


def _geometry(vertices, stride, closed):
    geometry = hou.Geometry()
    vertices = [tuple(position) for position in vertices]
    if not vertices:
        return geometry
    if not all(map(math.isfinite, itertools.chain.from_iterable(vertices))):
        raise ValueError("Preview contains non-finite coordinates.")
    # Bulk creation: per-point Python calls stall the viewport on large previews.
    geometry.createPoints(vertices)
    faces = []
    for offset in range(0, len(vertices) - stride + 1, stride):
        face = range(offset, offset + stride)
        # Houdini polygon winding is opposite to Blender/USD's right-handed winding.
        faces.append(tuple(reversed(face)) if closed else tuple(face))
    if faces:
        geometry.createPolygons(faces, closed)
    return geometry


def bbox_geometry(asset, meters_per_unit=1.0):
    params = asset.get("dictParameters") or {}
    try:
        lower = asset.get("bbox_min")
        upper = asset.get("bbox_max")
        if lower is None or upper is None:
            lower = [float(params[f"boundBoxMin{axis}"]) for axis in "XYZ"]
            upper = [float(params[f"boundBoxMax{axis}"]) for axis in "XYZ"]
        # API bounds are Blender Z-up metres; Solaris is Y-up.
        lower, upper = (
            (float(lower[0]), float(lower[2]), -float(upper[1])),
            (float(upper[0]), float(upper[2]), -float(lower[1])),
        )
        if any(
            not math.isfinite(low) or not math.isfinite(high) or low > high
            for low, high in zip(lower, upper)
        ):
            raise ValueError("Invalid asset bounds.")
    except (KeyError, TypeError, ValueError, IndexError):
        # Not an error: a warning reaches stderr and pops Houdini's console mid-drag.
        LOG.info(
            "Asset %s has no usable bounds; using a 1m preview box.", asset.get("name")
        )
        lower, upper = (-0.5, 0, -0.5), (0.5, 1, 0.5)
    corners = [
        tuple((upper[i] if bit[i] else lower[i]) / meters_per_unit for i in range(3))
        for bit in itertools.product((0, 1), repeat=3)
    ]
    vertices = []
    for a, b in itertools.combinations(range(8), 2):
        if (a ^ b) in {1, 2, 4}:
            vertices.extend((corners[a], corners[b]))
    return _geometry(vertices, 2, False)


def bbox_arrow_geometry(bounds):
    lower, upper = bounds.minvec(), bounds.maxvec()
    width = upper[0] - lower[0]
    tip = ((lower[0] + upper[0]) / 2, lower[1], upper[2] + width / 2)
    return _geometry(
        [(lower[0], lower[1], upper[2]), tip, (upper[0], lower[1], upper[2]), tip],
        2,
        False,
    )


def _colored_geometry(source, color, alpha=1.0):
    geometry = hou.Geometry()
    geometry.merge(source)
    geometry.addAttrib(hou.attribType.Point, "Cd", color)
    geometry.addAttrib(hou.attribType.Point, "Alpha", alpha)
    count = int(geometry.intrinsicValue("pointcount"))
    geometry.setPointFloatAttribValues("Cd", color * count)
    geometry.setPointFloatAttribValues("Alpha", (alpha,) * count)
    return geometry


def bbox_progress_geometry(bounds, progress):
    lower, upper = bounds.minvec(), bounds.maxvec()
    top = lower[1] + (upper[1] - lower[1]) * progress
    corners = [
        (lower[0], lower[2]),
        (upper[0], lower[2]),
        (upper[0], upper[2]),
        (lower[0], upper[2]),
    ]
    vertices = []
    for (x1, z1), (x2, z2) in zip(corners, corners[1:] + corners[:1]):
        vertices.extend(
            ((x1, lower[1], z1), (x2, lower[1], z2), (x2, top, z2), (x1, top, z1))
        )
    return _colored_geometry(_geometry(vertices, 4, True), BLENDKIT_GREEN, 0.2)


def _clip_below(geometry, height, keep_below=True):
    result = hou.Geometry()
    verb = hou.sopNodeTypeCategory().nodeVerb("clip")
    verb.setParms({"dir": (0, 1, 0), "dist": height, "clipop": 1 if keep_below else 0})
    verb.execute(result, [geometry])
    return result


def proxor_progress_geometry(lines, mesh, progress=None):
    """Blender's green hologram gradient/reveal, in Solaris' Y-up frame."""
    shaded = _colored_geometry(mesh, BLENDKIT_GREEN)
    if mesh.points():
        bounds = mesh.boundingBox()
        bottom, top = bounds.minvec()[1], bounds.maxvec()[1]
    else:
        bounds = lines.boundingBox()
        bottom, top = bounds.minvec()[1], bounds.maxvec()[1]
    height = top - bottom
    if height < 1e-8:
        return _colored_geometry(
            lines, PROXOR_WIRE if progress is None else BLENDKIT_GREEN
        ), shaded
    amount = 1.0 if progress is None else progress
    band_low = -0.10 + amount * 1.10
    band_high = amount * 1.10
    if progress is not None and progress < 1:
        # Retain transparent faces so the native outline keeps the full silhouette.
        unrevealed = _clip_below(shaded, bottom + band_high * height, False)
        shaded = _clip_below(shaded, bottom + band_high * height)
        band = _clip_below(shaded, bottom + max(0, band_low) * height, False)
        shaded = _clip_below(shaded, bottom + max(0, band_low) * height)
        shaded.merge(band)
        shaded.merge(unrevealed)
    colors, alphas = [], []
    for y in shaded.pointFloatAttribValues("P")[1::3]:
        t = min(1.0, max(0.0, (y - bottom) / height))
        brightness = 0.35 + 0.65 * t
        s = min(1.0, max(0.0, (t - band_low) / 0.10))
        alphas.append((1.0 - 0.55 * t) * (1.0 - s * s * (3.0 - 2.0 * s)))
        colors.extend((0.0, brightness, 0.0))
    shaded.setPointFloatAttribValues("Cd", colors)
    shaded.setPointFloatAttribValues("Alpha", alphas)
    if progress is None:
        return _colored_geometry(lines, PROXOR_WIRE), shaded
    colored_lines = _clip_below(
        _colored_geometry(lines, BLENDKIT_GREEN), bottom + progress * height
    )
    above = _clip_below(
        _colored_geometry(lines, (0.55, 0.55, 0.55), 0.55),
        bottom + progress * height,
        keep_below=False,
    )
    colored_lines.merge(above)
    return colored_lines, shaded


def proxor_geometry(path, meters_per_unit=1.0):
    payload = prx_format.read_prx(str(path))
    if not isinstance(payload, dict):
        raise TypeError("Proxor file contains invalid preview data.")
    data = payload.get("data", payload)
    if not isinstance(data, dict) or any(
        data.get(section) is not None and not isinstance(data[section], dict)
        for section in ("line", "mesh")
    ):
        raise ValueError("Proxor file contains invalid geometry sections.")
    # The shared Maya helpers are pure data: PRX is Y-up centimetres;
    # axis_swap_yz=False gives the same handedness as a Z-up USD rotated to Y-up.
    lines = prx_to_line_segments(
        payload, world_scale=1 / meters_per_unit, axis_swap_yz=False
    )
    mesh = prx_to_mesh_triangles(
        payload, world_scale=1 / meters_per_unit, axis_swap_yz=False
    )
    if not lines and not mesh:
        raise ValueError("Proxor file contains no usable preview geometry.")
    line_geometry = _geometry([point for pair in lines for point in pair], 2, False)
    mesh_geometry = _geometry(mesh, 3, True)
    arrow = prx_to_arrow_segments(
        payload, world_scale=1 / meters_per_unit, axis_swap_yz=False
    )
    return (
        line_geometry,
        mesh_geometry,
        _geometry([point for pair in arrow for point in pair], 2, False),
    )


def usd_collision_geometry(prim, time):
    if prim.IsA(UsdGeom.Mesh):
        mesh = UsdGeom.Mesh(prim)
        positions = mesh.GetPointsAttr().Get(time)
        counts = mesh.GetFaceVertexCountsAttr().Get(time)
        indices = mesh.GetFaceVertexIndicesAttr().Get(time)
        if positions is None or counts is None or indices is None:
            raise ValueError(f"USD mesh has no topology: {prim.GetPath()}")
        counts, indices = list(counts), list(indices)
        if (
            (counts and min(counts) < 3)
            or sum(counts) != len(indices)
            or (indices and (min(indices) < 0 or max(indices) >= len(positions)))
        ):
            raise ValueError(f"USD mesh has invalid topology: {prim.GetPath()}")
        geometry = hou.Geometry()
        # numpy (bundled with Houdini) converts Vt arrays ~70x faster than per-point tuples.
        import numpy

        geometry.createPoints(numpy.asarray(positions, dtype=float).tolist())
        holes = set(mesh.GetHoleIndicesAttr().Get(time) or [])
        left_handed = mesh.GetOrientationAttr().Get(time) == "leftHanded"
        faces = []
        offset = 0
        for face_index, count in enumerate(counts):
            face = indices[offset : offset + count]
            offset += count
            if face_index not in holes:
                faces.append(tuple(face if left_handed else reversed(face)))
        # Bulk creation: building a large collider face by face froze the drag.
        if faces:
            geometry.createPolygons(faces)
    elif prim.IsA(UsdGeom.Cube):
        geometry = hou.Geometry()
        size = UsdGeom.Cube(prim).GetSizeAttr().Get(time)
        verb = hou.sopNodeTypeCategory().nodeVerb("box")
        verb.setParms({"size": (size, size, size)})
        verb.execute(geometry, [])
    else:
        return None
    matrix = UsdGeom.XformCache(time).GetLocalToWorldTransform(prim)
    geometry.transform(hou.Matrix4(tuple(tuple(row) for row in matrix)))
    return geometry


def obj_collision_geometry(source, transform):
    geometry = hou.Geometry()
    verb = hou.sopNodeTypeCategory().nodeVerb("unpack")
    verb.setParms({"limit_iterations": False, "convertpolysoup": True})
    verb.execute(geometry, [source])
    geometry.transform(transform)
    return geometry


def pick_surface(viewer, viewport, x, y, geometry=None, *, use_viewport_query=True):
    if geometry is not None:
        direction, origin = viewport.mapToWorld(x, y)
        position, normal, uvw = hou.Vector3(), hou.Vector3(), hou.Vector3()
        hit = geometry.intersect(origin, direction, position, normal, uvw) >= 0
        if hit:
            return position, normal.normalized(), True
    if use_viewport_query:
        position, normal, hit = viewport.queryWorldPositionAndNormal(int(x), int(y))
        if hit:
            direction = hou.Vector3(normal)
            if direction.length() > 1e-8:
                return hou.Vector3(position), direction.normalized(), True
    direction, origin = viewport.mapToWorld(x, y)
    if abs(direction[1]) > 1e-8:
        distance = -origin[1] / direction[1]
        if distance >= 0:
            return origin + direction * distance, hou.Vector3(0, 1, 0), True
    return hou.Vector3(0, 0, 0), hou.Vector3(0, 1, 0), False


class Session(QObject):
    def __init__(self, asset, viewer, prefs, blender_exe):
        super().__init__(client.bridge())
        self.asset = asset
        self.viewer = viewer
        self.parent_node = viewer.pwd()
        self.is_solaris = (
            self.parent_node.childTypeCategory() == hou.lopNodeTypeCategory()
        )
        self.state_name = STATE_NAME if self.is_solaris else OBJ_STATE_NAME
        self.previous_state = viewer.currentState()
        self.prefs = prefs
        self.token = "blendkit_" + uuid.uuid4().hex
        self.proxor_request = str(uuid.uuid4())
        self.position = hou.Vector3(0, 0, 0)
        self.normal = hou.Vector3(0, 1, 0)
        self.yaw = 0.0
        self.valid = False
        self.dropped = False
        self.drop_pending = False
        self.closing = False
        self.closed = False
        self.dragging = False
        self.cursor_set = False
        self.last_cursor = None
        self.guide_state = None
        self.material_target = ""
        self.material_target_id = None
        self.material_unpack_allowed = False
        self.collider_key = None
        self.collider = None
        self.is_material = asset["assetType"] == "material"
        previous = self.parent_node.displayNode() if self.is_solaris else None
        if self.is_solaris:
            self.units = (
                UsdGeom.GetStageMetersPerUnit(previous.stage()) if previous else 1.0
            )
        else:
            self.units = obj_meters_per_unit()
        if not math.isfinite(self.units) or self.units <= 0:
            raise ValueError("Placement requires a positive scene unit length.")
        if previous and UsdGeom.GetStageUpAxis(previous.stage()) != "Y":
            raise ValueError("This placement state requires a Y-up Solaris stage.")
        bounds = (
            hou.Geometry() if self.is_material else bbox_geometry(asset, self.units)
        )
        self.bounds = bounds.boundingBox()
        self.preview_lines = bounds
        self.preview_mesh = hou.Geometry()
        self.progress_amount = None
        self.lines = hou.SimpleDrawable(
            viewer, _colored_geometry(bounds, BLENDKIT_GREEN), self.token + "_lines"
        )
        self.lines.setDisplayMode(hou.drawableDisplayMode.WireframeMode)
        self.lines.setUseWireframeColor(False)
        self.mesh = hou.SimpleDrawable(viewer, hou.Geometry(), self.token + "_mesh")
        self.mesh.setDisplayMode(hou.drawableDisplayMode.CurrentViewportMode)
        self.mesh.setUseWireframeColor(False)
        arrow = hou.Geometry() if self.is_material else bbox_arrow_geometry(self.bounds)
        self.arrow = hou.SimpleDrawable(
            viewer, _colored_geometry(arrow, BLENDKIT_GREEN), self.token + "_arrow"
        )
        self.arrow.setDisplayMode(hou.drawableDisplayMode.WireframeMode)
        self.arrow.setUseWireframeColor(False)
        self.arrow.setXray(True)
        for drawable in (self.lines, self.mesh, self.arrow):
            # Placement previews must remain visible when Node Guides are disabled.
            drawable.setIsControl(False)
            drawable.setSnappable(False)
            drawable.setCastShadows(False)
        self.proxor_loaded = False
        self.job = AssetDownload(asset, self.prefs, self, blender_exe=blender_exe)
        self.job.progress.connect(self.message)
        self.job.progress_value.connect(self._progress)
        self.job.failed.connect(self.fail)
        self.job.finished.connect(self._finished)
        self.client = client.bridge()
        self.client.task_updated.connect(self._proxor_task)
        self.client.error.connect(self._client_error)
        self.timer = QTimer(self)
        self.timer.setInterval(33)
        self.timer.timeout.connect(self._poll_cursor)

    def message(self, text):
        self.viewer.setPromptMessage(
            f"Blendkit: {self.asset.get('name', 'Asset')} - {text}"
        )

    def begin(self, dragging):
        self.viewer.setCurrentState(self.state_name)
        self.lines.enable(True)
        self.mesh.enable(True)
        self.arrow.enable(True)
        self.message("Drop or click to place. Wheel rotates. Esc cancels.")
        self._fetch_proxor()
        if dragging:
            self.dragging = True
            QApplication.instance().installEventFilter(self)
            self.timer.start()

    def _fetch_proxor(self):
        if self.is_material:
            return
        asset_id = self.asset.get("assetBaseId")
        if not asset_id:
            return
        path = (
            Path(self.prefs.cache_dir())
            / "tmp"
            / f"{self.asset['assetType']}_search"
            / f"{asset_id}.prxc"
        )
        if path.is_file():
            self._load_proxor(path)
            return
        url = next(
            (
                file.get("downloadUrl")
                for file in self.asset.get("files", [])
                if file.get("fileType") == "prxc"
            ),
            None,
        )
        if url:
            self.client.operation_requested.emit(
                self.proxor_request,
                "/assets/download_prxc",
                {
                    "assetBaseId": asset_id,
                    "file_path": str(path),
                    "download_url": url,
                    "api_key": client.api_key(),
                    "scene_uuid": str(uuid.uuid4()),
                    "index": 0,
                },
            )

    def _load_proxor(self, path):
        try:
            lines, mesh, arrow = proxor_geometry(path, self.units)
            self.preview_lines = lines
            self.preview_mesh = mesh
            self.arrow.setGeometry(_colored_geometry(arrow, BLENDKIT_GREEN))
            self.mesh.setOutlineColor(hou.Color(BLENDKIT_GREEN))
            self.mesh.setDrawOutline(True)
            # OBJ selection outlines must not absorb the preview's silhouette.
            self.mesh.setSeparateOutline(not self.is_solaris)
            self.proxor_loaded = True
            self._refresh_preview()
        except (
            OSError,
            EOFError,
            struct.error,
            ValueError,
            TypeError,
            KeyError,
            hou.Error,
        ) as exc:
            LOG.warning("Proxor preview failed: %s", exc, exc_info=True)
            self.message(f"Proxor unavailable: {exc}. Using bounding box.")

    def _progress(self, amount):
        if self.closing or self.progress_amount == amount:
            return
        self.progress_amount = amount
        self._refresh_preview()

    def _refresh_preview(self):
        if self.proxor_loaded:
            lines, mesh = proxor_progress_geometry(
                self.preview_lines, self.preview_mesh, self.progress_amount
            )
            self.lines.setGeometry(lines)
            self.mesh.setGeometry(mesh)
        elif self.progress_amount is not None and not self.is_material:
            self.mesh.setGeometry(
                bbox_progress_geometry(self.bounds, self.progress_amount)
            )
        # New preview geometry needs a redraw even when the transform is unchanged.
        self._update_guides(force=True)

    def _proxor_task(self, request_id, task):
        if self.closing or request_id != self.proxor_request:
            return
        if task.get("status") == "finished":
            data = task.get("data") or {}
            path = data.get("file_path") if isinstance(data, dict) else None
            if not isinstance(path, str) or not path:
                self._client_error(request_id, "Client returned no Proxor file path.")
                return
            self._load_proxor(path)
        elif task.get("status") == "error":
            self._client_error(
                request_id, task.get("message") or "Proxor download failed."
            )

    def _client_error(self, request_id, message):
        if not self.closing and request_id == self.proxor_request:
            LOG.warning("Proxor download failed: %s", message)
            self.message(f"{message} Using bounding box.")

    def update(self, viewport, x, y):
        if self.dropped or self.closing:
            return
        try:
            self._update_surface(viewport, x, y)
        except hou.ObjectWasDeleted:
            LOG.warning("The placement viewer or network was closed.")
            self.close(restore=False)
        except (ValueError, TypeError, IndexError, RuntimeError, hou.Error) as exc:
            LOG.exception("Could not update placement.")
            self.fail(f"Could not pick a placement surface: {exc}")

    def _update_surface(self, viewport, x, y):
        if not self.is_solaris:
            self._update_obj_surface(viewport, x, y)
            return
        offset = viewport.geometry()
        _, self.material_target = self.viewer.locateSceneGraphPrim(
            int(x + offset[0]), int(y + offset[1])
        )
        node = self.parent_node.displayNode()
        if node and self.material_target:
            key = (
                node.sessionId(),
                node.cookCount(),
                hou.frame(),
                self.material_target,
            )
            if key != self.collider_key:
                prim = node.stage().GetPrimAtPath(self.material_target)
                self.collider = (
                    usd_collision_geometry(prim, Usd.TimeCode(hou.frame()))
                    if prim
                    else None
                )
                self.collider_key = key
        else:
            self.collider = None
            self.collider_key = None
        self.position, self.normal, self.valid = pick_surface(
            self.viewer, viewport, x, y, self.collider
        )
        if self.is_material:
            self.valid = bool(self.material_target)
            self.message(
                f"Assign to {self.material_target}"
                if self.valid
                else "Point at a Solaris mesh to assign material."
            )
        self._update_guides()

    def _update_obj_surface(self, viewport, x, y):
        obj = viewport.queryNodeAtPixel(int(x), int(y))
        sop = obj.displayNode() if isinstance(obj, hou.ObjNode) else None
        if self.is_material:
            self.material_target, self.material_target_id = "", None
            self.valid = False
            if isinstance(sop, hou.SopNode):
                try:
                    obj_material.validate_target(obj)
                except ValueError as exc:
                    self.message(str(exc))
                else:
                    self.material_target, self.material_target_id = (
                        obj.path(),
                        obj.sessionId(),
                    )
                    self.valid = True
                    self.message(
                        f"Assign basic OBJ material to {obj.path()}. Solaris is recommended."
                    )
            else:
                self.message(
                    "Point at a Geometry OBJ to assign a basic material. Solaris is recommended."
                )
            self._update_guides()
            return
        if isinstance(sop, hou.SopNode):
            geometry = sop.geometry()
            transform = obj.worldTransform()
            key = (sop.sessionId(), sop.cookCount(), hou.frame(), transform.asTuple())
            if key != self.collider_key:
                self.collider = obj_collision_geometry(geometry, transform)
                self.collider_key = key
        else:
            self.collider, self.collider_key = None, None
        # queryWorldPositionAndNormal is only available in the LOP viewer context.
        self.position, self.normal, self.valid = pick_surface(
            self.viewer, viewport, x, y, self.collider, use_viewport_query=False
        )
        self._update_guides()

    def _poll_cursor(self):
        if self.closed or self.drop_pending:
            return
        try:
            self._update_cursor()
        except hou.ObjectWasDeleted:
            LOG.warning("The placement viewer was closed.")
            self.close(restore=False)
        except (OSError, ValueError, RuntimeError, hou.Error) as exc:
            LOG.exception("Could not update the placement cursor.")
            self.fail(str(exc))
        except Exception as exc:
            # The timer would raise again every 33 ms with the cursor still overridden.
            LOG.exception("Unexpected placement error.")
            self.fail(str(exc) or type(exc).__name__)

    def _update_cursor(self):
        if self.closed or self.dropped or self.drop_pending:
            return
        rectangle = self.viewer.qtScreenGeometry()
        cursor_x, cursor_y = cursor_position()
        # The poll runs every 33 ms; re-picking a still cursor only costs frames.
        cursor = (cursor_x, cursor_y, rectangle.x(), rectangle.y(), rectangle.height())
        if cursor == self.last_cursor:
            self._check_release()
            return
        self.last_cursor = cursor
        if not rectangle.contains(cursor_x, cursor_y):
            self.valid = False
            self._update_guides()
            self._check_release()
            return
        x = cursor_x - rectangle.x()
        y = rectangle.height() - 1 - (cursor_y - rectangle.y())
        for viewport in self.viewer.viewports():
            vx, vy, width, height = viewport.geometry()
            if vx <= x < vx + width and vy <= y < vy + height:
                self.update(viewport, x - vx, y - vy)
                self._check_release()
                return
        self.valid = False
        self._update_guides()
        self._check_release()

    def _check_release(self):
        if self.closed or self.drop_pending:
            return
        if sys.platform == "win32":
            import ctypes

            if (
                self.dragging
                and not ctypes.windll.user32.GetAsyncKeyState(1) & 0x8000
                and not self.drop()
            ):
                self.close()

    def eventFilter(self, watched, event):
        if not self.dragging or self.closing or self.drop_pending:
            return False
        try:
            return self._drag_event(event)
        except Exception:
            # An exception here repeats on every event: end the drag instead of trapping the mouse.
            LOG.exception("Blendkit drag failed; cancelling the placement.")
            self.close()
            return False

    def _drag_event(self, event):
        if (
            event.type() == QEvent.MouseButtonRelease
            and event.button() == Qt.LeftButton
        ):
            self._poll_cursor()
            if not self.dropped and not self.closed and not self.drop():
                self.close()
            return True
        if event.type() == QEvent.MouseButtonPress and event.button() == Qt.RightButton:
            self.close()
            return True
        if event.type() == QEvent.KeyPress and event.key() == Qt.Key_Escape:
            self.close()
            return True
        if event.type() == QEvent.Wheel:
            self.yaw += event.angleDelta().y() / 120 * 15
            self._update_guides()
            return True
        return event.type() == QEvent.MouseMove

    def update_event(self, event):
        viewport = event.curViewport()
        device = event.device()
        x, y, _ = (
            hou.Vector3(device.mouseX(), device.mouseY(), 0)
            * viewport.windowToViewportTransform()
        )
        self.update(viewport, x, y)

    def _update_guides(self, force=False):
        transform = placement_transform(self.position, self.normal, self.yaw)
        show_guides = bool(self.valid and not self.is_material)
        show_mesh = show_guides and bool(
            self.proxor_loaded or self.progress_amount is not None
        )
        # Redrawing the viewport for an unchanged preview is what made drags stutter.
        state = (transform.asTuple(), show_guides, show_mesh)
        if not force and state == self.guide_state:
            return
        self.guide_state = state
        for drawable in (self.lines, self.mesh, self.arrow):
            drawable.setTransform(transform)
        self.lines.show(show_guides)
        self.arrow.show(show_guides)
        self.mesh.show(show_mesh)
        self.viewer.curViewport().draw()

    def drop(self):
        if (
            self.closed
            or self.closing
            or self.dropped
            or self.drop_pending
            or not self.valid
        ):
            return False
        self.drop_pending = True
        try:
            # Modal dialogs run Qt events; detach drag input before showing one.
            _end_drag_input(self)
            if self.is_material and not self.is_solaris:
                try:
                    target = hou.node(self.material_target)
                    obj_material.validate_target(target, self.material_target_id)
                    needs_unpack = obj_material.requires_unpack(target)
                    if needs_unpack:
                        choice = hou.ui.displayMessage(
                            "Basic OBJ material assignment requires unpacking this object's "
                            "packed geometry.\n\nThis adds Unpack and Material SOPs; "
                            "the original SOPs and downloaded USD are preserved. "
                            "Unpacked geometry uses more memory. Solaris is recommended "
                            "for full USD/MaterialX fidelity.\n\nUnpack and assign this material?",
                            buttons=("Unpack and Assign", "Cancel"),
                            default_choice=1,
                            close_choice=1,
                            severity=hou.severityType.Warning,
                            title="Blendkit - Basic OBJ Material",
                        )
                        if choice != 0 or self.closed or self.closing:
                            return False
                        obj_material.validate_target(
                            hou.node(self.material_target), self.material_target_id
                        )
                    self.material_unpack_allowed = needs_unpack
                except (ValueError, RuntimeError, hou.Error) as exc:
                    self.fail(str(exc))
                    return False
            if self.closed or self.closing:
                return False
            self.dropped = True
            self.job.start()
            return True
        finally:
            self.drop_pending = False

    def _finished(self, path):
        if self.closed:
            return
        self.closing = True
        restore_state = False
        try:
            restore_state = self.viewer.currentState() == self.state_name
            with hou.undos.group("Place Blendkit asset"):
                if self.is_solaris:
                    place_usd(
                        path,
                        self.parent_node,
                        tuple(self.position),
                        tuple(self.normal),
                        self.yaw,
                        self.material_target if self.is_material else "",
                        asset=self.asset,
                    )
                elif self.is_material:
                    obj_material.assign_material(
                        path,
                        hou.node(self.material_target),
                        asset=self.asset,
                        expected_session_id=self.material_target_id,
                        allow_unpack=self.material_unpack_allowed,
                    )
                else:
                    place_obj_usd(
                        path,
                        self.parent_node,
                        tuple(self.position),
                        tuple(self.normal),
                        self.yaw,
                        asset=self.asset,
                    )
            self.message(
                "Assigned basic OBJ material. Solaris is recommended."
                if self.is_material and not self.is_solaris
                else "Imported."
            )
        except (OSError, ValueError, RuntimeError, hou.Error) as exc:
            self.message(f"Import failed: {exc}")
            hou.ui.displayMessage(
                f"Blendkit import failed: {exc}", severity=hou.severityType.Error
            )
        finally:
            self.close(force_restore=restore_state)

    def fail(self, message):
        self.message(f"Placement failed: {message}")
        self.close()
        hou.ui.displayMessage(
            f"Blendkit placement failed: {message}", severity=hou.severityType.Error
        )

    def close(self, restore=True, *, force_restore=False):
        global _active
        if self.closed:
            return
        self.closed = True
        self.closing = True
        _end_drag_input(self)
        self.job.cancel()
        self.client.cancel_requested.emit(self.proxor_request)
        try:
            for drawable in (self.lines, self.mesh, self.arrow):
                drawable.show(False)
                drawable.enable(False)
            if restore and (
                force_restore or self.viewer.currentState() == self.state_name
            ):
                self.viewer.setCurrentState(self.previous_state)
            self.viewer.curViewport().draw()
        except hou.ObjectWasDeleted:
            LOG.warning("The placement viewer was closed before preview cleanup.")
        finally:
            if _active is self:
                _active = None
            self.deleteLater()


class State:
    def __init__(self, state_name, scene_viewer):
        self.viewer = scene_viewer
        self.pressed = False

    def _session(self):
        return (
            _active
            if _active and _active.viewer == self.viewer and not _active.closing
            else None
        )

    def onMouseEvent(self, kwargs):
        session = self._session()
        if not session:
            return False
        if session.drop_pending:
            return True
        event = kwargs["ui_event"]
        if event.device().isRightButton() and event.reason() in {
            hou.uiEventReason.Start,
            hou.uiEventReason.Picked,
        }:
            session.close()
            return True
        if session.dragging:
            return True
        session.update_event(event)
        if event.reason() == hou.uiEventReason.Start and event.device().isLeftButton():
            self.pressed = True
        if event.reason() == hou.uiEventReason.Changed and self.pressed:
            self.pressed = False
            session.drop()
        elif (
            event.reason() == hou.uiEventReason.Picked and event.device().isLeftButton()
        ):
            session.drop()
        return not session.dropped

    def onMouseWheelEvent(self, kwargs):
        session = self._session()
        if session and not session.dropped and not session.drop_pending:
            session.yaw += kwargs["ui_event"].device().mouseWheel() * 15
            session._update_guides()
            return True
        return False

    def onKeyEvent(self, kwargs):
        session = self._session()
        if (
            session
            and not session.drop_pending
            and kwargs["ui_event"].device().keyString() == "Esc"
        ):
            session.message("Cancelled.")
            session.close()
            return True
        return False

    def onExit(self, kwargs):
        session = self._session()
        if session:
            session.close(restore=False)


def start(asset, source=None, item=None, *, context="solaris"):
    global _active, _registered
    if _active and (_active.closed or _active.closing):
        _active = None  # a session that failed mid-close must not block new placements
    if _active and not _active.dropped:
        # A new drag starts with a click in the browser, so an undropped session lost its release.
        _active.message("Cancelled.")
        _active.close()
        _active = None
    # Clear any cursor a broken session left behind before showing a new one.
    restore_drag_cursor()
    if _active:
        raise RuntimeError("Finish or cancel the current Blendkit placement first.")
    if asset.get("canDownload", True) == 0:
        raise ValueError(locked_message())
    if asset.get("assetType") not in {"model", "scene", "material"}:
        raise ValueError("Only models, materials and scenes can be placed.")
    categories = {
        "solaris": hou.lopNodeTypeCategory(),
        "obj": hou.objNodeTypeCategory(),
    }
    if context is not None and context not in categories:
        raise ValueError("Placement context must be 'solaris' or 'obj'.")
    viewers = [
        pane
        for pane in hou.ui.curDesktop().currentPaneTabs()
        if pane.type() == hou.paneTabType.SceneViewer
    ]
    if not viewers:
        raise RuntimeError(
            "Open an Objects or Solaris scene viewer before placing an asset."
        )
    viewer = next(
        (
            view
            for view in viewers
            if view.pwd().childTypeCategory()
            in (categories.values() if context is None else (categories[context],))
        ),
        None,
    )
    if viewer is None:
        if context is not None:
            label = (
                "Solaris (/stage, recommended)"
                if context == "solaris"
                else "Objects (/obj, basic)"
            )
            raise RuntimeError(
                f"Switch an open scene viewer to {label} before placing this asset."
            )
        raise RuntimeError(
            "Switch the scene viewer to Objects (/obj) or Solaris (/stage) "
            "before placing an asset. SOP-level placement is not supported yet."
        )
    prefs = settings.load()
    blender_exe = resolve_blender_executable(prefs)
    if not _registered:
        for name, category in (
            (STATE_NAME, hou.lopNodeTypeCategory()),
            (OBJ_STATE_NAME, hou.objNodeTypeCategory()),
        ):
            template = hou.ViewerStateTemplate(name, "Place Blendkit Asset", category)
            template.bindFactory(State)
            hou.ui.registerViewerState(template)
        _registered = True
    session = Session(asset, viewer, prefs, blender_exe)
    _active = session
    try:
        session.begin(source is not None)
        if source is not None and item is not None:
            push_drag_cursor(item.icon().pixmap(64, 64))
            session.cursor_set = True
        return session
    except Exception:
        if not session.closing:
            session.close()
        raise


def locked_message():
    from . import auth

    if auth.account().logged_in:
        return (
            "This asset is not included in your plan. Unlock it on blendkit.com "
            "(View on Blendkit.com), then search again."
        )
    return (
        "This asset requires a Blendkit account. Log in from the browser or Settings."
    )


def cancel():
    if _active:
        _active.message("Cancelled.")
        _active.close()


_origin_jobs = set()


class OriginPlacement(QObject):
    """Download an asset and place it at the world origin (a plain click)."""

    def __init__(self, asset, parent_node, status=None):
        super().__init__(hou.qt.mainWindow())
        self.asset = asset
        self.parent_node = parent_node
        self.is_solaris = parent_node.childTypeCategory() == hou.lopNodeTypeCategory()
        self.status = status or (lambda text: hou.ui.setStatusMessage(text))
        prefs = settings.load()
        self.job = AssetDownload(
            asset, prefs, self, blender_exe=resolve_blender_executable(prefs)
        )
        self.job.progress.connect(lambda text: self.status(f"Blendkit: {text}"))
        self.job.finished.connect(self._finished)
        self.job.failed.connect(self._failed)

    def start(self):
        _origin_jobs.add(self)
        self.job.start()

    def _done(self):
        _origin_jobs.discard(self)
        self.deleteLater()

    def _finished(self, path):
        try:
            with hou.undos.group("Place Blendkit asset"):
                place = place_usd if self.is_solaris else place_obj_usd
                place(
                    path, self.parent_node, (0, 0, 0), (0, 1, 0), 0.0, asset=self.asset
                )
            self.status(
                f"Blendkit: {self.asset.get('name', 'Asset')} added at the origin."
            )
        except (OSError, ValueError, RuntimeError, hou.Error) as exc:
            self._failed(str(exc))
            return
        self._done()

    def _failed(self, message):
        self.status(f"Blendkit placement failed: {message}")
        hou.ui.displayMessage(
            f"Blendkit placement failed: {message}", severity=hou.severityType.Error
        )
        self._done()


def origin_network():
    """The Solaris or Objects network the scene viewer shows, else /stage."""
    viewer = hou.ui.curDesktop().paneTabOfType(hou.paneTabType.SceneViewer)
    parent = viewer.pwd() if viewer else None
    categories = (hou.lopNodeTypeCategory(), hou.objNodeTypeCategory())
    if parent is None or parent.childTypeCategory() not in categories:
        parent = hou.node("/stage")
    if parent is None:
        raise RuntimeError("The /stage Solaris network is not available.")
    return parent


def place_at_origin(asset, *, status=None):
    """Download a model or scene and place it at the world origin."""
    if asset.get("canDownload", True) == 0:
        raise ValueError(locked_message())
    if asset.get("assetType") not in {"model", "scene"}:
        raise ValueError("Only models and scenes can be added at the origin.")
    job = OriginPlacement(asset, origin_network(), status)
    job.start()
    return job
