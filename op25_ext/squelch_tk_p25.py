"""
Squelch trunking module for boatbod OP25 multi_rx.py.

Thin wrapper around upstream tk_p25 that adds two behaviours:

1. A receiver whose channel config has "squelch_role": "control" is pinned
   to the P25 control channel and never follows voice grants.
2. The "reload" command (which upstream uses to re-read the blacklist and
   whitelist) also re-reads the talkgroup tags file (names and priorities)
   and the radio unit tags file, so priority changes made in Squelch apply
   without restarting OP25. Upstream already preempts a call for a waiting
   talkgroup with a lower priority number; it just only read the
   priorities at start.
3. "reload" also releases lockouts sent at runtime. Upstream's reload makes
   each receiver re-take the system's blacklist dict, but runtime lockouts
   were written into that same dict, so nothing was released until OP25
   restarted. The hook refills the system's blacklist and whitelist in place
   from their files first (in place, because every receiver shares them).

Why: upstream tk_p25 hands the control channel to whichever receiver is
idle, and any receiver (including the one on the control channel) may jump
to a voice grant. With exactly two dongles that means overlapping calls can
leave nobody watching the control channel. Pinning one dongle to the control
channel keeps grants flowing while the other dongle hops to voice.

Everything else (rx_ctl, p25_system, receivers, UI commands) is upstream.
Selected in the multi_rx config with:  "trunking": {"module": "squelch_tk_p25.py", ...}
Requires this directory on PYTHONPATH (op25.service sets it).
"""

import inspect
import sys

from tk_p25 import *          # noqa: F401,F403  re-export rx_ctl etc. for multi_rx
import tk_p25 as _upstream

ROLE_KEY = "squelch_role"
ROLE_CONTROL = "control"

# Everything below leans on these upstream internals. install.sh pins a
# boatbod commit they were tested against; if someone builds a different one
# and an internal moved, refuse to start rather than silently lose pinning.
#   class -> {method: [leading parameter names]}
REQUIRED_METHODS = {
    "p25_receiver": {
        "scan_for_talkgroups": ["self", "curr_time"],
        "tune_cc": ["self", "freq"],
        "check_expired_hold": ["self", "curr_time"],
        "idle_rx": ["self"],
        "ui_command": ["self", "cmd", "data", "curr_time"],
        "load_bl_wl": ["self"],
    },
    "p25_system": {
        "has_cc": ["self", "msgq_id"],
        "release_cc": ["self", "msgq_id"],
        "get_cc": ["self", "msgq_id"],
        "read_tags_file": ["self", "tags_file"],
        "read_rids_file": ["self", "tags_file"],
    },
    "rx_ctl": {
        "add_receiver": ["self", "msgq_id", "config", "meta_q", "freq"],
        "check_cc_assignments": ["self"],
    },
}
#   class -> instance attributes this module reads or writes
REQUIRED_ATTRS = {
    "p25_receiver": ["self.config", "self.system", "self.msgq_id", "self.tuner_idle",
                     "self.system.get_blacklist()", "self.system.get_whitelist()"],
    "p25_system": ["self.cc_msgq_id", "self.config['tgid_tags_file']", "self.config['rid_tags_file']",
                   "self.config['blacklist']", "self.config['whitelist']",
                   "self.blacklist", "self.whitelist", "self.sysname"],
    "rx_ctl": ["self.receivers", "self.systems"],
}


def check_upstream(module):
    """List of reasons this wrapper can't safely patch `module` (empty = OK)."""
    problems = []
    if not callable(getattr(module, "get_int_dict", None)):
        problems.append("tk_p25.get_int_dict (from helper_funcs) is missing")
    for cls_name, methods in REQUIRED_METHODS.items():
        cls = getattr(module, cls_name, None)
        if cls is None:
            problems.append("tk_p25.%s is missing" % cls_name)
            continue
        for meth, params in methods.items():
            fn = getattr(cls, meth, None)
            if not callable(fn):
                problems.append("%s.%s is missing" % (cls_name, meth))
                continue
            try:
                got = list(inspect.signature(fn).parameters)[:len(params)]
            except (TypeError, ValueError):
                continue
            if got != params:
                problems.append("%s.%s%s: expected (%s)" % (
                    cls_name, meth, "(" + ", ".join(got) + ")", ", ".join(params)))
        try:
            src = inspect.getsource(cls)
        except (OSError, TypeError):
            continue
        for attr in REQUIRED_ATTRS.get(cls_name, []):
            if attr not in src:
                problems.append("%s no longer uses %s" % (cls_name, attr))
    return problems


_problems = check_upstream(_upstream)
if _problems:
    msg = ("[squelch] squelch_tk_p25 does not match this OP25 build (tk_p25 at %s):\n  %s\n"
           "Re-run install.sh to build the pinned boatbod commit, or update op25_ext/squelch_tk_p25.py."
           % (getattr(_upstream, "__file__", "?"), "\n  ".join(_problems)))
    sys.stderr.write(msg + "\n")
    raise ImportError(msg)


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

_orig_ui_command = _upstream.p25_receiver.ui_command


def _ui_command(self, cmd, data, curr_time):
    if cmd == "reload":
        reload_lists(self.system)       # before upstream re-takes them
    _orig_ui_command(self, cmd, data, curr_time)
    if cmd == "reload":
        reload_tags(self.system)


def _refill(system, attr, path, empty):
    fresh = _upstream.get_int_dict(path, system.sysname) if path else empty
    current = getattr(system, attr, None)
    if isinstance(current, dict):
        # Receivers hold this same dict; swapping it out would leave them
        # with the old one (and its runtime lockouts).
        current.clear()
        current.update(fresh or {})
    else:
        setattr(system, attr, fresh)


def reload_lists(system):
    """Reset the system's blacklist and whitelist to what their files say."""
    cfg = getattr(system, "config", None) or {}
    _refill(system, "blacklist", cfg.get("blacklist") or "", {})
    # An empty whitelist dict means "no whitelist" upstream, same as None.
    _refill(system, "whitelist", cfg.get("whitelist") or "", None)
    sys.stderr.write("[squelch] reloaded lists: %d locked out\n" % len(system.blacklist or {}))


def reload_tags(system):
    """Re-read the system's talkgroup and unit tags files (names, priorities)."""
    cfg = getattr(system, "config", None) or {}
    for key, reader in (("tgid_tags_file", system.read_tags_file),
                        ("rid_tags_file", system.read_rids_file)):
        path = cfg.get(key) or ""
        if path:
            sys.stderr.write("[squelch] reloading %s: %s\n" % (key, path))
            reader(path)


_upstream.p25_receiver.scan_for_talkgroups = _scan_for_talkgroups
_upstream.p25_receiver.ui_command = _ui_command
_upstream.p25_receiver.tune_cc = _tune_cc
_upstream.rx_ctl.add_receiver = _add_receiver
_upstream.rx_ctl.check_cc_assignments = _check_cc_assignments
