"""Integration tests.

Run with Houdini's hython for the full suite. Without Houdini (CI), ``hou``
is replaced by ``fake_hou`` and the tests that build Houdini nodes are
skipped; the rest run against real USD (``usd-core``) and PySide6.
"""

import io
import json
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

try:
    import hou
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import fake_hou as hou

    sys.modules["hou"] = hou

REAL_HOUDINI = not getattr(hou, "IS_FAKE", False)
needs_houdini = unittest.skipUnless(REAL_HOUDINI, "needs Houdini (run with hython)")

from bk_houdini.bk_proxor import prx_format
from bk_houdini.import_usd import import_usd
from pxr import Sdf, Usd, UsdGeom, UsdShade
from qtpy import API_NAME
from qtpy.QtCore import (
    QEvent,
    QEventLoop,
    QObject,
    QPoint,
    QPointF,
    QRect,
    Qt,
    QTimer,
    Signal,
)
from qtpy.QtGui import QAction, QColor, QImage, QMouseEvent, QPixmap
from qtpy.QtTest import QTest
from qtpy.QtWidgets import QApplication, QDialog, QPushButton, QWidget

_SESSION_DIRECTORY = tempfile.TemporaryDirectory()
_SESSION_PATCHES = []


def setUpModule():
    """Keep tests away from the real Blendkit login of this machine."""
    from bk_houdini import auth

    directory = Path(_SESSION_DIRECTORY.name)
    _SESSION_PATCHES.extend(
        (
            patch.object(
                auth, "_session_path", return_value=directory / "session.json"
            ),
            patch.object(
                auth,
                "blender_preferences_path",
                return_value=directory / "missing" / "preferences.json",
            ),
        )
    )
    for active in _SESSION_PATCHES:
        active.start()


def tearDownModule():
    from bk_houdini import client

    # A Client bridge stops its worker thread on QApplication.aboutToQuit,
    # which never fires in a test run; a QThread still running when Python
    # exits aborts the process (and fails CI) after all tests passed.
    app = QApplication.instance()
    if app is not None:
        for bridge in app.findChildren(client.ClientBridge):
            bridge.thread.quit()
            bridge.thread.wait()
    client._bridge = None
    for active in reversed(_SESSION_PATCHES):
        active.stop()
    _SESSION_DIRECTORY.cleanup()


class ImportUsdTests(unittest.TestCase):
    def test_qtpy_uses_houdinis_pyside(self):
        self.assertEqual(API_NAME, "PySide6")

    def test_proxor_roundtrip(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "preview.prxc")
            data = {"data": {"line": {"pos": [[0, 0, 0], [1, 1, 1]]}}}
            prx_format.write_prx(path, data, compress=True)
            preview = prx_format.read_prx(path)
            self.assertEqual(len(preview["data"]["line"]["pos"]), 2)

    @needs_houdini
    def test_reference_composes_and_preserves_existing_stage(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "asset.usda")
            asset = Usd.Stage.CreateNew(path)
            root = UsdGeom.Xform.Define(asset, "/Asset").GetPrim()
            UsdGeom.Cube.Define(asset, "/Asset/Cube")
            shader = UsdShade.Shader.Define(asset, "/Asset/Materials/Surface")
            shader.CreateIdAttr("ND_standard_surface_surfaceshader")
            asset.SetDefaultPrim(root)
            asset.GetRootLayer().Save()

            parent = hou.node("/stage").createNode("subnet")
            first = import_usd(path, parent)
            second = import_usd(path, parent)
            try:
                merge = parent.displayNode()
                self.assertEqual(merge.type().name(), "merge")
                self.assertEqual(merge.inputs(), (first, second))
                self.assertEqual(first.inputs(), ())
                self.assertEqual(second.inputs(), ())
                self.assertTrue(
                    merge.stage().GetPrimAtPath("/Blendkit/blendkit_asset/Cube")
                )
                self.assertTrue(
                    merge.stage().GetPrimAtPath("/Blendkit/blendkit_asset1/Cube")
                )
                material = merge.stage().GetPrimAtPath(
                    "/Blendkit/blendkit_asset/Materials/Surface"
                )
                self.assertEqual(
                    material.GetAttribute("info:id").Get(),
                    "ND_standard_surface_surfaceshader",
                )
                self.assertEqual(second.errors(), ())
            finally:
                parent.destroy()

    @needs_houdini
    def test_model_with_lights_is_reported_and_keeps_them(self):
        from bk_houdini.import_usd import place_usd
        from pxr import UsdLux

        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "lamp.usda")
            source = Usd.Stage.CreateNew(path)
            source.SetDefaultPrim(UsdGeom.Xform.Define(source, "/Asset").GetPrim())
            UsdLux.RectLight.Define(source, "/Asset/Area")
            source.GetRootLayer().Save()
            parent = hou.node("/stage").createNode("subnet")
            ui = Mock()
            ui.postEventCallback.side_effect = lambda callback: callback()
            try:
                with (
                    patch.object(hou, "isUIAvailable", return_value=True),
                    patch.object(hou, "ui", ui, create=True),
                ):
                    model = {"name": "Lamp", "assetType": "model"}
                    placed = place_usd(path, parent, asset=model)
                    opened = import_usd(path, parent)
                    self.assertEqual(ui.displayMessage.call_count, 2)
                    scene = place_usd(
                        path, parent, asset={**model, "assetType": "scene"}
                    )
                    self.assertEqual(ui.displayMessage.call_count, 2)
                text = ui.displayMessage.call_args_list[0].args[0]
                self.assertIn("Lamp contains 1 light.", text)
                self.assertEqual(placed.comment(), "Lamp\nContains 1 light")
                self.assertIn("Contains 1 light", opened.comment())
                self.assertEqual(scene.comment(), "Lamp")
                stage = parent.displayNode().stage()
                lights = [p for p in stage.Traverse() if p.HasAPI(UsdLux.LightAPI)]
                self.assertEqual(len(lights), 3)
            finally:
                parent.destroy()

    @needs_houdini
    def test_missing_file_does_not_create_node(self):
        stage = hou.node("/stage")
        before = len(stage.children())
        with self.assertRaises(FileNotFoundError):
            import_usd("missing.usd")
        self.assertEqual(len(stage.children()), before)

    @needs_houdini
    def test_invalid_usd_does_not_leave_a_node(self):
        stage = hou.node("/stage")
        before = len(stage.children())
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "invalid.usda"
            path.write_text("not usd", encoding="utf-8")
            with self.assertRaises(ValueError):
                import_usd(str(path))
        self.assertEqual(len(stage.children()), before)

    @needs_houdini
    def test_asset_named_nodes_unique_usd_roots_and_persistent_identity(self):
        from bk_houdini.import_usd import place_usd
        from pxr import Tf

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "converted_asset.usda"
            source = Usd.Stage.CreateNew(str(path))
            root = UsdGeom.Xform.Define(source, "/Asset").GetPrim()
            UsdGeom.Cube.Define(source, "/Asset/Cube")
            source.SetDefaultPrim(root)
            source.GetRootLayer().Save()
            asset = {
                "name": "123 Oak / Chair (Large) \u00e9",
                "assetBaseId": "chair-base-id",
                "id": "chair-version-id",
                "assetType": "model",
            }
            parent = hou.node("/stage").createNode("subnet", "asset_names_test")
            restored = hou.node("/stage").createNode("subnet", "asset_names_restored")
            try:
                first = place_usd(str(path), parent, asset=asset)
                second = place_usd(str(path), parent, asset=asset)
                reference = first.input(0)
                other_reference = second.input(0)
                expected_name = Tf.MakeValidIdentifier("blendkit_" + asset["name"])
                self.assertEqual(reference.name(), expected_name)
                self.assertEqual(first.name(), reference.name() + "_placement")
                self.assertNotEqual(reference.name(), other_reference.name())
                first_root = reference.parm("primpath1").eval()
                second_root = other_reference.parm("primpath1").eval()
                self.assertEqual(first_root, "/Blendkit/" + reference.name())
                self.assertNotEqual(first_root, second_root)
                self.assertEqual(first.parm("primpattern").eval(), first_root)
                self.assertEqual(second.parm("primpattern").eval(), second_root)
                for root_path in (first_root, second_root):
                    self.assertTrue(
                        parent.displayNode().stage().GetPrimAtPath(root_path + "/Cube")
                    )
                for node in (reference, first, other_reference, second):
                    self.assertEqual(node.comment(), asset["name"])
                    self.assertTrue(node.isGenericFlagSet(hou.nodeFlag.DisplayComment))
                    self.assertEqual(
                        node.userData("blendkit.asset_name"), asset["name"]
                    )
                    self.assertEqual(
                        node.userData("blendkit.asset_base_id"), asset["assetBaseId"]
                    )
                    self.assertEqual(node.userData("blendkit.asset_id"), asset["id"])
                    self.assertEqual(node.userData("blendkit.asset_type"), "model")
                    self.assertEqual(
                        node.userData("blendkit.source_usd"), str(path.resolve())
                    )
                saved_nodes = str(Path(directory) / "asset_nodes.cpio")
                parent.saveItemsToFile((reference, first), saved_nodes)
                restored.loadItemsFromFile(saved_nodes)
                restored_placement = restored.node(first.name())
                self.assertEqual(restored_placement.comment(), asset["name"])
                self.assertEqual(
                    restored_placement.userData("blendkit.asset_base_id"),
                    asset["assetBaseId"],
                )
            finally:
                restored.destroy()
                parent.destroy()

    @needs_houdini
    def test_solaris_asset_merge_preserves_base_transforms_reload_and_rollback(self):
        from bk_houdini.import_usd import place_usd
        from pxr import Gf

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "asset.usda"
            source = Usd.Stage.CreateNew(str(path))
            root = UsdGeom.Xform.Define(source, "/Asset")
            UsdGeom.Cube.Define(source, "/Asset/Cube")
            source.SetDefaultPrim(root.GetPrim())
            UsdGeom.SetStageMetersPerUnit(source, 1)
            UsdGeom.SetStageUpAxis(source, "Y")
            source.GetRootLayer().Save()
            parent = hou.node("/stage").createNode("subnet")
            restored = hou.node("/stage").createNode("subnet")
            try:
                base = parent.createNode("reference", "existing_scene")
                base.parm("filepath1").set(str(path))
                base.parm("primpath1").set("/Existing")
                base.setComment("User scene")
                configuration = parent.createNode("configurelayer", "scene_units")
                configuration.setInput(0, base)
                configuration.parm("setupaxis").set(True)
                configuration.parm("upaxis").set("z")
                configuration.parm("setmetersperunit").set(True)
                configuration.parm("metersperunit").set(0.1)
                configuration.setDisplayFlag(True)
                first = place_usd(str(path), parent, position=(1, 2, 3))
                merge = parent.displayNode()
                second = place_usd(str(path), parent, position=(7, 8, 9))
                self.assertEqual(parent.displayNode(), merge)
                self.assertEqual(merge.inputs(), (configuration, first, second))
                self.assertEqual(base.inputs(), ())
                self.assertEqual(base.comment(), "User scene")
                stage = merge.stage()
                self.assertEqual(UsdGeom.GetStageUpAxis(stage), "Z")
                self.assertEqual(UsdGeom.GetStageMetersPerUnit(stage), 0.1)
                self.assertTrue(stage.GetPrimAtPath("/Existing/Cube"))
                for branch, position in ((first, (1, 2, 3)), (second, (7, 8, 9))):
                    reference = branch.input(0)
                    self.assertEqual(reference.inputs(), ())
                    prim = stage.GetPrimAtPath(reference.parm("primpath1").eval())
                    matrix = UsdGeom.Xformable(prim).ComputeLocalToWorldTransform(
                        Usd.TimeCode.Default()
                    )
                    self.assertEqual(matrix.Transform(Gf.Vec3d(0)), Gf.Vec3d(position))
                    for actual, expected in zip(
                        matrix.Transform(Gf.Vec3d(0, 1, 0)),
                        Gf.Vec3d(position) + Gf.Vec3d(0, 0, 10),
                    ):
                        self.assertAlmostEqual(actual, expected, places=5)
                saved = str(Path(directory) / "asset_tree.cpio")
                parent.saveItemsToFile(parent.children(), saved)
                restored.loadItemsFromFile(saved)
                third = place_usd(str(path), restored)
                reloaded_merge = restored.node(merge.name())
                self.assertEqual(restored.displayNode(), reloaded_merge)
                self.assertEqual(len(reloaded_merge.inputs()), 4)
                self.assertEqual(reloaded_merge.inputs()[-1], third)
                children, inputs = parent.children(), merge.inputs()
                with (
                    patch.object(
                        hou.LopNode,
                        "setCurrent",
                        side_effect=hou.PermissionError("Selection failed"),
                    ),
                    self.assertRaisesRegex(hou.PermissionError, "Selection failed"),
                ):
                    place_usd(str(path), parent)
                self.assertEqual(parent.children(), children)
                self.assertEqual(merge.inputs(), inputs)
                self.assertEqual(parent.displayNode(), merge)
                self.assertFalse(merge.errors())
            finally:
                restored.destroy()
                parent.destroy()

    @needs_houdini
    def test_obj_packed_usd_assets_are_independent_and_preserve_axes_units_identity(
        self,
    ):
        from bk_houdini import placement
        from bk_houdini.import_usd import place_obj_usd

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "asset.usda"
            source = Usd.Stage.CreateNew(str(path))
            UsdGeom.SetStageUpAxis(source, "Z")
            UsdGeom.SetStageMetersPerUnit(source, 0.01)
            root = UsdGeom.Xform.Define(source, "/Asset")
            root.AddTranslateOp().Set((0, 0, 100))
            UsdGeom.Cube.Define(source, "/Asset/Cube")
            source.SetDefaultPrim(root.GetPrim())
            source.GetRootLayer().Save()
            asset = {
                "name": "Oak / Chair",
                "assetBaseId": "base",
                "id": "version",
                "assetType": "model",
            }
            parent = hou.node("/obj").createNode("subnet", "obj_import_test")
            parent.parmTuple("t").set((10, 0, 0))
            parent.parmTuple("s").set((2, 2, 2))
            restored = hou.node("/obj").createNode("subnet", "obj_import_restored")
            units_before = hou.hscript("unitlength")[0]
            stage_before = hou.node("/stage").children()
            try:
                hou.hscript("unitlength 0.1")
                first = place_obj_usd(
                    str(path),
                    parent,
                    (3, 4, 5),
                    (0, 0, 1),
                    30,
                    asset=asset,
                    restore_materials=False,
                )
                second = place_obj_usd(
                    str(path),
                    parent,
                    asset={**asset, "assetType": "scene"},
                    restore_materials=False,
                )
                self.assertEqual(first.name(), "blendkit_Oak___Chair")
                self.assertNotEqual(first.name(), second.name())
                self.assertEqual(first.inputs(), ())
                self.assertEqual(second.inputs(), ())
                self.assertTrue(first.isDisplayFlagSet())
                self.assertTrue(second.isDisplayFlagSet())
                self.assertEqual(hou.node("/stage").children(), stage_before)
                sop = first.displayNode()
                usd = sop.input(0)
                self.assertEqual(usd.type().name(), "usdimport")
                self.assertFalse(usd.parm("input_unpack").eval())
                self.assertEqual(sop.geometry().prim(0).type(), hou.primType.PackedPrim)
                geometry = placement.obj_collision_geometry(
                    sop.geometry(), first.worldTransform()
                )
                for actual, expected in zip(
                    geometry.boundingBox().center(), (3, 4, 15)
                ):
                    self.assertAlmostEqual(actual, expected, places=5)
                for node in (first, usd, sop):
                    self.assertEqual(node.comment(), asset["name"])
                    self.assertEqual(node.userData("blendkit.asset_base_id"), "base")
                    self.assertEqual(
                        node.userData("blendkit.source_usd"), str(path.resolve())
                    )
                saved = str(Path(directory) / "obj_asset.cpio")
                parent.saveItemsToFile((first,), saved)
                restored.loadItemsFromFile(saved)
                reloaded = restored.node(first.name())
                self.assertEqual(reloaded.userData("blendkit.asset_id"), "version")
                self.assertEqual(
                    reloaded.displayNode().input(0).parm("filepath1").eval(), str(path)
                )
            finally:
                hou.hscript("unitlength " + units_before.split()[2])
                restored.destroy()
                parent.destroy()

    @needs_houdini
    def test_obj_import_errors_do_not_leave_objects_or_change_existing_geometry(self):
        from bk_houdini.import_usd import place_obj_usd

        parent = hou.node("/obj").createNode("subnet", "obj_error_test")
        existing = parent.createNode("geo", "existing", run_init_scripts=False)
        existing.createNode("box")
        before = parent.children()
        try:
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "invalid.usda"
                path.write_text("not usd", encoding="utf-8")
                for filename, error in (
                    (str(path), ValueError),
                    ("missing.usd", FileNotFoundError),
                ):
                    with self.assertRaises(error):
                        place_obj_usd(filename, parent)
                    self.assertEqual(parent.children(), before)
                path = Path(directory) / "asset.usda"
                source = Usd.Stage.CreateNew(str(path))
                cube = UsdGeom.Cube.Define(source, "/Cube")
                source.SetDefaultPrim(cube.GetPrim())
                source.GetRootLayer().Save()
                with self.assertRaisesRegex(ValueError, "material assignment"):
                    place_obj_usd(str(path), parent, asset={"assetType": "material"})
                with (
                    patch.object(
                        hou.ObjNode,
                        "setWorldTransform",
                        side_effect=hou.OperationFailed("Placement failed"),
                    ),
                    self.assertRaisesRegex(hou.OperationFailed, "Placement failed"),
                ):
                    place_obj_usd(str(path), parent)
                self.assertEqual(parent.children(), before)
                self.assertTrue(existing.isDisplayFlagSet())
        finally:
            parent.destroy()

    @needs_houdini
    def test_manual_usd_import_defaults_to_solaris_with_explicit_obj_action(self):
        from bk_houdini import import_usd as importer

        viewer = Mock()
        ui = Mock()
        ui.selectFile.return_value = "asset.usda"
        ui.curDesktop().paneTabOfType.return_value = viewer
        with (
            patch.object(hou, "ui", ui, create=True),
            patch.object(importer, "place_obj_usd") as obj_import,
            patch.object(importer, "import_usd") as solaris_import,
        ):
            viewer.pwd.return_value = hou.node("/obj")
            importer.choose_and_import(context="obj")
            obj_import.assert_called_once_with("asset.usda", hou.node("/obj"))
            solaris_import.assert_not_called()
            importer.choose_and_import()
            solaris_import.assert_called_once_with(
                "asset.usda", parent=hou.node("/stage")
            )


class MtlxCleanupTests(unittest.TestCase):
    MTLX = """<?xml version="1.0"?>
<materialx version="1.39">
  <nodegraph name="Body">
    <normalmap name="flat" type="vector3">
      <input name="scale" type="float" value="0.015" />
      <input name="in" type="vector3" value="0.5,0.5,1" />
    </normalmap>
    <output name="normal" type="vector3" nodename="flat" />
  </nodegraph>
  <nodegraph name="Tire">
    <image name="tex" type="vector3" />
    <normalmap name="textured" type="vector3">
      <input name="in" type="vector3" nodename="tex" />
    </normalmap>
    <output name="normal" type="vector3" nodename="textured" />
  </nodegraph>
  <standard_surface name="body_surface" type="surfaceshader">
    <input name="base_color" type="color3" value="1,1,1" />
    <input name="normal" type="vector3" nodegraph="Body" output="normal" />
  </standard_surface>
  <standard_surface name="tire_surface" type="surfaceshader">
    <input name="normal" type="vector3" nodegraph="Tire" output="normal" />
  </standard_surface>
</materialx>
"""

    def test_flat_normal_map_is_removed_and_textured_one_kept(self):
        import xml.etree.ElementTree as ET

        from bk_houdini.mtlx_cleanup import clean_asset_materials

        with tempfile.TemporaryDirectory() as directory:
            materials = Path(directory, "materials")
            materials.mkdir()
            mtlx = materials / "car.mtlx"
            mtlx.write_text(self.MTLX, encoding="utf-8")
            usd = Path(directory, "car.usda")

            self.assertEqual(clean_asset_materials(usd), [mtlx])
            root = ET.parse(mtlx).getroot()
            self.assertIsNone(root.find("nodegraph[@name='Body']"))
            body = root.find("standard_surface[@name='body_surface']")
            self.assertEqual(
                [i.get("name") for i in body.findall("input")], ["base_color"]
            )
            self.assertIsNotNone(root.find("nodegraph[@name='Tire']/normalmap"))
            tire = root.find("standard_surface[@name='tire_surface']")
            self.assertEqual(tire.find("input").get("nodegraph"), "Tire")

            self.assertEqual(clean_asset_materials(usd), [])


