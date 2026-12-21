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
  header for tailnet users. It is only believed from a loopback peer (that is
  tailscale serve); uvicorn runs with --no-proxy-headers so X-Forwarded-For
  can't make a remote peer look local.
* Only this machine: with LAN mode off, any peer that isn't loopback is
  refused outright, even if SQUELCH_BIND was opened up by mistake.

Set SQUELCH_ALLOWED_HOSTS="*" to turn the Host check off (not recommended).

LAN mode (opt-in, for a go box with no internet)
-------------------------------------------------
Tailscale needs internet to log in, renew keys and issue certificates, so a go
box in the field can lock you out of your own scanner. Set
SQUELCH_LAN_PASSWORD (8+ characters) and SQUELCH_BIND=0.0.0.0, and a phone on
the go box's Wi-Fi can open http://<box-ip>:8888/ and sign in with that
password. Requests from this machine are trusted as before (tailscale serve
connects from 127.0.0.1, so https://<box>.ts.net/ keeps working with no
password); every other peer, including a tailnet device that connects
straight to port 8888, must sign in or send "Authorization: Bearer
<password>". Wrong passwords count against the same limit either way (five a
minute per address, and a cap across all addresses). Sign-ins last 30 days;
changing the password signs everyone out, and so does "Sign out everywhere"
in Settings (POST /logout?all=1), which makes a new LAN secret. With LAN mode off (no password, or
one too short), non-local peers are refused.
"""

from __future__ import annotations

import fnmatch
import hashlib
import hmac
import html
import ipaddress
import json
import os
import secrets
import time
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import parse_qs, quote, urlsplit

DEFAULT_HOSTS = ("localhost", "127.0.0.1", "::1", "*.ts.net")
# Called by services on this machine, not by a person through tailscale serve,
# so there is no Tailscale-User-Login to check. They carry their own key
# (SDRTrunk's call uploads: server/sdrtrunk.py). Only loopback peers get this.
LOCAL_SERVICE_PATHS = frozenset({"/api/sdrtrunk/call-upload"})
# Called by Squelch nodes (server/nodes.py), which prove themselves with a
# pairing code or their node secret. The Tailscale user list and the LAN
# password don't apply to them: a node's machine may not carry a user login
# (a tagged device), and the node secret is stronger than either.
NODE_PATHS = frozenset({"/api/nodes/pair", "/api/nodes/heartbeat", "/api/nodes/calls", "/api/nodes/ws"})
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


# ── LAN mode ──────────────────────────────────────────────────────────────────

LAN_COOKIE = "squelch_lan"
LAN_SESSION_SECONDS = 30 * 24 * 3600
LAN_MIN_PASSWORD = 8
# Peers that never need the LAN password: this machine only. tailscale serve
# connects from 127.0.0.1. Tailscale's 100.64.0.0/10 is not trusted by source
# address: with tailscaled down, someone on the LAN could send from it.
# uvicorn runs with --no-proxy-headers, so the peer is the real socket peer.
TRUSTED_NETS = [ipaddress.ip_network(n) for n in ("127.0.0.0/8", "::1/128")]
# Wrong passwords (form or Bearer): per address, and across all addresses
# (IPv6 makes fresh addresses cheap).
FAIL_WINDOW = 60
FAIL_LIMIT_PER_PEER = 5
FAIL_LIMIT_GLOBAL = 30
# Paths a LAN peer may reach before signing in.
LAN_OPEN_PATHS = {"/login", "/logout", "/login/status"}
# Served to LAN peers without signing in: the home-screen icon and manifest
# (iOS fetches the icon without the page's cookies). Nothing private in them.
LAN_PUBLIC_FILES = {"/manifest.json", "/icons/icon.svg", "/icons/icon-192.png",
                    "/icons/icon-512.png", "/icons/apple-touch-icon.png"}
MAX_LOGIN_BODY = 4096


def peer_trusted(client) -> bool:
    if not client:
        return True          # unix socket: only local processes
    try:
        addr = ipaddress.ip_address(client[0])
    except ValueError:
        return False
    if getattr(addr, "ipv4_mapped", None):
        addr = addr.ipv4_mapped
    return any(addr in net for net in TRUSTED_NETS)


def lan_host_ok(host: str) -> bool:
    """Host names a phone on the go box's own network would use: an IP
    address, a single-label name, or a .local/.lan/.home.arpa name. None of
    these can be pointed at the box by someone else's DNS."""
    name = _host_only(host)
    if not name:
        return False
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    return "." not in name or name.endswith((".local", ".lan", ".home.arpa"))


