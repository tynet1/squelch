import asyncio
import json
from pathlib import Path

import pytest

from server.watchdog import (
    Actions, Dongle, Watchdog, WatchdogConfig,
    check_p25_dongles, configured_serials, extract_progress, extract_rx_activity, find_rtl_dongles,
    parse_start_skipped,
)

P25 = Dongle("1-1.2", "2838", "P25-NOOELEC", 1, 5)
ADSB = Dongle("1-1.3", "2838", "ADSB", 1, 6)


class Fake:
    """A pretend OP25 box the watchdog can poke at."""

    def __init__(self, tmp_path: Path):
        self.t = 0.0
        self.tsbks = 100
        self.decoding = True
        self.api_up = True
        self.svc = "active"
        self.skipped = False
        self.dongles = [P25]
        self.reset_ok = True
        self.calls: list[str] = []
        self.cfg = WatchdogConfig(enabled=True, poll_seconds=5, stall_seconds=45,
                                  settle_seconds=60, sdr_json=tmp_path / "sdr.json",
                                  analog_marker=tmp_path / ".analog_active",
                                  learn_marker=tmp_path / ".learn_active",
                                  radios_marker=tmp_path / ".radios_released")

    async def fetch_status(self):
        if not self.api_up:
            return None
        if self.decoding:
            self.tsbks += 7
        return {"json_type": "trunk_update", "659": {"tsbks": self.tsbks, "sysid": 419}}

    async def service_state(self):
        return self.svc

    async def start_skipped(self):
        return self.skipped

    async def restart(self):
        self.calls.append("restart")
        self.tsbks = 0
        return True, ""

    async def stop(self):
        self.calls.append("stop")
        return True, ""

    async def start(self):
        self.calls.append("start")
        self.tsbks = 0
        return True, ""

    def usb_reset(self, d):
        self.calls.append(f"reset:{d.serial}")
        return self.reset_ok, "ioctl" if self.reset_ok else "EACCES"

    async def sleep(self, s):
        self.t += s

    def actions(self):
        return Actions(fetch_status=self.fetch_status, service_state=self.service_state,
                       start_skipped=self.start_skipped,
                       restart=self.restart, stop=self.stop, start=self.start,
                       find_dongles=lambda: list(self.dongles), usb_reset=self.usb_reset,
                       sleep=self.sleep, clock=lambda: self.t)


@pytest.fixture(autouse=True)
def no_env_serial(monkeypatch):
    monkeypatch.delenv("SQUELCH_SDR_SERIAL", raising=False)


@pytest.fixture
def box(tmp_path):
    return Fake(tmp_path)


def run_for(wd, box, seconds):
    async def go():
        end = box.t + seconds
        while box.t < end:
            await wd.tick()
            box.t += box.cfg.poll_seconds
    asyncio.run(go())


def make(box):
    return Watchdog(box.actions(), box.cfg)


def test_healthy_system_is_ok_and_left_alone(box):
    wd = make(box)
    run_for(wd, box, 300)
    assert wd.state == "ok"
    assert box.calls == []


def test_never_decoding_does_not_restart_loop(box):
    # e.g. OP25's API never answers: the watchdog must not keep restarting it.
    box.api_up = False
    wd = make(box)
    run_for(wd, box, 600)
    assert wd.state == "waiting"
    assert box.calls == []


def test_stall_runs_ladder_then_asks_for_replug(box):
    wd = make(box)
    run_for(wd, box, 30)
    assert wd.state == "ok"

    box.decoding = False
    run_for(wd, box, 60)
    assert box.calls == ["restart"]
    assert wd.state == "recovering"

    run_for(wd, box, 120)
    assert box.calls == ["restart", "stop", "reset:P25-NOOELEC", "start"]

    run_for(wd, box, 300)
    assert wd.state == "replug_needed"
    assert "Unplug" in wd.detail
    # And it stops trying once it gave up.
    run_for(wd, box, 600)
    assert box.calls == ["restart", "stop", "reset:P25-NOOELEC", "start"]


def test_restart_that_works_returns_to_ok_and_resets_ladder(box):
    wd = make(box)
    run_for(wd, box, 30)
    box.decoding = False
    run_for(wd, box, 60)
    assert box.calls == ["restart"]
    box.decoding = True
    run_for(wd, box, 30)
    assert wd.state == "ok"
    assert wd.step == 0


