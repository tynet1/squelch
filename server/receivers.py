"""
Dongle / receiver endpoints for the two-SDR (control + voice) setup.

  GET  /api/sdr         current config/sdr.json, detected RTL-SDR dongles
  PUT  /api/sdr         save config/sdr.json and regenerate config/op25.json
  GET  /api/receivers   live per-receiver status from OP25 multi_rx
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import httpx
from fastapi import APIRouter, HTTPException

from . import op25_config

OP25_URL = os.getenv("OP25_URL", f"http://127.0.0.1:{op25_config.HTTP_PORT}")
USB_SYSFS = Path(os.getenv("SQUELCH_USB_SYSFS", "/sys/bus/usb/devices"))

# Realtek RTL2832U-based dongles (RTL-SDR Blog, NooElec, generic)
RTL_IDS = {("0bda", "2832"), ("0bda", "2838"), ("0bda", "2840")}

router = APIRouter()


def detect_dongles(sysfs: Path = USB_SYSFS) -> list[dict]:
    """List RTL-SDR dongles on USB with their EEPROM serials (no root needed)."""
    found = []
    try:
        entries = sorted(sysfs.iterdir())
    except OSError:
        return found

    def read(p: Path) -> str:
        try:
            return p.read_text().strip()
        except OSError:
            return ""

    for dev in entries:
        ids = (read(dev / "idVendor").lower(), read(dev / "idProduct").lower())
        if ids not in RTL_IDS:
            continue
        found.append({
            "serial": read(dev / "serial"),
            "manufacturer": read(dev / "manufacturer"),
            "product": read(dev / "product"),
            "usb_path": dev.name,
        })
    return found


def regenerate_op25_config() -> str | None:
    """Rewrite config/op25.json. Returns an error string instead of raising."""
    try:
        op25_config.write_op25_config()
        return None
    except op25_config.ConfigError as e:
        return str(e)
    except OSError as e:
        return f"could not write op25.json: {e}"


@router.get("/api/sdr")
async def get_sdr():
    try:
        cfg = op25_config.load_sdr()
    except op25_config.ConfigError as e:
        raise HTTPException(500, f"config/sdr.json is invalid: {e}")
    return {"config": cfg, "detected": detect_dongles()}


@router.put("/api/sdr")
async def put_sdr(body: dict):
    try:
        cfg = op25_config.save_sdr(body)
    except op25_config.ConfigError as e:
        raise HTTPException(400, str(e))
    err = regenerate_op25_config()
    return {"ok": True, "config": cfg, "op25_config_error": err, "restart_required": True}


async def op25_update() -> list | None:
    """Ask multi_rx's http terminal for an update; None if unreachable."""
    async with httpx.AsyncClient() as client:
        try:
            r = await client.post(OP25_URL + "/",
                                  json=[{"command": "update", "arg1": 0, "arg2": 0}],
                                  timeout=2.0)
            data = r.json()
            return data if isinstance(data, list) else None
        except Exception:
            return None


def summarize_receivers(update: list | None, sdr: dict, dongles: list[dict]) -> dict:
    present = {d["serial"] for d in dongles}

    def dongle_state(serial: str) -> bool:
        return (serial in present) if serial else bool(dongles)

    if sdr["mode"] == "dual":
        expected = [("Control", "control", sdr["control"]["serial"]),
                    ("Voice", "voice", sdr["voice"]["serial"])]
    else:
        expected = [("Voice", "both", sdr["control"]["serial"])]

    chan_update, trunk = {}, {}
    for msg in update or []:
        if isinstance(msg, dict) and msg.get("json_type") == "channel_update":
            chan_update = msg
        elif isinstance(msg, dict) and msg.get("json_type") == "trunk_update":
            trunk = msg

    live_by_name = {}
    for rid in chan_update.get("channels", []):
        ch = chan_update.get(str(rid)) or {}
        live_by_name[ch.get("name")] = ch

    receivers = []
    for name, role, serial in expected:
        ch = live_by_name.get(name)
        on_cc = bool(ch) and ch.get("tag") == "Control Channel"
        tgid = ch.get("tgid") if ch else None
        if not ch:
            activity = "offline"
        elif on_cc:
            activity = "control"
        elif tgid:
            activity = "voice"
        else:
            activity = "idle"
        receivers.append({
            "name": name,
            "role": role,
            "serial": serial or "(first dongle)",
            "present": dongle_state(serial),
            "activity": activity,
            "freq": ch.get("freq") if ch else None,
            "tgid": tgid,
            "tag": ch.get("tag") if ch and not on_cc else None,
            "srcaddr": ch.get("srcaddr") if ch else None,
            "encrypted": bool(ch.get("encrypted")) if ch else False,
        })

    system = None
    for key, val in trunk.items():
        if isinstance(val, dict) and val.get("type") == "p25":
            last = val.get("last_tsbk")
            system = {
                "name": val.get("system"),
                "cc_freq": val.get("rxchan"),
                "last_tsbk_age": round(time.time() - last, 1) if last else None,
            }
            break

    return {
        "mode": sdr["mode"],
        "op25_reachable": update is not None,
        "receivers": receivers,
        "system": system,
    }


@router.get("/api/receivers")
async def get_receivers():
    try:
        sdr = op25_config.load_sdr()
    except op25_config.ConfigError as e:
        raise HTTPException(500, f"config/sdr.json is invalid: {e}")
    return summarize_receivers(await op25_update(), sdr, detect_dongles())
