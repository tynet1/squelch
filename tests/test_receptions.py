"""Review round 6 (phases 1-2): recordings are never lost or doubled on
the way from a node to Central, and copies of a call behave."""
import asyncio
import sqlite3
import time

import pytest

from server.calls import CallLog, _Call
from server.store import Store
from tests.test_nodes import Central, Node

T = 1_790_000_000.0


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "s.db")


def add(store, node="local", started=T, quality=None, duration=5.0, tgid=100, system="County", **kw):
    return store.add_call(started=started, duration=duration, tgid=tgid, tag="Dispatch", system=system,
                          node_id=node, quality=quality, **kw)


# ── 01: upload identity survives reused ids, deletes and restores ──
def test_reused_row_id_is_a_new_recording(tmp_path):
    central = Central(tmp_path)
    node = Node(tmp_path, central)
    node.pair()
    first = node.call(tgid=100)
    assert node.push() == 1
    node.store.delete_call(first)                 # newest row gone: SQLite hands its id out again
    again = node.call(tgid=200)
    assert again == first
    assert node.push() == 1
    got = sorted((r["tgid"], r["uid"]) for r in central.stored)
    assert [g[0] for g in got] == [100, 200] and got[0][1] != got[1][1]


def test_lost_reply_or_restore_sends_each_recording_once(tmp_path):
    central = Central(tmp_path)
    node = Node(tmp_path, central)
    node.pair()
    for _ in range(3):
        node.call()
    node.push()
    # A restored older database: these rows look unsent again, plus a new one.
    node.store.mark_all_unsent()
    node.call()
    while node.push():
        pass
    assert len(central.stored) == 4
    nid = node.uplink.identity.data["node_id"]
    n = central.store._db.execute("SELECT COUNT(*) FROM calls WHERE node_id=?", (nid,)).fetchone()[0]
    assert n == 4


def test_mark_sent_ignores_a_row_that_was_replaced(store):
    a = store.add_call(started=time.time(), duration=1, tgid=1)
    uid = store.get_call(a)["uid"]
    store.delete_call(a)
    b = store.add_call(started=time.time(), duration=1, tgid=2)
    assert b == a
    store.mark_sent(a, uid, True)                 # a late reply about the old recording
    assert store.get_call(b)["synced"] == 0


def test_migration_keeps_what_the_old_cursor_had_sent(tmp_path):
    """A node on schema 16 with uplink_cursor=2: calls 1-2 are sent, 3 isn't."""
    from server.store import MIGRATIONS, migrate
    path = tmp_path / "s.db"
    db = sqlite3.connect(str(path), isolation_level=None)
    migrate(db, migrations=[m for m in MIGRATIONS if m[0] <= 16])
    for i in range(3):
        db.execute("INSERT INTO calls(started, duration, tgid) VALUES(?, 1, 1)", (time.time() + i,))
    db.execute("INSERT INTO settings(key, value) VALUES('uplink_cursor', '2')")
    db.close()
    s = Store(path)
    rows = [s.get_call(i) for i in (1, 2, 3)]
    assert [r["synced"] for r in rows] == [1, 1, 0]
    assert len({r["uid"] for r in rows}) == 3 and all(rows[0]["uid"] for _ in rows)
    assert s.unsent_counts()["calls"] == 1


# ── 02: audio that couldn't be read is sent later, without a second row ──
def test_unreadable_audio_is_retried_and_attached(tmp_path):
    central = Central(tmp_path)
    node = Node(tmp_path, central)
    node.pair()
    cid = node.call(audio=b"later")
    path = node.dir / node.store.get_call(cid)["file"]
    path.rename(path.with_suffix(".away"))        # USB disk hiccup
    assert node.push() == 1
    assert node.uplink.backlog() == 1 and node.uplink.status()["audio_unreadable"] == 1
    assert node.push() == 0                       # still unreadable: nothing sent, no error
    path.with_suffix(".away").rename(path)
    assert node.push() == 1
    assert node.uplink.backlog() == 0
    nid = node.uplink.identity.data["node_id"]
    rows = central.store._db.execute("SELECT file FROM calls WHERE node_id=?", (nid,)).fetchall()
    assert len(rows) == 1 and (central.calls_dir / rows[0]["file"]).read_bytes() == b"later"


# ── 03: a node offline for a long time keeps what Central hasn't got ──
class Hub:
    last_upstream_byte = None


def make_log(tmp_path, store, free=10**12, **kw):
    d = tmp_path / "calls"
    d.mkdir(exist_ok=True)
    return CallLog(store, Hub(), d, lambda since: None, enabled=True, disk_free=lambda p: free, **kw)


def test_space_limit_never_drops_unsent_audio(tmp_path, store):
    log = make_log(tmp_path, store, keep_bytes=100, protect_unsent=lambda: True)
    for i in range(3):
        (log.dir / f"{i}.mp3").write_bytes(b"x" * 100)
        store.add_call(started=time.time() - 3600 + i, duration=1, tgid=1, file=f"{i}.mp3", size=100)
    log.prune()
    assert store.call_audio_bytes() == 300
    assert store.unsent_counts() == {"calls": 3, "audio": 0, "bytes": 300}


