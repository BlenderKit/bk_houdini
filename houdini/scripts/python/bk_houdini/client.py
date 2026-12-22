"""Blendkit Client search and thumbnail tasks."""

import atexit
import json
import logging
import os
import platform
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from qtpy.QtCore import QObject, QThread, QTimer, Signal, Slot

# Minor series (vX.Y) of the Client this plugin targets. Releases bundle its newest
# published patch version, see download_client_release in dev.py.
CLIENT_VERSION = "v1.14"
CLIENT_PORTS = (62485, 65425, 55428, 49452, 35452, 25152, 5152, 1234)
DEV_VERSION = "1.0.0"
ROOT = Path(__file__).resolve().parents[3]
ACTIVE_POLL_MS = 400
IDLE_POLL_MS = 2000
PROXY_CHOICES = ("SYSTEM", "ENVIRONMENT", "NONE", "CUSTOM")
SSL_CHOICES = ("ENABLED", "DISABLED")
_bridge = None
_api_key = ""
LOG = logging.getLogger(__name__)


def addon_version():
    """X.Y.Z version of this package, as the Client and server expect it."""
    from . import __version__

    match = re.match(r"(\d+)\.(\d+)\.(\d+)", str(__version__))
    return ".".join(match.groups()) if match else DEV_VERSION


def software_version():
    try:
        import hou

        return hou.applicationVersionString()
    except (ImportError, AttributeError):
        return ""


def api_key():
    return _api_key


def set_api_key(key):
    """Set the token sent with every Client request (empty when logged out)."""
    global _api_key
    _api_key = str(key or "")


def report_data():
    return {
        "app_id": os.getpid(),
        "api_key": _api_key,
        "addon_version": addon_version(),
        "platform_version": platform.platform(),
        "software": "Houdini",
        "software_version": software_version(),
        "project_name": "",
    }


def launch_arguments(binary, port, options):
    """Command line for a Client started by Houdini, matching Blender's options."""
    options = options or {}
    arguments = [str(binary), "--port", str(port), "--server", options.get("server")]
    if options.get("global_dir"):
        arguments += ["--global_dir", options["global_dir"]]
    proxy = options.get("proxy_which", "SYSTEM")
    arguments += [
        "--proxy_which",
        proxy if proxy in PROXY_CHOICES else "SYSTEM",
        "--proxy_address",
        options.get("proxy_address", "") if proxy == "CUSTOM" else "",
        "--trusted_ca_certs",
        options.get("trusted_ca_certs", ""),
        "--ssl_context",
        options.get("ssl_context", "ENABLED"),
        "--version",
        addon_version(),
        "--software",
        "Houdini",
        "--pid",
        str(os.getpid()),
    ]
    return arguments


def search_cache_name(asset_type):
    """Thumbnail cache name of a search; several types (a collection) share one."""
    return "collection_assets" if "," in asset_type else asset_type


def build_search_url(server, query, asset_type, free_first, next_url="", options=None):
    if next_url:
        return next_url
    options = options or {}
    category = str(options.get("category") or "")
    if category in {"model", "material", "scene", "hdr"}:
        category = ""  # The whole asset type gives irrelevant results as a subtree.
    if options.get("order"):
        order = options["order"]
    elif query:
        order = "_score"
    elif category:
        order = "-score,_score"
    else:
        order = "-last_blend_upload,-last_zip_file_upload"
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
    if category:
        tokens.append(f"category_subtree:{urllib.parse.quote_plus(category)}")
    filters = dict(options.get("filters") or {})
    if asset_type != "hdr":
        filters.pop("trueHDR", None)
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
    if asset_type in {"scene", "hdr"}:
        filters.pop("modelStyle", None)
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
            "addon_version": addon_version(),
            "addon_type": "houdini",
        }
    )


TOKEN_HEADER = "Blendkit-Client-Token"


def token_paths(port):
    """Files in which the Client on *port* may store its token, in the order to try.

    Mirrors ``tokenFilePaths`` in bk_client/client/access_token.go.
    """
    if sys.platform == "win32":
        data_dir = os.environ.get("LOCALAPPDATA") or os.path.join(
            os.path.expanduser("~"), "AppData", "Local"
        )
        temp_dir = os.environ.get("TEMP")
    else:
        data_dir = os.environ.get("XDG_DATA_HOME") or os.path.join(
            os.path.expanduser("~"), ".local", "share"
        )
        temp_dir = os.environ.get(
            "TMPDIR" if sys.platform == "darwin" else "XDG_RUNTIME_DIR"
        )
    return [
        os.path.join(d, "blendkit_client", "tokens", str(port))
        for d in (data_dir, temp_dir)
        if d
    ]


def token_headers(port):
    """Header with which the Client on *port* accepts requests.

    The token changes when the Client restarts, so it is read for each request.
    """
    for path in token_paths(port):
        try:
            with open(path, encoding="utf-8") as file:
                return {TOKEN_HEADER: file.read()}
        except OSError:
            continue
    return {}


