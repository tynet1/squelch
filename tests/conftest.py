import os

# Starlette's TestClient sends "Host: testserver"; allow it alongside the
# defaults so the API tests reach the routes. tests/test_security.py checks
# the guard itself with explicit settings.
os.environ.setdefault("SQUELCH_ALLOWED_HOSTS", "testserver,localhost,127.0.0.1,*.ts.net")

# The call log listens to the audio hub around the clock; API tests don't
# need that running. tests/test_calls.py drives CallLog directly.
os.environ.setdefault("SQUELCH_CALL_LOG", "0")

# The request guard trusts only a loopback peer (that's `tailscale serve`) and
# refuses everyone else when LAN mode is off. Starlette's TestClient reports
# its peer as "testclient", so have it connect "from" this machine.
# tests/test_lan_mode.py sets other peers explicitly.
import starlette.testclient as _stc  # noqa: E402

_orig_tc_init = _stc.TestClient.__init__


def _tc_init(self, *args, client=("127.0.0.1", 50000), **kw):
    _orig_tc_init(self, *args, client=client, **kw)


_stc.TestClient.__init__ = _tc_init
