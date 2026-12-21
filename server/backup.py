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
again after a restore), the LAN secret, the ntfy access token (a restore
keeps this box's), recordings, and trunk.tsv/op25.json
(rebuilt from the database and sdr.json).

The same file is used for Download, Restore, and the automatic daily copy
in $SQUELCH_DATA_DIR/backups (SQUELCH_BACKUP_KEEP of them, default 14).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import threading
import time
import uuid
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
# current rows alone rather than emptying the table. Every other table was in
# the very first backups, so a file missing one of them is damaged, not old.
LATER_TABLES = {"units", "learned_systems", "learned_sites", "learned_talkgroups",
                "learned_units", "learn_candidates", "ai_talkgroups"}
REQUIRED_TABLES = tuple(t for t in TABLES if t not in LATER_TABLES)
# Settings that describe this box's running state rather than your setup:
# a restore keeps their current values. Bringing back an old "ai_since"
# would send every call since then to Claude; the cap and switches are
# whatever you set last.
KEEP_SETTINGS = ("ai_", "transcribe")
# Secrets saved from the UI. Left out of every backup file (a backup is
# meant to be carried around), and a restore keeps this box's own.
SECRET_SETTINGS = ("alerts_token",)


def _kept_setting(key: str) -> bool:
    return key.startswith(KEEP_SETTINGS) or key in SECRET_SETTINGS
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


# One restore at a time: two at once would interleave their file swaps.
_restore_lock = threading.Lock()
# A restore in progress writes this journal next to squelch.db, and a
# settings row with the same token inside its database transaction. After a
# crash, recover_restore() reads both: token committed -> the new files stay;
# not committed -> the files that were already swapped are put back.
JOURNAL_NAME = ".restore-journal.json"
JOURNAL_KEY = "restore_journal"


def _journal_path(store) -> Path:
    return Path(store.path).parent / JOURNAL_NAME


def default_files() -> dict[str, Path]:
    return {"lists.json": LISTS_FILE, "analog.json": ANALOG_JSON, "sdr.json": SDR_JSON}


def export(store, files: Optional[dict[str, Path]] = None) -> dict:
    files = default_files() if files is None else files
    db = store._db
    with store._lock:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        tables = {t: [dict(r) for r in db.execute(f"SELECT * FROM {t}")] for t in TABLES}
    tables["settings"] = [r for r in tables["settings"]
                          if r["key"] != JOURNAL_KEY and r["key"] not in SECRET_SETTINGS]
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
    missing = [t for t in REQUIRED_TABLES if t not in data["tables"]]
    if missing:
        raise BackupError(f"Backup file is incomplete (no {', '.join(missing)})")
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

    new_files = {}
    for name, path in files.items():
        if name in data.get("files", {}):
            new_files[Path(path)] = sdr if name == "sdr.json" else data["files"][name]

    with _restore_lock:
        recover_restore(store)
        counts = _restore_locked(store, data, new_files)
    for name in files:
        if name in data.get("files", {}):
            counts[name] = 1
    return counts


def _restore_locked(store, data: dict, new_files: dict[Path, object]) -> dict:
    db = store._db
    journal = _journal_path(store)
    token = uuid.uuid4().hex
    # 1. Stage: the new contents in .restore.tmp files, and a rollback copy
    #    of each file being replaced, before anything live changes.
    entries = []
    try:
        for path, value in new_files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".restore.tmp")
            _write_synced(tmp, json.dumps(value, indent=2) + "\n")
            orig = None
            if path.exists():
                orig = path.with_name(path.name + ".restore.orig")
                shutil.copy2(path, orig)
            entries.append({"path": str(path), "tmp": str(tmp), "orig": str(orig) if orig else None})
        _write_synced(journal, json.dumps({"token": token, "files": entries}))
    except OSError as e:
        _discard(entries, journal)
        raise BackupError(f"Could not prepare the restore: {e}")

    # 2. Database changes, then the file swaps, then one COMMIT. Any failure
    #    before the COMMIT returns: database rolled back, files put back.
    counts = {}
    with store._lock:
        level = db.isolation_level
        db.isolation_level = None
        try:
            db.execute("BEGIN")
            try:
                kept = [(r["key"], r["value"]) for r in db.execute("SELECT key, value FROM settings")
                        if _kept_setting(r["key"])]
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
                        if not keep or (t == "settings" and keep.get("key") == JOURNAL_KEY):
                            continue
                        names = ",".join(keep)
                        marks = ",".join("?" * len(keep))
                        db.execute(f"INSERT INTO {t}({names}) VALUES({marks})", tuple(keep.values()))
                        n += 1
                    counts[t] = n
                # This box's own values win over whatever an (older) backup had.
                db.executemany("DELETE FROM settings WHERE key=?",
                               [(r[0],) for r in db.execute("SELECT key FROM settings").fetchall()
                                if _kept_setting(r[0])])
                db.executemany("INSERT INTO settings(key, value) VALUES(?, ?)", kept)
                db.execute("INSERT INTO settings(key, value) VALUES(?, ?)", (JOURNAL_KEY, token))
                for e in entries:
                    os.replace(e["tmp"], e["path"])
                    e["swapped"] = True
                db.execute("COMMIT")
            except Exception as e:
                try:
                    db.execute("ROLLBACK")
                except Exception:
                    pass
                if _put_back(entries):
                    _discard(entries, journal)
                # else: the journal stays, and the next start puts them back.
                if isinstance(e, BackupError):
                    raise
                raise BackupError(f"Could not restore: {e}")
            # 3. Committed: everything is in place. Tidy up, journal first:
            #    a mark with no journal is harmless, a journal with no mark
            #    would mean "roll the files back".
            _discard(entries, journal)
            try:
                db.execute("DELETE FROM settings WHERE key=?", (JOURNAL_KEY,))
            except Exception as e:
                log.warning("restore: could not clear the journal mark: %s", e)
        finally:
            db.isolation_level = level
            store.reload_settings()
    return counts


