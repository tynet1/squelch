"""Review round 5, 05/06/08: a chosen system only takes over once OP25 runs
it; OP25 is brought back after analog/learn; failed restarts are errors."""
import asyncio
import json
import subprocess

import pytest

from server import handback, op25_client
from tests.test_systems import FakeRR, app  # noqa: F401  (fixture)
from tests.test_watchdog import Fake, make, run_for  # noqa: F401


@pytest.fixture
def sent(app, monkeypatch):
    """Commands that reach OP25 over its HTTP terminal."""
    out = []

    async def post_commands(client, url, cmds, timeout=5.0):
        out.extend((c["command"], c["arg1"]) for c in cmds)
    monkeypatch.setattr(op25_client, "post_commands", post_commands)
    return out


def make_system(app, name, locked=()):
    sid = app.post("/api/systems", json={"name": name}).json()["id"]
    app.post(f"/api/systems/{sid}/sites", json={"freqs": [{"freq_mhz": 851.0, "use": "d"}]})
    for tgid in (100, 200):
        app.post(f"/api/systems/{sid}/talkgroups", json={"tgid": tgid, "alpha": f"TG {tgid}"})
        if tgid in locked:
            app.patch(f"/api/systems/{sid}/talkgroups/{tgid}", json={"lockout": True})
    return sid


def lockout_now(app, tgid):
    main = app.main
    main._last_lockout = (None, 0.0)

    async def go():
        await main._maybe_auto_lockout(None, tgid)
    asyncio.run(go())


def restart(app, monkeypatch, code):
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(
        a[0], code, stdout="", stderr="" if code == 0 else "Job for op25.service failed"))
    return app.post("/api/services/op25/restart")


@pytest.mark.parametrize("restart_ok", [True, False])
def test_pending_system_keeps_the_running_systems_rules(app, sent, monkeypatch, restart_ok):
    main = app.main
    a = make_system(app, "Alpha")                    # allows 100
    b = make_system(app, "Bravo", locked=(100,))    # locks 100 out
    app.post(f"/api/systems/{a}/activate", json={})
    assert main._running_system_id() == a           # nothing ran before: counts at once

    r = app.post(f"/api/systems/{b}/activate", json={}).json()
    assert r["restart_needed"] is True
    main._refresh_locked()
    lockout_now(app, 100)
    assert ("lockout", 100) not in sent              # Alpha is still on the air
    assert app.get("/api/lists").json()["lockout"] == []
    # A reload would load Bravo's files into Alpha: not sent.
    assert app.put("/api/talkgroups/200/priority", json={"priority": 2}).json()["applied_now"] is False
    assert ("reload", 0) not in sent

    r = restart(app, monkeypatch, 0 if restart_ok else 1)
    if not restart_ok:
        assert r.status_code == 502 and "failed" in r.json()["detail"]
        # Still Alpha's rules: OP25 never reported Bravo.
        main._confirm_running({"rx_sys": "Alpha"})
        lockout_now(app, 100)
        assert ("lockout", 100) not in sent
        assert main._system_pending()
        return
    assert r.status_code == 200 and r.json()["ok"] is True
    assert not main._confirm_running({"rx_sys": "Alpha"})   # not up on Bravo yet
    assert main._confirm_running({"rx_sys": "Bravo"})
    assert main._running_system_id() == b and not main._system_pending()
    lockout_now(app, 100)
    assert ("lockout", 100) in sent
    assert [e["tgid"] for e in app.get("/api/lists").json()["lockout"]] == [100]


def test_same_name_needs_op25_to_start_again(app, sent, monkeypatch):
    main = app.main
    a = make_system(app, "Same")
    b = make_system(app, "Same", locked=(100,))
    app.post(f"/api/systems/{a}/activate", json={})
    app.post(f"/api/systems/{b}/activate", json={})
    assert not main._confirm_running({"rx_sys": "Same"})    # could still be the old one
    main._confirm_running(None)                               # a missed poll proves nothing
    assert not main._confirm_running({"rx_sys": "Same"})
    assert main._system_pending() and main._running_system_id() == a
    assert restart(app, monkeypatch, 0).status_code == 200
    assert main._confirm_running({"rx_sys": "Same"})
    assert main._running_system_id() == b


def test_systemd_run_id_change_proves_a_restart(app, sent, monkeypatch):
    """OP25 restarted by the watchdog, systemd or a reboot: its InvocationID changes."""
    from server import watchdog
    main = app.main
    gen = ["a" * 32]
    monkeypatch.setattr(watchdog, "service_generation", lambda unit="op25": gen[0])
    monkeypatch.setattr(main, "GENERATION_EVERY", 0)
    a = make_system(app, "Same")
    b = make_system(app, "Same", locked=(100,))
    app.post(f"/api/systems/{a}/activate", json={})
    app.post(f"/api/systems/{b}/activate", json={})
    assert not main._confirm_running({"rx_sys": "Same"})
    gen[0] = "b" * 32
    assert main._confirm_running({"rx_sys": "Same"})
    assert main._running_system_id() == b


def test_choosing_again_needs_a_new_restart(app, sent, monkeypatch):
    """A restart before the latest choice loaded the earlier choice's files."""
    main = app.main
    a = make_system(app, "Alpha")
    b = make_system(app, "Bravo")
    c = make_system(app, "Bravo", locked=(100,))
    app.post(f"/api/systems/{a}/activate", json={})
    app.post(f"/api/systems/{b}/activate", json={})
    assert restart(app, monkeypatch, 0).status_code == 200    # loads Bravo (b)
    app.post(f"/api/systems/{c}/activate", json={})          # then the other Bravo
    assert not main._confirm_running({"rx_sys": "Bravo"})     # that's b running, not c
    assert main._running_system_id() == a


