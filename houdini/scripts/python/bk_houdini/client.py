"""Blendkit Client search and thumbnail tasks."""

import json
import logging
import os
import platform
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from qtpy.QtCore import QObject, QThread, QTimer, Signal, Slot

CLIENT_PORTS = (62485, 65425, 55428, 49452, 35452, 25152, 5152, 1234)
ADDON_VERSION = "3.20.0"
ROOT = Path(__file__).resolve().parents[3]
_bridge = None
LOG = logging.getLogger(__name__)


def build_search_url(server, query, asset_type, free_first, next_url="", options=None):
    if next_url:
        return next_url
    options = options or {}
    order = options.get("order") or (
        "_score" if query else "-last_blend_upload,-last_zip_file_upload"
    )
    if free_first:
        order = "-is_free," + order
    tokens = []
    if query:
        tokens.append(urllib.parse.quote_plus(query))
    tokens.extend(
        (
            f"asset_type:{asset_type}",
            "sexualizedContent:",
            "verification_status:validated",
            f"order:{order}",
        )
    )
    filters = dict(options.get("filters") or {})
    if asset_type != "model":
        for key in (
            "animated",
            "modifiers",
            "condition",
            "faceCount_gte",
            "faceCount_lte",
            "designYear_gte",
            "designYear_lte",
        ):
            filters.pop(key, None)
    if asset_type == "material" and "modelStyle" in filters:
        filters["style"] = filters.pop("modelStyle")
    if asset_type == "scene":
        for key in (
            "modelStyle",
            "textureResolutionMax_gte",
            "textureResolutionMax_lte",
        ):
            filters.pop(key, None)
    tokens.extend(
        f"{key}:{urllib.parse.quote_plus(str(value))}" for key, value in filters.items()
    )
    query_string = "+".join(tokens)
    if not query:
        query_string = "+" + query_string
    return f"{server}/api/v1/search/?query={query_string}&" + urllib.parse.urlencode(
        {
            "dict_parameters": 1,
            "page_size": 24,
            "addon_version": "0.1.0",
            "addon_type": "houdini",
        }
    )


def _request(port, api_version, path, body=None, timeout=5):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/{api_version}{path}",
        data=data,
        headers=headers,
        method="GET" if path in ("/report", "/settings/get") else "POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = response.read()
            return json.loads(payload) if payload else None
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        raise urllib.error.URLError(
            f"Blendkit Client HTTP {exc.code}: {detail or exc.reason}"
        ) from exc


def _client_version():
    version_file = ROOT / "client" / "RESOLVED_VERSION"
    version = version_file.read_text(encoding="utf-8").strip().lstrip("v")
    parts = version.split(".")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        raise ValueError(f"Invalid Blendkit Client version in {version_file}")
    return version, f"v{parts[0]}.{parts[1]}"


def _client_binary(version):
    system = platform.system().lower()
    system = "macos" if system == "darwin" else system
    machine = platform.machine().lower()
    machine = {"amd64": "x86_64", "aarch64": "arm64"}.get(machine, machine)
    name = f"bk_client-{system}-{machine}" + (".exe" if system == "windows" else "")
    path = ROOT / "client" / f"v{version}" / name
    if not path.is_file():
        raise FileNotFoundError(
            f"Blendkit Client missing: {path}. Run Build Blendkit Client."
        )
    return path


