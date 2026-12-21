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

import json
import re
import sqlite3
import threading
import uuid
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


def _v5_learned(db: sqlite3.Connection) -> None:
    """What Squelch learns over the air (server/learner.py, learn mode).

    Keyed by WACN + system ID, so it lines up with a saved system whether that
    came from RadioReference, a manual entry, or learn mode."""
    db.execute("""
        CREATE TABLE learned_systems (
            id          INTEGER PRIMARY KEY,
            wacn        INTEGER NOT NULL,
            sysid       INTEGER NOT NULL,
            nac         INTEGER NOT NULL DEFAULT 0,
            system_id   INTEGER REFERENCES systems(id) ON DELETE SET NULL,  -- linked saved system
            source      TEXT NOT NULL DEFAULT 'passive',    -- 'passive' | 'learn'
            first_seen  REAL NOT NULL,
            last_seen   REAL NOT NULL,
            UNIQUE (wacn, sysid)
        )""")
    db.execute("""
        CREATE TABLE learned_sites (
            id            INTEGER PRIMARY KEY,
            lsys_id       INTEGER NOT NULL REFERENCES learned_systems(id) ON DELETE CASCADE,
            rfss          INTEGER NOT NULL,
            site          INTEGER NOT NULL,
            cc_mhz        REAL,                               -- control channel
            alt_cc        TEXT NOT NULL DEFAULT '',           -- secondary control channels, MHz, comma-separated
            source        TEXT NOT NULL DEFAULT 'decoded',    -- 'decoded' | 'adjacent' | 'sweep'
            first_seen    REAL NOT NULL,
            last_seen     REAL NOT NULL,                      -- last decoded or announced
            last_verified REAL,                               -- last time we decoded it ourselves
            decode_rate   REAL,                               -- control-channel messages/s when verified
            UNIQUE (lsys_id, rfss, site)
        )""")
    db.execute("""
        CREATE TABLE learned_talkgroups (
            lsys_id      INTEGER NOT NULL REFERENCES learned_systems(id) ON DELETE CASCADE,
            tgid         INTEGER NOT NULL,
            name         TEXT NOT NULL DEFAULT '',            -- your name for it (written to OP25's tags)
            hidden       INTEGER NOT NULL DEFAULT 0,          -- hidden from the Unknown list
            first_heard  REAL NOT NULL,
            last_heard   REAL NOT NULL,
            calls        INTEGER NOT NULL DEFAULT 0,
            enc_calls    INTEGER NOT NULL DEFAULT 0,
            clear_calls  INTEGER NOT NULL DEFAULT 0,
            hours        TEXT NOT NULL DEFAULT '',            -- 24 comma-separated call counts, local hour
            PRIMARY KEY (lsys_id, tgid)
        )""")
    db.execute("""
        CREATE TABLE learned_units (
            lsys_id      INTEGER NOT NULL REFERENCES learned_systems(id) ON DELETE CASCADE,
            unit         INTEGER NOT NULL,
            first_heard  REAL NOT NULL,
            last_heard   REAL NOT NULL,
            calls        INTEGER NOT NULL DEFAULT 0,
            talkgroups   TEXT NOT NULL DEFAULT '',            -- recent talkgroups, comma-separated
            PRIMARY KEY (lsys_id, unit)
        )""")
    db.execute("""
        CREATE TABLE learn_candidates (
            id          INTEGER PRIMARY KEY,
            run_id      TEXT NOT NULL,
            freq_mhz    REAL NOT NULL,
            power_db    REAL,
            duty        REAL,                                 -- share of sweep passes it was on, 0..1
            verdict     TEXT NOT NULL DEFAULT '',             -- '' unchecked | p25_cc | smartnet_cc | voice | not_p25 | undecodable | no_signal
            lsys_id     INTEGER REFERENCES learned_systems(id) ON DELETE SET NULL,
            created     REAL NOT NULL,
            checked_at  REAL,
            UNIQUE (run_id, freq_mhz)
        )""")


def _v6_candidate_detail(db: sqlite3.Connection) -> None:
    """What a learn-mode check found, in words ("SmartNet system 1A2B, site 3",
    "voice channel of system BEE00-1A3"). New verdicts: smartnet_cc, voice."""
    db.execute("ALTER TABLE learn_candidates ADD COLUMN detail TEXT NOT NULL DEFAULT ''")


def _v7_learned_rr(db: sqlite3.Connection) -> None:
    """The last RadioReference check of a learned system (server/rr_match.py):
    the RR system it matched and the full report as JSON."""
    db.execute("ALTER TABLE learned_systems ADD COLUMN rr_sid INTEGER")
    db.execute("ALTER TABLE learned_systems ADD COLUMN rr_name TEXT NOT NULL DEFAULT ''")
    db.execute("ALTER TABLE learned_systems ADD COLUMN rr_status TEXT NOT NULL DEFAULT ''")
    db.execute("ALTER TABLE learned_systems ADD COLUMN rr_checked REAL")
    db.execute("ALTER TABLE learned_systems ADD COLUMN rr_report TEXT NOT NULL DEFAULT ''")


def _v8_editor(db: sqlite3.Connection) -> None:
    """The system editor: notes on a system, and which parts you changed by
    hand, so "Refresh from RR" updates the rest and keeps your edits.

      systems.edited     comma-separated fields you changed (name, wacn, ...)
      sites.edited       1: you changed this site; refresh leaves it alone
      talkgroups.edited  comma-separated fields you changed (alpha, ...)
      talkgroups.local   1: you added it; refresh never removes it"""
    db.execute("ALTER TABLE systems ADD COLUMN notes TEXT NOT NULL DEFAULT ''")
    db.execute("ALTER TABLE systems ADD COLUMN edited TEXT NOT NULL DEFAULT ''")
    db.execute("ALTER TABLE sites ADD COLUMN edited INTEGER NOT NULL DEFAULT 0")
    db.execute("ALTER TABLE talkgroups ADD COLUMN edited TEXT NOT NULL DEFAULT ''")
    db.execute("ALTER TABLE talkgroups ADD COLUMN local INTEGER NOT NULL DEFAULT 0")


def _v9_transcripts(db: sqlite3.Connection) -> None:
    """Call transcripts (server/transcribe.py), made on the box by Whisper.

      call_transcripts  one row per call that was tried: status 'done' (text),
                        'empty' (no speech found) or 'error' (detail says why).
                        Goes with its call (ON DELETE CASCADE).
      calls_fts         full-text index over the transcript text, kept in step
                        by triggers. Missing where SQLite has no FTS5; search
                        then falls back to LIKE."""
    db.execute("""
        CREATE TABLE call_transcripts (
            call_id   INTEGER PRIMARY KEY REFERENCES calls(id) ON DELETE CASCADE,
            status    TEXT NOT NULL,                 -- done | empty | error
            text      TEXT NOT NULL DEFAULT '',
            segments  TEXT NOT NULL DEFAULT '[]',    -- JSON [[start, end, text], ...]
            detail    TEXT NOT NULL DEFAULT '',      -- error message
            model     TEXT NOT NULL DEFAULT '',
            took      REAL NOT NULL DEFAULT 0,       -- seconds spent transcribing
            created   REAL NOT NULL
        )""")
    try:
        db.execute("CREATE VIRTUAL TABLE calls_fts USING fts5("
                   "text, content='call_transcripts', content_rowid='call_id')")
    except sqlite3.OperationalError:
        return      # no FTS5 in this SQLite
    db.execute("""CREATE TRIGGER call_transcripts_ai AFTER INSERT ON call_transcripts BEGIN
        INSERT INTO calls_fts(rowid, text) VALUES (new.call_id, new.text); END""")
    db.execute("""CREATE TRIGGER call_transcripts_ad AFTER DELETE ON call_transcripts BEGIN
        INSERT INTO calls_fts(calls_fts, rowid, text) VALUES ('delete', old.call_id, old.text); END""")
    db.execute("""CREATE TRIGGER call_transcripts_au AFTER UPDATE ON call_transcripts BEGIN
        INSERT INTO calls_fts(calls_fts, rowid, text) VALUES ('delete', old.call_id, old.text);
        INSERT INTO calls_fts(rowid, text) VALUES (new.call_id, new.text); END""")


def _v10_learned_site_nac(db: sqlite3.Connection) -> None:
    """Each learned site keeps the NAC heard on its own control channel
    (simulcast cells of one system often use different NACs). 0 = not known.
    A system with only one decoded site can only have heard its NAC there."""
    db.execute("ALTER TABLE learned_sites ADD COLUMN nac INTEGER NOT NULL DEFAULT 0")
    db.execute("""UPDATE learned_sites SET nac = (SELECT l.nac FROM learned_systems l WHERE l.id = lsys_id)
                  WHERE source = 'decoded' AND lsys_id IN (
                      SELECT lsys_id FROM learned_sites WHERE source = 'decoded'
                      GROUP BY lsys_id HAVING COUNT(*) = 1)""")


def _v11_summaries(db: sqlite3.Connection) -> None:
    """Claude summaries of transcribed calls, grouped into incidents (server/summarize.py).

      call_summaries  one row per call that was looked at: status 'done'
                      (summary), 'skipped' (nothing to say), 'error', 'refused'
      incidents       what calls are about: "Structure fire, 1200 W Main"
      incident_calls  which calls belong to which incident
      ai_talkgroups   your choice of talkgroups to send (1) or not (0); a
                      talkgroup with no row follows its priority
      ai_usage        tokens and dollars per day and model, for the cap"""
    db.execute("""
        CREATE TABLE call_summaries (
            call_id   INTEGER PRIMARY KEY REFERENCES calls(id) ON DELETE CASCADE,
            status    TEXT NOT NULL,                 -- done | skipped | error | refused
            summary   TEXT NOT NULL DEFAULT '',
            detail    TEXT NOT NULL DEFAULT '',
            model     TEXT NOT NULL DEFAULT '',
            created   REAL NOT NULL
        )""")
    db.execute("""
        CREATE TABLE incidents (
            id        INTEGER PRIMARY KEY,
            system    TEXT NOT NULL DEFAULT '',
            title     TEXT NOT NULL,
            summary   TEXT NOT NULL DEFAULT '',
            kind      TEXT NOT NULL DEFAULT 'other',
            priority  TEXT NOT NULL DEFAULT 'normal', -- low | normal | high
            status    TEXT NOT NULL DEFAULT 'open',   -- open | closed
            first     REAL NOT NULL,                  -- first call's start
            last      REAL NOT NULL,                  -- last call's start
            created   REAL NOT NULL,
            updated   REAL NOT NULL
        )""")
    db.execute("CREATE INDEX incidents_last ON incidents(last)")
    db.execute("""
        CREATE TABLE incident_calls (
            incident_id INTEGER NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
            call_id     INTEGER NOT NULL REFERENCES calls(id) ON DELETE CASCADE,
            PRIMARY KEY (incident_id, call_id)
        )""")
    db.execute("CREATE INDEX incident_calls_call ON incident_calls(call_id)")
    db.execute("""
        CREATE TABLE ai_talkgroups (
            system  TEXT NOT NULL,
            tgid    INTEGER NOT NULL,
            send    INTEGER NOT NULL,
            PRIMARY KEY (system, tgid)
        )""")
    db.execute("""
        CREATE TABLE ai_usage (
            day            TEXT NOT NULL,          -- YYYY-MM-DD, local
            model          TEXT NOT NULL,
            requests       INTEGER NOT NULL DEFAULT 0,
            input_tokens   INTEGER NOT NULL DEFAULT 0,
            output_tokens  INTEGER NOT NULL DEFAULT 0,
            cost_usd       REAL NOT NULL DEFAULT 0,
            PRIMARY KEY (day, model)
        )""")


def _v12_calls_system_index(db: sqlite3.Connection) -> None:
    """The Calls tab's talkgroup and system pickers (and the Claude talkgroup
    list) group the call log by system and talkgroup. Without an index that
    is a full table scan, about 0.3 s at 300,000 calls, with the store lock
    held. This one covers the query (tag included): about 20 ms."""
    db.execute("CREATE INDEX calls_system_tgid ON calls(system, tgid, started, tag)")


def _v13_incident_saved(db: sqlite3.Connection) -> None:
    """Incidents can be saved (kept, with their calls, past any retention
    limit) or dismissed (hidden from the list but kept, so they can be looked
    at again or restored). dismissed is when, 0 = not dismissed."""
    db.execute("ALTER TABLE incidents ADD COLUMN saved INTEGER NOT NULL DEFAULT 0")
    db.execute("ALTER TABLE incidents ADD COLUMN dismissed REAL NOT NULL DEFAULT 0")


