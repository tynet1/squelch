"""
SDRTrunk for DMR (Capacity Plus) systems, next to OP25.

OP25 keeps following P25. SDRTrunk runs headless as its own service
(squelch-sdrtrunk) on a dongle of its own, follows the DMR systems listed in
config/sdrtrunk.json, and hands every finished call to Squelch with its
built-in Rdio Scanner uploader, pointed at this server:

    SDRTrunk ──(multipart POST, per call: MP3 + talkgroup/radio/frequency)──►
        /api/sdrtrunk/call-upload ──► calls table + call audio (Calls tab)
                                  └─► audio hub (Monitor plays it once P25 is quiet)

Squelch writes SDRTrunk's files before every start (python -m server.sdrtrunk
write, run by the service):
  * <home>/SDRTrunk/playlist/default.xml: one channel per system, an alias per
    talkgroup (plus a catch-all so unlisted talkgroups are uploaded too), and
    one Rdio Scanner stream per system.
  * <home>/SDRTrunk/configuration/tuner_configuration.json: every RTL-SDR
    except SDRTrunk's own is "disabled" there, so SDRTrunk never opens OP25's
    dongles. SDRTrunk names USB tuners by bus and port, not serial, so the
    list is rebuilt from sysfs on every start.

config/sdrtrunk.json:
  enabled     start SDRTrunk (needs a serial)
  serial      RTL-SDR serial SDRTrunk uses (must not be one of OP25's)
  api_key     shared secret for the upload endpoint (made on first load)
  systems     [{name, site, type: "capacity_plus", rr_sid,
                frequencies_mhz: [LCN 1, LCN 2, ...],
                talkgroups: [{tgid, tag}]}]

Settings (squelch.env):
  SQUELCH_SDRTRUNK_DIR     where the SDRTrunk release and its home live (./sdrtrunk)
  SQUELCH_PORT             this server's port, for the upload URL (8888)
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import secrets
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel

from .paths import CONFIG_DIR, ROOT

log = logging.getLogger("squelch.sdrtrunk")

SERVICE      = "squelch-sdrtrunk"
CONFIG_FILE  = CONFIG_DIR / "sdrtrunk.json"
EXAMPLE_FILE = ROOT / "config" / "sdrtrunk.json.example"
BASE_DIR     = Path(os.getenv("SQUELCH_SDRTRUNK_DIR", "").strip() or ROOT / "sdrtrunk")
APP_DIR      = BASE_DIR / "app"            # symlink to the unpacked release (install-sdrtrunk.sh)
HOME_DIR     = BASE_DIR / "home"           # Java user.home: SDRTrunk keeps everything in HOME_DIR/SDRTrunk
LAUNCHER     = APP_DIR / "bin" / "sdr-trunk"
EVENT_LOG_DIR = HOME_DIR / "SDRTrunk" / "event_logs"
JMBE_DIR     = BASE_DIR / "jmbe"           # AMBE codec jar, built on the box by install-sdrtrunk.sh
UPLOAD_PATH  = "/api/sdrtrunk/call-upload"

TYPES = ("capacity_plus",)
TYPE_LABEL = {"capacity_plus": "DMR Capacity Plus"}

# Rdio Scanner replies SDRTrunk looks for (RdioScannerBroadcaster).
TEST_REPLY = "incomplete call data: no talkgroup"
OK_REPLY = "Call imported successfully."

ALIAS_LIST = "Squelch"
DMR_MAX_TG = 16777215
CLIP_MAX_BYTES = 30 * 1024 * 1024          # a 10 minute MP3 is ~5 MB


class ConfigError(ValueError):
    pass


# ── config/sdrtrunk.json ──────────────────────────────────────────────────────

def _clean_serial(s: str) -> str:
    s = str(s or "").strip()
    if any(c in s for c in ",= \t\n\"'<>&"):
        raise ConfigError("serial may not contain commas, '=', quotes, brackets or spaces")
    return s


TG_FLAGS = ("mute", "lockout", "alert")
DEFAULT_PRIORITY = 3


def _normalize_tg(t: dict, tgid: int, system: str = "") -> dict:
    """One DMR talkgroup: its name plus Squelch's own per-talkgroup settings
    (these are this system's alone; the P25 lists in lists.json don't apply)."""
    try:
        prio = int(t.get("priority") or DEFAULT_PRIORITY)
    except (TypeError, ValueError):
        raise ConfigError(f"{system}: talkgroup {tgid} priority must be 1-9")
    if not 1 <= prio <= 9:
        raise ConfigError(f"{system}: talkgroup {tgid} priority must be 1-9")
    out = {"tgid": tgid, "tag": str(t.get("tag") or "").strip()[:60], "priority": prio}
    for f in TG_FLAGS:
        out[f] = bool(t.get(f, False))
    return out


def find_system(cfg: dict, name: str) -> tuple[int, dict]:
    for i, s in enumerate(cfg["systems"]):
        if s["name"] == name:
            return i, s
    raise KeyError(name)


def talkgroup(sys_: dict, tgid: int) -> Optional[dict]:
    return next((t for t in sys_["talkgroups"] if t["tgid"] == tgid), None)


def _normalize_system(raw: dict, n: int) -> dict:
    name = str(raw.get("name") or "").strip()
    if not name:
        raise ConfigError(f"system {n + 1} needs a name")
    kind = str(raw.get("type") or "capacity_plus").strip().lower()
    if kind not in TYPES:
        raise ConfigError(f"{name}: type must be one of {', '.join(TYPES)} (got {kind!r})")
    freqs = []
    for f in raw.get("frequencies_mhz") or []:
        try:
            mhz = float(f)
        except (TypeError, ValueError):
            raise ConfigError(f"{name}: frequency {f!r} is not a number")
        if not 25.0 <= mhz <= 1800.0:
            raise ConfigError(f"{name}: frequency {mhz} MHz is out of range")
        freqs.append(round(mhz, 6))
    if not freqs:
        raise ConfigError(f"{name}: list its repeater frequencies (frequencies_mhz), LCN 1 first")
    if max(freqs) - min(freqs) > 2.2:
        # One RTL-SDR sees about 2.4 MHz; SDRTrunk needs every channel at once.
        raise ConfigError(f"{name}: frequencies span {max(freqs) - min(freqs):.3f} MHz, more than one "
                          "RTL-SDR can cover (2.2 MHz)")
    tgs, seen = [], set()
    for t in raw.get("talkgroups") or []:
        try:
            tgid = int(t.get("tgid"))
        except (TypeError, ValueError, AttributeError):
            raise ConfigError(f"{name}: talkgroup {t!r} needs a numeric tgid")
        if not 1 <= tgid <= DMR_MAX_TG or tgid in seen:
            raise ConfigError(f"{name}: talkgroup {tgid} is out of range or listed twice")
        seen.add(tgid)
        tgs.append(_normalize_tg(t, tgid, name))
    out = {"name": name[:60], "site": str(raw.get("site") or "").strip()[:60], "type": kind,
           "frequencies_mhz": freqs, "talkgroups": tgs}
    if raw.get("rr_sid"):
        try:
            out["rr_sid"] = int(raw["rr_sid"])
        except (TypeError, ValueError):
            raise ConfigError(f"{name}: rr_sid must be a number")
    return out


def normalize(raw: Optional[dict]) -> dict:
    raw = raw or {}
    systems = [_normalize_system(s, i) for i, s in enumerate(raw.get("systems") or [])]
    names = [s["name"] for s in systems]
    if len(set(names)) != len(names):
        raise ConfigError("system names must be different")
    key = str(raw.get("api_key") or "").strip()
    return {
        "enabled": bool(raw.get("enabled", False)),
        "serial": _clean_serial(raw.get("serial", "")),
        "api_key": key if len(key) >= 16 else "",
        "systems": systems,
    }


def load(path: Path = CONFIG_FILE, example: Path = EXAMPLE_FILE) -> dict:
    """config/sdrtrunk.json, created from the example (disabled) on first use,
    with an upload key made and saved if it has none."""
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        try:
            raw = json.loads(example.read_text())
        except (FileNotFoundError, ValueError):
            raw = {}
        raw["enabled"] = False
    except ValueError as e:
        raise ConfigError(f"{path.name} is not valid JSON: {e}")
    cfg = normalize(raw)
    if not cfg["api_key"] or not path.exists():
        cfg["api_key"] = cfg["api_key"] or secrets.token_urlsafe(24)
        save(cfg, path)
    return cfg


_cache: dict = {}


def cached(path: Path = CONFIG_FILE) -> dict:
    """load(), re-read only when the file changed (for twice-a-second callers).
    An unreadable config reads as no systems."""
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        mtime = None
    if _cache.get("mtime") != mtime or "cfg" not in _cache:
        try:
            cfg = load(path)
        except ConfigError:
            cfg = normalize({})
        _cache.update(mtime=mtime, cfg=cfg)
    return _cache["cfg"]


def save(cfg: dict, path: Path = CONFIG_FILE) -> dict:
    cfg = normalize(cfg)
    if not cfg["api_key"]:
        cfg["api_key"] = secrets.token_urlsafe(24)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2) + "\n")
    os.chmod(tmp, 0o600)          # holds the upload key
    tmp.replace(path)
    return cfg


# ── SDRTrunk playlist ─────────────────────────────────────────────────────────

def _hz(mhz: float) -> str:
    return str(int(round(mhz * 1_000_000)))


def stream_name(i: int) -> str:
    return f"Squelch {i + 1}"


def upload_url(port: Optional[int] = None) -> str:
    port = port or int(os.getenv("SQUELCH_PORT", "8888") or 8888)
    return f"http://127.0.0.1:{port}{UPLOAD_PATH}"


def build_playlist(cfg: dict, port: Optional[int] = None) -> str:
    """SDRTrunk playlist (version 4) for every configured system."""
    root = ET.Element("playlist", version="4")
    ET.SubElement(root, "alias_list", name=ALIAS_LIST)

    for i, sys_ in enumerate(cfg["systems"]):
        stream = stream_name(i)
        group = sys_["name"]
        for tg in sys_["talkgroups"]:
            a = ET.SubElement(root, "alias", name=tg["tag"] or f"TG {tg['tgid']}", list=ALIAS_LIST,
                              group=group, color="0")
            ET.SubElement(a, "id", type="talkgroup", value=str(tg["tgid"]), protocol="DMR")
            ET.SubElement(a, "id", type="broadcastChannel", channel=stream)
        # Catch-all, so talkgroups not in the list are uploaded too (SDRTrunk
        # only streams aliased talkgroups; exact matches win over ranges).
        a = ET.SubElement(root, "alias", name=f"{group} (other)", list=ALIAS_LIST, group=group, color="0")
        ET.SubElement(a, "id", type="talkgroupRange", min="1", max=str(DMR_MAX_TG), protocol="DMR")
        ET.SubElement(a, "id", type="broadcastChannel", channel=stream)

    for i, sys_ in enumerate(cfg["systems"]):
        ch = ET.SubElement(root, "channel", system=sys_["name"], site=sys_["site"] or sys_["name"],
                           # Named after the system: its event log files carry this
                           # name, which is how sdrtrunk_live tells systems apart.
                           name=sys_["name"], enabled="true", order=str(i + 1))
        ET.SubElement(ch, "alias_list_name").text = ALIAS_LIST
        # Call event logs: a row per call update, read live by sdrtrunk_live.
        logs = ET.SubElement(ch, "event_log_configuration")
        for kind in ("CALL_EVENT", "TRAFFIC_CALL_EVENT"):
            ET.SubElement(logs, "logger").text = kind
        src = ET.SubElement(ch, "source_configuration", type="sourceConfigTunerMultipleFrequency",
                            source_type="TUNER_MULTIPLE_FREQUENCIES", frequency_rotation_delay="400")
        for mhz in sys_["frequencies_mhz"]:
            ET.SubElement(src, "frequency").text = _hz(mhz)
        dec = ET.SubElement(ch, "decode_configuration", type="decodeConfigDMR",
                            ignore_data_calls="true", ignore_crc="false",
                            use_compressed_talkgroups="false",
                            traffic_channel_pool_size=str(max(2, 2 * len(sys_["frequencies_mhz"]))))
        # Capacity Plus counts each timeslot as a logical channel: LSN 1 and 2
        # are repeater 1, LSN 3 and 4 repeater 2, and so on.
        for n, mhz in enumerate(sys_["frequencies_mhz"]):
            for slot in (1, 2):
                ET.SubElement(dec, "timeslot", lsn=str(2 * n + slot), downlink=_hz(mhz), uplink="0")
        ET.SubElement(ch, "record_configuration")

    for i, sys_ in enumerate(cfg["systems"]):
        ET.SubElement(root, "stream", type="RdioScannerConfiguration", name=stream_name(i),
                      host=upload_url(port), api_key=cfg["api_key"], system_id=str(i + 1),
                      enabled="true", delay="0", maximum_recording_age="600000")
        root[-1].append(_elem("format", "MP3"))

    ET.indent(root)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


def _elem(tag: str, text: str) -> ET.Element:
    e = ET.Element(tag)
    e.text = text
    return e


# ── SDRTrunk tuner list: keep it off OP25's dongles ───────────────────────────

def sdrtrunk_tuner_id(sysname: str) -> Optional[str]:
    """SDRTrunk's id for an RTL-SDR at sysfs device `sysname` ("1-1.2" is bus 1,
    port path 1.2): "RTL-2832 USB Bus:1 Port:1.2"."""
    bus, _, ports = sysname.partition("-")
    if not bus.isdigit() or not ports:
        return None
    return f"RTL-2832 USB Bus:{int(bus)} Port:{ports}"


def tuner_state(existing: Optional[dict], dongles: list, keep_serial: str) -> dict:
    """SDRTrunk's tuner_configuration.json with every RTL-SDR but ours disabled.
    Other settings in the file (gain, PPM that SDRTrunk saved) are kept."""
    state = dict(existing or {})
    others = [d for d in state.get("disabledTuners") or [] if d.get("tunerClass") != "RTL2832"]
    for d in dongles:
        if keep_serial and d.serial == keep_serial:
            continue
        tid = sdrtrunk_tuner_id(d.sysname)
        if tid:
            others.append({"tunerClass": "RTL2832", "id": tid})
    state["disabledTuners"] = others
    state.setdefault("tunerConfigurations", [])
    return state


def write_files(cfg: dict, dongles: list, home: Path = HOME_DIR, port: Optional[int] = None,
                jmbe: Optional[Path] = None) -> list[Path]:
    root = home / "SDRTrunk"
    playlist = root / "playlist" / "default.xml"
    tuners = root / "configuration" / "tuner_configuration.json"
    for p in (playlist, tuners):
        p.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(playlist, build_playlist(cfg, port))
    try:
        existing = json.loads(tuners.read_text())
    except (FileNotFoundError, ValueError):
        existing = None
    _atomic_write(tuners, json.dumps(tuner_state(existing, dongles, cfg["serial"]), indent=2) + "\n")
    return [playlist, tuners] + write_java_prefs(home, jmbe if jmbe is not None else jmbe_library())


# SDRTrunk keeps some settings in Java Preferences, which live under
# <user.home>/.java/.userPrefs/<package path>/prefs.xml.
PREFS_ROOT = Path(".java") / ".userPrefs" / "io" / "github" / "dsheirer"
JMBE_PREFS = PREFS_ROOT / "preference" / "decoder" / "prefs.xml"         # JmbeLibraryPreference
JMBE_KEY = "path.jmbe.library.1.0.0"
VECTOR_PREFS = PREFS_ROOT / "preference" / "calibration" / "prefs.xml"   # VectorCalibrationPreference
CALIBRATION_PREFS = PREFS_ROOT / "vector" / "calibrate" / "prefs.xml"    # Calibration results
_PREFS_HEAD = ('<?xml version="1.0" encoding="UTF-8" standalone="no"?>\n'
               '<!DOCTYPE map SYSTEM "http://java.sun.com/dtd/preferences.dtd">\n')


def jmbe_library(jmbe_dir: Optional[Path] = None) -> Optional[Path]:
    """The newest jmbe-X.Y.Z.jar install-sdrtrunk.sh built, or None."""
    d = jmbe_dir or JMBE_DIR
    jars = sorted(d.glob("jmbe-*.jar")) if d.is_dir() else []
    jars = [j for j in jars if j.stat().st_size > 0]
    return jars[-1].resolve() if jars else None


def read_prefs(path: Path) -> dict:
    try:
        root = ET.fromstring(path.read_text())
    except (FileNotFoundError, ET.ParseError):
        return {}
    return {e.get("key"): e.get("value", "") for e in root.iter("entry") if e.get("key")}


def write_prefs(path: Path, values: dict) -> None:
    """Merge values into a Java prefs.xml, keeping what SDRTrunk stored there."""
    merged = read_prefs(path)
    merged.update(values)
    root = ET.Element("map", MAP_XML_VERSION="1.0")
    for k in sorted(merged):
        ET.SubElement(root, "entry", key=k, value=str(merged[k]))
    ET.indent(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(path, _PREFS_HEAD + ET.tostring(root, encoding="unicode") + "\n")


def write_java_prefs(home: Path, jmbe: Optional[Path]) -> list[Path]:
    """Point SDRTrunk at the JMBE jar, and keep it off the uncalibrated vector
    code: headless SDRTrunk never runs its calibration, and uncalibrated it logs
    "Unrecognized complex mixer implementation: UNCALIBRATED" twice a second.
    The plain (scalar) code is what it falls back to anyway. If someone has
    calibrated by hand, their results and vector setting are left alone."""
    out = []
    if jmbe:
        write_prefs(home / JMBE_PREFS, {JMBE_KEY: str(jmbe)})
        out.append(home / JMBE_PREFS)
    if not read_prefs(home / CALIBRATION_PREFS):
        write_prefs(home / VECTOR_PREFS, {"vector.enabled": "false"})
        out.append(home / VECTOR_PREFS)
    return out


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)


# ── Readiness / warnings ──────────────────────────────────────────────────────

def installed() -> bool:
    return LAUNCHER.exists()


CODEC_MISSING = ("DMR audio codec missing: SDRTrunk can decode but can't make audio, so no "
                 "calls reach Squelch. Run ./update.sh on the box to build it.")
# Worth showing, but SDRTrunk can still start with these.
NON_BLOCKING = ("OP25 is set", "DMR audio codec missing")


def problems(cfg: dict, dongles: list, op25_serials: list[str],
             jmbe: Optional[Path] = None) -> list[str]:
    """Why SDRTrunk can't run (or shouldn't), in plain words. Empty = good to go."""
    out = []
    if not installed():
        out.append("SDRTrunk isn't installed yet. Run ./update.sh on the box.")
    elif (jmbe or jmbe_library()) is None:
        out.append(CODEC_MISSING)
    if not cfg["systems"]:
        out.append("No DMR systems in config/sdrtrunk.json.")
    serial = cfg["serial"]
    if not serial:
        out.append("Pick the dongle SDRTrunk should use.")
    elif serial in op25_serials:
        out.append(f"Dongle {serial} is OP25's. SDRTrunk needs a dongle of its own.")
    elif dongles and not any(d.serial == serial for d in dongles):
        out.append(f"Dongle {serial} isn't plugged in.")
    if "" in op25_serials:
        out.append("OP25 is set to 'first dongle found', so it could grab SDRTrunk's dongle. "
                   "Pick OP25's dongle by serial under Dongle setup.")
    serials = [d.serial for d in dongles if d.serial]
    if len(serials) != len(set(serials)):
        out.append("Two dongles share a serial number; give each its own with rtl_eeprom -s.")
    return out


# ── Call uploads ──────────────────────────────────────────────────────────────

class Ingest:
    """Turns SDRTrunk uploads into Squelch calls (and Monitor audio).

    Per-talkgroup settings come from config/sdrtrunk.json (see _normalize_tg):
      mute / lockout  the call is logged without audio and not played
      alert           on_call gets row["alert"] = True (push notification)
      priority        1-9; a waiting call with a lower number plays first
    Monitor controls act on DMR calls here, since SDRTrunk has no live control:
      hold            only the held talkgroup's calls play (others are still logged)
      skip            cut off the call playing now (AudioHub.skip_clip)
    """

    def __init__(self, store, call_log, hub=None, *,
                 config: Callable[[], dict] = load,
                 on_call: Optional[Callable[[dict], Awaitable[None]]] = None,
                 decode: Optional[Callable[[bytes], Awaitable[Optional[bytes]]]] = None,
                 p25_hold: Callable[[], bool] = lambda: False,
                 on_hold: Optional[Callable[[Optional[dict]], None]] = None):
        """p25_hold() is True while OP25 holds a P25 talkgroup: DMR calls
        then wait in the Calls tab instead of playing."""
        self.store = store
        self.call_log = call_log
        self.hub = hub
        self.config = config
        self.on_call = on_call
        self.decode = decode or decode_mp3
        self.p25_hold = p25_hold
        self.on_hold = on_hold
        self.hold: Optional[dict] = None    # {"system", "tgid", "tag"} while a DMR talkgroup is held
        self.uploads = 0
        self.tests = 0
        self.rejected = 0
        self.last_upload: Optional[float] = None
        self.last_test: Optional[float] = None
        self.last_error: Optional[str] = None

    def status(self) -> dict:
        return {"uploads": self.uploads, "tests": self.tests, "rejected": self.rejected,
                "last_upload": self.last_upload, "last_test": self.last_test,
                "last_error": self.last_error, "hold": self.hold}

    # ── Monitor controls ──────────────────────────────────────────────────────

    def set_hold(self, info: Optional[dict]) -> Optional[dict]:
        """Hold a DMR talkgroup ({system, tgid, tag}) or release (None)."""
        self.hold = ({"system": info.get("system") or "", "tgid": int(info["tgid"]),
                      "tag": info.get("tag") or ""} if info else None)
        if self.hold and self.hub is not None:
            self.hub.drop_clips(self._may_play)
        if self.on_hold:
            try:
                self.on_hold(self.hold)
            except Exception:
                log.exception("sdrtrunk: on_hold")
        return self.hold

    def _may_play(self, info: dict) -> bool:
        h = self.hold
        return not h or (info.get("system") == h["system"] and info.get("tgid") == h["tgid"])

    # ── uploads ───────────────────────────────────────────────────────────────

    async def handle(self, form: dict, audio: Optional[bytes]) -> tuple[int, str]:
        """(HTTP status, reply text) for one Rdio Scanner style upload."""
        cfg = self.config()
        key = str(form.get("key") or "")
        if not cfg["api_key"] or not hmac.compare_digest(key.encode(), cfg["api_key"].encode()):
            self.rejected += 1
            return 401, "Invalid API key"
        try:
            index = int(form.get("system")) - 1
            if index < 0:
                raise IndexError(index)      # system=0 would be [-1], the last one
            sys_ = cfg["systems"][index]
        except (TypeError, ValueError, IndexError):
            self.rejected += 1
            return 417, "Invalid system"
        if form.get("test"):
            self.tests += 1
            self.last_test = time.time()
            return 417, TEST_REPLY       # what a real Rdio Scanner says to a test
        try:
            tgid = int(form.get("talkgroup"))
        except (TypeError, ValueError):
            return 417, TEST_REPLY
        if not audio:
            return 417, "Incomplete call data: no audio"

        started = _num(form.get("dateTime"), float) or time.time()
        src = _num(form.get("source"), int) or None
        freq = _num(form.get("frequency"), int) or None
        tg = talkgroup(sys_, tgid) or {}
        # Our name first: a rename in Squelch applies at once, while SDRTrunk's
        # alias only changes when it restarts.
        tag = tg.get("tag") or str(form.get("talkgroupLabel") or "").strip()
        if tag.endswith(" (other)"):
            tag = ""                     # the catch-all alias, not a real name
        muted, locked = bool(tg.get("mute")), bool(tg.get("lockout"))

        pcm = await self.decode(audio)
        duration = round(len(pcm) / 16000, 1) if pcm else 0.0
        row = {"started": started, "duration": duration, "tgid": tgid, "tag": tag,
               "system": sys_["name"], "src": src, "freq": freq,
               "muted": 1 if (muted or locked) else 0, "emergency": 0}
        if not row["muted"] and self.call_log.save_audio:
            try:
                rel, size = await asyncio.to_thread(self._write, started, tgid, audio)
                row.update(file=rel, size=size)
            except OSError as e:
                self.last_error = f"could not save call audio: {e}"
                log.warning("sdrtrunk: %s", self.last_error)
        row["id"] = await asyncio.to_thread(lambda: self.store.add_call(**row))
        self.uploads += 1
        self.last_upload = time.time()

        info = {"tgid": tgid, "tag": tag, "system": sys_["name"], "src": src, "freq": freq,
                "call_id": row["id"], "priority": tg.get("priority") or DEFAULT_PRIORITY}
        if (pcm and not row["muted"] and self.hub is not None and self._may_play(info)
                and not (self.hold is None and self.p25_hold())):
            self.hub.play_clip(pcm, info)
        if self.on_call:
            try:
                await self.on_call({**row, "alert": bool(tg.get("alert")) and not row["muted"]})
            except Exception:
                log.exception("sdrtrunk: on_call")
        return 200, OK_REPLY

    def _write(self, started: float, tgid: int, audio: bytes) -> tuple[str, int]:
        t = datetime.fromtimestamp(started)
        day = t.strftime("%Y-%m-%d")
        name = f"{t:%H%M%S}_dmr_tg{tgid}_{secrets.token_hex(3)}.mp3"
        folder = self.call_log.dir / day
        folder.mkdir(parents=True, exist_ok=True)
        if self.call_log.disk_free(folder) < self.call_log.min_free:
            raise OSError("disk nearly full")
        (folder / name).write_bytes(audio)
        return f"{day}/{name}", len(audio)


def _num(v, kind):
    try:
        return kind(float(v)) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


async def decode_mp3(audio: bytes, timeout: float = 30.0) -> Optional[bytes]:
    """MP3 (or any audio ffmpeg reads) -> s16le 8 kHz mono, the audio hub's format."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
            "-f", "s16le", "-ar", "8000", "-ac", "1", "pipe:1",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(audio), timeout)
    except (OSError, asyncio.TimeoutError) as e:
        log.warning("sdrtrunk: could not decode call audio: %s", e)
        return None
    return out if proc.returncode == 0 and out else None


