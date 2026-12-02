"""SDRTrunk side of Squelch: config, playlist, tuner list, call uploads, clips."""
import asyncio
import json
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import sdrtrunk
from server.audio import AudioHub
from server.security import RequestGuard

EXAMPLE = Path(__file__).resolve().parent.parent / "config" / "sdrtrunk.json.example"


def example_cfg(**kw):
    raw = json.loads(EXAMPLE.read_text())
    raw.update(api_key="k" * 32, **kw)
    return sdrtrunk.normalize(raw)


def Dongle(sysname, serial):
    return SimpleNamespace(sysname=sysname, serial=serial)


# ── config ────────────────────────────────────────────────────────────────────

def test_example_is_american_airlines():
    cfg = example_cfg()
    (aa,) = cfg["systems"]
    assert aa["name"] == "American Airlines" and aa["type"] == "capacity_plus"
    assert aa["frequencies_mhz"] == [855.9875, 856.2375, 857.2375, 857.7625]
    assert len(aa["talkgroups"]) == 21 and cfg["enabled"] is False


def test_load_creates_config_with_key(tmp_path):
    path = tmp_path / "sdrtrunk.json"
    cfg = sdrtrunk.load(path, EXAMPLE)
    assert len(cfg["api_key"]) >= 16 and not cfg["enabled"]
    assert sdrtrunk.load(path, EXAMPLE)["api_key"] == cfg["api_key"]     # kept
    assert oct(path.stat().st_mode & 0o777) == "0o600"


@pytest.mark.parametrize("change,msg", [
    ({"type": "tier3"}, "type must be"),
    ({"frequencies_mhz": []}, "repeater frequencies"),
    ({"frequencies_mhz": [851.0, 856.0]}, "more than one"),
    ({"talkgroups": [{"tgid": 5}, {"tgid": 5}]}, "listed twice"),
])
def test_bad_systems_are_refused(change, msg):
    raw = json.loads(EXAMPLE.read_text())
    raw["systems"][0].update(change)
    with pytest.raises(sdrtrunk.ConfigError, match=msg):
        sdrtrunk.normalize(raw)


def test_serial_is_checked():
    with pytest.raises(sdrtrunk.ConfigError):
        sdrtrunk.normalize({"serial": "a,b"})


# ── playlist ──────────────────────────────────────────────────────────────────

def test_playlist_for_capacity_plus():
    root = ET.fromstring(sdrtrunk.build_playlist(example_cfg(), port=8888))
    assert root.tag == "playlist" and root.get("version") == "4"

    (ch,) = root.findall("channel")
    assert ch.get("system") == "American Airlines" and ch.get("enabled") == "true"
    assert ch.findtext("alias_list_name") == sdrtrunk.ALIAS_LIST
    src = ch.find("source_configuration")
    assert src.get("type") == "sourceConfigTunerMultipleFrequency"
    assert [f.text for f in src.findall("frequency")] == ["855987500", "856237500", "857237500", "857762500"]
    dec = ch.find("decode_configuration")
    assert dec.get("type") == "decodeConfigDMR"
    slots = [(t.get("lsn"), t.get("downlink")) for t in dec.findall("timeslot")]
    assert slots[:4] == [("1", "855987500"), ("2", "855987500"), ("3", "856237500"), ("4", "856237500")]
    assert len(slots) == 8 and slots[-1] == ("8", "857762500")

    aliases = root.findall("alias")
    assert len(aliases) == 22                        # 21 talkgroups + the catch-all
    first = aliases[0]
    assert first.get("name") == "AA Ops 103"
    ids = {i.get("type"): i for i in first.findall("id")}
    assert ids["talkgroup"].get("value") == "103" and ids["talkgroup"].get("protocol") == "DMR"
    assert ids["broadcastChannel"].get("channel") == "Squelch 1"
    catch_all = {i.get("type"): i for i in aliases[-1].findall("id")}
    assert catch_all["talkgroupRange"].get("min") == "1"

    (stream,) = root.findall("stream")
    assert stream.get("type") == "RdioScannerConfiguration" and stream.get("name") == "Squelch 1"
    assert stream.get("host") == "http://127.0.0.1:8888/api/sdrtrunk/call-upload"
    assert stream.get("api_key") == "k" * 32 and stream.get("system_id") == "1"
    assert stream.findtext("format") == "MP3"