class _Worker(QObject):
    started = Signal(str, str)
    results = Signal(str, object)
    thumbnail = Signal(str, str)
    error = Signal(str, str)
    task_updated = Signal(str, object)
    settings_updated = Signal(object)

    def __init__(self):
        super().__init__()
        self.port = None
        self.api_version = None
        self.pending = {}
        self.operations = {}
        self.thumbnails = {}
        self.timer = None
        self.process = None
        self.report_data = {
            "app_id": os.getpid(),
            "api_key": "",
            "addon_version": ADDON_VERSION,
            "platform_version": platform.platform(),
            "software": "Houdini",
            "software_version": "",
            "project_name": "",
        }

    def _connect(self):
        if self.port is not None:
            return
        version, self.api_version = _client_version()
        for port in CLIENT_PORTS:
            try:
                _request(
                    port, self.api_version, "/report", self.report_data, timeout=0.25
                )
            except (OSError, ValueError, urllib.error.URLError):
                continue
            self.port = port
            break
        if self.port is None:
            binary = _client_binary(version)
            port = None
            for candidate in CLIENT_PORTS:
                with socket.socket() as sock:
                    if sock.connect_ex(("127.0.0.1", candidate)) != 0:
                        port = candidate
                        break
            if port is None:
                raise RuntimeError("No Blendkit Client port is available.")
            server = os.environ.get("BLENDKIT_SERVER", "https://www.blendkit.com")
            log_dir = Path.home() / "blenderkit_data" / "client"
            log_dir.mkdir(parents=True, exist_ok=True)
            with (log_dir / "houdini.log").open("ab") as log:
                self.process = subprocess.Popen(
                    [
                        str(binary),
                        "--port",
                        str(port),
                        "--server",
                        server,
                        "--proxy_which",
                        "",
                        "--proxy_address",
                        "",
                        "--trusted_ca_certs",
                        "",
                        "--ssl_context",
                        "",
                        "--version",
                        "3.20.0.260517",
                        "--software",
                        "Houdini",
                        "--pid",
                        str(os.getpid()),
                    ],
                    stdout=log,
                    stderr=log,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                if self.process.poll() is not None:
                    raise RuntimeError(
                        f"Blendkit Client exited; see {log_dir / 'houdini.log'}"
                    )
                try:
                    _request(
                        port,
                        self.api_version,
                        "/report",
                        self.report_data,
                        timeout=0.25,
                    )
                except (OSError, ValueError, urllib.error.URLError):
                    time.sleep(0.15)
                    continue
                self.port = port
                break
            if self.port is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
                self.process = None
                raise RuntimeError(
                    f"Blendkit Client did not start; see {log_dir / 'houdini.log'}"
                )
        if self.timer is None:
            self.timer = QTimer(self)
            self.timer.setInterval(400)
            self.timer.timeout.connect(self.poll)
        self.timer.start()

    @Slot(str, str, str, object, str, str)
    def search(self, request_id, query, asset_type, options, cache_dir, next_url):
        try:
            self._connect()
            settings = _request(self.port, self.api_version, "/settings/get")
            server = settings["shared"]["server"].rstrip("/")
            parsed = urllib.parse.urlsplit(server)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError("Blendkit Client returned an invalid server URL.")
            tempdir = Path(cache_dir) / f"{asset_type}_search"
            tempdir.mkdir(parents=True, exist_ok=True)
            body = {
                "PREFS": {
                    "api_key": "",
                    "app_id": os.getpid(),
                    "addon_module_name": "bk_houdini",
                },
                **self.report_data,
                "asset_type": asset_type,
                "blender_version": "0.0.0",
                "get_next": bool(next_url),
                "next": next_url,
                "page_size": 24,
                "scene_uuid": str(uuid.uuid4()),
                "tempdir": str(tempdir),
                "urlquery": build_search_url(
                    server, query, asset_type, options["free_first"], next_url, options
                ),
                "is_validator": False,
                "history_id": "",
            }
            response = _request(
                self.port, self.api_version, "/blender/asset_search", body
            )
            task_id = response["task_id"]
            self.pending[task_id] = request_id
            self.started.emit(request_id, task_id)
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            RuntimeError,
            urllib.error.URLError,
        ) as exc:
            self.error.emit(request_id, str(exc))

    @Slot()
    def poll(self):
        try:
            tasks = _request(
                self.port, self.api_version, "/report", self.report_data, timeout=2
            )
            if not isinstance(tasks, list):
                raise TypeError("Unexpected Blendkit Client report.")
            for task in tasks:
                if not isinstance(task, dict):
                    raise TypeError("Invalid task in Blendkit Client report.")
                task_type, status = task.get("task_type"), task.get("status")
                if task_type == "settings" and status == "finished":
                    snapshot = task.get("result")
                    if not isinstance(snapshot, dict):
                        raise TypeError("Invalid Blendkit Client settings snapshot.")
                    self.settings_updated.emit(snapshot)
                    continue
                operation_id = self.operations.get(task.get("task_id"))
                if operation_id:
                    if status in {"finished", "error", "cancelled"}:
                        self.operations.pop(task["task_id"])
                    self.task_updated.emit(operation_id, task)
                    continue
                if task_type == "search" and status in {"finished", "error"}:
                    request_id = self.pending.pop(task.get("task_id"), None)
                    if request_id:
                        if status == "error":
                            self.error.emit(
                                request_id, task.get("message") or "Search failed."
                            )
                        else:
                            result = task.get("result") or {}
                            self.results.emit(request_id, result)
                            assets = (
                                result.get("results", [])
                                if isinstance(result, dict)
                                else []
                            )
                            if not isinstance(assets, list):
                                continue
                            for asset in assets:
                                if not isinstance(asset, dict):
                                    continue
                                asset_id = asset.get("assetBaseId") or asset.get("id")
                                if asset_id in self.thumbnails:
                                    self.thumbnail.emit(
                                        asset_id, self.thumbnails[asset_id]
                                    )
                elif task_type == "thumbnail_download" and status == "finished":
                    data = task.get("data") or {}
                    if not isinstance(data, dict):
                        raise TypeError(
                            "Invalid thumbnail task in Blendkit Client report."
                        )
                    asset_id, path = data.get("assetBaseId"), data.get("image_path")
                    if asset_id and path and data.get("thumbnail_type") == "small":
                        self.thumbnails[asset_id] = path
                        self.thumbnail.emit(asset_id, path)
        except (OSError, ValueError, KeyError, TypeError, urllib.error.URLError) as exc:
            self.timer.stop()
            self.port = None
            for request_id in self.pending.values():
                self.error.emit(request_id, f"Blendkit Client report failed: {exc}")
            self.pending.clear()
            for request_id in self.operations.values():
                self.error.emit(request_id, f"Blendkit Client report failed: {exc}")
            self.operations.clear()

    @Slot(str, str, object)
    def submit(self, request_id, path, body):
        try:
            self._connect()
            response = _request(
                self.port, self.api_version, path, {**self.report_data, **body}
            )
            task_id = response["task_id"]
            self.operations[task_id] = request_id
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            self.error.emit(request_id, f"Blendkit request failed: {exc}")

    @Slot(str)
    def cancel(self, request_id):
        for task_id, operation_id in list(self.operations.items()):
            if operation_id != request_id:
                continue
            self.operations.pop(task_id)
            try:
                _request(
                    self.port,
                    self.api_version,
                    "/assets/cancel_download",
                    {"app_id": os.getpid(), "task_id": task_id},
                )
            except (OSError, ValueError) as exc:
                LOG.error("Blendkit cancellation failed: %s", exc)
                self.error.emit(request_id, f"Blendkit cancellation failed: {exc}")


