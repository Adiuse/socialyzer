"""Local, user-authorized Instagram accounts using the selected SOCKS5 proxy."""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from urllib.parse import urlsplit

from .errors import ReelError
from .instagram_transport import InstagramCDNSession, install_instaloader_transport
from .instagram_proxy import instagram_proxy_route, resolve_route
from .instagram_browser import manager as browser_manager, validate_attached_chrome_route
from .providers.base import ReelMedia

ACCOUNT = re.compile(r"[0-9]{1,24}")
CODE = re.compile(r"[A-Za-z0-9_-]{5,32}")
COLLECTIONS = ("posts", "reels", "saved")
PAGE_SIZE = 12
RATE_LIMIT_PAUSE_S = 15 * 60


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def count(value):
    return value if type(value) is int and value >= 0 else None


def optional(obj, name):
    """Missing fields stay unknown; transport/auth errors must propagate."""
    try:
        return getattr(obj, name)
    except (AttributeError, KeyError, TypeError):
        return None


def private_json(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(value, file, ensure_ascii=False, allow_nan=False)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


COOKIE_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,128}")
COOKIE_MAX_BYTES = 32768
COOKIE_MAX_COUNT = 128


def _instagram_cookie_domain(value):
    if not isinstance(value, str):
        return False
    domain = value.strip().lower().lstrip(".")
    return domain == "instagram.com" or domain.endswith(".instagram.com")


def parse_instagram_cookies(raw):
    """Parse a user-supplied Instagram Cookie header, JSON export, or Netscape file."""
    if not isinstance(raw, str) or not raw.strip():
        raise ReelError("invalid_cookie_format", "Paste an Instagram Cookie header or cookie export.")
    try:
        raw_size = len(raw.encode("utf-8"))
    except UnicodeEncodeError:
        raise ReelError("invalid_cookie_format", "The cookie data contains invalid characters.") from None
    if raw_size > COOKIE_MAX_BYTES:
        raise ReelError("invalid_cookie_format", "The cookie data is too large (maximum 32 KiB).")

    text = raw.strip()
    cookies = {}
    priorities = {}

    def add(name, value, priority=0):
        if not isinstance(name, str) or not COOKIE_NAME.fullmatch(name):
            return
        if not isinstance(value, str) or not value or len(value) > 8192 or not value.isascii():
            return
        if any(char.isspace() or char in '",;\\\\' for char in value):
            return
        if name not in cookies or priority >= priorities[name]:
            cookies[name] = value
            priorities[name] = priority
        if len(cookies) > COOKIE_MAX_COUNT:
            raise ReelError("invalid_cookie_format", "The cookie export contains too many entries.")

    if text.startswith("{") or text.startswith("["):
        try:
            exported = json.loads(text)
        except (ValueError, TypeError):
            raise ReelError("invalid_cookie_format", "The JSON cookie export is invalid.") from None
        if isinstance(exported, list):
            entries = exported
        elif isinstance(exported, dict) and isinstance(exported.get("cookies"), list):
            entries = exported["cookies"]
        elif isinstance(exported, dict) and isinstance(exported.get("cookies"), dict):
            entries = [{"name": name, "value": value, "domain": "instagram.com"}
                       for name, value in exported["cookies"].items()]
        elif isinstance(exported, dict):
            entries = [{"name": name, "value": value, "domain": "instagram.com"}
                       for name, value in exported.items()
                       if name not in ("url", "domain", "path", "storeId")]
        else:
            raise ReelError("invalid_cookie_format", "The JSON cookie export must be an object or array.")
        for entry in entries:
            if not isinstance(entry, dict) or not _instagram_cookie_domain(entry.get("domain", "")):
                continue
            add(entry.get("name"), entry.get("value"),
                1 if entry.get("path", "/") == "/" else 0)
    elif (text.startswith("# Netscape HTTP Cookie File")
          or any(line.count("\t") >= 6 for line in text.splitlines())):
        for line in text.splitlines():
            if not line.strip() or (line.startswith("#") and not line.startswith("#HttpOnly_")):
                continue
            fields = line.split("\t")
            if len(fields) != 7:
                continue
            domain = fields[0]
            if domain.startswith("#HttpOnly_"):
                domain = domain[len("#HttpOnly_"):]
            if not _instagram_cookie_domain(domain):
                continue
            add(fields[5], fields[6], 1 if fields[2] == "/" else 0)
    else:
        header = re.sub(r"(?im)^\s*cookie\s*:\s*", "", text)
        for pair in re.split(r"[;\r\n]+", header):
            name, separator, value = pair.strip().partition("=")
            if separator:
                add(name.strip(), value.strip())

    if not cookies.get("sessionid") or not cookies.get("csrftoken"):
        raise ReelError("browser_not_logged_in",
                        "The pasted data must include Instagram's sessionid and csrftoken cookies.")
    if cookies.get("ds_user_id") and not ACCOUNT.fullmatch(cookies["ds_user_id"]):
        raise ReelError("invalid_cookie_format", "The Instagram ds_user_id cookie is invalid.")
    return cookies