def test_counter_reset_after_restart_is_not_mistaken_for_decoding(box):
    wd = make(box)
    run_for(wd, box, 30)
    box.decoding = False
    run_for(wd, box, 60)
    # restart() zeroed tsbks; with no decoding the watchdog must not flip to ok.
    assert wd.state == "recovering"


def test_dongle_unplugged_then_replugged(box):
    wd = make(box)
    run_for(wd, box, 30)
    box.dongles = []
    box.decoding = False
    run_for(wd, box, 10)
    assert wd.state == "replug_needed"
    assert wd.snapshot()["dongle_present"] is False
    assert box.calls == []

    box.dongles = [P25]
    box.decoding = True
    run_for(wd, box, 5)
    assert box.calls == ["restart"]
    run_for(wd, box, 15)
    assert wd.state == "ok"


def test_deliberate_stop_is_left_alone(box):
    wd = make(box)
    run_for(wd, box, 30)
    box.svc = "inactive"
    box.api_up = False
    run_for(wd, box, 300)
    assert wd.state == "op25_stopped"
    assert box.calls == []


def test_analog_marker_pauses_watchdog(box):
    wd = make(box)
    run_for(wd, box, 30)
    box.cfg.analog_marker.write_text("")
    box.decoding = False
    box.api_up = False
    run_for(wd, box, 300)
    assert wd.state == "paused"
    assert wd.snapshot()["message"] == "Analog listening is using the dongle."
    assert box.calls == []

    box.cfg.analog_marker.unlink()
    box.api_up = True
    box.decoding = True
    run_for(wd, box, 30)
    assert wd.state == "ok"
    assert box.calls == []


def test_failed_reset_gives_up_straight_away(box):
    box.reset_ok = False
    wd = make(box)
    run_for(wd, box, 30)
    box.decoding = False
    run_for(wd, box, 180)
    assert "reset:P25-NOOELEC" in box.calls
    run_for(wd, box, 120)
    assert wd.state == "replug_needed"


def test_two_unconfigured_dongles_are_never_reset(box):
    box.dongles = [P25, ADSB]
    wd = make(box)
    run_for(wd, box, 30)
    box.decoding = False
    run_for(wd, box, 300)
    assert not any(c.startswith("reset") for c in box.calls)
    assert wd.state == "replug_needed"
    assert "SQUELCH_SDR_SERIAL" in wd.detail


def test_configured_serial_resets_only_that_dongle(box):
    box.cfg.sdr_json.write_text(json.dumps({"mode": "single", "control": {"serial": "P25-NOOELEC"}}))
    box.dongles = [P25, ADSB]
    wd = make(box)
    run_for(wd, box, 30)
    box.decoding = False
    run_for(wd, box, 180)
    assert "reset:P25-NOOELEC" in box.calls
    assert "reset:ADSB" not in box.calls


def test_manual_retry_starts_ladder_over(box):
    wd = make(box)
    run_for(wd, box, 30)
    box.decoding = False
    run_for(wd, box, 600)
    assert wd.state == "replug_needed"
    box.calls.clear()
    asyncio.run(wd.retry())
    assert box.calls == ["restart"]


# ── helpers ───────────────────────────────────────────────────────────────────

def test_extract_progress():
    assert extract_progress({"pct": 50}) is None
    assert extract_progress({"tsbks": 5}) == 5
    assert extract_progress([{"json_type": "trunk_update", "1": {"tsbks": 3}, "2": {"tsbks": 4}}]) == 7
    assert extract_progress({"tsbks": True}) is None
    # multi_rx: last_tsbk wins over anything else
    multi = [{"json_type": "rx_update"},
             {"json_type": "trunk_update",
              "0": {"last_tsbk": 1700000000.5, "top_line": "WACN 0xbee00 SYSID 0x1a3 tsbks 1234"},
              "1": {"last_tsbk": 1700000003.0}}]
    assert extract_progress(multi) == 1700000003.0
    assert extract_progress({"0": {"top_line": "Freq 851.0125 tsbks 42"}}) == 42


