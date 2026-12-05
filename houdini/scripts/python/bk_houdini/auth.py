"""Blendkit account: login, token refresh, profile, ratings, bookmarks and comments.

Login uses the same OAuth2 PKCE flow as the Blender add-on. The shared Blendkit
Client receives the browser redirect and broadcasts the tokens to every
connected application, so logging in (or out) in Blender or Houdini applies to
both while they share a Client. On first use, a session already stored by the
Blender add-on is imported.
"""

import base64
import hashlib
import json
import logging
import os
import secrets
import string
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import quote

from qtpy.QtCore import QObject, QTimer, QUrl, Signal
from qtpy.QtGui import QDesktopServices

from . import client

CLIENT_ID = "IdFRwa3SGA8eMpzhRVFMg5Ts8sPK93xBjif93x0F"
REFRESH_RESERVE = 60 * 60 * 24 * 3
REFRESH_TIMEOUT = 60
REFRESH_RETRY_BASE = 30
REFRESH_RETRY_MAX = 15 * 60
REFRESH_CHECK_MS = 10 * 60 * 1000
RATING_TYPES = ("quality", "working_hours", "bookmarks")
LOG = logging.getLogger(__name__)
_account = None


@dataclass
class Session:
    api_key: str = ""
    api_key_refresh: str = ""
    api_key_timeout: int = 0


def _session_path():
    import hou

    return Path(hou.getenv("HOUDINI_USER_PREF_DIR")) / "blendkit_session.json"


def _valid_session(data):
    return (
        isinstance(data, dict)
        and isinstance(data.get("api_key", ""), str)
        and isinstance(data.get("api_key_refresh", ""), str)
        and type(data.get("api_key_timeout", 0)) in (int, float)
    )


def _session_from(data):
    return Session(
        api_key=data.get("api_key", ""),
        api_key_refresh=data.get("api_key_refresh", ""),
        api_key_timeout=int(data.get("api_key_timeout", 0)),
    )


def blender_preferences_path(global_dir=""):
    """The Blender add-on's persistent preferences file, which holds its login."""
    root = Path(global_dir) if global_dir else Path.home() / "blenderkit_data"
    return root / "config" / "preferences.json"


def load_blender_session(global_dir=""):
    path = blender_preferences_path(global_dir)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return Session()
    if not _valid_session(data) or not data.get("api_key"):
        return Session()
    session = _session_from(data)
    expired = session.api_key_timeout and session.api_key_timeout < time.time()
    if expired and not session.api_key_refresh:
        return Session()
    return session


def load_session(global_dir=""):
    path = _session_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return load_blender_session(global_dir)
    except (OSError, ValueError) as exc:
        LOG.warning("Ignoring unreadable Blendkit session %s: %s", path, exc)
        return Session()
    if not _valid_session(data):
        LOG.warning("Ignoring invalid Blendkit session %s", path)
        return Session()
    session = _session_from(data)
    if not session.api_key:
        # Logged out here; still adopt a login made in Blender since then.
        return load_blender_session(global_dir)
    return session


def save_session(session):
    path = _session_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(asdict(session), indent=2), encoding="utf-8")
    os.replace(temporary, path)


