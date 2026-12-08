"""
Check a learned system against RadioReference.

Learn mode and passive learning record what OP25 decodes: WACN, system ID,
NAC, the sites (RFSS + site number) with their control channels, voice
frequencies, and talkgroups. This module finds the RadioReference system that
matches and says where the two disagree:

  1. Which RR system?  In order: a system id or link you paste; a saved
     RadioReference system with the same WACN + system ID; otherwise the
     trunked systems RR lists for your zip code's county and state, keeping
     the ones whose WACN / system ID match (one getTrsDetails call each).
  2. Compare (compare()): IDs, each learned site against RR's site with the
     same RFSS + site number (control channel listed? as a control channel?
     NAC?), voice frequencies RR doesn't list, and how many heard talkgroups
     RR names.
  3. Import: save the RR system the usual way (store.upsert_rr_system) and
     link the learned system to it, so its talkgroup names reach OP25.

The RR API offers no search by P25 system ID, hence the county/state walk.
"""

from __future__ import annotations

import time
from typing import Optional

from .rr import RRError

FREQ_TOL = 0.002            # MHz; RR lists 4-5 decimals, OP25 exact Hz
SEARCH_LIMIT = 60           # getTrsDetails calls per location search
FETCH_LIMIT = 3             # full system downloads per check
IDS_TTL = 7 * 86400         # cache of RR system ids -> WACN/system ID
_ids_cache: dict[int, tuple[float, dict]] = {}
_fetch_cache: dict[int, tuple[float, dict]] = {}
FETCH_TTL = 600             # keep a downloaded system for the import button


def _hex(v) -> Optional[int]:
    v = str(v or "").strip().lower().removeprefix("0x")
    try:
        return int(v, 16) if v else None
    except ValueError:
        return None


def _num(v) -> Optional[int]:
    """RR site numbers and RFSS are decimal text ("001")."""
    v = str(v or "").strip()
    return int(v) if v.isdigit() else None


def _fmt(f: float) -> str:
    return f"{f:.5f}".rstrip("0").rstrip(".")


def id_status(wacn: int, sysid: int, pairs: list[dict]) -> str:
    """'match', 'sysid_only' (RR lists no WACN), 'wacn_differs', 'different',
    or 'unknown' (RR lists no system ID)."""
    ids = [(_hex(p.get("wacn")), _hex(p.get("sysid"))) for p in pairs or []]
    ids = [i for i in ids if i[1] is not None]
    if not ids:
        return "unknown"
    if any(w == wacn and s == sysid for w, s in ids):
        return "match"
    if any(s == sysid and not w for w, s in ids):
        return "sysid_only"
    if any(s == sysid for _, s in ids):
        return "wacn_differs"
    return "different"


def _pairs(rr: dict) -> list[dict]:
    return rr.get("sysids") or ([{"wacn": rr.get("wacn"), "sysid": rr.get("sysid")}] if rr.get("sysid") else [])


def _site_label(s: dict) -> str:
    d = s.get("description") or ""
    num = f"{s.get('rfss') or '?'}-{s.get('site_number') or '?'}"
    return f"{d} ({num})" if d else f"site {num}"


