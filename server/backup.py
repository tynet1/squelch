"""
Settings backup: everything you set up, in one JSON file.

  squelch.db   saved systems, sites, talkgroups (with your priority/lockout),
               conventional channels, radio unit names, settings, and what
               Squelch learned over the air (learned_* tables)
  lists.json   mute and lockout lists
  analog.json  analog presets and receiver settings
  sdr.json     dongle setup

The call log (calls, transcripts, Claude summaries and incidents) is too big
for this file. The daily run also copies the whole database to
$SQUELCH_DATA_DIR/backups/squelch-db-<date>.sqlite (SQUELCH_DB_BACKUP_KEEP of
them, default 2). To bring one back: stop op25-web, copy it over squelch.db,
start op25-web.

Left out on purpose: rr_account.json (your RadioReference password; sign in
again after a restore), the LAN secret, recordings, and trunk.tsv/op25.json
(rebuilt from the database and sdr.json).

The same file is used for Download, Restore, and the automatic daily copy
in $SQUELCH_DATA_DIR/backups (SQUELCH_BACKUP_KEEP of them, default 14).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from . import analog, lists, op25_config
from .paths import ANALOG_JSON, DATA_DIR, LISTS_FILE, SDR_JSON

log = logging.getLogger("squelch.backup")

FORMAT = 1
# Parents before children, so inserts satisfy the foreign keys.
TABLES = ("systems", "sites", "site_freqs", "talkgroups", "channels", "settings", "units",
          "learned_systems", "learned_sites", "learned_talkgroups", "learned_units", "learn_candidates",
          "ai_talkgroups")
# Added after the first backups were made: a backup without them leaves the
# current rows alone rather than emptying the table.
LATER_TABLES = {"ai_talkgroups"}
# Settings that describe this box's running state rather than your setup:
# a restore keeps their current values. Bringing back an old "ai_since"
# would send every call since then to Claude; the cap and switches are
# whatever you set last.
KEEP_SETTINGS = ("ai_", "transcribe")
MAX_BYTES = 20 * 1024 * 1024

BACKUP_DIR = DATA_DIR / "backups"
try:
    KEEP = max(1, int(os.getenv("SQUELCH_BACKUP_KEEP", "14")))
except ValueError:
    KEEP = 14
NIGHTLY_EVERY = 24 * 3600
try:
    DB_KEEP = max(0, int(os.getenv("SQUELCH_DB_BACKUP_KEEP", "2")))
except ValueError:
    DB_KEEP = 2


class BackupError(ValueError):
    pass


def default_files() -> dict[str, Path]:
    return {"lists.json": LISTS_FILE, "analog.json": ANALOG_JSON, "sdr.json": SDR_JSON}


def export(store, files: Optional[dict[str, Path]] = None) -> dict:
    files = default_files() if files is None else files
    db = store._db
    with store._lock:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        tables = {t: [dict(r) for r in db.execute(f"SELECT * FROM {t}")] for t in TABLES}
    out_files = {}
    for name, path in files.items():
        try:
            out_files[name] = json.loads(path.read_text())
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as e:
            log.warning("backup: skipping unreadable %s: %s", path, e)
    return {
        "squelch_backup": FORMAT,
        "created": datetime.now().astimezone().isoformat(timespec="seconds"),
        "schema_version": version,
        "tables": tables,
        "files": out_files,
    }


def _check(data) -> None:
    if not isinstance(data, dict) or data.get("squelch_backup") != FORMAT:
        raise BackupError("Not a Squelch backup file")
    if not isinstance(data.get("tables"), dict) or not isinstance(data.get("files", {}), dict):
        raise BackupError("Backup file is damaged")
    for t in TABLES:
        rows = data["tables"].get(t, [])
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise BackupError(f"Backup file is damaged ({t})")


def restore(store, data: dict, files: Optional[dict[str, Path]] = None) -> dict:
    """Replace the database contents and config files with the backup's.
    Returns counts of what was restored."""
    files = default_files() if files is None else files
    _check(data)
    db = store._db
    current = db.execute("PRAGMA user_version").fetchone()[0]
    if int(data.get("schema_version") or 0) > current:
        raise BackupError("This backup is from a newer Squelch. Update Squelch first (./update.sh).")

    sdr = data.get("files", {}).get("sdr.json")
    if sdr is not None:
        try:
            sdr = op25_config.normalize_sdr(sdr)
        except op25_config.ConfigError as e:
            raise BackupError(f"sdr.json in the backup is not valid: {e}")
    # Check every file before changing anything: a bad lists.json would stop
    # op25-web from starting.
    for name, check in (("lists.json", lists.check_shape), ("analog.json", analog.check_shape)):
        if name in data.get("files", {}):
            try:
                check(data["files"][name])
            except ValueError as e:
                raise BackupError(f"{name} in the backup is not valid: {e}")

    counts = {}
    with store._lock:
        level = db.isolation_level
        db.isolation_level = None
        try:
            db.execute("BEGIN")
            try:
                kept = [(r["key"], r["value"]) for r in db.execute("SELECT key, value FROM settings")
                        if r["key"].startswith(KEEP_SETTINGS)]
                tables = [t for t in TABLES if t not in LATER_TABLES or t in data["tables"]]
                for t in reversed(tables):
                    db.execute(f"DELETE FROM {t}")
                for t in tables:
                    cols = {r[1] for r in db.execute(f"PRAGMA table_info({t})")}
                    n = 0
                    for row in data["tables"].get(t, []):
                        # An older backup may lack newer columns (defaults fill
                        # them); drop anything this schema doesn't have.
                        keep = {k: v for k, v in row.items() if k in cols}
                        if not keep:
                            continue
                        names = ",".join(keep)
                        marks = ",".join("?" * len(keep))
                        db.execute(f"INSERT INTO {t}({names}) VALUES({marks})", tuple(keep.values()))
                        n += 1
                    counts[t] = n
                db.execute("DELETE FROM settings WHERE key LIKE 'ai\\_%' ESCAPE '\\' OR key='transcribe'")
                db.executemany("INSERT INTO settings(key, value) VALUES(?, ?)", kept)
                db.execute("COMMIT")
            except Exception as e:
                db.execute("ROLLBACK")
                if isinstance(e, BackupError):
                    raise
                raise BackupError(f"Could not restore the database: {e}")
        finally:
            db.isolation_level = level
            store.reload_settings()

    for name, path in files.items():
        if name not in data.get("files", {}):
            continue
        value = sdr if name == "sdr.json" else data["files"][name]
        _write_json(path, value)
        counts[name] = 1
    return counts


def _write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".restore.tmp")
    tmp.write_text(json.dumps(value, indent=2) + "\n")
    os.replace(tmp, path)


# ── Automatic daily copy ──────────────────────────────────────────────────────

def list_backups(directory: Path = None) -> list[Path]:
    directory = BACKUP_DIR if directory is None else directory
    return sorted(directory.glob("squelch-backup-*.json"), reverse=True)


def write_backup(store, directory: Path = None, keep: int = None,
                 files: Optional[dict[str, Path]] = None) -> Path:
    directory = BACKUP_DIR if directory is None else directory
    keep = KEEP if keep is None else keep
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"squelch-backup-{datetime.now():%Y%m%d-%H%M%S}.json"
    _write_json(path, export(store, files))
    for old in list_backups(directory)[keep:]:
        try:
            old.unlink()
        except OSError:
            pass
    return path


def backup_due(directory: Path = None, now: float = None) -> bool:
    backups = list_backups(directory)
    if not backups:
        return True
    now = time.time() if now is None else now
    try:
        return now - backups[0].stat().st_mtime >= NIGHTLY_EVERY
    except OSError:
        return True


def list_db_snapshots(directory: Path = None) -> list[Path]:
    directory = BACKUP_DIR if directory is None else directory
    return sorted(directory.glob("squelch-db-*.sqlite"), reverse=True)


def snapshot_db(store, directory: Path = None, keep: int = None) -> Optional[Path]:
    """A consistent copy of the whole database (VACUUM INTO), made on a
    connection of its own: in WAL mode it reads alongside the server's
    writes without holding the store lock."""
    import sqlite3
    directory = BACKUP_DIR if directory is None else directory
    keep = DB_KEEP if keep is None else keep
    if keep <= 0:
        return None
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"squelch-db-{datetime.now():%Y%m%d-%H%M%S}.sqlite"
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    src = sqlite3.connect(f"file:{store.path}?mode=ro", uri=True, timeout=30)
    try:
        src.execute("VACUUM INTO ?", (str(tmp),))
    finally:
        src.close()
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    for old in list_db_snapshots(directory)[keep:]:
        try:
            old.unlink()
        except OSError:
            pass
    return path


async def daily_loop(store, check_every: float = 3600) -> None:
    """Keep a copy no older than a day. Checked hourly rather than at a fixed
    time, so a go box that is off at night still gets one."""
    while True:
        try:
            if backup_due():
                path = await asyncio.to_thread(write_backup, store)
                log.info("backup: wrote %s", path)
                snap = await asyncio.to_thread(snapshot_db, store)
                if snap:
                    log.info("backup: copied the database to %s", snap)
        except Exception as e:      # never take the server down over a backup
            log.warning("backup: automatic copy failed: %s", e)
        await asyncio.sleep(check_every)
