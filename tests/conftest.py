import os

# Starlette's TestClient sends "Host: testserver"; allow it alongside the
# defaults so the API tests reach the routes. tests/test_security.py checks
# the guard itself with explicit settings.
os.environ.setdefault("SQUELCH_ALLOWED_HOSTS", "testserver,localhost,127.0.0.1,*.ts.net")

# The call log listens to the audio hub around the clock; API tests don't
# need that running. tests/test_calls.py drives CallLog directly.
os.environ.setdefault("SQUELCH_CALL_LOG", "0")
