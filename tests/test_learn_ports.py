"""Ports Squelch's OP25s use come from squelch.env, and a learn-mode check
where OP25 never started is an error, not a verdict."""
import asyncio
import importlib
import socket

import pytest

from server import audio, op25_config
from server import tracker as tr
from server.learn_engine import Engine, summarize
from server.learn_mode import LearnAbort, LearnError, LearnMode
from server.store import Store

from tests.test_tracker import FakeOP25, make_run, make_tracker


@pytest.fixture
def reload_with_env(monkeypatch):
    """Reload modules with env vars set; reload them again clean afterwards."""
    touched = []

    def apply(env, *modules):
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        for m in modules:
            importlib.reload(m)
            touched.append(m)
        return modules

    yield apply
    for k in ("SQUELCH_LEARN_OP25_PORT", "SQUELCH_LEARN_AUDIO_PORT",
              "SQUELCH_OP25_HTTP_PORT", "SQUELCH_OP25_AUDIO_PORT"):
        monkeypatch.delenv(k, raising=False)
    for m in touched:
        importlib.reload(m)


def test_learn_ports_from_env_reach_config_and_fetch(reload_with_env, monkeypatch, tmp_path):
    reload_with_env({"SQUELCH_LEARN_OP25_PORT": "18582", "SQUELCH_LEARN_AUDIO_PORT": "18583"}, tr)
    cfg = tr.learn_config(851.0125, {"serial": "A"})
    assert cfg["terminal"]["terminal_type"] == "http:127.0.0.1:18582"
    assert cfg["channels"][0]["destination"] == "udp://127.0.0.1:18583"
    assert tr.smartnet_config(851.0125, {"serial": "A"})["terminal"]["terminal_type"] == "http:127.0.0.1:18582"
    urls = []

    async def fake_fetch(client, url, timeout=3.0):
        urls.append(url)
        return None
    monkeypatch.setattr(tr.op25_client, "fetch_update", fake_fetch)
    asyncio.run(tr.fetch_update())
    assert urls == ["http://127.0.0.1:18582"]


def test_bad_port_values_fall_back(monkeypatch):
    for bad in ("", "abc", "0", "70000"):
        monkeypatch.setenv("X_PORT", bad)
        assert op25_config.env_port("X_PORT", 8090) == 8090
    monkeypatch.setenv("X_PORT", " 18581 ")
    assert op25_config.env_port("X_PORT", 8090) == 18581


def test_main_op25_ports_from_env(reload_with_env, monkeypatch):
    monkeypatch.delenv("OP25_URL", raising=False)
    from server import receivers
    reload_with_env({"SQUELCH_OP25_HTTP_PORT": "18581", "SQUELCH_OP25_AUDIO_PORT": "18584"},
                    op25_config, audio, receivers)
    system = {"name": "S", "control_channels": ["851.0125"], "nac": "0", "wacn": "0", "sysid": "0",
              "modulation": "cqpsk"}
    cfg = op25_config.build_op25_config(system, op25_config.normalize_sdr({}))
    assert cfg["terminal"]["terminal_type"] == "http:127.0.0.1:18581"
    assert {ch["destination"] for ch in cfg["channels"]} == {"udp://127.0.0.1:18584"}
    assert receivers.OP25_URL == "http://127.0.0.1:18581"
    assert audio.DEFAULT_SOURCE == "udp://127.0.0.1:18584"


class DeadOP25(FakeOP25):
    """An OP25 that never comes up: its http terminal never answers."""

    def __init__(self, log_line="OSError: [Errno 98] Address already in use", exits=False):
        super().__init__({})
        self.log_line, self.exits = log_line, exits

    async def launch(self, cfg, freq_mhz, workdir):
        await super().launch(cfg, freq_mhz, workdir)
        with open(workdir / "op25-learn.log", "a") as f:
            f.write("Traceback (most recent call last):\n" + self.log_line + "\n")

        class Proc:
            returncode = 1 if self.exits else None
        return Proc()

    async def fetch(self):
        return None


def test_check_that_never_started_is_an_error_not_a_verdict(tmp_path):
    op = DeadOP25()
    t = make_tracker(Store(tmp_path / "squelch.db"), op, tmp_path)
    run = make_run([{"freq_mhz": 852.7625, "margin_db": 30}])
    asyncio.run(t(run, run.candidates[0], run.dongles[0]))
    c = run.candidates[0]
    assert c["verdict"] == "error"
    assert "port 8090 is in use" in c["detail"] and "Address already in use" in c["detail"]
    assert len(op.launched) == 1 and op.stopped == 1     # no C4FM or SmartNet retry
    assert op.t >= t.start_seconds


