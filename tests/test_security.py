"""Host / Origin guard (DNS rebinding and cross-site requests)."""
import pytest
from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from server.security import RequestGuard, host_allowed, origin_allowed

HOSTS = ["localhost", "127.0.0.1", "*.ts.net", "testserver"]


def make_client(users=None):
    app = FastAPI()

    @app.get("/api/thing")
    async def get_thing():
        return {"ok": True}

    @app.post("/api/record/start")
    async def post_thing():
        return {"ok": True}

    @app.websocket("/ws")
    async def ws(websocket: WebSocket):
        await websocket.accept()
        await websocket.send_text("hi")
        await websocket.close()

    app.add_middleware(RequestGuard, allowed_hosts=HOSTS, allowed_origins=[], allowed_users=users or [])
    return TestClient(app)


def test_host_patterns():
    assert host_allowed("gobox.tail1234.ts.net", HOSTS)
    assert host_allowed("localhost:8888", HOSTS)
    assert host_allowed("[::1]:8888", ["::1"])
    assert not host_allowed("evil.example.com", HOSTS)
    assert not host_allowed("ts.net.evil.com", HOSTS)
    assert not host_allowed("", HOSTS)


def test_origin_must_match_host():
    assert origin_allowed("https://gobox.tail1234.ts.net", ["gobox.tail1234.ts.net"], [])
    assert not origin_allowed("https://evil.tail9999.ts.net", ["gobox.tail1234.ts.net"], [])
    assert not origin_allowed("null", ["gobox.tail1234.ts.net"], [])
    assert origin_allowed("https://other.example", ["x"], ["https://other.example"])


def test_rebound_host_is_rejected():
    c = make_client()
    assert c.get("/api/thing", headers={"Host": "attacker.example.com"}).status_code == 400
    assert c.get("/api/thing", headers={"Host": "gobox.tail1234.ts.net"}).status_code == 200


def test_cross_site_post_is_rejected():
    c = make_client()
    h = {"Host": "gobox.tail1234.ts.net"}
    assert c.post("/api/record/start", headers={**h, "Origin": "https://evil.example"}).status_code == 403
    assert c.post("/api/record/start", headers={**h, "Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert c.post("/api/record/start",
                  headers={**h, "Origin": "https://gobox.tail1234.ts.net"}).status_code == 200
    # curl / scripts on the box send neither header
    assert c.post("/api/record/start", headers=h).status_code == 200


def test_cross_site_get_is_allowed():
    c = make_client()
    r = c.get("/api/thing", headers={"Host": "localhost", "Origin": "https://evil.example"})
    assert r.status_code == 200


def test_cross_site_websocket_is_refused():
    c = make_client()
    with pytest.raises(WebSocketDisconnect):
        with c.websocket_connect("/ws", headers={"Origin": "https://evil.example"}) as ws:
            ws.receive_text()
    with c.websocket_connect("/ws", headers={"Origin": "http://testserver"}) as ws:
        assert ws.receive_text() == "hi"


def test_tailscale_user_allowlist():
    c = make_client(users=["tyler@github"])
    assert c.get("/api/thing").status_code == 403
    assert c.get("/api/thing", headers={"Tailscale-User-Login": "someone@else"}).status_code == 403
    assert c.get("/api/thing", headers={"Tailscale-User-Login": "Tyler@GitHub"}).status_code == 200