# ── Service control ───────────────────────────────────────────────────────────

def service_state() -> str:
    try:
        r = subprocess.run(["systemctl", "is-active", SERVICE], capture_output=True, text=True, timeout=3)
        return r.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def systemctl(action: str) -> tuple[bool, str]:
    try:
        r = subprocess.run(["sudo", "-n", "systemctl", action, SERVICE],
                           capture_output=True, text=True, timeout=20)
        return r.returncode == 0, r.stderr.strip()
    except Exception as e:
        return False, str(e)


# ── HTTP API ──────────────────────────────────────────────────────────────────

router = APIRouter()
ingest: Optional[Ingest] = None            # set by main.py
live = None                                # sdrtrunk_live.LiveCalls, set by main.py


def _dongles() -> list:
    from .watchdog import find_rtl_dongles
    return find_rtl_dongles()


def _op25_serials() -> list[str]:
    from . import op25_config
    try:
        return op25_config.owned_serials()
    except Exception:
        return []


def _public(cfg: dict) -> dict:
    return {k: v for k, v in cfg.items() if k != "api_key"}


@router.get("/api/sdrtrunk")
async def get_sdrtrunk():
    try:
        cfg = await asyncio.to_thread(load)
        error = None
    except ConfigError as e:
        cfg, error = normalize({}), str(e)
    dongles = await asyncio.to_thread(_dongles)
    op25 = await asyncio.to_thread(_op25_serials)
    return {
        "config": _public(cfg),
        "config_error": error,
        "installed": installed(),
        "codec": bool(jmbe_library()),
        "service": await asyncio.to_thread(service_state),
        "problems": ([error] if error else []) + problems(cfg, dongles, op25),
        "dongles": [{"serial": d.serial, "usb": d.sysname,
                     "owner": "op25" if d.serial in op25 else ("sdrtrunk" if d.serial == cfg["serial"] else "")}
                    for d in dongles],
        "ingest": ingest.status() if ingest else None,
        "live": live.status() if live else None,
    }