def test_names_are_escaped():
    raw = json.loads(EXAMPLE.read_text())
    raw["systems"][0]["talkgroups"] = [{"tgid": 1, "tag": 'A&B <"ops">'}]
    root = ET.fromstring(sdrtrunk.build_playlist(sdrtrunk.normalize(raw), port=1))
    assert root.find("alias").get("name") == 'A&B <"ops">'


# ── tuner list ────────────────────────────────────────────────────────────────

def test_tuner_ids_match_sdrtrunk():
    assert sdrtrunk.sdrtrunk_tuner_id("1-1.2") == "RTL-2832 USB Bus:1 Port:1.2"
    assert sdrtrunk.sdrtrunk_tuner_id("3-4") == "RTL-2832 USB Bus:3 Port:4"
    assert sdrtrunk.sdrtrunk_tuner_id("usb1") is None


def test_every_dongle_but_ours_is_disabled():
    existing = {"disabledTuners": [{"tunerClass": "RTL2832", "id": "RTL-2832 USB Bus:9 Port:9"},
                                   {"tunerClass": "AIRSPY", "id": "x"}],
                "tunerConfigurations": [{"type": "rtl2832TunerConfiguration", "uniqueID": "SDR3"}]}
    dongles = [Dongle("1-1.1", "P25CC"), Dongle("1-1.2", "P25VC"), Dongle("1-1.3", "SDR3")]
    state = sdrtrunk.tuner_state(existing, dongles, "SDR3")
    ids = {d["id"] for d in state["disabledTuners"]}
    assert ids == {"x", "RTL-2832 USB Bus:1 Port:1.1", "RTL-2832 USB Bus:1 Port:1.2"}
    assert state["tunerConfigurations"] == existing["tunerConfigurations"]


def test_write_files(tmp_path):
    paths = sdrtrunk.write_files(example_cfg(serial="SDR3"), [Dongle("1-1", "P25")], home=tmp_path, port=8888)
    assert paths[0] == tmp_path / "SDRTrunk" / "playlist" / "default.xml"
    ET.fromstring(paths[0].read_text())
    assert json.loads(paths[1].read_text())["disabledTuners"][0]["id"] == "RTL-2832 USB Bus:1 Port:1"


def test_problems(monkeypatch):
    monkeypatch.setattr(sdrtrunk, "installed", lambda: True)
    monkeypatch.setattr(sdrtrunk, "jmbe_library", lambda: Path("/x/jmbe-2.1.1.jar"))
    dongles = [Dongle("1-1", "CC"), Dongle("1-2", "SDR3")]
    assert sdrtrunk.problems(example_cfg(serial="SDR3"), dongles, ["CC"]) == []
    assert "OP25's" in sdrtrunk.problems(example_cfg(serial="CC"), dongles, ["CC"])[0]
    assert "plugged in" in sdrtrunk.problems(example_cfg(serial="NOPE"), dongles, ["CC"])[0]
    assert "Pick the dongle" in sdrtrunk.problems(example_cfg(), dongles, ["CC"])[0]
    assert any("first dongle" in p for p in sdrtrunk.problems(example_cfg(serial="SDR3"), dongles, [""]))



def test_missing_codec_is_shown_but_does_not_block(monkeypatch):
    monkeypatch.setattr(sdrtrunk, "installed", lambda: True)
    monkeypatch.setattr(sdrtrunk, "jmbe_library", lambda: None)
    found = sdrtrunk.problems(example_cfg(serial="SDR3"), [Dongle("1-2", "SDR3")], ["CC"])
    assert found == [sdrtrunk.CODEC_MISSING]
    assert found[0].startswith("DMR audio codec missing")
    assert found[0].startswith(sdrtrunk.NON_BLOCKING)