def compare(lsys: dict, sites: list[dict], talkgroups: list[dict], voice: list[float], rr: dict) -> dict:
    """What RR says about a learned system. Pure: no RR or database calls."""
    wacn, sysid = lsys["wacn"], lsys["sysid"]
    ids = id_status(wacn, sysid, _pairs(rr))
    issues: list[dict] = []

    def issue(level: str, text: str) -> None:
        issues.append({"level": level, "text": text})

    rr_sites = rr.get("sites") or []
    where: list[tuple[float, dict, str]] = []          # (freq, rr site, use)
    for s in rr_sites:
        for f in s.get("freqs") or []:
            where.append((f["freq_mhz"], s, f.get("use") or ""))

    def find(freq: float) -> list[tuple[dict, str]]:
        return [(s, u) for f, s, u in where if abs(f - freq) <= FREQ_TOL]

    if ids == "different":
        theirs = ", ".join(f"{p.get('wacn') or '?'}-{p.get('sysid')}" for p in _pairs(rr))
        issue("bad", f"RadioReference lists WACN-system {theirs}; Squelch heard {wacn:X}-{sysid:X}.")
    elif ids == "wacn_differs":
        issue("warn", f"System ID {sysid:X} matches but RadioReference lists a different WACN (heard {wacn:X}).")
    elif ids == "unknown":
        issue("info", "RadioReference lists no WACN or system ID for this system; matched on frequencies only.")

    site_rows = []
    matched_sites = 0
    for ls in sites:
        rr_site = None
        for s in rr_sites:
            if _num(s.get("site_number")) == ls["site"] and _num(s.get("rfss")) in (None, ls["rfss"]):
                rr_site = s
                break
        row = {"rfss": ls["rfss"], "site": ls["site"], "cc_mhz": ls["cc_mhz"], "source": ls["source"],
               "nac": f"{ls['nac']:X}" if ls.get("nac") else "",
               "rr_site": _site_label(rr_site) if rr_site else "", "status": "ok", "notes": []}
        label = f"Site {ls['rfss']}-{ls['site']}"
        heard = "announced by a neighbour" if ls["source"] == "adjacent" else "decoded"
        if rr_site is None:
            row["status"] = "not_in_rr"
            hits = find(ls["cc_mhz"]) if ls["cc_mhz"] else []
            other = f"; its control channel is listed under {_site_label(hits[0][0])}" if hits else ""
            issue("info" if ls["source"] == "adjacent" else "warn",
                  f"{label} ({heard}) is not on RadioReference{other}.")
        else:
            matched_sites += 1
            if ls["cc_mhz"]:
                here = [u for s, u in find(ls["cc_mhz"]) if s is rr_site]
                if not here:
                    row["status"] = "cc_unlisted"
                    others = [s for s, _ in find(ls["cc_mhz"])]
                    tail = f" (it's listed under {_site_label(others[0])})" if others else ""
                    issue("warn", f"{label}: control channel {_fmt(ls['cc_mhz'])} MHz isn't listed for "
                                  f"{_site_label(rr_site)}{tail}.")
                elif not any(u in ("d", "a") for u in here):
                    row["status"] = "cc_as_voice"
                    issue("info", f"{label}: {_fmt(ls['cc_mhz'])} MHz is the control channel, but RadioReference "
                                  "lists it as a voice frequency.")
            for alt in [float(x) for x in (ls.get("alt_cc") or "").split(",") if x.strip()]:
                if not any(s is rr_site for s, _ in find(alt)):
                    row["notes"].append(f"secondary {_fmt(alt)} not listed")
                    issue("info", f"{label}: secondary control channel {_fmt(alt)} MHz isn't on RadioReference.")
            # Each site's own NAC (simulcast cells of one system often differ).
            # A site learned before NACs were kept per site has none: skip it.
            nac = ls.get("nac") or 0
            rr_nac = _hex(rr_site.get("nac"))
            if nac and rr_nac and rr_nac != nac and ls["source"] == "decoded":
                row["notes"].append(f"NAC {nac:X}, RR says {rr_nac:X}")
                issue("warn", f"{label}: heard NAC {nac:X}, RadioReference says {rr_nac:X}.")
        site_rows.append(row)

    unknown_voice = [f for f in voice if not find(f)]
    if unknown_voice:
        issue("info", "Voice frequencies RadioReference doesn't list: "
                      + ", ".join(_fmt(f) for f in unknown_voice[:12])
                      + (" …" if len(unknown_voice) > 12 else "") + " MHz.")

    rr_tgs = {t["tgid"]: t for t in rr.get("talkgroups") or []}
    heard = [t for t in talkgroups if t.get("calls", 0) > 0 or t.get("name")]
    named = [t for t in heard if t["tgid"] in rr_tgs]
    missing = [t for t in heard if t["tgid"] not in rr_tgs]
    gains = [{"tgid": t["tgid"], "name": rr_tgs[t["tgid"]]["alpha"] or rr_tgs[t["tgid"]]["description"],
              "yours": t.get("name") or ""} for t in named]
    if missing:
        issue("info", f"{len(missing)} heard talkgroup{'s are' if len(missing) != 1 else ' is'} not on RadioReference.")

    freq_hits = sum(1 for ls in sites if ls["cc_mhz"] and find(ls["cc_mhz"]))
    score = {"match": 100, "sysid_only": 80, "wacn_differs": 40, "unknown": 0, "different": -100}[ids]
    score += 10 * matched_sites + 5 * freq_hits
    if heard:
        score += round(20 * len(named) / len(heard))

    if ids == "different":
        status = "different"
    elif ids == "unknown" and not freq_hits:
        status = "different"
    elif ids == "unknown":
        status = "unconfirmed"
    elif any(i["level"] in ("warn", "bad") for i in issues):
        status = "issues"
    else:
        status = "match"

    return {
        "rr_sid": rr.get("rr_sid"),
        "rr_name": rr.get("name", ""),
        "rr_location": rr.get("location", ""),
        "rr_type": rr.get("system_type", ""),
        "ids": ids,
        "status": status,
        "score": score,
        "sites": site_rows,
        "rr_site_count": len(rr_sites),
        "rr_sites_unheard": [_site_label(s) for s in rr_sites
                             if not any(_num(s.get("site_number")) == ls["site"] for ls in sites)][:30],
        "unknown_voice": unknown_voice,
        "talkgroups": {
            "heard": len(heard), "on_rr": len(named), "rr_total": len(rr_tgs),
            "missing": [{"tgid": t["tgid"], "calls": t.get("calls", 0), "name": t.get("name") or ""}
                        for t in sorted(missing, key=lambda t: -t.get("calls", 0))[:25]],
            "names": gains[:25],
        },
        "issues": issues,
        "checked": time.time(),
    }


