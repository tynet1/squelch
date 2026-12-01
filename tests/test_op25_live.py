"""
Real-OP25 integration paths: multi_rx status normalization, the commands
Squelch sends to multi_rx, and the audio hub reading OP25's UDP voice
(boatbod op25_audio framing: 320-byte s16le 8 kHz frames, 2-byte flags).
"""

import asyncio
import json
import math
import shutil
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from server import op25_client
from server.audio import AudioHub, parse_source

MOCK = str(Path(__file__).parent.parent / "scripts" / "mock_op25.py")

# Shape copied from boatbod multi_rx: rx_ctl.to_json + get_chan_status.
UPDATE = [
    {"json_type": "trunk_update", "nac": 0,
     "0": {"type": "p25", "system": "Metro", "rxchan": 851012500, "nac": 0x293,
           "wacn": 0xBEE00, "sysid": 0x3A1, "last_tsbk": 1700000000.5,
           "top_line": "P25  NAC 293  CC 851.012500  tsbks 99"}},
    {"json_type": "channel_update", "channels": ["0", "1"],
     "0": {"name": "Control", "freq": 851012500, "tgid": None, "tag": "Control Channel",
           "system": "Metro", "srcaddr": 0, "encrypted": 0, "msgqid": 0, "hold_tgid": 0},
     "1": {"name": "Voice", "freq": 852337500, "tgid": 2101, "tag": "PD Main",
           "system": "Metro", "srcaddr": 123456, "srctag": "Unit 5", "encrypted": 0,
           "emergency": 0, "msgqid": 1, "hold_tgid": 0}},
    {"json_type": "call_log", "log": []},
]


def test_normalize_in_call():
    s = op25_client.normalize_update(UPDATE)
    assert s["rx_sys"] == "Metro"
    assert s["tgid"] == 2101 and s["tgid_tag"] == "PD Main" and s["call_active"]
    assert s["du_freq"] == 852337500
    assert s["src_addr"] == 123456 and s["src_tag"] == "Unit 5"
    assert s["du_nac"] == 0x293 and s["du_wacn"] == 0xBEE00 and s["du_sysid"] == 0x3A1
    assert s["voice_msgqid"] == 1
    assert s["last_tsbk"] == 1700000000.5
    json.dumps(s)


def test_normalize_idle_single_dongle():
    upd = [UPDATE[0], {"json_type": "channel_update", "channels": ["0"],
                       "0": {"name": "Voice", "freq": 851012500, "tgid": None,
                             "tag": "Control Channel", "system": "Metro", "srcaddr": 0}}]
    s = op25_client.normalize_update(upd)
    assert s["tgid"] == 0 and not s["call_active"] and s["tgid_tag"] == ""
    assert s["voice_msgqid"] == 0


def test_normalize_unreachable():
    assert op25_client.normalize_update(None) is None
    # trunk_update only (e.g. before channels are up) still yields a status
    assert op25_client.normalize_update([UPDATE[0]])["rx_sys"] == "Metro"


def test_parse_source():
    assert parse_source("udp://127.0.0.1:23456") == ("udp", "127.0.0.1", 23456)
    assert parse_source("http://x:8080/feed")[0] == "http"
    with pytest.raises(ValueError):
        parse_source("udp://127.0.0.1")
    with pytest.raises(ValueError):
        parse_source("file:///dev/null")


def _free_port(kind=socket.SOCK_DGRAM):
    s = socket.socket(socket.AF_INET, kind)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _tone(n, hz=1000):
    return b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * hz * i / 8000)))
                    for i in range(n))


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_audio_hub_reads_op25_udp():
    async def run():
        port = _free_port()
        hub = AudioHub(f"udp://127.0.0.1:{port}", stall_timeout=5, idle_grace=0.1)
        q = hub.subscribe()
        for _ in range(50):
            if hub.upstream_state == "listening":
                break
            await asyncio.sleep(0.05)
        assert hub.upstream_state == "listening"

        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        frame = _tone(160)
        assert len(frame) == 320
        for _ in range(50):                     # 1 s of "call"
            tx.sendto(frame, ("127.0.0.1", port))
            await asyncio.sleep(0.02)
        assert hub.upstream_state == "live"
        assert hub.last_upstream_byte is not None
        tx.sendto(struct.pack("<h", 0), ("127.0.0.1", port))   # DRAIN: end of call

        got = 0
        deadline = time.monotonic() + 5
        while got < 2000 and time.monotonic() < deadline:
            got += len(await asyncio.wait_for(q.get(), 5))
        assert got >= 2000                       # MP3 came out of ffmpeg

        await asyncio.sleep(2.5)                 # past LIVE_HOLD with no frames
        assert hub.upstream_state == "listening"
        assert hub.upstream_restarts == 0        # quiet between calls is not a fault
        assert hub.status()["source"] == f"udp://127.0.0.1:{port}"
        hub.unsubscribe(q)
        await hub.shutdown()
        tx.close()

    asyncio.run(run())


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_audio_hub_retries_when_port_taken():
    async def run():
        blocker = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        blocker.bind(("127.0.0.1", 0))
        port = blocker.getsockname()[1]
        hub = AudioHub(f"udp://127.0.0.1:{port}", stall_timeout=5, idle_grace=0.1)
        q = hub.subscribe()
        await asyncio.sleep(0.5)
        assert hub.upstream_state == "reconnecting"
        assert "udp" in (hub.last_error or "")
        blocker.close()
        for _ in range(60):
            if hub.upstream_state == "listening":
                break
            await asyncio.sleep(0.1)
        assert hub.upstream_state == "listening"
        assert hub.last_error is None
        hub.unsubscribe(q)
        await hub.shutdown()

    asyncio.run(run())


