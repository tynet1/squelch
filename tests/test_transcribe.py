"""Call transcripts: storage, search, and the Whisper worker (with a fake engine)."""
import asyncio
import time
from types import SimpleNamespace as NS

import pytest

from server import transcribe
from server.store import Store
from server.transcribe import Transcriber, clean_segments, prompt_for


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "squelch.db")


def add(store, started, file="a.mp3", **kw):
    return store.add_call(started=started, duration=kw.pop("duration", 5), tgid=kw.pop("tgid", 100),
                          tag=kw.pop("tag", "FD Dispatch"), file=file, size=10, **kw)


# ── store ─────────────────────────────────────────────────────────────────────
def test_fts_query_is_always_safe():
    q = Store.fts_query
    assert q('engine*') == '"engine"*'
    assert q('"shots fired" main') == '"shots fired" "main"'
    assert q('OR AND NOT NEAR(') == '"OR" "AND" "NOT" "NEAR"'
    assert q('foo-bar') == '"foo" "bar"'
    assert q('" * ( )') == ''


def test_search_by_what_was_said(store):
    a, b, c = add(store, 100), add(store, 200), add(store, 300)
    store.save_transcript(a, "done", "Engine 214 respond to a structure fire on Main Street")
    store.save_transcript(b, "done", "Medic 7 en route to Baseline Road")
    store.save_transcript(c, "empty")
    said = lambda s: [r["id"] for r in store.list_calls(said=s)]
    assert said("fire") == [a]
    assert said("engine*") == [a]
    assert said('"structure fire"') == [a]
    assert said('"fire structure"') == []
    assert said("baseline road") == [b]
    assert said("medic fire") == []          # every word must appear
    assert said("NEAR(") == []               # syntax is just a word, no error
    assert said("*") == []
    # the other filters still apply
    assert [r["id"] for r in store.list_calls(said="fire", tgid=999)] == []
    # replacing a transcript re-indexes it
    store.save_transcript(a, "done", "Engine 214 cancel")
    assert said("fire") == [] and said("cancel") == [a]


def test_transcripts_go_with_their_call(store):
    a, b = add(store, 100), add(store, time.time())
    store.save_transcript(a, "done", "old call words")
    store.save_transcript(b, "done", "new call words")
    store.prune_calls(time.time() - 3600, 10**12)
    assert store.get_transcript(a) is None
    assert [r["id"] for r in store.list_calls(said="words")] == [b]
    store.delete_call(b)
    assert store.list_calls(said="words") == []
    assert store.save_transcript(b, "done", "x") is False    # call gone


def test_audio_pruned_keeps_the_transcript(store):
    a = add(store, time.time() - 60)
    store.save_transcript(a, "done", "still searchable")
    store.prune_calls(0, 0)                  # drops every file, keeps the rows
    assert store.get_call(a)["file"] is None
    assert [r["id"] for r in store.list_calls(said="searchable")] == [a]


def test_what_to_transcribe(store):
    old, new, noaudio = add(store, 100), add(store, 200), add(store, 300, file=None)
    assert [r["id"] for r in store.calls_to_transcribe(10)] == [new, old]
    store.save_transcript(new, "error", detail="boom")
    assert [r["id"] for r in store.calls_to_transcribe(10)] == [old]
    assert store.transcript_counts() == {"error": 1, "waiting": 1}
    assert store.forget_transcripts("error") == 1
    assert store.transcript_counts()["waiting"] == 2
    assert store.transcripts_for([new, old, noaudio]) == {}


def test_like_fallback_without_fts(store):
    a = add(store, 100)
    store.save_transcript(a, "done", "100% sure_thing")
    store._db.execute("DROP TABLE calls_fts")
    assert not store.has_fts()
    assert [r["id"] for r in store.list_calls(said="100%")] == [a]
    assert store.list_calls(said="100x") == []


# ── cleaning Whisper's output ─────────────────────────────────────────────────
def seg(text, start=0.0, end=1.0, no_speech=0.0, logprob=-0.3):
    return NS(text=text, start=start, end=end, no_speech_prob=no_speech, avg_logprob=logprob)


def test_clean_segments():
    out = clean_segments([
        seg(" Engine 214, respond. ", 0, 2),
        seg(" Thank you for watching!", 2, 3),                       # always made up
        seg(" Thank you.", 3, 4, no_speech=0.5),                     # doubtful: dropped
        seg(" Thank you.", 4, 5, no_speech=0.05),                    # a real "thank you"
        seg(" garbage", 5, 6, no_speech=0.9, logprob=-1.5),          # not speech
        seg("   ", 6, 7),
    ])
    assert out == [[0.0, 2.0, "Engine 214, respond."], [4.0, 5.0, "Thank you."]]


