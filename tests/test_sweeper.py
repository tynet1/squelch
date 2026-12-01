"""Sweeper (rtl_power) parsing and carrier detection, and the learn engine's
sweep stage, from a saved capture (tests/data/sweep_800.csv)."""
import asyncio
import os
import sys
from pathlib import Path

from server import sweeper
from server.learn_engine import Engine
from server.learn_mode import LearnRun
from server.store import Store

DATA = Path(__file__).parent / "data"
ROOT = Path(__file__).parent.parent


def passes():
    return sweeper.parse_csv((DATA / "sweep_800.csv").read_text().splitlines())


def test_parse_capture():
    ps = passes()
    assert len(ps) == 8
    assert len(ps[0].bins) == 320                    # 851-853 MHz in 6.25 kHz bins
    assert min(ps[0].bins) == 851_000_000


def test_new_pass_on_wraparound_with_same_stamp():
    line = "2026-12-01, 19:20:00, 851000000, 851012500, 6250.00, 1, -30, -31"
    ps = sweeper.parse_csv([line, line, "junk", line])
    assert len(ps) == 3


def test_candidates_are_narrow_and_always_on():
    found = {c.freq_mhz: c for c in sweeper.find_candidates(passes())}
    # Control channels in, including a weak one missed once; the pager is
    # always on too (OP25 rules it out later). Voice (3 of 8) and the 100 kHz
    # wide junk are out.
    assert set(found) == {851.0125, 851.5125, 852.7625}
    assert found[851.0125].duty == 1.0 and found[851.0125].margin_db > 20
    assert 0.8 <= found[851.5125].duty < 1.0
    order = [c.freq_mhz for c in sweeper.find_candidates(passes())]
    assert order == [852.7625, 851.0125, 851.5125]   # strongest first


def test_stricter_duty_drops_the_flaky_one():
    assert 851.5125 not in {c.freq_mhz for c in sweeper.find_candidates(passes(), duty_min=1.0)}


def test_rtl_power_command():
    cmd = sweeper.rtl_power_cmd("P25-NOOELEC", 851.0, 869.0, 6, ppm=-2.4, gain=sweeper.gain_db("LNA:39"))
    assert cmd[1:] == ["-d", "P25-NOOELEC", "-f", "851.0M:869.0M:6250", "-i", "2", "-e", "12s",
                       "-p", "-2", "-g", "39", "-"]
    assert sweeper.gain_db("") is None


def test_sweep_runs_rtl_power(tmp_path, monkeypatch):
    monkeypatch.setattr(sweeper, "RTL_POWER_BIN", str(ROOT / "scripts" / "mock_rtl_power.py"))
    seen = []
    out = tmp_path / "raw.csv"
    ps = asyncio.run(sweeper.sweep("0", 851.0, 853.0, 3, on_progress=lambda d, n: seen.append((d, n)),
                                   save_to=str(out), interval=1))
    assert len(ps) == 3 and seen[-1] == (1.0, 3)
    assert out.read_text().count("\n") >= 3
    assert {851.0125, 851.2625}.issubset({c.freq_mhz for c in sweeper.find_candidates(ps)})


def test_sweep_reports_rtl_power_failure(tmp_path, monkeypatch):
    bad = tmp_path / "rtl_power"
    bad.write_text("#!/bin/sh\necho 'No supported devices found.' >&2\nexit 1\n")
    bad.chmod(0o755)
    monkeypatch.setattr(sweeper, "RTL_POWER_BIN", str(bad))
    try:
        asyncio.run(sweeper.sweep("0", 851.0, 853.0, 2))
    except RuntimeError as e:
        assert "No supported devices found." in str(e)
    else:
        raise AssertionError("expected a failure")


def make_run(dongles=1, bands=("800",)):
    return LearnRun(id="r1", bands=list(bands), minutes=30, started=0, deadline=1e12,
                    dongles=[{"serial": f"S{i}", "ppm": 1.0, "gain": "LNA:30"} for i in range(dongles)])


async def fake_sweep(device, lo, hi, n, ppm=0, gain=None, on_progress=None, save_to=None):
    fake_sweep.calls.append((device, lo, hi, n, ppm, gain))
    fake_sweep.busy = True
    await asyncio.sleep(0.01)       # like rtl_power, give the checker a turn
    fake_sweep.busy = False
    if on_progress:
        on_progress(0.5, 0)
        on_progress(1.0, 8)
    return passes() if lo == 851.0 else []


def test_engine_sweeps_and_records_candidates(tmp_path):
    fake_sweep.calls = []
    store = Store(tmp_path / "squelch.db")
    run = make_run(bands=("700", "800"))
    asyncio.run(Engine(store, sweep=fake_sweep, sweep_dir=tmp_path / "learn")(run))
    assert [c[1] for c in fake_sweep.calls] == [769.0, 851.0]
    assert fake_sweep.calls[0][0] == "S0" and fake_sweep.calls[0][4:] == (1.0, 30.0)
    assert [c["freq_mhz"] for c in run.candidates] == [852.7625, 851.0125, 851.5125]
    assert run.sweep["800"] == {"done": 1.0, "passes": 8}
    assert run.stage == "done" and "3 always-on carriers" in run.message
    assert [c["freq_mhz"] for c in store.list_candidates("r1")] == [852.7625, 851.0125, 851.5125]


def test_engine_checks_with_one_dongle_after_sweeping(tmp_path):
    fake_sweep.calls = []
    order = []

    async def check(run, cand, dongle):
        order.append((len(fake_sweep.calls), cand["freq_mhz"], dongle["serial"]))
        cand["verdict"] = "p25_cc" if cand["freq_mhz"] == 851.0125 else "not_p25"

    store = Store(tmp_path / "squelch.db")
    run = make_run(bands=("800", "700"))
    asyncio.run(Engine(store, sweep=fake_sweep, check=check, sweep_dir=tmp_path / "learn")(run))
    # Both bands swept before any check, strongest first, all on the one dongle.
    assert order == [(2, 852.7625, "S0"), (2, 851.0125, "S0"), (2, 851.5125, "S0")]
    assert "1 P25 control channel" in run.message
    verdicts = {c["freq_mhz"]: c["verdict"] for c in store.list_candidates("r1")}
    assert verdicts[851.0125] == "p25_cc" and verdicts[852.7625] == "not_p25"


def test_engine_checks_on_the_second_dongle_while_sweeping(tmp_path):
    fake_sweep.calls = []
    order = []

    async def check(run, cand, dongle):
        order.append((fake_sweep.busy, dongle["serial"]))
        cand["verdict"] = "not_p25"

    store = Store(tmp_path / "squelch.db")
    run = make_run(dongles=2, bands=("800", "700"))
    asyncio.run(Engine(store, sweep=fake_sweep, check=check, sweep_dir=tmp_path / "learn")(run))
    assert {s for _, s in order} == {"S1"}
    assert order[0][0] is True       # checking began while the 700 MHz sweep was still running
