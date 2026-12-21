"""
Squelch Central: remote nodes pair with this box and upload their calls.

A standalone Squelch becomes Central as soon as one node pairs with it;
nothing changes until then. Nodes (SQUELCH_ROLE=node, server/uplink.py) always
start the connection, so a node on cellular or in a dead zone just catches up
later. Central never needs to reach a node.

Pairing
    Settings > Nodes > Add node makes a one-time code (15 minutes). On the
    node: `python -m server.uplink pair https://<central>.ts.net CODE`, or the
    node's own Settings page. The node gets a node ID and a secret; only a
    hash of the secret is kept here. Revoking a node refuses it at once.

Node requests
    Authorization: Bearer <secret> and X-Squelch-Node: <node id>. They come
    through `tailscale serve` like any other request, so RequestGuard still
    checks the Host. They carry no Origin (not a browser), and the node secret
    replaces the Tailscale user list and LAN password for these paths only
    (security.NODE_PATHS).

POST /api/nodes/calls (multipart)
    meta   JSON {"calls": [{node_call_id, started, duration, tgid, tag,
           system, src, freq, emergency, muted, audio}], "backlog": n,
           "now": node clock, "version": "..."}
    a<N>   the MP3 for the call whose "audio" is "a<N>"
    Reply  {"results": [{"uid", "audio": Central has its audio}],
            "rejected": [{"uid", "reason"}]}.
    Each recording has a permanent uid, so a batch resent after a dropped
    link is never stored twice, and audio sent later (the node couldn't
    read it the first time) is attached to the call already here.

WS /api/nodes/ws (control channel, while the node is online)
    The same two headers. Node -> Central: {"type": "hello", ...} first,
    then {"type": "state", "status": <Monitor status>, "backlog", "now",
    "watchdog"} every HEARTBEAT seconds and whenever what's playing changes,
    and {"type": "result", "id", "ok", "error"} for each command.
    Central -> node: {"type": "cmd", "id", "cmd": hold|skip|lockout|scan|
    restart, "tgid"} (Monitor's controls, when you listen to a node), and
    {"type": "rekey", "id", "secret"}. The node answers every message that
    has an id. Live audio doesn't go through Central: the browser plays the
    node's own /stream.

Audio from nodes goes under <calls folder>/nodes/<node id>/<day>/, so the call
log's retention, export and playback treat it like this box's own calls.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable, Optional

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field

log = logging.getLogger("squelch.nodes")

ROLE = os.getenv("SQUELCH_ROLE", "standalone").strip().lower() or "standalone"
if ROLE not in ("standalone", "node"):
    log.warning("SQUELCH_ROLE=%r is not standalone or node; using standalone", ROLE)
    ROLE = "standalone"

PROTO = 1                       # node protocol version
CODE_TTL = 15 * 60              # pairing codes last 15 minutes
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"   # no 0/O, 1/I/L
ONLINE_FOR = 90                 # seconds since last contact that still counts as online
MAX_BATCH = 50                  # calls per upload
MAX_AUDIO = 16 * 1024 * 1024    # bytes per call (a 10 minute call at 32 kbps is ~2.4 MB)
PAIR_FAILS = 10                 # wrong pairing codes allowed per PAIR_WINDOW, across all callers
PAIR_WINDOW = 600
CLOCK_FIX = 2.0                 # a node clock further off than this (s) is corrected
COMMAND_WAIT = 8.0              # seconds to wait for a node to answer a command
SEEN_EVERY = 10.0               # seconds between last_seen writes from the control channel
COMMANDS = ("hold", "skip", "lockout", "scan", "restart")
MAX_MESSAGE = 64 * 1024         # bytes per control-channel message


class _Link:
    """One node's open control channel."""

    def __init__(self, ws: WebSocket, node: dict):
        self.ws = ws
        self.node_id = node["id"]
        self.name = node["name"]
        self.connected_at = time.time()
        self.state: dict = {}
        self.state_at: Optional[float] = None
        self.waiting: dict[str, asyncio.Future] = {}
        self.seen_written = 0.0

    def view(self) -> dict:
        return {"connected": True, "connected_at": self.connected_at, "state_at": self.state_at,
                "status": self.state.get("status"), "watchdog": self.state.get("watchdog")}


