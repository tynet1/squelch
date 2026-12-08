"""
Secrets from squelch.env, kept away from the programs Squelch starts.

op25-web starts OP25 (learn mode), rtl_fm, rtl_power, ffmpeg, sudo and
(on the sdrtrunk branch) Java. Each would inherit the whole environment,
including the Claude API key and the LAN password. scrub() moves these
variables out of os.environ into this module at startup, so child
processes never see them; get() reads them from here. op25.service itself
drops them with UnsetEnvironment= (scripts/install-services.sh).
"""

from __future__ import annotations

import os

NAMES = ("ANTHROPIC_API_KEY", "SQUELCH_LAN_PASSWORD", "RR_APP_KEY", "SQUELCH_NTFY_TOKEN")
_values: dict[str, str] = {}


def scrub() -> None:
    for name in NAMES:
        value = os.environ.pop(name, None)
        if value is not None:
            _values[name] = value


def get(name: str, default: str = "") -> str:
    """The secret, from squelch.env (scrubbed) or the environment (tests,
    scripts run by hand)."""
    return os.environ.get(name) or _values.get(name) or default
