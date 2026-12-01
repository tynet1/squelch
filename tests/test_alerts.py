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


@pytest.mark.parametrize("path", [
    ["replug_needed", "recovering", "ok"],
    ["lost_control", "stalled", "recovering", "ok"],
    ["replug_needed", "recovering", "replug_needed", "recovering", "ok"],
])
def test_all_clear_after_recovery_states(n, path):
    """Review round 3: the all-clear came only when ok directly followed an alarm."""
    n.update(url="https://ntfy.sh/x")
    for state in path:
        run(n.watchdog({"state": state}))
    titles = [h["Title"] for _, _, h in n.sent_log]
    assert titles[-1] == "Squelch: back to normal"
    assert titles.count("Squelch: back to normal") == 1
    run(n.watchdog({"state": "recovering"}))
    run(n.watchdog({"state": "ok"}))                       # no second all-clear
    assert [h["Title"] for _, _, h in n.sent_log].count("Squelch: back to normal") == 1


def test_non_ascii_title_is_rfc2047_encoded(n):
    """Review round 3: httpx only allows ASCII headers; accents raised."""
    import base64
    import httpx
    from server.alerts import header_text
    n.update(url="https://ntfy.sh/x")
    assert run(n.talkgroup(100, "Bomberos – Peña Blanca"))
    title = n.sent_log[-1][2]["Title"]
    assert title.startswith("=?UTF-8?B?") and title.endswith("?=")
    assert base64.b64decode(title[10:-2]).decode() == "Bomberos – Peña Blanca"
    httpx.Request("POST", "https://ntfy.sh/x", headers=n.sent_log[-1][2])   # encodable
    assert header_text("FD Dispatch") == "FD Dispatch"
    assert header_text("a\r\nX-Evil: 1") == "a X-Evil: 1"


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


def test_emergency_is_urgent_watched_or_not(n):
    n.update(url="https://ntfy.sh/x")
    assert run(n.emergency(100, "FD Dispatch", "County", 4455, "Engine 214"))
    url, body, headers = n.sent_log[-1]
    assert headers["Priority"] == "urgent" and "EMERGENCY" in headers["Title"]
    assert "Engine 214 (4455)" in body and "TG 100" in body
    assert not run(n.emergency(100, "FD Dispatch"))       # same emergency, next poll
    assert run(n.emergency(200, "PD"))
    n.fake_clock.t += 301
    assert run(n.emergency(100, "FD Dispatch"))
    n.update(emergency=False)
    n.fake_clock.t += 301
    assert not run(n.emergency(100, "FD Dispatch"))
    assert n.settings()["emergency"] is False
