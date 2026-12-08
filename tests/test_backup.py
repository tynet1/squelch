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