def test_jmbe_library_picks_newest_built_jar(tmp_path):
    assert sdrtrunk.jmbe_library(tmp_path / "none") is None
    (tmp_path / "jmbe-2.1.1.jar").write_bytes(b"x")
    (tmp_path / "jmbe-2.2.0.jar").write_bytes(b"")          # half-written: ignored
    assert sdrtrunk.jmbe_library(tmp_path) == (tmp_path / "jmbe-2.1.1.jar").resolve()


def test_java_prefs_point_at_jmbe_and_turn_off_uncalibrated_vector(tmp_path):
    jar = tmp_path / "jmbe-2.1.1.jar"
    decoder = tmp_path / sdrtrunk.JMBE_PREFS
    decoder.parent.mkdir(parents=True)
    decoder.write_text('''<?xml version="1.0" encoding="UTF-8" standalone="no"?>
<!DOCTYPE map SYSTEM "http://java.sun.com/dtd/preferences.dtd">
<map MAP_XML_VERSION="1.0"><entry key="alert.jmbe.required" value="false"/></map>''')
    sdrtrunk.write_java_prefs(tmp_path, jar)
    text = decoder.read_text()
    assert text.startswith('<?xml version="1.0" encoding="UTF-8" standalone="no"?>\n<!DOCTYPE map')
    assert sdrtrunk.read_prefs(decoder) == {"alert.jmbe.required": "false",   # SDRTrunk's own entry kept
                                            "path.jmbe.library.1.0.0": str(jar)}
    assert sdrtrunk.read_prefs(tmp_path / sdrtrunk.VECTOR_PREFS) == {"vector.enabled": "false"}


def test_java_prefs_leave_a_hand_calibration_alone(tmp_path):
    cal = tmp_path / sdrtrunk.CALIBRATION_PREFS
    cal.parent.mkdir(parents=True)
    cal.write_text('<map MAP_XML_VERSION="1.0"><entry key="MIXER_COMPLEX - V2" value="VECTOR_SIMD_PREFERRED"/></map>')
    assert sdrtrunk.write_java_prefs(tmp_path, None) == []
    assert not (tmp_path / sdrtrunk.VECTOR_PREFS).exists()
    assert not (tmp_path / sdrtrunk.JMBE_PREFS).exists()


def test_write_files_includes_java_prefs(tmp_path):
    jar = tmp_path / "jmbe-2.1.1.jar"
    paths = sdrtrunk.write_files(example_cfg(serial="SDR3"), [], home=tmp_path, port=8888, jmbe=jar)
    assert tmp_path / sdrtrunk.JMBE_PREFS in paths and tmp_path / sdrtrunk.VECTOR_PREFS in paths


# ── uploads ───────────────────────────────────────────────────────────────────

class FakeStore:
    def __init__(self):
        self.calls = []

    def add_call(self, **row):
        self.calls.append(row)
        return len(self.calls)


class FakeHub:
    def __init__(self):
        self.clips = []

    def play_clip(self, pcm, info):
        self.clips.append((pcm, info))
        return True

    def drop_clips(self, keep):
        self.clips = [c for c in self.clips if keep(c[1])]


def make_ingest(tmp_path, flags=None, save_audio=True, p25_hold=lambda: False):
    """flags: {tgid: {"mute": True, ...}} applied to the example system."""
    cfg = example_cfg()
    for t in cfg["systems"][0]["talkgroups"]:
        t.update((flags or {}).get(t["tgid"], {}))
    store, hub, logged = FakeStore(), FakeHub(), []
    call_log = SimpleNamespace(dir=tmp_path, save_audio=save_audio, min_free=0, disk_free=lambda p: 10 ** 12)

    async def decode(audio):
        return b"\x01\x00" * 8000 * 3              # 3 seconds

    async def on_call(row):
        logged.append(row)

    ing = sdrtrunk.Ingest(store, call_log, hub, config=lambda: cfg,
                          on_call=on_call, decode=decode, p25_hold=p25_hold)
    return ing, store, hub, logged


FORM = {"key": "k" * 32, "system": "1", "talkgroup": "110", "source": "4021", "frequency": "856237500",
        "dateTime": "1764626400", "talkgroupLabel": "AA Ops 110"}


