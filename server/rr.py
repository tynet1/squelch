"""
RadioReference.com SOAP web service client.

Uses the official RR database API, which needs:
  * a RadioReference Premium subscription for the account that signs in, and
  * a developer app key, requested once at https://www.radioreference.com/account/api/apply

Credentials are kept in a local JSON file (chmod 600, git-ignored), never in the repo.
The RR API takes the password on every call, so it has to be stored; the file
is readable only by the user that runs Squelch.

Field names follow the WSDL (see also KR0SIV/OP25_RadioReference_Import, which
uses the same calls). Every field is read defensively because RR omits empty
values.
"""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from typing import Any, Optional

from . import secrets_env

WSDL_VERSION = os.getenv("RR_API_VERSION", "18")
# HTTPS only: every call carries the RR username, password and app key.
WSDL_URL = os.getenv(
    "RR_WSDL_URL",
    f"https://api.radioreference.com/soap2/?wsdl&v={WSDL_VERSION}&s=rpc",
)


def _require_https(url: str, what: str) -> None:
    if not url.lower().startswith("https://"):
        raise RRError(f"Refusing to send RadioReference credentials over plain HTTP ({what}: {url})", 500)


def force_https(url: str) -> str:
    """The WSDL advertises its own endpoint, which may be http://. Upgrade it."""
    if url.lower().startswith("http://"):
        return "https://" + url[len("http://"):]
    return url


class RRError(Exception):
    """An error to show the user. status is the HTTP status to return."""

    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


# ── Credential storage ───────────────────────────────────────────────────────

