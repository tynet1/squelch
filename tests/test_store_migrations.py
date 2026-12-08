"""Schema version and numbered migrations for squelch.db."""
import sqlite3

import pytest

from server import store as store_mod
from server.store import MIGRATIONS, SCHEMA, SchemaTooNew, Store, migrate

LATEST = MIGRATIONS[-1][0]


def version(path):
    db = sqlite3.connect(str(path))
    try:
        return db.execute("PRAGMA user_version").fetchone()[0]
    finally:
        db.close()


def test_new_database_is_at_latest(tmp_path):
    s = Store(tmp_path / "squelch.db")
    assert s.schema_version == LATEST
    assert version(tmp_path / "squelch.db") == LATEST
    assert not list(tmp_path.glob("*.bak-*"))          # nothing to back up


def test_pre_migration_database_is_adopted(tmp_path):
    """An install from before migrations: tables exist, user_version is 0."""
    path = tmp_path / "squelch.db"
    db = sqlite3.connect(str(path))
    db.executescript(SCHEMA)
    db.execute("INSERT INTO settings(key, value) VALUES('active_system_id', '7')")
    db.commit()
    db.close()

    s = Store(path)
    assert s.get_setting("active_system_id") == "7"
    assert version(path) == LATEST
    assert (tmp_path / "squelch.db.bak-v0").exists()


def test_reopening_runs_nothing(tmp_path):
    Store(tmp_path / "squelch.db")
    Store(tmp_path / "squelch.db")
    assert version(tmp_path / "squelch.db") == LATEST


def test_newer_database_is_refused(tmp_path):
    path = tmp_path / "squelch.db"
    Store(path)
    db = sqlite3.connect(str(path))
    db.execute(f"PRAGMA user_version = {LATEST + 5}")
    db.close()
    with pytest.raises(SchemaTooNew):
        Store(path)


def test_added_column_reaches_old_installs(tmp_path, monkeypatch):
    path = tmp_path / "squelch.db"
    s = Store(path)
    sid = s.save_manual_system("Test", [851.0125], "293", "", "")
    s._db.execute("INSERT INTO talkgroups(system_id, tgid) VALUES(?, 100)", (sid,))
    s._db.commit()
    s._db.close()

    keep = (LATEST + 1, lambda db: db.execute(
        "ALTER TABLE talkgroups ADD COLUMN keep INTEGER NOT NULL DEFAULT 0"))
    monkeypatch.setattr(store_mod, "MIGRATIONS", [*MIGRATIONS, keep])
    s = Store(path)
    assert s.schema_version == LATEST + 1
    row = s._db.execute("SELECT tgid, keep FROM talkgroups").fetchone()
    assert (row["tgid"], row["keep"]) == (100, 0)
    assert (tmp_path / f"squelch.db.bak-v{LATEST}").exists()


def test_failed_migration_rolls_back(tmp_path):
    path = tmp_path / "squelch.db"
    Store(path)._db.close()
    db = sqlite3.connect(str(path), isolation_level=None)

    def broken(conn):
        conn.execute("ALTER TABLE talkgroups ADD COLUMN half_done INTEGER")
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        migrate(db, path, [*MIGRATIONS, (LATEST + 1, broken)])
    assert db.execute("PRAGMA user_version").fetchone()[0] == LATEST
    cols = [r[1] for r in db.execute("PRAGMA table_info(talkgroups)")]
    assert "half_done" not in cols


def test_v10_gives_a_single_decoded_site_its_systems_nac(tmp_path):
    db = sqlite3.connect(":memory:")
    db.isolation_level = None
    migrate(db, migrations=[m for m in MIGRATIONS if m[0] <= 9])
    db.execute("INSERT INTO learned_systems(id, wacn, sysid, nac, source, first_seen, last_seen) "
               "VALUES(1, 1, 1, 1173, 'learn', 0, 0), (2, 2, 2, 659, 'learn', 0, 0)")
    rows = [(1, 1, 1, 'decoded'), (1, 1, 2, 'adjacent'),          # one decoded site: it gets the NAC
            (2, 1, 1, 'decoded'), (2, 1, 2, 'decoded')]           # two: nobody knows which had it
    db.executemany("INSERT INTO learned_sites(lsys_id, rfss, site, source, first_seen, last_seen) "
                   "VALUES(?,?,?,?,0,0)", rows)
    migrate(db)
    got = db.execute("SELECT lsys_id, site, nac FROM learned_sites ORDER BY lsys_id, site").fetchall()
    assert got == [(1, 1, 1173), (1, 2, 0), (2, 1, 0), (2, 2, 0)]
