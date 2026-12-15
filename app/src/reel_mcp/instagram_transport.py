"""Instagram transport through the user's authenticated Chrome page.

Instaloader's web requests run inside the attached Chrome profile using the
Hubsup Puppeteer bridge. Chrome owns cookies; they are never exported to Python.
CDN media downloads remain cookie-free and use the explicitly selected SOCKS5 route.
"""
from __future__ import annotations

import base64
import io
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from urllib.parse import urlsplit

import requests
from requests.structures import CaseInsensitiveDict

from . import proxy_pool
from .errors import ReelError
from .instagram_browser import manager as browser_manager

_ROUTE = ContextVar("instagram_selected_proxy", default=None)
_INSTALL_LOCK = Lock()


def require_selected_proxy(data_dir):
    endpoint = proxy_pool.selected_proxy(data_dir)
    if not endpoint:
        raise ReelError("proxy_required", "Select a SOCKS5 proxy using Next Proxy in the analyzer first.")
    return proxy_pool.proxy_url(endpoint)


@contextmanager
def proxy_route(route):
    if not isinstance(route, str):
        raise ReelError("proxy_required", "A SOCKS5 route is required.")
    parts = urlsplit(route)
    if (parts.scheme != "socks5h" or not parts.hostname or parts.port is None
            or parts.username is not None or parts.password is not None
            or parts.path not in ("", "/")):
        raise ReelError("invalid_proxy", "The selected SOCKS5 route is invalid.")
    token = _ROUTE.set(route)
    try:
        yield route
    finally:
        _ROUTE.reset(token)


@contextmanager
def selected_proxy_route(data_dir):
    with proxy_route(require_selected_proxy(data_dir)) as route:
        yield route


def current_proxy_url():
    route = _ROUTE.get()
    if not route:
        raise ReelError("proxy_required", "No selected SOCKS5 route is bound to this Instagram request.")
    return route


class InstagramSession(requests.Session):
    """Requests-compatible adapter that executes Instagram web calls in Chrome."""
    def __init__(self):
        super().__init__()
        self.trust_env = False
        self.verify = True
        self._cdn_session = InstagramCDNSession()

    def close(self):
        try:
            self._cdn_session.close()
        finally:
            super().close()

    def send(self, request, **kwargs):
        parts = urlsplit(request.url)
        host = (parts.hostname or "").lower()
        if (parts.scheme == "https" and parts.port in (None, 443)
                and not parts.username and not parts.password
                and any(host == domain or host.endswith("." + domain)
                        for domain in ("cdninstagram.com", "fbcdn.net"))):
            # Instaloader may HEAD media URLs while choosing the best video
            # variant. Keep those cookie-free and on the selected SOCKS route.
            request.headers.pop("Cookie", None)
            request.headers.pop("Authorization", None)
            request.headers.pop("User-Agent", None)
            return self._cdn_session.send(request, **kwargs)
        if (parts.scheme != "https" or host != "www.instagram.com"
                or parts.username or parts.password or parts.port not in (None, 443)):
            raise ReelError("access_denied", "Only Instagram web and CDN destinations are allowed.")

        body = request.body
        if body is None:
            body_bytes = b""
        elif isinstance(body, str):
            body_bytes = body.encode("utf-8")
        elif isinstance(body, (bytes, bytearray, memoryview)):
            body_bytes = bytes(body)
        else:
            raise ReelError("access_denied", "Unsupported Instagram request body type.")

        # Never forward a Python cookie jar or a synthetic User-Agent. Chrome
        # supplies its own authenticated cookies, browser headers and User-Agent.
        headers = {
            key: value for key, value in request.headers.items()
            if key.lower() not in ("cookie", "user-agent", "host", "origin", "referer", "accept-language")
        }
        referer = request.headers.get("Referer", "")
        result = browser_manager().fetch(
            url=request.url,
            method=request.method,
            headers=headers,
            body_base64=base64.b64encode(body_bytes).decode("ascii") if body_bytes else "",
            referer=referer,
            timeout=60,
        )

        try:
            content = base64.b64decode(result.get("body_base64", ""), validate=True)
            status = int(result["status"])
            response_headers = CaseInsensitiveDict(dict(result.get("headers", [])))
        except (ValueError, TypeError, KeyError):
            raise ReelError("browser_transport_error", "Chrome returned an invalid Instagram response.") from None

        response = requests.Response()
        response.status_code = status
        response.reason = str(result.get("status_text") or "")
        response.headers = response_headers
        response.url = str(result.get("url") or request.url)
        response.request = request
        response._content = content
        response._content_consumed = True
        response.encoding = requests.utils.get_encoding_from_headers(response.headers)
        response.raw = io.BytesIO(content)
        if status == 429:
            response.close()
            raise ReelError("rate_limited", "Instagram limited requests; wait before retrying.")
        return response


class InstagramCDNSession(requests.Session):
    """Cookie-free media transport pinned to the selected SOCKS5 route."""
    def __init__(self):
        super().__init__()
        self.trust_env = False
        self.verify = True

    def send(self, request, **kwargs):
        proxy = current_proxy_url()
        parts = urlsplit(request.url)
        host = (parts.hostname or "").lower()
        allowed = ("cdninstagram.com", "fbcdn.net")
        if (parts.scheme != "https" or parts.username or parts.password
                or parts.port not in (None, 443)
                or not any(host == domain or host.endswith("." + domain) for domain in allowed)):
            raise ReelError("access_denied", "Unexpected Instagram CDN destination was refused.")
        kwargs["proxies"] = {"http": proxy, "https": proxy, "all": proxy}
        kwargs["verify"] = True
        kwargs["cert"] = None
        try:
            response = super().send(request, **kwargs)
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            raise ReelError(
                "proxy_connection_failed",
                "Connection through the selected SOCKS5 proxy failed. Check the proxy and retry manually.",
            ) from None
        if response.status_code == 429:
            response.close()
            raise ReelError("rate_limited", "Instagram limited requests; wait before retrying.")
        return response


class _InstaloaderRequests:
    """Module-local facade; never patches requests globally."""
    Session = InstagramSession

    def __getattr__(self, name):
        return getattr(requests, name)


def install_instaloader_transport(provider):
    """Adapt only Instaloader's module-local requests.Session factory."""
    context_module = getattr(provider, "instaloadercontext", None)
    if context_module is None:
        if getattr(provider, "__name__", "") == "instaloader":
            raise ReelError("dependency_missing", "Unsupported Instaloader transport API.")
        return
    with _INSTALL_LOCK:
        original = context_module.requests
        if isinstance(original, _InstaloaderRequests):
            return
        if original is not requests:
            raise ReelError("dependency_missing", "Unexpected Instaloader transport configuration.")
        context_module.requests = _InstaloaderRequests()