class SdrtrunkUpdate(BaseModel):
    enabled: bool
    serial: str = ""


@router.put("/api/sdrtrunk")
async def put_sdrtrunk(body: SdrtrunkUpdate):
    try:
        cfg = await asyncio.to_thread(load)
        cfg.update(enabled=body.enabled, serial=body.serial)
        cfg = normalize(cfg)
    except ConfigError as e:
        raise HTTPException(400, str(e))
    dongles = await asyncio.to_thread(_dongles)
    op25 = await asyncio.to_thread(_op25_serials)
    if cfg["enabled"]:
        blocking = problems(cfg, dongles, op25)
        # OP25 on "first dongle" is a warning, not a blocker: SDRTrunk starts after OP25.
        blocking = [p for p in blocking if not p.startswith(NON_BLOCKING)]
        if blocking:
            raise HTTPException(400, blocking[0])
    await asyncio.to_thread(save, cfg)
    from .paths import RADIOS_MARKER
    if RADIOS_MARKER.exists():
        # Saved; it starts when the radios are turned back on.
        return {"ok": True, "output": "", "service": await asyncio.to_thread(service_state),
                "released": True}
    ok, out = await asyncio.to_thread(systemctl, "restart" if cfg["enabled"] else "stop")
    return {"ok": ok, "output": out, "service": await asyncio.to_thread(service_state)}