def test_configured_serials(tmp_path, monkeypatch):
    p = tmp_path / "sdr.json"
    assert configured_serials(p) == []
    single = {"mode": "single", "control": {"serial": "P25-CC"}, "voice": {"serial": "P25-VOICE"}}
    p.write_text(json.dumps(single))
    assert configured_serials(p) == ["P25-CC"]          # voice unused in single mode
    p.write_text(json.dumps({**single, "mode": "dual"}))
    assert configured_serials(p) == ["P25-CC", "P25-VOICE"]
    p.write_text(json.dumps({"mode": "single", "control": {"serial": ""}}))
    assert configured_serials(p) == []                  # "" = rtl=0, not pinned
    monkeypatch.setenv("SQUELCH_SDR_SERIAL", "A, B")
    assert configured_serials(p) == ["A", "B"]


def test_check_p25_dongles():
    assert check_p25_dongles([], []).missing == [""]
    c = check_p25_dongles([P25], ["P25-NOOELEC", "OTHER"])
    assert c.present == [P25] and c.missing == ["OTHER"]
    assert "OTHER" in c.describe_missing()
    assert check_p25_dongles([P25, ADSB], []).ambiguous


def test_find_rtl_dongles_reads_sysfs(tmp_path):
    def dev(name, **files):
        d = tmp_path / name
        d.mkdir()
        for k, v in files.items():
            (d / k).write_text(v + "\n")
    dev("1-1.2", idVendor="0bda", idProduct="2838", serial="P25", busnum="1", devnum="5")
    dev("1-1.2:1.0", idVendor="0bda", idProduct="2838")
    dev("1-1.4", idVendor="046d", idProduct="c52b", busnum="1", devnum="7")
    found = find_rtl_dongles(tmp_path)
    assert [(d.sysname, d.serial, d.devnode) for d in found] == [("1-1.2", "P25", "/dev/bus/usb/001/005")]


def test_stale_last_tsbk_from_multi_rx_triggers_recovery(box):
    clock = {"last": 1700000000.0}

    async def multi_rx_status():
        if box.decoding:
            clock["last"] += 1.0
        return [{"json_type": "trunk_update",
                 "0": {"last_tsbk": clock["last"], "top_line": "tsbks 999"}}]

    box.fetch_status = multi_rx_status
    wd = make(box)
    run_for(wd, box, 30)
    assert wd.state == "ok"
    box.decoding = False
    run_for(wd, box, 60)
    assert box.calls == ["restart"]


def _multi_rx_box(box):
    """Status like real multi_rx: last_tsbk plus a channel_update whose
    frequency error wobbles while samples flow (box.samples)."""
    state = {"last": 1700000000.0, "err": 0}
    box.samples = True

    async def status():
        if box.decoding:
            state["last"] += 1.0
        if box.samples:
            state["err"] = (state["err"] + 37) % 400 - 200
        return [{"json_type": "trunk_update", "0": {"last_tsbk": state["last"]}},
                {"json_type": "channel_update", "channels": ["0"],
                 "0": {"freq": 851012500, "error": state["err"], "tgid": None}}]

    box.fetch_status = status
    return box


def test_lost_control_channel_skips_usb_reset(box):
    _multi_rx_box(box)
    wd = make(box)
    run_for(wd, box, 30)
    assert wd.state == "ok"

    box.decoding = False                       # site went off the air
    run_for(wd, box, 600)
    assert box.calls == ["restart"]            # software restart only
    assert wd.state == "lost_control"
    assert any(h["event"] == "lost_control" for h in wd.history)

    box.decoding = True                        # site back
    run_for(wd, box, 30)
    assert wd.state == "ok"
    assert box.calls == ["restart"]


def test_stuck_dongle_still_gets_reset(box):
    _multi_rx_box(box)
    wd = make(box)
    run_for(wd, box, 30)
    box.decoding = False
    box.samples = False                        # no samples: frequency error frozen
    run_for(wd, box, 200)
    assert box.calls[:4] == ["restart", "stop", "reset:P25-NOOELEC", "start"]