class VertexNormalsTests(unittest.TestCase):
    def _cube(self, directory):
        import numpy as np

        geometry = Path(directory, "cube.usd")
        stage = Usd.Stage.CreateNew(str(geometry))
        mesh = UsdGeom.Mesh.Define(stage, "/root/cube")
        points = [(x, y, z) for x in (0, 1) for y in (0, 1) for z in (0, 1)]
        faces = [
            (0, 1, 3, 2),
            (4, 6, 7, 5),
            (0, 4, 5, 1),
            (2, 3, 7, 6),
            (0, 2, 6, 4),
            (1, 5, 7, 3),
        ]
        mesh.CreatePointsAttr(points)
        mesh.CreateFaceVertexCountsAttr([4] * 6)
        mesh.CreateFaceVertexIndicesAttr([i for face in faces for i in face])
        flat = []
        for face in faces:
            p = np.array([points[i] for i in face], dtype=float)
            n = np.cross(p[1] - p[0], p[2] - p[0])
            flat += [tuple(n / np.linalg.norm(n))] * 4
        mesh.CreateNormalsAttr(flat)
        mesh.SetNormalsInterpolation(UsdGeom.Tokens.faceVarying)
        mesh.CreateSubdivisionSchemeAttr(UsdGeom.Tokens.none)
        UsdGeom.PrimvarsAPI(mesh).CreatePrimvar(
            "weight", Sdf.ValueTypeNames.FloatArray, UsdGeom.Tokens.vertex
        ).Set([float(i) for i in range(8)])
        UsdGeom.Subset.CreateGeomSubset(
            mesh, "top", UsdGeom.Tokens.face, [1], "materialBind"
        )
        stage.GetRootLayer().Save()
        wrapper = Path(directory, "cube.usda")
        layer = Sdf.Layer.CreateNew(str(wrapper))
        layer.subLayerPaths.append("./cube.usd")
        layer.Save()
        return wrapper, flat, points, faces

    def test_face_varying_normals_become_vertex_normals(self):
        from bk_houdini.usd_normals import add_vertex_normals

        with tempfile.TemporaryDirectory() as directory:
            wrapper, flat, points, faces = self._cube(directory)

            layer = add_vertex_normals(wrapper)

            self.assertEqual(layer.name, "cube.vertex_normals.usdc")
            self.assertIsNone(add_vertex_normals(wrapper))
            stage = Usd.Stage.Open(str(wrapper))
            mesh = UsdGeom.Mesh(stage.GetPrimAtPath("/root/cube"))
            self.assertEqual(mesh.GetNormalsInterpolation(), UsdGeom.Tokens.vertex)
            new_points = mesh.GetPointsAttr().Get()
            indices = mesh.GetFaceVertexIndicesAttr().Get()
            normals = mesh.GetNormalsAttr().Get()
            self.assertEqual(len(new_points), 24)
            old_indices = [i for face in faces for i in face]
            weights = UsdGeom.PrimvarsAPI(mesh).GetPrimvar("weight").Get()
            for corner, index in enumerate(indices):
                self.assertEqual(tuple(new_points[index]), points[old_indices[corner]])
                self.assertEqual(weights[index], float(old_indices[corner]))
                for a, b in zip(normals[index], flat[corner]):
                    self.assertAlmostEqual(a, b, places=5)
            self.assertTrue(stage.GetPrimAtPath("/root/cube/top").IsValid())
            Sdf.Layer.Find(str(wrapper)).Reload()


class ClientShutdownTests(unittest.TestCase):
    def test_client_is_told_when_houdini_exits_without_about_to_quit(self):
        from bk_houdini import client

        with patch.object(client.atexit, "register") as register:
            bridge = client.ClientBridge(QApplication.instance())
        bridge.worker.port = 1234
        with patch.object(client, "_request") as request:
            register.call_args.args[0]()
        self.assertTrue(bridge.thread.isFinished())
        self.assertEqual(request.call_args.args[2], "/addons/unsubscribe")
        self.assertEqual(request.call_args.args[3]["app_id"], client.os.getpid())


class ViewportMaterialTests(unittest.TestCase):
    """Meshes above the viewport's limit show a UsdPreviewSurface there."""

    def setUp(self):
        from bk_houdini import usd_viewport

        self.viewport = usd_viewport
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        limit = patch.object(usd_viewport, "MAX_VALUES", 20)
        limit.start()
        self.addCleanup(limit.stop)

    def _material(self, stage, path, preview=True):
        material = UsdShade.Material.Define(stage, path)
        shaders = {"mtlx": "ND_standard_surface_surfaceshader"}
        if preview:
            shaders[""] = "UsdPreviewSurface"
        for context, shader_id in shaders.items():
            shader = UsdShade.Shader.Define(stage, f"{path}/{context or 'preview'}")
            shader.CreateIdAttr(shader_id)
            if shader_id == "UsdPreviewSurface":
                height = UsdShade.Shader.Define(stage, f"{path}/height")
                shader.CreateInput(
                    "displacement", Sdf.ValueTypeNames.Float
                ).ConnectToSource(height.ConnectableAPI(), "r")
            material.CreateSurfaceOutput(context).ConnectToSource(
                shader.ConnectableAPI(), "surface"
            )
        return material

    def _mesh(self, stage, path, points, interpolation="vertex"):
        mesh = UsdGeom.Mesh.Define(stage, path)
        mesh.CreatePointsAttr([(i, i % 2, 0) for i in range(points)])
        indices = [i + corner for i in range(points - 2) for corner in range(3)]
        mesh.CreateFaceVertexCountsAttr([3] * (points - 2))
        mesh.CreateFaceVertexIndicesAttr(indices)
        count = points if interpolation == "vertex" else len(indices)
        UsdGeom.PrimvarsAPI(mesh).CreatePrimvar(
            "st", Sdf.ValueTypeNames.TexCoord2fArray, interpolation
        ).Set([(0, 0)] * count)
        return mesh

    def _export(self, fill):
        """Save a stage the way exports are laid out: geometry plus a wrapper."""
        stage = Usd.Stage.CreateNew(str(self.directory / "a.usd"))
        stage.SetDefaultPrim(UsdGeom.Xform.Define(stage, "/root").GetPrim())
        fill(stage)
        stage.GetRootLayer().Save()
        wrapper = self.directory / "a.usda"
        layer = Sdf.Layer.CreateNew(str(wrapper))
        layer.subLayerPaths.append("./a.usd")
        layer.defaultPrim = "root"
        layer.Save()
        return wrapper

    def _bound(self, prim):
        return [
            UsdShade.MaterialBindingAPI(prim).ComputeBoundMaterial(purpose)[0]
            for purpose in ("preview", "full")
        ]

    def test_only_large_meshes_need_a_viewport_material(self):
        stage = Usd.Stage.CreateInMemory()
        for points, interpolation, expected in (
            (20, "vertex", False),
            (21, "vertex", True),
            (8, "faceVarying", False),  # 18 corners
            (9, "faceVarying", True),  # 21 corners
        ):
            with self.subTest(points=points, interpolation=interpolation):
                mesh = self._mesh(stage, f"/m{points}", points, interpolation)
                self.assertEqual(self.viewport.is_too_large(mesh.GetPrim()), expected)
        self.assertFalse(self.viewport.is_too_large(stage.GetPseudoRoot()))

    def test_large_meshes_are_shown_without_materialx(self):
        def fill(stage):
            material = self._material(stage, "/root/mat")
            part = self._material(stage, "/root/part")
            no_preview = self._material(stage, "/root/only_mtlx", preview=False)
            for name, points in (("small", 5), ("large", 30), ("other", 30)):
                mesh = self._mesh(stage, "/root/" + name, points)
                binding = UsdShade.MaterialBindingAPI.Apply(mesh.GetPrim())
                binding.Bind(no_preview if name == "other" else material)
                if name == "large":
                    subset = binding.CreateMaterialBindSubset("top", [0, 1])
                    UsdShade.MaterialBindingAPI.Apply(subset.GetPrim()).Bind(part)

        wrapper = self._export(fill)
        layer = self.viewport.add_viewport_materials(wrapper)
        self.assertEqual(layer.name, "a.viewport_materials.usda")
        self.assertIsNone(self.viewport.add_viewport_materials(wrapper))

        stage = Usd.Stage.CreateInMemory()
        stage.DefinePrim("/Blendkit/a").GetReferences().AddReference(str(wrapper))
        root = "/Blendkit/a/"
        for path, full in (("large", "mat"), ("large/top", "part")):
            shown, rendered = self._bound(stage.GetPrimAtPath(root + path))
            self.assertEqual(str(rendered.GetPath()), root + full)
            self.assertTrue(rendered.GetSurfaceOutput("mtlx").HasConnectedSource())
            self.assertEqual(str(shown.GetPath()), f"{root}{full}_viewport")
            self.assertFalse(shown.GetSurfaceOutput("mtlx").HasConnectedSource())
            source = shown.ComputeSurfaceSource()[0]
            self.assertEqual(source.GetIdAttr().Get(), "UsdPreviewSurface")
            displacement = source.GetInput("displacement")
            self.assertFalse(displacement.HasConnectedSource())
            self.assertEqual(displacement.Get(), 0)
            original = rendered.ComputeSurfaceSource()[0].GetInput("displacement")
            self.assertTrue(original.HasConnectedSource())
        for path in ("small", "other"):
            shown, rendered = self._bound(stage.GetPrimAtPath(root + path))
            self.assertEqual(shown.GetPath(), rendered.GetPath())
        mesh = UsdGeom.Mesh(stage.GetPrimAtPath(root + "large"))
        self.assertEqual(len(mesh.GetPointsAttr().Get()), 30)

    def test_exports_without_large_meshes_are_left_alone(self):
        wrapper = self._export(lambda stage: self._mesh(stage, "/root/m", 5))
        before = wrapper.read_bytes()
        self.assertIsNone(self.viewport.add_viewport_materials(wrapper))
        self.assertEqual(wrapper.read_bytes(), before)

    @needs_houdini
    def test_material_assigned_to_a_large_mesh_is_shown(self):
        from bk_houdini.import_usd import place_usd

        scene = self.directory / "scene.usda"
        stage = Usd.Stage.CreateNew(str(scene))
        for name, points in (("small", 5), ("large", 30)):
            self._mesh(stage, "/" + name, points)
        stage.GetRootLayer().Save()
        wrapper = self._export(lambda stage: self._material(stage, "/root/mat"))
        lop = hou.node("/stage").createNode("lopnet")
        self.addCleanup(lop.destroy)
        for name in ("small", "large"):
            with self.subTest(name=name):
                source = lop.createNode("sublayer")
                source.parm("filepath1").set(str(scene))
                source.setDisplayFlag(True)
                result = place_usd(wrapper, lop, material_target="/" + name)
                shown, full = self._bound(result.stage().GetPrimAtPath("/" + name))
                self.assertTrue(full.GetSurfaceOutput("mtlx").HasConnectedSource())
                self.assertEqual(
                    shown.GetSurfaceOutput("mtlx").HasConnectedSource(),
                    name == "small",
                )
                self.assertEqual(
                    shown.GetSurfaceOutput()
                    .GetConnectedSources()[0][0]
                    .source.GetPrim()
                    .GetName(),
                    "preview",
                )


class ObjMaterialTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "material.usda"
        self.obj = hou.node("/obj").createNode("geo", run_init_scripts=False)
        self.addCleanup(lambda: self.obj.destroy())
        self.source = self.obj.createNode("grid")
        self.source.setDisplayFlag(True)
        self.source.setRenderFlag(True)
        self.stage = Usd.Stage.CreateNew(str(self.path))
        self.material = UsdShade.Material.Define(self.stage, "/Material")
        self.shader = UsdShade.Shader.Define(self.stage, "/Material/Surface")
        self.shader.CreateIdAttr("UsdPreviewSurface")
        self.material.CreateSurfaceOutput().ConnectToSource(
            self.shader.ConnectableAPI(), "surface"
        )

    def save(self):
        self.stage.GetRootLayer().Save()

    def original_model(self):
        from bk_houdini.import_usd import place_obj_usd

        root = UsdGeom.Xform.Define(self.stage, "/Model")
        self.stage.SetDefaultPrim(root.GetPrim())
        UsdGeom.SetStageUpAxis(self.stage, UsdGeom.Tokens.y)
        UsdGeom.SetStageMetersPerUnit(self.stage, 1)
        mesh = UsdGeom.Mesh.Define(self.stage, "/Model/Mesh")
        mesh.CreatePointsAttr(
            [
                (x + corner_x, corner_y, 0)
                for x in (-3, -1, 1, 3)
                for corner_x, corner_y in ((-0.8, -1), (0.8, -1), (0.8, 1), (-0.8, 1))
            ]
        )
        mesh.CreateFaceVertexCountsAttr([4] * 4)
        mesh.CreateFaceVertexIndicesAttr(list(range(16)))
        mesh.CreateSubdivisionSchemeAttr("none")
        binding = UsdShade.MaterialBindingAPI.Apply(mesh.GetPrim())
        self.original_colors = {"/Red": (1, 0, 0), "/Green": (0, 1, 0)}
        for index, path in enumerate(("/Red", "/Green", "/Unsupported")):
            material = UsdShade.Material.Define(self.stage, path)
            if path in self.original_colors:
                shader = UsdShade.Shader.Define(self.stage, path + "/Surface")
                shader.CreateIdAttr("UsdPreviewSurface")
                shader.CreateInput("diffuseColor", Sdf.ValueTypeNames.Color3f).Set(
                    self.original_colors[path]
                )
                material.CreateSurfaceOutput().ConnectToSource(
                    shader.ConnectableAPI(), "surface"
                )
            subset = binding.CreateMaterialBindSubset("Part" + str(index), [index])
            UsdShade.MaterialBindingAPI.Apply(subset.GetPrim()).Bind(material)
        self.save()
        obj = place_obj_usd(
            str(self.path),
            asset={
                "name": "Original Parts",
                "id": "model-version",
                "assetType": "model",
            },
            restore_materials=False,
        )
        self.addCleanup(obj.destroy)
        return obj

    @needs_houdini
    def test_obj_import_defaults_to_original_materials_and_setting_keeps_packed(self):
        from bk_houdini import obj_material, settings
        from bk_houdini.import_usd import place_obj_usd

        self.app = QApplication.instance() or QApplication([])
        self.original_model()
        prefs_path = self.path.parent / "prefs.json"
        prefs_path.write_text("{}", encoding="utf-8")
        baseline = hou.node("/mat").children()
        ui = Mock()
        with (
            patch.object(settings, "_path", return_value=prefs_path),
            patch.object(hou, "ui", ui, create=True),
            patch.object(hou, "isUIAvailable", return_value=True),
        ):
            obj = place_obj_usd(str(self.path))
            self.addCleanup(obj.destroy)
            for node in set(hou.node("/mat").children()) - set(baseline):
                self.addCleanup(node.destroy)
            self.assertFalse(obj_material.requires_unpack(obj))
            for prim in obj.displayNode().geometry().prims():
                original = prim.stringAttribValue("usdmaterialpath")
                assigned = prim.stringAttribValue("shop_materialpath")
                if original in self.original_colors:
                    shader = hou.node(assigned)
                    self.assertEqual(
                        shader.parmTuple("basecolor").eval(),
                        self.original_colors[original],
                    )
                else:
                    self.assertEqual(assigned, "")
            ui.displayMessage.assert_not_called()
            self.assertIn("2 restored, 1 unsupported", obj.comment())
            self.assertIn("/Unsupported", obj.userData("blendkit.obj_material_report"))
            dialog = settings.SettingsDialog()
            self.addCleanup(dialog.deleteLater)
            self.assertTrue(dialog.obj_unpack_original_materials.isChecked())
            dialog.obj_unpack_original_materials.setChecked(False)
            dialog._save()
            self.assertFalse(settings.load().obj_unpack_original_materials)
            packed = place_obj_usd(str(self.path))
            self.addCleanup(packed.destroy)
            self.assertTrue(obj_material.requires_unpack(packed))
            self.assertEqual(packed.displayNode().type().name(), "xform")

    @needs_houdini
    def test_default_obj_unpack_handles_unbound_and_all_unsupported_materials(self):
        from bk_houdini import obj_material, settings
        from bk_houdini.import_usd import place_obj_usd

        self.original_model()
        for path in self.original_colors:
            UsdShade.Material(
                self.stage.GetPrimAtPath(path)
            ).GetSurfaceOutput().DisconnectSource()
        self.save()
        empty_path = self.path.parent / "unbound.usda"
        empty = Usd.Stage.CreateNew(str(empty_path))
        cube = UsdGeom.Cube.Define(empty, "/Cube")
        empty.SetDefaultPrim(cube.GetPrim())
        empty.GetRootLayer().Save()
        baseline = hou.node("/mat").children()
        with patch.object(settings, "load", return_value=settings.Preferences()):
            for path in (self.path, empty_path):
                obj = place_obj_usd(str(path))
                self.addCleanup(obj.destroy)
                self.assertFalse(obj_material.requires_unpack(obj))
                self.assertTrue(obj.displayNode().geometry().prims())
                self.assertEqual(
                    set(
                        obj.displayNode()
                        .geometry()
                        .primStringAttribValues("shop_materialpath")
                    ),
                    {""},
                )
        self.assertEqual(hou.node("/mat").children(), baseline)

    @needs_houdini
    def test_restore_original_subset_bindings_after_override_and_separate_branches(
        self,
    ):
        from bk_houdini import obj_material

        obj = self.original_model()
        obj.parmTuple("t").set((2, 3, 4))
        matrix = obj.worldTransform()
        metadata = obj.userDataDict()
        packed = obj.displayNode()
        self.shader.CreateInput("diffuseColor", Sdf.ValueTypeNames.Color3f).Set(
            (0, 0, 1)
        )
        # This override is a separate material asset, not the multi-material model.
        override_path = self.path.parent / "override.usda"
        layer = Sdf.Layer.CreateNew(str(override_path))
        Sdf.CopySpec(self.stage.GetRootLayer(), "/Material", layer, "/Material")
        layer.Save()
        override = obj_material.assign_material(
            str(override_path), obj, allow_unpack=True
        )
        self.addCleanup(override.destroy)
        display = obj.displayNode()
        render = obj.createNode("null")
        render.setInput(0, display)
        render.setRenderFlag(True)
        before = display.geometry()
        self.assertEqual(
            set(before.primStringAttribValues("usdmaterialpath")),
            {"/Red", "/Green", "/Unsupported", ""},
        )
        result, unsupported = obj_material.restore_original_materials(obj)
        for node in result.values():
            self.addCleanup(node.destroy)
        self.assertEqual(set(result), set(self.original_colors))
        self.assertEqual(set(unsupported), {"/Unsupported"})
        self.assertIn("no USD Preview", unsupported["/Unsupported"])
        for branch, old_source in (
            (obj.displayNode(), display),
            (obj.renderNode(), render),
        ):
            self.assertEqual(branch.inputs()[0].inputs(), (old_source,))
            geometry = branch.geometry()
            self.assertEqual(len(geometry.prims()), 4)
            for prim in geometry.prims():
                original = prim.stringAttribValue("usdmaterialpath")
                expected = (
                    result[original].path()
                    if original in result
                    else override.path()
                    if original
                    else ""
                )
                self.assertEqual(prim.stringAttribValue("shop_materialpath"), expected)
        self.assertNotEqual(obj.displayNode(), obj.renderNode())
        self.assertEqual(obj.parm("shop_materialpath").eval(), "")
        self.assertEqual(obj.userDataDict(), metadata)
        self.assertEqual(obj.worldTransform(), matrix)
        self.assertTrue(packed.geometry().prims())
        for path, node in result.items():
            self.assertEqual(
                node.parmTuple("basecolor").eval(), self.original_colors[path]
            )
            self.assertEqual(node.userData("blendkit.usd_material_path"), path)

    @needs_houdini
    def test_original_restore_consent_provenance_and_rollback(self):
        from bk_houdini import obj_material

        obj = self.original_model()
        source = obj.displayNode()
        children, shaders = obj.children(), hou.node("/mat").children()
        with self.assertRaisesRegex(ValueError, "Confirm Unpack"):
            obj_material.restore_original_materials(obj)
        self.assertEqual(obj.children(), children)
        original = obj.parm("shop_materialpath")
        original.setExpression('"/mat/old_material"', hou.exprLanguage.Hscript)
        keys = original.keyframes()
        setter = hou.Parm.set
        failed = False

        def fail_assignment(parm, *args, **kwargs):
            nonlocal failed
            if parm.path() == original.path() and not failed:
                failed = True
                raise hou.PermissionError("Assignment became locked")
            return setter(parm, *args, **kwargs)

        with (
            patch.object(hou.Parm, "set", fail_assignment),
            self.assertRaisesRegex(hou.PermissionError, "became locked"),
        ):
            obj_material.restore_original_materials(obj, allow_unpack=True)
        self.assertEqual(obj.children(), children)
        self.assertEqual(hou.node("/mat").children(), shaders)
        self.assertEqual(original.keyframes(), keys)
        self.assertEqual(obj.displayNode(), source)
        self.assertEqual(obj.renderNode(), source)
        grid = obj.createNode("grid")
        grid.setDisplayFlag(True)
        grid.setRenderFlag(True)
        with self.assertRaisesRegex(ValueError, "provenance"):
            obj_material.restore_original_materials(obj)
        self.assertEqual(hou.node("/mat").children(), shaders)
        obj.setUserData("blendkit.source_usd", str(self.path.parent / "missing.usda"))
        with self.assertRaisesRegex(FileNotFoundError, "Original USD"):
            obj_material.restore_original_materials(obj)

    @needs_houdini
    def test_original_restore_preserves_obj_fallback_only_on_unsupported_parts(self):
        from bk_houdini import obj_material

        obj = self.original_model()
        unpack = obj.createNode("unpack")
        unpack.setInput(0, obj.displayNode())
        unpack.parm("limit_iterations").set(False)
        unpack.setDisplayFlag(True)
        unpack.setRenderFlag(True)
        fallback = hou.node("/mat").createNode("principledshader::2.0")
        self.addCleanup(fallback.destroy)
        obj.parm("shop_materialpath").set(fallback.path())
        result, unsupported = obj_material.restore_original_materials(obj)
        for node in result.values():
            self.addCleanup(node.destroy)
        self.assertEqual(set(unsupported), {"/Unsupported"})
        for prim in obj.displayNode().geometry().prims():
            original = prim.stringAttribValue("usdmaterialpath")
            expected = (
                result[original].path()
                if original in result
                else fallback.path()
                if original
                else ""
            )
            self.assertEqual(prim.stringAttribValue("shop_materialpath"), expected)
        self.assertEqual(obj.parm("shop_materialpath").eval(), "")

    @needs_houdini
    def test_original_restore_all_unsupported_and_selected_action_cancel_report(self):
        from bk_houdini import obj_material

        obj = self.original_model()
        ui = Mock()
        ui.displayMessage.return_value = 1
        children, shaders = obj.children(), hou.node("/mat").children()
        with (
            patch.object(hou, "ui", ui, create=True),
            patch.object(hou, "selectedNodes", return_value=(obj,)),
        ):
            obj_material.restore_selected_original_materials()
        self.assertEqual(obj.children(), children)
        self.assertEqual(hou.node("/mat").children(), shaders)
        ui.displayMessage.assert_called_once()
        with (
            patch.object(hou, "ui", ui, create=True),
            patch.object(hou, "selectedNodes", return_value=(obj,)),
            patch.object(obj_material, "restore_original_materials") as restore,
            patch.object(hou, "isUIAvailable", return_value=True),
        ):
            ui.reset_mock()
            ui.displayMessage.return_value = 0
            restore.return_value = ({"/Red": Mock()}, {"/Unsupported": "No fallback"})
            obj_material.restore_selected_original_materials()
            restore.assert_called_once_with(
                obj, expected_session_id=obj.sessionId(), allow_unpack=True
            )
            ui.displayMessage.assert_called_once()
            self.assertEqual(
                ui.displayMessage.call_args.kwargs["buttons"],
                ("Unpack and Restore", "Cancel"),
            )
            self.assertIn("kept their", obj.userData("blendkit.obj_material_report"))
            self.assertIn("1 restored, 1 unsupported", obj.comment())
        for path in self.original_colors:
            UsdShade.Material(
                self.stage.GetPrimAtPath(path)
            ).GetSurfaceOutput().DisconnectSource()
        self.save()
        with self.assertRaisesRegex(ValueError, "No original materials"):
            obj_material.restore_original_materials(obj, allow_unpack=True)
        self.assertEqual(obj.children(), children)
        self.assertEqual(hou.node("/mat").children(), shaders)

    @needs_houdini
    def test_material_report_is_non_modal_persistent_and_replaces_stale_notes(self):
        from bk_houdini import obj_material

        self.obj.setComment("Original model name\nUser note")
        original = self.obj.comment()
        ui = Mock()
        with (
            patch.object(hou, "ui", ui, create=True),
            patch.object(hou, "isUIAvailable", return_value=True),
            self.assertLogs(obj_material.log, level="WARNING") as logs,
        ):
            obj_material.report_unsupported_materials(
                self.obj, {"/Red": Mock()}, {"/Glass": "No fallback"}
            )
            obj_material.report_unsupported_materials(
                self.obj,
                {"/Red": Mock(), "/Green": Mock()},
                {"/Metal": "Unsupported UV"},
            )
        ui.displayMessage.assert_not_called()
        self.assertIn(self.obj.path(), logs.output[-1])
        self.assertIn("/Metal: Unsupported UV", logs.output[-1])
        self.assertTrue(self.obj.comment().startswith(original))
        self.assertEqual(self.obj.comment().count("OBJ materials:"), 1)
        self.assertNotIn("/Glass", self.obj.userData("blendkit.obj_material_report"))
        saved = str(self.path.parent / "reported.cpio")
        self.obj.parent().saveItemsToFile((self.obj,), saved)
        subnet = hou.node("/obj").createNode("subnet")
        self.addCleanup(subnet.destroy)
        subnet.loadItemsFromFile(saved)
        reloaded = subnet.node(self.obj.name())
        self.assertEqual(reloaded.comment(), self.obj.comment())
        self.assertEqual(
            reloaded.userData("blendkit.obj_material_report"),
            self.obj.userData("blendkit.obj_material_report"),
        )
        obj_material.report_unsupported_materials(self.obj, {"/Red": Mock()}, {})
        self.assertEqual(self.obj.comment(), original)
        self.assertIsNone(self.obj.userData("blendkit.obj_material_report"))
        self.assertIsNone(self.obj.userData("blendkit.obj_material_summary"))

    @needs_houdini
    def test_native_shader_textures_channels_interfaces_and_model_identity(self):
        from bk_houdini import obj_material

        image_path = self.path.parent / "texture.png"
        image = QImage(2, 2, QImage.Format_RGB32)
        image.fill(QColor(80, 120, 200))
        self.assertTrue(image.save(str(image_path)))
        uv = self.obj.createNode("uvproject")
        uv.setInput(0, self.source)
        uv.setDisplayFlag(True)
        uv.setRenderFlag(True)
        self.obj.setUserData("blendkit.asset_id", "original-model")
        self.obj.parmTuple("t").set((2, 3, 4))
        matrix = self.obj.worldTransform()
        reader = UsdShade.Shader.Define(self.stage, "/Material/UV")
        reader.CreateIdAttr("UsdPrimvarReader_float2")
        self.material.CreateInput("uvName", Sdf.ValueTypeNames.Token).Set("st")
        reader.CreateInput("varname", Sdf.ValueTypeNames.Token).ConnectToSource(
            self.material.ConnectableAPI(), "uvName", UsdShade.AttributeType.Input
        )
        transform = UsdShade.Shader.Define(self.stage, "/Material/Transform")
        transform.CreateIdAttr("UsdTransform2d")
        transform.CreateInput("in", Sdf.ValueTypeNames.Float2).ConnectToSource(
            reader.ConnectableAPI(), "result"
        )
        transform.CreateInput("scale", Sdf.ValueTypeNames.Float2).Set((2, 3))
        UsdGeom.SetStageMetersPerUnit(self.stage, 0.01)
        for name in ("Color", "Normal", "Height"):
            texture = UsdShade.Shader.Define(self.stage, "/Material/" + name)
            texture.CreateIdAttr("UsdUVTexture")
            texture.CreateInput("file", Sdf.ValueTypeNames.Asset).Set(
                Sdf.AssetPath("texture.png")
            )
            texture.CreateInput("st", Sdf.ValueTypeNames.Float2).ConnectToSource(
                transform.ConnectableAPI(), "result"
            )
            texture.CreateInput("sourceColorSpace", Sdf.ValueTypeNames.Token).Set("raw")
            if name == "Normal":
                texture.CreateInput("scale", Sdf.ValueTypeNames.Float4).Set(
                    (2, 2, 2, 2)
                )
                texture.CreateInput("bias", Sdf.ValueTypeNames.Float4).Set(
                    (-1, -1, -1, -1)
                )
                self.shader.CreateInput(
                    "normal", Sdf.ValueTypeNames.Normal3f
                ).ConnectToSource(texture.ConnectableAPI(), "rgb")
            elif name == "Height":
                texture.CreateInput("scale", Sdf.ValueTypeNames.Float4).Set(
                    (1, 50, 1, 1)
                )
                texture.CreateInput("bias", Sdf.ValueTypeNames.Float4).Set(
                    (0, -10, 0, 0)
                )
                self.shader.CreateInput(
                    "displacement", Sdf.ValueTypeNames.Float
                ).ConnectToSource(texture.ConnectableAPI(), "g")
            else:
                self.shader.CreateInput(
                    "diffuseColor", Sdf.ValueTypeNames.Color3f
                ).ConnectToSource(texture.ConnectableAPI(), "rgb")
                self.shader.CreateInput(
                    "roughness", Sdf.ValueTypeNames.Float
                ).ConnectToSource(texture.ConnectableAPI(), "g")
                self.shader.CreateInput(
                    "opacity", Sdf.ValueTypeNames.Float
                ).ConnectToSource(texture.ConnectableAPI(), "a")
        cube = UsdGeom.Cube.Define(self.stage, "/Preview")
        UsdShade.MaterialBindingAPI.Apply(cube.GetPrim()).Bind(self.material)
        UsdShade.Material.Define(self.stage, "/UnusedMaterial")
        self.save()
        result = obj_material.assign_material(
            str(self.path),
            self.obj,
            asset={"name": "Blue Texture", "assetType": "material"},
        )
        self.addCleanup(result.destroy)
        self.assertEqual(result.type().name(), "principledshader::2.0")
        self.assertEqual(result.parm("basecolor_texture").eval(), str(image_path))
        self.assertEqual(result.parm("rough_monoChannel").eval(), 2)
        self.assertTrue(result.parm("basecolor_useTextureAlpha").eval())
        self.assertEqual(result.parmTuple("uvscale").eval(), (2, 3))
        self.assertEqual(result.parm("baseNormal_texture").eval(), str(image_path))
        self.assertTrue(result.parm("dispTex_enable").eval())
        self.assertEqual(result.parm("dispTex_channel").eval(), 2)
        self.assertAlmostEqual(result.parm("dispTex_scale").eval(), 0.5)
        self.assertAlmostEqual(result.parm("dispTex_offset").eval(), -0.2)
        self.assertEqual(self.obj.userData("blendkit.asset_id"), "original-model")
        self.assertEqual(self.obj.worldTransform(), matrix)
        assignment = self.obj.displayNode()
        self.assertEqual(assignment.inputs(), (uv,))
        self.assertEqual(self.obj.renderNode(), assignment)
        self.assertEqual(
            set(assignment.geometry().primStringAttribValues("shop_materialpath")),
            {result.path()},
        )
        self.assertEqual(
            assignment.geometry().intrinsicValue("primitivecount"),
            uv.geometry().intrinsicValue("primitivecount"),
        )

    @needs_houdini
    def test_errors_preserve_assignment_flags_and_leave_no_orphans(self):
        from bk_houdini import obj_material

        original = self.obj.parm("shop_materialpath")
        original.set("/mat/existing_material")
        baseline = hou.node("/mat").children()
        children = self.obj.children()
        unsupported = UsdShade.Shader.Define(self.stage, "/Material/Unsupported")
        unsupported.CreateIdAttr("UnsupportedShader")
        self.shader.CreateInput(
            "diffuseColor", Sdf.ValueTypeNames.Color3f
        ).ConnectToSource(unsupported.ConnectableAPI(), "rgb")
        self.save()
        with self.assertRaisesRegex(ValueError, "Unsupported OBJ shader"):
            obj_material.assign_material(str(self.path), self.obj)
        unsupported.CreateIdAttr("UsdUVTexture")
        unsupported.CreateInput("file", Sdf.ValueTypeNames.Asset).Set(
            Sdf.AssetPath("missing.png")
        )
        self.save()
        with self.assertRaisesRegex(FileNotFoundError, "texture not found"):
            obj_material.assign_material(str(self.path), self.obj)
        image = QImage(1, 1, QImage.Format_RGB32)
        image.fill(QColor("blue"))
        self.assertTrue(image.save(str(self.path.parent / "valid.png")))
        unsupported.GetInput("file").Set(Sdf.AssetPath("valid.png"))
        reader = UsdShade.Shader.Define(self.stage, "/Material/UV")
        reader.CreateIdAttr("UsdPrimvarReader_float2")
        unsupported.CreateInput("st", Sdf.ValueTypeNames.Float2).ConnectToSource(
            reader.ConnectableAPI(), "result"
        )
        a = self.material.CreateInput("a", Sdf.ValueTypeNames.Token)
        b = self.material.CreateInput("b", Sdf.ValueTypeNames.Token)
        a.ConnectToSource(
            self.material.ConnectableAPI(), "b", UsdShade.AttributeType.Input
        )
        b.ConnectToSource(
            self.material.ConnectableAPI(), "a", UsdShade.AttributeType.Input
        )
        reader.CreateInput("varname", Sdf.ValueTypeNames.Token).ConnectToSource(
            self.material.ConnectableAPI(), "a", UsdShade.AttributeType.Input
        )
        self.save()
        with self.assertRaisesRegex(ValueError, "Cyclic material connection"):
            obj_material.assign_material(str(self.path), self.obj)
        UsdShade.Material.Define(self.stage, "/Ambiguous")
        self.save()
        with self.assertRaisesRegex(ValueError, "found 2"):
            obj_material.assign_material(str(self.path), self.obj)
        self.stage.RemovePrim("/Ambiguous")
        self.assertEqual(hou.node("/mat").children(), baseline)
        self.assertEqual(self.obj.children(), children)
        self.assertEqual(original.eval(), "/mat/existing_material")
        self.assertEqual(self.obj.displayNode(), self.source)
        self.assertEqual(self.obj.renderNode(), self.source)
        self.shader.GetInput("diffuseColor").DisconnectSource()
        self.shader.GetInput("diffuseColor").Set((0.1, 0.2, 0.3))
        self.save()
        original.setExpression('"/mat/existing_material"', hou.exprLanguage.Hscript)
        keys = original.keyframes()
        setter = hou.Parm.set
        failed = False

        def fail_assignment(parm, *args, **kwargs):
            nonlocal failed
            if parm.path() == original.path() and not failed:
                failed = True
                raise hou.PermissionError("Assignment became locked")
            return setter(parm, *args, **kwargs)

        with (
            patch.object(hou.Parm, "set", fail_assignment),
            self.assertRaisesRegex(hou.PermissionError, "became locked"),
        ):
            obj_material.assign_material(str(self.path), self.obj)
        self.assertEqual(original.keyframes(), keys)
        self.assertEqual(hou.node("/mat").children(), baseline)
        self.assertEqual(self.obj.children(), children)
        self.assertEqual(self.obj.displayNode(), self.source)
        self.assertEqual(self.obj.renderNode(), self.source)

    @needs_houdini
    def test_packed_consent_separate_render_branch_and_replaced_target(self):
        from bk_houdini import obj_material

        cube = UsdGeom.Cube.Define(self.stage, "/Cube")
        UsdShade.MaterialBindingAPI.Apply(cube.GetPrim()).Bind(self.material)
        self.shader.CreateInput("diffuseColor", Sdf.ValueTypeNames.Color3f).Set(
            (0, 1, 0)
        )
        self.save()
        usd = self.obj.createNode("usdimport")
        usd.parm("filepath1").set(str(self.path))
        usd.setDisplayFlag(True)
        self.source.setRenderFlag(True)
        self.assertTrue(obj_material.requires_unpack(self.obj))
        baseline = self.obj.children()
        with self.assertRaisesRegex(ValueError, "Confirm Unpack"):
            obj_material.assign_material(str(self.path), self.obj)
        self.assertEqual(self.obj.children(), baseline)
        result = obj_material.assign_material(
            str(self.path), self.obj, allow_unpack=True
        )
        self.addCleanup(result.destroy)
        display = self.obj.displayNode()
        render = self.obj.renderNode()
        self.assertEqual(display.inputs()[0].type().name(), "unpack")
        self.assertEqual(display.inputs()[0].inputs(), (usd,))
        self.assertEqual(render.inputs(), (self.source,))
        self.assertNotEqual(display, render)
        self.assertFalse(obj_material.requires_unpack(self.obj))
        self.assertTrue(usd.geometry().prims())
        old_id = self.obj.sessionId()
        path, name = self.obj.path(), self.obj.name()
        self.obj.destroy()
        self.obj = hou.node("/obj").createNode("geo", name, run_init_scripts=False)
        self.obj.createNode("box")
        self.assertEqual(self.obj.path(), path)
        with self.assertRaisesRegex(ValueError, "no longer exists"):
            obj_material.assign_material(
                str(self.path), self.obj, expected_session_id=old_id
            )
        self.obj.parm("shop_materialpath").lock(True)
        with self.assertRaisesRegex(ValueError, "not editable"):
            obj_material.assign_material(str(self.path), self.obj)

    @needs_houdini
    def test_material_hover_consent_download_and_completion_routing(self):
        from bk_houdini import placement

        cube = UsdGeom.Cube.Define(self.stage, "/Cube")
        UsdShade.MaterialBindingAPI.Apply(cube.GetPrim()).Bind(self.material)
        self.save()
        usd = self.obj.createNode("usdimport")
        usd.parm("filepath1").set(str(self.path))
        usd.setDisplayFlag(True)
        usd.setRenderFlag(True)
        session = Mock(
            is_material=True,
            is_solaris=False,
            closed=False,
            closing=False,
            dropped=False,
            drop_pending=False,
            dragging=False,
            cursor_set=False,
            material_unpack_allowed=False,
        )
        session.asset = {"name": "Material", "assetType": "material"}
        viewport = Mock()
        viewport.queryNodeAtPixel.return_value = None
        placement.Session._update_obj_surface(session, viewport, 10, 20)
        self.assertFalse(session.valid)
        self.assertEqual(session.material_target, "")
        viewport.queryNodeAtPixel.return_value = self.obj
        placement.Session._update_obj_surface(session, viewport, 10, 20)
        self.assertTrue(session.valid)
        self.assertEqual(session.material_target_id, self.obj.sessionId())
        viewport.mapToWorld.assert_not_called()
        viewport.queryWorldPositionAndNormal.assert_not_called()
        ui = Mock()
        ui.displayMessage.return_value = 1
        with patch.object(hou, "ui", ui, create=True):
            self.obj.parm("shop_materialpath").lock(True)
            self.assertFalse(placement.Session.drop(session))
            session.fail.assert_called_once()
            session.job.start.assert_not_called()
            ui.displayMessage.assert_not_called()
            self.obj.parm("shop_materialpath").lock(False)
            self.assertFalse(placement.Session.drop(session))
            session.job.start.assert_not_called()
            self.assertFalse(session.dropped)
            ui.displayMessage.return_value = 0
            self.assertTrue(placement.Session.drop(session))
        session.job.start.assert_called_once()
        self.assertTrue(session.material_unpack_allowed)
        with (
            patch.object(placement.obj_material, "assign_material") as assign,
            patch.object(placement, "place_obj_usd") as geometry,
            patch.object(placement, "place_usd") as solaris,
        ):
            placement.Session._finished(session, str(self.path))
            assign.assert_called_once_with(
                str(self.path),
                self.obj,
                asset=session.asset,
                expected_session_id=self.obj.sessionId(),
                allow_unpack=True,
            )
            geometry.assert_not_called()
            solaris.assert_not_called()
            session.close.assert_called_once()

    def _material_drag_session(self):
        from bk_houdini import placement, settings

        self.app = QApplication.instance() or QApplication([])
        cube = UsdGeom.Cube.Define(self.stage, "/Cube")
        UsdShade.MaterialBindingAPI.Apply(cube.GetPrim()).Bind(self.material)
        self.save()
        usd = self.obj.createNode("usdimport")
        usd.parm("filepath1").set(str(self.path))
        usd.setDisplayFlag(True)
        usd.setRenderFlag(True)
        bridge = QObject()
        bridge.task_updated = Mock()
        bridge.error = Mock()
        bridge.cancel_requested = Mock()
        job = Mock()
        for patcher in (
            patch.object(placement.client, "bridge", return_value=bridge),
            patch.object(placement, "AssetDownload", return_value=job),
            patch.object(placement.hou, "SimpleDrawable"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        viewer = Mock()
        viewer.pwd.return_value = hou.node("/obj")
        viewer.currentState.return_value = placement.OBJ_STATE_NAME
        viewer.qtScreenGeometry.return_value = QRect(0, 0, 100, 100)
        session = placement.Session(
            {"name": "Material", "assetType": "material"},
            viewer,
            settings.Preferences(),
            "blender.exe",
        )
        self.addCleanup(session.close)
        session.valid = True
        session.material_target = self.obj.path()
        session.material_target_id = self.obj.sessionId()
        session.dragging = True
        self.app.installEventFilter(session)
        session.timer.setInterval(1)
        session.timer.start()
        return session, job

    @needs_houdini
    def test_material_confirmation_handles_real_nested_qt_drag_events(self):
        from bk_houdini import placement

        session, job = self._material_drag_session()
        ui = Mock()

        def confirm(*_args, **_kwargs):
            dialog = QDialog()
            button = QPushButton("Unpack and Assign", dialog)
            button.clicked.connect(dialog.accept)
            QTimer.singleShot(0, session._poll_cursor)
            QTimer.singleShot(0, session._check_release)
            QTimer.singleShot(0, lambda: QTest.mouseClick(button, Qt.LeftButton))
            QTimer.singleShot(50, dialog.reject)
            return 0 if dialog.exec() == QDialog.Accepted else 1

        ui.displayMessage.side_effect = confirm
        with (
            patch.object(hou, "ui", ui, create=True),
            patch.object(
                placement, "cursor_position", return_value=(200, 200)
            ) as cursor,
        ):
            self.assertTrue(session.drop())
            cursor.assert_not_called()
        ui.displayMessage.assert_called_once()
        self.assertFalse(session.closed)
        self.assertTrue(session.dropped)
        self.assertTrue(session.material_unpack_allowed)
        self.assertFalse(session.dragging)
        self.assertFalse(session.drop_pending)
        self.assertFalse(session.timer.isActive())
        job.start.assert_called_once()
        job.cancel.assert_not_called()

    @needs_houdini
    def test_closed_session_during_confirmation_never_starts_download(self):
        session, job = self._material_drag_session()
        ui = Mock()

        def confirm(*_args, **_kwargs):
            loop = QEventLoop()
            QTimer.singleShot(0, session.close)
            QTimer.singleShot(20, loop.quit)
            loop.exec()
            return 0

        ui.displayMessage.side_effect = confirm
        with patch.object(hou, "ui", ui, create=True):
            self.assertFalse(session.drop())
        self.assertTrue(session.closed)
        self.assertFalse(session.dropped)
        job.start.assert_not_called()
        job.cancel.assert_called_once()


class BrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_right_click_details_metadata_thumbnail_and_actions_survive_search(self):
        from bk_houdini import browser, settings

        class FakeClient(QObject):
            search_requested = Signal(str, str, str, object, str, str)
            results = Signal(str, object)
            thumbnail = Signal(str, str)
            error = Signal(str, str)

        asset = {
            "id": "version",
            "assetBaseId": "base",
            "name": "Locked <b>Asset</b>",
            "assetType": "model",
            "canDownload": 0,
            "author": {"id": 42, "fullName": "Artist"},
            "description": "<b>Plain description</b>\n" + "More details. " * 200,
            "tags": ["wood", "furniture"],
            "priceExVatFormatted": "$12.00",
            "license": "royalty_free",
            "downloadCount": 0,
            "ratingsAverage": {"quality": 8.5},
            "ratingsCount": {"quality": 12},
        }
        with tempfile.TemporaryDirectory() as directory:
            bridge = FakeClient()
            with (
                patch.object(browser.client, "bridge", return_value=bridge),
                patch.object(
                    settings, "_path", return_value=Path(directory) / "prefs.json"
                ),
            ):
                widget = browser.Browser()
                self.addCleanup(widget.deleteLater)
                widget.resize(800, 600)
                widget.show()
                self.addCleanup(widget.close)
                bridge.results.emit(widget.request_id, {"results": [asset]})
                QTest.qWait(10)
                point = widget.grid.visualItemRect(widget.grid.item(0)).center()
                widget.grid.customContextMenuRequested.emit(point)
                dialog = widget.findChild(browser.AssetDetailDialog)
                self.assertIsNotNone(dialog)
                self.addCleanup(dialog.close)
                self.assertTrue(dialog.isVisible())
                self.assertEqual(dialog.windowModality(), Qt.NonModal)
                self.assertEqual(dialog.fields["Name"].text(), asset["name"])
                self.assertEqual(dialog.fields["Name"].textFormat(), Qt.PlainText)
                self.assertEqual(dialog.author.text(), "by Artist")
                facts = dialog.fields["Facts"].text()
                self.assertIn("$12.00", facts)
                self.assertIn("Royalty Free", facts)
                self.assertNotIn("downloads", facts)
                rating = dialog.fields["Rating"].text()
                self.assertIn("8.5 / 10", rating)
                self.assertIn("(12 ratings)", rating)
                self.assertEqual(
                    dialog.fields["Description"].text(), asset["description"]
                )
                self.assertEqual(dialog.fields["Tags"].text(), "Tags: wood, furniture")
                image_path = Path(directory) / "late.png"
                image = QImage(32, 32, QImage.Format_RGB32)
                image.fill(QColor("green"))
                self.assertTrue(image.save(str(image_path)))
                bridge.thumbnail.emit("version", str(image_path))
                self.assertEqual(
                    dialog.thumbnail.pixmap().toImage().pixelColor(64, 64),
                    QColor("green"),
                )
                widget.grid.clear()
                with (
                    patch.object(widget, "_open_asset") as view,
                    patch.object(widget, "_context_menu") as actions,
                    patch.object(widget, "_search_author") as author,
                ):
                    buttons = {
                        button.text(): button
                        for button in dialog.findChildren(QPushButton)
                    }
                    buttons["View on Blendkit.com"].click()
                    self.assertEqual(view.call_args.args[0].data(Qt.UserRole), asset)
                    buttons["Actions  \u25be"].click()
                    self.assertEqual(
                        actions.call_args.kwargs["item"].data(Qt.UserRole), asset
                    )
                    buttons["by Artist"].click()
                    author.assert_called_once_with(42)
                    self.assertFalse(dialog.isVisible())

    def test_detail_missing_metadata_and_locked_actions_do_not_start_placement(self):
        from bk_houdini import browser, placement

        host = QWidget()
        self.addCleanup(host.deleteLater)
        host.grid = Mock()
        host._place_asset = Mock()
        host._open_asset = Mock()
        item = Mock()
        item.data.return_value = {
            "name": "Locked",
            "assetType": "scene",
            "canDownload": 0,
        }
        host.grid.itemAt.return_value = item
        host.grid.viewport().mapToGlobal.return_value = QPoint()

        class Menu:
            def __init__(self, _parent):
                self.actions = []

            def addAction(self, text):
                action = QAction(text, host)
                self.actions.append(action)
                return action

            def setDefaultAction(self, _action):
                pass

            def addSeparator(self):
                pass

            def exec(self, _position):
                for action in self.actions[:2]:
                    self_case.assertFalse(action.isEnabled())

        self_case = self
        with (
            patch.object(browser, "QMenu", Menu),
            patch.object(placement, "_active", None),
        ):
            browser.Browser._context_menu(host, QPoint(), item=item)
        host._place_asset.assert_not_called()
        dialog = browser.AssetDetailDialog(
            {"name": "Unknown", "ratingsAverage": "invalid"}
        )
        self.addCleanup(dialog.close)
        self.assertEqual(dialog.author.text(), "by unknown author")
        self.assertEqual(dialog.fields["Rating"].text(), "Unavailable (invalid rating)")
        self.assertFalse(dialog.thumbnail.pixmap().isNull())

    def test_browser_material_actions_default_solaris_and_offer_explicit_obj(self):
        from bk_houdini import browser, placement

        host = QWidget()
        self.addCleanup(host.deleteLater)
        host.grid = Mock()
        host.status = Mock()
        host._open_asset = Mock()
        item = Mock()
        item.data.return_value = {"assetType": "material", "name": "Material"}
        host.grid.itemAt.return_value = item
        host.grid.viewport().mapToGlobal.return_value = QPoint()
        host._place_asset = lambda *args, **kwargs: browser.Browser._place_asset(
            host, *args, **kwargs
        )

        case = self

        class Menu:
            def __init__(self, _parent):
                self.actions = []
                self.default = None

            def addAction(self, text):
                action = QAction(text, host)
                self.actions.append(action)
                return action

            def setDefaultAction(self, action):
                self.default = action

            def addSeparator(self):
                pass

            def exec(self, _position):
                solaris, obj = self.actions[:2]
                case.assertEqual(self.default, solaris)
                solaris.trigger()
                obj.trigger()

        with (
            patch.object(browser, "QMenu", Menu),
            patch.object(placement, "_active", None),
            patch.object(placement, "start") as start,
        ):
            browser.Browser._context_menu(host, QPoint())
            browser.Browser._drag_asset(host, item)
            self.assertEqual(
                [
                    (call.kwargs["context"], call.kwargs["source"])
                    for call in start.call_args_list
                ],
                [("solaris", None), ("obj", None), (None, host.grid)],
            )

    def test_preferences_roundtrip_and_reject_invalid_values(self):
        from bk_houdini import settings

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "prefs.json"
            with patch.object(settings, "_path", return_value=path):
                prefs = settings.Preferences(160, directory, True)
                settings.save(prefs)
                self.assertEqual(settings.load(), prefs)
                path.write_text("{}", encoding="utf-8")
                self.assertTrue(settings.load().obj_unpack_original_materials)
                path.write_text(
                    '{"obj_unpack_original_materials": "false"}', encoding="utf-8"
                )
                with self.assertRaises(ValueError):
                    settings.load()
                path.write_text('{"thumbnail_size": 0}', encoding="utf-8")
                with self.assertRaises(ValueError):
                    settings.load()

    def test_search_url_uses_reference_filters_order_and_cursor(self):
        from bk_houdini.client import build_search_url

        options = {
            "order": "-quality",
            "filters": {
                "license": "cc_zero",
                "quality_gte": 6,
                "animated": True,
                "textureResolutionMax_gte": 1024,
                "textureResolutionMax_lte": 4096,
                "files_size_lte": 50 * 1024 * 1024,
                "faceCount_lte": 100000,
                "modelStyle": "REALISTIC",
                "condition": "NEW",
                "designYear_gte": 2000,
                "modifiers": "nodes",
            },
        }

        def tokens(asset_type, query="chair & table", free_first=True):
            url = build_search_url(
                "https://www.blendkit.com",
                query,
                asset_type,
                free_first,
                options=options,
            )
            return parse_qs(urlsplit(url).query)["query"][0].split()

        model = tokens("model")
        for token in (
            "order:-is_free,-quality",
            "license:cc_zero",
            "quality_gte:6",
            "animated:True",
            "files_size_lte:52428800",
            "faceCount_lte:100000",
            "modelStyle:REALISTIC",
            "condition:NEW",
            "designYear_gte:2000",
            "textureResolutionMax_gte:1024",
            "textureResolutionMax_lte:4096",
            "modifiers:nodes",
        ):
            self.assertIn(token, model)
        self.assertIn("&", model)
        material = tokens("material")
        self.assertIn("style:REALISTIC", material)
        self.assertNotIn("modelStyle:REALISTIC", material)
        for token in (
            "faceCount_lte:100000",
            "condition:NEW",
            "animated:True",
            "modifiers:nodes",
            "designYear_gte:2000",
        ):
            self.assertNotIn(token, material)
        scene = tokens("scene")
        self.assertIn("license:cc_zero", scene)
        self.assertNotIn("textureResolutionMax_lte:4096", scene)
        self.assertNotIn("modelStyle:REALISTIC", scene)
        self.assertEqual(
            build_search_url(
                "unused",
                "",
                "model",
                False,
                "https://example.test/next?cursor=abc",
                options,
            ),
            "https://example.test/next?cursor=abc",
        )
        for query, order in (
            ("", "-last_blend_upload,-last_zip_file_upload"),
            ("chair", "_score"),
        ):
            url = build_search_url("https://www.blendkit.com", query, "model", False)
            self.assertIn("order:" + order, parse_qs(urlsplit(url).query)["query"][0])

    def test_worker_passes_selected_search_options_to_client(self):
        from bk_houdini import client

        worker = client._Worker()
        worker.port, worker.api_version = 1234, "v1.13"
        options = {
            "free_first": True,
            "order": "created",
            "filters": {"license": "royalty_free", "quality_gte": 5},
        }
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(worker, "_connect"),
            patch.object(
                client,
                "_request",
                side_effect=[
                    {"shared": {"server": "https://www.blendkit.com"}},
                    {"task_id": "filtered-search"},
                ],
            ) as request,
        ):
            worker.search("request", "chair", "model", options, directory, "")
            body = request.call_args.args[3]
        tokens = parse_qs(urlsplit(body["urlquery"]).query)["query"][0].split()
        self.assertIn("order:-is_free,created", tokens)
        self.assertIn("license:royalty_free", tokens)
        self.assertIn("quality_gte:5", tokens)
        self.assertEqual(worker.pending, {"filtered-search": "request"})

    def test_filters_sort_persist_restart_pagination_and_reject_invalid_ranges(self):
        from bk_houdini import browser, settings

        class FakeClient(QObject):
            search_requested = Signal(str, str, str, object, str, str)
            results = Signal(str, object)
            thumbnail = Signal(str, str)
            error = Signal(str, str)

        with tempfile.TemporaryDirectory() as directory:
            bridge = FakeClient()
            requests = []
            bridge.search_requested.connect(lambda *args: requests.append(args))
            with (
                patch.object(browser.client, "bridge", return_value=bridge),
                patch.object(
                    settings, "_path", return_value=Path(directory) / "prefs.json"
                ),
            ):
                widget = browser.Browser()
                try:
                    old_request = widget.request_id
                    bridge.results.emit(
                        old_request, {"results": [{"name": "Old"}], "next": "old-page"}
                    )
                    widget.order.setCurrentIndex(widget.order.findData("-quality"))
                    self.assertFalse(widget.next_url)
                    self.assertFalse(widget.more.isEnabled())
                    widget.filters.choices["license"].setCurrentIndex(2)
                    widget.filters.quality.setValue(6)
                    enabled, low, high, *_ = widget.filters.ranges["files_size"]
                    low.setValue(10)
                    high.setValue(50)
                    enabled.setChecked(True)
                    QTest.qWait(400)
                    self.assertEqual(len(requests), 2)
                    options = requests[-1][3]
                    self.assertEqual(options["order"], "-quality")
                    self.assertEqual(
                        options["filters"],
                        {
                            "license": "cc_zero",
                            "quality_gte": 6,
                            "files_size_gte": 10 * 1024 * 1024,
                            "files_size_lte": 50 * 1024 * 1024,
                        },
                    )
                    self.assertEqual(requests[-1][-1], "")
                    self.assertEqual(widget.grid.count(), 0)
                    bridge.results.emit(old_request, {"results": [{"name": "Stale"}]})
                    self.assertEqual(widget.grid.count(), 0)
                    bridge.results.emit(
                        widget.request_id,
                        {
                            "results": [{"name": "First"}, {"name": "Second"}],
                            "next": "new-page",
                        },
                    )
                    self.assertEqual(
                        [widget.grid.item(i).text() for i in range(2)],
                        ["First", "Second"],
                    )
                    widget._load_more()
                    self.assertEqual(requests[-1][-1], "new-page")
                    self.assertEqual(requests[-1][3], options)
                    prefs = settings.load()
                    self.assertEqual(prefs.search_order, "-quality")
                    self.assertEqual(prefs.search_filters, options["filters"])
                    low.setValue(60)
                    QTest.qWait(400)
                    self.assertEqual(len(requests), 3)
                    self.assertIn("minimum exceeds maximum", widget.status.text())
                    self.assertEqual(settings.load().search_filters, options["filters"])
                    widget.filters.reset.click()
                    QTest.qWait(400)
                    self.assertEqual(requests[-1][3]["filters"], {})
                    self.assertEqual(requests[-1][3]["order"], "-quality")
                    widget.asset_type.setCurrentIndex(1)
                    self.assertEqual(requests[-1][2], "material")
                    self.assertTrue(widget.filters.animated.isHidden())
                    self.assertFalse(widget.filters.choices["modelStyle"].isHidden())
                    restored = settings.load()
                    restored.search_filters = options["filters"]
                    settings.save(restored)
                    reopened = browser.Browser()
                    try:
                        self.assertEqual(reopened.order.currentData(), "-quality")
                        self.assertEqual(reopened.filters.values(), options["filters"])
                    finally:
                        reopened.close()
                        reopened.deleteLater()
                finally:
                    widget.close()
                    widget.deleteLater()

    def test_client_replays_thumbnail_received_before_search_results(self):
        from bk_houdini import client

        worker = client._Worker()
        worker.port = 1234
        worker.api_version = "v1.13"
        worker.pending["task"] = "request"
        emitted = []
        worker.thumbnail.connect(lambda asset, path: emitted.append((asset, path)))
        reports = [
            [
                {
                    "task_type": "thumbnail_download",
                    "status": "finished",
                    "data": {
                        "assetBaseId": "asset-id",
                        "image_path": "thumbnail.png",
                        "thumbnail_type": "small",
                    },
                }
            ],
            [
                {
                    "task_type": "search",
                    "status": "finished",
                    "task_id": "task",
                    "result": {"results": [{"assetBaseId": "asset-id"}]},
                }
            ],
        ]
        with patch.object(client, "_request", side_effect=reports):
            worker.poll()
            worker.poll()
        self.assertEqual(emitted, [("asset-id", "thumbnail.png")] * 2)

    def test_client_reports_registered_executables_for_placement_preflight(self):
        from bk_houdini import client

        worker = client._Worker()
        worker.port, worker.api_version = 1234, "v1.13"
        snapshots = []
        worker.settings_updated.connect(snapshots.append)
        snapshot = {
            "executables": {"blender": [{"path": "blender.exe", "version": "5.3.0"}]}
        }
        with patch.object(
            client,
            "_request",
            return_value=[
                {"task_type": "settings", "status": "finished", "result": snapshot}
            ],
        ):
            worker.poll()
        self.assertEqual(snapshots, [snapshot])

    def test_blender_configuration_error_offers_settings_before_placement(self):
        from bk_houdini import browser, placement, settings
        from bk_houdini.download import BlenderConfigurationError

        widget, item = Mock(), Mock()
        message = Mock(return_value=0)
        with (
            patch.object(
                placement,
                "start",
                side_effect=BlenderConfigurationError(
                    "Blender 5+ is not configured. Open Blendkit > Settings > Files."
                ),
            ),
            patch.object(hou, "ui", Mock(displayMessage=message), create=True),
            patch.object(settings, "open_settings") as open_settings,
        ):
            browser.Browser._place_asset(widget, item, dragging=True)
        self.assertEqual(
            message.call_args.kwargs["buttons"], ("Open Settings", "Cancel")
        )
        self.assertNotIn("HTTP", message.call_args.args[0])
        open_settings.assert_called_once()

    def test_client_routes_operations_and_reports_poll_failure(self):
        from bk_houdini import client

        worker = client._Worker()
        worker.port, worker.api_version = 1234, "v1.13"
        worker.timer = Mock()
        updates, failures = [], []
        worker.task_updated.connect(lambda *args: updates.append(args))
        worker.error.connect(lambda *args: failures.append(args))
        with patch.object(client, "_request", return_value={"task_id": "download"}):
            worker.submit("request", "/assets/download", {})
        reports = [
            [{"task_id": "download", "status": "running", "progress": 50}],
            [
                {
                    "task_id": "download",
                    "status": "finished",
                    "result": {"file_paths": []},
                }
            ],
        ]
        with patch.object(client, "_request", side_effect=reports):
            worker.poll()
            worker.poll()
        self.assertEqual([request for request, _ in updates], ["request", "request"])
        self.assertFalse(worker.operations)
        worker.pending["search"] = "search-request"
        worker.operations["convert"] = "convert-request"
        with patch.object(client, "_request", side_effect=OSError("disconnected")):
            worker.poll()
        self.assertEqual(
            {request for request, _ in failures},
            {"search-request", "convert-request"},
        )
        self.assertTrue(all("disconnected" in message for _, message in failures))
        self.assertFalse(worker.pending)
        self.assertFalse(worker.operations)
        worker.timer.stop.assert_called_once()

    def test_client_cancellation_removes_only_its_operation(self):
        from bk_houdini import client

        worker = client._Worker()
        worker.port, worker.api_version = 1234, "v1.13"
        worker.operations = {"download": "request", "other": "other-request"}
        with patch.object(client, "_request") as request:
            worker.cancel("request")
        self.assertEqual(worker.operations, {"other": "other-request"})
        self.assertEqual(request.call_args.args[2], "/assets/cancel_download")
        self.assertEqual(request.call_args.args[3]["task_id"], "download")

    def test_requests_carry_token_of_the_client(self):
        from bk_houdini import client

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(
                client.urllib.request,
                "urlopen",
                side_effect=lambda *_, **__: io.BytesIO(b"[]"),
            ) as urlopen,
            patch.object(
                client,
                "token_paths",
                side_effect=lambda port: [
                    str(Path(directory, f"{name}{port}")) for name in "ab"
                ],
            ),
        ):
            for name, token in ((None, None), ("b", "fallback"), ("a", "new")):
                if name:
                    Path(directory, f"{name}1234").write_text(token, encoding="utf-8")
                client._request(1234, "v1.14", "/report", {})
                request = urlopen.call_args.args[0]
                self.assertEqual(request.method, "POST")
                self.assertEqual(
                    request.get_header(client.TOKEN_HEADER.capitalize()), token
                )

    def test_client_preserves_server_error_details(self):
        from bk_houdini import client

        error = urllib.error.HTTPError(
            "http://127.0.0.1/tools/run",
            400,
            "Bad Request",
            {},
            io.BytesIO(b"Blender executable is not configured."),
        )
        with (
            patch.object(client.urllib.request, "urlopen", side_effect=error),
            self.assertRaisesRegex(urllib.error.URLError, "Blender executable"),
        ):
            client._request(1234, "v1.13", "/tools/run", {})

    def test_drag_threshold_and_release_clear_browser_gesture(self):
        from bk_houdini.browser import AssetGrid
        from qtpy.QtWidgets import QListWidgetItem

        grid = AssetGrid()
        item = QListWidgetItem("Asset", grid)
        grid.show()
        self.app.processEvents()
        point = grid.visualItemRect(item).center()
        drags = []
        clicks = []
        grid.drag_requested.connect(drags.append)
        grid.asset_clicked.connect(clicks.append)

        def move(delta):
            target = point + QPoint(delta, 0)
            event = QMouseEvent(
                QEvent.MouseMove,
                QPointF(target),
                QPointF(grid.viewport().mapToGlobal(target)),
                Qt.NoButton,
                Qt.LeftButton,
                Qt.NoModifier,
            )
            QApplication.sendEvent(grid.viewport(), event)

        try:
            QTest.mousePress(grid.viewport(), Qt.LeftButton, pos=point)
            move(1)
            self.assertFalse(drags)
            move(QApplication.startDragDistance() + 1)
            move(QApplication.startDragDistance() + 2)
            self.assertEqual(drags, [item])
            QTest.mouseRelease(grid.viewport(), Qt.LeftButton, pos=point)
            self.assertIsNone(grid.press_item)
            self.assertIsNone(grid.press_position)
            self.assertEqual(clicks, [], "a drag released over the item is no click")
            QTest.mouseClick(grid.viewport(), Qt.LeftButton, pos=point)
            self.assertEqual(clicks, [item])
            for kind in (QEvent.MouseButtonDblClick, QEvent.MouseButtonRelease):
                held = (
                    Qt.NoButton if kind == QEvent.MouseButtonRelease else Qt.LeftButton
                )
                QApplication.sendEvent(
                    grid.viewport(),
                    QMouseEvent(
                        kind,
                        QPointF(point),
                        QPointF(grid.viewport().mapToGlobal(point)),
                        Qt.LeftButton,
                        held,
                        Qt.NoModifier,
                    ),
                )
            self.assertEqual(clicks, [item], "a double-click places only once")
        finally:
            grid.close()
            grid.deleteLater()

    def test_click_places_model_at_the_world_origin(self):
        from bk_houdini import placement

        parent = Mock()
        parent.childTypeCategory.return_value = hou.lopNodeTypeCategory()
        asset = {"assetType": "model", "name": "Car"}
        messages = []
        with (
            patch.object(hou, "qt", Mock(mainWindow=lambda: None), create=True),
            patch.object(placement, "AssetDownload") as download,
            patch.object(placement, "resolve_blender_executable", return_value="b"),
            patch.object(placement.settings, "load"),
            patch.object(placement, "origin_network", return_value=parent),
            patch.object(placement, "place_usd") as place,
        ):
            job = placement.place_at_origin(asset, status=messages.append)
            download.return_value.start.assert_called_once()
            job._finished("car.usda")
        place.assert_called_once_with(
            "car.usda", parent, (0, 0, 0), (0, 1, 0), 0.0, asset=asset
        )
        self.assertIn("added at the origin", messages[-1])
        with self.assertRaisesRegex(ValueError, "models and scenes"):
            placement.place_at_origin({"assetType": "material"})

    def test_browser_fills_viewport_and_loads_on_scroll(self):
        from bk_houdini import browser, settings

        class FakeClient(QObject):
            search_requested = Signal(str, str, str, object, str, str)
            results = Signal(str, object)
            thumbnail = Signal(str, str)
            error = Signal(str, str)

        with tempfile.TemporaryDirectory() as directory:
            bridge = FakeClient()
            requests = []
            bridge.search_requested.connect(lambda *args: requests.append(args))
            with (
                patch.object(browser.client, "bridge", return_value=bridge),
                patch.object(
                    settings, "_path", return_value=Path(directory) / "prefs.json"
                ),
            ):
                widget = browser.Browser()
                widget.resize(1500, 900)

                def page(start, next_url):
                    return {
                        "results": [
                            {"assetBaseId": str(i), "name": f"Asset {i}"}
                            for i in range(start, start + 24)
                        ],
                        "count": 100,
                        "next": next_url,
                    }

                bridge.results.emit(requests[-1][0], page(0, "page-2"))
                QTest.qWait(50)
                self.assertEqual(len(requests), 1)
                widget.show()
                # Windows rescales a new top-level window by the display's scale
                # factor when it is shown; restore the size this test is about.
                widget.resize(1500, 900)
                QTest.qWait(50)
                self.assertEqual(len(requests), 2)
                self.assertEqual(requests[-1][-1], "page-2")
                widget._check_scroll_threshold()
                self.assertEqual(len(requests), 2)

                widget.resize(800, 400)
                bridge.results.emit(requests[-1][0], page(24, "page-3"))
                QTest.qWait(50)
                self.assertEqual(widget.grid.count(), 48)
                self.assertEqual(len(requests), 2)
                bar = widget.grid.verticalScrollBar()
                self.assertGreater(bar.maximum(), 0)
                bar.setValue(bar.maximum())
                QTest.qWait(50)
                self.assertEqual(len(requests), 3)
                self.assertEqual(requests[-1][-1], "page-3")

                bridge.error.emit(requests[-1][0], "Connection failed")
                QTest.qWait(50)
                self.assertEqual(len(requests), 3)
                self.assertIn("Connection failed", widget.status.text())
                widget.more.click()
                self.assertEqual(len(requests), 4)
                bridge.results.emit(requests[-1][0], page(48, "page-3"))
                QTest.qWait(50)
                self.assertEqual(len(requests), 4)
                self.assertIn("invalid next page", widget.status.text())
                widget.close()
                widget.deleteLater()

    def test_browser_ignores_stale_results_and_shows_badges(self):
        from bk_houdini import browser, settings

        class FakeClient(QObject):
            search_requested = Signal(str, str, str, object, str, str)
            results = Signal(str, object)
            thumbnail = Signal(str, str)
            error = Signal(str, str)

        with tempfile.TemporaryDirectory() as directory:
            bridge = FakeClient()
            with (
                patch.object(browser.client, "bridge", return_value=bridge),
                patch.object(
                    settings, "_path", return_value=Path(directory) / "prefs.json"
                ),
            ):
                widget = browser.Browser()
                old_request = widget.request_id
                widget.search()
                bridge.results.emit(old_request, {"results": [{"name": "Old"}]})
                self.assertEqual(widget.grid.count(), 0)

                asset = {
                    "assetBaseId": "asset-id",
                    "name": "Chair",
                    "url": "https://www.blendkit.com/api/v1/assets/version-id/",
                    "isFree": False,
                    "priceExVatFormatted": "$5",
                    "canDownload": False,
                }
                bridge.results.emit(widget.request_id, {"results": [asset], "count": 1})
                self.assertEqual(widget.grid.count(), 1)
                image_path = Path(directory) / "thumb.png"
                image = QPixmap(128, 128)
                image.fill(QColor("white"))
                self.assertTrue(image.save(str(image_path)))
                bridge.thumbnail.emit("asset-id", str(image_path))
                icon = widget.grid.item(0).icon().pixmap(128, 128).toImage()
                self.assertNotEqual(icon.pixelColor(5, 5), QColor("white"))
                self.assertNotEqual(icon.pixelColor(118, 118), QColor("white"))
                with patch.object(
                    browser.QDesktopServices, "openUrl", return_value=True
                ) as open_url:
                    widget._open_asset(widget.grid.item(0))
                self.assertEqual(
                    open_url.call_args.args[0].toString(),
                    "https://www.blendkit.com/asset-gallery-detail/asset-id/",
                )
                widget.deleteLater()


class PlacementTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_missing_blender_blocks_state_preview_and_download(self):
        from bk_houdini import download, placement, settings

        bridge = Mock(settings_snapshot={"executables": {}})
        viewer = Mock()
        viewer.type.return_value = hou.paneTabType.SceneViewer
        viewer.pwd().childTypeCategory.return_value = hou.lopNodeTypeCategory()
        desktop = Mock()
        desktop.currentPaneTabs.return_value = [viewer]
        register = Mock()
        ui = Mock(curDesktop=Mock(return_value=desktop), registerViewerState=register)
        with (
            patch.dict(download.os.environ, {"BLENDER_PATH": ""}),
            patch.object(download.client, "bridge", return_value=bridge),
            patch.object(
                placement.settings, "load", return_value=settings.Preferences()
            ),
            patch.object(hou, "ui", ui, create=True),
            patch.object(placement, "Session") as session,
            patch.object(placement, "_active", None),
            patch.object(placement, "_registered", False),
        ):
            with self.assertRaisesRegex(
                download.BlenderConfigurationError, "Settings > Files"
            ):
                placement.start({"assetType": "model"}, source=Mock(), item=Mock())
            session.assert_not_called()
            register.assert_not_called()
            viewer.setCurrentState.assert_not_called()
            job = download.AssetDownload({"assetType": "model"}, settings.Preferences())
            failures = []
            job.failed.connect(failures.append)
            job.start()
            self.assertFalse(job.active)
            self.assertEqual(len(failures), 1)
            self.assertIn("Settings > Files", failures[0])
            for kind in (None, "other/type"):
                job = download.AssetDownload(
                    {"assetType": kind}, settings.Preferences()
                )
                job.failed.connect(failures.append)
                job.start()
                self.assertFalse(job.active)
                self.assertIn("unknown type", failures[-1])
            bridge.operation_requested.emit.assert_not_called()

    @needs_houdini
    def test_obj_context_registers_native_state_with_explicit_solaris_selection(
        self,
    ):
        from bk_houdini import placement, settings

        viewer = Mock()
        viewer.type.return_value = hou.paneTabType.SceneViewer
        viewer.pwd.return_value = hou.node("/obj")
        desktop = Mock()
        desktop.currentPaneTabs.return_value = [viewer]
        ui = Mock(curDesktop=Mock(return_value=desktop))
        with (
            patch.object(hou, "ui", ui, create=True),
            patch.object(placement, "_active", None),
            patch.object(placement, "_registered", False),
            patch.object(
                placement.settings, "load", return_value=settings.Preferences()
            ) as prefs,
            patch.object(
                placement, "resolve_blender_executable", return_value="blender.exe"
            ) as preflight,
            patch.object(placement.hou, "ViewerStateTemplate") as template,
            patch.object(placement, "Session") as session,
        ):
            with self.assertRaisesRegex(RuntimeError, "Solaris"):
                placement.start({"assetType": "material"}, context="solaris")
            preflight.assert_not_called()
            prefs.assert_not_called()
            session.assert_not_called()
            ui.registerViewerState.assert_not_called()
            placement.start({"assetType": "material"}, context="obj")
            session.assert_called_once_with(
                {"assetType": "material"}, viewer, prefs.return_value, "blender.exe"
            )
            session.return_value.begin.assert_called_once_with(False)
            self.assertEqual(ui.registerViewerState.call_count, 2)
            self.assertEqual(
                template.call_args_list[-1].args,
                (
                    placement.OBJ_STATE_NAME,
                    "Place Blendkit Asset",
                    hou.objNodeTypeCategory(),
                ),
            )

    @needs_houdini
    def test_obj_raycast_uses_world_transforms_and_invalidates_collision_cache(self):
        from bk_houdini import placement

        obj = hou.node("/obj").createNode(
            "geo", "obj_pick_test", run_init_scripts=False
        )
        sop = obj.createNode("box")
        sop.parmTuple("size").set((2, 0.2, 2))
        obj.parmTuple("t").set((2, 3, 4))
        obj.parmTuple("r").set((0, 0, 30))
        obj.parmTuple("s").set((2, 1, 0.5))
        session = Mock(collider_key=None, is_material=False)
        viewport = Mock()
        viewport.queryNodeAtPixel.return_value = obj
        normal = hou.Vector3(-0.5, 3**0.5 / 2, 0)
        position = hou.Vector3(0, 0.1, 0) * obj.worldTransform()
        viewport.mapToWorld.return_value = (-normal, position + normal * 5)
        try:
            with patch.object(
                placement,
                "obj_collision_geometry",
                wraps=placement.obj_collision_geometry,
            ) as collision:
                placement.Session._update_obj_surface(session, viewport, 10, 20)
                placement.Session._update_obj_surface(session, viewport, 10, 20)
                self.assertEqual(collision.call_count, 1)
                self.assertTrue(session.valid)
                for actual, expected in zip(session.position, position):
                    self.assertAlmostEqual(actual, expected, places=5)
                for actual, expected in zip(session.normal, normal):
                    self.assertAlmostEqual(actual, expected, places=5)
                viewport.queryWorldPositionAndNormal.assert_not_called()
                obj.parmTuple("t").set((2, 4, 4))
                position = hou.Vector3(0, 0.1, 0) * obj.worldTransform()
                viewport.mapToWorld.return_value = (-normal, position + normal * 5)
                placement.Session._update_obj_surface(session, viewport, 10, 20)
                self.assertEqual(collision.call_count, 2)
                viewport.queryWorldPositionAndNormal.side_effect = hou.NotAvailable(
                    "Not available in this context."
                )
                viewport.mapToWorld.return_value = (
                    hou.Vector3(0, -1, 0),
                    hou.Vector3(20, 8, 30),
                )
                placement.Session._update_obj_surface(session, viewport, 10, 20)
                self.assertTrue(session.valid)
                self.assertEqual(tuple(session.position), (20, 0, 30))
                viewport.queryWorldPositionAndNormal.assert_not_called()
        finally:
            obj.destroy()

    @needs_houdini
    def test_empty_obj_viewport_uses_ground_without_lop_only_query(self):
        from bk_houdini import placement

        session = Mock(collider_key=None, is_material=False)
        viewport = Mock()
        viewport.queryNodeAtPixel.return_value = None
        viewport.queryWorldPositionAndNormal.side_effect = hou.NotAvailable(
            "Not available in this context."
        )
        viewport.mapToWorld.return_value = (hou.Vector3(0, -1, 0), hou.Vector3(2, 4, 3))
        placement.Session._update_obj_surface(session, viewport, 10, 20)
        self.assertTrue(session.valid)
        self.assertEqual(tuple(session.position), (2, 0, 3))
        self.assertEqual(tuple(session.normal), (0, 1, 0))
        self.assertIsNone(session.collider)
        for direction in (hou.Vector3(1, 0, 0), hou.Vector3(0, 1, 0)):
            viewport.mapToWorld.return_value = (direction, hou.Vector3(2, 4, 3))
            placement.Session._update_obj_surface(session, viewport, 10, 20)
            self.assertFalse(session.valid)
        viewport.queryWorldPositionAndNormal.assert_not_called()

    @needs_houdini
    def test_finished_placement_routes_to_obj_without_solaris_nodes(self):
        from bk_houdini import placement

        session = Mock(
            closed=False,
            is_solaris=False,
            is_material=False,
            position=hou.Vector3(3, 4, 5),
            normal=hou.Vector3(0, 1, 0),
            yaw=30,
        )
        session.parent_node = hou.node("/obj")
        session.asset = {"assetType": "model", "name": "Chair"}
        with (
            patch.object(placement, "place_obj_usd") as obj_import,
            patch.object(placement, "place_usd") as solaris_import,
        ):
            placement.Session._finished(session, "asset.usda")
            obj_import.assert_called_once_with(
                "asset.usda",
                session.parent_node,
                (3, 4, 5),
                (0, 1, 0),
                30,
                asset=session.asset,
            )
            solaris_import.assert_not_called()
            session.close.assert_called_once()

    def test_blender_preflight_sources_cache_and_changed_executable(self):
        from bk_houdini import download, settings

        download._blender_version.cache_clear()
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / "blender.exe"
            executable.write_bytes(b"first")
            prefs = settings.Preferences(blender_exe=str(executable))
            bridge = Mock(
                settings_snapshot={
                    "executables": {
                        "blender": [{"path": str(executable), "version": "5.3.0"}]
                    }
                }
            )
            result = subprocess.CompletedProcess(
                [], 0, stdout="Blender 5.3.0\n", stderr=""
            )
            with (
                patch.object(download.subprocess, "run", return_value=result) as run,
                patch.object(download.client, "bridge", return_value=bridge),
                patch.dict(
                    download.os.environ,
                    {
                        "BLENDER_PATH": "",
                        "PYTHONHOME": "host-python",
                        "PYTHONPATH": "host-libs",
                    },
                ),
            ):
                self.assertEqual(
                    download.resolve_blender_executable(prefs),
                    str(executable.resolve()),
                )
                download.resolve_blender_executable(prefs)
                prefs.blender_exe = ""
                download.os.environ["BLENDER_PATH"] = str(executable)
                download.resolve_blender_executable(prefs)
                download.os.environ["BLENDER_PATH"] = ""
                download.resolve_blender_executable(prefs)
                run.assert_called_once()
                self.assertNotIn("PYTHONHOME", run.call_args.kwargs["env"])
                self.assertNotIn("PYTHONPATH", run.call_args.kwargs["env"])
                executable.write_bytes(b"changed executable")
                run.return_value = subprocess.CompletedProcess(
                    [], 0, stdout="Blender 4.5.0\n"
                )
                with self.assertRaisesRegex(
                    download.BlenderConfigurationError, "5.0 or newer"
                ):
                    download.resolve_blender_executable(prefs)
                self.assertEqual(run.call_count, 2)
                prefs.blender_exe = str(Path(directory) / "missing.exe")
                with self.assertRaisesRegex(
                    download.BlenderConfigurationError, "not found"
                ):
                    download.resolve_blender_executable(prefs)
                self.assertEqual(run.call_count, 2)
        download._blender_version.cache_clear()

    def test_failed_blender_version_probe_is_actionable_and_retried(self):
        from bk_houdini import download

        download._blender_version.cache_clear()
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / "blender.exe"
            executable.touch()
            with patch.object(
                download.subprocess,
                "run",
                side_effect=[
                    subprocess.TimeoutExpired("blender --version", 5),
                    subprocess.CompletedProcess([], 0, stdout="Blender 5.3.0\n"),
                ],
            ) as run:
                with self.assertRaisesRegex(
                    download.BlenderConfigurationError, "Settings > Files"
                ):
                    download.validate_blender_executable(str(executable))
                self.assertEqual(
                    download.validate_blender_executable(str(executable)),
                    str(executable.resolve()),
                )
                self.assertEqual(run.call_count, 2)
        download._blender_version.cache_clear()

    @needs_houdini
    def test_bbox_and_proxor_match_solaris_units_and_axes(self):
        from bk_houdini import placement

        geometry = placement.bbox_geometry(
            {"bbox_min": (-1, -2, 0), "bbox_max": (1, 3, 4)}, 0.01
        )
        self.assertEqual(len(geometry.prims()), 12)
        self.assertEqual(tuple(geometry.boundingBox().minvec()), (-100, 0, -300))
        self.assertEqual(tuple(geometry.boundingBox().maxvec()), (100, 400, 200))
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "preview.prxc")
            prx_format.write_prx(
                path,
                {
                    "data": {
                        "line": {"pos": [[100, 200, 300], [200, 200, 300]]},
                        "mesh": {"pos": [[0, 0, 0], [100, 0, 0], [0, 100, 0]]},
                    }
                },
                compress=True,
            )
            lines, mesh, arrow = placement.proxor_geometry(path)
            for actual, expected in zip(lines.points()[0].position(), (1, 2, -3)):
                self.assertAlmostEqual(actual, expected, places=4)
            self.assertEqual(len(mesh.prims()), 1)
            self.assertEqual(len(arrow.prims()), 2)
            self.assertGreater(
                arrow.boundingBox().maxvec()[2], mesh.boundingBox().maxvec()[2]
            )

    @needs_houdini
    def test_preview_progress_uses_bbox_side_fill_and_proxor_green_reveal(self):
        from bk_houdini import placement

        bbox = placement.bbox_geometry(
            {"bbox_min": (-1, -2, 0), "bbox_max": (1, 3, 4)}
        ).boundingBox()
        arrow = placement.bbox_arrow_geometry(bbox)
        self.assertAlmostEqual(arrow.boundingBox().maxvec()[2], 3.0)
        fill = placement.bbox_progress_geometry(bbox, 0.25)
        self.assertEqual(len(fill.prims()), 4)
        self.assertEqual(fill.boundingBox().minvec()[1], 0)
        self.assertEqual(fill.boundingBox().maxvec()[1], 1)
        self.assertEqual(tuple(fill.points()[0].attribValue("Cd")), (0, 1, 0))
        self.assertAlmostEqual(fill.points()[0].attribValue("Alpha"), 0.2)
        mesh = placement._geometry([(-1, 0, 0), (1, 0, 0), (0, 4, 0)], 3, True)
        lines = placement._geometry([(0, 0, 0), (0, 4, 0)], 2, False)
        idle_lines, idle_mesh = placement.proxor_progress_geometry(lines, mesh)
        self.assertAlmostEqual(idle_lines.points()[0].attribValue("Cd")[0], 1)
        for point in idle_mesh.points():
            height = point.position()[1] / 4
            self.assertEqual(point.attribValue("Cd")[0], 0)
            self.assertEqual(point.attribValue("Cd")[2], 0)
            self.assertAlmostEqual(point.attribValue("Cd")[1], 0.35 + height * 0.65)
            self.assertEqual(point.attribValue("Alpha"), 1)
        _, empty = placement.proxor_progress_geometry(lines, mesh, 0)
        self.assertTrue(
            all(value == 0 for value in empty.pointFloatAttribValues("Alpha"))
        )
        half_lines, half_mesh = placement.proxor_progress_geometry(lines, mesh, 0.5)
        visible_heights = [
            point.position()[1]
            for point in half_mesh.points()
            if point.attribValue("Alpha") > 1e-5
        ]
        self.assertTrue(visible_heights)
        self.assertAlmostEqual(max(visible_heights), 2, places=5)
        self.assertEqual(half_mesh.boundingBox(), mesh.boundingBox())
        self.assertEqual(set(half_mesh.pointFloatAttribValues("Alpha")), {0, 1})
        for point in half_mesh.points():
            if point.position()[1] < 1.99:
                self.assertEqual(point.attribValue("Alpha"), 1)
            elif point.position()[1] > 2.01:
                self.assertEqual(point.attribValue("Alpha"), 0)
        self.assertEqual(len(half_lines.prims()), 2)
        self.assertEqual(
            sorted(round(point.position()[1], 3) for point in half_lines.points()),
            [0, 2, 2, 4],
        )
        _, full = placement.proxor_progress_geometry(lines, mesh, 1)
        self.assertEqual(full.boundingBox(), idle_mesh.boundingBox())
        self.assertEqual(
            full.pointFloatAttribValues("Alpha"),
            idle_mesh.pointFloatAttribValues("Alpha"),
        )
        wire_only, empty_mesh = placement.proxor_progress_geometry(
            lines, hou.Geometry(), 0.5
        )
        self.assertEqual(len(wire_only.prims()), 2)
        self.assertFalse(empty_mesh.points())
        flat = placement._geometry([(0, 0, 0), (1, 0, 0), (0, 0, 1)], 3, True)
        _, flat_mesh = placement.proxor_progress_geometry(hou.Geometry(), flat, 0)
        self.assertEqual(flat_mesh.pointFloatAttribValues("Alpha"), (1, 1, 1))

    @needs_houdini
    def test_preview_progress_preserves_transform_and_ignores_repeated_or_closed_updates(
        self,
    ):
        from bk_houdini import placement

        session = Mock()
        session.closing, session.progress_amount = False, None
        placement.Session._progress(session, 0.5)
        placement.Session._progress(session, 0.5)
        session.closing = True
        placement.Session._progress(session, 1)
        session._refresh_preview.assert_called_once()
        self.assertEqual(session.progress_amount, 0.5)
        session.position, session.normal = hou.Vector3(3, 4, 5), hou.Vector3(0, 0, 1)
        session.yaw, session.valid, session.is_material = 90, True, False
        session.proxor_loaded = False
        placement.Session._update_guides(session)
        transform = placement.placement_transform(session.position, session.normal, 90)
        for drawable in (session.lines, session.mesh, session.arrow):
            drawable.setTransform.assert_called_once_with(transform)
            drawable.show.assert_called_once_with(True)

    @needs_houdini
    def test_surface_pick_and_ground_fallback(self):
        from bk_houdini.placement import pick_surface

        viewport = Mock()
        viewport.queryWorldPositionAndNormal.return_value = ((1, 2, 3), (0, 0, 1), True)
        position, normal, valid = pick_surface(None, viewport, 10.25, 20.75)
        viewport.queryWorldPositionAndNormal.assert_called_once_with(10, 20)
        self.assertEqual(tuple(position), (1, 2, 3))
        self.assertEqual(tuple(normal), (0, 0, 1))
        self.assertTrue(valid)
        viewport.mapToWorld.assert_not_called()
        viewport.queryWorldPositionAndNormal.return_value = (
            (0, 0, 0),
            (0, 1, 0),
            False,
        )
        viewport.mapToWorld.return_value = (hou.Vector3(0, -1, 0), hou.Vector3(2, 4, 3))
        self.assertEqual(tuple(pick_surface(None, viewport, 10, 20)[0]), (2, 0, 3))
        viewport.mapToWorld.return_value = (hou.Vector3(1, 0, 0), hou.Vector3(2, 4, 3))
        self.assertFalse(pick_surface(None, viewport, 10, 20)[2])

    @needs_houdini
    def test_transformed_left_handed_mesh_collision_and_invalid_topology(self):
        from bk_houdini.placement import pick_surface, usd_collision_geometry
        from pxr import Gf

        stage = Usd.Stage.CreateInMemory()
        root = UsdGeom.Xform.Define(stage, "/Surface")
        root.AddTranslateOp().Set(Gf.Vec3d(2, 3, 4))
        mesh = UsdGeom.Mesh.Define(stage, "/Surface/Mesh")
        mesh.CreatePointsAttr([(-1, 0, -1), (1, 0, -1), (1, 0, 1), (-1, 0, 1)])
        mesh.CreateFaceVertexCountsAttr([4])
        mesh.CreateFaceVertexIndicesAttr([0, 1, 2, 3])
        mesh.CreateOrientationAttr("leftHanded")
        geometry = usd_collision_geometry(mesh.GetPrim(), Usd.TimeCode.Default())
        viewport = Mock()
        viewport.mapToWorld.return_value = (hou.Vector3(0, -1, 0), hou.Vector3(2, 8, 4))
        position, normal, valid = pick_surface(None, viewport, 0, 0, geometry)
        self.assertTrue(valid)
        self.assertEqual(tuple(position), (2, 3, 4))
        self.assertEqual(tuple(normal), (0, 1, 0))
        viewport.queryWorldPositionAndNormal.assert_not_called()
        mesh.GetFaceVertexIndicesAttr().Set([0, 1, 2, 9])
        with self.assertRaisesRegex(ValueError, "invalid topology"):
            usd_collision_geometry(mesh.GetPrim(), Usd.TimeCode.Default())

    def test_invalid_proxor_result_retains_bounds_and_ignores_late_callbacks(self):
        from bk_houdini.placement import Session

        session = Mock()
        session.closing = False
        session.proxor_request = "preview"
        Session._proxor_task(
            session, "preview", {"status": "finished", "data": {"file_path": None}}
        )
        session._client_error.assert_called_once()
        session._load_proxor.assert_not_called()
        session.closing = True
        Session._proxor_task(
            session, "preview", {"status": "finished", "data": {"file_path": "late"}}
        )
        session._load_proxor.assert_not_called()

    def test_native_drag_events_use_polled_position_and_right_click_cancels(self):
        from bk_houdini.placement import State

        state = State("placement", Mock())
        session = Mock()
        session.dragging = True
        session.drop_pending = False
        event = Mock()
        event.device().isRightButton.return_value = False
        with patch.object(state, "_session", return_value=session):
            self.assertTrue(state.onMouseEvent({"ui_event": event}))
            session.update_event.assert_not_called()
            session.close.assert_not_called()
            session.dragging = False
            session.dropped = True
            event.device().isRightButton.return_value = True
            event.reason.return_value = hou.uiEventReason.Start
            self.assertTrue(state.onMouseEvent({"ui_event": event}))
            session.close.assert_called_once()

    def test_drop_and_cancel_clean_up_drag_and_preview_once(self):
        from bk_houdini import placement

        session = Mock()
        session.dropped, session.valid = False, True
        session.drop_pending = False
        session.closed, session.closing = False, False
        session.dragging, session.cursor_set = True, True
        session.previous_state = "select"
        session.state_name = placement.STATE_NAME
        session.viewer.currentState.return_value = placement.STATE_NAME
        app = Mock()
        with (
            patch.object(placement.QApplication, "instance", return_value=app),
            patch.object(placement.QApplication, "restoreOverrideCursor") as restore,
        ):
            self.assertTrue(placement.Session.drop(session))
            self.assertFalse(placement.Session.drop(session))
            session.job.start.assert_called_once()
            app.removeEventFilter.assert_called_once_with(session)
            restore.assert_called_once()
            placement.Session.close(session)
            placement.Session.close(session)
            self.assertFalse(placement.Session.drop(session))
        session.job.cancel.assert_called_once()
        session.lines.show.assert_called_once_with(False)
        session.lines.enable.assert_called_once_with(False)
        session.mesh.enable.assert_called_once_with(False)
        session.arrow.show.assert_called_once_with(False)
        session.arrow.enable.assert_called_once_with(False)
        session.viewer.setCurrentState.assert_called_once_with("select")

    def test_finished_placement_restores_viewer_after_import_changes_current_state(
        self,
    ):
        from bk_houdini import placement

        for initial_state in (placement.OBJ_STATE_NAME, "view"):
            with self.subTest(initial_state=initial_state):
                session = Mock(
                    closed=False,
                    closing=False,
                    dragging=False,
                    cursor_set=False,
                    is_solaris=False,
                    is_material=False,
                    position=(0, 0, 0),
                    normal=(0, 1, 0),
                    yaw=0,
                    state_name=placement.OBJ_STATE_NAME,
                    previous_state="select",
                )
                session.viewer.currentState.return_value = initial_state
                session.close.side_effect = lambda session=session, **kwargs: (
                    placement.Session.close(session, **kwargs)
                )

                def import_asset(*args, session=session, **kwargs):
                    session.viewer.currentState.return_value = "objmanip"

                with (
                    patch.object(placement, "_active", session),
                    patch.object(placement, "place_obj_usd", side_effect=import_asset),
                ):
                    placement.Session._finished(session, "asset.usda")
                    self.assertIsNone(placement._active)
                if initial_state == placement.OBJ_STATE_NAME:
                    session.viewer.setCurrentState.assert_called_once_with("select")
                else:
                    session.viewer.setCurrentState.assert_not_called()
                self.assertTrue(session.closed)
                session.job.cancel.assert_called_once()
                session.lines.enable.assert_called_once_with(False)

    @needs_houdini
    def test_place_usd_converts_axes_units_and_aligns_to_surface(self):
        from bk_houdini.import_usd import place_usd
        from pxr import Gf

        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "asset.usda")
            source = Usd.Stage.CreateNew(path)
            UsdGeom.SetStageUpAxis(source, "Z")
            UsdGeom.SetStageMetersPerUnit(source, 0.01)
            root = UsdGeom.Xform.Define(source, "/Asset").GetPrim()
            UsdGeom.Cube.Define(source, "/Asset/Cube")
            source.SetDefaultPrim(root)
            source.GetRootLayer().Save()
            parent = hou.node("/stage").createNode("subnet", "placement_test")
            try:
                node = place_usd(path, parent, (3, 4, 5), (0, 0, 1), 30)
                reference = node.input(0)
                prim = node.stage().GetPrimAtPath(reference.parm("primpath1").eval())
                transform = UsdGeom.Xformable(prim).ComputeLocalToWorldTransform(
                    Usd.TimeCode.Default()
                )
                point = transform.Transform(Gf.Vec3d(0, 0, 100))
                for actual, expected in zip(point, (3, 4, 6)):
                    self.assertAlmostEqual(actual, expected, places=5)
            finally:
                parent.destroy()

    def test_download_uses_client_recipe_and_ignores_completion_after_cancel(self):
        from bk_houdini import download, settings

        class FakeClient(QObject):
            operation_requested = Signal(str, str, object)
            cancel_requested = Signal(str)
            task_updated = Signal(str, object)
            error = Signal(str, str)

        bridge = FakeClient()
        operations = []
        bridge.operation_requested.connect(lambda *args: operations.append(args))
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(download.client, "bridge", return_value=bridge),
            patch.object(download, "_blender_version", return_value=(5, 3, 0)),
        ):
            executable = Path(directory) / "blender.exe"
            executable.touch()
            job = download.AssetDownload(
                {"assetType": "material", "id": "version", "name": "Painted Ceramic"},
                settings.Preferences(global_dir=directory, blender_exe=str(executable)),
            )
            visual_progress = []
            job.progress_value.connect(visual_progress.append)
            job.start()
            self.assertEqual(operations[-1][1], "/assets/download")
            bridge.task_updated.emit(
                job.request_id, {"status": "running", "progress": 25}
            )
            blend = Path(directory) / "asset.blend"
            blend.touch()
            stale_output = blend.with_suffix(".usd")
            stale_stage = Usd.Stage.CreateNew(str(stale_output))
            UsdGeom.Xform.Define(stale_stage, "/root")
            stale_stage.GetRootLayer().Save()
            stale_wrapper = stale_output.with_suffix(".usda")
            stale_wrapper.write_text("#usda 1.0\n", encoding="utf-8")
            # A current export stamp, so the empty-material check is what removes it.
            stale_output.with_suffix(".export.json").write_text(
                f'{{"export_format_version": {download.EXPORT_FORMAT_VERSION}}}',
                encoding="utf-8",
            )
            with self.assertLogs(download.LOG, level="WARNING"):
                bridge.task_updated.emit(
                    job.request_id,
                    {"status": "finished", "result": {"file_paths": [str(blend)]}},
                )
            self.assertFalse(stale_output.exists())
            self.assertFalse(stale_wrapper.exists())
            self.assertEqual(operations[-1][1], "/tools/run")
            self.assertEqual(operations[-1][2]["script_id"], "export_usd")
            self.assertEqual(
                operations[-1][2]["blender_exe_path"], str(executable.resolve())
            )
            self.assertTrue(operations[-1][2]["params"]["export_mtlx"])
            self.assertEqual(operations[-1][2]["params"]["asset_type"], "material")
            self.assertEqual(
                operations[-1][2]["params"]["asset_name"], "Painted Ceramic"
            )
            self.assertEqual(operations[-1][2]["params"]["asset_id"], "version")
            self.assertEqual(visual_progress, [0.0, 0.25, 1.0])
            bridge.task_updated.emit(
                job.request_id, {"status": "running", "progress": 10}
            )
            self.assertEqual(visual_progress, [0.0, 0.25, 1.0])
            result = []
            job.finished.connect(result.append)
            usd = blend.with_suffix(".usd")
            wrapper = blend.with_suffix(".usda")
            usd.touch()
            wrapper.touch()
            bridge.task_updated.emit(
                job.request_id,
                {"status": "finished", "result": {"file_path": str(usd)}},
            )
            self.assertEqual(result, [str(wrapper)])
            job.active = True
            job.cancel()
            bridge.task_updated.emit(
                job.request_id,
                {"status": "finished", "result": {"file_path": str(usd)}},
            )
            self.assertEqual(len(result), 1)
            job.phase = "download"
            bridge.task_updated.emit(
                job.request_id, {"status": "running", "progress": 75}
            )
            self.assertEqual(visual_progress, [0.0, 0.25, 1.0])
            errors = []
            job.failed.connect(errors.append)
            for invalid in (float("nan"), "invalid"):
                job.active = True
                bridge.task_updated.emit(
                    job.request_id, {"status": "running", "progress": invalid}
                )
                self.assertFalse(job.active)
                self.assertIn("invalid download progress", errors[-1])

    def test_empty_material_cache_is_removed_without_deleting_valid_exports_or_blend(
        self,
    ):
        from bk_houdini import download

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            blend = root / "empty.blend"
            blend.write_bytes(b"original material asset")
            empty = root / "empty.usd"
            wrapper = empty.with_suffix(".usda")
            stage = Usd.Stage.CreateNew(str(empty))
            UsdGeom.Xform.Define(stage, "/root")
            stage.GetRootLayer().Save()
            wrapper.write_text("#usda 1.0\n", encoding="utf-8")
            with self.assertLogs(download.LOG, level="WARNING"):
                self.assertTrue(download._discard_empty_material_export(empty))
            self.assertFalse(empty.exists())
            self.assertFalse(wrapper.exists())
            self.assertEqual(blend.read_bytes(), b"original material asset")
            valid = root / "valid.usd"
            stage = Usd.Stage.CreateNew(str(valid))
            UsdShade.Material.Define(stage, "/Material")
            stage.GetRootLayer().Save()
            valid_wrapper = valid.with_suffix(".usda")
            valid_wrapper.write_text("#usda 1.0\n", encoding="utf-8")
            content = valid.read_bytes()
            self.assertFalse(download._discard_empty_material_export(valid))
            self.assertEqual(valid.read_bytes(), content)
            self.assertTrue(valid_wrapper.is_file())

    def test_cached_export_from_older_exporter_is_discarded(self):
        from bk_houdini import download

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            usd = root / "soldier_2K_1.usd"
            wrapper = usd.with_suffix(".usda")
            stamp = usd.with_suffix(".export.json")
            blend = usd.with_suffix(".blend")
            for path in (usd, wrapper, blend):
                path.write_text("x", encoding="utf-8")
            self.assertFalse(download.export_is_current(wrapper))
            self.assertTrue(download._discard_stale_export(usd))
            self.assertEqual(sorted(p.name for p in root.iterdir()), [blend.name])
            self.assertFalse(download._discard_stale_export(usd))

            usd.write_text("x", encoding="utf-8")
            stamp.write_text('{"export_format_version": 1}', encoding="utf-8")
            self.assertTrue(download._discard_stale_export(usd))
            usd.write_text("x", encoding="utf-8")
            stamp.write_text(
                f'{{"export_format_version": {download.EXPORT_FORMAT_VERSION}}}',
                encoding="utf-8",
            )
            self.assertTrue(download.export_is_current(wrapper))
            self.assertFalse(download._discard_stale_export(usd))
            self.assertTrue(usd.is_file())

    @needs_houdini
    def test_material_placement_binds_only_picked_prim_and_rolls_back_missing_target(
        self,
    ):
        from bk_houdini.import_usd import place_usd

        with tempfile.TemporaryDirectory() as directory:
            material_path = str(Path(directory) / "material.usda")
            source = Usd.Stage.CreateNew(material_path)
            root = UsdGeom.Xform.Define(source, "/Asset").GetPrim()
            UsdShade.Material.Define(source, "/Asset/Looks/Surface")
            source.SetDefaultPrim(root)
            source.GetRootLayer().Save()
            target_path = str(Path(directory) / "target.usda")
            target = Usd.Stage.CreateNew(target_path)
            root = UsdGeom.Xform.Define(target, "/Target").GetPrim()
            UsdGeom.Cube.Define(target, "/Target/First")
            UsdGeom.Cube.Define(target, "/Target/Second")
            target.SetDefaultPrim(root)
            target.GetRootLayer().Save()
            parent = hou.node("/stage").createNode("subnet", "material_test")
            try:
                original = import_usd(target_path, parent=parent)
                target_root = original.parm("primpath1").eval()
                node = place_usd(
                    material_path,
                    parent,
                    material_target=target_root + "/First",
                    asset={
                        "displayName": "Painted Ceramic",
                        "assetType": "material",
                        "assetBaseId": "ceramic-id",
                    },
                )
                self.assertEqual(node.input(0).name(), "blendkit_Painted_Ceramic")
                self.assertEqual(node.name(), "blendkit_Painted_Ceramic_material")
                for material_node in (node, node.input(0)):
                    self.assertEqual(material_node.comment(), "Painted Ceramic")
                    self.assertEqual(
                        material_node.userData("blendkit.asset_base_id"), "ceramic-id"
                    )
                stage = node.stage()
                material, _ = UsdShade.MaterialBindingAPI(
                    stage.GetPrimAtPath(target_root + "/First")
                ).ComputeBoundMaterial()
                self.assertTrue(material)
                other, _ = UsdShade.MaterialBindingAPI(
                    stage.GetPrimAtPath(target_root + "/Second")
                ).ComputeBoundMaterial()
                self.assertFalse(other)
                # The material joins the asset's own branch, before the merge.
                self.assertEqual(node.input(0).input(0), original)
                merge = parent.displayNode()
                self.assertEqual(merge.userData("blendkit.role"), "asset_merge")
                self.assertEqual(merge.inputs(), (node,))
                material, _ = UsdShade.MaterialBindingAPI(
                    merge.stage().GetPrimAtPath(target_root + "/First")
                ).ComputeBoundMaterial()
                self.assertTrue(material)
                previous_inputs = merge.inputs()
                another = place_usd(target_path, parent, position=(3, 0, 0))
                self.assertEqual(parent.displayNode(), merge)
                self.assertEqual(merge.inputs(), previous_inputs + (another,))
                updated = merge.stage()
                self.assertTrue(
                    updated.GetPrimAtPath(
                        another.input(0).parm("primpath1").eval() + "/First"
                    )
                )
                material_after, _ = UsdShade.MaterialBindingAPI(
                    updated.GetPrimAtPath(target_root + "/First")
                ).ComputeBoundMaterial()
                self.assertEqual(material_after.GetPath(), material.GetPath())
                # A placed model: the material goes after its transform.
                placed_root = another.input(0).parm("primpath1").eval()
                second = place_usd(
                    material_path, parent, material_target=placed_root + "/Second"
                )
                self.assertEqual(second.input(0).input(0), another)
                self.assertEqual(merge.input(1), second)
                previous_inputs = merge.inputs()
                self.assertTrue(
                    UsdShade.MaterialBindingAPI(
                        merge.stage().GetPrimAtPath(placed_root + "/Second")
                    ).ComputeBoundMaterial()[0]
                )
                count = len(parent.children())
                with self.assertRaisesRegex(ValueError, "no longer exists"):
                    place_usd(material_path, parent, material_target="/Missing")
                self.assertEqual(len(parent.children()), count)
                self.assertEqual(parent.displayNode(), merge)
                self.assertEqual(merge.inputs(), previous_inputs)
            finally:
                parent.destroy()

    @needs_houdini
    def test_material_on_own_geometry_is_assigned_after_the_display_node(self):
        from bk_houdini.import_usd import place_usd

        with tempfile.TemporaryDirectory() as directory:
            material_path = str(Path(directory) / "material.usda")
            source = Usd.Stage.CreateNew(material_path)
            root = UsdGeom.Xform.Define(source, "/Asset").GetPrim()
            UsdShade.Material.Define(source, "/Asset/Looks/Surface")
            source.SetDefaultPrim(root)
            source.GetRootLayer().Save()
            parent = hou.node("/stage").createNode("subnet", "own_geometry_test")
            try:
                cube = parent.createNode("cube")
                cube.setDisplayFlag(True)
                prim = cube.stage().GetPseudoRoot().GetChildren()[0].GetPath()
                node = place_usd(material_path, parent, material_target=str(prim))
                self.assertEqual(node.input(0).input(0), cube)
                self.assertEqual(parent.displayNode(), node)
            finally:
                parent.destroy()