def _v14_incident_notes(db: sqlite3.Connection) -> None:
    """Incidents board: your own notes on an incident, and which fields you
    changed by hand (comma list: title,summary,priority,kind,status) so
    Claude's later updates leave them alone."""
    db.execute("ALTER TABLE incidents ADD COLUMN notes TEXT NOT NULL DEFAULT ''")
    db.execute("ALTER TABLE incidents ADD COLUMN edited TEXT NOT NULL DEFAULT ''")
    db.execute("CREATE INDEX incident_calls_incident ON incident_calls(incident_id)")


def _v15_nodes(db: sqlite3.Connection) -> None:
    """Squelch Central and remote nodes (server/nodes.py, server/uplink.py).

      nodes           remote Squelch boxes paired with this one. Only a hash
                      of each node's secret is kept. revoked nodes are refused
                      but stay listed, so their calls keep a name.
      pairing_codes   one-time codes from Settings > Nodes > Add node
      calls.node_id   which box heard the call: 'local' is this one
      calls.node_call_id  the call's id on that node; with node_id it makes
                      uploads safe to retry (a resent call is never stored twice)"""
    db.execute("""
        CREATE TABLE nodes (
            id            TEXT PRIMARY KEY,
            name          TEXT NOT NULL,
            url           TEXT NOT NULL DEFAULT '',
            secret_hash   TEXT NOT NULL,
            version       TEXT NOT NULL DEFAULT '',
            caps          TEXT NOT NULL DEFAULT '{}',
            paired_at     REAL NOT NULL,
            last_seen     REAL,
            backlog       INTEGER NOT NULL DEFAULT 0,
            clock_offset  REAL,
            revoked       INTEGER NOT NULL DEFAULT 0
        )""")
    db.execute("""
        CREATE TABLE pairing_codes (
            code_hash   TEXT PRIMARY KEY,
            created_at  REAL NOT NULL,
            expires_at  REAL NOT NULL,
            used_at     REAL
        )""")
    db.execute("ALTER TABLE calls ADD COLUMN node_id TEXT NOT NULL DEFAULT 'local'")
    db.execute("ALTER TABLE calls ADD COLUMN node_call_id INTEGER")
    db.execute("CREATE UNIQUE INDEX calls_node_call ON calls(node_id, node_call_id) "
               "WHERE node_call_id IS NOT NULL")


def _v16_call_copies(db: sqlite3.Connection) -> None:
    """Central: the same call heard by two boxes (this one and a node, or
    two nodes) is kept once in the list.

      calls.quality  decode quality (0-100, the signal meter) while the call
                     was heard; picks the better copy
      calls.dup_of   NULL for a call shown in the list; otherwise the id of
                     the copy that is shown (the better one)

    Audio moved to the archive folder has file 'archive:<path>'."""
    db.execute("ALTER TABLE calls ADD COLUMN quality REAL")
    db.execute("ALTER TABLE calls ADD COLUMN dup_of INTEGER")
    db.execute("CREATE INDEX calls_dup_of ON calls(dup_of) WHERE dup_of IS NOT NULL")
    # The Calls tab's pickers now skip copies; keep their index covering.
    db.execute("DROP INDEX IF EXISTS calls_system_tgid")
    db.execute("CREATE INDEX calls_system_tgid ON calls(system, tgid, started, tag, dup_of) WHERE dup_of IS NULL")


def _v18_node_rekey(db: sqlite3.Connection) -> None:
    """Multi-node phase 3: Central can give a node a new secret over its
    control channel. nodes.pending_hash is the new secret's hash until the
    node confirms it has saved it; either secret works meanwhile, so a reply
    lost on the way never locks the node out."""
    db.execute("ALTER TABLE nodes ADD COLUMN pending_hash TEXT")


def _v17_receptions(db: sqlite3.Connection) -> None:
    """Review round 6.

      calls.uid           a permanent id for each recording (reception),
                          made when it's logged. SQLite reuses the id of a
                          deleted newest row, so the id can't tell Central
                          whether it already has a call; the uid can.
      calls.synced        node: Central has this call's details
      calls.audio_synced  node: Central has its audio too (or it has none)

    A call shown in the list keeps its id for good: when a better copy
    arrives, the two rows swap their recordings (store._prefer), so
    transcripts, summaries, incidents and stars stay where they are."""
    db.execute("ALTER TABLE calls ADD COLUMN uid TEXT")
    db.execute("ALTER TABLE calls ADD COLUMN synced INTEGER NOT NULL DEFAULT 0")
    db.execute("ALTER TABLE calls ADD COLUMN audio_synced INTEGER NOT NULL DEFAULT 0")
    db.execute("UPDATE calls SET uid=lower(hex(randomblob(16)))")
    db.execute("CREATE UNIQUE INDEX calls_node_uid ON calls(node_id, uid) WHERE uid IS NOT NULL")
    # A node can reuse an id: the uid is the key now, the node's id only a lookup.
    db.execute("DROP INDEX IF EXISTS calls_node_call")
    db.execute("CREATE INDEX calls_node_call ON calls(node_id, node_call_id) WHERE node_call_id IS NOT NULL")
    db.execute("CREATE INDEX calls_unsynced ON calls(id) WHERE node_id='local' AND (synced=0 OR audio_synced=0)")
    # A node already sent every call up to its cursor.
    row = db.execute("SELECT value FROM settings WHERE key='uplink_cursor'").fetchone()
    try:
        cursor = int(row[0]) if row else 0
    except (TypeError, ValueError):
        cursor = 0
    db.execute("UPDATE calls SET synced=1, audio_synced=1 WHERE id<=?", (cursor,))


