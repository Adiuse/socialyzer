"""Fail-closed SOCKS5 transport for authorized Instagram accounts.

Instaloader 4.16.1 creates fresh requests sessions for login, load_session,
anonymous requests and copies used by GraphQL/mobile API. Its context module
does not expose a session factory. Adapt that module alone, not requests
globally, and bind the selected endpoint to each account network operation.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from urllib.parse import urlsplit

import requests

from . import proxy_pool
from .errors import ReelError

_ROUTE = ContextVar("instagram_selected_proxy", default=None)
_INSTALL_LOCK = Lock()


def require_selected_proxy(data_dir):
    """Use the same persisted selection as the existing Next Proxy UI."""
    endpoint = proxy_pool.selected_proxy(data_dir)
    if not endpoint:
        raise ReelError("proxy_required", "Select a SOCKS5 proxy using Next Proxy in the analyzer first.")
    return proxy_pool.proxy_url(endpoint)


@contextmanager
def proxy_route(route):
    """Bind one explicit SOCKS5h route for a complete network operation."""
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
    """Backward-compatible public-proxy route binding."""
    with proxy_route(require_selected_proxy(data_dir)) as route:
        yield route


def current_proxy_url():
    route = _ROUTE.get()
    if not route:
        raise ReelError("proxy_required", "No selected SOCKS5 route is bound to this Instagram request.")
    return route


class InstagramSession(requests.Session):
    """Enforce the chosen SOCKS5h route and certificate validation on every send."""
    media_only = False

    def __init__(self):
        super().__init__()
        self.trust_env = False
        self.verify = True

    def send(self, request, **kwargs):
        proxy = current_proxy_url()
        parts = urlsplit(request.url)
        host = (parts.hostname or "").lower()
        domains = ("cdninstagram.com", "fbcdn.net") if self.media_only else ("instagram.com",)
        if (parts.scheme != "https" or parts.username or parts.password
                or parts.port not in (None, 443)
                or not any(host == domain or host.endswith("." + domain) for domain in domains)):
            raise ReelError("access_denied", "Unexpected Instagram HTTPS destination was refused.")
        # Session settings, caller-supplied proxy overrides and environment proxy
        # bypass rules cannot replace the selected route. Redirect sends pass here too.
        kwargs["proxies"] = {"http": proxy, "https": proxy, "all": proxy}
        kwargs["verify"] = True
        kwargs["cert"] = None
        try:
            response = super().send(request, **kwargs)
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            raise ReelError("proxy_connection_failed",
                            "Connection through the selected SOCKS5 proxy failed. Check the proxy and retry manually.") from None
        if response.status_code == 429:
            response.close()
            raise ReelError("rate_limited", "Instagram limited requests; wait before retrying.")
        return response


class InstagramCDNSession(InstagramSession):
    """Independent cookie-free media transport using the same operation route."""
    media_only = True


class _InstaloaderRequests:
    """Module-local facade: all other requests attributes remain unchanged."""
    Session = InstagramSession

    def __getattr__(self, name):
        return getattr(requests, name)


def install_instaloader_transport(provider):
    """Adapt only the verified Instaloader context session creation points."""
    context_module = getattr(provider, "instaloadercontext", None)
    if context_module is None:
        # Injected offline providers do not create real Instaloader sessions.
        # The real package imports this module during initialization.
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
