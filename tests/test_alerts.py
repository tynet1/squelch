"""ntfy alerts: watched talkgroups and watchdog trouble."""
import asyncio
import importlib
import json

import pytest
from fastapi.testclient import TestClient

from server.alerts import AlertError, Notifier
from server.store import Store


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


@pytest.fixture
def n(tmp_path):
    sent = []

    async def send(url, body, headers):
        sent.append((url, body, headers))

    clock = Clock()
    notifier = Notifier(Store(tmp_path / "squelch.db"), send=send, clock=clock)
    notifier.sent_log, notifier.fake_clock = sent, clock
    return notifier


def run(coro):
    return asyncio.run(coro)


def test_nothing_without_url(n):
    assert not run(n.talkgroup(100, "FD"))
    assert n.sent_log == []


def test_talkgroup_alert_and_cooldown(n):
    n.update(url="https://ntfy.sh/squelch-test", token="tk_abc")
    assert run(n.talkgroup(100, "FD Dispatch", "County"))
    url, body, headers = n.sent_log[0]
    assert url == "https://ntfy.sh/squelch-test"
    assert "FD Dispatch (TG 100) is active on County" in body
    assert headers["Authorization"] == "Bearer tk_abc" and headers["Title"] == "FD Dispatch"
    n.fake_clock.t += 60
    assert not run(n.talkgroup(100, "FD Dispatch"))        # inside the 5 min cooldown
    assert run(n.talkgroup(200, "PD"))                      # other talkgroups aren't held back
    n.fake_clock.t += 300
    assert run(n.talkgroup(100, "FD Dispatch"))
    assert n.settings()["sent"] == 3 and n.settings()["token_set"]


def test_watchdog_alerts_once_per_change(n):
    n.update(url="https://ntfy.sh/x")
    assert not run(n.watchdog({"state": "ok"}))
    assert run(n.watchdog({"state": "replug_needed", "message": "Replug it"}))
    assert not run(n.watchdog({"state": "replug_needed"}))
    assert run(n.watchdog({"state": "ok"}))                 # back to normal
    assert "back to normal" in n.sent_log[-1][2]["Title"]
    n.update(watchdog=False)
    assert not run(n.watchdog({"state": "lost_control"}))


def test_bad_url_refused(n):
    for bad in ("ntfy.sh/x", "ftp://ntfy.sh/x", "https://ntfy.sh/", "javascript:alert(1)"):
        with pytest.raises(AlertError):
            n.update(url=bad)
    n.update(url="")
    assert n.settings()["url"] == ""


def test_failure_is_counted(tmp_path):
    async def boom(url, body, headers):
        raise OSError("no route to host")
    n = Notifier(Store(tmp_path / "squelch.db"), send=boom)
    n.update(url="https://ntfy.sh/x")
    assert not run(n.send("hi"))
    assert n.failed == 1 and "no route" in n.last_error


def test_api(tmp_path, monkeypatch):
    monkeypatch.setenv("SQUELCH_CONFIG_DIR", str(tmp_path))
    import server.paths as paths
    importlib.reload(paths)
    import server.main as main
    main = importlib.reload(main)
    try:
        with TestClient(main.app) as c:
            assert c.post("/api/alerts/test").status_code == 400
            r = c.put("/api/alerts", json={"url": "https://ntfy.sh/squelch-x", "token": "t"})
            assert r.status_code == 200 and r.json()["token_set"] and "token" not in r.json()
            assert c.put("/api/alerts", json={"url": "nope"}).status_code == 400
            sent = []

            async def fake(url, body, headers):
                sent.append(body)
            main.notifier._send_override = fake
            assert c.post("/api/alerts/test").status_code == 200 and sent
            # the alert list is just another list
            assert c.put("/api/lists/alert/100", json={"tag": "FD"}).json()["alert"][0]["tgid"] == 100
    finally:
        importlib.reload(paths)