class ClientBridge(QObject):
    search_requested = Signal(str, str, str, object, str, str)
    results = Signal(str, object)
    thumbnail = Signal(str, str)
    error = Signal(str, str)
    operation_requested = Signal(str, str, object)
    cancel_requested = Signal(str)
    task_updated = Signal(str, object)

    def __init__(self, parent):
        super().__init__(parent)
        self.settings_snapshot = None
        self.thread = QThread(self)
        self.worker = _Worker()
        self.worker.moveToThread(self.thread)
        self.search_requested.connect(self.worker.search)
        self.worker.results.connect(self.results)
        self.worker.thumbnail.connect(self.thumbnail)
        self.worker.error.connect(self.error)
        self.operation_requested.connect(self.worker.submit)
        self.cancel_requested.connect(self.worker.cancel)
        self.worker.task_updated.connect(self.task_updated)
        self.worker.settings_updated.connect(self._store_settings)
        self.thread.start()
        parent.aboutToQuit.connect(self.shutdown)

    @Slot(object)
    def _store_settings(self, snapshot):
        self.settings_snapshot = snapshot

    def shutdown(self):
        self.thread.quit()
        self.thread.wait()


def bridge():
    global _bridge
    if _bridge is None:
        from qtpy.QtWidgets import QApplication

        _bridge = ClientBridge(QApplication.instance())
    return _bridge