# ── DMR systems and talkgroups (Groups tab, RadioReference import) ───────────

import threading
_cfg_lock = threading.Lock()      # read-modify-write of sdrtrunk.json


def update_config(fn: Callable[[dict], None]) -> dict:
    """Load sdrtrunk.json, let fn change it, validate and save it."""
    with _cfg_lock:
        cfg = load()
        fn(cfg)
        return save(cfg)


def set_talkgroup(system: str, tgid: int, changes: dict) -> dict:
    """Change (or add, for a talkgroup only heard so far) one DMR talkgroup."""
    out = {}

    def apply(cfg):
        _, sys_ = find_system(cfg, system)
        tg = talkgroup(sys_, tgid)
        if tg is None:
            tg = {"tgid": tgid, "tag": ""}
            sys_["talkgroups"].append(tg)
        tg.update({k: v for k, v in changes.items() if v is not None})
        out["tg"] = tg
    cfg = update_config(apply)
    return talkgroup(find_system(cfg, system)[1], tgid)


def system_from_rr(data: dict) -> dict:
    """A DMR system for sdrtrunk.json from RadioReference (rr.parse_system):
    the first site's repeaters in LCN order, and its clear talkgroups."""
    kind = f"{data.get('system_type', '')} {data.get('flavor', '')}".lower()
    if "project 25" in kind or "p25" in kind:
        raise ConfigError(f"{data.get('name')} is a P25 system: import it under ⚙ → Import trunked system")
    site = next((x for x in data.get("sites") or [] if x.get("freqs")), None)
    if not site:
        raise ConfigError(f"{data.get('name')}: RadioReference lists no frequencies for it")
    freqs = sorted(site["freqs"], key=lambda f: (f.get("lcn") is None, f.get("lcn") or 0, f["freq_mhz"]))
    tgs, seen = [], set()
    for t in data.get("talkgroups") or []:
        if t.get("encrypted") or t["tgid"] in seen or not 1 <= t["tgid"] <= DMR_MAX_TG:
            continue
        seen.add(t["tgid"])
        tgs.append({"tgid": t["tgid"], "tag": (t.get("alpha") or t.get("description") or "")[:60]})
    return _normalize_system({
        "name": data.get("name") or f"RR system {data.get('rr_sid')}",
        "site": site.get("description") or "",
        "type": "capacity_plus",
        "rr_sid": data.get("rr_sid"),
        "frequencies_mhz": [f["freq_mhz"] for f in freqs],
        "talkgroups": tgs,
    }, 0)


