import ast
import hashlib
import io
import json
import stat
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from subprocess import CalledProcessError, CompletedProcess
from unittest.mock import patch
from zipfile import ZipFile

import dev


class PackageTests(unittest.TestCase):
    def test_find_hython_uses_newest_supported_default_installation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "Side Effects Software"
            for version in ("21.0.999", "22.0.466", "22.1.1"):
                binary = root / f"Houdini {version}" / "bin" / "hython.exe"
                binary.parent.mkdir(parents=True)
                binary.touch()
            with (
                patch("dev.sys.platform", "win32"),
                patch.dict("dev.os.environ", {"PROGRAMFILES": directory}, clear=True),
                patch("dev.shutil.which", return_value=None),
            ):
                self.assertEqual(
                    dev.find_hython(),
                    root / "Houdini 22.1.1" / "bin" / "hython.exe",
                )

    def test_default_packages_comes_from_houdini(self):
        response = CompletedProcess(
            args=[],
            returncode=0,
            stdout='startup\nBK_HOUDINI_PREFS=[[22, 0], "prefs22.0"]\n',
            stderr="",
        )
        with patch("dev.subprocess.run", return_value=response):
            self.assertEqual(
                dev.default_packages(Path("hython")),
                Path("prefs22.0") / "packages",
            )

    def test_default_packages_reports_unsupported_or_failed_houdini(self):
        response = CompletedProcess(
            args=[],
            returncode=0,
            stdout='BK_HOUDINI_PREFS=[[21, 0], "prefs"]',
            stderr="",
        )
        with (
            patch("dev.subprocess.run", return_value=response),
            self.assertRaisesRegex(ValueError, r"22\+"),
        ):
            dev.default_packages(Path("hython"))
        with (
            patch(
                "dev.subprocess.run",
                side_effect=CalledProcessError(1, ["hython"], stderr="startup failed"),
            ),
            self.assertRaisesRegex(RuntimeError, "startup failed"),
        ):
            dev.default_packages(Path("hython"))

    def test_build_contains_portable_package(self):
        archive = dev.build()
        with ZipFile(archive) as package:
            self.assertEqual(
                json.loads(package.read("blendkit.json"))["hpath"],
                "$HOUDINI_PACKAGE_PATH/blendkit",
            )
            self.assertIn("blendkit/toolbar/blendkit.shelf", package.namelist())
            self.assertIn("LICENSE", package.namelist())
            self.assertIn("blendkit/MainMenuCommon.xml", package.namelist())
            self.assertIn("blendkit/python_panels/blendkit.pypanel", package.namelist())
            self.assertIn(
                "blendkit/scripts/python/bk_houdini/data/icons/locked.png",
                package.namelist(),
            )
            version = (
                (dev.CLIENT_DIR / "RESOLVED_VERSION")
                .read_text(encoding="utf-8")
                .strip()
                .lstrip("v")
            )
            client_name = dev.client_path(version).relative_to(dev.ROOT / "houdini")
            self.assertIn(
                (Path("blendkit") / client_name).as_posix(), package.namelist()
            )
            self.assertIn(
                "blendkit/scripts/python/bk_houdini/import_usd.py", package.namelist()
            )
            self.assertIn(
                "blendkit/scripts/python/bk_houdini/bk_proxor/prx_format.py",
                package.namelist(),
            )
            self.assertIn(
                "blendkit/scripts/python/bk_houdini/lib/qtpy/__init__.py",
                package.namelist(),
            )
            self.assertFalse(
                any("/bk_proxor/src/" in name for name in package.namelist())
            )
            self.assertFalse(any(name.endswith("/.git") for name in package.namelist()))

    def test_registration_is_safe_and_removable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            packages = root / "packages"
            with patch.object(dev, "DEV_PACKAGE", root / "out" / "blendkit_dev.json"):
                target = dev.register(packages)
                self.assertTrue(target.samefile(dev.DEV_PACKAGE))
                self.assertEqual(dev.register(packages), target)
                dev.unregister(packages)
                self.assertFalse(target.exists())
                target.write_text("other package", encoding="utf-8")
                with self.assertRaises(FileExistsError):
                    dev.register(packages)
                with self.assertRaises(RuntimeError):
                    dev.unregister(packages)
                self.assertEqual(target.read_text(encoding="utf-8"), "other package")

    def test_build_rejects_missing_proxor(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(dev, "PROXOR_SOURCE", Path(directory)),
            self.assertRaises(FileNotFoundError),
        ):
            dev.build()

    def test_build_rejects_missing_qtpy(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(dev, "LIB_DIR", Path(directory)),
            self.assertRaises(FileNotFoundError),
        ):
            dev.build()

    def test_build_rejects_missing_client_binary(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(dev, "CLIENT_DIR", Path(directory)),
        ):
            (Path(directory) / "RESOLVED_VERSION").write_text(
                "v1.13.15", encoding="utf-8"
            )
            with self.assertRaisesRegex(FileNotFoundError, "binary is missing"):
                dev.build()


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        plugin = self.root / "houdini" / "scripts" / "python" / "bk_houdini"
        source = plugin / "bk_proxor" / "src"
        lib = plugin / "lib"
        for path in (
            plugin / "__init__.py",
            source / "bk_proxor" / "prx_format.py",
            lib / "qtpy" / "__init__.py",
            lib / "packaging" / "__init__.py",
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# test package\n", encoding="utf-8")
        (self.root / "LICENSE").write_text("Test license", encoding="utf-8")
        (self.root / "pyproject.toml").write_text(
            '[project]\nversion = "0.1.0"\n', encoding="utf-8"
        )
        client_source = self.root / "bk_client" / "client"
        client_source.mkdir(parents=True)
        (client_source / "VERSION").write_text("1.13.15", encoding="utf-8")
        client_dir = self.root / "houdini" / "client"
        client_dir.mkdir(parents=True)
        (client_dir / "private-settings.json").write_text(
            "Do not ship", encoding="utf-8"
        )
        self.enterContext(
            patch.multiple(
                dev,
                ROOT=self.root,
                PROXOR_DIR=plugin / "bk_proxor",
                PROXOR_SOURCE=source,
                LIB_DIR=lib,
                CLIENT_DIR=client_dir,
                CLIENT_SOURCE=client_source,
            )
        )
        self.bundle = self.root / "bk_client.zip"
        with ZipFile(self.bundle, "w") as archive:
            archive.writestr("client/VERSION", "1.13.15")
            archive.writestr("client/tools/export_usd.py", "# exporter\n")
            for name in dev.CLIENT_BINARIES:
                archive.writestr("client/" + name, b"published binary")
        self.enterContext(
            patch(
                "dev.subprocess.run",
                return_value=CompletedProcess([], 0, stdout="a" * 40 + "\n"),
            )
        )
        self.clock = self.enterContext(patch("dev.datetime"))
        self.clock.now.return_value = datetime(2026, 12, 5, 2, 20, tzinfo=UTC)

    def test_release_archives_version_stamp_signed_bundle_and_checksum(self):
        for channel, expected in (
            ("alpha", "0.1.2612050220-alpha"),
            ("stable", "0.1.2612050220"),
        ):
            with self.subTest(channel=channel):
                output = dev.release(channel, self.bundle)
                self.assertEqual(output.name, f"blendkit-houdini-{expected}.zip")
                with ZipFile(output) as archive:
                    tree = ast.parse(
                        archive.read(
                            "blendkit/scripts/python/bk_houdini/_build_version.py"
                        )
                    )
                    metadata = {
                        statement.targets[0].id: ast.literal_eval(statement.value)
                        for statement in tree.body
                        if isinstance(statement, ast.Assign)
                    }
                    self.assertEqual(metadata["VERSION"], expected)
                    self.assertEqual(metadata["CHANNEL"], channel)
                    self.assertEqual(metadata["GIT_COMMIT"], "a" * 40)
                    self.assertIn("2026-12-05T02:20:00Z", metadata["BUILD_TIME"])
                    self.assertEqual(
                        archive.read("blendkit/client/RESOLVED_VERSION"), b"v1.13.15\n"
                    )
                    for name in dev.CLIENT_BINARIES:
                        entry = f"blendkit/client/v1.13.15/{name}"
                        self.assertEqual(archive.read(entry), b"published binary")
                        if not name.endswith(".exe"):
                            self.assertTrue(
                                archive.getinfo(entry).external_attr >> 16
                                & stat.S_IXUSR
                            )
                    self.assertIn(
                        "blendkit/client/v1.13.15/tools/export_usd.py",
                        archive.namelist(),
                    )
                    self.assertIn(
                        "blendkit/scripts/python/bk_houdini/bk_proxor/prx_format.py",
                        archive.namelist(),
                    )
                    self.assertFalse(
                        any("private-settings" in name for name in archive.namelist())
                    )
                    self.assertIn("Houdini 22+", archive.read("INSTALL.txt").decode())
                self.assertEqual(
                    (output.parent / "SHA256SUMS.txt").read_text().split()[0],
                    hashlib.sha256(output.read_bytes()).hexdigest(),
                )
        self.assertFalse(
            (self.root / "houdini/scripts/python/bk_houdini/_build_version.py").exists()
        )
        with self.assertRaisesRegex(ValueError, "Invalid release channel"):
            dev.release("unknown", self.bundle)
        self.assertEqual(
            dev.compute_version("alpha", "0.1.2612050221-alpha"),
            "0.1.2612050221-alpha",
        )
        with self.assertRaisesRegex(ValueError, "Invalid stable release version"):
            dev.compute_version("stable", "0.1.2612050221-alpha")

    def test_release_raises_minor_of_last_stable(self):
        tags = "v0.2.2612221823\nv0.10.2612221823\nv0.11.2612221900-alpha\nv0.9\n"
        with patch(
            "dev.subprocess.run", return_value=CompletedProcess([], 0, stdout=tags)
        ):
            self.assertEqual(dev.compute_version("stable"), "0.11.2612050220")
            self.assertEqual(dev.compute_version("alpha"), "0.11.2612050220-alpha")
            self.assertEqual(dev.next_release_base("1.0"), "1.0")

    def test_client_pin_matches_submodule(self):
        root = Path(__file__).resolve().parents[1]
        version = (root / "bk_client" / "client" / "VERSION").read_text(
            encoding="utf-8"
        )
        self.assertEqual(
            dev.read_client_version_pin(), "v" + version.strip().rpartition(".")[0]
        )

    def test_invalid_client_pin_is_rejected(self):
        module = self.root / "client.py"
        module.write_text('CLIENT_VERSION = "latest"\n', encoding="utf-8")
        with (
            patch("dev.CLIENT_MODULE", module),
            self.assertRaisesRegex(ValueError, "CLIENT_VERSION"),
        ):
            dev.read_client_version_pin()

    @patch("dev.read_client_version_pin", return_value="v1.13")
    def test_release_download_uses_latest_stable_minor_and_checks_integrity(self, _pin):
        payload = self.bundle.read_bytes()
        asset = {
            "name": "bk_client.zip",
            "browser_download_url": "https://github.com/signed-bundle",
            "digest": "sha256:" + hashlib.sha256(payload).hexdigest(),
        }
        releases = [
            {"tag_name": "v1.13.99", "prerelease": True},
            {"tag_name": "v1.14.1"},
            {"tag_name": "v1.13.10", "assets": [asset]},
            {"tag_name": "v1.13.15", "assets": [asset]},
        ]
        destination = self.root / "download.zip"
        with (
            patch("dev._github_json", return_value=releases),
            patch(
                "dev.urllib.request.urlopen", return_value=io.BytesIO(payload)
            ) as download,
            patch.dict("dev.os.environ", {"GITHUB_TOKEN": "test-token"}),
        ):
            dev.download_client_release(destination)
            self.assertEqual(destination.read_bytes(), payload)
            self.assertFalse(download.call_args.args[0].has_header("Authorization"))
        asset["digest"] = "sha256:wrong"
        with (
            patch("dev._github_json", return_value=releases),
            patch("dev.urllib.request.urlopen", return_value=io.BytesIO(payload)),
            self.assertRaisesRegex(ValueError, "checksum"),
        ):
            dev.download_client_release(destination)
        releases[-1]["assets"] = []
        with (
            patch("dev._github_json", return_value=releases),
            patch("dev.urllib.request.urlopen") as download,
            self.assertRaisesRegex(RuntimeError, "has no bk_client.zip"),
        ):
            dev.download_client_release(destination)
        download.assert_not_called()

    def test_release_rejects_incomplete_or_unsafe_client_bundles(self):
        for name, expected in (
            ("client/../../escape", "Invalid Client bundle path"),
            ("client/tools/export_usd.py", "missing binaries"),
        ):
            with self.subTest(name=name):
                invalid = self.root / "invalid.zip"
                with ZipFile(invalid, "w") as archive:
                    archive.writestr("client/VERSION", "1.13.15")
                    archive.writestr(name, "payload")
                with self.assertRaisesRegex(ValueError, expected):
                    dev.release("alpha", invalid)
                self.assertFalse((self.root / "out").exists())


if __name__ == "__main__":
    unittest.main()
