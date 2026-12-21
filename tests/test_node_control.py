"""Multi-node phase 3: the control channel between a node and Central.

Central runs for real (uvicorn on a loopback port) so the node's
websockets client talks to it over a socket, as it does over Tailscale."""
import asyncio
import json
import socket
import threading
import time

import httpx
import pytest
import uvicorn
from fastapi import FastAPI

from server import nodes, uplink as uplink_mod
from server.security import RequestGuard
from server.store import Store
from server.uplink import Identity, Uplink, pair


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(cond, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


class LiveCentral:
    def __init__(self, tmp_path):
        self.store = Store(tmp_path / "central.db")
        self.live = []

        async def on_live(msg):
            self.live.append(msg)

        app = FastAPI()
        self.router = nodes.make_router(self.store, tmp_path / "calls", on_live=on_live)
        app.include_router(self.router)
        guarded = RequestGuard(app, allowed_hosts=["127.0.0.1", "localhost"], allowed_origins=[],
                               allowed_users=["someone@github"])      # node paths skip the user list
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.server = uvicorn.Server(uvicorn.Config(guarded, host="127.0.0.1", port=self.port,
                                                    log_level="warning", ws="websockets"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        assert wait_for(lambda: self.server.started)
        # Browser-side calls: a signed-in Tailscale user, same origin.
        self.http = httpx.Client(base_url=self.url, trust_env=False, timeout=15,
                                 headers={"Tailscale-User-Login": "someone@github"})

    def code(self):
        return self.http.post("/api/nodes/pairing-code").json()["code"]

    def stop(self):
        self.server.should_exit = True
        self.thread.join(5)


class LiveNode:
    """A node's uplink running its control channel in its own thread."""

    def __init__(self, tmp_path, central: LiveCentral):
        self.store = Store(tmp_path / "node.db")
        self.identity = Identity(tmp_path / "node.json")
        self.uplink = Uplink(self.store, lambda r: None, self.identity, enabled=True,
                             node_url="https://car.example.ts.net")
        self.commands = []
        self.status = {"tgid": 100, "tgid_tag": "Fire Dispatch", "rx_sys": "County"}
        self.fail = None

        async def command(cmd, tgid):
            if self.fail:
                raise RuntimeError(self.fail)
            self.commands.append((cmd, tgid))
        self.uplink.command_fn = command
        self.uplink.state_fn = lambda: {"status": dict(self.status), "watchdog": {"state": "ok"}}

        async def go():
            async with httpx.AsyncClient(trust_env=False) as c:
                await pair(self.identity, central.url, central.code(), "Car", client=c)
        asyncio.run(go())
        self.node_id = self.identity.data["node_id"]
        self.loop = asyncio.new_event_loop()
        self.task = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.task = self.loop.create_task(self.uplink.control())
        try:
            self.loop.run_until_complete(self.task)
        except BaseException:
            pass

    def changed(self, **status):
        self.status.update(status)
        self.loop.call_soon_threadsafe(self.uplink.status_changed, dict(self.status))

    def stop(self):
        if self.task:
            self.loop.call_soon_threadsafe(self.task.cancel)
        self.thread.join(5)


@pytest.fixture
def pair_up(tmp_path, monkeypatch):
    monkeypatch.setattr(uplink_mod, "IDLE_WAIT", 0.2)
    central = LiveCentral(tmp_path)
    node = LiveNode(tmp_path, central)
    yield central, node
    node.stop()
    central.stop()


def node_row(central, nid):
    return next(n for n in central.http.get("/api/nodes").json()["nodes"] if n["id"] == nid)


def test_node_connects_and_reports_whats_playing(pair_up):
    central, node = pair_up
    assert wait_for(lambda: central.router.hub.connected(node.node_id))
    assert wait_for(lambda: (node_row(central, node.node_id)["live"] or {}).get("status"))
    row = node_row(central, node.node_id)
    assert row["online"] and row["live"]["status"]["tgid"] == 100
    assert node.uplink.status()["control"] is True
    node.changed(tgid=200, tgid_tag="Police")
    assert wait_for(lambda: any((m.get("live") or {}).get("status", {}) and
                                m["live"]["status"]["tgid"] == 200 for m in central.live))
    first = central.live[0]
    assert first["type"] == "node_status" and first["node"] == node.node_id and first["name"] == "Car"


def test_monitor_controls_reach_the_node(pair_up):
    central, node = pair_up
    assert wait_for(lambda: central.router.hub.connected(node.node_id))
    r = central.http.post(f"/api/nodes/{node.node_id}/command", json={"cmd": "hold", "tgid": 100})
    assert r.status_code == 200, r.text
    assert central.http.post(f"/api/nodes/{node.node_id}/command", json={"cmd": "skip"}).status_code == 200
    assert node.commands == [("hold", 100), ("skip", 0)]
    assert central.http.post(f"/api/nodes/{node.node_id}/command", json={"cmd": "reboot"}).status_code == 400
    node.fail = "OP25 not available"
    r = central.http.post(f"/api/nodes/{node.node_id}/command", json={"cmd": "skip"})
    assert r.status_code == 502 and r.json()["detail"] == "OP25 not available"
    assert central.http.post("/api/nodes/nope/command", json={"cmd": "skip"}).status_code == 409


def test_node_going_away_is_shown_at_once(pair_up):
    central, node = pair_up
    assert wait_for(lambda: central.router.hub.connected(node.node_id))
    node.stop()
    assert wait_for(lambda: not central.router.hub.connected(node.node_id))
    assert wait_for(lambda: central.live and central.live[-1]["online"] is False)
    assert node_row(central, node.node_id)["live"] is None


def test_removed_node_is_cut_off_and_stops_trying(pair_up):
    central, node = pair_up
    assert wait_for(lambda: central.router.hub.connected(node.node_id))
    central.http.put(f"/api/nodes/{node.node_id}", json={"revoked": True})
    assert wait_for(lambda: not central.router.hub.connected(node.node_id))
    assert wait_for(lambda: node.uplink.refused)
    time.sleep(0.5)
    assert not central.router.hub.connected(node.node_id)


def test_rekey_gives_the_node_a_new_secret(pair_up):
    central, node = pair_up
    assert wait_for(lambda: central.router.hub.connected(node.node_id))
    old = node.identity.data["secret"]
    r = central.http.post(f"/api/nodes/{node.node_id}/rekey")
    assert r.status_code == 200, r.text
    new = json.loads(node.identity.path.read_text())["secret"]
    assert new != old

    def beat(secret):
        return central.http.post("/api/nodes/heartbeat", json={"now": time.time()},
                                 headers={"Authorization": f"Bearer {secret}", "X-Squelch-Node": node.node_id})
    assert beat(old).status_code == 401
    assert beat(new).status_code == 200


def test_rekey_needs_the_node_online(tmp_path):
    central = LiveCentral(tmp_path)
    try:
        nid = "n" * 32
        central.store.add_node(nid, "Car", "", nodes.hash_secret("s" * 40), "", "{}", time.time())
        assert central.http.post(f"/api/nodes/{nid}/rekey").status_code == 409
        assert central.http.post("/api/nodes/missing/rekey").status_code == 404
    finally:
        central.stop()


def test_lost_rekey_confirmation_still_lets_the_node_in(tmp_path):
    """Central set the new secret as pending, the node saved it, the reply
    was lost: the node's next request with the new secret makes it the one."""
    store = Store(tmp_path / "c.db")
    old, new = "o" * 40, "n" * 40
    store.add_node("x" * 32, "Car", "", nodes.hash_secret(old), "", "{}", time.time())
    store.set_node_pending_secret("x" * 32, nodes.hash_secret(new))
    app = FastAPI()
    app.include_router(nodes.make_router(store, tmp_path / "calls"))
    from fastapi.testclient import TestClient
    c = TestClient(app)

    def beat(secret):
        return c.post("/api/nodes/heartbeat", json={},
                      headers={"Authorization": f"Bearer {secret}", "X-Squelch-Node": "x" * 32})
    assert beat(old).status_code == 200          # still fine until the new one is used
    assert beat(new).status_code == 200
    assert beat(old).status_code == 401          # promoted: the old one is gone
    assert store.get_node("x" * 32)["pending_hash"] is None


def test_node_role_refuses_control_channels(tmp_path, monkeypatch):
    monkeypatch.setattr(nodes, "ROLE", "node")
    store = Store(tmp_path / "c.db")
    app = FastAPI()
    app.include_router(nodes.make_router(store, tmp_path / "calls"))
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises(WebSocketDisconnect):
        with TestClient(app).websocket_connect("/api/nodes/ws") as ws:
            ws.receive_text()


def test_status_changes_only_poke_when_something_moved(tmp_path):
    u = Uplink(Store(tmp_path / "s.db"), lambda r: None, Identity(tmp_path / "n.json"), enabled=True)
    u.status_changed({"tgid": 1, "signal": 50})
    assert u._poke.is_set()
    u._poke.clear()
    u.status_changed({"tgid": 1, "signal": 52})       # only the meter moved
    assert not u._poke.is_set()
    u.status_changed(None)                            # OP25 went away
    assert u._poke.is_set()