def test_lost_control_then_samples_stop_resumes_ladder(box):
    _multi_rx_box(box)
    wd = make(box)
    run_for(wd, box, 30)
    box.decoding = False
    run_for(wd, box, 300)
    assert wd.state == "lost_control"
    box.samples = False                        # now the dongle wedges too
    run_for(wd, box, 120)
    assert "reset:P25-NOOELEC" in box.calls


def test_extract_rx_activity():
    assert extract_rx_activity(None) is None
    assert extract_rx_activity([{"json_type": "trunk_update"}]) is None
    upd = [{"json_type": "channel_update", "channels": [0, 1],
            "0": {"error": 12}, "1": {"error": None}}]
    assert extract_rx_activity(upd) == (("0", 12.0),)


def test_lost_control_tries_learned_channels_once(box):
    _multi_rx_box(box)
    tried = []

    async def fallback():
        tried.append(1)
        box.calls.append("fallback")
        return "852.0125 (site 1-4)"

    wd = make(box)
    wd.a.try_fallback = fallback
    run_for(wd, box, 30)
    box.decoding = False
    run_for(wd, box, 600)
    assert box.calls == ["restart", "fallback"]       # once per outage, never a USB reset
    assert wd.state == "lost_control"
    assert any(h["event"] == "fallback_cc" for h in wd.history)

    box.decoding = True                                # back (on the fallback, say)
    run_for(wd, box, 30)
    assert wd.state == "ok"
    box.decoding = False                               # a new outage tries again
    run_for(wd, box, 600)
    assert box.calls.count("fallback") == 2


def test_lost_control_fallback_that_finds_decode(box):
    _multi_rx_box(box)

    async def fallback():
        box.decoding = True
        return "852.0125"

    wd = make(box)
    wd.a.try_fallback = fallback
    run_for(wd, box, 30)
    box.decoding = False
    run_for(wd, box, 300)
    assert wd.state == "ok"


def test_no_learned_channels_goes_straight_to_lost_control(box):
    _multi_rx_box(box)

    async def nothing():
        return None

    wd = make(box)
    wd.a.try_fallback = nothing
    run_for(wd, box, 30)
    box.decoding = False
    run_for(wd, box, 300)
    assert wd.state == "lost_control"
    assert not any(h["event"] == "fallback_cc" for h in wd.history)


def test_learn_marker_pauses_watchdog(box):
    wd = make(box)
    run_for(wd, box, 30)
    box.cfg.learn_marker.write_text("")
    box.decoding = False
    box.api_up = False
    run_for(wd, box, 300)
    assert wd.state == "paused"
    assert wd.snapshot()["message"] == "Learn mode is using the dongles."
    assert box.calls == []
    box.cfg.learn_marker.unlink()
    box.api_up = True
    box.decoding = True
    run_for(wd, box, 30)
    assert wd.state == "ok"


def test_radios_released_pauses_watchdog(box):
    wd = make(box)
    run_for(wd, box, 30)
    box.cfg.radios_marker.write_text("{}")
    box.svc = "inactive"
    box.api_up = False
    run_for(wd, box, 300)
    assert wd.state == "paused"
    assert "released" in wd.snapshot()["detail"]
    assert wd.snapshot()["message"] == "The radios are released."
    assert box.calls == []


def test_start_check_that_says_no_pauses_instead_of_stopped(box):
    """A box-level gate (ExecCondition=) kept OP25 off: say so, don't blame analog."""
    wd = make(box)
    run_for(wd, box, 30)
    box.svc = "inactive"
    box.skipped = True
    box.api_up = False
    run_for(wd, box, 300)
    snap = wd.snapshot()
    assert wd.state == "paused"
    assert snap["message"] == "OP25 is switched off on this box."
    assert "start check" in snap["detail"]
    assert "Analog" not in snap["message"] + snap["detail"]
    assert box.calls == []

    box.svc = "active"
    box.skipped = False
    box.api_up = True
    run_for(wd, box, 30)
    assert wd.state == "ok"
    assert box.calls == []


def test_parse_start_skipped():
    assert parse_start_skipped("Result=exec-condition\nConditionResult=yes\n")
    assert parse_start_skipped("Result=success\nConditionResult=no\n")
    assert not parse_start_skipped("Result=success\nConditionResult=yes\n")
    assert not parse_start_skipped("")