def test_test_upload_reply(tmp_path):
    ing, store, *_ = make_ingest(tmp_path)
    status, text = asyncio.run(ing.handle({"key": "k" * 32, "system": "1", "test": "1"}, None))
    assert text.lower().startswith(sdrtrunk.TEST_REPLY) and store.calls == [] and ing.tests == 1


def test_wrong_key_or_system(tmp_path):
    ing, store, *_ = make_ingest(tmp_path)
    assert asyncio.run(ing.handle({**FORM, "key": "nope"}, b"mp3"))[0] == 401
    assert asyncio.run(ing.handle({**FORM, "system": "2"}, b"mp3"))[0] == 417
    assert store.calls == [] and ing.rejected == 2


def test_call_is_logged_saved_and_played(tmp_path):
    ing, store, hub, logged = make_ingest(tmp_path)
    status, text = asyncio.run(ing.handle(FORM, b"ID3fake-mp3"))
    assert (status, text) == (200, sdrtrunk.OK_REPLY)
    (row,) = store.calls
    assert row["tgid"] == 110 and row["tag"] == "AA Ops 110" and row["system"] == "American Airlines"
    assert row["src"] == 4021 and row["freq"] == 856237500 and row["duration"] == 3.0
    assert row["started"] == 1764626400 and row["muted"] == 0
    assert (tmp_path / row["file"]).read_bytes() == b"ID3fake-mp3"
    assert hub.clips[0][1]["tag"] == "AA Ops 110" and logged[0]["id"] == 1


def test_unlisted_talkgroup_uses_config_name_or_none(tmp_path):
    ing, store, *_ = make_ingest(tmp_path)
    asyncio.run(ing.handle({**FORM, "talkgroup": "103", "talkgroupLabel": ""}, b"x"))
    asyncio.run(ing.handle({**FORM, "talkgroup": "999", "talkgroupLabel": "American Airlines (other)"}, b"x"))
    assert [c["tag"] for c in store.calls] == ["AA Ops 103", ""]


def test_muted_talkgroup_keeps_no_audio(tmp_path):
    for flag in ("mute", "lockout"):
        ing, store, hub, logged = make_ingest(tmp_path, flags={110: {flag: True, "alert": True}})
        asyncio.run(ing.handle(FORM, b"x"))
        assert store.calls[0]["muted"] == 1 and "file" not in store.calls[0] and hub.clips == []
        assert logged[0]["alert"] is False


def test_dmr_settings_are_per_system_not_p25_lists(tmp_path):
    # TG 110 flags live in sdrtrunk.json; nothing else mutes it.
    ing, store, hub, logged = make_ingest(tmp_path, flags={110: {"alert": True, "priority": 1}})
    asyncio.run(ing.handle(FORM, b"x"))
    assert store.calls[0]["muted"] == 0 and logged[0]["alert"] is True
    assert hub.clips[0][1]["priority"] == 1


def test_squelch_name_beats_sdrtrunk_label(tmp_path):
    ing, store, *_ = make_ingest(tmp_path, flags={110: {"tag": "Ramp control"}})
    asyncio.run(ing.handle(FORM, b"x"))
    assert store.calls[0]["tag"] == "Ramp control"


def test_hold_plays_only_the_held_talkgroup(tmp_path):
    ing, store, hub, _ = make_ingest(tmp_path)
    asyncio.run(ing.handle({**FORM, "talkgroup": "103"}, b"x"))
    held = ing.set_hold({"system": "American Airlines", "tgid": 110, "tag": "AA Ops 110"})
    assert held["tgid"] == 110 and hub.clips == []           # waiting TG 103 call dropped
    asyncio.run(ing.handle(FORM, b"x"))
    asyncio.run(ing.handle({**FORM, "talkgroup": "103"}, b"x"))
    assert [c[1]["tgid"] for c in hub.clips] == [110]
    assert len(store.calls) == 3                              # every call still logged
    ing.set_hold(None)
    asyncio.run(ing.handle({**FORM, "talkgroup": "103"}, b"x"))
    assert [c[1]["tgid"] for c in hub.clips] == [110, 103]


