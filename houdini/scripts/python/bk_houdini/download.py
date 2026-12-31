"""Download through the shared Client and run its bundled USD/MaterialX recipe."""

import json
import logging
import math
import os
import re
import subprocess
import sys
import uuid
from functools import lru_cache
from pathlib import Path

from pxr import Tf, Usd, UsdShade
from qtpy.QtCore import QObject, QTimer, Signal

from . import client

RESOLUTIONS = {
    "512": "resolution_0_5K",
    "1024": "resolution_1K",
    "2048": "resolution_2K",
    "4096": "resolution_4K",
    "8192": "resolution_8K",
    "ORIGINAL": "ORIGINAL",
}
ASSET_TYPES = ("model", "scene", "material", "hdr")
HDR_EXTENSIONS = {".exr", ".hdr", ".hdri", ".png", ".jpg", ".jpeg", ".tif", ".tiff"}
# Resolution label of every file this session downloaded or converted, by path.
RESOLUTION_BY_PATH = {}
BLENDER_SETTINGS_HELP = (
    "Open Blendkit > Settings > Files and choose a Blender 5+ executable."
)
LOG = logging.getLogger(__name__)


EXPORT_FORMAT_VERSION = 10
"""Oldest bk_client ``export_usd`` layout accepted from the cache.

The recipe writes ``<stem>.export.json`` next to each export. A cached export
with no stamp or an older one predates fixes such as keeping every material
of a rigged mesh or the right textures in the UsdPreviewSurface materials that
large meshes show in the viewport, so it is deleted and exported again.
"""


def export_is_current(path):
    """Whether the export stamp next to *path* (.usd or .usda) is recent enough."""
    stamp = Path(path).with_suffix(".export.json")
    try:
        version = json.loads(stamp.read_text(encoding="utf-8")).get(
            "export_format_version", 0
        )
    except (OSError, ValueError, AttributeError):
        return False
    return isinstance(version, int) and version >= EXPORT_FORMAT_VERSION


def _discard_stale_export(path):
    """Delete a cached export made by an older recipe; True when one was removed."""
    outputs = [path, path.with_suffix(".usda")]
    if not any(p.is_file() for p in outputs) or export_is_current(path):
        return False
    for stale in [*outputs, path.with_suffix(".export.json")]:
        stale.unlink(missing_ok=True)
    LOG.info("Discarded USD exported by an older recipe: %s", path)
    return True


def _discard_empty_material_export(path):
    if not path.is_file():
        return False
    try:
        stage = Usd.Stage.Open(str(path))
    except Tf.ErrorException as exc:
        raise ValueError(f"Could not read cached material USD: {path}\n{exc}") from exc
    if stage is None:
        raise ValueError(f"Could not read cached material USD: {path}")
    if any(prim.IsA(UsdShade.Material) for prim in stage.Traverse()):
        return False
    LOG.warning("Re-exporting cached USD without materials: %s", path)
    path.unlink()
    wrapper = path.with_suffix(".usda")
    if wrapper.is_file():
        wrapper.unlink()
    return True


class BlenderConfigurationError(ValueError):
    """Blender is unavailable or unsuitable for asset conversion."""