def cdn_url(url):
    if not isinstance(url, str):
        raise ReelError("media_unavailable", "Instagram did not provide a media URL.")
    parts = urlsplit(url)
    host = parts.hostname or ""
    if (parts.scheme != "https" or parts.username or parts.password or parts.port is not None
            or not any(host == domain or host.endswith("." + domain)
                       for domain in ("cdninstagram.com", "fbcdn.net"))):
        raise ReelError("media_unavailable", "Unsupported Instagram media host.")
    return url


def download_cdn(url, output, max_bytes):
    """Fetch only server-provided Instagram CDN URLs, without account cookies or redirects."""
    with InstagramCDNSession() as client:
        with client.get(cdn_url(url), stream=True, timeout=40, allow_redirects=False) as response:
            if response.status_code == 429:
                raise ReelError("rate_limited", "Instagram limited requests; wait before retrying.")
            if response.status_code != 200:
                raise ReelError("media_unavailable", "Instagram media is unavailable.")
            declared = response.headers.get("content-length")
            if declared and declared.isdecimal() and int(declared) > max_bytes:
                raise ReelError("too_large", "Media exceeds the configured size limit.")
            size = 0
            for chunk in response.iter_content(chunk_size=64 * 1024):
                size += len(chunk)
                if size > max_bytes:
                    raise ReelError("too_large", "Media exceeds the configured size limit.")
                output.write(chunk)
            if not size:
                raise ReelError("media_unavailable", "Instagram returned empty media.")


def profile_data(profile):
    return {
        "id": str(profile.userid), "username": profile.username,
        "full_name": optional(profile, "full_name"),
        "biography": optional(profile, "biography"),
        "followers": count(optional(profile, "followers")),
        "following": count(optional(profile, "followees")),
        "post_count": count(optional(profile, "mediacount")),
        "private": optional(profile, "is_private"),
        "verified": optional(profile, "is_verified"),
        "_thumbnail": optional(profile, "profile_pic_url_no_iphone"),
        "fetched_at": utc_now(),
    }


def post_data(post, collection):
    is_video = bool(post.is_video)
    date = post.date_utc
    if date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)
    caption = optional(post, "caption")
    return {
        "shortcode": post.shortcode,
        "owner_id": str(post.owner_id),
        "username": optional(post, "owner_username"),
        "caption": caption or "",
        "hashtags": optional(post, "caption_hashtags") or [],
        "published_at": date.isoformat(),
        "upload_timestamp": int(date.timestamp()),
        "kind": "reel" if collection == "reels" else ("video" if is_video else
                 ("carousel" if post.typename == "GraphSidecar" else "image")),
        "is_video": is_video,
        "like_count": count(optional(post, "likes")),
        "comment_count": count(optional(post, "comments")),
        "view_count": count(optional(post, "video_view_count")) if is_video else None,
        "play_count": count(optional(post, "video_play_count")) if is_video else None,
        "duration_s": optional(post, "video_duration") if is_video else None,
        "_thumbnail": optional(post, "url"),
        "url": "https://www.instagram.com/p/" + post.shortcode + "/",
        "fetched_at": utc_now(),
    }


def public_fields(value):
    return {key: val for key, val in value.items() if not key.startswith("_")}


def average(items, key):
    values = [item[key] for item in items if type(item.get(key)) in (int, float)]
    return {"value": round(sum(values) / len(values), 2) if values else None,
            "known": len(values), "total": len(items)}