def test_exited_op25_fails_fast_with_its_last_log_line(tmp_path):
    op = DeadOP25("RuntimeError: Failed to open rtlsdr device #0.", exits=True)
    t = make_tracker(Store(tmp_path / "squelch.db"), op, tmp_path)
    run = make_run([{"freq_mhz": 853.1, "margin_db": 12}])
    asyncio.run(t(run, run.candidates[0], run.dongles[0]))
    c = run.candidates[0]
    assert c["verdict"] == "error" and "dongle is busy" in c["detail"] and "#0" in c["detail"]
    assert op.t == 0          # didn't wait out start_seconds


def test_lock_time_counts_from_first_answer(tmp_path):
    op = FakeOP25({851012500: (1, 3)})
    answers = op.fetch
    calls = [0]

    async def slow_start():
        calls[0] += 1
        return None if calls[0] <= 30 else await answers()     # 15 s of start-up
    op.fetch = slow_start
    t = make_tracker(Store(tmp_path / "squelch.db"), op, tmp_path)    # lock 10 s, start 20 s
    run = make_run([{"freq_mhz": 851.0125, "margin_db": 25}])
    asyncio.run(t(run, run.candidates[0], run.dongles[0]))
    assert run.candidates[0]["verdict"] == "p25_cc"


def test_run_stops_when_first_checks_all_fail_to_start(tmp_path):
    store = Store(tmp_path / "squelch.db")
    op = DeadOP25()
    t = make_tracker(store, op, tmp_path)
    cands = [{"freq_mhz": 851.0 + i, "margin_db": 15, "power_db": -40, "duty": 1.0} for i in range(6)]

    async def sweep(*a, **kw):
        return []
    eng = Engine(store, sweep=sweep, check=t, sweep_dir=tmp_path / "learn")
    run = make_run(cands)
    store.save_candidates(run.id, run.candidates)
    q = asyncio.Queue()

    async def go():
        for c in run.candidates:
            await q.put(c)
        await q.put(None)
        await eng._check_loop(run, q, run.dongles[0])
    with pytest.raises(LearnAbort, match="port 8090 is in use"):
        asyncio.run(go())
    assert [c["verdict"] for c in run.candidates] == ["error"] * 3 + [""] * 3
    saved = {r["freq_mhz"]: r["verdict"] for r in store.list_candidates(run.id)}
    assert sorted(saved.values()) == ["", "", "", "error", "error", "error"]
    assert "can't start" in run.message


def test_a_run_that_started_once_keeps_going_past_failures(tmp_path):
    op = FakeOP25({851012500: (1, 3)}, voice=())
    t = make_tracker(Store(tmp_path / "squelch.db"), op, tmp_path)
    run = make_run([{"freq_mhz": 851.0125, "margin_db": 25}] +
                   [{"freq_mhz": 853.0 + i, "margin_db": 12} for i in range(4)])
    asyncio.run(t(run, run.candidates[0], run.dongles[0]))
    dead = DeadOP25()
    t.launch, t.fetch = dead.launch, dead.fetch
    for c in run.candidates[1:]:
        asyncio.run(t(run, c, run.dongles[0]))
    assert [c["verdict"] for c in run.candidates] == ["p25_cc"] + ["error"] * 4


def test_summary_does_not_count_errors_as_checked():
    text = summarize([{"verdict": "p25_cc"}, {"verdict": "not_p25"}, {"verdict": "error"}, {"verdict": "error"}])
    assert text.startswith("Checked 2 candidates: 1 P25 control channel.")
    assert "2 candidates couldn't be checked" in text


def test_port_problem_sees_a_wildcard_listener():
    holder = socket.socket()
    holder.bind(("0.0.0.0", 0))
    holder.listen()
    port = holder.getsockname()[1]
    try:
        assert "port %d is in use" % port in tr.port_problem(port)
    finally:
        holder.close()
    assert tr.port_problem(port) is None


def test_learn_mode_refuses_to_start_when_preflight_fails(tmp_path):
    lm = LearnMode(Store(tmp_path / "squelch.db"), preflight=lambda: "OP25 can't start: port 8090 is in use")
    with pytest.raises(LearnError, match="port 8090"):
        asyncio.run(lm.start(["800"], 5))
    assert not lm.active