def test_p25_hold_keeps_dmr_calls_quiet(tmp_path):
    ing, store, hub, _ = make_ingest(tmp_path, p25_hold=lambda: True)
    asyncio.run(ing.handle(FORM, b"x"))
    assert hub.clips == [] and len(store.calls) == 1


def test_talkgroup_settings_validate():
    cfg = example_cfg()
    cfg["systems"][0]["talkgroups"][0]["priority"] = 12
    with pytest.raises(sdrtrunk.ConfigError):
        sdrtrunk.normalize(cfg)
    tg = sdrtrunk.normalize(example_cfg())["systems"][0]["talkgroups"][0]
    assert tg == {"tgid": 103, "tag": "AA Ops 103", "priority": 3, "mute": False, "lockout": False,
                  "alert": False}


def test_upload_endpoint_skips_tailscale_user_check(tmp_path, monkeypatch):
    ing, store, *_ = make_ingest(tmp_path)
    monkeypatch.setattr(sdrtrunk, "ingest", ing)
    app = FastAPI()
    app.include_router(sdrtrunk.router)
    app.add_middleware(RequestGuard, allowed_hosts=["127.0.0.1"], allowed_origins=[],
                       allowed_users=["tyler@github"])
    c = TestClient(app)
    h = {"Host": "127.0.0.1:8888"}
    r = c.post("/api/sdrtrunk/call-upload", headers=h, data=FORM,
               files={"audio": ("call.mp3", b"ID3", "audio/mpeg")})
    assert r.status_code == 200 and r.text == sdrtrunk.OK_REPLY
    assert c.get("/api/sdrtrunk", headers=h).status_code == 403        # everything else still checked


# ── clips in the audio hub ────────────────────────────────────────────────────

class Writer:
    def __init__(self):
        self.mid_call = False
        self.written = b""
        self.last_write = None

    async def write_pcm(self, data):
        self.written += data

    def drop_partial(self):
        pass


def test_clip_waits_for_p25_and_plays():
    async def run():
        events = []
        hub = AudioHub("udp://127.0.0.1:1", on_clip=events.append)
        hub._subs.add(asyncio.Queue())
        hub.last_upstream_byte = time.monotonic()              # P25 just spoke
        assert hub.play_clip(b"\x00\x01" * 400, {"tgid": 110})  # 0.1 s
        w = Writer()
        task = asyncio.create_task(hub._play_clips(w))
        await asyncio.sleep(0.5)
        assert w.written == b"" and hub.status()["clips_waiting"] == 1
        hub.last_upstream_byte = time.monotonic() - 10         # quiet now
        await asyncio.sleep(0.6)
        task.cancel()
        assert w.written == b"\x00\x01" * 400
        assert events == [{"tgid": 110}, None] and hub.clips_played == 1
    asyncio.run(run())


def test_p25_cuts_a_clip_off():
    async def run():
        hub = AudioHub("udp://127.0.0.1:1")
        w = Writer()
        task = asyncio.create_task(hub._play_one(w, b"\x00" * 320 * 50, {}))   # 1 s
        await asyncio.sleep(0.1)
        w.mid_call = True
        await task
        assert 0 < len(w.written) < 320 * 50 and hub.clip_now is None
    asyncio.run(run())


def test_no_clips_without_listeners():
    hub = AudioHub("udp://127.0.0.1:1")
    assert hub.play_clip(b"\x00\x00", {}) is False


def sdrtrunk_body(fields: dict, audio: bytes) -> tuple[bytes, str]:
    """A request body built the way SDRTrunk's RdioScannerBuilder builds it:
    no Content-Type on the audio part, filename before name."""
    boundary = "--sdrtrunk-sdrtrunk-sdrtrunk"
    out = "".join(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n"
                  for k, v in fields.items())
    out += f"--{boundary}\r\nContent-Disposition: form-data; filename=\"20261201_223000AA.mp3\"; name=\"audio\"\r\n\r\n"
    body = out.encode() + audio + f"\r\n--{boundary}--\r\n".encode()
    return body, f"multipart/form-data; boundary={boundary}"


