"""Server-side mute: a muted talkgroup's audio becomes silence in the stream."""
import asyncio

from server import audio
from server.audio import AudioHub, _CallGate


class FakeWriter:
    def __init__(self):
        self.out = []
        self.last_write = None

    async def write_pcm(self, data):
        self.out.append(data)


FRAME = b"\x10\x20" * 160
SILENT = bytes(len(FRAME))


def run(coro):
    return asyncio.run(coro)


def test_unmuted_call_passes_straight_through():
    hub = AudioHub(mute_gate=lambda start: False)
    gate, w = _CallGate(hub), FakeWriter()

    async def go():
        gate.begin(0.0)
        await gate.frame(w, FRAME)
    run(go())
    assert w.out == [FRAME]


def test_new_call_is_held_until_status_says_muted():
    answers = {"v": None}
    pokes = []
    hub = AudioHub(mute_gate=lambda start: answers["v"], on_call_start=lambda: pokes.append(1))
    gate, w = _CallGate(hub), FakeWriter()

    async def go():
        gate.begin(audio.time.monotonic())
        await gate.frame(w, FRAME)
        await gate.frame(w, FRAME)
        assert w.out == []                   # held: nothing leaks before we know
        answers["v"] = True                  # status arrives: muted talkgroup
        await gate.frame(w, FRAME)
    run(go())
    assert w.out == [SILENT, SILENT, SILENT]
    assert hub.muted_now


def test_undecided_call_plays_after_the_limit(monkeypatch):
    monkeypatch.setattr(audio, "MUTE_DECIDE_MAX", 0.05)
    hub = AudioHub(mute_gate=lambda start: None)
    gate, w = _CallGate(hub), FakeWriter()

    async def go():
        gate.begin(audio.time.monotonic())
        await gate.frame(w, FRAME)
        await asyncio.sleep(0.08)
        await gate.frame(w, FRAME)
    run(go())
    assert w.out == [FRAME, FRAME]


def test_mute_toggled_mid_call_applies_at_once():
    answers = {"v": False}
    hub = AudioHub(mute_gate=lambda start: answers["v"])
    gate, w = _CallGate(hub), FakeWriter()

    async def go():
        gate.begin(0.0)
        await gate.frame(w, FRAME)
        answers["v"] = True
        await gate.frame(w, FRAME)
        answers["v"] = None                  # status momentarily blank: keep muting
        await gate.frame(w, FRAME)
    run(go())
    assert w.out == [FRAME, SILENT, SILENT]


def test_main_mute_gate(monkeypatch):
    import server.main as main
    monkeypatch.setattr(main.tg_lists, "count", lambda kind: 1)
    monkeypatch.setattr(main.tg_lists, "has", lambda kind, tgid: tgid == 100)
    monkeypatch.setattr(main, "_last_status_at", 10.0)
    monkeypatch.setattr(main, "_last_tgid", 100)
    assert main._mute_gate(5.0) is True
    assert main._mute_gate(11.0) is None     # status older than the call
    monkeypatch.setattr(main, "_last_tgid", 200)
    assert main._mute_gate(5.0) is False
    monkeypatch.setattr(main.tg_lists, "count", lambda kind: 0)
    assert main._mute_gate(11.0) is False    # nothing muted: never hold audio


def test_next_call_does_not_inherit_mute():
    """Review round 3: muted TG 100 then TG 200 must not log TG 200 as muted."""
    answers = {"v": True}
    hub = AudioHub(mute_gate=lambda start: answers["v"])
    gate, w = _CallGate(hub), FakeWriter()

    async def go():
        gate.begin(audio.time.monotonic())
        await gate.frame(w, FRAME)
        assert hub.muted_now is True
        gate.end()                           # OP25's end-of-call flag
        assert hub.muted_now is False
        answers["v"] = None                  # next call: status not in yet
        gate.begin(audio.time.monotonic())
        assert hub.muted_now is False
        await gate.frame(w, FRAME)           # held, still not muted
        assert hub.muted_now is False
        answers["v"] = False
        await gate.frame(w, FRAME)
    run(go())
    assert hub.muted_now is False
    assert w.out == [SILENT, FRAME, FRAME]
