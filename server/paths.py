"""
Where Squelch keeps its files. Every module reads paths from here so that
SQUELCH_CONFIG_DIR moves all of them together (the web UI, the watchdog and
op25.service's config builder must agree on the same sdr.json and trunk.tsv).

  SQUELCH_CONFIG_DIR      trunk.tsv, sdr.json, op25.json, analog.json,
                          lists.json, .analog_active,
                          .radios_released               (default: ./config)
  SQUELCH_DATA_DIR        squelch.db, rr_account.json    (default: CONFIG_DIR)
  SQUELCH_RECORDINGS_DIR  recordings                     (default: ./recordings)
  SQUELCH_LISTS_FILE      mute/lockout lists             (default: CONFIG_DIR/lists.json)
"""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _env_path(name: str, default: Path) -> Path:
    v = os.getenv(name, "").strip()
    return Path(v) if v else default


CONFIG_DIR     = _env_path("SQUELCH_CONFIG_DIR", ROOT / "config")
DATA_DIR       = _env_path("SQUELCH_DATA_DIR", CONFIG_DIR)
RECORDINGS_DIR = _env_path("SQUELCH_RECORDINGS_DIR", ROOT / "recordings")
LISTS_FILE     = _env_path("SQUELCH_LISTS_FILE", CONFIG_DIR / "lists.json")
WEB_DIR        = ROOT / "web"

SDR_JSON       = CONFIG_DIR / "sdr.json"
TRUNK_TSV      = CONFIG_DIR / "trunk.tsv"
OP25_JSON      = CONFIG_DIR / "op25.json"
ANALOG_JSON    = CONFIG_DIR / "analog.json"
# Radio unit names for OP25 (rid_tags_file), written from the units table.
UNITS_TSV      = CONFIG_DIR / "squelch_units.tsv"
# Present only while analog listening has stopped OP25 to borrow its dongle.
ANALOG_MARKER  = CONFIG_DIR / ".analog_active"
# Present only while learn mode has stopped OP25 and holds the dongles.
LEARN_MARKER   = CONFIG_DIR / ".learn_active"
# Present while the radios are released (Status → Radios): OP25 and SDRTrunk
# stay stopped, even across a reboot, so the dongles are free for other use.
RADIOS_MARKER  = CONFIG_DIR / ".radios_released"
# Present when analog listening or learn mode gave the dongles back but OP25
# would not start again: not a manual stop, so the watchdog keeps trying.
HANDBACK_MARKER = CONFIG_DIR / ".op25_handback_failed"
