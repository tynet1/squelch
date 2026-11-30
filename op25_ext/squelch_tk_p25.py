"""
Squelch trunking module for boatbod OP25 multi_rx.py.

Thin wrapper around upstream tk_p25 that adds one behaviour: a receiver
whose channel config has "squelch_role": "control" is pinned to the P25
control channel and never follows voice grants.

Why: upstream tk_p25 hands the control channel to whichever receiver is
idle, and any receiver (including the one on the control channel) may jump
to a voice grant. With exactly two dongles that means overlapping calls can
leave nobody watching the control channel. Pinning one dongle to the control
channel keeps grants flowing while the other dongle hops to voice.

Everything else (rx_ctl, p25_system, receivers, UI commands) is upstream.
Selected in the multi_rx config with:  "trunking": {"module": "squelch_tk_p25.py", ...}
Requires this directory on PYTHONPATH (op25.service sets it).
"""

import sys

from tk_p25 import *          # noqa: F401,F403  re-export rx_ctl etc. for multi_rx
import tk_p25 as _upstream

ROLE_KEY = "squelch_role"
ROLE_CONTROL = "control"


def is_control_receiver(rcvr):
    cfg = getattr(rcvr, "config", None) or {}
    return str(cfg.get(ROLE_KEY, "")).lower() == ROLE_CONTROL


_orig_scan = _upstream.p25_receiver.scan_for_talkgroups
_orig_tune_cc = _upstream.p25_receiver.tune_cc


def _scan_for_talkgroups(self, curr_time):
    # A pinned control receiver must never take a voice grant: taking one
    # would release the control channel (see p25_receiver.tune_voice).
    if is_control_receiver(self):
        self.check_expired_hold(curr_time)
        return
    return _orig_scan(self, curr_time)


def _tune_cc(self, freq):
    # Keep voice receivers off the control channel whenever a pinned control
    # receiver exists for this system; rx_ctl.check_cc_assignments otherwise
    # gives the CC to the first idle receiver, which could be the voice one.
    if not is_control_receiver(self) and _system_has_control_receiver(self.system):
        if self.system.has_cc(self.msgq_id):
            self.system.release_cc(self.msgq_id)
        self.idle_rx()
        return
    return _orig_tune_cc(self, freq)


_control_rx_by_system = {}


def _system_has_control_receiver(system):
    return _control_rx_by_system.get(id(system), False)


_orig_add_receiver = _upstream.rx_ctl.add_receiver


def _add_receiver(self, msgq_id, config, meta_q=None, freq=0):
    _orig_add_receiver(self, msgq_id, config, meta_q=meta_q, freq=freq)
    entry = self.receivers.get(msgq_id) or {}
    rcvr = entry.get("rx_rcvr")
    if rcvr is not None and is_control_receiver(rcvr):
        _control_rx_by_system[id(rcvr.system)] = True
        sys.stderr.write("[squelch] receiver[%d] '%s' pinned to control channel\n"
                         % (msgq_id, config.get("name", msgq_id)))


def _check_cc_assignments(self):
    # Prefer the pinned control receiver when the system needs a CC monitor.
    for sysname, entry in self.systems.items():
        system = entry["system"]
        if system.cc_msgq_id is not None:
            continue
        for rx in entry["receivers"]:
            if is_control_receiver(rx):
                rx.tuner_idle = True        # force eligibility; it never carries voice
                rx.tune_cc(system.get_cc(rx.msgq_id))
                break
    return _orig_check_cc(self)


_orig_check_cc = _upstream.rx_ctl.check_cc_assignments

_upstream.p25_receiver.scan_for_talkgroups = _scan_for_talkgroups
_upstream.p25_receiver.tune_cc = _tune_cc
_upstream.rx_ctl.add_receiver = _add_receiver
_upstream.rx_ctl.check_cc_assignments = _check_cc_assignments
