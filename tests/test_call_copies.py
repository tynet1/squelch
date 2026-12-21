"""Central phase 2: one call heard by two boxes, clock correction, archive."""
import asyncio
import time

import pytest

from server.calls import CallLog
from server.store import Store
from tests.test_nodes import Central, Node

T = 1_790_000_000.0


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "s.db")


def add(store, node="local", started=T, quality=None, duration=5.0, tgid=100, system="County", **kw):
    return store.add_call(started=started, duration=duration, tgid=tgid, tag="Dispatch", system=system,
                          node_id=node, quality=quality, **kw)


# ── matching ──
def test_worse_copy_hangs_under_the_first(store):
    a = add(store, quality=80)
    b = add(store, node="car", started=T + 1.2, quality=40)
    assert store.get_call(a)["dup_of"] is None
    assert store.get_call(b)["dup_of"] == a
    assert [c["id"] for c in store.list_calls()] == [a]
    assert store.list_calls()[0]["also_by"] == "car"


def test_better_copy_takes_over_but_the_row_keeps_its_transcript_star_and_incident(store):
    a = add(store, quality=30)
    store.set_call_keep(a, True)
    store.save_transcript(a, "done", text="engine 5 respond")
    inc = store.add_incident("County", "Fire", T)
    store._db.execute("INSERT INTO incident_calls(incident_id, call_id) VALUES(?,?)", (inc, a))
    b = add(store, node="car", started=T - 0.5, quality=90)
    # The list row stays a; the better recording's fields move onto it.
    na, nb = store.get_call(a), store.get_call(b)
    assert na["dup_of"] is None and na["node_id"] == "car" and na["quality"] == 90 and na["keep"] == 1
    assert nb["dup_of"] == a and nb["node_id"] == "local" and nb["quality"] == 30
    assert store.get_transcript(a)["text"] == "engine 5 respond"
    assert store._db.execute("SELECT call_id FROM incident_calls").fetchone()[0] == a
    assert [c["id"] for c in store.call_copies(a)] == [a, b]


def test_third_copy_joins_the_group(store):
    a = add(store, quality=50)
    b = add(store, node="car", quality=20)
    c = add(store, node="remote", quality=70)
    assert store.get_call(a)["node_id"] == "remote"
    assert store.get_call(b)["dup_of"] == a and store.get_call(c)["dup_of"] == a
    assert sorted(store.list_calls()[0]["also_by"].split(",")) == ["car", "local"]


def test_tie_goes_to_the_longer_copy(store):
    a = add(store, duration=4.0)
    add(store, node="car", started=T + 0.2, duration=6.5)
    assert store.get_call(a)["node_id"] == "car" and store.get_call(a)["duration"] == 6.5


def test_not_copies(store):
    a = add(store)
    assert store.get_call(add(store, started=T + 0.5))["dup_of"] is None          # same box: two calls
    assert store.get_call(add(store, node="car", started=T + 3))["dup_of"] is None  # too far apart
    assert store.get_call(add(store, node="car", tgid=200))["dup_of"] is None       # other talkgroup
    assert store.get_call(add(store, node="car", system="Other"))["dup_of"] is None  # other system
    assert store.get_call(a)["dup_of"] is None


def test_pickers_and_stats_count_a_call_once(store):
    add(store, started=time.time())
    add(store, node="car", started=time.time())
    assert store.call_talkgroups()[0]["calls"] == 1
    assert store.call_systems()[0]["calls"] == 1
    assert sum(r["calls"] for r in store.call_stats(time.time() - 3600)) == 1


def test_only_the_shown_copy_is_transcribed(store):
    a = add(store, quality=80, file="a.mp3")
    add(store, node="car", quality=10, file="b.mp3")
    assert [c["id"] for c in store.calls_to_transcribe()] == [a]


# ── node uploads ──
def test_node_copy_and_clock_correction(tmp_path):
    central = Central(tmp_path)
    node = Node(tmp_path, central)
    node.pair()
    now = time.time()
    here = central.store.add_call(started=now - 60, duration=5, tgid=100, tag="TG 100", system="County",
                                  quality=50)
    # The node's clock is 100 s slow: it says the call started at now-160.
    node.store.add_call(started=now - 160, duration=5, tgid=100, tag="TG 100", system="County", quality=90)
    node.uplink.clock = lambda: time.time() - 100
    assert node.push() == 1
    row = central.store.get_call(here)
    assert row["node_id"] != "local" and row["quality"] == 90             # better decode wins
    assert abs(row["started"] - (now - 60)) < 1