@lru_cache(maxsize=8)
def _blender_version(path, mtime_ns, size):
    # Like Maya, strip the host's Python environment before running Blender.
    env = dict(os.environ)
    for variable in (
        "PYTHONHOME",
        "PYTHONPATH",
        "PYTHONSTARTUP",
        "PYTHONEXECUTABLE",
        "PYTHONNOUSERSITE",
        "PYTHONUSERBASE",
        "PYTHONDONTWRITEBYTECODE",
    ):
        env.pop(variable, None)
    try:
        process = subprocess.run(
            [path, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=env,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BlenderConfigurationError(
            f"Could not run Blender at:\n{path}\n\n{BLENDER_SETTINGS_HELP}"
        ) from exc
    match = re.search(r"Blender\s+(\d+)\.(\d+)(?:\.(\d+))?", process.stdout)
    if process.returncode != 0 or not match:
        raise BlenderConfigurationError(
            f"The selected program could not report a Blender version:\n{path}"
            f"\n\n{BLENDER_SETTINGS_HELP}"
        )
    return tuple(int(value or 0) for value in match.groups())


def validate_blender_executable(path):
    executable = Path(path).expanduser()
    if sys.platform == "darwin" and executable.suffix == ".app":
        executable /= Path("Contents") / "MacOS" / "Blender"
    if not executable.is_file():
        raise BlenderConfigurationError(
            f"Blender executable not found:\n{executable}\n\n{BLENDER_SETTINGS_HELP}"
        )
    try:
        executable = executable.resolve()
        stat = executable.stat()
    except OSError as exc:
        raise BlenderConfigurationError(
            f"Could not access Blender at:\n{executable}\n\n{BLENDER_SETTINGS_HELP}"
        ) from exc
    version = _blender_version(str(executable), stat.st_mtime_ns, stat.st_size)
    if version[0] < 5:
        raise BlenderConfigurationError(
            f"Blender {'.'.join(map(str, version))} is too old. "
            f"Asset import requires Blender 5.0 or newer.\n\n{BLENDER_SETTINGS_HELP}"
        )
    return str(executable)


def resolve_blender_executable(prefs):
    path = prefs.blender_exe.strip() or os.environ.get("BLENDER_PATH", "").strip()
    if path:
        return validate_blender_executable(path)
    snapshot = client.bridge().settings_snapshot or {}
    executables = snapshot.get("executables") or {}
    if not isinstance(executables, dict):
        raise BlenderConfigurationError(
            f"Could not read the Client's Blender settings.\n\n{BLENDER_SETTINGS_HELP}"
        )
    entries = executables.get("blender") or []
    if not isinstance(entries, list) or any(
        not isinstance(entry, dict) or not isinstance(entry.get("path"), str)
        for entry in entries
    ):
        raise BlenderConfigurationError(
            f"The Client returned invalid Blender paths.\n\n{BLENDER_SETTINGS_HELP}"
        )
    errors = []
    # The Client stores entries highest-version-first, as consumed by Maya.
    for entry in entries:
        try:
            return validate_blender_executable(entry["path"])
        except BlenderConfigurationError as exc:
            LOG.warning("Ignoring unusable Client Blender executable: %s", exc)
            errors.append(str(exc))
    if errors:
        raise BlenderConfigurationError(errors[0])
    raise BlenderConfigurationError(
        "Blender 5+ is not configured. It is needed to convert downloaded assets "
        f"to USD/MaterialX.\n\n{BLENDER_SETTINGS_HELP}"
    )


class AssetDownload(QObject):
    progress = Signal(str)
    progress_value = Signal(float)
    finished = Signal(str)
    failed = Signal(str)

    def __init__(self, asset, prefs, parent=None, *, blender_exe="", resolution=None):
        super().__init__(parent)
        self.asset = asset
        self.prefs = prefs
        self.blender_exe = blender_exe
        self.max_resolution = resolution or prefs.max_resolution
        self.request_id = str(uuid.uuid4())
        self.phase = "download"
        self.active = False
        self.last_status = ""
        self.last_progress = 0
        self.client = client.bridge()
        self.client.task_updated.connect(self._task)
        self.client.error.connect(self._error)

    def start(self):
        self.active = True
        if self.asset.get("assetType") not in ASSET_TYPES:
            self._error(
                self.request_id,
                "The asset has an unknown type. Import it again from the asset bar.",
            )
            return
        if self.asset["assetType"] != "hdr":
            try:
                self.blender_exe = (
                    validate_blender_executable(self.blender_exe)
                    if self.blender_exe
                    else resolve_blender_executable(self.prefs)
                )
            except (BlenderConfigurationError, OSError) as exc:
                self._error(self.request_id, str(exc))
                return
        if self.max_resolution not in RESOLUTIONS:
            self._error(self.request_id, f"Invalid resolution: {self.max_resolution}")
            return
        existing = self._existing_source()
        if existing:
            self.progress.emit("Reusing the copy already in this scene.")
            self.progress_value.emit(1.0)
            QTimer.singleShot(0, lambda: self._reuse(existing))
            return
        resolution = RESOLUTIONS[self.max_resolution]
        body = {
            "asset_data": self.asset,
            "download_dirs": [
                str(Path(self.prefs.cache_dir()) / (self.asset["assetType"] + "s"))
            ],
            "resolution": resolution,
            "PREFS": {
                "api_key": client.api_key(),
                "app_id": os.getpid(),
                "scene_id": str(uuid.uuid4()),
                "resolution": resolution,
                "unpack_files": False,
            },
        }
        self.progress.emit("Downloading...")
        self.progress_value.emit(0.0)
        self.client.operation_requested.emit(self.request_id, "/assets/download", body)

    def _existing_source(self):
        import hou

        from .scene_assets import existing_source

        try:
            source = existing_source(self.asset, self.max_resolution)
        except (OSError, ValueError, hou.Error) as exc:
            LOG.info("Could not look for an existing Blendkit import: %s", exc)
            return None
        # A USD placed before an export fix is converted again, not reused.
        is_usd = bool(source) and Path(source).suffix.lower() in {".usd", ".usda"}
        if is_usd and not export_is_current(source):
            return None
        return source

    def _reuse(self, path):
        if self.active:
            self.active = False
            self.finished.emit(path)

    def cancel(self):
        self.active = False
        self.client.cancel_requested.emit(self.request_id)

    def _task(self, request_id, task):
        if request_id != self.request_id or not self.active:
            return
        status = task.get("status")
        if status in {"error", "cancelled"}:
            self._error(request_id, task.get("message") or "Asset operation failed.")
            return
        self.last_status = str(task.get("message") or self.phase.title())
        if isinstance(task.get("progress"), (int, float)):
            self.last_progress = task["progress"]
        self.progress.emit(f"{self.last_status} ({task.get('progress', 0)}%)")
        try:
            if self.phase == "download":
                percent = task.get("progress", 0)
                if not isinstance(percent, (int, float)) or not math.isfinite(percent):
                    raise ValueError("Client returned invalid download progress.")
                amount = 1.0 if status == "finished" else percent / 100
                self.progress_value.emit(min(1.0, max(0.0, amount)))
            if status != "finished":
                return
            result = task["result"]
            if self.phase == "download":
                paths = result["file_paths"]
                if not isinstance(paths, list):
                    raise ValueError("Client returned invalid download paths.")
                if self.asset["assetType"] == "hdr":
                    image = next(
                        (
                            Path(path)
                            for path in paths
                            if Path(path).suffix.lower() in HDR_EXTENSIONS
                            and Path(path).is_file()
                        ),
                        None,
                    )
                    if image is None:
                        raise ValueError(
                            "Client did not return a downloaded HDR image."
                        )
                    self.active = False
                    RESOLUTION_BY_PATH[str(image.resolve())] = self.max_resolution
                    self.finished.emit(str(image))
                    return
                blend_path = next(
                    (
                        Path(path)
                        for path in paths
                        if Path(path).suffix.lower() == ".blend"
                    ),
                    None,
                )
                if blend_path is None or not blend_path.is_file():
                    raise ValueError("Client did not return a downloaded .blend file.")
                output = blend_path.with_suffix(".usd")
                if _discard_stale_export(output):
                    self.progress.emit(
                        "Re-exporting: cached USD is from an older exporter."
                    )
                if self.asset[
                    "assetType"
                ] == "material" and _discard_empty_material_export(output):
                    self.progress.emit(
                        "Re-exporting material: cached USD contains no materials."
                    )
                self.phase = "convert"
                self.client.operation_requested.emit(
                    self.request_id,
                    "/tools/run",
                    {
                        "script_id": "export_usd",
                        "blender_exe_path": self.blender_exe,
                        "blend_path": str(blend_path),
                        "output_path": str(output),
                        "params": {
                            "blend_path": str(blend_path),
                            "out_usd": str(output),
                            "asset_type": self.asset["assetType"],
                            "asset_name": str(self.asset.get("name") or ""),
                            "asset_id": str(self.asset.get("id") or ""),
                            "max_resolution": self.max_resolution,
                            "export_mtlx": True,
                            "normal_map_target": "preserve",
                        },
                    },
                )
            else:
                path = Path(result["file_path"])
                wrapper = path.with_suffix(".usda")
                if wrapper.is_file():
                    path = wrapper
                if not path.is_file():
                    raise ValueError("Client did not produce a USD file.")
                self.active = False
                RESOLUTION_BY_PATH[str(path.resolve())] = self.max_resolution
                self.finished.emit(str(path))
        except (KeyError, TypeError, ValueError, OSError) as exc:
            self._error(request_id, str(exc))

    def _error(self, request_id, message):
        if request_id == self.request_id and self.active:
            self.active = False
            self.failed.emit(self.describe_error(message))

    def describe_error(self, message):
        """Asset name, reason and last known step, as the Blender add-on reports them."""
        name = str(self.asset.get("name") or "Asset")
        step = "conversion" if self.phase == "convert" else "download"
        detail = f"{name}: {message}"
        if self.last_status:
            detail += f"\nLast {step} step: {self.last_status} ({self.last_progress}%)."
        if str(message).startswith(
            ("Blendkit Client report failed", "Blendkit request")
        ):
            detail += "\nThe local Blendkit Client could not be reached."
        return detail + "\nIf this repeats, see Settings > Support > Open Client log."
