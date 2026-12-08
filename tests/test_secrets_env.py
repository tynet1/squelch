"""Secrets from squelch.env stay out of the programs Squelch starts (review round 4, L3)."""
import os
import subprocess
import sys

from server import secrets_env


def test_scrub_hides_secrets_from_children(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setenv("SQUELCH_LAN_PASSWORD", "correct horse")
    monkeypatch.setattr(secrets_env, "_values", {})
    secrets_env.scrub()
    try:
        assert "ANTHROPIC_API_KEY" not in os.environ
        assert secrets_env.get("ANTHROPIC_API_KEY") == "sk-ant-test"
        out = subprocess.run([sys.executable, "-c", "import os; print(os.environ.get('ANTHROPIC_API_KEY', 'none'))"],
                             capture_output=True, text=True).stdout.strip()
        assert out == "none"
    finally:
        os.environ.pop("ANTHROPIC_API_KEY", None)


def test_op25_unit_drops_secrets():
    text = open(os.path.join(os.path.dirname(__file__), "..", "scripts", "install-services.sh")).read()
    assert "UnsetEnvironment=ANTHROPIC_API_KEY SQUELCH_LAN_PASSWORD RR_APP_KEY SQUELCH_NTFY_TOKEN" in text
    assert "OOMScoreAdjust=-500" in text
