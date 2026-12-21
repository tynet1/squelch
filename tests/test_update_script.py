"""update.sh stops before changing anything when the new version needs an
OP25 rebuild that this box can't do (review round 5, 12)."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PIN = 'OP25_REF="${OP25_REF:-%s}"\n'

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}).stdout.strip()


@pytest.fixture
def box(tmp_path):
    """A published Squelch (upstream) and an installed copy (box) one commit behind,
    where the new commit pins another OP25."""
    up = tmp_path / "upstream"
    up.mkdir()
    git(up, "init", "-q", "-b", "main")
    shutil.copy(ROOT / "update.sh", up / "update.sh")
    (up / "install.sh").write_text("#!/bin/bash\n" + PIN % ("a" * 40))
    git(up, "add", ".")
    git(up, "commit", "-qm", "v1")
    box = tmp_path / "box"
    git(tmp_path, "clone", "-q", str(up), str(box))
    (up / "install.sh").write_text("#!/bin/bash\n" + PIN % ("b" * 40))
    git(up, "commit", "-qam", "v2: new OP25 pin")
    (box / "venv").mkdir()
    op25 = box / "op25"
    op25.mkdir()
    git(op25, "init", "-q")
    git(op25, "commit", "-q", "--allow-empty", "-m", "op25")
    (box / ".git" / "info" / "exclude").write_text("venv/\nop25/\n")
    return box


def run(box, *args, cmake=None):
    env = {k: v for k, v in os.environ.items() if k not in ("CMAKE", "SQUELCH_UPDATE_REEXEC")}
    if cmake:
        env["CMAKE"] = str(cmake)
    return subprocess.run(["bash", str(box / "update.sh"), *args], cwd=box, env=env,
                          capture_output=True, text=True, timeout=60)


def fake_cmake(tmp_path, version):
    p = tmp_path / "bin" / "cmake"
    p.parent.mkdir(exist_ok=True)
    p.write_text(f"#!/bin/sh\necho 'cmake version {version}'\n")
    p.chmod(0o755)
    return p


@pytest.mark.parametrize("which", ["cmake4", "missing"])
def test_unbuildable_op25_stops_before_the_pull(box, tmp_path, which):
    before = git(box, "rev-parse", "HEAD")
    cmake = fake_cmake(tmp_path, "4.0.2") if which == "cmake4" else tmp_path / "no" / "cmake"
    r = run(box, cmake=cmake)
    assert r.returncode != 0
    assert "Nothing was changed" in r.stderr
    assert git(box, "rev-parse", "HEAD") == before            # not pulled
    assert "[2/5]" not in r.stdout                            # packages untouched


def test_no_pull_checks_before_packages(box, tmp_path):
    git(box, "merge", "-q", "--ff-only", "origin/main")
    r = run(box, "--no-pull", cmake=fake_cmake(tmp_path, "4.1.0"))
    assert r.returncode != 0 and "Nothing was changed" in r.stderr
    assert "[2/5]" not in r.stdout


def test_buildable_op25_goes_ahead_with_the_pull(box, tmp_path):
    before = git(box, "rev-parse", "HEAD")
    r = run(box, cmake=fake_cmake(tmp_path, "3.31.6"))
    # It gets past the checks and pulls; the fake venv then stops it at pip.
    assert git(box, "rev-parse", "HEAD") != before
    assert "[2/5]" in r.stdout