@pytest.fixture
def mock_op25():
    http_port, audio_port = _free_port(socket.SOCK_STREAM), _free_port()
    proc = subprocess.Popen([sys.executable, MOCK, "--http-port", str(http_port),
                             "--audio", f"udp://127.0.0.1:{audio_port}"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{http_port}"
    for _ in range(50):
        try:
            httpx.post(url + "/", json=[{"command": "update", "arg1": 0, "arg2": 0}], timeout=0.5)
            break
        except httpx.HTTPError:
            time.sleep(0.1)
    yield url, audio_port
    proc.terminate()
    proc.wait(5)


def test_mock_speaks_multi_rx(mock_op25):
    url, audio_port = mock_op25

    async def run():
        async with httpx.AsyncClient() as c:
            upd = await op25_client.fetch_update(c, url)
            assert upd and {m["json_type"] for m in upd} >= {"trunk_update", "channel_update"}
            s = op25_client.normalize_update(upd)
            assert s["rx_sys"] == "Demo County P25"
            assert s["voice_msgqid"] == 1
            # Real multi_rx has no REST endpoints; neither does the mock.
            assert (await c.get(url + "/status.json")).status_code == 404
            # Wait for a call, hold it, lock it out, reload.
            for _ in range(80):
                s = op25_client.normalize_update(await op25_client.fetch_update(c, url))
                if s["call_active"]:
                    break
                await asyncio.sleep(0.1)
            assert s["call_active"]
            await op25_client.post_commands(c, url, [{"command": "hold", "arg1": 0, "arg2": 1}])
            s2 = op25_client.normalize_update(await op25_client.fetch_update(c, url))
            assert s2["hold_tgid"] == s["tgid"]
            await op25_client.post_commands(c, url, [{"command": "hold", "arg1": 0, "arg2": 1}])
            s3 = op25_client.normalize_update(await op25_client.fetch_update(c, url))
            assert s3["hold_tgid"] == 0

    asyncio.run(run())

    rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rx.bind(("127.0.0.1", audio_port))
    rx.settimeout(15)
    sizes = set()
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and 320 not in sizes:
        sizes.add(len(rx.recvfrom(4096)[0]))
    rx.close()
    assert 320 in sizes


def test_api_against_mock(mock_op25, monkeypatch, tmp_path):
    url, _ = mock_op25
    from fastapi.testclient import TestClient
    from server import main
    monkeypatch.setattr(main, "OP25_URL", url)
    sent = []
    real = op25_client.post_commands

    async def spy(client, base, cmds, timeout=3.0):
        sent.extend(c["command"] for c in cmds)
        return await real(client, base, cmds, timeout)
    monkeypatch.setattr(op25_client, "post_commands", spy)

    with TestClient(main.app) as c:
        r = c.get("/api/status")
        assert r.status_code == 200 and r.json()["rx_sys"] == "Demo County P25"
        assert c.post("/api/skip").json() == {"ok": True}
        assert c.post("/api/hold/11001").json() == {"ok": True}
        assert c.post("/api/scan").json() == {"ok": True}
        assert sent.count("hold") == 2 and "skip" in sent
        assert isinstance(c.get("/api/talkgroups").json(), list)
        svc = c.get("/api/services").json()
        assert svc["op25_api"] is True
        assert svc["audio"]["source"].startswith("udp://")


def test_talkgroups_from_tags_file(monkeypatch, tmp_path):
    from server import main
    (tmp_path / "tags.tsv").write_text("2101\tPD Main\t1\n2102\tPD TAC\t2\nbad line\n")
    (tmp_path / "trunk.tsv").write_text(
        '"Sysname"\t"Control Channel List"\t"Offset"\t"NAC"\t"Modulation"\t"TGID Tags File"\n'
        '"Metro"\t"851.0125"\t"0"\t"0x293"\t"cqpsk"\t"tags.tsv"\n')
    monkeypatch.setattr(main, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(main, "_last_tgid", 2102)
    assert main._tags_talkgroups() == [
        {"tgid": 2101, "tag": "PD Main", "priority": 1, "active": False},
        {"tgid": 2102, "tag": "PD TAC", "priority": 2, "active": True},
    ]