def test_upload_in_sdrtrunks_exact_format(tmp_path, monkeypatch):
    ing, store, *_ = make_ingest(tmp_path)
    monkeypatch.setattr(sdrtrunk, "ingest", ing)
    app = FastAPI()
    app.include_router(sdrtrunk.router)
    c = TestClient(app)
    audio = bytes(range(256)) * 40            # binary, with CR/LF bytes inside
    body, ctype = sdrtrunk_body({**FORM, "talkerAlias": "", "patches": "[]"}, audio)
    r = c.post("/api/sdrtrunk/call-upload", content=body,
               headers={"Content-Type": ctype, "User-Agent": "sdrtrunk"})
    assert r.status_code == 200 and r.text == sdrtrunk.OK_REPLY
    assert (tmp_path / store.calls[0]["file"]).read_bytes() == audio

    body, ctype = sdrtrunk_body({"key": "k" * 32, "system": "1", "test": "1"}, b"")
    r = c.post("/api/sdrtrunk/call-upload", content=body, headers={"Content-Type": ctype})
    assert r.text.lower().startswith("incomplete call data: no talkgroup")


# ── DMR systems from RadioReference, talkgroup edits ─────────────────────────

RR_AA = {
    "rr_sid": 13760, "name": "American Airlines", "system_type": "DMR", "flavor": "Motorola Capacity Plus",
    "sites": [{"description": "PHX Sky Harbor", "freqs": [
        {"freq_mhz": 857.7625, "lcn": 4, "use": ""}, {"freq_mhz": 855.9875, "lcn": 1, "use": ""},
        {"freq_mhz": 857.2375, "lcn": 3, "use": ""}, {"freq_mhz": 856.2375, "lcn": 2, "use": ""}]}],
    "talkgroups": [{"tgid": 103, "alpha": "AA Ops 103", "encrypted": 0},
                   {"tgid": 104, "alpha": "AA Secure", "encrypted": 1},
                   {"tgid": 110, "alpha": "", "description": "Ramp", "encrypted": 0}],
}


def test_system_from_rr_orders_by_lcn_and_drops_encrypted():
    s = sdrtrunk.system_from_rr(RR_AA)
    assert s["frequencies_mhz"] == [855.9875, 856.2375, 857.2375, 857.7625]
    assert [(t["tgid"], t["tag"]) for t in s["talkgroups"]] == [(103, "AA Ops 103"), (110, "Ramp")]
    assert s["rr_sid"] == 13760 and s["site"] == "PHX Sky Harbor"
    with pytest.raises(sdrtrunk.ConfigError):
        sdrtrunk.system_from_rr({**RR_AA, "system_type": "Project 25 Phase II"})


def test_reimport_keeps_squelch_settings(tmp_path, monkeypatch):
    path = tmp_path / "sdrtrunk.json"
    monkeypatch.setattr(sdrtrunk, "CONFIG_FILE", path)
    monkeypatch.setattr(sdrtrunk, "load", lambda p=path, example=None: sdrtrunk.normalize(
        json.loads(path.read_text())) if path.exists() else sdrtrunk.normalize({"api_key": "k" * 32}))
    monkeypatch.setattr(sdrtrunk, "save", lambda cfg, p=path: (path.write_text(json.dumps(cfg)), cfg)[1])
    sdrtrunk.add_system(sdrtrunk.system_from_rr(RR_AA))
    sdrtrunk.set_talkgroup("American Airlines", 103, {"tag": "Ramp north", "lockout": True, "mute": None})
    sdrtrunk.set_talkgroup("American Airlines", 999, {"alert": True})          # heard, not on RR
    cfg = sdrtrunk.add_system(sdrtrunk.system_from_rr(RR_AA))
    tgs = {t["tgid"]: t for t in cfg["systems"][0]["talkgroups"]}
    assert tgs[103]["tag"] == "Ramp north" and tgs[103]["lockout"] is True
    assert tgs[999]["alert"] is True and len(cfg["systems"]) == 1
    cfg = sdrtrunk.remove_system("American Airlines")
    assert cfg["systems"] == []
