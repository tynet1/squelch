"""
Local store for radio systems, so imports survive restarts and never need redoing.

SQLite file at $SQUELCH_DATA_DIR/squelch.db (default: config/squelch.db, git-ignored).

Model
  systems      one row per trunked system (RadioReference import or manual entry)
  sites        a system's sites; each has its own NAC and frequency list
  site_freqs   every frequency at a site; use = 'd' primary CC, 'a' alternate CC, '' voice
  talkgroups   a system's talkgroups; local flags (priority, lockout) survive re-imports
  channels     conventional frequencies (analog FM/AM, or digital conventional)
  settings     small key/value pairs, e.g. which system/site is active

Schema changes go in MIGRATIONS, never in SCHEMA. The database records the
last migration it ran in PRAGMA user_version; on open, Store runs the newer
ones in order, each in its own transaction, after copying the file to
squelch.db.bak-v<old>. A database newer than this code is refused rather than
half-understood.

Other parts of Squelch (analog listening, a dual-SDR control/voice split) should
read systems through get_system()/control_channels()/voice_channels() rather than
re-parsing trunk.tsv.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Optional

# Version 1: the tables as they were before migrations existed. Every
# statement is IF NOT EXISTS, so an install from before (user_version 0, tables
# already there) is adopted as version 1 without changes.
SCHEMA = """
CREATE TABLE IF NOT EXISTS systems (
    id           INTEGER PRIMARY KEY,
    name         TEXT NOT NULL,
    source       TEXT NOT NULL DEFAULT 'manual',      -- 'radioreference' | 'manual'
    rr_sid       INTEGER UNIQUE,                      -- RadioReference system id
    system_type  TEXT NOT NULL DEFAULT '',            -- e.g. 'Project 25 Phase II'
    flavor       TEXT NOT NULL DEFAULT '',
    location     TEXT NOT NULL DEFAULT '',
    wacn         TEXT NOT NULL DEFAULT '',            -- hex as shown on RR
    sysid        TEXT NOT NULL DEFAULT '',            -- hex as shown on RR
    modulation   TEXT NOT NULL DEFAULT 'cqpsk',       -- OP25: 'cqpsk' or 'c4fm'
    created_at   REAL NOT NULL,
    updated_at   REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sites (
    id           INTEGER PRIMARY KEY,
    system_id    INTEGER NOT NULL REFERENCES systems(id) ON DELETE CASCADE,
    rr_site_id   INTEGER,
    site_number  TEXT NOT NULL DEFAULT '',
    rfss         TEXT NOT NULL DEFAULT '',
    nac          TEXT NOT NULL DEFAULT '',            -- hex as shown on RR
    description  TEXT NOT NULL DEFAULT '',
    county_id    INTEGER,
    lat          REAL,
    lon          REAL,
    range_mi     REAL,
    tdma_cc      INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS sites_system ON sites(system_id);
CREATE TABLE IF NOT EXISTS site_freqs (
    id           INTEGER PRIMARY KEY,
    site_id      INTEGER NOT NULL REFERENCES sites(id) ON DELETE CASCADE,
    freq_mhz     REAL NOT NULL,
    lcn          INTEGER,
    use          TEXT NOT NULL DEFAULT ''             -- 'd' primary CC, 'a' alternate CC, '' voice
);
CREATE INDEX IF NOT EXISTS site_freqs_site ON site_freqs(site_id);
CREATE TABLE IF NOT EXISTS talkgroups (
    id           INTEGER PRIMARY KEY,
    system_id    INTEGER NOT NULL REFERENCES systems(id) ON DELETE CASCADE,
    tgid         INTEGER NOT NULL,
    alpha        TEXT NOT NULL DEFAULT '',
    description  TEXT NOT NULL DEFAULT '',
    mode         TEXT NOT NULL DEFAULT '',            -- RR mode: D, DE, T, TE, A ...
    category     TEXT NOT NULL DEFAULT '',
    encrypted    INTEGER NOT NULL DEFAULT 0,          -- 0 none, 1 partial, 2 full
    priority     INTEGER NOT NULL DEFAULT 3,          -- OP25 tag priority, local only
    lockout      INTEGER NOT NULL DEFAULT 0,          -- local only
    UNIQUE (system_id, tgid)
);
CREATE TABLE IF NOT EXISTS channels (
    id           INTEGER PRIMARY KEY,
    name         TEXT NOT NULL,
    freq_mhz     REAL NOT NULL,
    mode         TEXT NOT NULL DEFAULT 'nfm',         -- 'nfm' | 'fm' | 'am' | 'p25' | 'dmr' ...
    tone         TEXT NOT NULL DEFAULT '',            -- CTCSS/DCS/NAC as text
    description  TEXT NOT NULL DEFAULT '',
    category     TEXT NOT NULL DEFAULT '',
    source       TEXT NOT NULL DEFAULT 'manual',
    rr_fid       INTEGER UNIQUE,
    created_at   REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key          TEXT PRIMARY KEY,
    value        TEXT
);
"""


def _v1(db: sqlite3.Connection) -> None:
    for stmt in SCHEMA.split(";"):
        if stmt.strip():
            db.execute(stmt)


# (version, function taking the connection). Append only; never edit or
# reorder a migration that has shipped. Example for a new column:
#   (2, lambda db: db.execute("ALTER TABLE talkgroups ADD COLUMN keep INTEGER NOT NULL DEFAULT 0")),
def _v2_calls(db: sqlite3.Connection) -> None:
    """Call log: one row per call heard, with its audio file if saved."""
    db.execute("""
        CREATE TABLE calls (
            id         INTEGER PRIMARY KEY,
            started    REAL NOT NULL,                 -- unix time
            duration   REAL NOT NULL DEFAULT 0,       -- seconds
            tgid       INTEGER,                       -- NULL: never learned the talkgroup
            tag        TEXT NOT NULL DEFAULT '',      -- talkgroup name at the time
            system     TEXT NOT NULL DEFAULT '',
            src        INTEGER,                       -- radio unit id
            freq       REAL,                          -- Hz
            muted      INTEGER NOT NULL DEFAULT 0,    -- muted while it played (no audio kept)
            file       TEXT,                          -- path under the calls folder, NULL if none
            size       INTEGER NOT NULL DEFAULT 0,
            keep       INTEGER NOT NULL DEFAULT 0     -- starred: never pruned
        )""")
    db.execute("CREATE INDEX calls_started ON calls(started)")
    db.execute("CREATE INDEX calls_tgid ON calls(tgid, started)")


def _v3_units(db: sqlite3.Connection) -> None:
    """Names for radio unit IDs ("Engine 214"), shown with the source unit."""
    db.execute("""
        CREATE TABLE units (
            rid      INTEGER PRIMARY KEY,
            tag      TEXT NOT NULL,
            updated  REAL NOT NULL
        )""")


def _v4_call_emergency(db: sqlite3.Connection) -> None:
    """Flag calls that carried the P25 emergency bit."""
    db.execute("ALTER TABLE calls ADD COLUMN emergency INTEGER NOT NULL DEFAULT 0")


MIGRATIONS = [
    (1, _v1),
    (2, _v2_calls),
    (3, _v3_units),
    (4, _v4_call_emergency),
]


class SchemaTooNew(RuntimeError):
    pass


def migrate(db: sqlite3.Connection, path: Optional[Path] = None, migrations=None) -> int:
    """Bring the database up to the newest migration. Returns the version."""
    migrations = MIGRATIONS if migrations is None else migrations
    latest = migrations[-1][0] if migrations else 0
    current = db.execute("PRAGMA user_version").fetchone()[0]
    if current > latest:
        raise SchemaTooNew(
            f"{path or 'database'} is schema version {current}, but this Squelch only knows up to "
            f"{latest}. Update Squelch (git pull) or restore an older backup.")
    pending = [(v, fn) for v, fn in migrations if v > current]
    if not pending:
        return current
    has_tables = db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
    if path is not None and has_tables and path.exists():
        backup = path.with_name(f"{path.name}.bak-v{current}")
        if not backup.exists():
            # sqlite's backup API gives a consistent copy even mid-write.
            dest = sqlite3.connect(str(backup))
            try:
                db.backup(dest)
            finally:
                dest.close()
    for version, fn in pending:
        # isolation_level=None below, so BEGIN/COMMIT here are the real thing:
        # a failed migration leaves the database at the previous version.
        db.execute("BEGIN")
        try:
            fn(db)
            db.execute(f"PRAGMA user_version = {int(version)}")
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
    return pending[-1][0]


ACTIVE_SYSTEM = "active_system_id"
ACTIVE_SITE = "active_site_id"


class Store:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        # Migrations manage their own transactions (ALTER TABLE included).
        level = self._db.isolation_level
        self._db.isolation_level = None
        try:
            self.schema_version = migrate(self._db, path)
        finally:
            self._db.isolation_level = level

    # ── settings ──────────────────────────────────────────────────────────────
    def get_setting(self, key: str) -> Optional[str]:
        row = self._db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set_setting(self, key: str, value: Optional[str]) -> None:
        with self._lock, self._db:
            if value is None:
                self._db.execute("DELETE FROM settings WHERE key=?", (key,))
            else:
                self._db.execute(
                    "INSERT INTO settings(key,value) VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, str(value)),
                )

    # ── systems ───────────────────────────────────────────────────────────────
    def list_systems(self) -> list[dict]:
        rows = self._db.execute(
            """SELECT s.*,
                      (SELECT COUNT(*) FROM sites WHERE system_id=s.id)      AS site_count,
                      (SELECT COUNT(*) FROM talkgroups WHERE system_id=s.id) AS talkgroup_count
               FROM systems s ORDER BY s.name COLLATE NOCASE"""
        ).fetchall()
        active = self.get_setting(ACTIVE_SYSTEM)
        out = []
        for r in rows:
            d = dict(r)
            d["active"] = str(d["id"]) == active
            out.append(d)
        return out

    def get_system(self, system_id: int) -> Optional[dict]:
        row = self._db.execute("SELECT * FROM systems WHERE id=?", (system_id,)).fetchone()
        if not row:
            return None
        system = dict(row)
        sites = []
        for s in self._db.execute(
            "SELECT * FROM sites WHERE system_id=? ORDER BY rfss, site_number, id", (system_id,)
        ):
            site = dict(s)
            site["freqs"] = [
                dict(f) for f in self._db.execute(
                    "SELECT freq_mhz, lcn, use FROM site_freqs WHERE site_id=? ORDER BY freq_mhz",
                    (s["id"],),
                )
            ]
            sites.append(site)
        system["sites"] = sites
        system["talkgroup_count"] = self._db.execute(
            "SELECT COUNT(*) FROM talkgroups WHERE system_id=?", (system_id,)
        ).fetchone()[0]
        system["active"] = str(system_id) == self.get_setting(ACTIVE_SYSTEM)
        active_site = self.get_setting(ACTIVE_SITE)
        system["active_site_id"] = int(active_site) if system["active"] and active_site else None
        return system

    def list_talkgroups(self, system_id: int) -> list[dict]:
        return [
            dict(r) for r in self._db.execute(
                "SELECT tgid, alpha, description, mode, category, encrypted, priority, lockout "
                "FROM talkgroups WHERE system_id=? ORDER BY tgid",
                (system_id,),
            )
        ]

    def delete_system(self, system_id: int) -> bool:
        with self._lock, self._db:
            cur = self._db.execute("DELETE FROM systems WHERE id=?", (system_id,))
        if str(system_id) == self.get_setting(ACTIVE_SYSTEM):
            self.set_setting(ACTIVE_SYSTEM, None)
            self.set_setting(ACTIVE_SITE, None)
        return cur.rowcount > 0

    def update_system(self, system_id: int, **fields) -> None:
        allowed = {"name", "modulation"}
        sets = {k: v for k, v in fields.items() if k in allowed and v is not None}
        if not sets:
            return
        cols = ", ".join(f"{k}=?" for k in sets)
        with self._lock, self._db:
            self._db.execute(
                f"UPDATE systems SET {cols}, updated_at=? WHERE id=?",
                (*sets.values(), time.time(), system_id),
            )

    def update_talkgroup(self, system_id: int, tgid: int, priority: Optional[int] = None,
                         lockout: Optional[bool] = None) -> bool:
        sets, vals = [], []
        if priority is not None:
            sets.append("priority=?"); vals.append(int(priority))
        if lockout is not None:
            sets.append("lockout=?"); vals.append(1 if lockout else 0)
        if not sets:
            return False
        with self._lock, self._db:
            cur = self._db.execute(
                f"UPDATE talkgroups SET {', '.join(sets)} WHERE system_id=? AND tgid=?",
                (*vals, system_id, tgid),
            )
        return cur.rowcount > 0

    def upsert_rr_system(self, data: dict) -> int:
        """Insert or refresh a RadioReference system. Local talkgroup flags are kept."""
        now = time.time()
        with self._lock, self._db:
            row = self._db.execute("SELECT id FROM systems WHERE rr_sid=?", (data["rr_sid"],)).fetchone()
            if row:
                system_id = row["id"]
                self._db.execute(
                    """UPDATE systems SET name=?, system_type=?, flavor=?, location=?, wacn=?, sysid=?,
                       updated_at=? WHERE id=?""",
                    (data["name"], data["system_type"], data["flavor"], data["location"],
                     data["wacn"], data["sysid"], now, system_id),
                )
            else:
                cur = self._db.execute(
                    """INSERT INTO systems(name, source, rr_sid, system_type, flavor, location, wacn, sysid,
                       created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (data["name"], "radioreference", data["rr_sid"], data["system_type"], data["flavor"],
                     data["location"], data["wacn"], data["sysid"], now, now),
                )
                system_id = cur.lastrowid

            # Sites: keep row ids stable by rr_site_id so an active site stays active.
            existing = {
                r["rr_site_id"]: r["id"]
                for r in self._db.execute("SELECT id, rr_site_id FROM sites WHERE system_id=?", (system_id,))
            }
            seen = set()
            for s in data["sites"]:
                site_id = existing.get(s["rr_site_id"])
                vals = (s["site_number"], s["rfss"], s["nac"], s["description"], s["county_id"],
                        s["lat"], s["lon"], s["range_mi"], s["tdma_cc"])
                if site_id:
                    self._db.execute(
                        """UPDATE sites SET site_number=?, rfss=?, nac=?, description=?, county_id=?,
                           lat=?, lon=?, range_mi=?, tdma_cc=? WHERE id=?""",
                        (*vals, site_id),
                    )
                    self._db.execute("DELETE FROM site_freqs WHERE site_id=?", (site_id,))
                else:
                    site_id = self._db.execute(
                        """INSERT INTO sites(system_id, rr_site_id, site_number, rfss, nac, description,
                           county_id, lat, lon, range_mi, tdma_cc) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                        (system_id, s["rr_site_id"], *vals),
                    ).lastrowid
                seen.add(site_id)
                self._db.executemany(
                    "INSERT INTO site_freqs(site_id, freq_mhz, lcn, use) VALUES(?,?,?,?)",
                    [(site_id, f["freq_mhz"], f["lcn"], f["use"]) for f in s["freqs"]],
                )
            for site_id in set(existing.values()) - seen:
                self._db.execute("DELETE FROM sites WHERE id=?", (site_id,))

            # Talkgroups: refresh RR fields, keep local priority/lockout.
            tgids = []
            for t in data["talkgroups"]:
                tgids.append(t["tgid"])
                self._db.execute(
                    """INSERT INTO talkgroups(system_id, tgid, alpha, description, mode, category, encrypted)
                       VALUES(?,?,?,?,?,?,?)
                       ON CONFLICT(system_id, tgid) DO UPDATE SET alpha=excluded.alpha,
                         description=excluded.description, mode=excluded.mode,
                         category=excluded.category, encrypted=excluded.encrypted""",
                    (system_id, t["tgid"], t["alpha"], t["description"], t["mode"], t["category"], t["encrypted"]),
                )
            if tgids:
                marks = ",".join("?" * len(tgids))
                self._db.execute(
                    f"DELETE FROM talkgroups WHERE system_id=? AND tgid NOT IN ({marks})",
                    (system_id, *tgids),
                )
        return system_id

    def save_manual_system(self, name: str, control_channels: list[float], nac: str,
                           wacn: str, sysid: str, system_id: Optional[int] = None) -> int:
        """Create or replace a hand-entered system with a single site."""
        now = time.time()
        with self._lock, self._db:
            if system_id is None:
                row = self._db.execute(
                    "SELECT id FROM systems WHERE source='manual' AND name=?", (name,)
                ).fetchone()
                system_id = row["id"] if row else None
            if system_id is None:
                system_id = self._db.execute(
                    """INSERT INTO systems(name, source, wacn, sysid, created_at, updated_at)
                       VALUES(?,?,?,?,?,?)""",
                    (name, "manual", wacn, sysid, now, now),
                ).lastrowid
            else:
                self._db.execute(
                    "UPDATE systems SET name=?, wacn=?, sysid=?, updated_at=? WHERE id=?",
                    (name, wacn, sysid, now, system_id),
                )
                self._db.execute("DELETE FROM sites WHERE system_id=?", (system_id,))
            site_id = self._db.execute(
                "INSERT INTO sites(system_id, nac, description) VALUES(?,?,?)",
                (system_id, nac, "Manual entry"),
            ).lastrowid
            self._db.executemany(
                "INSERT INTO site_freqs(site_id, freq_mhz, use) VALUES(?,?,?)",
                [(site_id, f, "d" if i == 0 else "a") for i, f in enumerate(control_channels)],
            )
        return system_id

    # ── helpers for OP25 / SDR consumers ──────────────────────────────────────
    def get_site(self, site_id: int) -> Optional[dict]:
        row = self._db.execute("SELECT * FROM sites WHERE id=?", (site_id,)).fetchone()
        if not row:
            return None
        site = dict(row)
        site["freqs"] = [
            dict(f) for f in self._db.execute(
                "SELECT freq_mhz, lcn, use FROM site_freqs WHERE site_id=? ORDER BY freq_mhz", (site_id,)
            )
        ]
        return site

    @staticmethod
    def control_channels(site: dict) -> list[float]:
        """Primary control channel(s) first, then alternates."""
        prim = [f["freq_mhz"] for f in site["freqs"] if f["use"] == "d"]
        alt = [f["freq_mhz"] for f in site["freqs"] if f["use"] == "a"]
        return prim + [f for f in alt if f not in prim]

    @staticmethod
    def voice_channels(site: dict) -> list[float]:
        return [f["freq_mhz"] for f in site["freqs"] if f["use"] not in ("d", "a")]

    # ── call log ──────────────────────────────────────────────────────────────
    CALL_FIELDS = ("started", "duration", "tgid", "tag", "system", "src", "freq", "muted", "file", "size",
                   "emergency")

    def add_call(self, **call) -> int:
        cols = [k for k in self.CALL_FIELDS if k in call]
        with self._lock, self._db:
            cur = self._db.execute(
                f"INSERT INTO calls({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                tuple(call[k] for k in cols))
        return cur.lastrowid

    def get_call(self, call_id: int) -> Optional[dict]:
        row = self._db.execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchone()
        return dict(row) if row else None

    def list_calls(self, tgid: Optional[int] = None, q: str = "", before: Optional[float] = None,
                   since: Optional[float] = None, kept: bool = False, limit: int = 50) -> list[dict]:
        where, args = [], []
        if tgid is not None:
            where.append("tgid=?"); args.append(tgid)
        if q:
            like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            where.append("(tag LIKE ? ESCAPE '\\' OR CAST(tgid AS TEXT) LIKE ? ESCAPE '\\' "
                         "OR CAST(src AS TEXT) LIKE ? ESCAPE '\\')")
            args += [like, like, like]
        if before is not None:
            where.append("started<?"); args.append(before)
        if since is not None:
            where.append("started>=?"); args.append(since)
        if kept:
            where.append("keep=1")
        sql = "SELECT * FROM calls" + (" WHERE " + " AND ".join(where) if where else "")
        sql += " ORDER BY started DESC LIMIT ?"
        args.append(max(1, min(int(limit), 500)))
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, args)]

    def set_call_keep(self, call_id: int, keep: bool) -> bool:
        with self._lock, self._db:
            cur = self._db.execute("UPDATE calls SET keep=? WHERE id=?", (1 if keep else 0, call_id))
        return cur.rowcount > 0

    def delete_call(self, call_id: int) -> Optional[dict]:
        with self._lock, self._db:
            row = self._db.execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchone()
            if row:
                self._db.execute("DELETE FROM calls WHERE id=?", (call_id,))
        return dict(row) if row else None

    def call_audio_bytes(self) -> int:
        return self._db.execute("SELECT COALESCE(SUM(size),0) FROM calls WHERE file IS NOT NULL").fetchone()[0]

    def prune_calls(self, older_than: float, keep_bytes: int) -> list[str]:
        """Forget unstarred calls started before older_than, then drop the audio
        of the oldest unstarred calls until the total is under keep_bytes.
        Returns the audio files to delete."""
        files = []
        with self._lock, self._db:
            for r in self._db.execute(
                    "SELECT file FROM calls WHERE keep=0 AND started<? AND file IS NOT NULL", (older_than,)):
                files.append(r["file"])
            self._db.execute("DELETE FROM calls WHERE keep=0 AND started<?", (older_than,))
            total = self._db.execute(
                "SELECT COALESCE(SUM(size),0) FROM calls WHERE file IS NOT NULL").fetchone()[0]
            if total > keep_bytes:
                for r in self._db.execute(
                        "SELECT id, file, size FROM calls WHERE keep=0 AND file IS NOT NULL "
                        "ORDER BY started").fetchall():
                    if total <= keep_bytes:
                        break
                    files.append(r["file"])
                    total -= r["size"]
                    self._db.execute("UPDATE calls SET file=NULL, size=0 WHERE id=?", (r["id"],))
        return files

    def call_stats(self, since: float, bucket: int = 3600) -> list[dict]:
        """Calls and airtime per talkgroup per time bucket (local hour by default)."""
        with self._lock:
            return [dict(r) for r in self._db.execute(
                """SELECT tgid, MAX(tag) AS tag,
                          CAST((started - ?) / ? AS INTEGER) AS bucket,
                          COUNT(*) AS calls, SUM(duration) AS seconds
                   FROM calls WHERE started>=? GROUP BY tgid, bucket""",
                (since, bucket, since))]

    # ── radio unit names ──────────────────────────────────────────────────────
    def list_units(self) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute("SELECT rid, tag FROM units ORDER BY rid")]

    def unit_tags(self) -> dict[int, str]:
        return {u["rid"]: u["tag"] for u in self.list_units()}

    def set_unit(self, rid: int, tag: str) -> None:
        with self._lock, self._db:
            if tag:
                self._db.execute(
                    "INSERT INTO units(rid, tag, updated) VALUES(?,?,?) "
                    "ON CONFLICT(rid) DO UPDATE SET tag=excluded.tag, updated=excluded.updated",
                    (rid, tag, time.time()))
            else:
                self._db.execute("DELETE FROM units WHERE rid=?", (rid,))