def _request(port, api_version, path, body=None, timeout=5):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json", **token_headers(port)}
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/{api_version}{path}",
        data=data,
        headers=headers,
        method="GET" if path == "/settings/get" else "POST",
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
    task_received = Signal(object)
    request_failed = Signal(str, str)
    login_url = Signal(str)

    def __init__(self):
        super().__init__()
        self.port = None
        self.api_version = None
        self.pending = {}
        self.operations = {}
        self.thumbnails = {}
        self.timer = None
        self.process = None
        # Set from the main thread; read only when the Client must be started.
        self.launch_options = {}

    @property
    def report_data(self):
        return report_data()

    def _update_interval(self):
        if self.timer is not None:
            busy = bool(self.pending or self.operations)
            self.timer.setInterval(ACTIVE_POLL_MS if busy else IDLE_POLL_MS)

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
            options = {
                "server": os.environ.get("BLENDKIT_SERVER", "https://www.blendkit.com"),
                **self.launch_options,
            }
            log_dir = client_log_path().parent
            log_dir.mkdir(parents=True, exist_ok=True)
            with client_log_path().open("ab") as log:
                self.process = subprocess.Popen(
                    launch_arguments(binary, port, options),
                    stdout=log,
                    stderr=log,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                if self.process.poll() is not None:
                    raise RuntimeError(
                        f"Blendkit Client exited; see {client_log_path()}"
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
                    f"Blendkit Client did not start; see {client_log_path()}"
                )
        if self.timer is None:
            self.timer = QTimer(self)
            self.timer.setInterval(ACTIVE_POLL_MS)
            self.timer.timeout.connect(self.poll)
        self._update_interval()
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
            tempdir = Path(cache_dir) / f"{search_cache_name(asset_type)}_search"
            tempdir.mkdir(parents=True, exist_ok=True)
            body = {
                "PREFS": {
                    "api_key": _api_key,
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
            self._update_interval()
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
                elif task_type == "thumbnail_download" and status != "finished":
                    continue
                elif task_type == "thumbnail_download":
                    data = task.get("data") or {}
                    if not isinstance(data, dict):
                        raise TypeError(
                            "Invalid thumbnail task in Blendkit Client report."
                        )
                    asset_id, path = data.get("assetBaseId"), data.get("image_path")
                    if asset_id and path and data.get("thumbnail_type") == "small":
                        self.thumbnails[asset_id] = path
                        self.thumbnail.emit(asset_id, path)
                elif task_type != "search":
                    # Login, ratings, categories, comments... handled on the main thread.
                    self.task_received.emit(task)
            self._update_interval()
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
            self._update_interval()
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            self.error.emit(request_id, f"Blendkit request failed: {exc}")

    @Slot(str, object)
    def post(self, path, body):
        """Send a request whose results, if any, arrive later as report tasks."""
        try:
            self._connect()
            _request(self.port, self.api_version, path, {**self.report_data, **body})
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            LOG.warning("Blendkit request %s failed: %s", path, exc)
            self.request_failed.emit(path, str(exc))

    @Slot(object)
    def prepare_login(self, request):
        """Register the PKCE verifier with the Client, then emit the login page URL."""
        from .auth import authorize_url

        path = "/oauth2/verification_data"
        try:
            self._connect()
            _request(
                self.port,
                self.api_version,
                path,
                {
                    **self.report_data,
                    "code_verifier": request["code_verifier"],
                    "state": request["state"],
                },
            )
            settings = _request(self.port, self.api_version, "/settings/get")
            server = settings["shared"]["server"].rstrip("/")
            self.login_url.emit(
                authorize_url(
                    server,
                    self.port,
                    request["state"],
                    request["challenge"],
                    request["system_id"],
                    request["signup"],
                )
            )
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            self.request_failed.emit(path, str(exc))

    def unsubscribe(self):
        """Tell the Client this Houdini session is going away (best effort)."""
        if self.port is None:
            return
        try:
            _request(
                self.port,
                self.api_version,
                "/addons/unsubscribe",
                self.report_data,
                timeout=1,
            )
        except (OSError, ValueError) as exc:
            LOG.info("Blendkit Client unsubscribe failed: %s", exc)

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
    request_requested = Signal(str, object)
    task_received = Signal(object)
    request_failed = Signal(str, str)
    login_requested = Signal(object)
    login_url = Signal(str)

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
        self.request_requested.connect(self.worker.post)
        self.worker.task_received.connect(self.task_received)
        self.worker.request_failed.connect(self.request_failed)
        self.login_requested.connect(self.worker.prepare_login)
        self.worker.login_url.connect(self.login_url)
        self.thread.start()
        parent.aboutToQuit.connect(self.shutdown)
        # Houdini exits without aboutToQuit, only Python's exit handlers run.
        atexit.register(self.shutdown)

    @Slot(object)
    def _store_settings(self, snapshot):
        self.settings_snapshot = snapshot

    def configure(self, options):
        """Launch options (global_dir, proxy, SSL) for a Client this session starts."""
        self.worker.launch_options = dict(options)

    def post(self, path, body=None):
        self.request_requested.emit(path, dict(body or {}))

    def usage_data_opt_out(self):
        shared = (self.settings_snapshot or {}).get("shared") or {}
        return bool(shared.get("usage_data_opt_out", False))

    def shutdown(self):
        atexit.unregister(self.shutdown)
        try:
            self.thread.quit()
            self.thread.wait(3000)
        except RuntimeError:
            pass  # Qt already deleted the thread
        self.worker.unsubscribe()


def client_log_path():
    return Path.home() / "blenderkit_data" / "client" / "houdini.log"


def bridge():
    global _bridge
    if _bridge is None:
        from qtpy.QtWidgets import QApplication

        _bridge = ClientBridge(QApplication.instance())
        try:
            from . import settings

            _bridge.configure(settings.client_options(settings.load()))
        except (ImportError, OSError, ValueError, TypeError) as exc:
            LOG.warning("Blendkit Client options unavailable: %s", exc)
        from . import auth

        auth.account()  # Loads the stored login before the first request.
    return _bridge