class NodeHub:
    """Central's open control channels, one per node."""

    def __init__(self):
        self.links: dict[str, _Link] = {}

    def live(self, node_id: str) -> Optional[dict]:
        link = self.links.get(node_id)
        return link.view() if link else None

    def connected(self, node_id: str) -> bool:
        return node_id in self.links

    async def ask(self, node_id: str, msg: dict, wait: float = COMMAND_WAIT) -> dict:
        """Send a message that has an answer and wait for it. Raises
        LookupError (not connected) or TimeoutError."""
        link = self.links.get(node_id)
        if link is None:
            raise LookupError("not connected")
        mid = uuid.uuid4().hex
        fut = asyncio.get_running_loop().create_future()
        link.waiting[mid] = fut
        try:
            await link.ws.send_text(json.dumps({**msg, "id": mid}))
            return await asyncio.wait_for(fut, wait)
        finally:
            link.waiting.pop(mid, None)

    async def drop(self, node_id: str, reason: str = "", code: int = 4000) -> None:
        link = self.links.pop(node_id, None)
        if link is not None:
            for fut in link.waiting.values():
                if not fut.done():
                    fut.set_exception(LookupError("disconnected"))
            try:
                await link.ws.close(code=code, reason=reason[:100])
            except Exception:
                pass