class DragCursorTests(unittest.TestCase):
    def tearDown(self):
        from bk_houdini import placement

        placement._active = None
        placement._cursor_depth = 0

    def test_restore_pops_every_pushed_cursor(self):
        from bk_houdini import placement

        with (
            patch.object(placement.QApplication, "setOverrideCursor") as push,
            patch.object(placement.QApplication, "restoreOverrideCursor") as pop,
        ):
            placement.push_drag_cursor(QPixmap(4, 4))
            placement.push_drag_cursor(QPixmap(4, 4))
            placement.restore_drag_cursor()
            placement.restore_drag_cursor()
        self.assertEqual(push.call_count, 2)
        self.assertEqual(pop.call_count, 2)
        self.assertEqual(placement._cursor_depth, 0)

    def test_new_drag_cancels_stuck_session_and_restores_cursor(self):
        from bk_houdini import placement

        stuck = Mock(closed=False, closing=False, dropped=False)
        placement._active = stuck
        placement._cursor_depth = 1
        with (
            patch.object(placement.QApplication, "restoreOverrideCursor") as pop,
            patch.object(placement.hou, "ui", create=True) as ui,
        ):
            ui.curDesktop.return_value.currentPaneTabs.return_value = []
            with self.assertRaises(RuntimeError):
                placement.start({"assetType": "model"})
        stuck.close.assert_called_once()
        pop.assert_called_once()
        self.assertIsNone(placement._active)

    def test_running_download_still_blocks_and_closed_session_does_not(self):
        from bk_houdini import placement

        placement._active = Mock(closed=False, closing=False, dropped=True)
        with self.assertRaisesRegex(RuntimeError, "Finish or cancel"):
            placement.start({"assetType": "model"})
        placement._active = Mock(closed=True, closing=True, dropped=True)
        with patch.object(placement.hou, "ui", create=True) as ui:
            ui.curDesktop.return_value.currentPaneTabs.return_value = []
            with self.assertRaisesRegex(RuntimeError, "Open an Objects"):
                placement.start({"assetType": "model"})

    def test_drag_event_error_ends_drag_instead_of_trapping_mouse(self):
        from bk_houdini import placement

        session = Mock(dragging=True, closing=False, drop_pending=False)
        session._drag_event.side_effect = AttributeError("boom")
        with self.assertLogs(placement.LOG, "ERROR"):
            self.assertFalse(placement.Session.eventFilter(session, None, Mock()))
        session.close.assert_called_once()

    def test_end_drag_input_restores_cursor_once(self):
        from bk_houdini import placement

        session = Mock(dragging=True, cursor_set=True)
        app = Mock()
        with (
            patch.object(placement.QApplication, "instance", return_value=app),
            patch.object(placement.QApplication, "restoreOverrideCursor") as pop,
        ):
            placement._end_drag_input(session)
            placement._end_drag_input(session)
        pop.assert_called_once()
        app.removeEventFilter.assert_called_once_with(session)
        self.assertFalse(session.cursor_set)