def test_prompt(monkeypatch):
    monkeypatch.setattr(transcribe, "EXTRA_PROMPT", "Baseline, Priest")
    assert prompt_for({"tag": "FD Dispatch"}, "Engine 214") == "FD Dispatch. Engine 214. Baseline, Priest"
    assert prompt_for({"tag": ""}) == "Baseline, Priest"


# ── the worker ────────────────────────────────────────────────────────────────
class FakeEngine:
    model_name = "tiny.en"

    def __init__(self, text="Engine 214 respond", fail_load=False, fail=False):
        self.text, self.fail_load, self.fail = text, fail_load, fail
        self.loaded = False
        self.loads = 0
        self.seen = []

    def load(self):
        self.loads += 1
        if self.fail_load:
            raise OSError("no network")
        self.loaded = True

    def unload(self):
        self.loaded = False

    def transcribe(self, path, prompt):
        self.load()
        self.seen.append((path.name, prompt))
        if self.fail:
            raise RuntimeError("bad file")
        return [[0.0, 1.0, self.text]] if self.text else []


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def make(tmp_path, store, engine=None, free=None, **kw):
    folder = tmp_path / "calls"
    folder.mkdir(exist_ok=True)
    clock = Clock()
    done = []

    async def on_done(cid, status, text):
        done.append((cid, status, text))

    t = Transcriber(store, lambda c: folder / c["file"] if c.get("file") else None,
                    engine=engine or FakeEngine(), allowed=True, clock=clock,
                    free_mem=lambda: free, min_free=1000, idle_seconds=600,
                    is_installed=lambda: True, on_done=on_done, **kw)
    t.set_enabled(True)
    return t, folder, clock, done


def step(t):
    return asyncio.run(t.step())


def test_off_does_nothing(tmp_path, store):
    t, folder, _, _ = make(tmp_path, store)
    (folder / "a.mp3").write_bytes(b"x")
    add(store, 100)
    t.set_enabled(False)
    assert step(t) is False
    assert t.engine.loads == 0
    t.allowed = False                      # not set up in squelch.env: the switch can't turn it on
    t.set_enabled(True)
    assert not t.enabled and step(t) is False


def test_transcribes_newest_first(tmp_path, store):
    t, folder, _, done = make(tmp_path, store)
    for name in ("a.mp3", "b.mp3"):
        (folder / name).write_bytes(b"x")
    old = add(store, 100, file="a.mp3", src=7)
    new = add(store, 200, file="b.mp3")
    store.set_unit(7, "Engine 214")
    assert step(t) and step(t) and not step(t)
    assert [p for p, _ in t.engine.seen] == ["b.mp3", "a.mp3"]
    assert t.engine.seen[1][1] == "FD Dispatch. Engine 214"
    tr = store.get_transcript(new)
    assert tr["status"] == "done" and tr["text"] == "Engine 214 respond"
    assert tr["segments"] == [[0.0, 1.0, "Engine 214 respond"]] and tr["model"] == "tiny.en"
    assert [d[0] for d in done] == [new, old]
    s = t.status()
    assert s["done"] == 2 and s["waiting"] == 0 and s["enabled"] and s["search"] == "fts"


def test_new_calls_jump_the_backlog(tmp_path, store):
    t, folder, _, _ = make(tmp_path, store)
    for name in ("a.mp3", "b.mp3", "c.mp3"):
        (folder / name).write_bytes(b"x")
    add(store, 100, file="a.mp3")
    add(store, 300, file="c.mp3")
    queued = add(store, 200, file="b.mp3")
    t.on_call({"id": queued, "file": "b.mp3"})
    step(t)
    assert t.engine.seen[0][0] == "b.mp3"


def test_short_silent_missing_and_broken(tmp_path, store):
    eng = FakeEngine(text="")
    t, folder, _, _ = make(tmp_path, store, eng)
    (folder / "quiet.mp3").write_bytes(b"x")
    blip = add(store, 400, file="blip.mp3", duration=0.4)
    gone = add(store, 300, file="gone.mp3")
    quiet = add(store, 200, file="quiet.mp3")
    for _ in range(3):
        step(t)
    assert store.get_transcript(blip)["status"] == "empty"
    assert store.get_transcript(gone)["status"] == "error"
    assert store.get_transcript(quiet)["status"] == "empty"
    eng.fail, eng.text = True, "x"
    store.forget_transcripts()
    step(t); step(t); step(t)
    assert store.get_transcript(quiet)["status"] == "error"
    assert "bad file" in store.get_transcript(quiet)["detail"]
    assert t.status()["errors"] == 2