def add_system(new: dict) -> dict:
    """Add or replace (same name or same RR id) a DMR system. Squelch's own
    talkgroup settings (names, mute, lockout, alert, priority) are kept."""
    def apply(cfg):
        old = next((x for x in cfg["systems"] if x["name"] == new["name"]
                    or (new.get("rr_sid") and x.get("rr_sid") == new.get("rr_sid"))), None)
        if old:
            mine = {t["tgid"]: t for t in old["talkgroups"]}
            for t in new["talkgroups"]:
                if t["tgid"] in mine:
                    t.update({k: v for k, v in mine.pop(t["tgid"]).items() if k != "tag" or v})
            new["talkgroups"] += list(mine.values())      # heard / added by hand
            cfg["systems"][cfg["systems"].index(old)] = new
        else:
            cfg["systems"].append(new)
    return update_config(apply)


def remove_system(name: str) -> dict:
    def apply(cfg):
        i, _ = find_system(cfg, name)
        del cfg["systems"][i]
    return update_config(apply)


async def restart_if_running() -> Optional[str]:
    """SDRTrunk reads its playlist only at start: restart it after a system
    change. Returns a note for the UI."""
    from .paths import RADIOS_MARKER
    cfg = await asyncio.to_thread(load)
    if RADIOS_MARKER.exists() or not cfg["enabled"]:
        return "Saved. SDRTrunk uses it when it next starts."
    ok, out = await asyncio.to_thread(systemctl, "restart")
    return "Saved. SDRTrunk is restarting (about 20 seconds)." if ok else f"Saved, but restart failed: {out}"