class FakeAccountBridge(QObject):
    task_received = Signal(object)
    login_url = Signal(str)
    request_failed = Signal(str, str)
    login_requested = Signal(object)
    operation_requested = Signal(str, str, object)
    cancel_requested = Signal(str)
    task_updated = Signal(str, object)
    error = Signal(str, str)

    def __init__(self):
        super().__init__()
        self.posts = []
        self.opted_out = False

    def post(self, path, body=None):
        self.posts.append((path, dict(body or {})))

    def usage_data_opt_out(self):
        return self.opted_out


class FakeBrowserBridge(FakeAccountBridge):
    search_requested = Signal(str, str, str, object, str, str)
    results = Signal(str, object)
    thumbnail = Signal(str, str)


COLLECTIONS = [
    {
        "assetType": "collection",
        "id": "u1",
        "assetBaseId": "u1",
        "name": "Sofas",
        "itemCount": 3,
    },
    {
        "assetType": "collection",
        "id": "u2",
        "assetBaseId": "u2",
        "name": "Lamps",
        "itemCount": 1,
    },
]


class CollectionTests(unittest.TestCase):
    def setUp(self):
        from bk_houdini import asset_collections, auth, browser, client, settings

        self.app = QApplication.instance() or QApplication([])
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.bridge = FakeBrowserBridge()
        self.requests = []
        self.bridge.search_requested.connect(lambda *args: self.requests.append(args))
        self.listings = []

        def fetch_listing(url, api_key=""):
            self.listings.append(url)
            return list(COLLECTIONS), 2, ""

        self.patches = [
            patch.object(
                auth, "_session_path", return_value=self.root / "session.json"
            ),
            patch.object(
                auth,
                "blender_preferences_path",
                return_value=self.root / "config" / "preferences.json",
            ),
            patch.object(auth, "_account", None),
            patch.object(client, "bridge", return_value=self.bridge),
            patch.object(browser.client, "bridge", return_value=self.bridge),
            patch.object(settings, "_path", return_value=self.root / "prefs.json"),
            patch.object(asset_collections, "fetch_listing", side_effect=fetch_listing),
            patch.object(asset_collections, "fetch_cover", return_value=""),
            patch.object(
                browser._collection_pool,
                "submit",
                side_effect=lambda func, *args: func(*args),
            ),
        ]
        for active in self.patches:
            active.start()
        client.set_api_key("")
        self.widget = browser.Browser()
        self.widget.resize(900, 600)
        self.widget.show()
        QTest.qWait(20)

    def tearDown(self):
        from bk_houdini import client

        self.widget.close()
        for active in reversed(self.patches):
            active.stop()
        client.set_api_key("")
        self.directory.cleanup()

    def _select_collections(self):
        index = self.widget.asset_type.findData("collection")
        self.widget.asset_type.setCurrentIndex(index)
        QTest.qWait(20)

    def test_module_urls_and_parsing(self):
        from bk_houdini import asset_collections

        with patch.dict("os.environ", {"BLENDKIT_SERVER": "https://example.test/"}):
            url = asset_collections.list_url("bookmarked", " sofa ")
            self.assertEqual(
                asset_collections.page_url(
                    "https://evil.test/api/v1/collections/?page=2"
                ),
                "https://example.test/api/v1/collections/?page=2",
            )
        parts = urlsplit(url)
        self.assertEqual(parts.netloc, "example.test")
        self.assertEqual(parse_qs(parts.query)["scope"], ["bookmarked"])
        self.assertEqual(parse_qs(parts.query)["search"], ["sofa"])
        results, total, next_url = asset_collections.parse_listing(
            {"count": 1, "results": [{"uuid": "u1", "title": ""}, {"uuid": ""}]}
        )
        self.assertEqual([r["name"] for r in results], ["Untitled collection"])
        self.assertEqual((total, next_url), (1, ""))
        preview = {
            "assets": [
                {"assetType": "brush", "thumbnailUrl": "https://x/b.png"},
                {"assetType": "hdr", "thumbnailUrl": "https://x/h.png"},
            ]
        }
        self.assertEqual(
            asset_collections.cover_url(preview, ("model", "hdr")), "https://x/h.png"
        )

    def test_tab_lists_collections_and_opens_one(self):
        self.requests.clear()
        self._select_collections()

        self.assertEqual(self.requests, [])
        self.assertIn("scope=all", self.listings[-1])
        grid = self.widget.grid
        self.assertEqual(
            [grid.item(i).text() for i in range(grid.count())],
            ["Sofas", "Lamps"],
        )
        self.assertIsNone(
            grid.bookmark_badge_at(grid.visualItemRect(grid.item(0)).center())
        )

        QTest.mouseClick(
            grid.viewport(),
            Qt.LeftButton,
            pos=grid.visualItemRect(grid.item(0)).center(),
        )
        QTest.qWait(20)
        request_id, _query, asset_type, options, _cache_dir, _next_url = self.requests[
            -1
        ]
        self.assertEqual(asset_type, "model,material,scene,hdr")
        self.assertEqual(options["filters"]["collection"], "u1")
        self.assertFalse(self.widget.collection_header.isHidden())
        self.assertEqual(self.widget.collection_title.text(), "Sofas")

        self.bridge.results.emit(request_id, {"results": [], "count": 0, "next": None})
        QTest.qWait(20)
        self.assertEqual(
            self.widget.status.text(),
            "This collection has no assets that can be used in Houdini.",
        )

    def test_cover_gets_the_curled_corner_with_the_count(self):
        from bk_houdini import browser

        cover = Path(self.directory.name) / "cover.png"
        image = QImage(100, 100, QImage.Format_RGB32)
        image.fill(QColor("#ff0000"))
        image.save(str(cover))
        icon = browser.thumbnail_icon({**COLLECTIONS[0], "price": 5}, cover, 100)
        painted = icon.pixmap(100, 100).toImage()
        flap = QColor(painted.pixel(3, 3))
        self.assertLess(abs(flap.red() - flap.green()), 40)
        self.assertEqual(QColor(painted.pixel(80, 50)).name(), "#ff0000")
        # The price pill sits at the bottom centre.
        self.assertEqual(QColor(painted.pixel(50, 77)).name(), "#9620d1")

    def test_back_and_other_tabs_close_the_collection(self):
        self._select_collections()
        self.widget._set_collection(COLLECTIONS[1])
        self.listings.clear()
        self.widget.collection_back.click()
        QTest.qWait(20)
        self.assertIsNone(self.widget.open_collection)
        self.assertEqual(len(self.listings), 1)
        self.assertTrue(self.widget.collection_header.isHidden())

        self.widget._set_collection(COLLECTIONS[1])
        self.widget.asset_type.setCurrentIndex(self.widget.asset_type.findData("model"))
        QTest.qWait(20)
        self.assertIsNone(self.widget.open_collection)
        self.assertEqual(self.requests[-1][2], "model")
        self.assertNotIn("collection", self.requests[-1][3]["filters"])

    def test_collection_searches_share_one_thumbnail_cache(self):
        from bk_houdini import client

        self.assertEqual(client.search_cache_name("model"), "model")
        self.assertEqual(client.search_cache_name("model,hdr"), "collection_assets")
        url = client.build_search_url(
            "https://example.test",
            "",
            "model,material,scene,hdr",
            False,
            options={"filters": {"collection": "u1"}},
        )
        self.assertIn("asset_type:model,material,scene,hdr", url)
        self.assertIn("collection:u1", url)


