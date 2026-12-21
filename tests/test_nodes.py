"""Squelch Central and nodes, phase 1: pairing, call upload, store and forward."""
import asyncio
import json
import time

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import nodes
from server.security import RequestGuard
from server.store import Store
from server.uplink import BATCH, Identity, Uplink


class Central:
    """A Central (its own store and calls folder) behind the request guard."""

    def __init__(self, tmp_path, users=None):
        self.store = Store(tmp_path / "central.db")
        self.calls_dir = tmp_path / "central-calls"
        self.stored = []

        async def on_call(row):
            self.stored.append(row)

        app = FastAPI()
        app.include_router(nodes.make_router(self.store, self.calls_dir, on_call=on_call))
        self.app = RequestGuard(app, allowed_hosts=["central", "testserver"], allowed_origins=[],
                                allowed_users=users or [])
        self.http = TestClient(self.app)

    def code(self) -> str:
        return self.http.post("/api/nodes/pairing-code").json()["code"]

    def client(self):
        # Every node request comes through tailscale serve: a loopback peer.
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app, client=("127.0.0.1", 40000)),
                                 base_url="http://central", timeout=10)


class Node:
    def __init__(self, tmp_path, central: Central):
        self.store = Store(tmp_path / "node.db")
        self.dir = tmp_path / "node-calls"
        self.dir.mkdir()
        self.central = central
        self.uplink = Uplink(self.store, self.path_of, Identity(tmp_path / "node.json"), enabled=True,
                             node_url="https://car.example.ts.net", client_factory=central.client)

    def path_of(self, row):
        return self.dir / row["file"] if row.get("file") else None

    def call(self, tgid=100, audio=b"ID3mp3data", started=None):
        name = None
        if audio:
            name = f"c{time.monotonic_ns()}.mp3"
            (self.dir / name).write_bytes(audio)
        return self.store.add_call(started=started or time.time(), duration=4.0, tgid=tgid, tag=f"TG {tgid}",
                                   system="County", src=1234, freq=851.0125e6, file=name,
                                   size=len(audio or b""))

    def pair(self, code=None, name="Car"):
        return asyncio.run(self.uplink.pair("http://central", code or self.central.code(), name))

    def push(self):
        async def go():
            async with self.central.client() as c:
                return await self.uplink.push_once(c)
        return asyncio.run(go())


@pytest.fixture
def central(tmp_path):
    return Central(tmp_path)


@pytest.fixture
def node(tmp_path, central):
    return Node(tmp_path, central)


# ── schema ──
def test_calls_default_to_this_box(tmp_path):
    s = Store(tmp_path / "s.db")
    cid = s.add_call(started=time.time(), duration=1.0, tgid=5)
    row = s.get_call(cid)
    assert row["node_id"] == "local" and row["node_call_id"] is None


# ── pairing ──
def test_pair_saves_identity_privately(node, central, tmp_path):
    d = node.pair()
    assert d["central_url"] == "http://central" and d["node_id"] and d["secret"]
    assert (tmp_path / "node.json").stat().st_mode & 0o777 == 0o600
    listed = central.http.get("/api/nodes").json()["nodes"]
    assert [(n["name"], n["online"], n["url"]) for n in listed] == [("Car", True, "https://car.example.ts.net")]
    assert "secret_hash" not in listed[0]
    # Only a hash of the secret is kept on Central.
    assert central.store.get_node(d["node_id"])["secret_hash"] == nodes.hash_secret(d["secret"])


def test_pairing_code_works_once(node, central):
    code = central.code()
    node.pair(code)
    with pytest.raises(RuntimeError, match="wrong, used or expired"):
        node.pair(code)


def test_pairing_code_ignores_case_and_dash(node, central):
    code = central.code()
    node.pair(code.lower().replace("-", ""))
    assert node.uplink.identity.paired


def test_pairing_code_expires(node, central, monkeypatch):
    code = central.code()
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + nodes.CODE_TTL + 5)
    with pytest.raises(RuntimeError, match="expired"):
        node.pair(code)


def test_wrong_codes_are_rate_limited(central):
    for _ in range(nodes.PAIR_FAILS):
        r = central.http.post("/api/nodes/pair", json={"code": "ZZZZ-ZZZZ", "name": "x"})
        assert r.status_code == 403
    r = central.http.post("/api/nodes/pair", json={"code": central.code(), "name": "x"})
    assert r.status_code == 429


def test_node_paths_skip_tailscale_user_list(tmp_path):
    """A node's machine may carry no Tailscale user login; its secret is the check."""
    central = Central(tmp_path, users=["tyler@github"])
    assert central.http.get("/api/nodes").status_code == 403          # the UI still needs the user
    n = Node(tmp_path, central)
    n.pair(code=_code_as_user(central))
    n.call()
    assert n.push() == 1


def _code_as_user(central):
    return central.http.post("/api/nodes/pairing-code",
                             headers={"Tailscale-User-Login": "tyler@github"}).json()["code"]


# ── uploads ──
def test_calls_reach_central_with_audio(node, central):
    node.pair()
    a = node.call(tgid=100, audio=b"first")
    b = node.call(tgid=200, audio=None)
    assert node.push() == 2
    assert node.uplink.backlog() == 0
    rows = sorted(central.stored, key=lambda r: r["node_call_id"])
    assert [(r["node_call_id"], r["tgid"], r["system"]) for r in rows] == [(a, 100, "County"), (b, 200, "County")]
    nid = node.uplink.identity.data["node_id"]
    first = central.store.get_call(rows[0]["id"])
    assert first["node_id"] == nid and first["size"] == 5
    assert (central.calls_dir / first["file"]).read_bytes() == b"first"
    assert first["file"].startswith(f"nodes/{nid}/")
    assert central.store.get_call(rows[1]["id"])["file"] is None
    assert node.push() == 0                      # nothing left