def test_failed_restart_is_an_error_everywhere(app, monkeypatch):
    r = restart(app, monkeypatch, 1)
    assert r.status_code == 502
    assert "op25.service failed" in r.json()["detail"]
    assert restart(app, monkeypatch, 0).json() == {"ok": True, "output": ""}


# ── 06: OP25 comes back after analog / learn ────────────────────────────────

def test_hand_back_retries_then_leaves_a_marker(tmp_path, monkeypatch):
    monkeypatch.setattr(handback.paths, "HANDBACK_MARKER", tmp_path / ".op25_handback_failed")
    tries = []

    async def systemctl(action):
        tries.append(action)
        return len(tries) >= 2              # works the second time

    async def no_sleep(s):
        pass
    assert asyncio.run(handback.start_op25(systemctl, "test", sleep=no_sleep))
    assert tries == ["start", "start"]
    assert not (tmp_path / ".op25_handback_failed").exists()

    async def never(action):
        tries.append(action)
        return False
    tries.clear()
    assert not asyncio.run(handback.start_op25(never, "analog", sleep=no_sleep))
    assert len(tries) == 1 + len(handback.RETRY_DELAYS)
    assert json.loads((tmp_path / ".op25_handback_failed").read_text())["who"] == "analog"


def test_analog_stop_reports_op25_that_wont_start(tmp_path, monkeypatch):
    from server import analog
    monkeypatch.setattr(handback.paths, "HANDBACK_MARKER", tmp_path / ".op25_handback_failed")
    monkeypatch.setattr(analog, "PAUSE_MARKER", tmp_path / ".analog_active")
    monkeypatch.setattr(handback, "RETRY_DELAYS", (0.0,))

    async def fail(action):
        return False
    monkeypatch.setattr(analog, "_systemctl", fail)
    t = analog.AnalogTuner()
    t.op25_paused = True
    (tmp_path / ".analog_active").write_text("1")
    asyncio.run(t._restore_op25())
    assert not (tmp_path / ".analog_active").exists()           # the pause is over
    assert (tmp_path / ".op25_handback_failed").exists()          # but OP25 isn't back
    assert "didn't start" in t.status()["error"]


def test_learn_give_back_reports_op25_that_wont_start(tmp_path, monkeypatch):
    from server import learn_mode
    monkeypatch.setattr(handback.paths, "HANDBACK_MARKER", tmp_path / ".op25_handback_failed")
    monkeypatch.setattr(learn_mode, "LEARN_MARKER", tmp_path / ".learn_active")
    monkeypatch.setattr(handback, "RETRY_DELAYS", (0.0,))

    async def fail(action):
        return False
    monkeypatch.setattr(learn_mode, "_systemctl", fail)
    lm = learn_mode.LearnMode.__new__(learn_mode.LearnMode)
    lm.op25_stopped, lm.give_back_error = True, None
    (tmp_path / ".learn_active").write_text("{}")
    asyncio.run(lm._give_back())
    assert not (tmp_path / ".learn_active").exists()
    assert (tmp_path / ".op25_handback_failed").exists()
    assert "didn't start" in lm.give_back_error


def _handback_box(tmp_path):
    box = Fake(tmp_path)
    box.cfg.handback_marker = tmp_path / ".op25_handback_failed"
    box.cfg.handback_delays = (0, 30, 60)
    return box


def test_watchdog_starts_op25_after_a_failed_hand_back(tmp_path):
    box = _handback_box(tmp_path)
    wd = make(box)
    run_for(wd, box, 30)
    box.svc, box.api_up = "inactive", False
    box.cfg.handback_marker.write_text("{}")
    starts = []

    async def start():
        starts.append(box.t)
        if len(starts) == 2:                  # comes up on the second try
            box.svc, box.api_up = "active", True
        return len(starts) == 2, "" if len(starts) == 2 else "start failed"
    box.start = start
    wd.a.start = start
    run_for(wd, box, 25)
    assert len(starts) == 1 and wd.state == "recovering"     # waits before trying again
    run_for(wd, box, 60)
    assert len(starts) == 2
    assert not box.cfg.handback_marker.exists()
    run_for(wd, box, 120)
    assert wd.state == "ok"


def test_watchdog_gives_up_with_an_actionable_error(tmp_path):
    box = _handback_box(tmp_path)
    wd = make(box)
    run_for(wd, box, 30)
    box.svc, box.api_up = "inactive", False
    box.cfg.handback_marker.write_text("{}")

    async def start():
        return False, "start failed"
    wd.a.start = start
    run_for(wd, box, 600)
    snap = wd.snapshot()
    assert snap["state"] == "op25_stopped"
    assert "journalctl -u op25" in snap["detail"] and "tried 3 times" in snap["detail"]


def test_deliberate_stop_without_marker_is_still_left_alone(tmp_path):
    box = _handback_box(tmp_path)
    wd = make(box)
    run_for(wd, box, 30)
    box.svc, box.api_up = "inactive", False
    run_for(wd, box, 300)
    assert wd.state == "op25_stopped" and box.calls == []