class CredentialStore:
    def __init__(self, path: Path):
        self.path = path

    def load(self) -> Optional[dict]:
        try:
            data = json.loads(self.path.read_text())
        except (FileNotFoundError, ValueError):
            return None
        if not data.get("username") or not data.get("password"):
            return None
        # An app key in the environment wins over the stored one.
        data["app_key"] = secrets_env.get("RR_APP_KEY") or data.get("app_key", "")
        return data

    def save(self, username: str, password: str, app_key: str, account: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "username": username,
            "password": password,
            "app_key": app_key,
            "account": account,
        }
        # Create with 0600 from the start so the password is never world-readable.
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(payload, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def clear(self) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


# ── Helpers ──────────────────────────────────────────────────────────────────

_SID_RE = re.compile(r"/sid/(\d+)")


def parse_system_id(value: str | int) -> int:
    """Accept a bare RR system id or any radioreference.com URL containing /sid/N."""
    s = str(value).strip()
    if s.isdigit():
        return int(s)
    m = _SID_RE.search(s)
    if m:
        return int(m.group(1))
    raise RRError("Enter a RadioReference system ID or a link like radioreference.com/db/sid/1234", 400)


def _plain(obj: Any) -> Any:
    """Turn zeep objects into plain dicts/lists."""
    try:
        from zeep.helpers import serialize_object
        obj = serialize_object(obj)
    except Exception:
        pass
    if isinstance(obj, dict):
        return {k: _plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_plain(v) for v in obj]
    return obj


def _list(value: Any) -> list:
    """RR wraps arrays inconsistently (None, a single item, or {'item': [...]})."""
    if value is None:
        return []
    if isinstance(value, dict) and set(value.keys()) == {"item"}:
        value = value["item"]
    if isinstance(value, list):
        return value
    return [value]


def _int(v: Any, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _float(v: Any) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _str(v: Any) -> str:
    return "" if v is None else str(v).strip()


# ── Parsing RR responses into the stored-system shape ───────────────────────

def parse_sysids(details: dict) -> list[dict]:
    """Every WACN / system ID pair RR lists for a system (hex strings). A
    system can list several, e.g. after a re-key or for a multi-WACN network."""
    out = []
    for item in _list((details or {}).get("sysid")):
        if isinstance(item, dict):
            pair = {"wacn": _str(item.get("wacn")), "sysid": _str(item.get("sysid"))}
            if pair["sysid"] and pair not in out:
                out.append(pair)
    return out


def trs_refs(data: Any) -> list[dict]:
    """Trunked systems listed anywhere in a getCountyInfo / getStateInfo reply.

    RR nests them (trsList / subcategories / agencies depending on version),
    so walk the whole reply and keep every dict that carries a system id."""
    out: dict[int, dict] = {}

    def walk(v: Any) -> None:
        if isinstance(v, dict):
            sid = _int(v.get("sid"))
            if sid > 0 and sid not in out:
                out[sid] = {"sid": sid, "name": _str(v.get("sName")), "type": _str(v.get("sType"))}
            for child in v.values():
                if isinstance(child, (dict, list, tuple)):
                    walk(child)
        elif isinstance(v, (list, tuple)):
            for child in v:
                walk(child)

    walk(data)
    return list(out.values())


def parse_system(sid: int, details: dict, sites: list, talkgroups: list, cats: list) -> dict:
    """Map raw RR responses to the dict that store.upsert_rr_system() takes."""
    sysids = _list(details.get("sysid"))
    first = sysids[0] if sysids else {}
    wacn = _str(first.get("wacn")) if isinstance(first, dict) else ""
    sysid = _str(first.get("sysid")) if isinstance(first, dict) else ""

    cat_names = {}
    for c in _list(cats):
        if isinstance(c, dict):
            cat_names[_int(c.get("tgCid"))] = _str(c.get("tgCname"))

    out_sites = []
    for s in _list(sites):
        if not isinstance(s, dict):
            continue
        freqs = []
        for f in _list(s.get("siteFreqs")):
            if not isinstance(f, dict):
                continue
            mhz = _float(f.get("freq"))
            if not mhz:
                continue
            freqs.append({
                "freq_mhz": mhz,
                "lcn": _int(f.get("lcn"), None) if f.get("lcn") not in (None, "") else None,
                "use": _str(f.get("use")).lower(),   # 'd' primary CC, 'a' alternate CC, '' voice
            })
        out_sites.append({
            "rr_site_id": _int(s.get("siteId")),
            "site_number": _str(s.get("siteNumber")),
            "rfss": _str(s.get("rfss")),
            "nac": _str(s.get("nac")),
            "description": _str(s.get("siteDescr")),
            "county_id": _int(s.get("siteCtid")) or None,
            "lat": _float(s.get("lat")),
            "lon": _float(s.get("lon")),
            "range_mi": _float(s.get("range")),
            "tdma_cc": 1 if _str(s.get("tdma_cc")) in ("1", "true", "True") else 0,
            "freqs": freqs,
        })

    out_tgs = []
    for t in _list(talkgroups):
        if not isinstance(t, dict):
            continue
        tgid = _int(t.get("tgDec"), -1)
        if tgid < 0:
            continue
        out_tgs.append({
            "tgid": tgid,
            "alpha": _str(t.get("tgAlpha")),
            "description": _str(t.get("tgDescr")),
            "mode": _str(t.get("tgMode")),
            "category": cat_names.get(_int(t.get("tgCid")), ""),
            "encrypted": _int(t.get("enc")),
        })

    return {
        "rr_sid": sid,
        "sysids": parse_sysids(details),
        "name": _str(details.get("sName")) or f"RR system {sid}",
        "system_type": _str(details.get("sType")),
        "flavor": _str(details.get("sFlavor")),
        "location": _str(details.get("sCity")),
        "wacn": wacn,
        "sysid": sysid,
        "sites": out_sites,
        "talkgroups": out_tgs,
    }


# ── SOAP client ──────────────────────────────────────────────────────────────

class RRClient:
    def __init__(self, wsdl_url: str = WSDL_URL):
        _require_https(wsdl_url, "WSDL")
        self.wsdl_url = wsdl_url
        self._client = None
        self._service = None
        self._lock = threading.Lock()

    def _soap(self):
        with self._lock:
            if self._client is None:
                try:
                    from zeep import Client, Settings
                    from zeep.transports import Transport
                except ImportError as e:  # pragma: no cover
                    raise RRError("The zeep package is missing; re-run install.sh", 500) from e
                try:
                    client = Client(
                        self.wsdl_url,
                        transport=Transport(timeout=30, operation_timeout=60),
                        settings=Settings(strict=False),
                    )
                except Exception as e:
                    raise RRError(f"Could not reach the RadioReference API: {e}") from e
                self._service = _https_service(client)
                self._client = client
            return self._client

    def _auth(self, creds: dict):
        if not creds.get("app_key"):
            raise RRError("No RadioReference app key set. Add it in System Setup or set RR_APP_KEY.", 400)
        client = self._soap()
        auth_type = client.get_type("ns0:authInfo")
        return auth_type(
            username=creds["username"],
            password=creds["password"],
            appKey=creds["app_key"],
            version=WSDL_VERSION,
            style="rpc",
        )

    def _call(self, creds: dict, method: str, *args):
        client = self._soap()
        auth = self._auth(creds)
        try:
            result = getattr(self._service, method)(*args, auth)
        except RRError:
            raise
        except Exception as e:
            raise _translate_fault(e) from e
        return _plain(result)

    def get_user(self, creds: dict) -> dict:
        data = self._call(creds, "getUserData") or {}
        return {
            "username": _str(data.get("username")) or creds["username"],
            "sub_expires": _str(data.get("subExpireDate")),
        }

    def fetch_system(self, creds: dict, sid: int) -> dict:
        details = self._call(creds, "getTrsDetails", sid) or {}
        sites = self._call(creds, "getTrsSites", sid)
        tgs = self._call(creds, "getTrsTalkgroups", sid, 0, 0, 0)
        try:
            cats = self._call(creds, "getTrsTalkgroupCats", sid)
        except RRError:
            cats = []
        return parse_system(sid, details, _list(sites), _list(tgs), _list(cats))

    # ── Lookups for checking learned systems (server/rr_match.py) ────────────
    # The WSDL could not be read from the build machine, so these try the
    # spellings RR has used and report a missing call plainly.
    def _call_any(self, creds: dict, methods: tuple, *args):
        self._soap()
        for m in methods:
            try:
                getattr(self._service, m)
            except AttributeError:
                continue
            return self._call(creds, m, *args)
        raise RRError(f"This RadioReference API version has no {methods[0]} call. "
                      "Paste the system's RadioReference link instead.", 501)

    def zip_info(self, creds: dict, zipcode: str) -> dict:
        data = self._call_any(creds, ("getZipcodeInfo", "getZipCodeInfo"), int(zipcode)) or {}
        return {"ctid": _int(data.get("ctid")), "stid": _int(data.get("stid")),
                "city": _str(data.get("city")), "lat": _float(data.get("lat")), "lon": _float(data.get("lon"))}

    def county_systems(self, creds: dict, ctid: int) -> list[dict]:
        return trs_refs(self._call(creds, "getCountyInfo", ctid))

    def state_systems(self, creds: dict, stid: int) -> list[dict]:
        return trs_refs(self._call(creds, "getStateInfo", stid))

    def system_ids(self, creds: dict, sid: int) -> dict:
        """Name and WACN/system IDs of one system: one call, no sites or talkgroups."""
        details = self._call(creds, "getTrsDetails", sid) or {}
        return {"sid": sid, "name": _str(details.get("sName")), "sysids": parse_sysids(details)}


def _translate_fault(e: Exception) -> RRError:
    msg = str(getattr(e, "message", "") or e).strip() or e.__class__.__name__
    low = msg.lower()
    if "password" in low or "username" in low or "login" in low or "authent" in low:
        return RRError(f"RadioReference sign-in failed: {msg}", 401)
    if "premium" in low or "subscri" in low or "expired" in low:
        return RRError(f"RadioReference Premium is required: {msg}", 403)
    if "key" in low:
        return RRError(f"RadioReference rejected the app key: {msg}", 403)
    if "invalid" in low and ("sid" in low or "system" in low):
        return RRError(f"RadioReference has no such system: {msg}", 404)
    return RRError(f"RadioReference error: {msg}")


def _https_service(client):
    """A service proxy bound to the WSDL's endpoint, upgraded to HTTPS.

    zeep's client.service posts to whatever address the WSDL lists, and RR's
    WSDL has listed http:// in the past. Build the proxy ourselves so the
    password can never go out in the clear, whatever the WSDL says.
    """
    for service in client.wsdl.services.values():
        for port in service.ports.values():
            address = port.binding_options.get("address") or ""
            if not address:
                continue
            address = force_https(address)
            _require_https(address, "endpoint")
            return client.create_service(port.binding.name, address)
    raise RRError("The RadioReference WSDL lists no endpoint")
