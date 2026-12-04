import json
import tempfile
import unittest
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


if __name__ == "__main__":
    unittest.main()