# ── Finding the RR system ────────────────────────────────────────────────────

def _cached_ids(client, creds: dict, sid: int) -> dict:
    hit = _ids_cache.get(sid)
    if hit and time.time() - hit[0] < IDS_TTL:
        return hit[1]
    info = client.system_ids(creds, sid)
    _ids_cache[sid] = (time.time(), info)
    return info


def fetch(client, creds: dict, sid: int) -> dict:
    """Download a system, reusing one fetched in the last few minutes."""
    hit = _fetch_cache.get(sid)
    if hit and time.time() - hit[0] < FETCH_TTL:
        return hit[1]
    data = client.fetch_system(creds, sid)
    _fetch_cache[sid] = (time.time(), data)
    return data


def search_near(client, creds: dict, zipcode: str, wacn: int, sysid: int) -> tuple[list[int], int]:
    """RR systems in the zip code's county, then its state, whose IDs match.
    Returns (matching sids, how many systems were looked at)."""
    z = client.zip_info(creds, zipcode)
    if not z.get("ctid") and not z.get("stid"):
        raise RRError(f"RadioReference doesn't know zip code {zipcode}", 404)
    refs: list[dict] = []
    if z.get("ctid"):
        refs += client.county_systems(creds, z["ctid"])
    if z.get("stid"):
        try:
            refs += client.state_systems(creds, z["stid"])
        except RRError:
            pass                        # county systems are still worth checking
    seen, sids = set(), []
    for r in refs:
        if r["sid"] not in seen:
            seen.add(r["sid"])
            sids.append(r["sid"])
    matches, looked = [], 0
    for sid in sids[:SEARCH_LIMIT]:
        looked += 1
        try:
            info = _cached_ids(client, creds, sid)
        except RRError:
            continue
        if id_status(wacn, sysid, info.get("sysids") or []) in ("match", "sysid_only", "wacn_differs"):
            matches.append(sid)
    return matches, looked


def check(store, client, creds: dict, lsys_id: int, sid: Optional[int] = None,
          zipcode: str = "") -> dict:
    """Find and compare. Saves the best report on the learned system."""
    lsys = store.get_learned_system(lsys_id)
    if not lsys:
        raise RRError("Learned system not found", 404)
    looked = 0
    how = ""
    if sid:
        sids, how = [sid], "the system you entered"
    else:
        sids = store.rr_sids_for(lsys["wacn"], lsys["sysid"])
        how = "your saved RadioReference systems"
        if not sids:
            if not zipcode:
                raise RRError("No saved RadioReference system has this WACN and system ID. Enter your zip "
                              "code to search your county and state, or paste the system's RadioReference link.", 400)
            sids, looked = search_near(client, creds, zipcode, lsys["wacn"], lsys["sysid"])
            how = f"{looked} RadioReference system{'s' if looked != 1 else ''} near {zipcode}"
            if not sids:
                return {"best": None, "others": [], "searched": how,
                        "message": f"None of the {how} has WACN {lsys['wacn']:X} / system {lsys['sysid']:X}. "
                                   "It may be listed elsewhere; paste its RadioReference link to compare."}
    sites = store.list_learned_sites(lsys_id)
    tgs = store.learned_talkgroups(lsys_id, include_hidden=True, limit=5000)
    voice = store.learned_voice_freqs(lsys_id)
    reports = [compare(lsys, sites, tgs, voice, fetch(client, creds, s)) for s in sids[:FETCH_LIMIT]]
    reports.sort(key=lambda r: -r["score"])
    best = reports[0]
    best["searched"] = how
    store.set_learned_rr(lsys_id, best)
    return {"best": best, "others": reports[1:], "searched": how, "message": ""}


def import_system(store, client, creds: dict, lsys_id: int, sid: int) -> int:
    """Save the RR system and link the learned system to it."""
    if not store.get_learned_system(lsys_id):
        raise RRError("Learned system not found", 404)
    data = fetch(client, creds, sid)
    if not data["sites"]:
        raise RRError(f"RadioReference returned no sites for system {sid}", 404)
    system_id = store.upsert_rr_system(data)
    store.link_learned_system(lsys_id, system_id)
    return system_id
