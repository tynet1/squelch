"""
Exercise op25_ext/squelch_tk_p25.py against upstream boatbod tk_p25.py.

Needs the OP25 source: set OP25_APPS=/path/to/op25/op25/gr-op25_repeater/apps
(install.sh clones it to ./op25). GNU Radio itself is stubbed out.
"""
import os
import sys
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
APPS = os.getenv("OP25_APPS") or str(ROOT / "op25/op25/gr-op25_repeater/apps")
pytestmark = pytest.mark.skipif(not Path(APPS, "tk_p25.py").exists(),
                                reason="boatbod OP25 source not available (set OP25_APPS)")


@pytest.fixture(scope="module")
def tk():
    gr = types.ModuleType("gnuradio.gr")
    gnuradio = types.ModuleType("gnuradio")
    gnuradio.gr = gr
    rep = types.ModuleType("gnuradio.op25_repeater")
    gnuradio.op25_repeater = rep
    sys.modules.update({"gnuradio": gnuradio, "gnuradio.gr": gr, "gnuradio.op25_repeater": rep})
    sys.path[:0] = [APPS, str(ROOT / "op25_ext")]
    import squelch_tk_p25
    return squelch_tk_p25


def make_rx(tk, dual=True, tags_file="", blacklist=""):
    from server import op25_config as oc
    system = {"name": "Test", "control_channels": ["851.0125"], "nac": "0x293", "wacn": "0", "sysid": "0",
              "tgid_tags_file": tags_file, "blacklist": blacklist}
    sdr = oc.normalize_sdr({"mode": "dual" if dual else "single",
                            "control": {"serial": "C"}, "voice": {"serial": "V"}})
    cfg = oc.build_op25_config(system, sdr)
    tunes = []
    ctl = tk.rx_ctl(frequency_set=lambda p: tunes.append(p) or True,
                    fa_ctrl=lambda p: None, chans=cfg["trunking"]["chans"])
    for i, ch in enumerate(cfg["channels"]):
        ctl.add_receiver(i, ch)
    ctl.post_init()
    return ctl, tunes


def grant(ctl, tgid, freq):
    t0 = time.time() - 0.05
    system = ctl.systems["Test"]["system"]
    system.update_talkgroups(freq, tgid, None, 1000 + tgid, 0)
    for r in ctl.systems["Test"]["receivers"]:
        r.scan_for_talkgroups(t0)
    ctl.check_cc_assignments()


def test_control_receiver_never_leaves_cc(tk):
    ctl, tunes = make_rx(tk)
    system = ctl.systems["Test"]["system"]
    rx_cc, rx_v = ctl.systems["Test"]["receivers"]
    assert system.cc_msgq_id == 0
    assert tunes[-1]["tuner"] == 0 and tunes[-1]["freq"] == 851012500

    grant(ctl, 100, 852_000_000)
    assert rx_v.current_tgid == 100
    assert rx_cc.current_tgid is None
    assert system.cc_msgq_id == 0

    # Overlapping second call: upstream would let receiver 0 take it and drop
    # the control channel. Pinned, it stays put.
    grant(ctl, 200, 853_000_000)
    assert rx_cc.current_tgid is None
    assert system.cc_msgq_id == 0
    assert rx_v.current_tgid == 100

    rx_v.expire_talkgroup(reason="test", auto_hold=False)
    ctl.check_cc_assignments()
    assert system.cc_msgq_id == 0     # voice receiver never grabs the CC


def test_single_mode_is_upstream_behaviour(tk):
    ctl, _ = make_rx(tk, dual=False)
    system = ctl.systems["Test"]["system"]
    (rx,) = ctl.systems["Test"]["receivers"]
    assert system.cc_msgq_id == 0
    grant(ctl, 100, 852_000_000)
    assert rx.current_tgid == 100
    assert system.cc_msgq_id is None   # lone dongle left the CC for voice


def test_upstream_matches_wrapper(tk):
    import tk_p25
    assert tk.check_upstream(tk_p25) == []