def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def normalize_code(code: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", code.upper())


def new_code() -> str:
    raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
    return f"{raw[:4]}-{raw[4:]}"


def node_view(n: dict, now: float, live: Optional[dict] = None) -> dict:
    """A node as the Settings page shows it (never the secret hash). live:
    its control channel, if it's open."""
    try:
        caps = json.loads(n.get("caps") or "{}")
    except ValueError:
        caps = {}
    seen = n.get("last_seen")
    return {
        "id": n["id"], "name": n["name"], "url": n.get("url") or "",
        "version": n.get("version") or "", "caps": caps,
        "paired_at": n.get("paired_at"), "last_seen": seen,
        "online": bool(not n.get("revoked") and (live or (seen and now - seen <= ONLINE_FOR))),
        "live": live,
        "backlog": n.get("backlog") or 0, "clock_offset": n.get("clock_offset"),
        "revoked": bool(n.get("revoked")),
        "calls": n.get("calls") or 0, "last_call": n.get("last_call"),
    }


class _PairBody(BaseModel):
    code: str = Field(min_length=4, max_length=20)
    name: str = Field(min_length=1, max_length=60)
    url: str = Field("", max_length=300)
    version: str = Field("", max_length=60)
    caps: dict = Field(default_factory=dict)
    proto: int = PROTO


class _Heartbeat(BaseModel):
    now: Optional[float] = None
    backlog: Optional[int] = Field(None, ge=0)
    version: Optional[str] = Field(None, max_length=60)
    url: Optional[str] = Field(None, max_length=300)


class _Command(BaseModel):
    cmd: str
    tgid: int = Field(0, ge=0, le=0xFFFFFF)


class _NodeEdit(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=60)
    revoked: Optional[bool] = None


def _int_or_none(v) -> Optional[int]:
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        raise ValueError("not a number")
    return int(v)


def _float_or_none(v) -> Optional[float]:
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        raise ValueError("not a number")
    return float(v)


def clean_call(c: dict, shift: float = 0.0) -> dict:
    """Check one uploaded call's metadata, its start moved by shift seconds
    (the node's clock error). Raises ValueError with the reason."""
    if not isinstance(c, dict):
        raise ValueError("not an object")
    ncid = _int_or_none(c.get("node_call_id"))
    if not ncid or ncid < 1:
        raise ValueError("node_call_id missing")
    started = _float_or_none(c.get("started"))
    if started is not None:
        started += shift
    if started is None or not (946684800 <= started <= time.time() + 86400):    # 2000 .. tomorrow
        raise ValueError("bad start time")
    duration = _float_or_none(c.get("duration")) or 0.0
    if not 0 <= duration <= 6 * 3600:
        raise ValueError("bad duration")
    return {
        "node_call_id": ncid, "started": started, "duration": round(duration, 1),
        "tgid": _int_or_none(c.get("tgid")), "tag": str(c.get("tag") or "")[:200],
        "system": str(c.get("system") or "")[:200], "src": _int_or_none(c.get("src")),
        "freq": _float_or_none(c.get("freq")),
        "muted": 1 if c.get("muted") else 0, "emergency": 1 if c.get("emergency") else 0,
        "quality": _quality(c.get("quality")),
        "uid": _uid(c.get("uid")),
    }


_UID = re.compile(r"[0-9a-f]{16,64}")


def _uid(v) -> Optional[str]:
    """A recording's permanent id from the node. None from nodes older than
    uids (they're matched by node_call_id instead)."""
    if v is None or v == "":
        return None
    v = str(v).lower()
    if not _UID.fullmatch(v):
        raise ValueError("bad uid")
    return v


def _quality(v) -> Optional[float]:
    v = _float_or_none(v)
    return None if v is None else max(0.0, min(100.0, v))


def make_router(store, calls_dir: Path,
                on_call: Optional[Callable[[dict], Awaitable[None]]] = None,
                clock: Callable[[], float] = lambda: time.time(),
                hub: Optional[NodeHub] = None,
                on_live: Optional[Callable[[dict], Awaitable[None]]] = None) -> APIRouter:
    """Central's node API. on_call(row) runs for every newly stored call
    (transcription, the Calls tab's live update). on_live(msg) gets a
    {"type": "node_status", ...} message whenever a node's live state
    changes (connected, now playing, gone), for the browsers' /ws."""
    router = APIRouter()
    hub = hub if hub is not None else NodeHub()
    router.hub = hub
    fails: list[float] = []

    def _central_only() -> None:
        if ROLE == "node":
            raise HTTPException(409, "This box is a node. Pair nodes with Central instead.")

    def _check_node(headers) -> tuple[int, str, Optional[dict]]:
        nid = headers.get("x-squelch-node", "")
        auth = headers.get("authorization", "")
        token = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
        node = store.get_node(nid) if nid and token else None
        if node:
            h = hash_secret(token)
            if hmac.compare_digest(node["secret_hash"], h):
                pass
            elif node.get("pending_hash") and hmac.compare_digest(node["pending_hash"], h):
                # A new secret the node saved but whose confirmation was lost.
                store.promote_node_secret(node["id"], node["pending_hash"])
            else:
                node = None
        if not node:
            return 401, "Unknown node or wrong secret. Pair this node again.", None
        if node["revoked"]:
            return 403, "This node was removed on Central. Pair it again to reconnect.", None
        return 0, "", node

    def _node_auth(request: Request) -> dict:
        code, why, node = _check_node(request.headers)
        if node is None:
            raise HTTPException(code, why)
        return node

    async def _live(node_id: str, name: str, live: Optional[dict]) -> None:
        if on_live:
            try:
                await on_live({"type": "node_status", "node": node_id, "name": name,
                               "online": live is not None, "live": live})
            except Exception:
                log.exception("on_live")

    # ── Settings page ──
    @router.get("/api/nodes")
    def list_nodes():
        now = clock()
        return {"role": ROLE, "proto": PROTO,
                "nodes": [node_view(n, now, hub.live(n["id"])) for n in store.list_nodes()]}

    @router.post("/api/nodes/pairing-code")
    def pairing_code():
        _central_only()
        code = new_code()
        now = clock()
        store.add_pairing_code(hash_secret(normalize_code(code)), now, now + CODE_TTL)
        return {"code": code, "expires_at": now + CODE_TTL, "ttl": CODE_TTL}

    @router.put("/api/nodes/{node_id}")
    async def edit_node(node_id: str, body: _NodeEdit):
        name = body.name.strip() if body.name is not None else None
        if name == "":
            raise HTTPException(400, "Give the node a name")
        if not store.update_node(node_id, name=name, revoked=body.revoked):
            raise HTTPException(404, "No such node")
        if body.revoked:
            await hub.drop(node_id, "removed on Central", code=4403)
            await _live(node_id, name or "", None)
        return node_view(store.get_node(node_id), clock(), hub.live(node_id))

    @router.post("/api/nodes/{node_id}/command")
    async def node_command(node_id: str, body: _Command):
        """Monitor's controls while listening to a node: sent over its
        control channel, answered by the node."""
        if body.cmd not in COMMANDS:
            raise HTTPException(400, f"cmd must be one of {', '.join(COMMANDS)}")
        try:
            r = await hub.ask(node_id, {"type": "cmd", "cmd": body.cmd, "tgid": body.tgid})
        except LookupError:
            raise HTTPException(409, "That node isn't connected right now.")
        except asyncio.TimeoutError:
            raise HTTPException(504, "The node didn't answer.")
        if not r.get("ok"):
            raise HTTPException(502, r.get("error") or "The node couldn't do that.")
        return {"ok": True}

    @router.post("/api/nodes/{node_id}/rekey")
    async def rekey(node_id: str):
        """Give a node a new secret over its control channel (say, after its
        config folder was copied somewhere it shouldn't be). The old one
        stops working once the node confirms it saved the new one."""
        _central_only()
        if store.get_node(node_id) is None:
            raise HTTPException(404, "No such node")
        if not hub.connected(node_id):
            raise HTTPException(409, "That node isn't connected right now. Re-key it when it's online.")
        secret = secrets.token_urlsafe(32)
        h = hash_secret(secret)
        store.set_node_pending_secret(node_id, h)
        try:
            r = await hub.ask(node_id, {"type": "rekey", "secret": secret})
        except LookupError:
            raise HTTPException(409, "The node went offline. Try again when it's back.")
        except asyncio.TimeoutError:
            raise HTTPException(504, "The node didn't answer. It keeps working with either secret until it does.")
        if not r.get("ok"):
            store.set_node_pending_secret(node_id, None)
            raise HTTPException(502, r.get("error") or "The node couldn't save the new secret.")
        store.promote_node_secret(node_id, h)
        return {"ok": True}

    @router.websocket("/api/nodes/ws")
    async def control(ws: WebSocket):
        if ROLE == "node":
            await ws.close(code=4009)
            return
        code, why, node = _check_node(ws.headers)
        if node is None:
            await ws.close(code=4000 + code, reason=why[:100])
            return
        await ws.accept()
        nid = node["id"]
        old = hub.links.get(nid)
        if old is not None:            # the node reconnected before the old socket timed out
            await hub.drop(nid, "replaced by a new connection")
        link = _Link(ws, node)
        hub.links[nid] = link
        store.node_seen(nid, clock())
        await _live(nid, node["name"], link.view())
        try:
            while True:
                raw = await ws.receive_text()
                if len(raw) > MAX_MESSAGE:
                    continue
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                kind = msg.get("type")
                if kind in ("result", "rekeyed"):
                    fut = link.waiting.get(str(msg.get("id")))
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
                elif kind in ("hello", "state"):
                    now = clock()
                    if kind == "state":
                        status = msg.get("status")
                        link.state = {"status": status if isinstance(status, dict) else None,
                                      "watchdog": msg.get("watchdog") if isinstance(msg.get("watchdog"), dict) else None}
                        link.state_at = now
                    if now - link.seen_written >= SEEN_EVERY or kind == "hello":
                        node_now = msg.get("now")
                        offset = (round(now - node_now, 2) if isinstance(node_now, (int, float))
                                  and not isinstance(node_now, bool) else None)
                        backlog = msg.get("backlog")
                        store.node_seen(nid, now, clock_offset=offset,
                                        backlog=backlog if isinstance(backlog, int) and backlog >= 0 else None,
                                        version=str(msg["version"])[:60] if msg.get("version") else None,
                                        url=str(msg["url"])[:300] if isinstance(msg.get("url"), str) and msg["url"] else None)
                        link.seen_written = now
                    if kind == "state":
                        await _live(nid, node["name"], link.view())
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            if hub.links.get(nid) is link:
                hub.links.pop(nid, None)
                for fut in link.waiting.values():
                    if not fut.done():
                        fut.set_exception(LookupError("disconnected"))
                await _live(nid, node["name"], None)

    # ── Called by nodes ──
    @router.post("/api/nodes/pair")
    def pair(body: _PairBody):
        _central_only()
        now = clock()
        fails[:] = [t for t in fails if now - t < PAIR_WINDOW]
        if len(fails) >= PAIR_FAILS:
            raise HTTPException(429, "Too many wrong pairing codes. Wait a few minutes and make a new one.")
        if body.proto != PROTO:
            raise HTTPException(409, f"This Central speaks node protocol {PROTO}, the node {body.proto}. "
                                     "Update the older one.")
        if not store.use_pairing_code(hash_secret(normalize_code(body.code)), now):
            fails.append(now)
            raise HTTPException(403, "That pairing code is wrong, used or expired. Make a new one on Central.")
        node_id = uuid.uuid4().hex
        secret = secrets.token_urlsafe(32)
        caps = json.dumps(body.caps)[:2000]
        store.add_node(node_id, body.name.strip(), body.url.strip(), hash_secret(secret),
                       body.version.strip(), caps, now)
        log.info("node paired: %s (%s)", body.name, node_id)
        return {"node_id": node_id, "secret": secret, "proto": PROTO}

    @router.post("/api/nodes/heartbeat")
    def heartbeat(body: _Heartbeat, request: Request):
        node = _node_auth(request)
        now = clock()
        store.node_seen(node["id"], now, backlog=body.backlog, version=body.version, url=body.url,
                        clock_offset=round(now - body.now, 2) if body.now else None)
        return {"ok": True, "now": now, "name": node["name"]}

    @router.post("/api/nodes/calls")
    async def upload_calls(request: Request):
        node = _node_auth(request)
        form = await request.form(max_files=MAX_BATCH, max_fields=MAX_BATCH + 4, max_part_size=MAX_AUDIO)
        try:
            try:
                meta = json.loads(form.get("meta") or "")
            except (TypeError, ValueError):
                raise HTTPException(400, "meta is not JSON")
            calls = meta.get("calls") if isinstance(meta, dict) else None
            if not isinstance(calls, list) or len(calls) > MAX_BATCH:
                raise HTTPException(400, f"calls must be a list of at most {MAX_BATCH}")
            now = clock()
            node_now = meta.get("now")
            offset = (round(now - node_now, 2)
                      if isinstance(node_now, (int, float)) and not isinstance(node_now, bool) else None)
            # A node whose clock is off (a car that booted with no network
            # time) would put its calls at the wrong time and never match
            # the same call heard here: shift them by how far off it is now.
            shift = offset if offset is not None and abs(offset) > CLOCK_FIX else 0.0
            acked, results, rejected = [], [], []
            for c in calls:
                try:
                    row = clean_call(c, shift)
                except (ValueError, TypeError) as e:
                    ok = isinstance(c, dict)
                    rejected.append({"id": c.get("node_call_id") if ok else None,
                                     "uid": c.get("uid") if ok else None, "reason": str(e)})
                    continue
                ncid, uid = row["node_call_id"], row["uid"]
                part = form.get(str(c.get("audio"))) if c.get("audio") else None
                data = await part.read() if part is not None and hasattr(part, "read") else b""
                have = store.node_reception(node["id"], uid, ncid)
                if have is not None:
                    # Already here. If its audio didn't come the first time
                    # (the node couldn't read it), this is the retry.
                    if not have["file"] and data:
                        rel, size = await asyncio.to_thread(_save_audio, calls_dir, node["id"], row, data)
                        if not store.attach_node_audio(have["id"], rel, size):
                            (calls_dir / rel).unlink(missing_ok=True)
                        have = store.node_reception(node["id"], uid, ncid) or have
                    acked.append(ncid)
                    results.append({"uid": uid, "id": ncid, "audio": bool(have["file"])})
                    continue
                if data:
                    row["file"], row["size"] = await asyncio.to_thread(
                        _save_audio, calls_dir, node["id"], row, data)
                row["node_id"] = node["id"]
                new_id = store.add_node_call(**row)
                if new_id is None:            # a race with a resend of the same call
                    if row.get("file"):
                        (calls_dir / row["file"]).unlink(missing_ok=True)
                    have = store.node_reception(node["id"], uid, ncid)
                    acked.append(ncid)
                    results.append({"uid": uid, "id": ncid, "audio": bool(have and have["file"])})
                    continue
                acked.append(ncid)
                results.append({"uid": uid, "id": ncid, "audio": bool(row.get("file"))})
                row["id"] = new_id
                if on_call:
                    try:
                        await on_call(row)
                    except Exception:
                        log.exception("on_call for node call")
            backlog = meta.get("backlog")
            store.node_seen(node["id"], now,
                            backlog=max(0, int(backlog)) if isinstance(backlog, int) else None,
                            version=str(meta["version"])[:60] if meta.get("version") else None,
                            clock_offset=offset)
            return {"acked": acked, "results": results, "rejected": rejected}
        finally:
            await form.close()

    return router


def _save_audio(calls_dir: Path, node_id: str, row: dict, data: bytes) -> tuple[str, int]:
    t = datetime.fromtimestamp(row["started"])
    day = t.strftime("%Y-%m-%d")
    rel_dir = Path("nodes") / node_id / day
    # The uid, not the node's call id: the node may reuse an id after a delete.
    name = f"{t:%H%M%S}_tg{row['tgid'] or 0}_{row.get('uid') or row['node_call_id']}.mp3"
    folder = calls_dir / rel_dir
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / (name + ".part")
    tmp.write_bytes(data)
    tmp.replace(folder / name)
    return str(rel_dir / name), len(data)