def _heard(system: str) -> list[dict]:
    store = ingest.store if ingest else None
    try:
        return store.call_talkgroups(system) if store is not None else []
    except Exception:
        return []


@router.get("/api/sdrtrunk/talkgroups")
async def get_dmr_talkgroups(system: str):
    """A DMR system's talkgroups with Squelch's settings, plus the ones heard
    on it that aren't in the list yet (listed: false)."""
    try:
        cfg = await asyncio.to_thread(load)
        _, sys_ = find_system(cfg, system)
    except ConfigError as e:
        raise HTTPException(400, str(e))
    except KeyError:
        raise HTTPException(404, "No such DMR system")
    heard = {h["tgid"]: h for h in await asyncio.to_thread(_heard, system)}
    out = []
    for t in sys_["talkgroups"]:
        h = heard.pop(t["tgid"], {})
        out.append({**t, "listed": True, "calls": h.get("calls", 0), "last": h.get("last")})
    for tgid, h in heard.items():
        out.append({**_normalize_tg({}, tgid, system), "tag": h.get("tag") or "", "listed": False,
                    "calls": h.get("calls", 0), "last": h.get("last")})
    hold = ingest.hold if ingest else None
    return {"system": sys_["name"], "site": sys_["site"], "rr_sid": sys_.get("rr_sid"),
            "frequencies_mhz": sys_["frequencies_mhz"], "talkgroups": out,
            "hold": hold if hold and hold["system"] == sys_["name"] else None}


