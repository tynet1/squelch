"""Settings export/import and the automatic daily copy."""
import importlib
import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from server import backup
from server.store import Store


def files_in(d):
    return {"lists.json": d / "lists.json", "analog.json": d / "analog.json", "sdr.json": d / "sdr.json"}


def seeded(d):
    s = Store(d / "squelch.db")
    sid = s.save_manual_system("County P25", [851.0125, 851.5125], "293", "bee00", "1a3")
    s._db.execute("INSERT INTO talkgroups(system_id, tgid, alpha, priority, lockout) VALUES(?,?,?,?,?)",
                  (sid, 100, "FD Dispatch", 1, 1))
    s._db.commit()
    s.set_setting("active_system_id", str(sid))
    (d / "lists.json").write_text(json.dumps({"mute": [{"tgid": 5, "tag": "x"}], "lockout": []}))
    (d / "analog.json").write_text(json.dumps({"settings": {"device": "1"}, "presets": [{"id": "a"}]}))
    (d / "sdr.json").write_text(json.dumps({"mode": "single"}))
    return s


def test_round_trip(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(); b.mkdir()
    data = backup.export(seeded(a), files_in(a))
    data = json.loads(json.dumps(data))          # as it would come back from a file
    assert "rr_account.json" not in data["files"]

    other = Store(b / "squelch.db")
    other.save_manual_system("Something else", [770.0], "", "", "")
    counts = backup.restore(other, data, files_in(b))
    assert counts["talkgroups"] == 1 and counts["sdr.json"] == 1

    systems = other.list_systems()
    assert [x["name"] for x in systems] == ["County P25"] and systems[0]["active"]
    tg = other.list_talkgroups(systems[0]["id"])[0]
    assert (tg["tgid"], tg["priority"], tg["lockout"]) == (100, 1, 1)
    assert json.loads((b / "lists.json").read_text())["mute"][0]["tgid"] == 5
    assert json.loads((b / "analog.json").read_text())["presets"] == [{"id": "a"}]
    assert json.loads((b / "sdr.json").read_text())["mode"] == "single"


def test_rejects_garbage_and_newer_backups(tmp_path):
    s = Store(tmp_path / "squelch.db")
    with pytest.raises(backup.BackupError):
        backup.restore(s, {"hello": 1}, files_in(tmp_path))
    data = backup.export(s, files_in(tmp_path))
    data["schema_version"] = 999
    with pytest.raises(backup.BackupError, match="newer"):
        backup.restore(s, data, files_in(tmp_path))


def test_bad_rows_leave_the_database_alone(tmp_path):
    s = seeded(tmp_path)
    data = backup.export(s, files_in(tmp_path))
    data["tables"]["sites"].append({"id": 999, "system_id": 12345})   # foreign key fails
    with pytest.raises(backup.BackupError):
        backup.restore(s, data, files_in(tmp_path))
    assert [x["name"] for x in s.list_systems()] == ["County P25"]


def test_bad_sdr_is_refused_before_anything_changes(tmp_path):
    s = seeded(tmp_path)
    data = backup.export(s, files_in(tmp_path))
    data["files"]["sdr.json"] = {"mode": "dual", "control": {"serial": "A"}, "voice": {"serial": "A"}}
    data["tables"]["systems"] = []
    with pytest.raises(backup.BackupError, match="sdr.json"):
        backup.restore(s, data, files_in(tmp_path))
    assert s.list_systems()


@pytest.mark.parametrize("name,bad", [
    ("lists.json", []),
    ("lists.json", {"mute": "100"}),
    ("lists.json", {"lockout": [{"tag": "no tgid"}]}),
    ("analog.json", []),
    ("analog.json", {"presets": {"a": 1}}),
    ("analog.json", {"settings": "x"}),
])
def test_bad_lists_or_analog_refused_before_anything_changes(tmp_path, name, bad):
    """Review round 3: a lists.json that isn't an object crashed op25-web at start."""
    s = seeded(tmp_path)
    before = (tmp_path / name).read_text()
    data = backup.export(s, files_in(tmp_path))
    data["files"][name] = bad
    data["tables"]["systems"] = []
    with pytest.raises(backup.BackupError, match=name):
        backup.restore(s, data, files_in(tmp_path))
    assert s.list_systems()
    assert (tmp_path / name).read_text() == before


@pytest.mark.parametrize("raw", ["[]", '"x"', '{"mute": 5, "lockout": [1, {"tgid": "7"}]}'])
def test_lists_loader_shrugs_off_bad_shapes(tmp_path, raw):
    from server.lists import TalkgroupLists
    p = tmp_path / "lists.json"
    p.write_text(raw)
    tl = TalkgroupLists(p)
    assert tl.count("mute") == 0
    assert tl.has("lockout", 7) == (raw.startswith("{"))


@pytest.mark.parametrize("raw", ["[]", '{"settings": 3, "presets": {"a": 1}}', '{"presets": [1, {"id": "a"}]}'])
def test_analog_loader_shrugs_off_bad_shapes(tmp_path, monkeypatch, raw):
    from server import analog
    p = tmp_path / "analog.json"
    p.write_text(raw)
    monkeypatch.setattr(analog, "CONFIG_PATH", p)
    cfg = analog._load()
    assert isinstance(cfg["settings"], dict) and cfg["settings"]["device"] == "0"
    assert all(isinstance(x, dict) for x in cfg["presets"])


def test_daily_copies_are_pruned(tmp_path):
    s = Store(tmp_path / "squelch.db")
    d = tmp_path / "backups"
    assert backup.backup_due(d)
    for i in range(4):
        p = backup.write_backup(s, d, keep=3, files=files_in(tmp_path))
        os.utime(p, (time.time() - 10 + i, time.time() - 10 + i))
        p.rename(d / f"squelch-backup-2026010{i}-000000.json")
    backup.write_backup(s, d, keep=3, files=files_in(tmp_path))
    assert len(backup.list_backups(d)) == 3
    assert not backup.backup_due(d)
    assert backup.backup_due(d, now=time.time() + 25 * 3600)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("SQUELCH_CONFIG_DIR", str(tmp_path))
    import server.paths as paths
    importlib.reload(paths)
    importlib.reload(backup)
    import server.main as main
    main = importlib.reload(main)
    with TestClient(main.app) as c:
        c.main = main
        yield c
    importlib.reload(paths)
    importlib.reload(backup)


def test_api_download_and_restore(client, tmp_path):
    main = client.main
    sid = main.store.save_manual_system("County P25", [851.0125], "293", "", "")
    main.store.set_setting("active_system_id", str(sid))
    main.tg_lists.add("mute", 77, "Noisy")

    r = client.get("/api/backup")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    saved = r.json()

    main.store.delete_system(sid)
    main.tg_lists.clear("mute")
    r = client.post("/api/backup/restore", content=json.dumps(saved),
                    headers={"Content-Type": "application/json"})
    assert r.status_code == 200, r.text
    assert [x["name"] for x in main.store.list_systems()] == ["County P25"]
    assert main.tg_lists.has("mute", 77)
    assert (tmp_path / "trunk.tsv").exists()             # OP25 config rewritten
    # the setup that was replaced was kept as an automatic copy
    assert client.get("/api/backup/status").json()["auto"]

    assert client.post("/api/backup/restore", content=b"nope").status_code == 400


def test_restore_keeps_ai_settings_and_choices(tmp_path):
    from server.store import Store
    from server import backup
    s = Store(tmp_path / "squelch.db")
    s.set_setting("ai_since", "100")
    s.set_setting("active_system_id", "1")
    data = backup.export(s, files={})
    del data["tables"]["ai_talkgroups"]          # a backup from before they existed
    s.set_setting("ai_since", "999")
    s.set_setting("ai_summaries", "1")
    s.set_ai_talkgroup("County", 100, True)
    backup.restore(s, data, files={})
    assert s.get_setting("ai_since") == "999" and s.get_setting("ai_summaries") == "1"
    assert s.get_setting("active_system_id") == "1"
    assert s.ai_talkgroup_choices() == {("County", 100): True}


def test_database_snapshot(tmp_path):
    import sqlite3
    from server.store import Store
    from server import backup
    s = Store(tmp_path / "squelch.db")
    cid = s.add_call(started=1.0, tgid=5)
    for _ in range(3):
        p = backup.snapshot_db(s, tmp_path / "b", keep=2)
    assert len(backup.list_db_snapshots(tmp_path / "b")) <= 2
    assert sqlite3.connect(p).execute("SELECT id FROM calls").fetchall() == [(cid,)]


# ── 01: an incomplete file must not clear the setup ─────────────────────────

def test_backup_missing_a_required_table_is_refused(tmp_path):
    s = seeded(tmp_path)
    data = backup.export(s, files={})
    for broken in ({}, {k: v for k, v in data["tables"].items() if k != "systems"}):
        with pytest.raises(backup.BackupError, match="incomplete"):
            backup.restore(s, dict(data, tables=broken), files={})
        assert [x["name"] for x in s.list_systems()] == ["County P25"]
        assert len(s.list_talkgroups(s.list_systems()[0]["id"])) == 1


def test_explicitly_empty_backup_still_clears(tmp_path):
    s = seeded(tmp_path)
    empty = backup.export(Store(tmp_path / "empty.db"), files={})
    assert all(t in empty["tables"] for t in backup.REQUIRED_TABLES)
    backup.restore(s, empty, files={})
    assert s.list_systems() == []


def test_later_tables_are_optional(tmp_path):
    s = seeded(tmp_path)
    s._db.execute("INSERT INTO units(rid, tag, updated) VALUES(1234, 'Engine 1', 0)")
    s._db.commit()
    data = backup.export(s, files={})
    for t in backup.LATER_TABLES:
        data["tables"].pop(t)
    backup.restore(s, data, files={})
    assert s._db.execute("SELECT COUNT(*) FROM units").fetchone()[0] == 1


# ── 02: database and files change together, or not at all ──────────────────

def _state(s, d):
    names = [x["name"] for x in s.list_systems()]
    return names, {n: (d / n).read_text() if (d / n).exists() else None for n in files_in(d)}


def _bravo_and_alpha(tmp_path):
    """Live setup "Bravo" in tmp_path/live, and a backup of "Alpha"."""
    a, live = tmp_path / "alpha", tmp_path / "live"
    a.mkdir(); live.mkdir()
    alpha = json.loads(json.dumps(backup.export(seeded(a), files_in(a))))
    s = Store(live / "squelch.db")
    s.save_manual_system("Bravo", [770.0], "", "", "")
    (live / "lists.json").write_text(json.dumps({"mute": [], "lockout": [{"tgid": 9, "tag": "b"}]}))
    (live / "sdr.json").write_text(json.dumps({"mode": "dual"}))
    # analog.json deliberately absent: a failed restore must not leave one
    return s, live, alpha


@pytest.mark.parametrize("fail_at", ["lists.json", "analog.json", "sdr.json"])
def test_failed_file_swap_leaves_everything_as_it_was(tmp_path, monkeypatch, fail_at):
    s, live, alpha = _bravo_and_alpha(tmp_path)
    before = _state(s, live)
    real = os.replace

    def flaky(src, dst):
        if str(dst).endswith("/" + fail_at):
            raise OSError("lists directory is blocked")
        return real(src, dst)
    monkeypatch.setattr(backup.os, "replace", flaky)
    with pytest.raises(backup.BackupError):
        backup.restore(s, alpha, files_in(live))
    assert _state(s, live) == before
    assert s.get_setting(backup.JOURNAL_KEY) is None
    assert not (live / backup.JOURNAL_NAME).exists()
    assert not list(live.glob("*.restore.*"))


def test_failed_commit_puts_files_back(tmp_path, monkeypatch):
    s, live, alpha = _bravo_and_alpha(tmp_path)
    before = _state(s, live)
    real_execute = s._db.execute

    class Conn:
        def __getattr__(self, name):
            return getattr(real_conn, name)

        def execute(self, sql, *a):
            if sql == "COMMIT":
                raise OSError("disk I/O error")
            return real_execute(sql, *a)
    real_conn = s._db
    monkeypatch.setattr(s, "_db", Conn())
    with pytest.raises(backup.BackupError):
        backup.restore(s, alpha, files_in(live))
    monkeypatch.undo()
    assert _state(s, live) == before


def test_crash_before_commit_is_rolled_back_at_start(tmp_path):
    s, live, alpha = _bravo_and_alpha(tmp_path)
    before = _state(s, live)
    # What a crash halfway through the file swaps leaves behind.
    orig = live / "lists.json.restore.orig"
    orig.write_text((live / "lists.json").read_text())
    (live / "lists.json").write_text(json.dumps({"mute": [{"tgid": 1, "tag": "new"}]}))
    (live / "analog.json").write_text("{}")
    (live / backup.JOURNAL_NAME).write_text(json.dumps({"token": "t1", "files": [
        {"path": str(live / "lists.json"), "tmp": str(live / "lists.json.restore.tmp"), "orig": str(orig)},
        {"path": str(live / "analog.json"), "tmp": str(live / "analog.json.restore.tmp"), "orig": None},
    ]}))
    assert backup.recover_restore(Store(live / "squelch.db")) == "rolled back"
    assert _state(s, live) == before
    assert not (live / backup.JOURNAL_NAME).exists() and not orig.exists()


def test_crash_after_commit_keeps_the_restore(tmp_path, monkeypatch):
    s, live, alpha = _bravo_and_alpha(tmp_path)

    def crash(*a):
        raise KeyboardInterrupt      # the process dies before it tidies up
    monkeypatch.setattr(backup, "_discard", crash)
    with pytest.raises(KeyboardInterrupt):
        backup.restore(s, alpha, files_in(live))
    monkeypatch.undo()
    assert (live / backup.JOURNAL_NAME).exists()
    fresh = Store(live / "squelch.db")
    assert backup.recover_restore(fresh) == "kept"
    names, files = _state(fresh, live)
    assert names == ["County P25"]
    assert json.loads(files["lists.json"])["mute"][0]["tgid"] == 5
    assert json.loads(files["sdr.json"])["mode"] == "single"
    assert fresh.get_setting(backup.JOURNAL_KEY) is None
    assert not (live / backup.JOURNAL_NAME).exists()


def test_failed_restore_keeps_in_memory_lists_in_step(client, tmp_path, monkeypatch):
    main = client.main
    main.tg_lists.add("lockout", 42, "Keep me")
    saved = client.get("/api/backup").json()
    saved["files"]["lists.json"] = {"mute": [], "lockout": []}
    real = os.replace

    def flaky(src, dst):
        if str(dst).endswith("sdr.json") or str(dst).endswith("analog.json"):
            raise OSError("blocked")
        return real(src, dst)
    saved["files"].setdefault("sdr.json", {"mode": "single"})
    monkeypatch.setattr(backup.os, "replace", flaky)
    r = client.post("/api/backup/restore", content=json.dumps(saved),
                    headers={"Content-Type": "application/json"})
    assert r.status_code == 400
    assert main.tg_lists.has("lockout", 42)
    assert json.loads((tmp_path / "lists.json").read_text())["lockout"][0]["tgid"] == 42


def test_ntfy_token_stays_out_of_backups(tmp_path):
    """Review round 5, 10."""
    s = seeded(tmp_path)
    s.set_setting("alerts_token", "tk_dummy_secret")
    s.set_setting("alerts_url", "https://ntfy.sh/topic")
    data = backup.export(s, files={})
    assert "tk_dummy_secret" not in json.dumps(data)
    assert {"key": "alerts_url", "value": "https://ntfy.sh/topic"} in data["tables"]["settings"]

    # An older backup that still has a token doesn't overwrite this box's.
    other = Store(tmp_path / "other.db")
    other.set_setting("alerts_token", "tk_this_box")
    old = json.loads(json.dumps(data))
    old["tables"]["settings"].append({"key": "alerts_token", "value": "tk_from_backup"})
    backup.restore(other, old, files={})
    assert other.get_setting("alerts_token") == "tk_this_box"
    assert other.get_setting("alerts_url") == "https://ntfy.sh/topic"
    # And a box without one doesn't pick one up from it.
    third = Store(tmp_path / "third.db")
    backup.restore(third, old, files={})
    assert third.get_setting("alerts_token") is None


def test_failed_database_copy_is_retried_on_its_own(tmp_path, monkeypatch):
    """Review round 5, 11: only the SQLite copy fails; the next hourly check
    tries it again even though today's JSON backup exists."""
    import asyncio
    s = Store(tmp_path / "squelch.db")
    d = tmp_path / "backups"
    monkeypatch.setattr(backup, "default_files", lambda: files_in(tmp_path))
    real = backup.snapshot_db
    tries = []

    def flaky(store, directory=None, keep=None):
        tries.append(1)
        if len(tries) == 1:
            raise OSError("database is locked")
        return real(store, directory, keep=2)
    monkeypatch.setattr(backup, "snapshot_db", flaky)
    asyncio.run(backup.daily_check(s, d))
    assert len(backup.list_backups(d)) == 1 and backup.list_db_snapshots(d) == []
    asyncio.run(backup.daily_check(s, d))
    assert len(tries) == 2
    assert len(backup.list_backups(d)) == 1          # JSON not redone
    assert len(backup.list_db_snapshots(d)) == 1
    asyncio.run(backup.daily_check(s, d))
    assert len(tries) == 2                           # both fresh now


def _crashed_after_commit(tmp_path, monkeypatch):
    s, live, alpha = _bravo_and_alpha(tmp_path)

    def crash(*a):
        raise KeyboardInterrupt
    monkeypatch.setattr(backup, "_discard", crash)
    with pytest.raises(KeyboardInterrupt):
        backup.restore(s, alpha, files_in(live))
    monkeypatch.undo()
    return live


def _is_alpha(live):
    st = Store(live / "squelch.db")
    names, files = _state(st, live)
    assert names == ["County P25"]
    assert json.loads(files["lists.json"])["mute"][0]["tgid"] == 5
    assert json.loads(files["sdr.json"])["mode"] == "single"
    assert json.loads(files["analog.json"])["presets"] == [{"id": "a"}]   # new in the restore: must stay
    return st


@pytest.mark.parametrize("step", ["orig", "journal", "mark"])
def test_recovery_cut_short_is_safe_to_repeat(tmp_path, monkeypatch, step):
    """Review round 6, 10: recovery of a committed restore dies at each step
    of its own tidy-up; the next two starts still keep the restored files."""
    live = _crashed_after_commit(tmp_path, monkeypatch)
    real_unlink = backup.Path.unlink
    real_discard = backup._discard

    def unlink(self, *a, **kw):
        if step == "orig" and self.name.endswith(".restore.orig"):
            real_unlink(self, *a, **kw)
            raise KeyboardInterrupt          # one copy gone, then the power goes
        if step == "journal" and self.name == backup.JOURNAL_NAME:
            raise KeyboardInterrupt
        return real_unlink(self, *a, **kw)
    monkeypatch.setattr(backup.Path, "unlink", unlink)
    if step == "mark":
        def discard_then_die(entries, journal):
            real_discard(entries, journal)
            raise KeyboardInterrupt          # journal gone, mark not cleared yet
        monkeypatch.setattr(backup, "_discard", discard_then_die)
    with pytest.raises(KeyboardInterrupt):
        backup.recover_restore(Store(live / "squelch.db"))
    monkeypatch.undo()
    _is_alpha(live)
    for _ in range(2):                       # two more starts
        backup.recover_restore(Store(live / "squelch.db"))
        st = _is_alpha(live)
    assert st.get_setting(backup.JOURNAL_KEY) is None
    assert not (live / backup.JOURNAL_NAME).exists()
    assert not list(live.glob("*.restore.*"))