def test_resent_calls_are_not_stored_twice(node, central):
    node.pair()
    node.call()
    node.call()
    node.push()
    node.store.mark_all_unsent()                 # as if the reply was lost
    assert node.push() == 2
    assert central.http.get("/api/nodes").json()["nodes"][0]["calls"] == 2
    assert len(central.stored) == 2


def test_big_backlog_goes_in_batches(node, central):
    node.pair()
    for _ in range(BATCH + 5):
        node.call(audio=None)
    assert node.push() == BATCH
    assert node.uplink.backlog() == 5
    assert node.push() == 5
    assert node.uplink.backlog() == 0


def test_bad_call_is_skipped_not_retried_forever(node, central):
    node.pair()
    bad = node.store.add_call(started=5.0, duration=1.0, tgid=1)       # 1970: refused
    good = node.call()
    assert node.push() == 2
    assert node.uplink.backlog() == 0
    assert [r["node_call_id"] for r in central.stored] == [good]
    assert bad < good


def test_store_and_forward_when_central_is_down(node, central):
    node.pair()
    node.call()

    def down():
        return httpx.AsyncClient(transport=httpx.MockTransport(
            lambda req: (_ for _ in ()).throw(httpx.ConnectError("no route"))))

    async def go():
        async with down() as c:
            await node.uplink.push_once(c)
    with pytest.raises(httpx.ConnectError):
        asyncio.run(go())
    assert node.uplink.backlog() == 1
    assert node.push() == 1                      # link is back


def test_removed_node_is_refused(node, central):
    nid = node.pair()["node_id"]
    central.http.put(f"/api/nodes/{nid}", json={"revoked": True})
    node.call()
    with pytest.raises(Exception, match="removed on Central"):
        node.push()
    assert node.uplink.refused and node.uplink.backlog() == 1
    # Pairing again (new node ID) starts over and sends everything.
    node.pair(name="Car 2")
    assert not node.uplink.refused
    assert node.push() == 1


def test_wrong_secret_is_refused(central):
    r = central.http.post("/api/nodes/calls", headers={"X-Squelch-Node": "nope", "Authorization": "Bearer x"},
                          data={"meta": "{}"})
    assert r.status_code == 401


def test_heartbeat_reports_backlog_and_clock(node, central, monkeypatch):
    nid = node.pair()["node_id"]
    node.call()
    node.uplink.clock = lambda: time.time() - 30                 # node clock 30 s slow

    async def go():
        async with central.client() as c:
            return await node.uplink.heartbeat(c)
    asyncio.run(go())
    n = central.store.get_node(nid)
    assert n["backlog"] == 1
    assert 29 <= n["clock_offset"] <= 31


def test_node_role_cannot_hand_out_codes(central, monkeypatch):
    monkeypatch.setattr(nodes, "ROLE", "node")
    assert central.http.post("/api/nodes/pairing-code").status_code == 409


# ── retention on the node ──
def test_prune_keeps_calls_central_does_not_have(tmp_path):
    s = Store(tmp_path / "s.db")
    old = time.time() - 40 * 86400
    sent = s.add_call(started=old, duration=1, tgid=1, file="a.mp3", size=100)
    unsent = s.add_call(started=old, duration=1, tgid=1, file="b.mp3", size=100)
    s.mark_sent(sent, s.get_call(sent)["uid"], True)
    files = s.prune_calls(time.time() - 30 * 86400, 10**9, protect_unsent=True)
    assert files == ["a.mp3"]
    assert s.get_call(sent) is None and s.get_call(unsent) is not None


def test_prune_drops_uploaded_audio_first(tmp_path):
    s = Store(tmp_path / "s.db")
    now = time.time()
    unsent_old = s.add_call(started=now - 100, duration=1, tgid=1, file="u.mp3", size=100)
    sent_new = s.add_call(started=now - 50, duration=1, tgid=1, file="s.mp3", size=100)
    s.mark_sent(sent_new, s.get_call(sent_new)["uid"], True)
    files = s.prune_calls(0, 150, protect_unsent=True)
    assert files == ["s.mp3"]
    assert s.get_call(unsent_old)["file"] == "u.mp3"


def test_uplink_off_outside_node_role(tmp_path):
    s = Store(tmp_path / "s.db")
    u = Uplink(s, lambda r: None, Identity(tmp_path / "node.json"), enabled=False)
    assert u.protect_unsent() is False
    asyncio.run(u.run())                          # returns at once


def test_identity_file_picked_up_while_running(node, central, tmp_path):
    """Pairing from the command line writes node.json; the loop notices."""
    other = Identity(tmp_path / "node.json")
    from server.uplink import pair
    node.pair()                                   # an earlier pairing, with a sent call
    node.call()
    node.push()
    assert node.uplink.backlog() == 0
    asyncio.run(pair(other, "http://central", central.code(), "CLI", client=central.client()))
    node.uplink.refresh_identity()
    assert node.uplink.identity.data["name"] == "CLI"
    assert node.uplink.backlog() == 1             # new node ID: send everything again


def test_run_loop_sends_new_calls(node, central):
    node.pair()

    async def go():
        task = asyncio.create_task(node.uplink.run())
        try:
            node.call()
            node.uplink.wake()
            for _ in range(100):
                await asyncio.sleep(0.02)
                if node.uplink.backlog() == 0:
                    break
        finally:
            task.cancel()
    asyncio.run(go())
    assert node.uplink.backlog() == 0 and len(central.stored) == 1
    assert node.uplink.status()["online"]