def recover_restore(store) -> Optional[str]:
    """Finish a restore that was cut short by a crash or power loss. Returns
    "kept" (it had committed), "rolled back", or None (nothing to do)."""
    journal = _journal_path(store)
    try:
        info = json.loads(journal.read_text())
    except FileNotFoundError:
        if store.get_setting(JOURNAL_KEY) is not None:     # left from a finished restore
            store.set_setting(JOURNAL_KEY, None)
        return None
    except (OSError, ValueError) as e:
        log.warning("restore: unreadable journal %s (%s); leaving it", journal, e)
        return None
    with store._lock:
        row = store._db.execute("SELECT value FROM settings WHERE key=?", (JOURNAL_KEY,)).fetchone()
    entries = info.get("files", [])
    if row and row["value"] == info.get("token"):
        outcome = "kept"
    else:
        for e in entries:
            e["swapped"] = True     # put back whatever was swapped (harmless if not)
        if not _put_back(entries):
            log.error("restore: could not undo an interrupted restore; see %s", journal)
            return None
        outcome = "rolled back"
    # Journal (and the rollback copies) first, mark last: this can be cut
    # short too, and run again at the next start. A journal with no mark
    # means "roll the files back", so the mark of a committed restore must
    # outlive the journal; a mark with no journal is harmless.
    _discard(entries, journal)
    with store._lock:
        with store._db:
            store._db.execute("DELETE FROM settings WHERE key=?", (JOURNAL_KEY,))
    store.reload_settings()
    log.warning("restore: an interrupted restore was found and %s", outcome)
    return outcome


def _put_back(entries: list[dict]) -> bool:
    ok = True
    for e in entries:
        if not e.get("swapped"):
            continue
        try:
            if e.get("orig"):
                if os.path.exists(e["orig"]):
                    shutil.copy2(e["orig"], e["path"])
            else:
                Path(e["path"]).unlink(missing_ok=True)
        except OSError as err:
            log.error("restore: could not put back %s: %s", e["path"], err)
            ok = False
    return ok


def _discard(entries: list[dict], journal: Path) -> None:
    for e in entries:
        for key in ("tmp", "orig"):
            if e.get(key):
                try:
                    Path(e[key]).unlink(missing_ok=True)
                except OSError:
                    pass
    try:
        journal.unlink(missing_ok=True)
    except OSError:
        pass


def _write_synced(path: Path, text: str) -> None:
    with open(path, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())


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


def db_snapshot_due(directory: Path = None, now: float = None) -> bool:
    if DB_KEEP <= 0:
        return False
    snaps = list_db_snapshots(directory)
    if not snaps:
        return True
    now = time.time() if now is None else now
    try:
        return now - snaps[0].stat().st_mtime >= NIGHTLY_EVERY
    except OSError:
        return True


async def daily_check(store, directory: Path = None) -> None:
    """One hourly check. The JSON backup and the database copy are judged and
    retried separately: a JSON file written today must not put off a
    database copy that failed."""
    try:
        if backup_due(directory):
            path = await asyncio.to_thread(write_backup, store, directory)
            log.info("backup: wrote %s", path)
    except Exception as e:      # never take the server down over a backup
        log.warning("backup: automatic copy failed: %s", e)
    try:
        if db_snapshot_due(directory):
            snap = await asyncio.to_thread(snapshot_db, store, directory)
            if snap:
                log.info("backup: copied the database to %s", snap)
    except Exception as e:
        log.warning("backup: database copy failed: %s", e)


async def daily_loop(store, check_every: float = 3600) -> None:
    """Keep copies no older than a day. Checked hourly rather than at a fixed
    time, so a go box that is off at night still gets one."""
    while True:
        await daily_check(store)
        await asyncio.sleep(check_every)