class BlenderParityTests(unittest.TestCase):
    def setUp(self):
        from bk_houdini import auth, client

        self.app = QApplication.instance() or QApplication([])
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.bridge = FakeAccountBridge()
        self.patches = [
            patch.object(
                auth, "_session_path", return_value=self.root / "session.json"
            ),
            patch.object(
                auth,
                "blender_preferences_path",
                return_value=self.root / "config" / "preferences.json",
            ),
            patch.object(client, "bridge", return_value=self.bridge),
            patch.object(auth, "_account", None),
        ]
        for active in self.patches:
            active.start()
        client.set_api_key("")

    def tearDown(self):
        from bk_houdini import client

        for active in reversed(self.patches):
            active.stop()
        client.set_api_key("")
        self.directory.cleanup()

    # Client integration ------------------------------------------------------

    def test_thumbnail_bookmark_badge_toggles_account_bookmark(self):
        from bk_houdini import auth, browser, client, settings

        bridge = FakeBrowserBridge()
        requests = []
        bridge.search_requested.connect(lambda *args: requests.append(args))
        with (
            patch.object(client, "bridge", return_value=bridge),
            patch.object(browser.client, "bridge", return_value=bridge),
            patch.object(settings, "_path", return_value=self.root / "prefs.json"),
        ):
            account = auth.account()
            account._write_tokens({"access_token": "t", "refresh_token": "r"})
            widget = browser.Browser()
            widget.resize(900, 600)
            widget.show()
            QTest.qWait(20)
            bridge.results.emit(
                requests[-1][0],
                {
                    "results": [{"assetBaseId": "base", "id": "version", "name": "A"}],
                    "count": 1,
                    "next": None,
                },
            )
            QTest.qWait(20)
            grid = widget.grid
            item = grid.item(0)
            badge = grid.bookmark_badge_rect(item)
            thumbnail = grid.visualItemRect(item)
            self.assertTrue(thumbnail.contains(badge))
            self.assertFalse(account.is_bookmarked("version"))

            # A click on the thumbnail itself only selects.
            QTest.mouseClick(grid.viewport(), Qt.LeftButton, pos=thumbnail.center())
            self.assertFalse(account.is_bookmarked("version"))

            grid.clearSelection()
            QTest.mouseClick(grid.viewport(), Qt.LeftButton, pos=badge.center())
            self.assertTrue(account.is_bookmarked("version"))
            self.assertEqual(
                bridge.posts[-1],
                (
                    "/ratings/send_rating",
                    {
                        "asset_id": "version",
                        "rating_type": "bookmarks",
                        "rating_value": 1.0,
                    },
                ),
            )
            self.assertEqual(grid.selectedItems(), [])
            QTest.mouseClick(grid.viewport(), Qt.LeftButton, pos=badge.center())
            self.assertFalse(account.is_bookmarked("version"))
            widget.close()

    def test_versions_and_launch_arguments_match_blender(self):
        import bk_houdini
        from bk_houdini import client

        with patch.object(bk_houdini, "__version__", "0.1.2512051230-alpha"):
            self.assertEqual(client.addon_version(), "0.1.2512051230")
        with patch.object(bk_houdini, "__version__", "dev"):
            self.assertEqual(client.addon_version(), client.DEV_VERSION)
        client.set_api_key("token")
        data = client.report_data()
        self.assertEqual(data["api_key"], "token")
        self.assertEqual(data["software"], "Houdini")
        self.assertEqual(data["software_version"], hou.applicationVersionString())
        arguments = client.launch_arguments(
            "bk_client",
            62485,
            {
                "server": "https://www.blendkit.com",
                "global_dir": "D:/blendkit",
                "proxy_which": "CUSTOM",
                "proxy_address": "http://proxy:8080",
                "ssl_context": "DISABLED",
            },
        )
        pairs = dict(zip(arguments[1::2], arguments[2::2]))
        self.assertEqual(pairs["--global_dir"], "D:/blendkit")
        self.assertEqual(pairs["--proxy_which"], "CUSTOM")
        self.assertEqual(pairs["--proxy_address"], "http://proxy:8080")
        self.assertEqual(pairs["--ssl_context"], "DISABLED")
        self.assertEqual(pairs["--software"], "Houdini")
        self.assertEqual(pairs["--version"], client.addon_version())
        system = dict(
            zip(
                *[iter(client.launch_arguments("x", 1, {"proxy_address": "a"})[1:])] * 2
            )
        )
        self.assertEqual(system["--proxy_which"], "SYSTEM")
        self.assertEqual(system["--proxy_address"], "")
        self.assertNotIn("--global_dir", system)

    def test_search_url_supports_categories_hdris_and_bookmarks(self):
        from bk_houdini.client import build_search_url

        def tokens(asset_type, options, query=""):
            url = build_search_url(
                "https://www.blendkit.com", query, asset_type, False, "", options
            )
            return parse_qs(urlsplit(url).query)["query"][0].split()

        category = tokens("model", {"category": "furniture"})
        self.assertIn("category_subtree:furniture", category)
        self.assertIn("order:-score,_score", category)
        self.assertNotIn(
            "category_subtree:model", tokens("model", {"category": "model"})
        )
        hdr = tokens(
            "hdr",
            {
                "filters": {
                    "trueHDR": True,
                    "modelStyle": "REALISTIC",
                    "bookmarks_rating": 1,
                    "textureResolutionMax_gte": 1024,
                }
            },
        )
        self.assertIn("trueHDR:True", hdr)
        self.assertIn("bookmarks_rating:1", hdr)
        self.assertIn("textureResolutionMax_gte:1024", hdr)
        self.assertFalse(any(token.startswith("modelStyle") for token in hdr))
        self.assertFalse(
            any(
                token.startswith("trueHDR")
                for token in tokens("model", {"filters": {"trueHDR": True}})
            )
        )

    def test_worker_forwards_account_tasks_and_polls_slowly_when_idle(self):
        from bk_houdini import client

        worker = client._Worker()
        worker.port, worker.api_version = 1234, "v1.13"
        worker.timer = Mock()
        received = []
        worker.task_received.connect(received.append)
        tasks = [
            {"task_id": "a", "task_type": "login", "status": "finished"},
            {"task_id": "b", "task_type": "categories_update", "status": "finished"},
            {"task_id": "c", "task_type": "thumbnail_download", "status": "created"},
            {"task_id": "d", "task_type": "search", "status": "running"},
        ]
        with patch.object(client, "_request", return_value=tasks):
            worker.poll()
        self.assertEqual([task["task_id"] for task in received], ["a", "b"])
        worker.timer.setInterval.assert_called_with(client.IDLE_POLL_MS)
        worker.pending["search"] = "request"
        worker._update_interval()
        worker.timer.setInterval.assert_called_with(client.ACTIVE_POLL_MS)

    # Account -----------------------------------------------------------------

    def test_blender_session_is_imported_and_login_url_uses_pkce(self):
        import base64
        import hashlib
        import json
        import time

        from bk_houdini import auth

        preferences = self.root / "config" / "preferences.json"
        preferences.parent.mkdir()
        preferences.write_text(
            json.dumps(
                {
                    "api_key": "blender-token",
                    "api_key_refresh": "refresh",
                    "api_key_timeout": int(time.time()) + 3600,
                    "global_dir": "unrelated",
                }
            ),
            encoding="utf-8",
        )
        self.assertEqual(auth.load_session().api_key, "blender-token")
        verifier, challenge = auth.generate_pkce_pair()
        expected = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()
        ).decode()
        self.assertEqual(challenge, expected.rstrip("="))
        url = auth.authorize_url("https://www.blendkit.com/", 62485, "s", "c", "1")
        query = parse_qs(urlsplit(url).query)
        self.assertEqual(query["client_id"], [auth.CLIENT_ID])
        self.assertEqual(
            query["redirect_uri"], ["http://localhost:62485/consumer/exchange/"]
        )
        self.assertEqual(query["code_challenge_method"], ["S256"])
        signup = auth.authorize_url("https://www.blendkit.com", 1, "s", "c", "1", True)
        self.assertTrue(
            signup.startswith("https://www.blendkit.com/accounts/register/")
        )

    def test_login_logout_and_refresh_tasks_update_shared_session(self):
        import json
        import time

        from bk_houdini import auth, client

        account = auth.account()
        self.assertFalse(account.logged_in)
        changes = []
        account.changed.connect(lambda: changes.append(True))
        account.login()
        self.assertTrue(account.login_attempt)
        # Login completed in Blender (or here): the Client broadcasts the tokens.
        self.bridge.task_received.emit(
            {
                "task_type": "login",
                "status": "finished",
                "result": {
                    "access_token": "token",
                    "refresh_token": "refresh",
                    "expires_in": 3600,
                },
            }
        )
        self.assertTrue(account.logged_in)
        self.assertEqual(client.api_key(), "token")
        stored = json.loads((self.root / "session.json").read_text(encoding="utf-8"))
        self.assertEqual(stored["api_key_refresh"], "refresh")
        self.assertIn(("/profiles/get_user_profile", {}), self.bridge.posts)
        self.assertTrue(changes)
        # Expires within three days: a refresh is requested once.
        self.bridge.posts.clear()
        self.assertTrue(account.ensure_refresh())
        self.assertTrue(account.ensure_refresh())
        self.assertEqual(
            self.bridge.posts, [("/refresh_token", {"refresh_token": "refresh"})]
        )
        # Another application's refresh failure is ignored; ours requiring re-login clears.
        account.refresh_in_flight = False
        self.bridge.task_received.emit(
            {"task_type": "login", "status": "error", "result": {"refresh_error": True}}
        )
        self.assertTrue(account.logged_in)
        account.refresh_in_flight = True
        self.bridge.task_received.emit(
            {
                "task_type": "login",
                "status": "error",
                "result": {"refresh_error": True, "reauth_required": True},
            }
        )
        self.assertFalse(account.logged_in)
        self.assertEqual(client.api_key(), "")
        # A fresh token is not refreshed; logout elsewhere logs out here too.
        account._write_tokens(
            {"access_token": "t2", "refresh_token": "r2", "expires_in": 30 * 86400}
        )
        self.assertGreater(account.session.api_key_timeout, time.time())
        self.bridge.posts.clear()
        self.assertFalse(account.ensure_refresh())
        self.bridge.task_received.emit(
            {"task_type": "oauth2/logout", "status": "finished"}
        )
        self.assertFalse(account.logged_in)
        self.assertFalse(auth.load_session().api_key)

    def test_ratings_bookmarks_comments_and_categories(self):
        from bk_houdini import auth

        account = auth.account()
        with self.assertRaises(RuntimeError):
            account.send_rating("version", "quality", 5)
        account._write_tokens({"access_token": "t", "refresh_token": "r"})
        self.bridge.posts.clear()
        self.bridge.task_received.emit(
            {
                "task_type": "ratings/get_bookmarks",
                "status": "finished",
                "result": {"results": [{"id": "bookmarked"}]},
            }
        )
        self.assertTrue(account.is_bookmarked("bookmarked"))
        account.set_bookmark("version", True)
        self.assertTrue(account.is_bookmarked("version"))
        account.send_rating("version", "quality", 8)
        self.assertEqual(
            self.bridge.posts[-1],
            (
                "/ratings/send_rating",
                {"asset_id": "version", "rating_type": "quality", "rating_value": 8.0},
            ),
        )
        with self.assertRaises(ValueError):
            account.send_rating("version", "competition", 1)
        updated = []
        account.rating_changed.connect(updated.append)
        self.bridge.task_received.emit(
            {
                "task_type": "ratings/get_rating",
                "status": "finished",
                "data": {"asset_id": "other"},
                "result": {
                    "results": [
                        {"ratingType": "quality", "score": 7},
                        {"ratingType": "nodevember", "score": 1},
                    ]
                },
            }
        )
        self.assertEqual(account.ratings["other"], {"quality": 7})
        self.assertEqual(updated, ["other"])
        self.bridge.task_received.emit(
            {
                "task_type": "comments/get_comments",
                "status": "finished",
                "data": {"asset_id": "base"},
                "result": {"results": [{"comment": "Nice", "userName": "A"}]},
            }
        )
        self.assertEqual(account.comments["base"][0]["comment"], "Nice")
        account.post_comment("base", " Great asset ")
        self.assertEqual(self.bridge.posts[-1][1]["comment_text"], "Great asset")
        self.bridge.task_received.emit(
            {
                "task_type": "ratings/get_not_used_reasons",
                "status": "finished",
                "result": {"results": [{"id": 3, "label": "Too heavy"}]},
            }
        )
        self.assertEqual(account.not_used_reasons[0]["id"], 3)
        categories = [
            {
                "slug": "model",
                "children": [
                    {
                        "name": "Furniture",
                        "slug": "furniture",
                        "children": [{"name": "Chairs", "slug": "chairs"}],
                    },
                ],
            }
        ]
        self.bridge.task_received.emit(
            {
                "task_type": "categories_update",
                "status": "finished",
                "result": categories,
            }
        )
        from bk_houdini.browser import asset_categories

        self.assertEqual(
            asset_categories(account.categories, "model"),
            [("Furniture", "furniture"), ("    Chairs", "chairs")],
        )
        self.assertEqual(asset_categories(account.categories, "hdr"), [])
        self.bridge.opted_out = True
        self.assertFalse(account.report_usages({"scene": "x"}))

    def test_clipboard_text_from_website_selects_type_and_query(self):
        from bk_houdini.browser import parse_clipboard

        base = "asset_base_id:54ff5c85-2c73-49e9-ba80-aec18616a408"
        self.assertEqual(
            parse_clipboard(f"{base} asset_type:hdr"),
            ("hdr", base),
        )
        self.assertEqual(parse_clipboard(f"{base} asset_type:Model"), ("model", base))
        self.assertIsNone(parse_clipboard(f"{base} asset_type:brush"))
        self.assertIsNone(parse_clipboard("hello asset_type:model"))
        self.assertIsNone(parse_clipboard(base))

    # Settings / support ------------------------------------------------------

    def test_network_settings_and_update_check(self):
        from bk_houdini import settings

        with patch.object(settings, "_path", return_value=self.root / "prefs.json"):
            prefs = settings.Preferences(proxy_which="CUSTOM", proxy_address="proxy")
            with self.assertRaises(ValueError):
                settings.save(prefs)
            prefs.proxy_address = "http://proxy:3128"
            settings.save(prefs)
            loaded = settings.load()
            self.assertEqual(loaded.proxy_address, "http://proxy:3128")
            self.assertEqual(settings.client_options(loaded)["proxy_which"], "CUSTOM")
        releases = [
            {"tag_name": "v0.1.2512010000", "html_url": "old"},
            {"tag_name": "v0.1.2512090000", "html_url": "new"},
            {"tag_name": "v0.1.2512080000", "html_url": "mid", "draft": True},
            {"tag_name": "nightly"},
        ]
        self.assertEqual(
            settings.newer_release("0.1.2512050000", releases)["html_url"], "new"
        )
        self.assertIsNone(settings.newer_release("0.1.2512100000", releases))
        self.assertIn("Houdini:", settings.environment_info())

    # Scene assets / HDRIs -----------------------------------------------------

    @needs_houdini
    def test_hdri_download_skips_conversion_and_reuses_existing_import(self):
        from bk_houdini import download, hdri, scene_assets, settings

        operations = []
        self.bridge.operation_requested.connect(lambda *args: operations.append(args))
        image = self.root / "sky_2K.exr"
        image.write_bytes(b"exr")
        asset = {
            "assetType": "hdr",
            "id": "sky-version",
            "assetBaseId": "sky",
            "name": "Sky",
        }
        job = download.AssetDownload(
            asset, settings.Preferences(global_dir=str(self.root))
        )
        finished = []
        job.finished.connect(finished.append)
        job.start()
        self.assertEqual(operations[-1][1], "/assets/download")
        self.bridge.task_updated.emit(
            job.request_id,
            {"status": "finished", "result": {"file_paths": [str(image)]}},
        )
        self.assertEqual(finished, [str(image)])
        self.assertEqual(len(operations), 1)
        parent = hou.node("/stage").createNode("subnet")
        try:
            dome = hdri.import_solaris(str(image), parent, asset=asset)
            self.assertEqual(dome.type().name().split("::")[0], "domelight")
            self.assertEqual(hdri.dome_texture_parm(dome).eval(), str(image.resolve()))
            self.assertEqual(dome.userData("blendkit.resolution"), "2048")
            self.assertEqual(parent.displayNode().type().name(), "merge")
            self.assertEqual(
                scene_assets.existing_source(asset, "2048"), str(image.resolve())
            )
            self.assertIsNone(scene_assets.existing_source(asset, "4096"))
            # A second HDRI swaps the image of the existing Blendkit Dome Light.
            other = self.root / "night.exr"
            other.write_bytes(b"exr")
            again = hdri.import_solaris(
                str(other), parent, asset={**asset, "id": "night", "name": "Night"}
            )
            self.assertEqual(again, dome)
            self.assertEqual(hdri.dome_texture_parm(dome).eval(), str(other.resolve()))
            # Reuse: a new download of a version already in the scene skips the Client.
            reuse = download.AssetDownload(
                {**asset, "id": "night"},
                settings.Preferences(global_dir=str(self.root)),
            )
            download.RESOLUTION_BY_PATH[str(other.resolve())] = "2048"
            dome.setUserData("blendkit.resolution", "2048")
            reused = []
            reuse.finished.connect(reused.append)
            reuse.start()
            loop = QEventLoop()
            QTimer.singleShot(50, loop.quit)
            loop.exec()
            self.assertEqual(reused, [str(other.resolve())])
            self.assertEqual(len(operations), 1)
        finally:
            parent.destroy()
        envlight = hdri.import_obj(str(image), hou.node("/obj"), asset=asset)
        try:
            self.assertEqual(envlight.parm("env_map").eval(), str(image.resolve()))
            self.assertEqual(
                hdri.import_obj(str(image), hou.node("/obj"), asset=asset), envlight
            )
        finally:
            envlight.destroy()

    @needs_houdini
    def test_overbright_hdris_are_lowered_for_the_viewport(self):
        import numpy as np
        import OpenImageIO as oiio
        from bk_houdini import hdri, scene_assets

        def write(name, brightest):
            pixels = np.full((4, 8, 3), 0.5, dtype=np.float32)
            pixels[1, 2] = brightest
            image = oiio.ImageBuf(oiio.ImageSpec(8, 4, 3, oiio.HALF))
            image.set_pixels(image.roi, pixels)
            path = self.root / name
            self.assertTrue(image.write(str(path)), image.geterror())
            return path

        normal, sunny = write("normal.exr", 50_000), write("sunny.exr", np.inf)
        self.assertEqual(hdri.viewport_image(str(normal)), str(normal))
        lowered = hdri.viewport_image(str(sunny))
        self.assertEqual(lowered, str(self.root / "sunny.viewport.exr"))
        pixels = oiio.ImageBuf(lowered).get_pixels(oiio.FLOAT)
        self.assertLessEqual(pixels.max(), hdri.MAX_RADIANCE)
        self.assertGreater(pixels.max(), 59_000)
        self.assertEqual(pixels[0, 0, 0], 0.5)

        asset = {"assetType": "hdr", "id": "v", "assetBaseId": "b", "name": "Sun"}
        parent = hou.node("/stage").createNode("subnet")
        try:
            dome = hdri.import_solaris(str(sunny), parent, asset=asset)
            self.assertEqual(
                Path(hdri.dome_texture_parm(dome).eval()), Path(lowered).resolve()
            )
            source = str(sunny.resolve())
            self.assertEqual(dome.userData("blendkit.source_usd"), source)
            other = write("other.exr", np.inf)
            scene_assets.replace_source(source, other, "4096")
            self.assertEqual(
                Path(hdri.dome_texture_parm(dome).eval()).name, "other.viewport.exr"
            )
        finally:
            parent.destroy()

    @needs_houdini
    def test_usage_reports_and_resolution_swap(self):
        from bk_houdini import scene_assets
        from bk_houdini.import_usd import import_usd

        path = self.root / "chair_2K.usda"
        stage = Usd.Stage.CreateNew(str(path))
        UsdGeom.Cube.Define(stage, "/Chair")
        stage.GetRootLayer().Save()
        swapped = self.root / "chair_4K.usda"
        swapped.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        asset = {
            "assetType": "model",
            "id": "chair-v",
            "assetBaseId": "chair",
            "name": "Chair",
        }
        parent = hou.node("/stage").createNode("subnet")
        root = hou.node("/")
        previous_uuid = root.userData(scene_assets.SCENE_UUID_KEY)
        try:
            first = import_usd(str(path), parent, asset=asset)
            import_usd(str(path), parent, asset=asset)
            counts = scene_assets.collect_present_assets()
            self.assertEqual(counts.get("chair"), 2)
            self.assertIn("chair-v", first.userData("blendkit.asset_data"))
            self.assertEqual(scene_assets.asset_from_node(first)["id"], "chair-v")
            report = scene_assets.build_report("save", {"chair": 2}, now=10)
            self.assertEqual(
                report["assetusageSet"],
                [{"asset": "chair", "usageCount": 2, "proximitySet": []}],
            )
            self.assertTrue(report["scene"])
            self.assertIsNone(scene_assets.build_report("save", {"chair": 2}, now=20))
            self.assertIsNotNone(
                scene_assets.build_report("save", {"chair": 1}, now=30)
            )
            self.assertIsNotNone(
                scene_assets.build_report(
                    "save",
                    {"chair": 1},
                    now=30 + scene_assets.SAVE_REPORT_HEARTBEAT_SECONDS,
                )
            )
            first.bypass(True)
            self.assertEqual(scene_assets.collect_present_assets().get("chair"), 1)
            changed = scene_assets.replace_source(str(path), str(swapped), "4096")
            self.assertEqual(changed, 2)
            self.assertEqual(first.parm("filepath1").eval(), str(swapped.resolve()))
            self.assertEqual(first.userData("blendkit.resolution"), "4096")
            self.assertEqual(
                first.userData("blendkit.source_usd"), str(swapped.resolve())
            )
            with patch.object(hou, "selectedNodes", return_value=(first,)):
                self.assertEqual(scene_assets.selected_asset_node(), first)
        finally:
            parent.destroy()
            if previous_uuid:
                root.setUserData(scene_assets.SCENE_UUID_KEY, previous_uuid)
            else:
                root.destroyUserData(scene_assets.SCENE_UUID_KEY)

    def test_download_errors_name_the_asset_and_last_step(self):
        from bk_houdini import download, settings

        job = download.AssetDownload(
            {"assetType": "hdr", "id": "x", "name": "Sunset"},
            settings.Preferences(global_dir=str(self.root)),
        )
        failures = []
        job.failed.connect(failures.append)
        job.start()
        self.bridge.task_updated.emit(
            job.request_id,
            {"status": "running", "progress": 40, "message": "Downloading"},
        )
        self.bridge.task_updated.emit(
            job.request_id, {"status": "error", "message": "Disk full"}
        )
        self.assertEqual(len(failures), 1)
        self.assertIn("Sunset: Disk full", failures[0])
        self.assertIn("Downloading (40%)", failures[0])
        self.assertIn("Open Client log", failures[0])