def test_node_with_unset_clock_is_still_accepted(tmp_path):
    central = Central(tmp_path)
    node = Node(tmp_path, central)
    node.pair()
    real = time.time()
    node.store.add_call(started=1000.0, duration=3, tgid=1, system="County")   # 1970, booted without time
    node.uplink.clock = lambda: 1000.0 + 30
    assert node.push() == 1
    got = central.stored[0]
    assert abs(got["started"] - (real - 30)) < 2


# ── call log: copies' audio, archive, delete ──
class Hub:
    last_upstream_byte = None


def make_log(tmp_path, store, archive=None, **kw):
    d = tmp_path / "calls"
    d.mkdir(exist_ok=True)
    return CallLog(store, Hub(), d, lambda since: None, enabled=True, disk_free=lambda p: 10**12,
                   archive_dir=archive, **kw)


def write(log, rel, data=b"x" * 100):
    p = log.dir / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return rel


def test_old_copies_lose_their_audio_after_a_week(tmp_path, store):
    log = make_log(tmp_path, store, keep_days=0)
    old = time.time() - 8 * 86400
    a = add(store, started=old, quality=80, file=write(log, "d/a.mp3"), size=100)
    b = add(store, node="car", started=old, quality=10, file=write(log, "d/b.mp3"), size=100)
    log.prune()
    assert store.get_call(a)["file"] == "d/a.mp3" and (log.dir / "d/a.mp3").exists()
    assert store.get_call(b)["file"] is None and not (log.dir / "d/b.mp3").exists()


def test_archive_moves_old_audio_and_it_still_plays(tmp_path, store):
    arch = tmp_path / "archive"
    arch.mkdir()
    log = make_log(tmp_path, store, archive=arch, keep_days=0, archive_days=30)
    old = add(store, started=time.time() - 40 * 86400, file=write(log, "2026-01-01/a.mp3", b"old"), size=3)
    new = add(store, started=time.time() - 86400, file=write(log, "2026-02-01/b.mp3", b"new"), size=3)
    log.prune()
    row = store.get_call(old)
    assert row["file"] == "archive:2026-01-01/a.mp3"
    assert log.path_of(row) == (arch / "2026-01-01/a.mp3").resolve()
    assert log.path_of(row).read_bytes() == b"old"
    assert not (log.dir / "2026-01-01/a.mp3").exists()
    assert store.get_call(new)["file"] == "2026-02-01/b.mp3"
    assert store.call_audio_bytes() == 3                       # archived audio doesn't count
    assert log.status()["archive_error"] is None


def test_archive_missing_moves_nothing(tmp_path, store):
    log = make_log(tmp_path, store, archive=tmp_path / "not-mounted", keep_days=0, archive_days=30)
    old = add(store, started=time.time() - 40 * 86400, file=write(log, "d/a.mp3"), size=100)
    log.prune()
    assert store.get_call(old)["file"] == "d/a.mp3" and (log.dir / "d/a.mp3").exists()
    assert "isn't there" in log.status()["archive_error"]


def test_space_limit_ignores_archived_audio(tmp_path, store):
    arch = tmp_path / "archive"
    arch.mkdir()
    log = make_log(tmp_path, store, archive=arch, keep_days=0, archive_days=30, keep_bytes=150)
    add(store, started=time.time() - 40 * 86400, file=write(log, "d/a.mp3"), size=100)
    kept = add(store, started=time.time() - 60, file=write(log, "d/b.mp3"), size=100)
    log.prune()                    # a goes to the archive; b alone is under the limit
    assert store.get_call(kept)["file"] == "d/b.mp3"


def test_age_limit_deletes_archived_audio_too(tmp_path, store):
    arch = tmp_path / "archive"
    (arch / "d").mkdir(parents=True)
    (arch / "d/a.mp3").write_bytes(b"x")
    log = make_log(tmp_path, store, archive=arch, keep_days=30)
    cid = add(store, started=time.time() - 400 * 86400, file="archive:d/a.mp3", size=1)
    log.prune()
    assert store.get_call(cid) is None and not (arch / "d/a.mp3").exists()


def test_delete_takes_every_copy(tmp_path, store):
    log = make_log(tmp_path, store)
    a = add(store, quality=80, file=write(log, "d/a.mp3"), size=100)
    b = add(store, node="car", quality=10, file=write(log, "d/b.mp3"), size=100)
    assert log.delete(a)
    assert store.get_call(a) is None and store.get_call(b) is None
    assert not (log.dir / "d/b.mp3").exists()