class LanAuth:
    """Password sign-in for LAN peers. Disabled unless a password is set."""

    def __init__(self, password: str = "", secret_file: Optional[Path] = None,
                 clock=time.time):
        password = password or ""
        self.too_short = 0 < len(password) < LAN_MIN_PASSWORD
        self.enabled = len(password) >= LAN_MIN_PASSWORD
        self._password = password.encode()
        self._clock = clock
        self._fails: dict[str, list[float]] = {}
        self._all_fails: list[float] = []
        self._secret_file = secret_file
        secret = self._load_secret(secret_file) if self.enabled else b""
        self._set_key(secret)

    def _set_key(self, secret: bytes) -> None:
        # Keyed on the password too, so changing it signs everyone out.
        self._key = hashlib.sha256(secret + b"\0" + self._password).digest()

    def sign_out_everywhere(self) -> None:
        """New LAN secret: every session cookie stops working (a lost phone,
        a copied cookie). The password stays the same."""
        if self._secret_file is not None:
            try:
                self._secret_file.unlink()
            except OSError:
                pass
        self._set_key(self._load_secret(self._secret_file))

    @staticmethod
    def _load_secret(path: Optional[Path]) -> bytes:
        if path is None:
            return secrets.token_bytes(32)
        try:
            data = path.read_bytes()
            if len(data) >= 32:
                return data
        except OSError:
            pass
        data = secrets.token_bytes(32)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
        except OSError:
            pass          # sessions then last until the next restart
        return data

    @classmethod
    def from_env(cls) -> "LanAuth":
        from .paths import DATA_DIR
        from . import secrets_env
        auth = cls(secrets_env.get("SQUELCH_LAN_PASSWORD"), DATA_DIR / "lan_secret")
        if auth.too_short:
            print(f"security: SQUELCH_LAN_PASSWORD is shorter than {LAN_MIN_PASSWORD} "
                  "characters; LAN mode stays off", flush=True)
        return auth

    def _sign(self, expires: int) -> str:
        return hmac.new(self._key, str(expires).encode(), hashlib.sha256).hexdigest()

    def new_session(self) -> str:
        expires = int(self._clock()) + LAN_SESSION_SECONDS
        return f"{expires}.{self._sign(expires)}"

    def session_ok(self, value: str) -> bool:
        try:
            exp_s, sig = value.split(".", 1)
            expires = int(exp_s)
        except ValueError:
            return False
        return expires > self._clock() and hmac.compare_digest(sig, self._sign(expires))

    def password_ok(self, password: str) -> bool:
        return hmac.compare_digest(password.encode(), self._password)

    @staticmethod
    def bearer(headers: dict) -> Optional[str]:
        auth = headers.get("authorization", "")
        return auth[7:].strip() if auth[:7].lower() == "bearer " else None

    def session_cookie_ok(self, headers: dict) -> bool:
        for part in headers.get("cookie", "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == LAN_COOKIE and self.session_ok(value):
                return True
        return False

    def request_ok(self, headers: dict) -> bool:
        token = self.bearer(headers)
        if token is not None and self.password_ok(token):
            return True
        return self.session_cookie_ok(headers)

    @staticmethod
    def _bucket(ip: str) -> str:
        """Rate-limit key: the address, or its /64 for IPv6."""
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return ip
        if addr.version == 6:
            if addr.ipv4_mapped:
                return str(addr.ipv4_mapped)
            return str(ipaddress.ip_network(f"{addr}/64", strict=False))
        return str(addr)

    def retry_after(self, ip: str) -> int:
        """Seconds to wait before another password try (0 = go ahead)."""
        now = self._clock()
        key = self._bucket(ip)
        recent = [t for t in self._fails.get(key, []) if now - t < FAIL_WINDOW]
        if recent:
            self._fails[key] = recent
        else:
            self._fails.pop(key, None)
        self._all_fails = [t for t in self._all_fails if now - t < FAIL_WINDOW]
        waits = []
        if len(recent) >= FAIL_LIMIT_PER_PEER:
            waits.append(FAIL_WINDOW - (now - recent[-FAIL_LIMIT_PER_PEER]))
        if len(self._all_fails) >= FAIL_LIMIT_GLOBAL:
            waits.append(FAIL_WINDOW - (now - self._all_fails[-FAIL_LIMIT_GLOBAL]))
        return int(max(waits)) + 1 if waits else 0

    def record_failure(self, ip: str) -> None:
        now = self._clock()
        self._fails.setdefault(self._bucket(ip), []).append(now)
        self._all_fails.append(now)
        if len(self._fails) > 1000:           # don't grow without bound
            self._fails.pop(next(iter(self._fails)))

    def clear_failures(self, ip: str) -> None:
        self._fails.pop(self._bucket(ip), None)


def _safe_next(value: str) -> str:
    """Only same-site paths after sign-in (no //evil.com or schemes). Control
    characters are refused too: browsers drop a tab or newline, so
    "/\t/evil.example" would become "//evil.example"."""
    if (not value.startswith("/") or value.startswith("//") or "\\" in value
            or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)):
        return "/"
    return value


