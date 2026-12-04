"""Integration tests; run with Houdini's hython."""

import io
import subprocess
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import hou
from bk_houdini.bk_proxor import prx_format
from bk_houdini.import_usd import import_usd
from pxr import Usd, UsdGeom, UsdShade
from qtpy import API_NAME
from qtpy.QtCore import QEvent, QObject, QPoint, QPointF, Qt, Signal
from qtpy.QtGui import QColor, QMouseEvent, QPixmap
from qtpy.QtTest import QTest
from qtpy.QtWidgets import QApplication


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

            first = import_usd(path)
            second = import_usd(path)
            try:
                self.assertEqual(second.input(0), first)
                self.assertTrue(
                    second.stage().GetPrimAtPath("/Blendkit/blendkit_asset/Cube")
                )
                self.assertTrue(
                    second.stage().GetPrimAtPath("/Blendkit/blendkit_asset1/Cube")
                )
                material = second.stage().GetPrimAtPath(
                    "/Blendkit/blendkit_asset/Materials/Surface"
                )
                self.assertEqual(
                    material.GetAttribute("info:id").Get(),
                    "ND_standard_surface_surfaceshader",
                )
                self.assertEqual(second.errors(), ())
            finally:
                second.destroy()
                first.destroy()

    def test_missing_file_does_not_create_node(self):
        stage = hou.node("/stage")
        before = len(stage.children())
        with self.assertRaises(FileNotFoundError):
            import_usd("missing.usd")
        self.assertEqual(len(stage.children()), before)

    def test_invalid_usd_does_not_leave_a_node(self):
        stage = hou.node("/stage")
        before = len(stage.children())
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "invalid.usda"
            path.write_text("not usd", encoding="utf-8")
            with self.assertRaises(ValueError):
                import_usd(str(path))
        self.assertEqual(len(stage.children()), before)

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
                    self.assertTrue(second.stage().GetPrimAtPath(root_path + "/Cube"))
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


class BrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_preferences_roundtrip_and_reject_invalid_values(self):
        from bk_houdini import settings

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "prefs.json"
            with patch.object(settings, "_path", return_value=path):
                prefs = settings.Preferences(160, directory, True)
                settings.save(prefs)
                self.assertEqual(settings.load(), prefs)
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
        grid.drag_requested.connect(drags.append)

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
        finally:
            grid.close()
            grid.deleteLater()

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
            bridge.operation_requested.emit.assert_not_called()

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
            self.assertAlmostEqual(point.attribValue("Alpha"), 1 - height * 0.55)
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
        self.assertLessEqual(max(visible_heights), 2.2)
        self.assertTrue(
            any(abs(point.position()[1] - 2.2) < 1e-5 for point in half_mesh.points())
        )
        self.assertEqual(half_mesh.boundingBox(), mesh.boundingBox())
        for point in half_mesh.points():
            height = point.position()[1] / 4
            if height >= 0.55:
                self.assertAlmostEqual(point.attribValue("Alpha"), 0)
            elif height <= 0.45:
                self.assertAlmostEqual(point.attribValue("Alpha"), 1 - height * 0.55)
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

    def test_surface_pick_and_ground_fallback(self):
        from bk_houdini.placement import pick_surface

        viewport = Mock()
        viewport.queryWorldPositionAndNormal.return_value = ((1, 2, 3), (0, 0, 1), True)
        position, normal, valid = pick_surface(None, viewport, 10, 20)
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
        session.closed, session.closing = False, False
        session.dragging, session.cursor_set = True, True
        session.previous_state = "select"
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
                {"assetType": "model", "id": "version", "name": "Chair"},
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
            bridge.task_updated.emit(
                job.request_id,
                {"status": "finished", "result": {"file_paths": [str(blend)]}},
            )
            self.assertEqual(operations[-1][1], "/tools/run")
            self.assertEqual(operations[-1][2]["script_id"], "export_usd")
            self.assertEqual(
                operations[-1][2]["blender_exe_path"], str(executable.resolve())
            )
            self.assertTrue(operations[-1][2]["params"]["export_mtlx"])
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
                count = len(parent.children())
                with self.assertRaisesRegex(ValueError, "no longer exists"):
                    place_usd(material_path, parent, material_target="/Missing")
                self.assertEqual(len(parent.children()), count)
                self.assertEqual(parent.displayNode(), node)
            finally:
                parent.destroy()


if __name__ == "__main__":
    unittest.main()
