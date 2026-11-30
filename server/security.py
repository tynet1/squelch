"""
Request guards for a no-password API.

Squelch listens on 127.0.0.1 and is reached through `tailscale serve`, which
terminates HTTPS on the tailnet name (e.g. https://gobox.tail1234.ts.net) and
proxies to it. That alone keeps the LAN out. These guards cover the browser:

* Host check (DNS rebinding): only Host names in SQUELCH_ALLOWED_HOSTS are
  served, so a hostile domain pointed at this machine's address gets 400.
  Default: localhost, 127.0.0.1, ::1 and any *.ts.net name.
* Origin check (cross-site requests): a POST/PUT/PATCH/DELETE or a WebSocket
  upgrade from a browser must come from a page on this same host (or one in
  SQUELCH_ALLOWED_ORIGINS). Otherwise any web page you happen to open could
  fire blind "simple" POSTs such as /api/record/start.
  Requests with no Origin and no Sec-Fetch-Site (curl, scripts on the box)
  are allowed: they are not something a web page can trigger.
* Optional Tailscale identity: with SQUELCH_ALLOWED_USERS set (comma
  separated Tailscale logins, e.g. "tyler@github"), every request must carry
  a Tailscale-User-Login header from that list. `tailscale serve` adds that
  header for tailnet users; nothing off the box can forge it because the
  server only listens on localhost.

Set SQUELCH_ALLOWED_HOSTS="*" to turn the Host check off (not recommended).
"""

from __future__ import annotations

import fnmatch
import json
import os
from typing import Iterable, Optional
from urllib.parse import urlsplit

DEFAULT_HOSTS = ("localhost", "127.0.0.1", "::1", "*.ts.net")
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _split(value: str) -> list[str]:
    return [v.strip().lower() for v in value.split(",") if v.strip()]


def allowed_hosts_from_env() -> list[str]:
    v = os.getenv("SQUELCH_ALLOWED_HOSTS", "")
    return _split(v) if v.strip() else list(DEFAULT_HOSTS)


def allowed_origins_from_env() -> list[str]:
    return _split(os.getenv("SQUELCH_ALLOWED_ORIGINS", ""))


def allowed_users_from_env() -> list[str]:
    return _split(os.getenv("SQUELCH_ALLOWED_USERS", ""))


def _host_only(host: str) -> str:
    """Strip the port from a Host header value (handles [v6]:port)."""
    host = host.strip().lower()
    if host.startswith("["):
        end = host.find("]")
        return host[1:end] if end > 0 else host
    if host.count(":") == 1:
        return host.split(":", 1)[0]
    return host


def host_allowed(host: str, patterns: Iterable[str]) -> bool:
    name = _host_only(host)
    if not name:
        return False
    for p in patterns:
        if p == "*" or name == p or (p.startswith("*.") and fnmatch.fnmatch(name, p)):
            return True
    return False


def origin_allowed(origin: str, hosts: Iterable[str], extra: Iterable[str]) -> bool:
    """Same-origin check: the page's host:port must be the host it is talking to."""
    origin = origin.strip().lower()
    if origin in extra:
        return True
    parts = urlsplit(origin)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return False   # "null" (sandboxed iframes, file://) and other oddities
    return any(parts.netloc == h.strip().lower() for h in hosts if h)


class RequestGuard:
    """Pure ASGI middleware, so it covers WebSocket upgrades as well as HTTP."""

    def __init__(self, app, allowed_hosts: Optional[list[str]] = None,
                 allowed_origins: Optional[list[str]] = None,
                 allowed_users: Optional[list[str]] = None):
        self.app = app
        self.hosts = allowed_hosts if allowed_hosts is not None else allowed_hosts_from_env()
        self.origins = allowed_origins if allowed_origins is not None else allowed_origins_from_env()
        self.users = allowed_users if allowed_users is not None else allowed_users_from_env()

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        host = headers.get("host", "")

        reason = self._check(scope, headers, host)
        if reason is None:
            return await self.app(scope, receive, send)

        if scope["type"] == "websocket":
            # Refuse the upgrade before accepting it.
            await send({"type": "websocket.close", "code": 1008, "reason": reason[1]})
            return
        status, detail = reason
        body = json.dumps({"detail": detail}).encode()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})

    def _check(self, scope, headers: dict, host: str) -> Optional[tuple[int, str]]:
        if not host_allowed(host, self.hosts):
            return 400, "Invalid host header"

        if self.users:
            login = headers.get("tailscale-user-login", "").strip().lower()
            if login not in self.users:
                return 403, "Not an allowed Tailscale user"

        state_changing = scope["type"] == "websocket" or scope.get("method", "GET").upper() in UNSAFE_METHODS
        if not state_changing:
            return None

        origin = headers.get("origin")
        if origin:
            # tailscale serve keeps the Host header; X-Forwarded-Host covers a
            # proxy that rewrites it (only local processes can reach us).
            served_as = [host, headers.get("x-forwarded-host", "")]
            if not origin_allowed(origin, served_as, self.origins):
                return 403, "Cross-site request refused"
            return None
        # No Origin: modern browsers still send Sec-Fetch-Site. Only a
        # non-browser client sends neither.
        site = headers.get("sec-fetch-site", "").lower()
        if site and site not in ("same-origin", "none"):
            return 403, "Cross-site request refused"
        return None