MIGRATIONS = [
    (1, _v1),
    (2, _v2_calls),
    (3, _v3_units),
    (4, _v4_call_emergency),
    (5, _v5_learned),
    (6, _v6_candidate_detail),
    (7, _v7_learned_rr),
    (8, _v8_editor),
    (9, _v9_transcripts),
    (10, _v10_learned_site_nac),
    (11, _v11_summaries),
    (12, _v12_calls_system_index),
    (13, _v13_incident_saved),
    (14, _v14_incident_notes),
    (15, _v15_nodes),
    (16, _v16_call_copies),
    (17, _v17_receptions),
    (18, _v18_node_rekey),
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
        # Always a fresh copy: update.sh's rollback restores this file, and one
        # left from an earlier run (switching between main and sdrtrunk) would
        # be older than the database it replaces. Migrations are transactional,
        # so a failed one leaves the database as this copy has it anyway.
        backup = path.with_name(f"{path.name}.bak-v{current}")
        tmp = backup.with_name(backup.name + ".tmp")
        tmp.unlink(missing_ok=True)
        # sqlite's backup API gives a consistent copy even mid-write.
        dest = sqlite3.connect(str(tmp))
        try:
            db.backup(dest)
        finally:
            dest.close()
        tmp.replace(backup)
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
# Talkgroup fields that come from RadioReference (the rest are local only).
TG_RR_FIELDS = ("alpha", "description", "mode", "category", "encrypted")
# System fields the editor can change; the RR ones are remembered as edited.
SYSTEM_FIELDS = ("name", "system_type", "flavor", "location", "wacn", "sysid", "modulation", "notes")
SYSTEM_RR_FIELDS = ("name", "system_type", "flavor", "location", "wacn", "sysid")
SITE_FIELDS = ("site_number", "rfss", "nac", "description", "lat", "lon", "range_mi", "tdma_cc")
ACTIVE_SITE = "active_site_id"


class _Result:
    """A finished query: every row already fetched, so nothing touches the
    connection after the lock is released."""
    __slots__ = ("_rows", "_i", "lastrowid", "rowcount", "description")

    def __init__(self, cur: sqlite3.Cursor):
        self._rows = cur.fetchall() if cur.description is not None else []
        self._i = 0
        self.lastrowid, self.rowcount, self.description = cur.lastrowid, cur.rowcount, cur.description

    def fetchone(self):
        if self._i >= len(self._rows):
            return None
        self._i += 1
        return self._rows[self._i - 1]

    def fetchall(self) -> list:
        rows, self._i = self._rows[self._i:], len(self._rows)
        return rows

    def __iter__(self):
        while (row := self.fetchone()) is not None:
            yield row


class LockedConnection:
    """One sqlite3 connection shared by the event loop, asyncio.to_thread
    workers and the transcriber thread. Python's sqlite3 connection is not
    safe to use from two threads at once (it fails with "InterfaceError: bad
    parameter or other API misuse"), so every statement runs, and is read to
    the end, under one lock. `with conn:` holds the lock for the whole
    transaction."""

    def __init__(self, conn: sqlite3.Connection, lock: threading.RLock):
        object.__setattr__(self, "_conn", conn)
        object.__setattr__(self, "_lock", lock)

    def execute(self, sql: str, params=()) -> _Result:
        with self._lock:
            return _Result(self._conn.execute(sql, params))

    def executemany(self, sql: str, seq) -> _Result:
        with self._lock:
            return _Result(self._conn.executemany(sql, seq))

    def commit(self):
        with self._lock:
            self._conn.commit()

    def rollback(self):
        with self._lock:
            self._conn.rollback()

    def close(self):
        with self._lock:
            self._conn.close()

    def __enter__(self):
        self._lock.acquire()
        try:
            self._conn.__enter__()
        except BaseException:
            self._lock.release()
            raise
        return self

    def __exit__(self, *exc):
        try:
            return self._conn.__exit__(*exc)
        finally:
            self._lock.release()

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def __setattr__(self, name, value):
        with self._lock:
            setattr(self._conn, name, value)


class Store:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        # WAL: the nightly database copy (backup.snapshot_db) and the sqlite3
        # tool can read while the server writes.
        try:
            self._db.execute("PRAGMA journal_mode = WAL")
            self._db.execute("PRAGMA synchronous = NORMAL")
        except sqlite3.OperationalError:
            pass
        # Migrations manage their own transactions (ALTER TABLE included).
        level = self._db.isolation_level
        self._db.isolation_level = None
        try:
            self.schema_version = migrate(self._db, path)
        finally:
            self._db.isolation_level = level
        self._db = LockedConnection(self._db, self._lock)
        self._settings: dict[str, Optional[str]] = {}
        self.reload_settings()

    # ── settings ──────────────────────────────────────────────────────────────
    # Settings are read on hot paths of the event loop (the 1 s status poll,
    # every call), so they are served from memory: a read never waits for the
    # store lock while a worker thread runs a long query. Every write goes
    # through set_setting(); anything that rewrites the table directly (backup
    # restore) calls reload_settings().
    def reload_settings(self) -> None:
        with self._lock:
            self._settings = {r["key"]: r["value"] for r in
                              self._db.execute("SELECT key, value FROM settings")}

    def get_setting(self, key: str) -> Optional[str]:
        return self._settings.get(key)

    def set_setting(self, key: str, value: Optional[str]) -> None:
        with self._lock:
            with self._db:
                if value is None:
                    self._db.execute("DELETE FROM settings WHERE key=?", (key,))
                else:
                    self._db.execute(
                        "INSERT INTO settings(key,value) VALUES(?,?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, str(value)),
                    )
            if value is None:
                self._settings.pop(key, None)
            else:
                self._settings[key] = str(value)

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
                "SELECT tgid, alpha, description, mode, category, encrypted, priority, lockout, edited, local "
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

    def upsert_rr_system(self, data: dict, discard_edits: bool = False) -> int:
        """Insert or refresh a RadioReference system. Local talkgroup flags
        (priority, lockout) are kept, and so is anything you changed in the
        system editor: edited system fields, edited or added sites, edited
        talkgroup fields and talkgroups you added. discard_edits drops all of
        those first, so the system matches RadioReference again."""
        now = time.time()
        with self._lock, self._db:
            row = self._db.execute("SELECT id, edited FROM systems WHERE rr_sid=?", (data["rr_sid"],)).fetchone()
            if row and discard_edits:
                self._db.execute("UPDATE systems SET edited='' WHERE id=?", (row["id"],))
                self._db.execute("DELETE FROM sites WHERE system_id=? AND (edited=1 OR rr_site_id IS NULL)",
                                 (row["id"],))
                self._db.execute("DELETE FROM talkgroups WHERE system_id=? AND local=1", (row["id"],))
                self._db.execute("UPDATE talkgroups SET edited='' WHERE system_id=?", (row["id"],))
                row = {"id": row["id"], "edited": ""}
            if row:
                system_id = row["id"]
                keep = set(filter(None, (row["edited"] or "").split(",")))
                fields = {k: data[k] for k in ("name", "system_type", "flavor", "location", "wacn", "sysid")
                          if k not in keep}
                cols = "".join(f"{k}=?, " for k in fields)
                self._db.execute(f"UPDATE systems SET {cols}updated_at=? WHERE id=?",
                                 (*fields.values(), now, system_id))
            else:
                cur = self._db.execute(
                    """INSERT INTO systems(name, source, rr_sid, system_type, flavor, location, wacn, sysid,
                       created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (data["name"], "radioreference", data["rr_sid"], data["system_type"], data["flavor"],
                     data["location"], data["wacn"], data["sysid"], now, now),
                )
                system_id = cur.lastrowid

            # Sites: keep row ids stable by rr_site_id so an active site stays active.
            # Sites you edited or added stay exactly as you left them.
            existing = {
                r["rr_site_id"]: (r["id"], r["edited"])
                for r in self._db.execute("SELECT id, rr_site_id, edited FROM sites WHERE system_id=? "
                                          "AND rr_site_id IS NOT NULL", (system_id,))
            }
            seen = set()
            for s in data["sites"]:
                site_id, edited = existing.get(s["rr_site_id"], (None, 0))
                if site_id and edited:
                    seen.add(site_id)
                    continue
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
            for site_id, edited in existing.values():
                if site_id not in seen and not edited:
                    self._db.execute("DELETE FROM sites WHERE id=?", (site_id,))

            # Talkgroups: refresh RR fields you haven't edited, keep local
            # priority/lockout, keep talkgroups you added or edited.
            edits = {r["tgid"]: set(filter(None, r["edited"].split(",")))
                     for r in self._db.execute("SELECT tgid, edited FROM talkgroups WHERE system_id=?",
                                               (system_id,))}
            tgids = []
            for t in data["talkgroups"]:
                tgids.append(t["tgid"])
                kept = edits.get(t["tgid"], set())
                upd = [k for k in TG_RR_FIELDS if k not in kept]
                sets = ", ".join(f"{k}=excluded.{k}" for k in upd) or "tgid=tgid"
                self._db.execute(
                    f"""INSERT INTO talkgroups(system_id, tgid, alpha, description, mode, category, encrypted)
                       VALUES(?,?,?,?,?,?,?)
                       ON CONFLICT(system_id, tgid) DO UPDATE SET {sets}, local=0""",
                    (system_id, t["tgid"], t["alpha"], t["description"], t["mode"], t["category"], t["encrypted"]),
                )
            if tgids:
                marks = ",".join("?" * len(tgids))
                self._db.execute(
                    f"DELETE FROM talkgroups WHERE system_id=? AND local=0 AND edited='' AND tgid NOT IN ({marks})",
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

    # ── system editor ─────────────────────────────────────────────────────────
    # Validation (hex, ranges, sanitising) happens in main.py; these write
    # what they are given and remember what you changed on an RR system.
    def create_system(self, fields: dict) -> int:
        now = time.time()
        vals = {k: fields[k] for k in SYSTEM_FIELDS if fields.get(k) is not None}
        vals.setdefault("name", "New system")
        cols = ", ".join(vals)
        with self._lock, self._db:
            return self._db.execute(
                f"INSERT INTO systems({cols}, source, created_at, updated_at) "
                f"VALUES({','.join('?' * len(vals))}, 'manual', ?, ?)",
                (*vals.values(), now, now)).lastrowid

    def edit_system(self, system_id: int, fields: dict) -> bool:
        """Change system fields. On an RR system, the RR fields you change are
        marked edited, so a refresh from RR keeps them."""
        sets = {k: v for k, v in fields.items() if k in SYSTEM_FIELDS and v is not None}
        with self._lock, self._db:
            row = self._db.execute("SELECT * FROM systems WHERE id=?", (system_id,)).fetchone()
            if not row:
                return False
            if not sets:
                return True
            edited = set(filter(None, row["edited"].split(",")))
            if row["rr_sid"] is not None:
                edited |= {k for k, v in sets.items() if k in SYSTEM_RR_FIELDS and row[k] != v}
            self._db.execute(
                f"UPDATE systems SET {''.join(f'{k}=?, ' for k in sets)}edited=?, updated_at=? WHERE id=?",
                (*sets.values(), ",".join(sorted(edited)), time.time(), system_id))
            if "name" in sets and sets["name"] != row["name"]:
                self._rename_in_log(row["name"], sets["name"])
        return True

    def _rename_in_log(self, old: str, new: str) -> None:
        """A saved system was renamed: the call log, incidents and the Claude
        talkgroup choices follow it, so the Calls tab's system filter and the
        talkgroups sent to Claude (matched by system name) keep working.
        Skipped if another saved system already has the old name."""
        if not old or self._db.execute("SELECT 1 FROM systems WHERE name=?", (old,)).fetchone():
            return
        self._db.execute("UPDATE calls SET system=? WHERE system=?", (new, old))
        self._db.execute("UPDATE incidents SET system=? WHERE system=?", (new, old))
        self._db.execute("UPDATE OR REPLACE ai_talkgroups SET system=? WHERE system=?", (new, old))

    def _write_freqs(self, site_id: int, freqs: list[dict]) -> None:
        self._db.execute("DELETE FROM site_freqs WHERE site_id=?", (site_id,))
        self._db.executemany(
            "INSERT INTO site_freqs(site_id, freq_mhz, lcn, use) VALUES(?,?,?,?)",
            [(site_id, f["freq_mhz"], f.get("lcn"), f.get("use") or "") for f in freqs])

    def add_site(self, system_id: int, fields: dict, freqs: list[dict]) -> int:
        vals = {k: fields[k] for k in SITE_FIELDS if k in fields and fields[k] is not None}
        cols = "".join(f", {k}" for k in vals)
        with self._lock, self._db:
            site_id = self._db.execute(
                f"INSERT INTO sites(system_id, edited{cols}) VALUES(?, 1{', ?' * len(vals)})",
                (system_id, *vals.values())).lastrowid
            self._write_freqs(site_id, freqs)
            self._db.execute("UPDATE systems SET updated_at=? WHERE id=?", (time.time(), system_id))
        return site_id

    def edit_site(self, system_id: int, site_id: int, fields: dict, freqs: Optional[list[dict]]) -> bool:
        """Change a site (and, if given, replace its frequency list). Marks it
        edited: a refresh from RR then leaves it as you left it."""
        sets = {k: fields[k] for k in SITE_FIELDS if k in fields}
        with self._lock, self._db:
            if not self._db.execute("SELECT 1 FROM sites WHERE id=? AND system_id=?",
                                    (site_id, system_id)).fetchone():
                return False
            self._db.execute(f"UPDATE sites SET {''.join(f'{k}=?, ' for k in sets)}edited=1 WHERE id=?",
                             (*sets.values(), site_id))
            if freqs is not None:
                self._write_freqs(site_id, freqs)
            self._db.execute("UPDATE systems SET updated_at=? WHERE id=?", (time.time(), system_id))
        return True

    def delete_site(self, system_id: int, site_id: int) -> bool:
        with self._lock, self._db:
            cur = self._db.execute("DELETE FROM sites WHERE id=? AND system_id=?", (site_id, system_id))
        if cur.rowcount and self.get_setting(ACTIVE_SITE) == str(site_id):
            self.set_setting(ACTIVE_SITE, None)
        return cur.rowcount > 0

    def get_talkgroup(self, system_id: int, tgid: int) -> Optional[dict]:
        row = self._db.execute("SELECT * FROM talkgroups WHERE system_id=? AND tgid=?",
                               (system_id, tgid)).fetchone()
        return dict(row) if row else None

    def add_talkgroup(self, system_id: int, tgid: int, fields: dict) -> bool:
        """Add a talkgroup by hand. False if the system already has it."""
        vals = {k: fields[k] for k in TG_RR_FIELDS + ("priority", "lockout") if fields.get(k) is not None}
        cols = "".join(f", {k}" for k in vals)
        with self._lock, self._db:
            cur = self._db.execute(
                f"INSERT OR IGNORE INTO talkgroups(system_id, tgid, local{cols}) VALUES(?, ?, 1{', ?' * len(vals)})",
                (system_id, tgid, *vals.values()))
        return cur.rowcount > 0

    def edit_talkgroup(self, system_id: int, tgid: int, fields: dict) -> bool:
        """Change a talkgroup. RR fields you change are marked edited."""
        sets = {k: v for k, v in fields.items() if k in TG_RR_FIELDS + ("priority", "lockout") and v is not None}
        with self._lock, self._db:
            row = self.get_talkgroup(system_id, tgid)
            if not row:
                return False
            if not sets:
                return True
            edited = set(filter(None, row["edited"].split(",")))
            if not row["local"]:
                edited |= {k for k, v in sets.items() if k in TG_RR_FIELDS and row[k] != v}
            self._db.execute(
                f"UPDATE talkgroups SET {''.join(f'{k}=?, ' for k in sets)}edited=? WHERE system_id=? AND tgid=?",
                (*sets.values(), ",".join(sorted(edited)), system_id, tgid))
        return True

    def bulk_talkgroups(self, system_id: int, tgids: list[int], priority: Optional[int] = None,
                        lockout: Optional[bool] = None) -> int:
        sets, vals = [], []
        if priority is not None:
            sets.append("priority=?"); vals.append(int(priority))
        if lockout is not None:
            sets.append("lockout=?"); vals.append(1 if lockout else 0)
        if not sets or not tgids:
            return 0
        n = 0
        with self._lock, self._db:
            for i in range(0, len(tgids), 500):
                chunk = [int(t) for t in tgids[i:i + 500]]
                n += self._db.execute(
                    f"UPDATE talkgroups SET {', '.join(sets)} WHERE system_id=? "
                    f"AND tgid IN ({','.join('?' * len(chunk))})", (*vals, system_id, *chunk)).rowcount
        return n

    def delete_talkgroup(self, system_id: int, tgid: int) -> bool:
        with self._lock, self._db:
            return self._db.execute("DELETE FROM talkgroups WHERE system_id=? AND tgid=?",
                                    (system_id, tgid)).rowcount > 0

    def locked_talkgroups(self, system_id: int) -> dict[int, str]:
        """Locked-out talkgroups of a saved system: {tgid: name}."""
        return {r["tgid"]: r["alpha"] or r["description"] or str(r["tgid"]) for r in self._db.execute(
            "SELECT tgid, alpha, description FROM talkgroups WHERE system_id=? AND lockout=1", (system_id,))}

    def heard_not_saved(self, system_id: int) -> list[dict]:
        """Talkgroups heard over the air on this system (learned systems linked
        to it) that the saved system doesn't list. Busiest first."""
        with self._lock:
            return [dict(r) for r in self._db.execute(
                """SELECT lt.tgid, MAX(lt.name) AS name, SUM(lt.calls) AS calls, MAX(lt.last_heard) AS last_heard,
                          SUM(lt.enc_calls) AS enc_calls, SUM(lt.clear_calls) AS clear_calls
                   FROM learned_talkgroups lt JOIN learned_systems l ON l.id=lt.lsys_id
                   WHERE l.system_id=? AND lt.tgid NOT IN (SELECT tgid FROM talkgroups WHERE system_id=?)
                   GROUP BY lt.tgid ORDER BY calls DESC, lt.tgid""", (system_id, system_id))]

    def add_heard_talkgroups(self, system_id: int, tgids: Optional[list[int]] = None) -> int:
        """Add heard talkgroups (all, or these) with the names you gave them."""
        heard = self.heard_not_saved(system_id)
        want = None if tgids is None else {int(t) for t in tgids}
        n = 0
        for h in heard:
            if want is not None and h["tgid"] not in want:
                continue
            enc = 2 if h["enc_calls"] and not h["clear_calls"] else 1 if h["enc_calls"] else 0
            n += self.add_talkgroup(system_id, h["tgid"], {"alpha": h["name"] or "", "encrypted": enc})
        return n

    def add_learned_site(self, system_id: int, learned_site_id: int) -> Optional[int]:
        """Copy a site heard over the air into the saved system."""
        row = self._db.execute(
            """SELECT ls.* FROM learned_sites ls JOIN learned_systems l ON l.id=ls.lsys_id
               WHERE ls.id=? AND l.system_id=?""", (learned_site_id, system_id)).fetchone()
        if not row or not row["cc_mhz"]:
            return None
        freqs = [{"freq_mhz": row["cc_mhz"], "use": "d"}] + [
            {"freq_mhz": float(f), "use": "a"} for f in row["alt_cc"].split(",") if f.strip()]
        return self.add_site(system_id, {
            "rfss": str(row["rfss"]), "site_number": str(row["site"]),
            "nac": f"{row['nac']:X}" if row["nac"] else "",
            "description": "Heard over the air"}, freqs)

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
                   "emergency", "node_id", "node_call_id", "quality", "uid")
    # What belongs to one recording (reception) of a call rather than to the
    # call: swapped between rows when a better copy takes over the list row.
    RECEPTION_FIELDS = ("started", "duration", "src", "freq", "muted", "file", "size", "node_id",
                        "node_call_id", "quality", "uid", "synced", "audio_synced")
    # Allowance for where two receivers cut the same transmission (seconds).
    DUP_SLACK = 0.5
    # Two copies of one call: same system and talkgroup, from different
    # boxes, starting within this many seconds of each other.
    DUP_WINDOW = 2.0
    ARCHIVE_PREFIX = "archive:"

    def add_call(self, **call) -> int:
        call.setdefault("uid", uuid.uuid4().hex)
        cols = [k for k in self.CALL_FIELDS if k in call]
        with self._lock, self._db:
            cur = self._db.execute(
                f"INSERT INTO calls({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                tuple(call[k] for k in cols))
            self._link_copy(cur.lastrowid)
        return cur.lastrowid

    @staticmethod
    def _rank(c: dict) -> tuple:
        """How good a copy is: playable audio first, then decode quality,
        then length."""
        return (1 if c.get("file") else 0,
                c["quality"] if c.get("quality") is not None else -1,
                c.get("duration") or 0)

    def _same_call(self, a: dict, b: dict) -> bool:
        """Are a and b the same transmission heard by two boxes? Same system
        and talkgroup (the caller's query), the same source radio when both
        know it, and time spans that overlap (give or take DUP_SLACK)."""
        if a.get("src") and b.get("src") and a["src"] != b["src"]:
            return False
        a0, b0 = a["started"], b["started"]
        a1, b1 = a0 + (a.get("duration") or 0), b0 + (b.get("duration") or 0)
        return a0 < b1 + self.DUP_SLACK and b0 < a1 + self.DUP_SLACK

    def _link_copy(self, call_id: int) -> Optional[int]:
        """If another box already has this call, file the new recording
        under it, then let the better recording be the one shown. Returns
        the id shown. Runs in the caller's transaction (store lock held)."""
        new = self._db.execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchone()
        if new is None or new["tgid"] is None:
            return call_id
        new = dict(new)
        rows = [dict(r) for r in self._db.execute(
            "SELECT * FROM calls WHERE system=? AND tgid=? AND started BETWEEN ? AND ? "
            "AND node_id<>? AND dup_of IS NULL AND id<>? ORDER BY ABS(started-?)",
            (new["system"], new["tgid"], new["started"] - self.DUP_WINDOW, new["started"] + self.DUP_WINDOW,
             new["node_id"], call_id, new["started"]))]
        def free(r):    # one recording per box in a group: a second one from this box is another call
            return self._db.execute("SELECT 1 FROM calls WHERE dup_of=? AND node_id=? LIMIT 1",
                                    (r["id"], new["node_id"])).fetchone() is None
        match = next((r for r in rows if self._same_call(new, r) and free(r)), None)
        if match is None:
            return call_id
        self._db.execute("UPDATE calls SET dup_of=? WHERE id=?", (match["id"], call_id))
        self._db.execute("UPDATE calls SET emergency=MAX(emergency, ?) WHERE id=?",
                         (new["emergency"], match["id"]))
        self._prefer(match["id"])
        return match["id"]

    def _prefer(self, main_id: int) -> None:
        """Make the best recording of a call the one its list row plays. The
        row (its id, transcript, summary, incidents, star) stays; only the
        recording fields swap with the better copy's row."""
        rows = [dict(r) for r in self._db.execute(
            "SELECT * FROM calls WHERE id=? OR dup_of=?", (main_id, main_id))]
        main = next((r for r in rows if r["id"] == main_id), None)
        if main is None or len(rows) < 2:
            return
        best = max(rows, key=lambda r: (self._rank(r), r["id"] == main_id))
        if best["id"] == main_id:
            return
        f = self.RECEPTION_FIELDS
        sets = ", ".join(f"{k}=?" for k in f)
        # Clear the unique keys first so the swap never collides with itself.
        self._db.execute("UPDATE calls SET uid=NULL, node_call_id=NULL WHERE id=?", (best["id"],))
        self._db.execute(f"UPDATE calls SET {sets} WHERE id=?", (*[best[k] for k in f], main_id))
        self._db.execute(f"UPDATE calls SET {sets} WHERE id=?", (*[main[k] for k in f], best["id"]))

    def prefer(self, main_id: int) -> None:
        with self._lock, self._db:
            self._prefer(main_id)

    def call_copies(self, call_id: int) -> list[dict]:
        """Every copy of a call (the one shown first, then the others, best first)."""
        call = self.get_call(call_id)
        if not call:
            return []
        main = call["dup_of"] or call["id"]
        with self._lock:
            rows = [dict(r) for r in self._db.execute(
                "SELECT * FROM calls WHERE id=? OR dup_of=? "
                "ORDER BY dup_of IS NOT NULL, COALESCE(quality,-1) DESC, duration DESC", (main, main))]
        return rows

    def get_call(self, call_id: int) -> Optional[dict]:
        row = self._db.execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchone()
        return dict(row) if row else None

    CALL_SORTS = {
        "newest":   "started DESC",
        "oldest":   "started ASC",
        "longest":  "duration DESC, started DESC",
        "shortest": "duration ASC, started DESC",
    }

    def list_calls(self, tgid: Optional[int] = None, q: str = "", before: Optional[float] = None,
                   since: Optional[float] = None, kept: bool = False, limit: int = 50, *,
                   sort: str = "newest", offset: int = 0, ids: Optional[list[int]] = None,
                   max_limit: int = 500, system: Optional[str] = None,
                   said: str = "") -> list[dict]:
        """Calls, newest first by default. system: only calls heard on the
        system with this name (as OP25/SDRTrunk reported it); None = all.
        said: only calls whose transcript matches (words, "a phrase", pre*)."""
        where, args = [], []
        if said:
            sql, val = self._said_filter(said)
            if sql is None:
                return []
            where.append(sql); args.append(val)
        if system is not None:
            where.append("system=?"); args.append(system)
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
        if ids is not None:
            ids = [int(i) for i in ids][:max_limit]
            where.append(f"id IN ({','.join('?' * len(ids)) or 'NULL'})"); args += ids
        else:
            where.append("dup_of IS NULL")       # other boxes' copies hang under the one shown
        sql = ("SELECT *, (SELECT GROUP_CONCAT(d.node_id) FROM calls d WHERE d.dup_of=calls.id) AS also_by "
               "FROM calls" + (" WHERE " + " AND ".join(where) if where else ""))
        sql += f" ORDER BY {self.CALL_SORTS.get(sort, self.CALL_SORTS['newest'])}, id DESC LIMIT ? OFFSET ?"
        args += [max(1, min(int(limit), max_limit)), max(0, int(offset))]
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, args)]

    def related_calls(self, call_id: int, n: int = 2, same_tg: bool = True,
                      window: float = 600) -> Optional[list[dict]]:
        """The call with up to n calls just before and n just after it, oldest
        first. Neighbours must start within `window` seconds of the call and,
        with same_tg, be on its talkgroup. Always on the call's own system: the
        same talkgroup number on another system is a different talkgroup.
        None if the call does not exist."""
        call = self.get_call(call_id)
        if not call:
            return None
        n = max(0, min(int(n), 10))
        tg = " AND tgid IS ?" if same_tg else ""
        extra = [call["tgid"]] if same_tg else []
        t = call["started"]
        with self._lock:
            before = self._db.execute(
                f"SELECT * FROM calls WHERE id<>? AND dup_of IS NULL AND system=? AND started<=? AND started>=?{tg} "
                "ORDER BY started DESC, id DESC LIMIT ?",
                (call_id, call["system"], t, t - window, *extra, n)).fetchall()
            after = self._db.execute(
                f"SELECT * FROM calls WHERE id<>? AND dup_of IS NULL AND system=? AND started>? AND started<=?{tg} "
                "ORDER BY started ASC, id ASC LIMIT ?",
                (call_id, call["system"], t, t + window, *extra, n)).fetchall()
        return [dict(r) for r in reversed(before)] + [call] + [dict(r) for r in after]

    def call_talkgroups(self, system: Optional[str] = None) -> list[dict]:
        """Talkgroups in the call log (on one system, or all), most recently heard first."""
        sys_sql, args = (" AND system=?", [system]) if system is not None else ("", [])
        with self._lock:
            return [dict(r) for r in self._db.execute(
                f"""SELECT tgid, MAX(tag) AS tag, COUNT(*) AS calls, MAX(started) AS last
                   FROM calls WHERE dup_of IS NULL AND tgid IS NOT NULL{sys_sql}
                   GROUP BY tgid ORDER BY last DESC""", args)]

    def call_systems(self) -> list[dict]:
        """Systems in the call log ('' = calls with no system name), most recently heard first."""
        with self._lock:
            return [dict(r) for r in self._db.execute(
                """SELECT system, COUNT(*) AS calls, MAX(started) AS last
                   FROM calls WHERE dup_of IS NULL GROUP BY system ORDER BY last DESC""")]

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
        """Audio in the recordings folder (archived audio doesn't count)."""
        return self._db.execute(f"SELECT COALESCE(SUM(size),0) FROM calls WHERE {self._HOT}").fetchone()[0]

    _HOT = "file IS NOT NULL AND file NOT LIKE 'archive:%'"

    def drop_copy_audio(self, older_than: float) -> list[str]:
        """Forget the audio of other boxes' copies of a call (not the one
        shown) that started before older_than, as long as the one shown
        still has audio of its own. Returns the files to delete."""
        with self._lock, self._db:
            rows = self._db.execute(
                "SELECT id, file FROM calls c WHERE dup_of IS NOT NULL AND keep=0 AND started<? "
                "AND file IS NOT NULL AND EXISTS (SELECT 1 FROM calls p WHERE p.id=c.dup_of "
                "AND p.file IS NOT NULL)", (older_than,)).fetchall()
            for r in rows:
                self._db.execute("UPDATE calls SET file=NULL, size=0 WHERE id=?", (r["id"],))
        return [r["file"] for r in rows]

    def calls_to_archive(self, older_than: float, limit: int = 200) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute(
                f"SELECT id, file, size, started FROM calls WHERE {self._HOT} AND started<? "
                "ORDER BY started LIMIT ?", (older_than, limit))]

    def set_call_file(self, call_id: int, file: Optional[str], expect: Optional[str] = None) -> bool:
        """Point a call at another audio file. With expect, only if it still
        points at that one (the call could have been deleted meanwhile)."""
        with self._lock, self._db:
            if expect is None:
                cur = self._db.execute("UPDATE calls SET file=? WHERE id=?", (file, call_id))
            else:
                cur = self._db.execute("UPDATE calls SET file=? WHERE id=? AND file=?", (file, call_id, expect))
        return cur.rowcount == 1

    # Calls that belong to a saved incident are kept, like starred calls.
    _UNKEPT = ("keep=0 AND id NOT IN (SELECT ic.call_id FROM incident_calls ic "
               "JOIN incidents i ON i.id=ic.incident_id WHERE i.saved=1)")

    def prune_calls(self, older_than: float, keep_bytes: int,
                    protect_unsent: bool = False) -> list[str]:
        """Forget unstarred calls started before older_than, then drop the audio
        of the oldest unstarred calls until the total is under keep_bytes.
        Calls in a saved incident count as starred. Returns the audio files
        to delete.

        A call is forgotten as a whole, with every box's copy of it, by the
        age of the copy shown. Other boxes' copies lose their audio first
        when space runs short.

        protect_unsent (a node): calls Central doesn't have yet, or not
        their audio, are never touched here, however old or big. (When the
        disk itself is nearly full, new calls are logged without audio
        instead; the call log counts and reports that.)"""
        files = []
        unkept = self._UNKEPT
        guard = f" AND NOT ({self._UNSENT})" if protect_unsent else ""
        with self._lock, self._db:
            old = f"dup_of IS NULL AND {unkept} AND started<?{guard}"
            for r in self._db.execute(f"SELECT file FROM calls WHERE {old} AND file IS NOT NULL", (older_than,)):
                files.append(r["file"])
            self._db.execute(f"DELETE FROM calls WHERE {old}", (older_than,))
            # Copies whose call is gone go with it.
            orphans = "dup_of IS NOT NULL AND dup_of NOT IN (SELECT id FROM calls)"
            for r in self._db.execute(f"SELECT file FROM calls WHERE {orphans} AND file IS NOT NULL"):
                files.append(r["file"])
            self._db.execute(f"DELETE FROM calls WHERE {orphans}")
            total = self._db.execute(
                f"SELECT COALESCE(SUM(size),0) FROM calls WHERE {self._HOT}").fetchone()[0]
            if total > keep_bytes:
                for r in self._db.execute(
                        f"SELECT id, file, size FROM calls WHERE {unkept} AND {self._HOT}{guard} "
                        "ORDER BY dup_of IS NULL, started").fetchall():
                    if total <= keep_bytes:
                        break
                    files.append(r["file"])
                    total -= r["size"]
                    self._db.execute("UPDATE calls SET file=NULL, size=0 WHERE id=?", (r["id"],))
        return files

    def call_stats(self, since: float, bucket: int = 3600, system: Optional[str] = None) -> list[dict]:
        """Calls and airtime per talkgroup per time bucket (local hour by default)."""
        sys_sql, args = (" AND system=?", [system]) if system is not None else ("", [])
        with self._lock:
            return [dict(r) for r in self._db.execute(
                f"""SELECT tgid, MAX(tag) AS tag,
                          CAST((started - ?) / ? AS INTEGER) AS bucket,
                          COUNT(*) AS calls, SUM(duration) AS seconds
                   FROM calls WHERE dup_of IS NULL AND started>=?{sys_sql} GROUP BY tgid, bucket""",
                (since, bucket, since, *args))]

    # ── nodes (Central side) ──────────────────────────────────────────────────
    def add_pairing_code(self, code_hash: str, now: float, expires_at: float) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM pairing_codes WHERE expires_at<?", (now - 86400,))
            self._db.execute("INSERT INTO pairing_codes(code_hash, created_at, expires_at) VALUES(?,?,?)",
                             (code_hash, now, expires_at))

    def use_pairing_code(self, code_hash: str, now: float) -> bool:
        """Spend a pairing code. False if it's unknown, used or expired."""
        with self._lock, self._db:
            cur = self._db.execute(
                "UPDATE pairing_codes SET used_at=? WHERE code_hash=? AND used_at IS NULL AND expires_at>=?",
                (now, code_hash, now))
        return cur.rowcount == 1

    def add_node(self, node_id: str, name: str, url: str, secret_hash: str, version: str,
                 caps: str, now: float) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO nodes(id, name, url, secret_hash, version, caps, paired_at, last_seen) "
                "VALUES(?,?,?,?,?,?,?,?)", (node_id, name, url, secret_hash, version, caps, now, now))

    def get_node(self, node_id: str) -> Optional[dict]:
        with self._lock:
            row = self._db.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone()
        return dict(row) if row else None

    def list_nodes(self) -> list[dict]:
        """Every paired node with how many of its calls are here and its newest call."""
        with self._lock:
            return [dict(r) for r in self._db.execute(
                """SELECT n.*,
                          (SELECT COUNT(*) FROM calls c WHERE c.node_id=n.id) AS calls,
                          (SELECT MAX(started) FROM calls c WHERE c.node_id=n.id) AS last_call
                   FROM nodes n ORDER BY n.revoked, n.name COLLATE NOCASE""")]

    def node_seen(self, node_id: str, now: float, **fields) -> None:
        """Record a request from a node: last_seen plus any of backlog,
        version, url, clock_offset."""
        allowed = {k: v for k, v in fields.items()
                   if k in ("backlog", "version", "url", "clock_offset") and v is not None}
        sets = ", ".join(["last_seen=?"] + [f"{k}=?" for k in allowed])
        with self._lock, self._db:
            self._db.execute(f"UPDATE nodes SET {sets} WHERE id=?", (now, *allowed.values(), node_id))

    def update_node(self, node_id: str, *, name: Optional[str] = None,
                    revoked: Optional[bool] = None) -> bool:
        sets, args = [], []
        if name is not None:
            sets.append("name=?"); args.append(name)
        if revoked is not None:
            sets.append("revoked=?"); args.append(1 if revoked else 0)
        if not sets:
            return self.get_node(node_id) is not None
        with self._lock, self._db:
            cur = self._db.execute(f"UPDATE nodes SET {', '.join(sets)} WHERE id=?", (*args, node_id))
        return cur.rowcount > 0

    def node_reception(self, node_id: str, uid: Optional[str], node_call_id: Optional[int]) -> Optional[dict]:
        """A recording a node already sent: by its uid, or (nodes from
        before uids) by its id on the node."""
        with self._lock:
            if uid:
                row = self._db.execute("SELECT * FROM calls WHERE node_id=? AND uid=?", (node_id, uid)).fetchone()
            else:
                row = self._db.execute("SELECT * FROM calls WHERE node_id=? AND node_call_id=?",
                                       (node_id, node_call_id)).fetchone()
        return dict(row) if row else None

    def set_node_pending_secret(self, node_id: str, pending_hash: Optional[str]) -> bool:
        with self._lock, self._db:
            cur = self._db.execute("UPDATE nodes SET pending_hash=? WHERE id=?", (pending_hash, node_id))
        return cur.rowcount > 0

    def promote_node_secret(self, node_id: str, pending_hash: str) -> bool:
        """The node has the new secret: it becomes the only one."""
        with self._lock, self._db:
            cur = self._db.execute("UPDATE nodes SET secret_hash=pending_hash, pending_hash=NULL "
                                   "WHERE id=? AND pending_hash=?", (node_id, pending_hash))
        return cur.rowcount > 0

    def add_node_call(self, **call) -> Optional[int]:
        """Store a call uploaded by a node. None if it was already here."""
        cols = [k for k in self.CALL_FIELDS if k in call]
        with self._lock, self._db:
            try:
                cur = self._db.execute(
                    f"INSERT INTO calls({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                    tuple(call[k] for k in cols))
            except sqlite3.IntegrityError:
                return None
            self._link_copy(cur.lastrowid)
        return cur.lastrowid

    def attach_node_audio(self, call_id: int, file: str, size: int) -> bool:
        """A node resent audio it couldn't read before: put it on its
        recording (wherever that row is now) and re-pick the best copy."""
        with self._lock, self._db:
            cur = self._db.execute("UPDATE calls SET file=?, size=? WHERE id=? AND file IS NULL",
                                   (file, size, call_id))
            if cur.rowcount != 1:
                return False
            row = self._db.execute("SELECT id, dup_of FROM calls WHERE id=?", (call_id,)).fetchone()
            self._prefer(row["dup_of"] or row["id"])
        return True

    # ── uplink (node side) ────────────────────────────────────────────────────
    _UNSENT = "node_id='local' AND (synced=0 OR (audio_synced=0 AND file IS NOT NULL))"

    def calls_to_send(self, limit: int = 20) -> list[dict]:
        """This box's calls Central doesn't have yet (or not their audio),
        oldest first."""
        with self._lock:
            return [dict(r) for r in self._db.execute(
                f"SELECT * FROM calls WHERE {self._UNSENT} ORDER BY synced, id LIMIT ?", (limit,))]

    def unsent_counts(self) -> dict:
        with self._lock:
            r = self._db.execute(
                "SELECT SUM(synced=0) AS calls, SUM(synced=1 AND audio_synced=0 AND file IS NOT NULL) AS audio, "
                f"COALESCE(SUM(CASE WHEN audio_synced=0 AND {self._HOT} THEN size END), 0) AS bytes "
                "FROM calls WHERE node_id='local'").fetchone()
        return {"calls": r["calls"] or 0, "audio": r["audio"] or 0, "bytes": r["bytes"] or 0}

    def mark_sent(self, call_id: int, uid: str, audio: bool) -> None:
        """Central has this call (and its audio, if audio). Matched on the
        uid too, so a row that was deleted and reused meanwhile isn't marked."""
        with self._lock, self._db:
            self._db.execute(
                "UPDATE calls SET synced=1, audio_synced=CASE WHEN ? OR file IS NULL THEN 1 ELSE audio_synced END "
                "WHERE id=? AND uid=?", (1 if audio else 0, call_id, uid))

    def mark_all_unsent(self) -> None:
        """A new Central (paired again): it has none of our calls."""
        with self._lock, self._db:
            self._db.execute("UPDATE calls SET synced=0, audio_synced=0 WHERE node_id='local'")

    # ── transcripts ───────────────────────────────────────────────────────────
    def has_fts(self) -> bool:
        return self._db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='calls_fts'").fetchone() is not None

    @staticmethod
    def fts_query(text: str) -> str:
        """Turn what someone typed into a safe FTS5 query: every word must
        appear; "quoted words" are a phrase; a trailing * matches a prefix.
        Operators and punctuation are taken literally, never as syntax."""
        out = []
        for m in re.finditer(r'"([^"]*)"|(\S+)', text):
            phrase, word = m.group(1), m.group(2)
            if phrase is not None:
                words = re.findall(r"[\w']+", phrase)
                if words:
                    out.append('"' + " ".join(words) + '"')
                continue
            star = word.endswith("*")
            for w in re.findall(r"[\w']+", word):
                out.append('"' + w + '"')
            if star and out and re.findall(r"[\w']+", word):
                out[-1] += "*"
        return " ".join(out)

    def _said_filter(self, said: str):
        if self.has_fts():
            q = self.fts_query(said)
            if not q:
                return None, None
            return "id IN (SELECT rowid FROM calls_fts WHERE calls_fts MATCH ?)", q
        like = "%" + said.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        return ("id IN (SELECT call_id FROM call_transcripts WHERE text LIKE ? ESCAPE '\\')", like)

    def save_transcript(self, call_id: int, status: str, text: str = "", segments=(),
                        detail: str = "", model: str = "", took: float = 0.0) -> bool:
        """Store (or replace) a call's transcript. False if the call is gone."""
        with self._lock, self._db:
            if not self._db.execute("SELECT 1 FROM calls WHERE id=?", (call_id,)).fetchone():
                return False
            self._db.execute(
                """INSERT INTO call_transcripts(call_id,status,text,segments,detail,model,took,created)
                   VALUES(?,?,?,?,?,?,?,?)
                   ON CONFLICT(call_id) DO UPDATE SET status=excluded.status, text=excluded.text,
                     segments=excluded.segments, detail=excluded.detail, model=excluded.model,
                     took=excluded.took, created=excluded.created""",
                (call_id, status, text, json.dumps(list(segments)), detail[:500], model,
                 round(took, 2), time.time()))
        return True

    def get_transcript(self, call_id: int) -> Optional[dict]:
        row = self._db.execute("SELECT * FROM call_transcripts WHERE call_id=?", (call_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            d["segments"] = json.loads(d["segments"])
        except ValueError:
            d["segments"] = []
        return d

    def transcripts_for(self, ids: list[int]) -> dict[int, dict]:
        """status + text of these calls' transcripts, for the call list."""
        ids = [int(i) for i in ids][:1000]
        if not ids:
            return {}
        with self._lock:
            return {r["call_id"]: {"status": r["status"], "text": r["text"]} for r in self._db.execute(
                f"SELECT call_id, status, text FROM call_transcripts "
                f"WHERE call_id IN ({','.join('?' * len(ids))})", ids)}

    def calls_to_transcribe(self, limit: int = 20, since: Optional[float] = None) -> list[dict]:
        """Calls with audio and no transcript yet, newest first."""
        sql = ("SELECT c.* FROM calls c LEFT JOIN call_transcripts t ON t.call_id=c.id "
               "WHERE t.call_id IS NULL AND c.file IS NOT NULL AND c.dup_of IS NULL")
        args: list = []
        if since is not None:
            sql += " AND c.started>=?"; args.append(since)
        sql += " ORDER BY c.started DESC LIMIT ?"; args.append(max(1, int(limit)))
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, args)]

    def transcript_counts(self) -> dict:
        with self._lock:
            counts = {r["status"]: r["n"] for r in self._db.execute(
                "SELECT status, COUNT(*) AS n FROM call_transcripts GROUP BY status")}
            counts["waiting"] = self._db.execute(
                "SELECT COUNT(*) FROM calls c LEFT JOIN call_transcripts t ON t.call_id=c.id "
                "WHERE t.call_id IS NULL AND c.file IS NOT NULL").fetchone()[0]
        return counts

    def forget_transcripts(self, status: Optional[str] = None) -> int:
        """Drop transcripts (all, or one status) so they are made again."""
        with self._lock, self._db:
            if status:
                cur = self._db.execute("DELETE FROM call_transcripts WHERE status=?", (status,))
            else:
                cur = self._db.execute("DELETE FROM call_transcripts")
        return cur.rowcount

    # ── Claude summaries and incidents (summarize.py) ─────────────────────────
    def calls_to_summarize(self, since: float, limit: int = 500) -> list[dict]:
        """Transcribed calls (with words) since `since` that have no summary
        yet, oldest first, with their transcript text."""
        with self._lock:
            return [dict(r) for r in self._db.execute(
                """SELECT c.*, t.text AS transcript FROM calls c
                   JOIN call_transcripts t ON t.call_id=c.id
                   LEFT JOIN call_summaries s ON s.call_id=c.id
                   WHERE s.call_id IS NULL AND t.status='done' AND c.started>=?
                   ORDER BY c.started LIMIT ?""", (since, max(1, int(limit))))]

    def save_summaries(self, rows: list[dict], model: str = "") -> None:
        """rows: {call_id, status, summary?, detail?}. Calls deleted meanwhile are skipped."""
        now = time.time()
        with self._lock, self._db:
            for r in rows:
                if not self._db.execute("SELECT 1 FROM calls WHERE id=?", (r["call_id"],)).fetchone():
                    continue
                self._db.execute(
                    """INSERT INTO call_summaries(call_id,status,summary,detail,model,created)
                       VALUES(?,?,?,?,?,?) ON CONFLICT(call_id) DO UPDATE SET status=excluded.status,
                       summary=excluded.summary, detail=excluded.detail, model=excluded.model,
                       created=excluded.created""",
                    (r["call_id"], r["status"], (r.get("summary") or "")[:500],
                     (r.get("detail") or "")[:500], model, now))

    def summaries_for(self, ids: list[int]) -> dict[int, dict]:
        """summary + incidents of these calls, for the call list."""
        ids = [int(i) for i in ids][:1000]
        if not ids:
            return {}
        q = ",".join("?" * len(ids))
        out: dict[int, dict] = {}
        with self._lock:
            for r in self._db.execute(
                    f"SELECT call_id, status, summary FROM call_summaries WHERE call_id IN ({q})", ids):
                out[r["call_id"]] = {"summary": r["summary"] if r["status"] == "done" else "",
                                     "incidents": []}
            for r in self._db.execute(
                    f"""SELECT ic.call_id, i.id, i.title, i.kind, i.priority, i.status
                        FROM incident_calls ic JOIN incidents i ON i.id=ic.incident_id
                        WHERE ic.call_id IN ({q}) ORDER BY i.id""", ids):
                out.setdefault(r["call_id"], {"summary": "", "incidents": []})["incidents"].append(
                    {"id": r["id"], "title": r["title"], "kind": r["kind"],
                     "priority": r["priority"], "status": r["status"]})
        return out

    INCIDENT_FIELDS = ("title", "summary", "kind", "priority", "status", "saved", "dismissed", "notes")
    # Fields Claude writes that you can change by hand; once you do, Claude leaves them alone.
    EDITABLE_FIELDS = ("title", "summary", "kind", "priority", "status")

    def add_incident(self, system: str, title: str, first: float, **fields) -> int:
        now = time.time()
        cols = {k: fields[k] for k in self.INCIDENT_FIELDS if k in fields and k != "title"}
        with self._lock, self._db:
            cur = self._db.execute(
                f"INSERT INTO incidents(system,title,first,last,created,updated"
                f"{''.join(',' + k for k in cols)}) VALUES(?,?,?,?,?,?{',?' * len(cols)})",
                (system, title[:200], first, first, now, now, *cols.values()))
        return cur.lastrowid

    def update_incident(self, incident_id: int, *, by_user: bool = False, **fields) -> bool:
        """by_user: you changed it by hand, so Claude won't change those fields back."""
        cols = {k: fields[k] for k in self.INCIDENT_FIELDS if fields.get(k) is not None}
        if not cols:
            return self.get_incident(incident_id) is not None
        with self._lock, self._db:
            if by_user and any(k in self.EDITABLE_FIELDS for k in cols):
                row = self._db.execute("SELECT edited FROM incidents WHERE id=?", (incident_id,)).fetchone()
                if row is not None:
                    have = [f for f in row["edited"].split(",") if f]
                    cols["edited"] = ",".join(have + [k for k in cols if k in self.EDITABLE_FIELDS and k not in have])
            sets = ",".join(f"{k}=?" for k in cols)
            cur = self._db.execute(f"UPDATE incidents SET {sets}, updated=? WHERE id=?",
                                   (*cols.values(), time.time(), incident_id))
        return cur.rowcount > 0

    def bulk_update_incidents(self, ids: list[int], **fields) -> int:
        """Save, unsave, close, reopen, dismiss or restore several incidents at once."""
        n = 0
        for iid in dict.fromkeys(ids):
            n += self.update_incident(iid, by_user=True, **fields)
        return n

    def delete_incidents(self, ids: list[int]) -> int:
        ids = list(dict.fromkeys(int(i) for i in ids))
        if not ids:
            return 0
        with self._lock, self._db:
            cur = self._db.execute(f"DELETE FROM incidents WHERE id IN ({','.join('?' * len(ids))})", ids)
        return cur.rowcount

    def merge_incidents(self, into: int, others: list[int]) -> bool:
        """Move the calls of the other incidents into one, then forget the others.
        The kept incident stays saved if any of them was saved."""
        others = [i for i in dict.fromkeys(others) if i != into]
        with self._lock, self._db:
            if not self._db.execute("SELECT 1 FROM incidents WHERE id=?", (into,)).fetchone():
                return False
            if not others:
                return True
            q = ",".join("?" * len(others))
            self._db.execute(f"INSERT OR IGNORE INTO incident_calls(incident_id, call_id) "
                             f"SELECT ?, call_id FROM incident_calls WHERE incident_id IN ({q})", (into, *others))
            saved = self._db.execute(f"SELECT MAX(saved) FROM incidents WHERE id IN ({q})", others).fetchone()[0]
            notes = [r[0] for r in self._db.execute(
                f"SELECT notes FROM incidents WHERE id IN ({q}) AND notes!='' ORDER BY first", others)]
            self._db.execute(f"DELETE FROM incidents WHERE id IN ({q})", others)
            self._db.execute(
                """UPDATE incidents SET saved=MAX(saved, ?),
                     notes=TRIM(notes || ? ),
                     first=COALESCE((SELECT MIN(c.started) FROM incident_calls ic JOIN calls c ON c.id=ic.call_id
                                     WHERE ic.incident_id=incidents.id), first),
                     last=COALESCE((SELECT MAX(c.started) FROM incident_calls ic JOIN calls c ON c.id=ic.call_id
                                    WHERE ic.incident_id=incidents.id), last),
                     updated=? WHERE id=?""",
                (saved or 0, "".join("\n\n" + n for n in notes), time.time(), into))
        return True

    def link_calls(self, incident_id: int, call_ids: list[int]) -> None:
        with self._lock, self._db:
            if not self._db.execute("SELECT 1 FROM incidents WHERE id=?", (incident_id,)).fetchone():
                return
            for cid in call_ids:
                if self._db.execute("SELECT 1 FROM calls WHERE id=?", (cid,)).fetchone():
                    self._db.execute("INSERT OR IGNORE INTO incident_calls VALUES(?,?)", (incident_id, cid))
            self._respan(incident_id)

    def _respan(self, incident_id: int) -> None:
        """An incident's first/last from the calls in it now. One left with
        no calls keeps the time range it had: it still happened then, and
        it stays on the board (with no calls) until it's deleted or ages out.
        Runs in the caller's transaction."""
        self._db.execute(
            """UPDATE incidents SET
                 first=COALESCE((SELECT MIN(c.started) FROM incident_calls ic JOIN calls c ON c.id=ic.call_id
                                 WHERE ic.incident_id=incidents.id), first),
                 last=COALESCE((SELECT MAX(c.started) FROM incident_calls ic JOIN calls c ON c.id=ic.call_id
                                WHERE ic.incident_id=incidents.id), last),
                 updated=? WHERE id=?""", (time.time(), incident_id))

    def save_ai_batch(self, system: str, new: dict, updates: list, links: list,
                      summaries: list[dict], model: str) -> None:
        """One Claude answer, stored in one transaction (summarize.apply):
        new incidents {key: fields}, updates [(incident id, fields)], links
        [(key or incident id, call ids)], then the call summaries. Calls and
        incidents deleted while the request was out are skipped, so the
        batch is never sent (and paid for) twice."""
        now = time.time()
        with self._lock, self._db:
            ids: dict = {}
            for key, f in new.items():
                ids[key] = self._db.execute(
                    "INSERT INTO incidents(system,title,summary,kind,priority,first,last,created,updated) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (system, f["title"][:200], f["summary"], f["kind"], f["priority"],
                     f["first"], f["first"], now, now)).lastrowid
            for iid, fields in updates:
                # Claude may change what an incident says, never whether you saved or dismissed it.
                # Nor anything you changed by hand.
                row = self._db.execute("SELECT edited FROM incidents WHERE id=?", (iid,)).fetchone()
                mine = set((row["edited"] if row else "").split(","))
                cols = {k: v for k, v in fields.items()
                        if k in self.EDITABLE_FIELDS and k not in mine and v is not None}
                if cols:
                    self._db.execute(
                        f"UPDATE incidents SET {','.join(f'{k}=?' for k in cols)}, updated=? WHERE id=?",
                        (*cols.values(), now, iid))
            for ref, cids in links:
                iid = ids.get(ref) if isinstance(ref, str) else ref
                if iid is None or not self._db.execute("SELECT 1 FROM incidents WHERE id=?", (iid,)).fetchone():
                    continue
                for cid in cids:
                    if self._db.execute("SELECT 1 FROM calls WHERE id=?", (cid,)).fetchone():
                        self._db.execute("INSERT OR IGNORE INTO incident_calls VALUES(?,?)", (iid, cid))
                self._db.execute(
                    """UPDATE incidents SET
                         first=COALESCE((SELECT MIN(c.started) FROM incident_calls ic JOIN calls c ON c.id=ic.call_id
                                         WHERE ic.incident_id=incidents.id), first),
                         last=COALESCE((SELECT MAX(c.started) FROM incident_calls ic JOIN calls c ON c.id=ic.call_id
                                        WHERE ic.incident_id=incidents.id), last),
                         updated=? WHERE id=?""", (now, iid))
            for r in summaries:
                if not self._db.execute("SELECT 1 FROM calls WHERE id=?", (r["call_id"],)).fetchone():
                    continue
                self._db.execute(
                    """INSERT INTO call_summaries(call_id,status,summary,detail,model,created)
                       VALUES(?,?,?,?,?,?) ON CONFLICT(call_id) DO UPDATE SET status=excluded.status,
                       summary=excluded.summary, detail=excluded.detail, model=excluded.model,
                       created=excluded.created""",
                    (r["call_id"], r["status"], (r.get("summary") or "")[:500],
                     (r.get("detail") or "")[:500], model, now))

    def move_call(self, from_id: int, call_id: int, to_id: int) -> bool:
        """Move a call from one incident to another, all or nothing: if
        either incident (or the link) is gone, nothing changes. Both
        incidents' time ranges follow."""
        if from_id == to_id:
            return False
        with self._lock, self._db:
            if not (self._db.execute("SELECT 1 FROM incident_calls WHERE incident_id=? AND call_id=?",
                                     (from_id, call_id)).fetchone()
                    and self._db.execute("SELECT 1 FROM incidents WHERE id=?", (to_id,)).fetchone()):
                return False
            self._db.execute("INSERT OR IGNORE INTO incident_calls VALUES(?,?)", (to_id, call_id))
            self._db.execute("DELETE FROM incident_calls WHERE incident_id=? AND call_id=?", (from_id, call_id))
            self._respan(to_id)
            self._respan(from_id)
        return True

    def unlink_call(self, incident_id: int, call_id: int) -> bool:
        with self._lock, self._db:
            cur = self._db.execute("DELETE FROM incident_calls WHERE incident_id=? AND call_id=?",
                                   (incident_id, call_id))
            if cur.rowcount:
                self._respan(incident_id)
        return cur.rowcount > 0

    def get_incident(self, incident_id: int) -> Optional[dict]:
        row = self._db.execute("SELECT * FROM incidents WHERE id=?", (incident_id,)).fetchone()
        return dict(row) if row else None

    # Board columns: open (live, saved or not), saved (closed and kept),
    # closed (closed, not saved) and dismissed (the archive). active is
    # everything not dismissed; all is everything.
    INCIDENT_VIEWS = ("open", "saved", "closed", "dismissed", "active", "all")
    BOARD_VIEWS = ("open", "saved", "closed", "dismissed")

    def _incident_where(self, system, since, status, view, q, kind=None, priority=None,
                        tgid=None) -> tuple[list[str], list]:
        where, args = [], []
        if system is not None:
            where.append("i.system=?"); args.append(system)
        if since is not None:
            where.append("i.last>=?"); args.append(since)
        if status:
            where.append("i.status=?"); args.append(status)
        if kind:
            where.append("i.kind=?"); args.append(kind)
        if priority:
            where.append("i.priority=?"); args.append(priority)
        if tgid is not None:
            where.append("i.id IN (SELECT ic4.incident_id FROM incident_calls ic4 JOIN calls c4 "
                         "ON c4.id=ic4.call_id WHERE c4.tgid=?)"); args.append(int(tgid))
        where += {
            "active": ["i.dismissed=0"],
            "open": ["i.dismissed=0", "i.status='open'"],
            "saved": ["i.dismissed=0", "i.status='closed'", "i.saved=1"],
            "closed": ["i.dismissed=0", "i.status='closed'", "i.saved=0"],
            "dismissed": ["i.dismissed>0"],
        }.get(view, [])
        q = (q or "").strip()[:200]
        if q:
            like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            ors = ["i.title LIKE ? ESCAPE '\\'", "i.summary LIKE ? ESCAPE '\\'", "i.notes LIKE ? ESCAPE '\\'",
                   "i.id IN (SELECT ic2.incident_id FROM incident_calls ic2 JOIN calls c2 ON c2.id=ic2.call_id "
                   "WHERE c2.tag LIKE ? ESCAPE '\\' OR CAST(c2.tgid AS TEXT)=?)"]
            args += [like, like, like, like, q]
            said_sql, said_val = self._said_filter(q)
            if said_sql is not None:
                ors.append("i.id IN (SELECT ic3.incident_id FROM incident_calls ic3 WHERE ic3.call_id IN "
                           f"(SELECT id FROM calls WHERE {said_sql}))")
                args.append(said_val)
            where.append("(" + " OR ".join(ors) + ")")
        return where, args

    def list_incidents(self, system: Optional[str] = None, since: Optional[float] = None,
                       status: Optional[str] = None, limit: int = 100, *,
                       view: str = "all", q: str = "", offset: int = 0, kind: Optional[str] = None,
                       priority: Optional[str] = None, tgid: Optional[int] = None,
                       sort: str = "recent") -> list[dict]:
        """Incidents with their talkgroups and call count.

        view: a board column (open, saved, closed, dismissed), active (not
           dismissed) or all.
        q: words in the title, summary or notes, a talkgroup name, or what
           was said in one of its calls (transcript search, like the Calls tab's).
        sort: recent (last call first), priority (high first, then recent)
           or calls (most calls first)."""
        where, args = self._incident_where(system, since, status, view, q, kind, priority, tgid)
        order = {
            "priority": "CASE i.priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END, i.last DESC",
            "calls": "calls DESC, i.last DESC",
        }.get(sort, "i.last DESC")
        sql = ("""SELECT i.*, COUNT(c.id) AS calls,
                         GROUP_CONCAT(DISTINCT COALESCE(NULLIF(c.tag,''), 'TG ' || c.tgid)) AS talkgroups
                  FROM incidents i LEFT JOIN incident_calls ic ON ic.incident_id=i.id
                  LEFT JOIN calls c ON c.id=ic.call_id""" +
               (" WHERE " + " AND ".join(where) if where else "") +
               f" GROUP BY i.id ORDER BY {order}, i.id DESC LIMIT ? OFFSET ?")
        args += [max(1, min(int(limit), 500)), max(0, int(offset))]
        with self._lock:
            rows = [dict(r) for r in self._db.execute(sql, args)]
        for r in rows:
            r["talkgroups"] = [t for t in (r["talkgroups"] or "").split(",") if t]
        return rows

    def incident_counts(self, system: Optional[str] = None, *, since: Optional[float] = None,
                        q: str = "", kind: Optional[str] = None, priority: Optional[str] = None,
                        tgid: Optional[int] = None, new_since: Optional[float] = None) -> dict:
        """How many incidents each board column holds, with the same filters
        as the list. since applies to closed and dismissed only (open ones are
        live, saved ones are kept on purpose). total and active ignore filters;
        new counts those (not dismissed) made after new_since."""
        out = {}
        with self._lock:
            sys_sql, sargs = (" WHERE system=?", [system]) if system is not None else ("", [])
            r = self._db.execute(
                f"SELECT COUNT(*) AS total, COALESCE(SUM(dismissed=0),0) AS active FROM incidents{sys_sql}",
                sargs).fetchone()
            out.update(dict(r))
            if new_since is not None:
                out["new"] = self._db.execute(
                    f"SELECT COUNT(*) FROM incidents WHERE dismissed=0 AND created>?{sys_sql.replace(' WHERE', ' AND')}",
                    [new_since, *sargs]).fetchone()[0]
            for v in self.BOARD_VIEWS:
                where, args = self._incident_where(system, since if v in ("closed", "dismissed") else None,
                                                   None, v, q, kind, priority, tgid)
                out[v] = self._db.execute("SELECT COUNT(*) FROM incidents i WHERE " + " AND ".join(where),
                                          args).fetchone()[0]
        return out

    def incident_facets(self, system: Optional[str] = None) -> dict:
        """Kinds and talkgroups that incidents (not dismissed) have, for the board's filters."""
        sys_sql, args = (" AND i.system=?", [system]) if system is not None else ("", [])
        with self._lock:
            kinds = [dict(r) for r in self._db.execute(
                f"SELECT kind, COUNT(*) AS n FROM incidents i WHERE dismissed=0{sys_sql} GROUP BY kind ORDER BY n DESC",
                args)]
            tgs = [dict(r) for r in self._db.execute(
                f"""SELECT c.tgid, MAX(c.tag) AS tag, COUNT(DISTINCT i.id) AS n FROM incidents i
                    JOIN incident_calls ic ON ic.incident_id=i.id JOIN calls c ON c.id=ic.call_id
                    WHERE i.dismissed=0{sys_sql} GROUP BY c.tgid ORDER BY n DESC, c.tgid LIMIT 200""", args)]
        return {"kinds": kinds, "talkgroups": tgs}

    def incident_call_ids(self, incident_id: int) -> list[int]:
        with self._lock:
            return [r[0] for r in self._db.execute(
                "SELECT ic.call_id FROM incident_calls ic JOIN calls c ON c.id=ic.call_id "
                "WHERE ic.incident_id=? ORDER BY c.started", (incident_id,))]

    def delete_incident(self, incident_id: int) -> bool:
        with self._lock, self._db:
            cur = self._db.execute("DELETE FROM incidents WHERE id=?", (incident_id,))
        return cur.rowcount > 0

    def prune_incidents(self, older_than: Optional[float]) -> int:
        """Forget incidents (not saved ones) last active before older_than.
        None keeps them all. An incident outlives its calls if incidents are
        kept longer than calls: its title and summary stay readable."""
        if older_than is None:
            return 0
        with self._lock, self._db:
            cur = self._db.execute("DELETE FROM incidents WHERE saved=0 AND last<?", (older_than,))
        return cur.rowcount

    def ai_talkgroup_choices(self) -> dict[tuple[str, int], bool]:
        with self._lock:
            return {(r["system"], r["tgid"]): bool(r["send"])
                    for r in self._db.execute("SELECT * FROM ai_talkgroups")}

    def set_ai_talkgroup(self, system: str, tgid: int, send: Optional[bool]) -> None:
        """send None: back to the default (follow priority)."""
        with self._lock, self._db:
            if send is None:
                self._db.execute("DELETE FROM ai_talkgroups WHERE system=? AND tgid=?", (system, tgid))
            else:
                self._db.execute(
                    "INSERT INTO ai_talkgroups VALUES(?,?,?) ON CONFLICT(system,tgid) "
                    "DO UPDATE SET send=excluded.send", (system, tgid, 1 if send else 0))

    def priority_talkgroups(self, max_priority: int) -> dict[str, set[int]]:
        """Saved systems' talkgroups at this priority or higher (1 is highest), by system name."""
        out: dict[str, set[int]] = {}
        with self._lock:
            for r in self._db.execute(
                    "SELECT s.name, t.tgid FROM talkgroups t JOIN systems s ON s.id=t.system_id "
                    "WHERE t.priority<=? AND t.lockout=0", (max_priority,)):
                out.setdefault(r["name"], set()).add(r["tgid"])
        return out

    def add_ai_usage(self, day: str, model: str, input_tokens: int, output_tokens: int,
                     cost: float) -> None:
        with self._lock, self._db:
            self._db.execute(
                """INSERT INTO ai_usage VALUES(?,?,1,?,?,?) ON CONFLICT(day,model) DO UPDATE SET
                   requests=requests+1, input_tokens=input_tokens+excluded.input_tokens,
                   output_tokens=output_tokens+excluded.output_tokens,
                   cost_usd=cost_usd+excluded.cost_usd""",
                (day, model, int(input_tokens), int(output_tokens), float(cost)))

    def ai_usage_since(self, day: str) -> dict:
        with self._lock:
            r = self._db.execute(
                "SELECT COALESCE(SUM(requests),0) AS requests, COALESCE(SUM(input_tokens),0) AS input_tokens, "
                "COALESCE(SUM(output_tokens),0) AS output_tokens, COALESCE(SUM(cost_usd),0) AS cost_usd "
                "FROM ai_usage WHERE day>=?", (day,)).fetchone()
        return dict(r)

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

    # ── learned over the air (server/learner.py) ─────────────────────────────
    @staticmethod
    def _hex_int(v) -> Optional[int]:
        v = (str(v or "")).strip().lower().removeprefix("0x")
        try:
            return int(v, 16) if v else None
        except ValueError:
            return None

    def saved_system_for(self, wacn: int, sysid: int) -> Optional[int]:
        """The saved system with this WACN and system ID, if there is one."""
        for r in self._db.execute("SELECT id, wacn, sysid FROM systems"):
            if self._hex_int(r["wacn"]) == wacn and self._hex_int(r["sysid"]) == sysid:
                return r["id"]
        return None

    def learned_system(self, wacn: int, sysid: int, nac: int = 0, now: Optional[float] = None,
                       source: str = "passive", link_to: Optional[int] = None) -> int:
        """Find or create the learned system for WACN + system ID; refresh its
        last_seen and NAC. A new one is linked to the saved system with the
        same IDs, else to link_to (the saved system OP25 is running)."""
        now = time.time() if now is None else now
        with self._lock, self._db:
            row = self._db.execute("SELECT id, system_id FROM learned_systems WHERE wacn=? AND sysid=?",
                                   (wacn, sysid)).fetchone()
            if row:
                self._db.execute("UPDATE learned_systems SET last_seen=?, nac=CASE WHEN ?>0 THEN ? ELSE nac END "
                                 "WHERE id=?", (now, nac, nac, row["id"]))
                lsys_id, linked = row["id"], row["system_id"]
            else:
                lsys_id = self._db.execute(
                    "INSERT INTO learned_systems(wacn, sysid, nac, source, first_seen, last_seen) "
                    "VALUES(?,?,?,?,?,?)", (wacn, sysid, nac, source, now, now)).lastrowid
                linked = None
            if linked is None:
                target = self.saved_system_for(wacn, sysid)
                if target is None and link_to is not None:
                    # Only a saved system that doesn't name a different WACN/system ID.
                    row = self._db.execute("SELECT wacn, sysid FROM systems WHERE id=?", (link_to,)).fetchone()
                    if row and self._hex_int(row["wacn"]) in (None, 0, wacn) \
                            and self._hex_int(row["sysid"]) in (None, 0, sysid):
                        target = link_to
                if target is not None:
                    self._db.execute("UPDATE learned_systems SET system_id=? WHERE id=?", (target, lsys_id))
        return lsys_id

    def link_learned_system(self, lsys_id: int, system_id: Optional[int]) -> None:
        with self._lock, self._db:
            self._db.execute("UPDATE learned_systems SET system_id=? WHERE id=?", (system_id, lsys_id))

    def get_learned_system(self, lsys_id: int) -> Optional[dict]:
        row = self._db.execute("SELECT * FROM learned_systems WHERE id=?", (lsys_id,)).fetchone()
        return dict(row) if row else None

    def learned_system_for_saved(self, system_id: int) -> Optional[dict]:
        row = self._db.execute("SELECT * FROM learned_systems WHERE system_id=? ORDER BY last_seen DESC LIMIT 1",
                               (system_id,)).fetchone()
        return dict(row) if row else None

    def list_learned_systems(self) -> list[dict]:
        with self._lock:
            rows = [dict(r) for r in self._db.execute(
                """SELECT l.*, s.name AS saved_name, s.rr_sid AS saved_rr_sid,
                          (SELECT COUNT(*) FROM learned_sites WHERE lsys_id=l.id) AS site_count,
                          (SELECT COUNT(*) FROM learned_talkgroups WHERE lsys_id=l.id) AS talkgroup_count,
                          (SELECT COUNT(*) FROM learned_units WHERE lsys_id=l.id) AS unit_count
                   FROM learned_systems l LEFT JOIN systems s ON s.id=l.system_id
                   ORDER BY l.last_seen DESC""")]
        return rows

    def set_learned_rr(self, lsys_id: int, report: Optional[dict]) -> None:
        """Keep the last RadioReference check of a learned system."""
        with self._lock, self._db:
            if report is None:
                self._db.execute("UPDATE learned_systems SET rr_sid=NULL, rr_name='', rr_status='', "
                                 "rr_checked=NULL, rr_report='' WHERE id=?", (lsys_id,))
            else:
                self._db.execute(
                    "UPDATE learned_systems SET rr_sid=?, rr_name=?, rr_status=?, rr_checked=?, rr_report=? "
                    "WHERE id=?",
                    (report.get("rr_sid"), report.get("rr_name", ""), report.get("status", ""),
                     report.get("checked", time.time()), json.dumps(report), lsys_id))

    def rr_sids_for(self, wacn: int, sysid: int) -> list[int]:
        """RadioReference ids of saved systems with this WACN and system ID."""
        return [r["rr_sid"] for r in self._db.execute(
                    "SELECT rr_sid, wacn, sysid FROM systems WHERE rr_sid IS NOT NULL")
                if self._hex_int(r["sysid"]) == sysid and self._hex_int(r["wacn"]) in (None, wacn)]

    def learned_voice_freqs(self, lsys_id: int) -> list[float]:
        """Voice frequencies learn mode tied to this system."""
        return [r[0] for r in self._db.execute(
            "SELECT DISTINCT freq_mhz FROM learn_candidates WHERE lsys_id=? AND verdict='voice' ORDER BY freq_mhz",
            (lsys_id,))]

    def learned_site(self, lsys_id: int, rfss: int, site: int, cc_mhz: Optional[float],
                     alt_cc: list[float], source: str, now: Optional[float] = None,
                     verified: bool = False, decode_rate: Optional[float] = None, nac: int = 0) -> None:
        """Record a site. A site we decoded ourselves stays 'decoded' even when
        another site later announces it as adjacent. nac is the NAC heard on
        this site's own control channel (only known for a decoded site)."""
        now = time.time() if now is None else now
        alt = ",".join(f"{f:.5f}".rstrip("0").rstrip(".") for f in alt_cc)
        with self._lock, self._db:
            row = self._db.execute("SELECT id, source FROM learned_sites WHERE lsys_id=? AND rfss=? AND site=?",
                                   (lsys_id, rfss, site)).fetchone()
            if row is None:
                self._db.execute(
                    "INSERT INTO learned_sites(lsys_id, rfss, site, cc_mhz, alt_cc, source, first_seen, last_seen, "
                    "last_verified, decode_rate, nac) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (lsys_id, rfss, site, cc_mhz, alt, source, now, now,
                     now if verified else None, decode_rate if verified else None, nac or 0))
                return
            keep_source = row["source"] == "decoded" and source != "decoded"
            sets = ["last_seen=?"]
            vals: list = [now]
            if cc_mhz:
                sets.append("cc_mhz=?"); vals.append(cc_mhz)
            if alt and not keep_source:
                sets.append("alt_cc=?"); vals.append(alt)
            if not keep_source:
                sets.append("source=?"); vals.append(source)
            if nac:
                sets.append("nac=?"); vals.append(nac)
            if verified:
                sets.append("last_verified=?"); vals.append(now)
                if decode_rate is not None:
                    sets.append("decode_rate=?"); vals.append(decode_rate)
            self._db.execute(f"UPDATE learned_sites SET {', '.join(sets)} WHERE id=?", (*vals, row["id"]))

    def list_learned_sites(self, lsys_id: int) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute(
                "SELECT * FROM learned_sites WHERE lsys_id=? ORDER BY rfss, site", (lsys_id,))]

    def learned_call(self, lsys_id: int, tgid: int, now: float, hour: int) -> None:
        """A call started on tgid: count it and its local hour."""
        with self._lock, self._db:
            row = self._db.execute("SELECT hours FROM learned_talkgroups WHERE lsys_id=? AND tgid=?",
                                   (lsys_id, tgid)).fetchone()
            hours = [0] * 24
            if row and row["hours"]:
                try:
                    hours = [int(x) for x in row["hours"].split(",")][:24] + [0] * 24
                    hours = hours[:24]
                except ValueError:
                    hours = [0] * 24
            hours[hour % 24] += 1
            text = ",".join(map(str, hours))
            self._db.execute(
                """INSERT INTO learned_talkgroups(lsys_id, tgid, first_heard, last_heard, calls, hours)
                   VALUES(?,?,?,?,1,?)
                   ON CONFLICT(lsys_id, tgid) DO UPDATE SET last_heard=excluded.last_heard,
                     calls=calls+1, hours=excluded.hours""",
                (lsys_id, tgid, now, now, text))

    def learned_call_end(self, lsys_id: int, tgid: int, now: float, encrypted: Optional[bool],
                         units: list[int]) -> None:
        """A call ended: note whether it was encrypted (None: never followed,
        so unknown) and the radio units heard on it."""
        with self._lock, self._db:
            col = {True: "enc_calls", False: "clear_calls"}.get(encrypted)
            self._db.execute(
                f"UPDATE learned_talkgroups SET last_heard=?{f', {col}={col}+1' if col else ''} "
                "WHERE lsys_id=? AND tgid=?", (now, lsys_id, tgid))
            for unit in units:
                row = self._db.execute("SELECT talkgroups FROM learned_units WHERE lsys_id=? AND unit=?",
                                       (lsys_id, unit)).fetchone()
                tgs = [t for t in (row["talkgroups"].split(",") if row and row["talkgroups"] else []) if t]
                if str(tgid) in tgs:
                    tgs.remove(str(tgid))
                tgs = ([str(tgid)] + tgs)[:20]
                self._db.execute(
                    """INSERT INTO learned_units(lsys_id, unit, first_heard, last_heard, calls, talkgroups)
                       VALUES(?,?,?,?,1,?)
                       ON CONFLICT(lsys_id, unit) DO UPDATE SET last_heard=excluded.last_heard,
                         calls=calls+1, talkgroups=excluded.talkgroups""",
                    (lsys_id, unit, now, now, ",".join(tgs)))

    def learned_talkgroups(self, lsys_id: int, unknown_only: bool = False,
                           include_hidden: bool = False, limit: int = 500) -> list[dict]:
        """Talkgroups heard on a learned system. unknown_only leaves out any
        with a name, here or in the linked saved system. Each row carries the
        newest call with saved audio (latest_call), for a quick listen."""
        lsys = self.get_learned_system(lsys_id)
        if not lsys:
            return []
        named: set[int] = set()
        if lsys["system_id"] is not None:
            named = {t["tgid"] for t in self.list_talkgroups(lsys["system_id"])
                     if (t["alpha"] or t["description"]).strip()}
        where = ["lsys_id=?"]
        if unknown_only:
            where.append("name=''")
        if not include_hidden:
            where.append("hidden=0")
        sql = (f"""SELECT lt.*,
                     (SELECT id FROM calls c WHERE c.tgid=lt.tgid AND c.file IS NOT NULL
                      ORDER BY c.started DESC LIMIT 1) AS latest_call
                   FROM learned_talkgroups lt WHERE {' AND '.join(where)}
                   ORDER BY (enc_calls>0 AND clear_calls=0), calls DESC, tgid LIMIT ?""")
        with self._lock:
            rows = [dict(r) for r in self._db.execute(sql, (lsys_id, max(1, min(int(limit), 5000))))]
        out = []
        for r in rows:
            if unknown_only and r["tgid"] in named:
                continue
            r["encrypted_only"] = bool(r["enc_calls"] and not r["clear_calls"])
            r["hours"] = [int(x) for x in r["hours"].split(",")] if r["hours"] else [0] * 24
            out.append(r)
        return out

    def update_learned_talkgroup(self, lsys_id: int, tgid: int, name: Optional[str] = None,
                                 hidden: Optional[bool] = None) -> bool:
        sets, vals = [], []
        if name is not None:
            sets.append("name=?"); vals.append(name)
        if hidden is not None:
            sets.append("hidden=?"); vals.append(1 if hidden else 0)
        if not sets:
            return False
        with self._lock, self._db:
            cur = self._db.execute(f"UPDATE learned_talkgroups SET {', '.join(sets)} WHERE lsys_id=? AND tgid=?",
                                   (*vals, lsys_id, tgid))
        return cur.rowcount > 0

    def learned_names_for_saved(self, system_id: int) -> dict[int, str]:
        """Names you gave learned talkgroups of the systems linked to a saved
        system. They go into OP25's tags file next to the saved names."""
        with self._lock:
            return {r["tgid"]: r["name"] for r in self._db.execute(
                """SELECT lt.tgid, lt.name FROM learned_talkgroups lt
                   JOIN learned_systems l ON l.id=lt.lsys_id
                   WHERE l.system_id=? AND lt.name!=''""", (system_id,))}

    def list_learned_units(self, lsys_id: int, limit: int = 500) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute(
                "SELECT * FROM learned_units WHERE lsys_id=? ORDER BY last_heard DESC LIMIT ?",
                (lsys_id, max(1, min(int(limit), 5000))))]

    def prune_candidates(self, older_than: float) -> int:
        with self._lock, self._db:
            return self._db.execute("DELETE FROM learn_candidates WHERE created<?", (older_than,)).rowcount

    def learned_sites_for_saved(self, system_id: int) -> list[dict]:
        """Sites learned for the systems linked to a saved system, newest first."""
        with self._lock:
            return [dict(r) for r in self._db.execute(
                """SELECT ls.* FROM learned_sites ls JOIN learned_systems l ON l.id=ls.lsys_id
                   WHERE l.system_id=? ORDER BY ls.rfss, ls.site""", (system_id,))]

    def fallback_control_channels(self, system_id: int, exclude: list[float] = ()) -> list[dict]:
        """Control channels learned for a saved system that it doesn't list
        itself: secondaries of decoded sites first, then sites announced as
        adjacent, most recently heard first. [{"mhz", "rfss", "site", "kind"}]"""
        out, seen = [], {round(f, 5) for f in exclude}
        sites = sorted(self.learned_sites_for_saved(system_id),
                       key=lambda x: (x["source"] != "decoded", -(x["last_seen"] or 0)))
        for site in sites:
            freqs = []
            if site["cc_mhz"]:
                freqs.append((site["cc_mhz"], "primary"))
            freqs += [(float(f), "secondary") for f in site["alt_cc"].split(",") if f.strip()]
            for mhz, kind in freqs:
                if round(mhz, 5) in seen:
                    continue
                seen.add(round(mhz, 5))
                out.append({"mhz": mhz, "rfss": site["rfss"], "site": site["site"],
                            "kind": kind, "source": site["source"]})
        return out

    def save_candidates(self, run_id: str, cands: list[dict], now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        with self._lock, self._db:
            for c in cands:
                self._db.execute(
                    """INSERT INTO learn_candidates(run_id, freq_mhz, power_db, duty, created)
                       VALUES(?,?,?,?,?)
                       ON CONFLICT(run_id, freq_mhz) DO UPDATE SET power_db=excluded.power_db,
                         duty=excluded.duty""",
                    (run_id, c["freq_mhz"], c.get("power_db"), c.get("duty"), now))

    def set_candidate_verdict(self, run_id: str, freq_mhz: float, verdict: str,
                              lsys_id: Optional[int] = None, now: Optional[float] = None,
                              detail: str = "") -> None:
        with self._lock, self._db:
            self._db.execute(
                "UPDATE learn_candidates SET verdict=?, lsys_id=?, detail=?, checked_at=? "
                "WHERE run_id=? AND freq_mhz=?",
                (verdict, lsys_id, detail or "", time.time() if now is None else now, run_id, freq_mhz))

    def list_candidates(self, run_id: str) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute(
                "SELECT * FROM learn_candidates WHERE run_id=? ORDER BY power_db DESC", (run_id,))]

    def save_learned_as_system(self, lsys_id: int, name: str) -> int:
        """Make a saved system from what was learned: one site per learned
        site (its control channel first, secondaries as alternates), and
        every talkgroup you named. Links the learned system to it."""
        lsys = self.get_learned_system(lsys_id)
        if not lsys:
            raise KeyError(lsys_id)
        sites = [s for s in self.list_learned_sites(lsys_id) if s["cc_mhz"]]
        # Sites we decoded first, then announced ones.
        sites.sort(key=lambda s: (s["source"] != "decoded", s["rfss"], s["site"]))
        now = time.time()
        with self._lock, self._db:
            system_id = self._db.execute(
                """INSERT INTO systems(name, source, system_type, wacn, sysid, created_at, updated_at)
                   VALUES(?,?,?,?,?,?,?)""",
                (name, "learned", "Project 25", f"{lsys['wacn']:X}", f"{lsys['sysid']:X}", now, now)).lastrowid
            for s in sites:
                site_id = self._db.execute(
                    "INSERT INTO sites(system_id, site_number, rfss, nac, description) VALUES(?,?,?,?,?)",
                    (system_id, str(s["site"]), str(s["rfss"]), f"{s['nac']:X}" if s["nac"] else "",
                     "Learned over the air" if s["source"] == "decoded" else "Announced by a neighbour")).lastrowid
                freqs = [(s["cc_mhz"], "d")] + [(float(f), "a") for f in s["alt_cc"].split(",") if f.strip()]
                self._db.executemany("INSERT INTO site_freqs(site_id, freq_mhz, use) VALUES(?,?,?)",
                                     [(site_id, f, u) for f, u in freqs])
            for r in self._db.execute("SELECT tgid, name FROM learned_talkgroups WHERE lsys_id=? AND name!=''",
                                      (lsys_id,)).fetchall():
                self._db.execute("INSERT INTO talkgroups(system_id, tgid, alpha) VALUES(?,?,?)",
                                 (system_id, r["tgid"], r["name"]))
            self._db.execute("UPDATE learned_systems SET system_id=? WHERE id=?", (system_id, lsys_id))
        return system_id
