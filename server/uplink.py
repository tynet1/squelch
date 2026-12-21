"""
Node side of Squelch Central (SQUELCH_ROLE=node): send this box's calls to
Central, and keep them until Central has them.

The node keeps recording whether or not Central can be reached. The calls
table is the outbox: each call has a permanent uid and two flags, synced
(Central has its details) and audio_synced (and its audio). A call whose
audio couldn't be read is sent without it and its audio is sent again once
it can be read; Central attaches it to the call it already has. Uploads go in
batches, oldest first, and are safe to resend (Central keys them by node and
call id). While a node is in node role, the call log never forgets a call
Central doesn't have yet, or its audio (store.prune_calls protect_unsent).

Pairing (once):
    python -m server.uplink pair https://<central>.ts.net ABCD-1234 [--name Car]
or the node's Settings page. The node ID and secret go in
config/node.json (mode 0600), kept out of squelch.db so a database backup or
restore never copies a node's identity to another box.

Control channel: while Central can be reached, the node also keeps a
WebSocket open to it (Uplink.control). It reports what's playing (so you
can follow the node from Central's Monitor while your phone plays the
node's own /stream) and runs Monitor's controls (hold, skip, lockout,
scan, restart) that Central passes on. Calls never depend on it.

Settings (squelch.env):
  SQUELCH_ROLE=node       turn this on
  SQUELCH_NODE_URL        this node's own address, e.g. https://car.tail1234.ts.net
                          (Central's Monitor plays this node's /stream from it)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import socket
import sys
import time
from pathlib import Path
from typing import Awaitable, Callable, Optional
from urllib.parse import urlsplit

import httpx

from .nodes import PROTO, ROLE

log = logging.getLogger("squelch.uplink")

BATCH = 20                  # calls per upload
HEARTBEAT_EVERY = 30.0      # seconds, when there's nothing to send
IDLE_WAIT = 5.0             # seconds between checks for new calls
BACKOFF_MAX = 300.0         # seconds, longest wait after failures
TIMEOUT = 60.0
NODE_KEY = "uplink_node_id"     # node ID the sync flags belong to
VERSION = os.getenv("SQUELCH_VERSION", "")
CONTROL_HEARTBEAT = 15.0    # seconds between state reports on the control channel
CONTROL_MIN_GAP = 0.5       # seconds between reports when what's playing keeps changing
CONTROL_BACKOFF_MAX = 60.0
# Status fields whose change is worth telling Central about at once.
LIVE_KEYS = ("tgid", "tgid_tag", "src_addr", "src_tag", "hold_tgid", "rx_sys", "freq", "emergency", "error")


def node_url_from_env() -> str:
    return os.getenv("SQUELCH_NODE_URL", "").strip()


def check_central_url(url: str) -> str:
    url = url.strip().rstrip("/")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("Central's address must start with https:// (for example https://gobox.tail1234.ts.net)")
    if parts.path or parts.query:
        raise ValueError("Give only Central's address, without a path")
    return url


class Identity:
    """config/node.json: which Central this node belongs to and its secret."""

    def __init__(self, path: Path):
        self.path = path
        self.data: dict = {}
        self.load()

    def load(self) -> None:
        try:
            d = json.loads(self.path.read_text())
            self.data = d if isinstance(d, dict) and d.get("node_id") and d.get("secret") else {}
        except (OSError, ValueError):
            self.data = {}

    @property
    def paired(self) -> bool:
        return bool(self.data)

    def save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
        tmp.replace(self.path)
        self.data = data

    def forget(self) -> None:
        self.path.unlink(missing_ok=True)
        self.data = {}

    def headers(self) -> dict:
        return {"Authorization": f"Bearer {self.data['secret']}", "X-Squelch-Node": self.data["node_id"]}


def capabilities() -> dict:
    return {"p25": True, "analog": True, "dmr": False, "gps": False}


async def pair(identity: Identity, central: str, code: str, name: str, url: str = "",
               client: Optional[httpx.AsyncClient] = None) -> dict:
    """Trade a pairing code for a node ID and secret, and save them."""
    central = check_central_url(central)
    own = client is None
    client = client or httpx.AsyncClient(timeout=30)
    try:
        r = await client.post(f"{central}/api/nodes/pair", json={
            "code": code, "name": name, "url": url, "version": VERSION,
            "caps": capabilities(), "proto": PROTO})
    except httpx.HTTPError as e:
        raise RuntimeError(f"Couldn't reach Central at {central}: {e}") from e
    finally:
        if own:
            await client.aclose()
    if r.status_code != 200:
        try:
            detail = r.json().get("detail")
        except ValueError:
            detail = None
        raise RuntimeError(detail or f"Central said {r.status_code}")
    d = r.json()
    identity.save({"central_url": central, "node_id": d["node_id"], "secret": d["secret"],
                   "name": name, "paired_at": time.time()})
    return identity.data


class Uplink:
    def __init__(self, store, path_of: Callable[[dict], Optional[Path]], identity: Identity, *,
                 enabled: bool = ROLE == "node", node_url: str = "",
                 client_factory: Callable[[], httpx.AsyncClient] = lambda: httpx.AsyncClient(timeout=TIMEOUT),
                 clock: Callable[[], float] = time.time):
        self.store = store
        self.path_of = path_of
        self.identity = identity
        self.enabled = enabled
        self.node_url = node_url or node_url_from_env()
        self.client_factory = client_factory
        self.clock = clock
        self._wake = asyncio.Event()
        self.last_sync: Optional[float] = None       # last time Central answered
        self.last_upload: Optional[float] = None     # last time calls went up
        self.last_error = ""
        self.failures = 0
        self.refused = False                         # Central rejected our secret
        self.audio_unreadable = 0                    # calls whose audio file can't be read now
        # Control channel (set by main.py): what to report, and how to run a command.
        self.state_fn: Callable[[], dict] = lambda: {}
        self.command_fn: Optional[Callable[[str, int], Awaitable[None]]] = None
        self.control_online = False
        self.control_error = ""
        self._poke = asyncio.Event()
        self._last_live: tuple = ()

    # ── state ──
    def protect_unsent(self) -> bool:
        """For the call log's pruning: on a node, unsent calls are kept."""
        return self.enabled

    def backlog(self) -> int:
        """Calls (or their audio) Central doesn't have yet."""
        n = self.store.unsent_counts()
        return n["calls"] + n["audio"]

    def wake(self) -> None:
        self._wake.set()

    def status(self) -> dict:
        d = self.identity.data
        return {
            "role": "node" if self.enabled else ROLE, "paired": self.identity.paired,
            "central_url": d.get("central_url", ""), "node_id": d.get("node_id", ""),
            "name": d.get("name", ""), "node_url": self.node_url,
            "backlog": self.backlog() if self.enabled else 0,
            "unsent": self.store.unsent_counts() if self.enabled else None,
            "audio_unreadable": self.audio_unreadable,
            "last_sync": self.last_sync, "last_upload": self.last_upload,
            "online": bool(self.last_sync and not self.failures and not self.refused),
            "refused": self.refused, "last_error": self.last_error,
            "control": self.control_online, "control_error": self.control_error,
        }

    def refresh_identity(self) -> None:
        """Pick up node.json (paired from the command line while running).
        A new node ID means a new Central, or a fresh pairing: it has none of
        our calls yet, so send everything still on this box."""
        self.identity.load()
        nid = self.identity.data.get("node_id", "")
        if nid and nid != (self.store.get_setting(NODE_KEY) or ""):
            if self.store.get_setting(NODE_KEY):
                self.store.mark_all_unsent()
            self.store.set_setting(NODE_KEY, nid)
            self.refused = False
            self.failures = 0
            self.last_error = ""

    async def pair(self, central: str, code: str, name: str) -> dict:
        async with self.client_factory() as client:
            data = await pair(self.identity, central, code, name, self.node_url, client=client)
        self.refresh_identity()
        self.wake()
        return data

    def unpair(self) -> None:
        self.identity.forget()
        self.refused = False
        self.last_error = ""

    # ── loop ──
    async def run(self) -> None:
        if not self.enabled:
            return
        last_beat = 0.0
        while True:
            wait = IDLE_WAIT
            self.refresh_identity()
            if self.identity.paired and not self.refused:
                try:
                    async with self.client_factory() as client:
                        sent = await self.push_once(client)
                        if not sent and self.clock() - last_beat >= HEARTBEAT_EVERY:
                            await self.heartbeat(client)
                        if sent:
                            last_beat = self.clock()
                    self.failures = 0
                    if sent >= BATCH:
                        wait = 0.2          # more waiting: keep going
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    self.failures += 1
                    self.last_error = _describe(e)
                    wait = min(BACKOFF_MAX, IDLE_WAIT * 2 ** min(self.failures, 6))
                    log.info("uplink: %s (retry in %.0f s)", self.last_error, wait)
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), wait)
            except asyncio.TimeoutError:
                pass

    # ── control channel ──
    def status_changed(self, status: Optional[dict]) -> None:
        """Every OP25 status poll: report to Central soon if what's playing
        changed."""
        key = tuple((status or {"error": True}).get(k) for k in LIVE_KEYS)
        if key != self._last_live:
            self._last_live = key
            self._poke.set()

    def _ws_url(self) -> str:
        url = self.identity.data["central_url"]
        return ("wss://" + url[8:] if url.startswith("https://") else "ws://" + url[7:]) + "/api/nodes/ws"

    async def _connect(self):
        from websockets.asyncio.client import connect
        kw = dict(additional_headers=self.identity.headers(), open_timeout=15, max_size=1 << 20,
                  ping_interval=20, ping_timeout=20)
        try:
            return await connect(self._ws_url(), proxy=None, **kw)
        except TypeError:           # websockets before 15 has no proxy option (and no proxy support)
            return await connect(self._ws_url(), **kw)

    def _state(self) -> dict:
        try:
            st = self.state_fn() or {}
        except Exception:
            log.exception("control: state")
            st = {}
        return {"type": "state", "now": self.clock(), "backlog": self.backlog(), **st}

    async def control(self) -> None:
        """Keep the control channel open while paired. Never returns (until
        cancelled) on a node; returns at once otherwise."""
        if not self.enabled:
            return
        failures = 0
        while True:
            self.refresh_identity()
            if not self.identity.paired or self.refused:
                await asyncio.sleep(IDLE_WAIT)
                continue
            try:
                ws = await self._connect()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._control_failed(e)
                failures += 1
                await asyncio.sleep(min(CONTROL_BACKOFF_MAX, 2 * 2 ** min(failures, 5)))
                continue
            failures = 0
            try:
                await self._session(ws)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._control_failed(e)
            finally:
                self.control_online = False
                try:
                    await ws.close()
                except Exception:
                    pass
            await asyncio.sleep(2)

    def _control_failed(self, e: Exception) -> None:
        code = getattr(getattr(e, "response", None), "status_code", None) or getattr(getattr(e, "rcvd", None), "code", None)
        if code in (4401, 4403, 401, 403):
            self.refused = True
            self.last_error = "Central refused this node. Pair it again."
        self.control_online = False
        self.control_error = _describe(e)
        log.info("control channel: %s", self.control_error)

    async def _session(self, ws) -> None:
        d = self.identity.data
        await ws.send(json.dumps({"type": "hello", "now": self.clock(), "version": VERSION,
                                  "url": self.node_url, "name": d.get("name", ""), "proto": PROTO}))
        self.control_online = True
        self.control_error = ""
        self._poke.set()
        tasks: set[asyncio.Task] = set()

        async def report():
            last = 0.0
            while True:
                try:
                    await asyncio.wait_for(self._poke.wait(), CONTROL_HEARTBEAT)
                except asyncio.TimeoutError:
                    pass
                gap = CONTROL_MIN_GAP - (time.monotonic() - last)
                if gap > 0:
                    await asyncio.sleep(gap)
                self._poke.clear()
                await ws.send(json.dumps(self._state(), default=str))
                last = time.monotonic()

        async def listen():
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(msg, dict) or not msg.get("id"):
                    continue
                t = asyncio.create_task(self._answer(ws, msg))
                tasks.add(t)
                t.add_done_callback(tasks.discard)

        both = [asyncio.create_task(report()), asyncio.create_task(listen())]
        try:
            done, _ = await asyncio.wait(both, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                t.result()          # raise what ended the session
        finally:
            for t in (*both, *tasks):
                t.cancel()

    async def _answer(self, ws, msg: dict) -> None:
        reply = {"type": "result", "id": msg["id"], "ok": False}
        try:
            if msg.get("type") == "cmd":
                if self.command_fn is None:
                    raise RuntimeError("this node can't take commands")
                await self.command_fn(str(msg.get("cmd")), int(msg.get("tgid") or 0))
                reply["ok"] = True
                self._poke.set()
            elif msg.get("type") == "rekey":
                secret = msg.get("secret")
                if not isinstance(secret, str) or len(secret) < 20:
                    raise ValueError("bad secret")
                self.identity.save({**self.identity.data, "secret": secret})
                reply["ok"] = True
                log.info("control channel: Central gave this node a new secret")
            else:
                reply["error"] = "unknown message"
        except Exception as e:
            reply["error"] = str(e)[:200] or e.__class__.__name__
        try:
            await ws.send(json.dumps(reply))
        except Exception:
            pass

    def _url(self, path: str) -> str:
        return self.identity.data["central_url"] + path

    def _check(self, r: httpx.Response) -> dict:
        if r.status_code in (401, 403):
            self.refused = True
            try:
                self.last_error = r.json().get("detail") or "Central refused this node"
            except ValueError:
                self.last_error = "Central refused this node"
            raise _Refused(self.last_error)
        r.raise_for_status()
        self.last_sync = self.clock()
        self.last_error = ""
        return r.json()

    async def heartbeat(self, client: httpx.AsyncClient) -> dict:
        r = await client.post(self._url("/api/nodes/heartbeat"), headers=self.identity.headers(), json={
            "now": self.clock(), "backlog": self.backlog(), "version": VERSION, "url": self.node_url})
        return self._check(r)

    def _read(self, row: dict) -> Optional[bytes]:
        p = self.path_of(row)
        if p is None:
            return None
        try:
            return p.read_bytes() or None
        except OSError:
            return None

    async def push_once(self, client: httpx.AsyncClient) -> int:
        """Send one batch: calls Central doesn't have, then audio it's
        missing. Returns how many went (0: nothing to send)."""
        candidates = self.store.calls_to_send(BATCH * 5)
        rows, files, unreadable = [], {}, 0
        for row in candidates:
            if len(rows) >= BATCH:
                break
            data = self._read(row) if row.get("file") else None
            if row["synced"] and data is None:
                unreadable += 1          # audio still can't be read: try again later
                continue
            item = {k: row.get(k) for k in ("started", "duration", "tgid", "tag", "system", "src",
                                            "freq", "muted", "emergency", "quality", "uid")}
            item["node_call_id"] = row["id"]
            item["has_audio"] = bool(row.get("file"))
            if data is not None:
                key = f"a{len(rows)}"
                files[key] = (f"{row['uid']}.mp3", data, "audio/mpeg")
                item["audio"] = key
            elif row.get("file"):
                unreadable += 1
            rows.append((row, item))
        self.audio_unreadable = unreadable
        if not rows:
            return 0
        payload = {"calls": [item for _, item in rows], "backlog": max(0, self.backlog() - len(rows)),
                   "now": self.clock(), "version": VERSION}
        r = await client.post(self._url("/api/nodes/calls"), headers=self.identity.headers(),
                              data={"meta": json.dumps(payload)}, files=files or None)
        d = self._check(r)
        results = {x.get("uid"): x for x in d.get("results") or [] if isinstance(x, dict)}
        rejected = {x.get("uid"): x for x in d.get("rejected") or [] if isinstance(x, dict)}
        done = 0
        for row, item in rows:
            uid = row["uid"]
            if uid in results:
                self.store.mark_sent(row["id"], uid, bool(results[uid].get("audio")))
                done += 1
            elif uid in rejected:
                # Central will never take it (bad time, say): don't resend forever.
                log.warning("Central rejected call %s: %s", row["id"], rejected[uid].get("reason"))
                self.store.mark_sent(row["id"], uid, True)
                done += 1
        if not done:
            raise RuntimeError("Central didn't take any of the calls sent")
        self.last_upload = self.clock()
        return done


class _Refused(RuntimeError):
    pass


def _describe(e: Exception) -> str:
    if isinstance(e, httpx.ConnectError):
        return "Can't reach Central (no network, or Central is down)"
    if isinstance(e, httpx.TimeoutException):
        return "Central didn't answer in time"
    if isinstance(e, httpx.HTTPStatusError):
        return f"Central said {e.response.status_code}"
    return str(e) or e.__class__.__name__


# ── command line ──────────────────────────────────────────────────────────────
def main(argv: Optional[list[str]] = None) -> int:
    from .paths import CONFIG_DIR
    ap = argparse.ArgumentParser(prog="python -m server.uplink", description="Pair this node with Squelch Central")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pair", help="pair with Central using a code from Settings > Nodes")
    p.add_argument("central", help="Central's address, e.g. https://gobox.tail1234.ts.net")
    p.add_argument("code", help="pairing code, e.g. ABCD-1234")
    p.add_argument("--name", default=socket.gethostname(), help="name shown on Central (default: hostname)")
    sub.add_parser("status", help="show which Central this node is paired with")
    sub.add_parser("unpair", help="forget Central (Central keeps the calls it has)")
    a = ap.parse_args(argv)
    ident = Identity(CONFIG_DIR / "node.json")
    if a.cmd == "pair":
        try:
            d = asyncio.run(pair(ident, a.central, a.code, a.name, node_url_from_env()))
        except (RuntimeError, ValueError) as e:
            print(f"Pairing failed: {e}", file=sys.stderr)
            return 1
        print(f"Paired with {d['central_url']} as \"{d['name']}\" (node {d['node_id']}).")
        print("Squelch picks this up within a few seconds and sends every call still on this box.")
        return 0
    if a.cmd == "status":
        if not ident.paired:
            print("Not paired.")
        else:
            print(f"Paired with {ident.data['central_url']} as \"{ident.data.get('name', '')}\" "
                  f"(node {ident.data['node_id']}).")
        return 0
    ident.forget()
    print("Forgot Central. Pair again to reconnect.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