LOGIN_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Squelch sign in</title>
<style>
:root {{ color-scheme: dark; }}
body {{ margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
       background: #0d1117; color: #e6edf3; font: 16px -apple-system, system-ui, sans-serif; }}
form {{ width: min(340px, calc(100% - 32px)); display: flex; flex-direction: column; gap: 12px; }}
h1 {{ font-size: 22px; margin: 0 0 4px; letter-spacing: .08em; }}
p {{ margin: 0; color: #8b949e; font-size: 14px; }}
input, button {{ font: inherit; padding: 12px; border-radius: 10px; border: 1px solid #30363d; }}
input {{ background: #161b22; color: inherit; }}
button {{ background: #238636; color: #fff; border: 0; font-weight: 600; }}
.err {{ color: #f85149; }}
</style></head>
<body><form method="post" action="/login">
<h1>SQUELCH</h1>
<p>Go box LAN mode. Enter the password from squelch.env.</p>
{error}
<input type="password" name="password" autocomplete="current-password" placeholder="Password" autofocus required>
<input type="hidden" name="next" value="{next}">
<button type="submit">Sign in</button>
</form></body></html>
"""


class RequestGuard:
    """Pure ASGI middleware, so it covers WebSocket upgrades as well as HTTP."""

    def __init__(self, app, allowed_hosts: Optional[list[str]] = None,
                 allowed_origins: Optional[list[str]] = None,
                 allowed_users: Optional[list[str]] = None,
                 lan: Optional[LanAuth] = None):
        self.app = app
        self.lan = lan if lan is not None else LanAuth.from_env()
        self.hosts = allowed_hosts if allowed_hosts is not None else allowed_hosts_from_env()
        self.origins = allowed_origins if allowed_origins is not None else allowed_origins_from_env()
        self.users = allowed_users if allowed_users is not None else allowed_users_from_env()

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        host = headers.get("host", "")
        local = peer_trusted(scope.get("client"))
        lan_peer = self.lan.enabled and not local
        path = scope.get("path", "")

        if not local and not self.lan.enabled:
            # Fail closed: listening beyond localhost without LAN mode (no
            # password, or one too short) must not open the API to the LAN.
            reason = (403, "Squelch only answers this machine (tailscale serve). "
                           "Set SQUELCH_LAN_PASSWORD (8+ characters) for LAN mode.")
        else:
            reason = self._check(scope, headers, host, lan_peer)
        if reason is None and self.lan.enabled and path in LAN_OPEN_PATHS and scope["type"] == "http":
            return await self._lan_page(scope, receive, send, headers, lan_peer)
        if reason is None and lan_peer and path not in LAN_PUBLIC_FILES and path not in NODE_PATHS:
            reason = self._lan_auth(scope, headers)
        if reason is None:
            return await self.app(scope, receive, send)

        if scope["type"] == "websocket":
            # Refuse the upgrade before accepting it.
            await send({"type": "websocket.close", "code": 1008, "reason": reason[1]})
            return
        status, detail = reason[0], reason[1]
        if status == 429:
            return await _respond(send, 429, json.dumps({"detail": detail}).encode(),
                                  [(b"content-type", b"application/json"),
                                   (b"retry-after", str(reason[2]).encode())])
        if status == 401:
            if scope.get("method") == "GET" and "text/html" in headers.get("accept", ""):
                target = path + ("?" + scope["query_string"].decode("latin-1") if scope.get("query_string") else "")
                return await _respond(send, 303, b"", [(b"location", f"/login?next={quote(target)}".encode())])
            return await _respond(send, 401, json.dumps({"detail": detail}).encode(),
                                  [(b"content-type", b"application/json"), (b"x-squelch-login", b"1")])
        await _respond(send, status, json.dumps({"detail": detail}).encode(),
                       [(b"content-type", b"application/json")])

    def _lan_auth(self, scope, headers: dict) -> Optional[tuple]:
        """A LAN peer needs a session cookie or the password as a Bearer
        token. Wrong Bearer passwords count like wrong sign-ins."""
        if self.lan.session_cookie_ok(headers):
            return None
        token = self.lan.bearer(headers)
        if token is None:
            return 401, "Sign in first"
        ip = (scope.get("client") or ("?",))[0]
        wait = self.lan.retry_after(ip)
        if wait:
            return 429, f"Too many wrong passwords. Wait {wait} seconds.", wait
        if self.lan.password_ok(token):
            self.lan.clear_failures(ip)
            return None
        self.lan.record_failure(ip)
        return 401, "Sign in first"

    def _check(self, scope, headers: dict, host: str, lan_peer: bool = False) -> Optional[tuple[int, str]]:
        if not host_allowed(host, self.hosts) and not (lan_peer and lan_host_ok(host)):
            return 400, "Invalid host header"

        # The Tailscale allowlist is about tailnet users; LAN peers sign in instead.
        local_service = not lan_peer and scope.get("path", "") in LOCAL_SERVICE_PATHS
        if (self.users and not lan_peer and not local_service
                and scope.get("path", "") not in NODE_PATHS):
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

    async def _lan_page(self, scope, receive, send, headers: dict, lan_peer: bool):
        """/login, /logout and /login/status, answered here so they work before sign-in."""
        path, method = scope["path"], scope.get("method", "GET").upper()
        query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
        signed_in = not lan_peer or self.lan.request_ok(headers)

        if path == "/login/status":
            body = json.dumps({"lan_mode": True, "lan_peer": lan_peer, "signed_in": signed_in}).encode()
            extra = [] if signed_in else [(b"x-squelch-login", b"1")]
            return await _respond(send, 200 if signed_in else 401, body,
                                  [(b"content-type", b"application/json"), *extra])

        if path == "/logout":
            if method != "POST":
                return await _respond(send, 405, b"", [(b"allow", b"POST")])
            if query.get("all", [""])[0] == "1":
                if not signed_in:
                    return await _respond(send, 401, b"", [(b"x-squelch-login", b"1")])
                self.lan.sign_out_everywhere()
            return await _respond(send, 303, b"", [
                (b"location", b"/login"),
                (b"set-cookie", f"{LAN_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax".encode())])

        # /login
        nxt = _safe_next(query.get("next", ["/"])[0])
        if method == "GET":
            if signed_in:
                return await _respond(send, 303, b"", [(b"location", nxt.encode())])
            return await self._login_form(send, nxt, "")
        if method != "POST":
            return await _respond(send, 405, b"", [(b"allow", b"GET, POST")])

        ip = (scope.get("client") or ("?",))[0]
        wait = self.lan.retry_after(ip)
        if wait:
            return await self._login_form(send, nxt, f"Too many tries. Wait {wait} seconds.", 429)
        form = parse_qs((await _read_body(receive)).decode("utf-8", "replace"))
        nxt = _safe_next(form.get("next", [nxt])[0])
        if not self.lan.password_ok(form.get("password", [""])[0]):
            self.lan.record_failure(ip)
            return await self._login_form(send, nxt, "Wrong password.", 401)
        self.lan.clear_failures(ip)
        cookie = (f"{LAN_COOKIE}={self.lan.new_session()}; Path=/; Max-Age={LAN_SESSION_SECONDS}; "
                  "HttpOnly; SameSite=Lax")
        return await _respond(send, 303, b"", [(b"location", nxt.encode()), (b"set-cookie", cookie.encode())])

    @staticmethod
    async def _login_form(send, nxt: str, error: str, status: int = 200):
        err = f'<p class="err">{html.escape(error)}</p>' if error else ""
        body = LOGIN_PAGE.format(error=err, next=html.escape(nxt, quote=True)).encode()
        await _respond(send, status, body, [(b"content-type", b"text/html; charset=utf-8"),
                                            (b"cache-control", b"no-store")])


async def _read_body(receive) -> bytes:
    body = b""
    while True:
        msg = await receive()
        if msg["type"] != "http.request":
            break
        body += msg.get("body", b"")
        if len(body) > MAX_LOGIN_BODY:
            return b""
        if not msg.get("more_body"):
            break
    return body


async def _respond(send, status: int, body: bytes, headers: list) -> None:
    await send({"type": "http.response.start", "status": status,
                "headers": [*headers, (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})