def test_model_that_wont_load_marks_nothing(tmp_path, store):
    eng = FakeEngine(fail_load=True)
    t, folder, clock, _ = make(tmp_path, store, eng)
    (folder / "a.mp3").write_bytes(b"x")
    a = add(store, 100)
    assert step(t) is False
    assert store.get_transcript(a) is None and "no network" in t.status()["last_error"]
    assert step(t) is False and eng.loads == 1          # backing off
    clock.t += transcribe.LOAD_RETRY + 1
    eng.fail_load = False
    assert step(t) is True
    assert store.get_transcript(a)["status"] == "done" and t.status()["last_error"] == ""


def test_waits_for_memory(tmp_path, store):
    t, folder, _, _ = make(tmp_path, store, free=500)
    (folder / "a.mp3").write_bytes(b"x")
    a = add(store, 100)
    assert step(t) is False
    assert t.status()["waiting_for_memory"] and t.engine.loads == 0
    t.free_mem = lambda: 5000
    assert step(t) is True and store.get_transcript(a)["status"] == "done"


def test_unloads_when_idle(tmp_path, store):
    t, folder, clock, _ = make(tmp_path, store)
    (folder / "a.mp3").write_bytes(b"x")
    add(store, 100)
    step(t)
    assert t.engine.loaded
    step(t)
    assert t.engine.loaded                      # not idle long enough
    clock.t += 601
    step(t)
    assert not t.engine.loaded
    asyncio.run(t.step())
    t.set_enabled(False)
    t.engine.loaded = True
    step(t)
    assert not t.engine.loaded                  # switched off: let go at once


def test_run_loop_can_restart(tmp_path, store):
    """The same worker runs again under a new event loop (app restarts in tests)."""
    t, folder, _, _ = make(tmp_path, store)
    (folder / "a.mp3").write_bytes(b"x")
    a = add(store, 100)

    async def run_briefly():
        task = asyncio.create_task(t.run())
        for _ in range(50):
            await asyncio.sleep(0.01)
            if store.get_transcript(a):
                break
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run_briefly())
    assert store.get_transcript(a)["status"] == "done"
    asyncio.run(run_briefly())


# ── API ───────────────────────────────────────────────────────────────────────
def test_api(tmp_path, monkeypatch):
    import importlib
    from fastapi.testclient import TestClient
    monkeypatch.setenv("SQUELCH_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("SQUELCH_RECORDINGS_DIR", str(tmp_path / "rec"))
    import server.paths as paths
    importlib.reload(paths)
    import server.main as main
    main = importlib.reload(main)
    main.transcriber.engine = FakeEngine()
    main.transcriber.is_installed = lambda: True
    try:
        with TestClient(main.app) as c:
            s = c.get("/api/transcripts").json()
            assert s["allowed"] is False and s["enabled"] is False
            assert c.put("/api/transcripts", json={"enabled": True}).status_code == 409
            main.transcriber.allowed = True
            assert c.put("/api/transcripts", json={"enabled": True}).json()["enabled"] is True

            a = main.store.add_call(started=time.time() - 5, duration=3, tgid=100, tag="FD")
            b = main.store.add_call(started=time.time(), duration=3, tgid=100, tag="FD")
            main.store.save_transcript(a, "done", "Engine 214 structure fire", [[0, 1, "Engine 214 structure fire"]])
            rows = c.get("/api/calls").json()
            assert [(r["id"], r["transcript"], r["transcript_status"]) for r in rows] == [
                (b, None, None), (a, "Engine 214 structure fire", "done")]
            assert [r["id"] for r in c.get("/api/calls", params={"said": "structure"}).json()] == [a]
            assert c.get("/api/calls", params={"said": "medic"}).json() == []
            t = c.get(f"/api/calls/{a}/transcript").json()
            assert t["segments"] == [[0, 1, "Engine 214 structure fire"]]
            assert c.get(f"/api/calls/{b}/transcript").status_code == 404
            rel = c.get(f"/api/calls/{b}/related").json()["calls"]
            assert {r["id"]: r["transcript"] for r in rel}[a] == "Engine 214 structure fire"
            csv = c.get("/api/calls/export", params={"format": "csv", "said": "fire"}).content.decode()
            assert "transcript" in csv.splitlines()[0] and "Engine 214 structure fire" in csv
            assert str(b) not in [line.split(",")[0] for line in csv.splitlines()[1:]]

            main.store.save_transcript(b, "error", detail="boom")
            assert c.put("/api/transcripts", json={"redo": "errors"}).json()["errors"] == 0
            assert c.put("/api/transcripts", json={"enabled": False}).json()["enabled"] is False
    finally:
        importlib.reload(paths)