class FakeCollectionsServer:
    """The parts of the collections API the module uses."""

    def __init__(self):
        self.collections = {
            "ropes": {"title": "Ropes", "assets": ["a1", "a2"], "revision": 1},
            "ships": {"title": "ships", "assets": [], "revision": 1},
        }
        self.foreign = ["theirs"]
        self.conflicts = 0
        self.refuse = ""
        self.puts = []

    def send(self, method, path, api_key, data=None):
        if "?" in path:
            return self._listing(*path.split("?"))
        if method == "POST":
            self.collections["new"] = {
                "title": data["title"],
                "assets": [],
                "revision": 1,
            }
            return {"uuid": "new", "title": data["title"]}
        collection = self.collections[path.split("/")[0]]
        if method == "PUT":
            self.puts.append(data)
            if self.refuse:
                raise self.error(400, {"detail": {"asset_uuids": [self.refuse]}})
            if self.conflicts:
                self.conflicts -= 1
                collection["assets"].append(f"other{self.conflicts}")
                collection["revision"] += 1
                raise self.error(409, {"detail": "The collection changed."})
            assert data["revision"] == collection["revision"]
            collection["assets"] = data["asset_uuids"]
            collection["revision"] += 1
        return {
            "revision": collection["revision"],
            "assetUuids": list(collection["assets"]),
        }

    def _listing(self, path, query):
        if path.startswith("containing/"):
            asset = path.split("/")[1]
            ids = self.foreign + [
                i for i, c in self.collections.items() if asset in c["assets"]
            ]
            return {"results": [{"uuid": i} for i in ids]}
        ids = sorted(self.collections, reverse=True)
        page = 1 if "page=2" in query else 0
        half = (len(ids) + 1) // 2
        results = [
            {
                "uuid": i,
                "title": self.collections[i]["title"],
                "itemCount": len(self.collections[i]["assets"]),
            }
            for i in (ids[half:] if page else ids[:half])
        ]
        return {
            "results": results,
            "next": "" if page else "https://proxy.test/x/?page=2&scope=mine",
        }

    @staticmethod
    def error(code, body):
        return urllib.error.HTTPError(
            "url", code, "refused", {}, io.BytesIO(json.dumps(body).encode())
        )


class CollectionMembershipTests(unittest.TestCase):
    def setUp(self):
        from bk_houdini import collection_membership as membership

        self.app = QApplication.instance() or QApplication([])
        self.server = FakeCollectionsServer()
        patcher = patch.object(membership, "_send", self.server.send)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.membership = membership
        membership.clear_cache()

    def test_load_ticks_the_users_collections_with_the_asset(self):
        entries = self.membership.load("a1", "key")
        self.assertEqual(
            [(e["id"], e["count"], e["contains"]) for e in entries],
            [("ropes", 2, True), ("ships", 0, False)],
        )

    def test_adding_and_removing_keep_the_other_assets(self):
        self.assertEqual(
            self.membership.set_in_collection("ropes", "a3", True, "key"), 3
        )
        self.assertEqual(self.server.collections["ropes"]["assets"], ["a1", "a2", "a3"])
        self.assertEqual(
            self.membership.set_in_collection("ropes", "a1", False, "key"), 2
        )
        self.assertEqual(self.server.collections["ropes"]["assets"], ["a2", "a3"])

    def test_nothing_is_saved_when_the_asset_is_there_already(self):
        self.assertEqual(
            self.membership.set_in_collection("ropes", "a1", True, "key"), 2
        )
        self.assertEqual(self.server.puts, [])

    def test_changes_made_elsewhere_are_kept(self):
        self.server.conflicts = 2
        self.membership.set_in_collection("ropes", "a3", True, "key")
        self.assertEqual(
            self.server.collections["ropes"]["assets"],
            ["a1", "a2", "other1", "other0", "a3"],
        )

    def test_endless_conflicts_are_reported(self):
        self.server.conflicts = 99
        with self.assertRaisesRegex(
            self.membership.CollectionError, "The collection changed"
        ):
            self.membership.set_in_collection("ropes", "a3", True, "key")

    def test_the_servers_explanation_is_shown(self):
        self.server.refuse = "This collection has too many assets."
        with self.assertRaisesRegex(self.membership.CollectionError, "too many assets"):
            self.membership.set_in_collection("ropes", "a3", True, "key")

    def test_a_created_collection_has_the_asset(self):
        self.membership.create("Castle", "a1", "key")
        self.assertEqual(
            self.server.collections["new"],
            {"title": "Castle", "assets": ["a1"], "revision": 2},
        )

    def _wait(self, condition):
        for _ in range(200):
            QTest.qWait(10)
            if condition():
                return
        self.fail("timed out waiting for the list")

    def _open(self):
        from bk_houdini.collections_popup import open_collections

        anchor = QWidget()
        self.addCleanup(anchor.deleteLater)
        popup = open_collections({"name": "Rope", "assetBaseId": "a1"}, anchor)
        self.counts = []
        popup.counted.connect(self.counts.append)
        self.addCleanup(popup.close)
        self._wait(lambda: popup.rows)
        return popup

    def _shown(self, popup):
        return [(row.text(), row.entry["count"], row.isChecked()) for row in popup.rows]

    def test_clicking_rows_adds_and_removes_the_asset(self):
        popup = self._open()
        self.assertEqual(self._shown(popup), [("Ropes", 2, True), ("ships", 0, False)])
        popup.rows[1].click()
        self._wait(lambda: self._shown(popup)[1] == ("ships", 1, True))
        popup.rows[0].click()
        self._wait(lambda: self._shown(popup)[0] == ("Ropes", 1, False))
        self.assertEqual(self.server.collections["ropes"]["assets"], ["a2"])
        self.assertEqual((self.counts[0], max(self.counts), self.counts[-1]), (1, 2, 1))

    def test_refused_change_is_unticked_and_explained(self):
        popup = self._open()
        self.server.refuse = "Too many assets."
        row = popup.rows[1]
        row.click()
        self._wait(lambda: popup.rows[1] is not row)
        self.assertFalse(popup.rows[1].isChecked())
        self.assertIn("Too many assets.", popup.status.text())

    def test_create_needs_a_name_and_ticks_the_new_collection(self):
        popup = self._open()
        popup.new_title.setText("  ")
        self.assertFalse(popup.create_button.isEnabled())
        popup.new_title.setText("Castle")
        popup.create_button.click()
        self._wait(lambda: len(popup.rows) == 3)
        self.assertIn(("Castle", 1, True), self._shown(popup))

    def test_long_lists_can_be_filtered(self):
        for index in range(20):
            self.server.collections[f"c{index}"] = {
                "title": f"Set {index}",
                "assets": [],
                "revision": 1,
            }
        popup = self._open()
        self.assertFalse(popup.filter.isHidden())
        popup.filter.setText("SET 1")
        shown = [row.text() for row in popup.rows if not row.isHidden()]
        self.assertEqual(len(shown), 11)
        self.assertTrue(all(title.startswith("Set 1") for title in shown))

    def test_loaded_collections_are_remembered_and_follow_changes(self):
        self.membership.load("a1", "key")
        self.server.collections["ships"]["title"] = "renamed elsewhere"
        self.assertEqual(self.membership.load("a1", "key")[1]["title"], "ships")
        self.membership.set_in_collection("ships", "a1", True, "key")
        known = self.membership.cached("a1", "key")
        self.assertEqual((known[1]["count"], known[1]["contains"]), (1, True))
        self.assertIsNone(self.membership.cached("a1", "another user"))
        self.assertIsNone(self.membership.cached("a2", "key"))
        self.membership.create("Castle", "a1", "key")
        self.assertEqual(len(self.membership.load("a1", "key")), 3)

    def test_preloaded_list_opens_at_once(self):
        popup = self._open()
        popup.close()
        from bk_houdini.collections_popup import open_collections

        anchor = QWidget()
        self.addCleanup(anchor.deleteLater)
        again = open_collections({"assetBaseId": "a1"}, anchor)
        self.addCleanup(again.close)
        self.assertEqual(len(again.rows), 2)
        self.assertTrue(again.status.isHidden())

    def test_list_loaded_before_a_change_was_saved_keeps_the_tick(self):
        popup = self._open()
        stale = self.membership.load("a1", popup._api_key)
        popup.rows[1].click()
        popup._loaded(stale, "")
        self.assertEqual([row.isChecked() for row in popup.rows], [True, True])
        self._wait(lambda: not popup._pending)
        self.assertEqual([row.isChecked() for row in popup.rows], [True, True])


if __name__ == "__main__":
    unittest.main()
