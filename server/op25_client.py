"""
Talking to boatbod OP25 multi_rx.py.

multi_rx's http terminal (terminal.py with terminal_type "http:host:port")
has exactly one API: POST "/" with a JSON list of commands. Every command is
{"command": str, "arg1": int, "arg2": int}. GET only serves static files, so
there is no /status.json, /talkgroups, /hold, /feed, etc. on a real OP25.

  update               -> [trunk_update, channel_update?, calllog?, plot?]
  hold    arg1=tgid|0  -> hold that talkgroup; 0 toggles hold on the current call
  skip    arg1=0       -> skip the current talkgroup for a while
  lockout arg1=tgid|0  -> blacklist that talkgroup (0 = current) until reload
  arg2 is the msgq id of the receiver (channel index in op25.json) to act on.

normalize_update() turns an update reply into the flat dict the web UI's
Monitor tab has always rendered (tgid, tgid_tag, du_freq, src_addr, ...).
"""

from __future__ import annotations

from typing import Any, Optional

import httpx

CONTROL_TAG = "Control Channel"


async def post_commands(client: httpx.AsyncClient, base_url: str, commands: list[dict],
                        timeout: float = 3.0) -> Any:
    cmds = [{"command": c["command"], "arg1": int(c.get("arg1", 0)), "arg2": int(c.get("arg2", 0))}
            for c in commands]
    r = await client.post(base_url.rstrip("/") + "/", json=cmds, timeout=timeout)
    r.raise_for_status()
    return r.json()


async def fetch_update(client: httpx.AsyncClient, base_url: str, timeout: float = 3.0) -> Optional[list]:
    """multi_rx's update reply, or None if OP25 is unreachable / not multi_rx."""
    try:
        data = await post_commands(client, base_url, [{"command": "update"}], timeout)
    except (httpx.HTTPError, ValueError):
        return None
    return data if isinstance(data, list) else None


def _messages(update: Optional[list], json_type: str) -> list[dict]:
    return [m for m in (update or []) if isinstance(m, dict) and m.get("json_type") == json_type]


def channels(update: Optional[list]) -> list[dict]:
    """Receivers from channel_update, each with its msgq id under "msgqid"."""
    out = []
    for msg in _messages(update, "channel_update"):
        for rid in msg.get("channels", []):
            ch = msg.get(str(rid))
            if isinstance(ch, dict):
                ch = dict(ch)
                try:
                    ch.setdefault("msgqid", int(rid))
                except (TypeError, ValueError):
                    pass
                out.append(ch)
    return out


def voice_channel(update: Optional[list]) -> Optional[dict]:
    """The receiver whose call the UI should show and whose audio we hear.

    Prefers one that is in a call, then one named "Voice" (Squelch's
    op25.json always names the audio receiver that), then any receiver not
    pinned to the control channel, then the first one.
    """
    chans = channels(update)
    if not chans:
        return None
    for ch in chans:
        if ch.get("tgid") and ch.get("tag") != CONTROL_TAG:
            return ch
    for ch in chans:
        if ch.get("name") == "Voice":
            return ch
    for ch in chans:
        if ch.get("tag") != CONTROL_TAG:
            return ch
    return chans[0]


def p25_system(update: Optional[list]) -> Optional[dict]:
    for msg in _messages(update, "trunk_update"):
        for key, val in msg.items():
            if isinstance(val, dict) and val.get("type") == "p25":
                return val
    return None


def normalize_update(update: Optional[list]) -> Optional[dict]:
    """Flatten an update reply into the Monitor tab's status shape."""
    if update is None:
        return None
    sys_ = p25_system(update) or {}
    ch = voice_channel(update) or {}
    tgid = ch.get("tgid") or 0
    in_call = bool(tgid) and ch.get("tag") != CONTROL_TAG
    status = {
        "rx_sys": sys_.get("system") or ch.get("system") or "",
        "top_line": sys_.get("top_line", ""),
        "cc_freq": sys_.get("rxchan"),
        "last_tsbk": sys_.get("last_tsbk"),
        "tgid": tgid if in_call else 0,
        "tgid_tag": (ch.get("tag") or "") if in_call else "",
        "call_active": in_call,
        "du_freq": ch.get("freq") or None,
        "src_addr": (ch.get("srcaddr") or 0) if in_call else 0,
        "src_tag": (ch.get("srctag") or "") if in_call else "",
        "encrypted": bool(ch.get("encrypted")) if in_call else False,
        "emergency": bool(ch.get("emergency")) if in_call else False,
        "hold_tgid": ch.get("hold_tgid") or 0,
        "voice_msgqid": ch.get("msgqid", 0),
        "receiver": ch.get("name", ""),
    }
    for src, dst in (("nac", "du_nac"), ("wacn", "du_wacn"), ("sysid", "du_sysid")):
        v = sys_.get(src)
        if isinstance(v, int):
            status[dst] = v
    return status