def generate_pkce_pair():
    alphabet = string.ascii_letters + string.digits
    verifier = "".join(secrets.choice(alphabet) for _ in range(128))
    digest = hashlib.sha256(verifier.encode("utf-8")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("utf-8").replace("=", "")
    return verifier, challenge


def system_id(global_dir=""):
    """Machine ID the Client persisted, as the Blender add-on reports it."""
    root = Path(global_dir) if global_dir else Path.home() / "blenderkit_data"
    for path in (root / "client" / "system_id", root / "system_id"):
        try:
            value = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if value.isdigit():
            return value
    return str(uuid.getnode())


def authorize_url(server, port, state, challenge, machine_id, signup=False):
    redirect = f"http://localhost:{port}/consumer/exchange/"
    path = (
        f"/o/authorize?client_id={CLIENT_ID}&response_type=code&state={state}"
        f"&redirect_uri={redirect}&code_challenge={challenge}"
        f"&code_challenge_method=S256&system_id={machine_id}"
    )
    server = server.rstrip("/")
    if signup:
        return f"{server}/accounts/register/?next={quote(path)}"
    return server + path


class Account(QObject):
    """Account state shared by the browser, detail dialogs and downloads."""

    changed = Signal()
    message = Signal(str)
    rating_changed = Signal(str)
    comments_changed = Signal(str)
    categories_changed = Signal()
    not_used_reasons_changed = Signal()

    def __init__(self, bridge, global_dir=""):
        super().__init__(bridge)
        self.bridge = bridge
        self.global_dir = global_dir
        self.session = load_session(global_dir)
        self.profile = None
        self.bookmarks = set()
        self.ratings = {}
        self.comments = {}
        self.categories = []
        self.not_used_reasons = []
        self.login_attempt = False
        self.refresh_in_flight = False
        self.refresh_started = 0.0
        self.retry_at = 0.0
        self.retry_count = 0
        client.set_api_key(self.session.api_key)
        for name, slot in (
            ("task_received", self.handle_task),
            ("login_url", self._open_login_url),
            ("request_failed", self._request_failed),
        ):
            signal = getattr(bridge, name, None)
            if signal is not None:
                signal.connect(slot)
        self.timer = QTimer(self)
        self.timer.setInterval(REFRESH_CHECK_MS)
        self.timer.timeout.connect(self.ensure_refresh)
        self.timer.start()
        if self.logged_in:
            self.ensure_refresh()
            self.request_profile()

    @property
    def logged_in(self):
        return bool(self.session.api_key)

    @property
    def user_id(self):
        return str((self.profile or {}).get("id") or "")

    def display_name(self):
        profile = self.profile or {}
        return str(
            profile.get("fullName")
            or " ".join(
                part
                for part in (profile.get("firstName"), profile.get("lastName"))
                if part
            )
            or profile.get("email")
            or ("Logged in" if self.logged_in else "Not logged in")
        )

    def _post(self, path, body):
        post = getattr(self.bridge, "post", None)
        if post is None:
            LOG.info("Blendkit Client bridge cannot send %s", path)
            return
        post(path, body)

    # Login / logout -------------------------------------------------------

    def login(self, signup=False):
        verifier, challenge = generate_pkce_pair()
        state = secrets.token_urlsafe()
        self.login_attempt = True
        self.report_event("login_started", {"placement": "houdini", "signup": signup})
        requested = getattr(self.bridge, "login_requested", None)
        if requested is None:
            self.login_attempt = False
            self.message.emit("The Blendkit Client is not available.")
            return
        requested.emit(
            {
                "code_verifier": verifier,
                "state": state,
                "challenge": challenge,
                "system_id": system_id(self.global_dir),
                "signup": bool(signup),
            }
        )
        self.message.emit("Complete the Blendkit login in your web browser.")

    def _open_login_url(self, url):
        if not QDesktopServices.openUrl(QUrl(url)):
            self.message.emit(f"Open this address to log in: {url}")

    def _request_failed(self, path, message):
        if path == "/oauth2/verification_data":
            self.login_attempt = False
            self.message.emit(f"Blendkit login could not start: {message}")
        elif path == "/refresh_token":
            self.refresh_in_flight = False
            self._schedule_retry()

    def logout(self):
        if self.session.api_key_refresh:
            self._post(
                "/oauth2/logout", {"refresh_token": self.session.api_key_refresh}
            )
        self.clear()
        self.message.emit("Logged out of Blendkit.")

    def clear(self):
        self.session = Session()
        self.profile = None
        self.bookmarks.clear()
        self.ratings.clear()
        self.login_attempt = False
        self.refresh_in_flight = False
        self.retry_count = 0
        self.retry_at = 0.0
        client.set_api_key("")
        try:
            save_session(self.session)
        except OSError as exc:
            LOG.warning("Could not save Blendkit session: %s", exc)
        self.changed.emit()

    def _write_tokens(self, result):
        self.session = Session(
            api_key=str(result["access_token"]),
            api_key_refresh=str(result.get("refresh_token") or ""),
            api_key_timeout=int(time.time() + float(result.get("expires_in") or 0)),
        )
        self.login_attempt = False
        self.refresh_in_flight = False
        self.retry_count = 0
        self.retry_at = 0.0
        client.set_api_key(self.session.api_key)
        try:
            save_session(self.session)
        except OSError as exc:
            LOG.warning("Could not save Blendkit session: %s", exc)
        self.changed.emit()
        self.request_profile()

    def ensure_refresh(self, force=False):
        session = self.session
        if not session.api_key or not session.api_key_refresh:
            return False
        if not force and time.time() + REFRESH_RESERVE < session.api_key_timeout:
            return False
        now = time.monotonic()
        if self.refresh_in_flight:
            if now - self.refresh_started < REFRESH_TIMEOUT:
                return True
            self.refresh_in_flight = False
            self._schedule_retry()
        if now < self.retry_at:
            return False
        self.refresh_in_flight = True
        self.refresh_started = now
        self._post("/refresh_token", {"refresh_token": session.api_key_refresh})
        return True

    def _schedule_retry(self):
        delay = min(
            REFRESH_RETRY_BASE * 2 ** min(self.retry_count, 10), REFRESH_RETRY_MAX
        )
        self.retry_count += 1
        self.retry_at = time.monotonic() + delay

    def _login_error(self, task):
        result = task.get("result") if isinstance(task.get("result"), dict) else {}
        message = str(task.get("message") or "Blendkit login failed.")
        details = str(task.get("message_detailed") or "")
        if self.login_attempt and not result.get("refresh_error"):
            self.login_attempt = False
            self.report_event("login_failed", {"message": message[:256]})
            self.message.emit(message)
            return
        if not self.refresh_in_flight:
            return  # Another application's refresh failed.
        self.refresh_in_flight = False
        if result.get("reauth_required") is True or "invalid_grant" in details.lower():
            self.clear()
            self.message.emit("Your Blendkit login expired. Please log in again.")
        else:
            self._schedule_retry()
            LOG.warning("Blendkit token refresh failed; retry scheduled: %s", message)

    # Requests -------------------------------------------------------------

    def report_event(self, event, data=None):
        self._post("/report_event", {"event": event, "data": data or {}})

    def request_profile(self):
        if self.logged_in:
            self._post("/profiles/get_user_profile", {})
            self._post("/ratings/get_bookmarks", {})

    def request_rating(self, asset_id):
        if self.logged_in and asset_id:
            self._post("/ratings/get_rating", {"asset_id": str(asset_id)})

    def send_rating(self, asset_id, rating_type, value):
        if rating_type not in RATING_TYPES:
            raise ValueError(f"Unknown rating type: {rating_type}")
        if not self.logged_in:
            raise RuntimeError("Log in to Blendkit to rate assets.")
        asset_id = str(asset_id)
        self.ratings.setdefault(asset_id, {})[rating_type] = value
        if rating_type == "bookmarks":
            (self.bookmarks.add if value else self.bookmarks.discard)(asset_id)
        self._post(
            "/ratings/send_rating",
            {
                "asset_id": asset_id,
                "rating_type": rating_type,
                "rating_value": float(value),
            },
        )
        self.rating_changed.emit(asset_id)

    def set_bookmark(self, asset_id, bookmarked):
        self.send_rating(asset_id, "bookmarks", 1 if bookmarked else 0)

    def is_bookmarked(self, asset_id):
        return str(asset_id) in self.bookmarks

    def request_not_used_reasons(self):
        if not self.not_used_reasons:
            self._post("/ratings/get_not_used_reasons", {})

    def send_didnt_use(self, asset_id, reason_id=None, replace_rating=False):
        if not self.logged_in:
            raise RuntimeError("Log in to Blendkit to send feedback.")
        self._post(
            "/ratings/send_didnt_use",
            {
                "asset_id": str(asset_id),
                "didnt_use": True,
                "reason_id": reason_id,
                "replace_rating": bool(replace_rating),
            },
        )

    def request_comments(self, asset_id):
        if asset_id:
            self._post("/comments/get_comments", {"asset_id": str(asset_id)})

    def post_comment(self, asset_id, text, reply_to=0):
        text = str(text).strip()
        if not text:
            raise ValueError("Write a comment first.")
        if not self.logged_in:
            raise RuntimeError("Log in to Blendkit to comment.")
        self._post(
            "/comments/create_comment",
            {
                "asset_id": str(asset_id),
                "comment_text": text,
                "reply_to_id": int(reply_to),
                "is_validation": False,
            },
        )

    def report_usages(self, report):
        opted_out = getattr(self.bridge, "usage_data_opt_out", lambda: False)
        if opted_out():
            return False
        self._post("/report_usages", {"report": report})
        return True

    # Client tasks -----------------------------------------------------------

    def handle_task(self, task):
        if not isinstance(task, dict):
            return
        task_type, status = task.get("task_type"), task.get("status")
        data = task.get("data") if isinstance(task.get("data"), dict) else {}
        result = task.get("result")
        try:
            if task_type == "login":
                if status == "finished":
                    if self.login_attempt:
                        self.report_event("login_completed")
                        self.message.emit("Logged in to Blendkit.")
                    self._write_tokens(result)
                elif status == "error":
                    self._login_error(task)
            elif task_type == "oauth2/logout" and status in {"finished", "error"}:
                if self.logged_in:
                    self.clear()
                    self.message.emit("Logged out of Blendkit.")
            elif status == "error":
                if task_type in {
                    "ratings/send_rating",
                    "ratings/send_didnt_use",
                    "comments/create_comment",
                }:
                    self.message.emit(str(task.get("message") or "Request failed."))
                elif task_type == "message_from_client":
                    self.message.emit(str(task.get("message") or ""))
                else:
                    LOG.info("Blendkit %s failed: %s", task_type, task.get("message"))
            elif status != "finished":
                return
            elif task_type == "profiles/get_user_profile":
                user = result.get("user") if isinstance(result, dict) else None
                if isinstance(user, dict):
                    self.profile = user
                    self.changed.emit()
            elif task_type == "ratings/get_bookmarks":
                self.bookmarks = {
                    str(asset["id"])
                    for asset in result.get("results") or []
                    if isinstance(asset, dict) and asset.get("id")
                }
                self.changed.emit()
            elif task_type == "ratings/get_rating":
                asset_id = str(data.get("asset_id") or "")
                ratings = {}
                for rating in result.get("results") or []:
                    kind = rating.get("ratingType")
                    if kind in RATING_TYPES:
                        ratings[kind] = rating.get("score")
                self.ratings[asset_id] = ratings
                if ratings.get("bookmarks"):
                    self.bookmarks.add(asset_id)
                self.rating_changed.emit(asset_id)
            elif task_type == "ratings/get_not_used_reasons":
                reasons = (
                    result.get("results") or []
                    if isinstance(result, dict)
                    else result
                    if isinstance(result, list)
                    else []
                )
                self.not_used_reasons = [
                    reason
                    for reason in reasons
                    if isinstance(reason, dict) and "id" in reason
                ]
                self.not_used_reasons_changed.emit()
            elif task_type == "ratings/send_didnt_use":
                self.message.emit("Thank you for the feedback.")
            elif task_type == "comments/get_comments":
                asset_id = str(data.get("asset_id") or "")
                self.comments[asset_id] = list(result.get("results") or [])
                self.comments_changed.emit(asset_id)
            elif task_type == "comments/create_comment":
                self.message.emit("Comment posted.")
                self.request_comments(data.get("asset_id"))
            elif task_type == "categories_update":
                self.categories = result if isinstance(result, list) else []
                self.categories_changed.emit()
            elif task_type == "message_from_client" and task.get("message"):
                self.message.emit(str(task["message"]))
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            LOG.warning("Invalid Blendkit %s task: %s", task_type, exc)


def account():
    global _account
    if _account is None or _account.bridge is not client.bridge():
        from . import settings

        try:
            global_dir = settings.load().global_dir
        except (OSError, ValueError, TypeError):
            global_dir = ""
        _account = Account(client.bridge(), global_dir)
    return _account
