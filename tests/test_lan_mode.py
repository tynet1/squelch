"""LAN mode: password sign-in for peers that aren't this machine or Tailscale."""
from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
import pytest
from starlette.websockets import WebSocketDisconnect

from server.security import (LAN_COOKIE, LanAuth, RequestGuard, lan_host_ok, peer_trusted)

PASSWORD = "correct horse"


def make_app(lan: LanAuth, peer: str, users=None):
    app = FastAPI()

    @app.get("/api/thing")
    async def get_thing():
        return {"ok": True}

    @app.post("/api/thing")
    async def post_thing():
        return {"ok": True}

    @app.get("/")
    async def index():
        return {"page": "index"}

    @app.websocket("/ws")
    async def ws(websocket: WebSocket):
        await websocket.accept()
        await websocket.send_text("hi")
        await websocket.close()

    app.add_middleware(RequestGuard, allowed_hosts=["localhost", "127.0.0.1", "*.ts.net"],
                       allowed_origins=[], allowed_users=users or [], lan=lan)

    async def with_peer(scope, receive, send):
        # Stand in for the network: TestClient has no way to set the peer address.
        if scope["type"] in ("http", "websocket"):
            scope = {**scope, "client": (peer, 50000)}
        return await app(scope, receive, send)
    return with_peer


def client(lan, peer="192.168.8.20", host="192.168.8.1:8888", users=None):
    return TestClient(make_app(lan, peer, users), base_url=f"http://{host}")


@pytest.fixture
def lan(tmp_path):
    return LanAuth(PASSWORD, tmp_path / "lan_secret")


def test_peer_trust():
    assert peer_trusted(("127.0.0.1", 1))
    assert peer_trusted(("::1", 1))
    # Tailscale addresses aren't trusted by source address any more: the
    # tailnet comes in through tailscale serve, from 127.0.0.1.
    assert not peer_trusted(("100.101.102.103", 1))
    assert not peer_trusted(("fd7a:115c:a1e0::1", 1))
    assert peer_trusted(None)                            # unix socket
    assert not peer_trusted(("192.168.8.20", 1))
    assert not peer_trusted(("10.0.0.5", 1))
    assert not peer_trusted(("testclient", 1))


def test_lan_hosts():
    assert lan_host_ok("192.168.8.1:8888")
    assert lan_host_ok("gobox")
    assert lan_host_ok("gobox.local:8888")
    assert lan_host_ok("[fe80::1]:8888")
    assert not lan_host_ok("evil.example.com")


def test_off_without_password(tmp_path):
    assert not LanAuth("", tmp_path / "s").enabled
    short = LanAuth("short", tmp_path / "s")
    assert not short.enabled and short.too_short
    # LAN mode off: a LAN peer is refused whatever Host it sends.
    c = client(LanAuth(""))
    assert c.get("/api/thing").status_code == 403


@pytest.mark.parametrize("password", ["", "short"])
def test_lan_mode_off_fails_closed(tmp_path, password):
    """Review round 3: SQUELCH_BIND=0.0.0.0 with no (or a too short) password
    must not hand the API to anyone who sends Host: localhost."""
    off = LanAuth(password, tmp_path / "s")
    for peer in ("192.168.8.20", "100.90.1.2"):
        c = client(off, peer=peer, host="localhost")
        assert c.get("/api/thing").status_code == 403
        assert c.post("/api/thing").status_code == 403
        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect("/ws") as ws:
                ws.receive_text()
    # this machine (tailscale serve) is unaffected
    assert client(off, peer="127.0.0.1", host="gobox.tail1234.ts.net").get("/api/thing").status_code == 200