def metrics(items, followers):
    interactions = []
    for item in items:
        likes, comments = item.get("like_count"), item.get("comment_count")
        if likes is not None and comments is not None:
            interactions.append(likes + comments)
    result = {key: average(items, key) for key in ("like_count", "comment_count",
                                                     "view_count", "play_count")}
    result["engagement_rate"] = {
        "value": round(sum(interactions) / len(interactions) / followers * 100, 2)
        if interactions and followers and followers > 0 else None,
        "known": len(interactions), "total": len(items),
    }
    by_hour = {}
    for item in items:
        if item.get("like_count") is None or item.get("comment_count") is None:
            continue
        hour = datetime.fromisoformat(item["published_at"]).astimezone(timezone.utc).hour
        by_hour.setdefault(hour, []).append(item["like_count"] + item["comment_count"])
    result["by_hour_utc"] = [{"hour": h, "count": len(v), "average_interactions":
                             round(sum(v) / len(v), 2)} for h, v in sorted(by_hour.items())]
    return result


class InstagramAccounts:
    def __init__(self, directory, provider=None, *, proxy_data_dir=None, browser=None):
        self.root = Path(directory)
        self.proxy_data_dir = Path(proxy_data_dir) if proxy_data_dir is not None else self.root.parent
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.root.chmod(0o700)
        self.provider = provider
        self.browser = browser or browser_manager()
        self.lock = RLock()
        self.loaders = {}
        self.iterators = {}

    def _provider(self):
        if self.provider is None:
            try:
                import instaloader
            except ImportError:
                raise ReelError("dependency_missing", "Install reel-mcp[instagram] to connect accounts.") from None
            self.provider = instaloader
        return self.provider

    def _new_loader(self):
        provider = self._provider()
        install_instaloader_transport(provider)
        options = {
            "quiet": True,
            "max_connection_attempts": 1,
            "request_timeout": 30,
            "fatal_status_codes": [401, 403, 429],
            # All authenticated API calls stay on Instagram's web surface in
            # the signed-in Chrome page; do not invoke Instaloader's mobile API.
            "iphone_support": False,
        }
        # InstagramSession ignores this header and executes requests in Chrome,
        # so Chrome's real User-Agent and browser headers are used.
        return provider.Instaloader(**options)

    def _cooldown(self):
        try:
            until = json.loads((self.root / "cooldown.json").read_text())["until"]
        except (OSError, ValueError, KeyError, TypeError):
            return
        if until > time.time():
            raise ReelError("rate_limited", "Instagram requests are paused after a rate limit. Wait before retrying.")

    def _pause(self):
        private_json(self.root / "cooldown.json", {"until": time.time() + RATE_LIMIT_PAUSE_S})

    def _network_route(self):
        self._cooldown()
        return instagram_proxy_route(self.proxy_data_dir)

    def _call(self, func):
        """Never expose third-party exception text (which may contain secrets)."""
        self._cooldown()
        try:
            return func()
        except ReelError as exc:
            if exc.code == "rate_limited":
                self._pause()
            raise
        except Exception as exc:
            name = type(exc).__name__
            raw = str(exc).lower()
            def status(code):
                return bool(re.search(r'\b(?:http(?: error)?|status(?: code)?|responded with|response(?: status)?)[\s:="\\]+'
                                      + str(code) + r'\b|\b' + str(code)
                                      + r'\s+(?:client error|too many requests|unauthorized|forbidden)\b', raw))
            if name == "TooManyRequestsException" or status(429) or "too many requests" in raw or "rate limit" in raw:
                self._pause()
                code, msg = "rate_limited", "Instagram limited requests; wait before retrying."
            elif "feedback_required" in raw:
                code, msg = "challenge_required", "Instagram restricted this request. Check the browser or Instagram app before trying again."
            elif "challenge" in raw or "checkpoint" in raw:
                code, msg = "challenge_required", "Complete Instagram's security check in the login browser or Instagram app, then reconnect."
            elif name == "BadCredentialsException":
                code, msg = "bad_credentials", "Incorrect credentials or verification code."
            elif name == "LoginRequiredException" or "logged out" in raw or "login_required" in raw or "redirected to login page" in raw or status(401):
                code, msg = "session_unverified", "Instagram session expired. Check or reconnect the authorized account."
            elif name in ("LoginException", "PrivateProfileNotFollowedException"):
                code, msg = "access_denied", "Instagram denied access. Check or reconnect the authorized account."
            elif name in ("QueryReturnedNotFoundException", "ProfileNotExistsException"):
                code, msg = "not_found", "Instagram content or account is unavailable."
            elif name == "QueryReturnedForbiddenException" or status(403) or "forbidden" in raw:
                code, msg = "access_denied", "Instagram denied this request."
            else:
                code, msg = "instagram_unavailable", "Instagram request failed. Check connectivity and try again later."
            raise ReelError(code, msg) from None

    def _account_call(self, state, func):
        try:
            return self._call(func)
        except ReelError as exc:
            if exc.code in ("session_unverified", "challenge_required"):
                state["status"] = "unverified"
                state["checked_at"] = utc_now()
                self._write(state)
                self._invalidate(state["profile"]["id"])
            raise

    def _path(self, account_id):
        if not isinstance(account_id, str) or not ACCOUNT.fullmatch(account_id):
            raise ReelError("invalid_account", "Invalid Instagram account.")
        return self.root / account_id / "account.json"

    def _read(self, account_id):
        try:
            return json.loads(self._path(account_id).read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise ReelError("account_not_found", "Instagram account is not connected.") from None

    def _write(self, state):
        private_json(self._path(state["profile"]["id"]), state)

    def _invalidate(self, account_id):
        self.loaders.pop(account_id, None)
        for key in list(self.iterators):
            if key[0] == account_id:
                self.iterators.pop(key)

    def _loader(self, state, *, checking=False):
        if not checking and state["status"] != "connected":
            raise ReelError("session_unverified", "Check or reconnect the Instagram account first.")
        account_id = state["profile"]["id"]
        if state.get("auth_mode") == "chrome":
            validate_attached_chrome_route(resolve_route(self.proxy_data_dir))
            # Re-read the current viewer identity from the attached browser for
            # every account operation. Never trust a stale Python-side marker
            # after the user switches accounts in Chrome.
            current_id = self.browser.viewer_id()
            if current_id != account_id:
                raise ReelError(
                    "session_unverified",
                    "The selected Chrome profile is signed into a different Instagram account. Reconnect the intended account.",
                )
            if account_id not in self.loaders:
                loader = self._new_loader()
                loader.context._session.cookies.set("ds_user_id", account_id)
                loader.context._session.cookies.set("sessionid", f"chrome:{account_id}")
                loader.context.username = state["profile"]["username"]
                loader._reel_auth_mode = "chrome"
                self.loaders[account_id] = loader
            loader = self.loaders[account_id]
            loader.context._session.cookies.set("ds_user_id", account_id)
            loader.context._session.cookies.set("sessionid", f"chrome:{account_id}")
            cache = getattr(loader.context, "_web_api_tokens_cache", None)
            if isinstance(cache, dict):
                cache.clear()
            return loader

        if account_id not in self.loaders:
            loader = self._new_loader()
            # Legacy locally imported sessions remain readable for migration.
            self._call(lambda: loader.load_session(state["profile"]["username"], state["session"]))
            loader._reel_auth_mode = "cookie"
            self.loaders[account_id] = loader
        return self.loaders[account_id]

    def _verified_profile(self, loader, username=None):
        errors = getattr(loader.context, "error_log", [])
        start = len(errors)
        actual = self._call(loader.test_login)
        # Instaloader.test_login may catch transport/fatal-status exceptions and return None.
        if not actual and len(errors) > start:
            def failed_check():
                raise RuntimeError(" ".join(str(error) for error in errors[start:]))
            self._call(failed_check)
        if not actual or (username is not None and actual.casefold() != username.casefold()):
            raise ReelError("session_unverified", "Instagram session could not be verified. Reconnect if necessary.")
        if username is None:
            # After verifying the Chrome-backed identity, set Instaloader's
            # username marker. The real browser cookies remain inside Chrome.
            self._call(lambda: loader.load_session(actual, loader.save_session()))
        profile = self._call(lambda: self._provider().Profile.from_username(loader.context, actual))
        if profile.username.casefold() != actual.casefold():
            raise ReelError("session_unverified", "Instagram returned a different account identity.")
        return self._call(lambda: profile_data(profile))

    def _record_profile(self, state, profile):
        state["profile"] = profile
        state["status"] = "connected"
        state["checked_at"] = utc_now()
        day = profile["fetched_at"][:10]
        sample = {"date": day, "followers": profile["followers"],
                  "following": profile["following"], "post_count": profile["post_count"]}
        history = state.setdefault("history", [])
        if history and history[-1]["date"] == day:
            history[-1] = sample
        else:
            history.append(sample)

    def _store_profile(self, loader, profile):
        account_id = profile["id"]
        try:
            state = self._read(account_id)
        except ReelError as exc:
            if exc.code != "account_not_found":
                raise
            state = {"catalogs": {}, "history": []}
        self._record_profile(state, profile)
        state["auth_mode"] = getattr(loader, "_reel_auth_mode", "cookie")
        saved_session = self._call(loader.save_session)
        state["session"] = ({"ds_user_id": account_id}
                            if state["auth_mode"] == "chrome" else saved_session)
        self._write(state)
        self._invalidate(account_id)
        self.loaders[account_id] = loader
        return self._public_account(state)

    def browser_login_route(self):
        """Read the selected route without changing it or opening a connection."""
        with self.lock:
            self._cooldown()
            return resolve_route(self.proxy_data_dir)

    def pause_browser_login(self):
        with self.lock:
            self._pause()

    def import_cookie_text(self, raw):
        """Import a manually exported Instagram cookie set through the selected route."""
        cookies = parse_instagram_cookies(raw)
        expected_proxy = self.browser_login_route()
        return self.import_browser_session(cookies, expected_proxy)

    def import_browser_session(self, cookies, expected_proxy):
        """Verify and persist an explicitly user-supplied Instagram cookie set."""
        if (not isinstance(cookies, dict) or not all(isinstance(k, str) and isinstance(v, str)
                for k, v in cookies.items()) or not cookies.get("sessionid")
                or not cookies.get("csrftoken")
                or (cookies.get("ds_user_id") and not ACCOUNT.fullmatch(cookies["ds_user_id"]))):
            raise ReelError("browser_not_logged_in", "The supplied data does not contain a valid Instagram session.")
        with self.lock, self._network_route() as route:
            if route != expected_proxy:
                raise ReelError("proxy_changed", "The selected proxy changed. Import the cookies again.")
            loader = self._new_loader()
            # Cookie values stay in memory until Instaloader verifies the identity;
            # only the resulting local session is persisted with private file permissions.
            self._call(lambda: loader.context.update_cookies(cookies))
            # Match Instaloader 4.16.1's documented browser-cookie import flow:
            # test_login() must run against the cookie-updated anonymous context.
            # Only mark the context authenticated after Instagram returns the
            # actual username; _verified_profile then reloads the verified session.
            profile = self._verified_profile(loader)
            expected_id = cookies.get("ds_user_id")
            if expected_id and profile["id"] != expected_id:
                raise ReelError("session_unverified", "Instagram returned a different account identity.")
            loader.context.username = profile["username"]
            return self._store_profile(loader, profile)

    def connect_chrome(self, profile_dir=None):
        """Connect the signed-in account in the user's existing Chrome profile."""
        with self.lock, self._network_route() as route:
            validate_attached_chrome_route(route)
            self.browser.open_instagram(profile_dir)
            viewer_id = self.browser.viewer_id()
            loader = self._new_loader()
            # Instaloader needs the viewer ID to run its web GraphQL identity
            # check. This ID comes from Instagram's page bootstrap, not a cookie.
            loader.context._session.cookies.set("ds_user_id", viewer_id)
            loader.context._session.cookies.set("sessionid", f"chrome:{viewer_id}")
            loader._reel_auth_mode = "chrome"
            profile = self._verified_profile(loader)
            if profile["id"] != viewer_id:
                raise ReelError("session_unverified", "The Chrome Instagram identity did not match the verified profile.")
            return self._store_profile(loader, profile)

    def _public_account(self, state):
        return {**public_fields(state["profile"]), "status": state["status"],
                "checked_at": state["checked_at"]}

    def accounts(self):
        with self.lock:
            return [self._public_account(self._read(p.name)) for p in sorted(self.root.iterdir())
                    if p.is_dir() and ACCOUNT.fullmatch(p.name) and (p / "account.json").is_file()]

    def check(self, account_id):
        with self.lock, self._network_route():
            state = self._read(account_id)
            loader = self._loader(state, checking=True)
            try:
                profile = self._verified_profile(loader, state["profile"]["username"])
                if profile["id"] != account_id:
                    raise ReelError("session_unverified", "Session identity does not match the connected account.")
            except ReelError as exc:
                if exc.code not in ("rate_limited", "instagram_unavailable", "proxy_required", "proxy_connection_failed", "chrome_route_unsupported"):
                    state["status"] = "unverified"
                    state["checked_at"] = utc_now()
                    self._write(state)
                    self._invalidate(account_id)
                raise
            self._record_profile(state, profile)
            state["auth_mode"] = getattr(loader, "_reel_auth_mode", state.get("auth_mode", "cookie"))
            state["session"] = self._call(loader.save_session)
            self._write(state)
            return self._public_account(state)

    def disconnect(self, account_id):
        with self.lock:
            self._read(account_id)
            self._invalidate(account_id)
            shutil.rmtree(self._path(account_id).parent)

    def _collection(self, collection):
        if collection not in COLLECTIONS:
            raise ReelError("invalid_collection", "Invalid Instagram collection.")

    def overview(self, account_id):
        with self.lock:
            state = self._read(account_id)
            followers = state["profile"]["followers"]
            summaries = {}
            for collection in ("posts", "reels"):
                catalog = state["catalogs"].get(collection, {})
                items = [item for item in catalog.get("items", []) if item["owner_id"] == account_id]
                summaries[collection] = {"loaded": len(items), "complete": catalog.get("complete", False),
                                         **metrics(items, followers)}
            return {"profile": self._public_account(state), "history": state["history"],
                    "metrics": summaries}

    def _catalog(self, state, collection):
        self._collection(collection)
        return state["catalogs"].get(collection, {"items": [], "complete": False})

    def _cursor_valid(self, catalog):
        cursor = catalog.get("cursor")
        return isinstance(cursor, dict) and (cursor.get("best_before") is None
                                             or cursor["best_before"] > time.time())

    def catalog(self, account_id, collection):
        with self.lock:
            state = self._read(account_id)
            catalog = self._catalog(state, collection)
            return {"items": [public_fields(item) for item in catalog["items"]],
                    "complete": catalog["complete"], "loaded": len(catalog["items"]),
                    "can_continue": (not catalog["complete"] and
                                     (not catalog.get("fetched_at") or
                                      (account_id, collection) in self.iterators or self._cursor_valid(catalog))),
                    "fetched_at": catalog.get("fetched_at")}

    def fetch_page(self, account_id, collection, refresh=False):
        self._collection(collection)
        with self.lock:
            state = self._read(account_id)
            key = (account_id, collection)
            old = self._catalog(state, collection)
            if not refresh and old["complete"]:
                return self.catalog(account_id, collection)
            with self._network_route():
                return self._fetch_page(state, collection, refresh, old, key)

    def _fetch_page(self, state, collection, refresh, old, key):
        account_id = state["profile"]["id"]
        loader = self._loader(state)
        items = {} if refresh else {item["shortcode"]: item for item in old["items"]}
        if refresh:
            self.iterators.pop(key, None)
        def fetch():
            if key not in self.iterators:
                if not refresh and old.get("fetched_at") and not self._cursor_valid(old):
                    raise ReelError("refresh_required", "This scan cannot be resumed. Refresh to start a new scan.")
                profile = self._provider().Profile.from_username(loader.context, state["profile"]["username"])
                if str(profile.userid) != account_id:
                    raise ReelError("session_unverified", "Account identity does not match.")
                method = {"posts": "get_posts", "reels": "get_reels", "saved": "get_saved_posts"}[collection]
                iterator = iter(getattr(profile, method)())
                if not refresh and old.get("cursor"):
                    try:
                        iterator.thaw(self._provider().FrozenNodeIterator(**old["cursor"]))
                    except (AttributeError, TypeError, ValueError):
                        raise ReelError("refresh_required", "This scan cannot be resumed. Refresh to start a new scan.") from None
                    except self._provider().exceptions.InvalidArgumentException:
                        raise ReelError("refresh_required", "This scan cannot be resumed. Refresh to start a new scan.") from None
                self.iterators[key] = iterator
            iterator = self.iterators[key]
            complete = False
            for _ in range(PAGE_SIZE):
                try:
                    post = next(iterator)
                except StopIteration:
                    complete = True
                    break
                item = post_data(post, collection)
                if collection != "saved" and item["owner_id"] != account_id:
                    continue
                if CODE.fullmatch(item["shortcode"]):
                    items[item["shortcode"]] = item
            cursor = None
            if complete:
                self.iterators.pop(key, None)
            elif callable(getattr(iterator, "freeze", None)):
                # NodeIterator supports this; other iterator implementations may not.
                # If serialization is unavailable, the in-memory iterator still works.
                try:
                    candidate = iterator.freeze()._asdict()
                    json.dumps(candidate, allow_nan=False)
                    cursor = candidate
                except (AttributeError, TypeError, ValueError):
                    cursor = None
            state["catalogs"][collection] = {"items": list(items.values()), "complete": complete,
                                             "fetched_at": utc_now(), "cursor": cursor}
            state["auth_mode"] = getattr(loader, "_reel_auth_mode", state.get("auth_mode", "cookie"))
            state["session"] = loader.save_session()
            self._write(state)
        try:
            self._account_call(state, fetch)
        except Exception:
            self.iterators.pop(key, None)
            raise
        return self.catalog(account_id, collection)

    def _item(self, state, collection, shortcode):
        if not isinstance(shortcode, str) or not CODE.fullmatch(shortcode):
            raise ReelError("invalid_content", "Invalid Instagram content.")
        for item in self._catalog(state, collection)["items"]:
            if item["shortcode"] == shortcode:
                return item
        raise ReelError("content_not_found", "Load this content from the connected account first.")

    def validate_video(self, account_id, collection, shortcode):
        with self.lock:
            state = self._read(account_id)
            item = self._item(state, collection, shortcode)
            if state["status"] != "connected":
                raise ReelError("session_unverified", "Check or reconnect the Instagram account first.")
            if not item["is_video"]:
                raise ReelError("not_video", "Only standalone videos can use the current video analyzer.")
            self._cooldown()
            route = resolve_route(self.proxy_data_dir)
            if state.get("auth_mode") == "chrome":
                validate_attached_chrome_route(route)
            return public_fields(item)

    def _post(self, state, item):
        loader = self._loader(state)
        post = self._account_call(state, lambda: self._provider().Post.from_shortcode(loader.context, item["shortcode"]))
        if post.shortcode != item["shortcode"] or str(post.owner_id) != item["owner_id"]:
            raise ReelError("content_mismatch", "Instagram returned different content.")
        return post

    def _web_comments(self, post):
        """Use the web GraphQL comments connection; never fall back to i.instagram.com."""
        from datetime import datetime
        from instaloader.nodeiterator import NodeIterator
        from instaloader.structures import PostComment, PostCommentAnswer

        provider = self._provider()
        if getattr(provider, "instaloadercontext", None) is None:
            # Offline fake providers keep their own comment iterator.
            return post.get_comments()

        context = post._context
        if not context.is_logged_in:
            raise ReelError("session_unverified", "The Chrome Instagram session is not authenticated.")
        if post.comments == 0:
            return []

        def answer(node):
            return PostCommentAnswer(
                id=int(node["id"]),
                created_at_utc=datetime.utcfromtimestamp(node["created_at"]),
                text=node["text"],
                owner=provider.Profile(context, node["owner"]),
                likes_count=node.get("edge_liked_by", {}).get("count", 0),
            )

        def answers(node):
            if "edge_threaded_comments" not in node:
                return
            edge = node["edge_threaded_comments"]
            if edge.get("count", 0) == 0:
                return
            children = edge.get("edges", [])
            if edge["count"] == len(children):
                yield from (answer(item["node"]) for item in children)
                return
            yield from NodeIterator(
                context,
                "51fdd02b67508306ad4484ff574a0b62",
                lambda data: data["data"]["comment"]["edge_threaded_comments"],
                answer,
                {"comment_id": node["id"]},
                f"https://www.instagram.com/p/{post.shortcode}/",
            )

        def comment(node):
            return PostComment(context=context, node=node, answers=answers(node), post=post)

        try:
            edges = post._field("edge_media_to_parent_comment", "edges")
        except KeyError:
            edges = post._field("edge_media_to_comment", "edges")
        answer_count = sum(
            item["node"].get("edge_threaded_comments", {}).get("count", 0)
            for item in edges
        )
        if post.comments == len(edges) + answer_count:
            return [comment(item["node"]) for item in edges]

        return NodeIterator(
            context,
            "97b41c52301f77ce508f55e66d17620e",
            lambda data: data["data"]["shortcode_media"]["edge_media_to_parent_comment"],
            comment,
            {"shortcode": post.shortcode},
            f"https://www.instagram.com/p/{post.shortcode}/",
        )

    def comments(self, account_id, collection, shortcode, refresh=False):
        with self.lock, self._network_route():
            state = self._read(account_id)
            item = self._item(state, collection, shortcode)
            key = (account_id, "comments", shortcode)
            if state["status"] != "connected":
                raise ReelError("session_unverified", "Check or reconnect the Instagram account first.")
            if refresh or key not in self.iterators:
                post = self._post(state, item)
                self.iterators[key] = self._account_call(state, lambda: iter(self._web_comments(post)))
            self._cooldown()
            results = []
            complete = False
            try:
                for _ in range(20):
                    try:
                        comment = next(self.iterators[key])
                    except StopIteration:
                        complete = True
                        self.iterators.pop(key, None)
                        break
                    results.append({"id": str(comment.id), "username": comment.owner.username,
                                    "text": comment.text, "likes": count(optional(comment, "likes_count")),
                                    "date": comment.created_at_utc.isoformat()})
            except Exception as exc:
                self.iterators.pop(key, None)
                def fail():
                    raise exc
                self._account_call(state, fail)
            return {"items": results, "complete": complete}

    def thumbnail(self, account_id, collection=None, shortcode=None):
        from PIL import Image, ImageOps
        with self.lock:
            state = self._read(account_id)
            item = state["profile"] if collection is None else self._item(state, collection, shortcode)
            name = "avatar" if collection is None else shortcode
            cache = self._path(account_id).parent / (name + ".jpg")
            if cache.is_file() and time.time() - cache.stat().st_mtime < 86400:
                return cache.read_bytes()
            raw = io.BytesIO()
            if state["status"] != "connected":
                raise ReelError("session_unverified", "Check or reconnect the Instagram account first.")
            try:
                with self._network_route() as route:
                    if state.get("auth_mode") == "chrome":
                        validate_attached_chrome_route(route)
                    self._call(lambda: download_cdn(item.get("_thumbnail"), raw, 6 * 1024 * 1024))
            except ReelError as exc:
                # A signed CDN URL can expire. Do not retry denied/rate-limited requests;
                # use the existing thumbnail until a user refreshes the catalog.
                if cache.is_file() and exc.code in ("media_unavailable", "rate_limited", "instagram_unavailable", "proxy_required", "proxy_connection_failed"):
                    return cache.read_bytes()
                raise
            raw.seek(0)
            try:
                with Image.open(raw) as image:
                    if image.width * image.height > 25_000_000:
                        raise ValueError("Image too large")
                    thumb = ImageOps.contain(image.convert("RGB"), (480, 640))
                    buf = io.BytesIO()
                    thumb.save(buf, format="JPEG", quality=84)
            except (OSError, ValueError):
                raise ReelError("media_unavailable", "Invalid Instagram thumbnail.") from None
            data = buf.getvalue()
            fd, tmp = tempfile.mkstemp(prefix=".thumb-", dir=cache.parent)
            try:
                with os.fdopen(fd, "wb") as file:
                    file.write(data)
                os.replace(tmp, cache)
            finally:
                Path(tmp).unlink(missing_ok=True)
            return data

    def fetch_video(self, account_id, collection, shortcode, destination, settings):
        with self.lock, self._network_route():
            state = self._read(account_id)
            item = self._item(state, collection, shortcode)
            if not item["is_video"]:
                raise ReelError("not_video", "Only standalone videos can use the current video analyzer.")
            post = self._post(state, item)
            if not post.is_video:
                raise ReelError("not_video", "Instagram no longer exposes this video.")
            duration = self._account_call(state, lambda: optional(post, "video_duration"))
            if duration is not None and duration > settings.max_duration_s:
                raise ReelError("too_long", "Video exceeds the configured duration limit.")
            url = self._account_call(state, lambda: post.video_url)
            metadata = public_fields(self._account_call(state, lambda: post_data(post, collection)))
            try:
                with Path(destination).open("xb") as file:
                    self._call(lambda: download_cdn(url, file, settings.max_video_mb * 1024 * 1024))
            except Exception:
                Path(destination).unlink(missing_ok=True)
                raise
            metadata.update(platform="Instagram", account_id=account_id, collection=collection)
            return ReelMedia(Path(destination), "instagram_account", metadata,
                             ["Retrieved using the user's connected Instagram account."])