def test_full_disk_logs_the_call_without_audio_and_says_so(tmp_path, store):
    log = make_log(tmp_path, store, free=0)
    call = _Call(time.monotonic() - 3)
    call.info = {"tgid": 7, "tag": "Fire", "system": "County"}
    call.chunks = [b"mp3"]
    asyncio.run(log._finish(call, time.monotonic()))
    row = store.list_calls()[0]
    assert row["tgid"] == 7 and row["file"] is None
    assert log.status()["audio_lost"] == 1


# ── 04: only overlapping transmissions are one call ──
def test_back_to_back_calls_from_two_radios_stay_separate(store):
    a = add(store, started=T, duration=0.4, src=11)
    b = add(store, node="car", started=T + 1.8, duration=0.5, src=22)
    assert store.get_call(b)["dup_of"] is None and store.get_call(a)["dup_of"] is None


def test_back_to_back_without_source_ids_stay_separate(store):
    add(store, started=T, duration=0.4)
    b = add(store, node="car", started=T + 1.8, duration=0.5)
    assert store.get_call(b)["dup_of"] is None


def test_same_transmission_still_merges(store):
    a = add(store, started=T, duration=4.0, src=11)
    b = add(store, node="car", started=T + 0.3, duration=3.8, src=11)
    assert store.get_call(b)["dup_of"] == a


def test_a_box_never_has_two_recordings_in_one_group(store):
    a = add(store, started=T, duration=4.0, quality=10)
    add(store, node="car", started=T + 0.1, duration=4.0, quality=90)   # car's swaps onto row a
    c = add(store, started=T + 0.5, duration=3.0)                         # another local call
    assert store.get_call(a)["node_id"] == "car"
    assert store.get_call(c)["dup_of"] is None


# ── 05: the playable copy wins ──
def test_silent_high_quality_copy_does_not_displace_playable_one(tmp_path, store):
    log = make_log(tmp_path, store, keep_days=0)
    (log.dir / "a.mp3").write_bytes(b"audio")
    a = add(store, started=time.time() - 8 * 86400, quality=20, file="a.mp3", size=5)
    b = add(store, node="car", started=time.time() - 8 * 86400 + 0.2, quality=95)   # no audio
    assert store.get_call(a)["file"] == "a.mp3" and store.get_call(b)["dup_of"] == a
    log.prune()                                   # 7-day copy cleanup
    assert store.get_call(a)["file"] == "a.mp3" and (log.dir / "a.mp3").exists()


def test_late_audio_promotes_the_better_copy(store):
    a = add(store, quality=20, file="a.mp3", size=5)
    b = add(store, node="car", started=T + 0.2, quality=95)
    assert store.attach_node_audio(b, "b.mp3", 5)
    row = store.get_call(a)
    assert row["node_id"] == "car" and row["file"] == "b.mp3"
    assert store.get_call(b)["file"] == "a.mp3"


def test_copy_audio_kept_when_the_shown_one_has_none(store):
    a = add(store, started=time.time() - 8 * 86400, quality=20)
    b = add(store, node="car", started=time.time() - 8 * 86400, quality=10)
    # Force the odd case: the shown row has no audio but the copy does.
    store._db.execute("UPDATE calls SET file='b.mp3', size=5 WHERE id=?", (b,))
    assert store.drop_copy_audio(time.time()) == []
    assert store.get_call(b)["file"] == "b.mp3"
    assert a


# ── 06: archive default and limits ──
def test_archive_defaults_to_a_week(tmp_path, store):
    log = make_log(tmp_path, store, archive_dir=tmp_path)
    assert log.archive_days == 7


@pytest.mark.parametrize("keep,arch,warn", [(30, 7, False), (7, 7, True), (5, 7, True), (0, 7, False),
                                           (30, 0, False)])
def test_archive_warning_boundaries(tmp_path, store, keep, arch, warn):
    log = make_log(tmp_path, store, archive_dir=tmp_path, keep_days=keep, archive_days=arch)
    assert bool(log.archive_warning()) is warn
    assert bool(log.status()["archive_warning"]) is warn


def test_archive_warning_needs_an_archive(tmp_path, store):
    log = make_log(tmp_path, store, archive_dir=None, keep_days=5, archive_days=7)
    assert log.archive_warning() is None


# ── 07: a call is forgotten with all its copies ──
def test_cutoff_between_primary_and_copy_leaves_no_orphan(tmp_path, store):
    log = make_log(tmp_path, store)
    for n in ("a.mp3", "b.mp3"):
        (log.dir / n).write_bytes(b"x")
    a = add(store, started=1000.0, quality=80, file="a.mp3", size=1)
    b = add(store, node="car", started=1001.5, quality=10, file="b.mp3", size=1)
    assert store.get_call(b)["dup_of"] == a
    files = store.prune_calls(1001.0, 10**9)      # cutoff falls between the two
    assert sorted(files) == ["a.mp3", "b.mp3"]
    assert store.get_call(a) is None and store.get_call(b) is None


def test_unique_uid_per_node(store):
    a = add(store)
    uid = store.get_call(a)["uid"]
    with pytest.raises(sqlite3.IntegrityError):
        store._db.execute("INSERT INTO calls(started, duration, node_id, uid) VALUES(1, 1, 'local', ?)", (uid,))