def test_check_flags_renamed_internals(tk):
    import types
    import tk_p25

    class p25_receiver(tk_p25.p25_receiver):
        tune_cc = None                               # renamed upstream

    class rx_ctl(tk_p25.rx_ctl):
        def add_receiver(self, rx_id, cfg):           # signature changed
            pass

    fake = types.SimpleNamespace(p25_receiver=p25_receiver, rx_ctl=rx_ctl)
    problems = tk.check_upstream(fake)
    assert any("p25_system is missing" in p for p in problems)
    assert any("p25_receiver.tune_cc is missing" in p for p in problems)
    assert any("rx_ctl.add_receiver" in p for p in problems)


def test_priority_preempts_in_dual_mode(tk, tmp_path):
    """Upstream preempts for a lower priority number; the pinned control
    receiver keeps the grants coming while the voice receiver is busy."""
    tags = tmp_path / "tags.tsv"
    tags.write_text("100\tRoutine\t5\n200\tFire Dispatch\t1\n")
    ctl, _ = make_rx(tk, tags_file=str(tags))
    rx_cc, rx_v = ctl.systems["Test"]["receivers"]
    grant(ctl, 100, 852_000_000)
    assert rx_v.current_tgid == 100
    grant(ctl, 200, 853_000_000)
    assert rx_v.current_tgid == 200        # jumped to the priority-1 call
    assert ctl.systems["Test"]["system"].cc_msgq_id == 0


def test_reload_rereads_priorities(tk, tmp_path):
    tags = tmp_path / "tags.tsv"
    tags.write_text("100\tRoutine\t3\n200\tOther\t3\n")
    ctl, _ = make_rx(tk, tags_file=str(tags))
    system = ctl.systems["Test"]["system"]
    rx_cc, rx_v = ctl.systems["Test"]["receivers"]
    grant(ctl, 100, 852_000_000)
    grant(ctl, 200, 853_000_000)
    assert rx_v.current_tgid == 100        # same priority: no preempt

    tags.write_text("100\tRoutine\t3\n200\tNow urgent\t1\n")
    rx_v.ui_command("reload", 0, time.time())
    assert system.talkgroups[200]["prio"] == 1 and system.talkgroups[200]["tag"] == "Now urgent"
    grant(ctl, 200, 853_000_000)
    assert rx_v.current_tgid == 200


@pytest.mark.parametrize("dual", [True, False])
def test_reload_releases_runtime_lockouts(tk, tmp_path, dual):
    """Review round 3: lock out 100, reload, and a grant for 100 is followed."""
    bl = tmp_path / "squelch_blacklist.tsv"
    bl.write_text("300\n")
    ctl, _ = make_rx(tk, dual=dual, blacklist=str(bl))
    receivers = ctl.systems["Test"]["receivers"]
    rx_v = receivers[-1]
    rx_v.ui_command("lockout", 100, time.time())
    grant(ctl, 100, 852_000_000)
    assert rx_v.current_tgid is None               # locked out

    rx_v.ui_command("reload", 0, time.time())
    assert all(100 not in r.blacklist for r in receivers)
    assert all(300 in r.blacklist for r in receivers)   # the file still applies
    grant(ctl, 100, 852_000_000)
    assert rx_v.current_tgid == 100

    rx_v.expire_talkgroup(reason="test", auto_hold=False)
    grant(ctl, 300, 853_000_000)
    assert rx_v.current_tgid != 300


def test_reload_picks_up_new_blacklist_file(tk, tmp_path):
    bl = tmp_path / "squelch_blacklist.tsv"
    bl.write_text("")
    ctl, _ = make_rx(tk, blacklist=str(bl))
    rx_cc, rx_v = ctl.systems["Test"]["receivers"]
    bl.write_text("100\n")
    rx_v.ui_command("reload", 0, time.time())
    grant(ctl, 100, 852_000_000)
    assert rx_v.current_tgid is None