def test_lan_peer_must_sign_in(lan):
    c = client(lan)
    r = c.get("/api/thing")
    assert r.status_code == 401 and r.headers["x-squelch-login"] == "1"
    r = c.get("/", headers={"Accept": "text/html"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/"
    r = c.get("/login")
    assert r.status_code == 200 and "password" in r.text
    with pytest.raises(WebSocketDisconnect):
        with c.websocket_connect("/ws") as ws:
            ws.receive_text()


def test_sign_in_flow(lan):
    c = client(lan)
    r = c.post("/login", data={"password": "nope", "next": "/"}, follow_redirects=False)
    assert r.status_code == 401 and "Wrong password" in r.text
    r = c.post("/login", data={"password": PASSWORD, "next": "/api/thing"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/api/thing"
    assert LAN_COOKIE in r.headers["set-cookie"] and "HttpOnly" in r.headers["set-cookie"]
    assert c.get("/api/thing").json() == {"ok": True}
    assert c.get("/login/status").json()["signed_in"] is True
    # Browsers send the cookie with the upgrade; TestClient needs it spelled out.
    cookie = f"{LAN_COOKIE}={c.cookies[LAN_COOKIE]}"
    with c.websocket_connect("/ws", headers={"Cookie": cookie}) as ws:
        assert ws.receive_text() == "hi"
    # Same-origin POSTs still pass the Origin check.
    assert c.post("/api/thing", headers={"Origin": "http://192.168.8.1:8888"}).status_code == 200
    assert c.post("/api/thing", headers={"Origin": "http://evil.example"}).status_code == 403
    c.post("/logout")
    c.cookies.clear()
    assert c.get("/api/thing").status_code == 401


def test_next_cannot_leave_the_site(lan):
    c = client(lan)
    for bad in ("/\t/evil.example", "/\n/evil.example", "/\x7f"):
        r = c.post("/login", data={"password": PASSWORD, "next": bad}, follow_redirects=False)
        assert r.headers["location"] == "/"
    r = c.get(f"/login?next=/%09/evil.example", follow_redirects=False)
    assert r.headers["location"] == "/"
    r = c.post("/login", data={"password": PASSWORD, "next": "//evil.example/x"}, follow_redirects=False)
    assert r.headers["location"] == "/"
    r = c.post("/login", data={"password": PASSWORD, "next": "https://evil.example"}, follow_redirects=False)
    assert r.headers["location"] == "/"


def test_bearer_token(lan):
    c = client(lan)
    assert c.get("/api/thing", headers={"Authorization": f"Bearer {PASSWORD}"}).status_code == 200
    assert c.get("/api/thing", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_bearer_failures_are_rate_limited(lan):
    """Review round 3: Bearer guesses count like /login guesses."""
    c = client(lan)
    for _ in range(5):
        assert c.get("/api/thing", headers={"Authorization": "Bearer wrong"}).status_code == 401
    r = c.get("/api/thing", headers={"Authorization": f"Bearer {PASSWORD}"})
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
    # and the sign-in form shares the same limit
    assert c.post("/login", data={"password": PASSWORD}, follow_redirects=False).status_code == 429
    # a signed-in cookie still works meanwhile
    cookie = f"{LAN_COOKIE}={lan.new_session()}"
    assert c.get("/api/thing", headers={"Cookie": cookie}).status_code == 200


def test_rate_limit_global_cap_and_ipv6(tmp_path):
    now = [1000.0]
    lan = LanAuth(PASSWORD, tmp_path / "s", clock=lambda: now[0])
    # One IPv6 /64 is one bucket.
    for i in range(5):
        lan.record_failure(f"2001:db8::{i + 1}")
    assert lan.retry_after("2001:db8::99") > 0
    assert lan.retry_after("2001:db8:0:1::1") == 0
    # Many addresses: the global cap kicks in.
    for i in range(30):
        lan.record_failure(f"10.0.{i}.1")
    assert lan.retry_after("10.9.9.9") > 0
    now[0] += 61
    assert lan.retry_after("10.9.9.9") == 0


def test_password_change_signs_everyone_out(tmp_path):
    a = LanAuth(PASSWORD, tmp_path / "s")
    session = a.new_session()
    assert a.session_ok(session)
    assert LanAuth(PASSWORD, tmp_path / "s").session_ok(session)      # survives a restart
    assert not LanAuth("another password", tmp_path / "s").session_ok(session)
    assert not a.session_ok(session + "0")
    assert not a.session_ok("garbage")


def test_session_expires(tmp_path):
    now = [1_000_000.0]
    a = LanAuth(PASSWORD, tmp_path / "s", clock=lambda: now[0])
    session = a.new_session()
    now[0] += 31 * 24 * 3600
    assert not a.session_ok(session)


def test_rate_limit(lan):
    c = client(lan)
    for _ in range(5):
        c.post("/login", data={"password": "wrong"})
    r = c.post("/login", data={"password": PASSWORD}, follow_redirects=False)
    assert r.status_code == 429


def test_local_peer_skips_password(lan):
    c = client(lan, peer="127.0.0.1", host="gobox.tail1234.ts.net")
    assert c.get("/api/thing").status_code == 200
    # and still gets the normal Host check
    c = client(lan, peer="127.0.0.1", host="evil.example.com")
    assert c.get("/api/thing").status_code == 400


def test_direct_tailnet_peer_needs_password(lan):
    """A tailnet device hitting port 8888 directly (not via tailscale serve)
    is a LAN peer; its own Tailscale-User-Login header counts for nothing."""
    c = client(lan, peer="100.90.1.2", host="100.64.0.1:8888", users=["tyler@github"])
    assert c.get("/api/thing", headers={"Tailscale-User-Login": "tyler@github"}).status_code == 401
    assert c.get("/api/thing", headers={"Authorization": f"Bearer {PASSWORD}"}).status_code == 200


def test_user_allowlist_still_applies_to_tailnet(lan):
    c = client(lan, peer="127.0.0.1", host="gobox.tail1234.ts.net", users=["tyler@github"])
    assert c.get("/api/thing").status_code == 403
    # A signed-in LAN peer has no Tailscale login; the password stands in for it.
    c = client(lan, users=["tyler@github"])
    assert c.get("/api/thing", headers={"Authorization": f"Bearer {PASSWORD}"}).status_code == 200


def test_lan_peer_with_hostile_host_is_refused(lan):
    c = client(lan, host="evil.example.com")
    assert c.get("/api/thing", headers={"Authorization": f"Bearer {PASSWORD}"}).status_code == 400


def test_icons_are_public(lan):
    c = client(lan)
    # The guard lets them through; the bare test app has no such route (404, not 401).
    assert c.get("/icons/apple-touch-icon.png").status_code == 404
    assert c.get("/manifest.json").status_code == 404
    assert c.get("/icons/../api/thing").status_code in (401, 404)


def test_sign_out_everywhere(lan, tmp_path):
    phone, laptop = client(lan), client(lan)
    for c in (phone, laptop):
        c.post("/login", data={"password": PASSWORD, "next": "/"}, follow_redirects=False)
        assert c.get("/api/thing").status_code == 200
    stolen = laptop.cookies[LAN_COOKIE]
    # Not signed in: refused.
    assert client(lan).post("/logout?all=1", follow_redirects=False).status_code == 401
    assert phone.post("/logout?all=1", follow_redirects=False).status_code == 303
    assert laptop.get("/api/thing").status_code == 401
    assert not lan.session_ok(stolen)
    # The new secret survives a restart; the password still works.
    assert not LanAuth(PASSWORD, tmp_path / "lan_secret").session_ok(stolen)
    phone.cookies.clear()
    phone.post("/login", data={"password": PASSWORD, "next": "/"}, follow_redirects=False)
    assert phone.get("/api/thing").status_code == 200