class DmrTalkgroupChange(BaseModel):
    tag: Optional[str] = None
    priority: Optional[int] = None
    mute: Optional[bool] = None
    lockout: Optional[bool] = None
    alert: Optional[bool] = None


@router.patch("/api/sdrtrunk/talkgroups/{tgid}")
async def patch_dmr_talkgroup(tgid: int, system: str, body: DmrTalkgroupChange):
    changes = body.model_dump()
    try:
        tg = await asyncio.to_thread(set_talkgroup, system, tgid, changes)
    except ConfigError as e:
        raise HTTPException(400, str(e))
    except KeyError:
        raise HTTPException(404, "No such DMR system")
    if ingest and (tg["lockout"] or tg["mute"]):
        clip = ingest.hub.clip_now if ingest.hub is not None else None
        if clip and clip.get("system") == system and clip.get("tgid") == tgid:
            ingest.hub.skip_clip()            # it's on now: stop it
        if ingest.hub is not None:
            ingest.hub.drop_clips(lambda i: not (i.get("system") == system and i.get("tgid") == tgid))
    return tg


@router.delete("/api/sdrtrunk/systems/{name}")
async def delete_dmr_system(name: str):
    try:
        await asyncio.to_thread(remove_system, name)
    except KeyError:
        raise HTTPException(404, "No such DMR system")
    return {"ok": True, "note": await restart_if_running()}


