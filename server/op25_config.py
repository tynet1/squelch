"""
Build the boatbod OP25 multi_rx.py config (config/op25.json) from Squelch's
own settings:

  config/trunk.tsv  - the P25 system (written by the web UI's System Setup)
  config/sdr.json   - which RTL-SDR dongle(s) OP25 uses and in what roles

Modes
  single  one dongle does everything (upstream OP25 behaviour: it sits on the
          control channel and hops away to voice, missing grants meanwhile)
  dual    the "control" dongle is pinned to the control channel and the
          "voice" dongle follows voice grants (see op25_ext/squelch_tk_p25.py)

Run as a script (op25.service ExecStartPre does this):
  python -m server.op25_config            # writes config/op25.json
  python -m server.op25_config --print    # prints it instead
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from pathlib import Path

from .paths import CONFIG_DIR, OP25_JSON, ROOT, SDR_JSON, TRUNK_TSV, UNITS_TSV  # noqa: F401

BLACKLIST_TSV = "squelch_blacklist.tsv"   # Squelch's lockouts, written by main.py



def env_port(name: str, default: int) -> int:
    """A port number from the environment (squelch.env), or the default."""
    try:
        port = int(os.getenv(name, "") or default)
    except ValueError:
        return default
    return port if 0 < port < 65536 else default


# Both are settable in squelch.env, for boxes where something else already
# holds the default (binding 127.0.0.1:N fails if anything holds 0.0.0.0:N).
HTTP_PORT   = env_port("SQUELCH_OP25_HTTP_PORT", 8080)     # OP25 http terminal (Squelch's server talks to this)
AUDIO_PORT  = env_port("SQUELCH_OP25_AUDIO_PORT", 23456)   # OP25 voice audio out (UDP, s16le 8 kHz)

DEFAULT_DEVICE = {"serial": "", "gain": "LNA:39", "ppm": 0.0}
DEFAULT_SDR = {
    "mode": "single",
    "sample_rate": 1000000,
    "control": dict(DEFAULT_DEVICE),
    "voice": dict(DEFAULT_DEVICE),
}

MODES = ("single", "dual")


class ConfigError(ValueError):
    pass


# ── sdr.json ──────────────────────────────────────────────────────────────────

def normalize_sdr(raw: dict | None) -> dict:
    raw = raw or {}
    out = {
        "mode": str(raw.get("mode", DEFAULT_SDR["mode"])).lower(),
        "sample_rate": int(raw.get("sample_rate", DEFAULT_SDR["sample_rate"])),
    }
    if out["mode"] not in MODES:
        raise ConfigError(f"mode must be one of {MODES}")
    if not 225001 <= out["sample_rate"] <= 3200000:
        raise ConfigError("sample_rate must be a valid RTL-SDR rate (e.g. 1000000 or 2400000)")
    for role in ("control", "voice"):
        d = dict(DEFAULT_DEVICE)
        d.update({k: v for k, v in (raw.get(role) or {}).items() if k in DEFAULT_DEVICE})
        d["serial"] = _clean_serial(str(d["serial"]))
        d["gain"] = str(d["gain"]).strip() or DEFAULT_DEVICE["gain"]
        try:
            d["ppm"] = float(d["ppm"])
        except (TypeError, ValueError):
            raise ConfigError(f"{role}.ppm must be a number")
        out[role] = d
    if out["mode"] == "dual":
        if out["control"]["serial"] == out["voice"]["serial"]:
            raise ConfigError("dual mode needs two different dongle serials "
                              "(set them with rtl_eeprom -s if both are the same)")
    return out


def _clean_serial(s: str) -> str:
    s = s.strip()
    # osmosdr device args are comma separated key=value; keep serials simple
    if any(c in s for c in ",= \t\n\"'"):
        raise ConfigError("serial may not contain commas, '=', quotes or spaces")
    return s


def load_sdr(path: Path = SDR_JSON) -> dict:
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        raw = None
    return normalize_sdr(raw)


def save_sdr(cfg: dict, path: Path = SDR_JSON) -> dict:
    cfg = normalize_sdr(cfg)
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(cfg, indent=2) + "\n")
    return cfg


def owned_serials(path: Path = SDR_JSON) -> list[str]:
    """Serials OP25 holds open. "" means the first dongle (rtl=0)."""
    cfg = load_sdr(path)
    serials = [cfg["control"]["serial"]]
    if cfg["mode"] == "dual":
        serials.append(cfg["voice"]["serial"])
    return serials


# ── trunk.tsv ─────────────────────────────────────────────────────────────────

def load_trunk(path: Path = TRUNK_TSV) -> dict:
    """Read the first system row of an OP25 trunk.tsv.

    Accepts both the quoted boatbod format Squelch writes from its saved
    systems ("Sysname", "Modulation", "TGID Tags File", ...) and the older
    unquoted one ("Sys Name", "WACN", "SYSID", ...).
    """
    try:
        text = path.read_text()
    except FileNotFoundError:
        raise ConfigError(f"{path} not found; pick a system in the web UI first")
    rows = [r for r in csv.reader(text.splitlines(), delimiter="\t", quotechar='"')
            if any(c.strip() for c in r)]
    if len(rows) < 2:
        raise ConfigError(f"{path} has no system row")
    hdr = [h.strip().lower() for h in rows[0]]
    row = rows[1] + [""] * max(0, len(hdr) - len(rows[1]))

    def get(*names, default=""):
        for n in names:
            if n in hdr and row[hdr.index(n)].strip():
                return row[hdr.index(n)].strip()
        return default

    def config_file(name: str) -> str:
        # multi_rx runs from the OP25 apps dir, so make side files absolute
        if not name:
            return ""
        p = Path(name)
        return str(p if p.is_absolute() else path.parent / p)

    ccs = [f.strip() for f in get("control channel list").split(",") if f.strip()]
    if not ccs:
        raise ConfigError("trunk.tsv has no control channels")
    modulation = get("modulation", default="cqpsk").lower()
    return {
        "name": get("sysname", "sys name", default="P25 System"),
        "control_channels": ccs,
        "nac": get("nac", default="0"),
        "wacn": get("wacn", default="0"),
        "sysid": get("sysid", default="0"),
        "modulation": modulation if modulation in ("cqpsk", "c4fm") else "cqpsk",
        "tgid_tags_file": config_file(get("tgid tags file")),
        "whitelist": config_file(get("whitelist")),
        # Squelch's Lockout list lives in squelch_blacklist.tsv; use it when
        # trunk.tsv names no blacklist of its own (manual setups, or a
        # trunk.tsv written before every system named it).
        "blacklist": config_file(get("blacklist")) or (
            str((path.parent / BLACKLIST_TSV).resolve())
            if (path.parent / BLACKLIST_TSV).exists() else ""),
        # Unit names Squelch keeps (⚙ unit names), next to trunk.tsv.
        "rid_tags_file": str((path.parent / UNITS_TSV.name).resolve())
                         if (path.parent / UNITS_TSV.name).exists() else "",
    }


# ── op25.json ─────────────────────────────────────────────────────────────────

def _device(name: str, dev: dict, rate: int) -> dict:
    serial = dev["serial"]
    return {
        "name": name,
        "args": f"rtl={serial}" if serial else "rtl=0",
        "gains": dev["gain"],
        "ppm": dev["ppm"],
        "rate": rate,
        "offset": 0,
        "usable_bw_pct": 0.85,
        "tunable": True,
    }


def _channel(name: str, device: str, sysname: str, role: str | None,
             modulation: str = "cqpsk") -> dict:
    ch = {
        "name": name,
        "device": device,
        "trunking_sysname": sysname,
        "demod_type": "fsk4" if modulation == "c4fm" else "cqpsk",
        "destination": f"udp://127.0.0.1:{AUDIO_PORT}",
        "meta_stream_name": "",
        "excess_bw": 0.2,
        "filter_type": "rc",
        "if_rate": 24000,
        "plot": "",
        "symbol_rate": 4800,
        "enable_analog": "off",
        "whitelist": "",
        "blacklist": "",
        "crypt_keys": "",
    }
    if role:
        ch["squelch_role"] = role
    return ch


def _as_literal(v: str) -> str:
    """tk_p25 parses nac/wacn/sysid with ast.literal_eval: keep 0x.. or decimal."""
    v = (v or "0").strip()
    try:
        int(v, 16) if v.lower().startswith("0x") else int(v, 10)
    except ValueError:
        return "0"
    return v


def build_op25_config(system: dict, sdr: dict) -> dict:
    sysname = system["name"].strip() or "P25 System"
    rate = sdr["sample_rate"]
    mod = system.get("modulation", "cqpsk")

    if sdr["mode"] == "dual":
        devices = [_device("sdr_control", sdr["control"], rate),
                   _device("sdr_voice", sdr["voice"], rate)]
        # Order matters: the control channel must be receiver 0 so that it is
        # the first idle receiver when OP25 assigns the control channel.
        channels = [_channel("Control", "sdr_control", sysname, "control", mod),
                    _channel("Voice", "sdr_voice", sysname, "voice", mod)]
    else:
        devices = [_device("sdr0", sdr["control"], rate)]
        channels = [_channel("Voice", "sdr0", sysname, None, mod)]

    chan = {
        "sysname": sysname,
        "control_channel_list": ",".join(system["control_channels"]),
        "nac": _as_literal(system.get("nac", "0")),
        "wacn": _as_literal(system.get("wacn", "0")),
        "sysid": _as_literal(system.get("sysid", "0")),
        "whitelist": system.get("whitelist", ""),
        "blacklist": system.get("blacklist", ""),
        "tgid_tags_file": system.get("tgid_tags_file", ""),
        "rid_tags_file": system.get("rid_tags_file", ""),
        "crypt_behavior": 2,
    }

    return {
        "channels": channels,
        "devices": devices,
        "trunking": {"module": "squelch_tk_p25.py", "chans": [chan]},
        "audio": {"module": "", "instances": []},   # Squelch reads the UDP audio itself
        "terminal": {
            "module": "terminal.py",
            "terminal_type": f"http:127.0.0.1:{HTTP_PORT}",
            "http_plot_interval": 1.0,
            "http_plot_directory": "../www/images",
        },
    }


def write_op25_config(out: Path = OP25_JSON) -> dict:
    cfg = build_op25_config(load_trunk(), load_sdr())
    tmp = out.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=2) + "\n")
    tmp.replace(out)
    return cfg


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--print", action="store_true", help="print instead of writing config/op25.json")
    args = ap.parse_args(argv)
    try:
        if args.print:
            print(json.dumps(build_op25_config(load_trunk(), load_sdr()), indent=2))
        else:
            cfg = write_op25_config()
            names = ", ".join(f"{c['name']}→{c['device']}" for c in cfg["channels"])
            print(f"wrote {OP25_JSON} ({names})")
    except ConfigError as e:
        print(f"op25_config: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