@router.post(UPLOAD_PATH)
async def call_upload(request: Request):
    if ingest is None:
        return PlainTextResponse("Squelch is not taking DMR calls", status_code=503)
    if int(request.headers.get("content-length") or 0) > CLIP_MAX_BYTES:
        return PlainTextResponse("Call too large", status_code=413)
    try:
        form = await request.form(max_part_size=CLIP_MAX_BYTES)
    except Exception as e:
        return PlainTextResponse(f"Bad upload: {e}", status_code=400)
    fields, audio = {}, None
    for k, v in form.multi_items():
        if hasattr(v, "read"):
            if k == "audio":
                audio = await v.read()
        else:
            fields[k] = v
    try:
        status, text = await ingest.handle(fields, audio)
    except Exception as e:
        log.exception("sdrtrunk upload")
        ingest.last_error = str(e)
        return PlainTextResponse(f"Squelch error: {e}", status_code=500)
    return PlainTextResponse(text, status_code=status)


# ── CLI (squelch-sdrtrunk.service) ────────────────────────────────────────────

def main(argv: list[str]) -> int:
    """write: build SDRTrunk's playlist and tuner list. check: exit 0 only if
    SDRTrunk should run (the service's ExecCondition)."""
    cmd = argv[1] if len(argv) > 1 else "write"
    try:
        cfg = load()
    except ConfigError as e:
        print(f"sdrtrunk.json: {e}", file=sys.stderr)
        return 1 if cmd == "check" else 2
    if cmd == "check":
        from .paths import RADIOS_MARKER
        if RADIOS_MARKER.exists():
            print("Radios are released (Status → Radios); not starting.", file=sys.stderr)
            return 1
        if not cfg["enabled"]:
            print("SDRTrunk is turned off (Status → SDRTrunk).", file=sys.stderr)
            return 1
        blocking = [p for p in problems(cfg, _dongles(), _op25_serials()) if not p.startswith(NON_BLOCKING)]
        if blocking:
            print("Not starting SDRTrunk: " + " ".join(blocking), file=sys.stderr)
            return 1
        return 0
    if cmd == "write":
        for p in write_files(cfg, _dongles()):
            print(f"wrote {p}")
        return 0
    print("usage: python -m server.sdrtrunk [write|check]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
