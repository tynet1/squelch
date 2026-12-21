#!/usr/bin/env bash
# Update an installed Squelch in place:
#   pull the latest code, refresh Python packages, rewrite the systemd units,
#   rebuild OP25 only if the pinned version (OP25_REF in install.sh) changed,
#   fetch SDRTrunk (DMR) if it isn't there yet, and restart the services.
#
# Usage:  ./update.sh            (from the squelch folder, as your normal user)
#         ./update.sh --no-pull  (redo the steps without pulling, e.g. after a manual checkout)
set -euo pipefail

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"
OP25_DIR="$SCRIPT_DIR/op25"

die() { echo -e "${RED}$*${NC}" >&2; exit 1; }

# Run as the user the services run as (install.sh writes User=<whoever ran it>).
UNIT_USER=$(sed -n 's/^User=//p' /etc/systemd/system/op25-web.service 2>/dev/null || true)
if [ -n "$UNIT_USER" ] && [ "$UNIT_USER" != "$(whoami)" ]; then
    die "Run update.sh as $UNIT_USER (the user Squelch runs as), without sudo. It asks for sudo when it needs it."
fi
[ -d "$SCRIPT_DIR/venv" ] || die "No venv here. This looks like a fresh checkout: run ./install.sh first."
[ -d "$OP25_DIR/.git" ] || die "No op25/ checkout here. Run ./install.sh first."

# The database, as op25-web finds it (squelch.env may move it).
db_path() {
    (set -a; [ -f "$SCRIPT_DIR/squelch.env" ] && . "$SCRIPT_DIR/squelch.env"; set +a
     cd "$SCRIPT_DIR" && "$SCRIPT_DIR/venv/bin/python" -c 'from server.paths import DATA_DIR; print(DATA_DIR / "squelch.db")') 2>/dev/null || true
}
schema_version() {
    "$SCRIPT_DIR/venv/bin/python" - "$1" <<'PY' 2>/dev/null || echo 0
import sqlite3, sys
db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
print(db.execute("PRAGMA user_version").fetchone()[0])
PY
}

# A KEY=value from squelch.env (quotes stripped), for settings update.sh uses itself.
env_value() {
    [ -f "$SCRIPT_DIR/squelch.env" ] || return 0
    sed -n "s/^[[:space:]]*$1=//p" "$SCRIPT_DIR/squelch.env" | tail -n 1 | sed "s/^[\"']//; s/[\"']\$//"
}

# pip for the venv. A venv made by uv has no pip: try ensurepip, then uv.
venv_pip() {
    local py="$SCRIPT_DIR/venv/bin/python"
    if "$py" -m pip --version >/dev/null 2>&1; then
        "$py" -m pip "$@"
    elif "$py" -m ensurepip --upgrade >/dev/null 2>&1 && "$py" -m pip --version >/dev/null 2>&1; then
        "$py" -m pip "$@"
    elif command -v uv >/dev/null 2>&1; then
        uv pip "$@" --python "$py"
    else
        die "The venv has no pip, ensurepip isn't available and uv isn't installed. Install uv or python3-venv, then run update.sh again."
    fi
}

# OP25_REF from an install.sh on stdin.
op25_ref() { sed -n 's/^OP25_REF="\${OP25_REF:-\([0-9a-f]*\)}"$/\1/p'; }

# The cmake OP25's build will use, checked before anything changes: sets
# CMAKE and CMAKE_PATH, or stops with nothing changed.
# OP25's build sets CMake policies (CMP0026/CMP0045) to OLD, which CMake 4
# removed. CMAKE=/path/to/cmake (3.x), in the environment or squelch.env,
# picks the cmake the build uses.
check_cmake() {
    CMAKE=${CMAKE:-$(env_value CMAKE)}
    CMAKE_PATH=$PATH
    if [ -n "$CMAKE" ]; then
        CMAKE=${CMAKE/#\~/$HOME}
        [ -x "$CMAKE" ] || die "OP25 needs a rebuild, but CMAKE=$CMAKE is not an executable. Nothing was changed."
        CMAKE_PATH="$(cd "$(dirname "$CMAKE")" && pwd):$PATH"
    else
        CMAKE=$(command -v cmake || true)
        [ -n "$CMAKE" ] || die "OP25 needs a rebuild, but cmake is not installed (OP25's build needs CMake 3.x). Nothing was changed."
    fi
    CMAKE_VER=$("$CMAKE" --version 2>/dev/null | sed -n '1s/.* version \([0-9][0-9.]*\).*/\1/p')
    if [ "${CMAKE_VER%%.*}" -ge 4 ] 2>/dev/null; then
        die "OP25 needs a rebuild, but $CMAKE is CMake $CMAKE_VER; OP25 needs CMake 3.x (CMake 4 removed policies OP25 uses).
Nothing was changed. Install CMake 3 somewhere and point update.sh at it, e.g.:
    python3 -m venv ~/cmake3 && ~/cmake3/bin/pip install 'cmake<4'
    CMAKE=~/cmake3/bin/cmake ./update.sh
(or put CMAKE=/home/you/cmake3/bin/cmake in squelch.env)"
    fi
}

# ── 1. Pull ───────────────────────────────────────────────────────────────────
# Kept across the re-exec below, so the rollback hint names the version
# that was running before this update, not the freshly pulled one.
OLD_HEAD=${SQUELCH_UPDATE_OLD_HEAD:-$(git rev-parse HEAD)}
OP25_HAVE=$(git -C "$OP25_DIR" rev-parse HEAD 2>/dev/null || echo none)
if [ "${1:-}" != "--no-pull" ]; then
    echo -e "${YELLOW}[1/5] Pulling the latest Squelch...${NC}"
    if ! git diff --quiet || ! git diff --cached --quiet; then
        git status --short
        die "You have local changes to tracked files (above). Commit, stash or undo them, then run update.sh again."
    fi
    branch=$(git rev-parse --abbrev-ref HEAD)
    [ "$branch" = "main" ] || echo -e "${YELLOW}  Note: on branch '$branch', not main.${NC}"
    git fetch --quiet || die "git fetch failed. Nothing was changed; check the network and run update.sh again."
    # Before changing anything: if the new version pins another OP25, make
    # sure it can be built here (step 3), so a missing toolchain stops the
    # update with the running install untouched.
    if UPSTREAM=$(git rev-parse --verify --quiet '@{u}'); then
        WANT_NEXT=$(git show "$UPSTREAM:install.sh" 2>/dev/null | op25_ref)
        if [ -n "$WANT_NEXT" ] && [ "$WANT_NEXT" != "$OP25_HAVE" ]; then
            echo "  The new version pins another OP25 (${WANT_NEXT:0:12}); checking the build tools first."
            check_cmake
        fi
    fi
    git merge --ff-only --quiet '@{u}' || die "git could not fast-forward. Nothing was changed; sort out the branch and run update.sh again."
else
    echo -e "${YELLOW}[1/5] Skipping git pull (--no-pull)${NC}"
fi
NEW_HEAD=$(git rev-parse HEAD)
if [ "$OLD_HEAD" = "$NEW_HEAD" ]; then
    echo "  Already up to date ($(git log -1 --format='%h %s'))"
else
    echo "  $(git log --oneline "$OLD_HEAD..$NEW_HEAD" | wc -l) new commit(s):"
    git log --oneline "$OLD_HEAD..$NEW_HEAD" | sed 's/^/    /'
fi

# The pull may have changed this script; carry on with the new copy.
if [ "${SQUELCH_UPDATE_REEXEC:-}" != "1" ] && [ "$OLD_HEAD" != "$NEW_HEAD" ] \
   && ! git diff --quiet "$OLD_HEAD" "$NEW_HEAD" -- update.sh; then
    echo "  update.sh itself changed; restarting it."
    SQUELCH_UPDATE_REEXEC=1 SQUELCH_UPDATE_OLD_HEAD="$OLD_HEAD" exec "$SCRIPT_DIR/update.sh" --no-pull
fi

# The OP25 this version pins, and whether it can be built here: checked
# before the Python packages change (and, when pulling, before the pull).
WANT=$(op25_ref < "$SCRIPT_DIR/install.sh")
[ -n "$WANT" ] || die "Could not read OP25_REF from install.sh."
HAVE=$OP25_HAVE
if [ "$HAVE" != "$WANT" ]; then
    check_cmake
fi

# ── 2. Python packages ────────────────────────────────────────────────────────
echo -e "${YELLOW}[2/5] Refreshing Python packages...${NC}"
venv_pip install -q -r "$SCRIPT_DIR/server/requirements.txt"
# Call transcripts (Whisper, on this box) only when squelch.env asks for them.
if [ "$(env_value SQUELCH_TRANSCRIBE)" = "1" ]; then
    echo "  Call transcripts: installing Whisper (faster-whisper)..."
    venv_pip install -q -r "$SCRIPT_DIR/server/requirements-transcribe.txt"
    echo "  Fetching the Whisper model if it isn't here yet (a few hundred MB, once)..."
    (cd "$SCRIPT_DIR" && set -a && . "$SCRIPT_DIR/squelch.env" && set +a &&
        "$SCRIPT_DIR/venv/bin/python" -m server.transcribe --download) \
        || echo -e "${YELLOW}  Could not fetch the Whisper model now; Squelch tries again when it needs it.${NC}"
fi

# ── 3. OP25, only if the pinned version changed ──────────────────────────────
if [ "$HAVE" = "$WANT" ]; then
    echo -e "${YELLOW}[3/5] OP25 is already at ${WANT:0:12}; no rebuild needed.${NC}"
else
    echo -e "${YELLOW}[3/5] OP25 pin changed (${HAVE:0:12} → ${WANT:0:12}); rebuilding (takes a few minutes)...${NC}"
    echo "  Building with $CMAKE (CMake ${CMAKE_VER:-unknown version})"
    git -C "$OP25_DIR" fetch origin
    git -C "$OP25_DIR" -c advice.detachedHead=false checkout "$WANT"
    if ! (cd "$OP25_DIR" && sudo env PATH="$CMAKE_PATH" ./install.sh); then
        echo -e "${RED}The OP25 build failed. To go back to the previous version:${NC}" >&2
        echo -e "    git checkout $OLD_HEAD" >&2
        echo -e "    git -C op25 checkout $HAVE && (cd op25 && sudo ./install.sh)" >&2
        echo -e "    ./update.sh --no-pull" >&2
        exit 1
    fi
fi

# SDRTrunk for DMR systems: downloads the pinned release once, then no-op.
"$SCRIPT_DIR/scripts/install-sdrtrunk.sh" || echo -e "${RED}  SDRTrunk was not installed; P25 is unaffected.${NC}"

# ── 4. Systemd units, sudoers, USB reset helper ──────────────────────────────
echo -e "${YELLOW}[4/5] Rewriting systemd units...${NC}"
"$SCRIPT_DIR/scripts/install-services.sh"

# ── 5. Restart ────────────────────────────────────────────────────────────────
echo -e "${YELLOW}[5/5] Restarting op25 and op25-web...${NC}"
DB=$(db_path)
OLD_SCHEMA=$( [ -n "$DB" ] && [ -f "$DB" ] && schema_version "$DB" || echo 0)
sudo systemctl restart op25 op25-web
# SDRTrunk only runs once it's turned on with a dongle of its own (Status tab);
# otherwise its ExecCondition skips it and it stays "inactive".
sudo systemctl restart squelch-sdrtrunk || true
sleep 3
ok=1
for svc in op25 op25-web; do
    state=$(systemctl is-active "$svc" || true)
    if [ "$state" = "active" ]; then
        echo -e "  $svc: ${GREEN}$state${NC}"
    elif [ "$(systemctl show -p Result --value "$svc" 2>/dev/null)" = "exec-condition" ] \
         || [ "$(systemctl show -p ConditionResult --value "$svc" 2>/dev/null)" = "no" ]; then
        # Skipped on purpose by the unit's own condition (e.g. a radio mode that doesn't use it).
        echo -e "  $svc: ${GREEN}skipped by its start condition (not needed in this mode)${NC}"
    else
        echo -e "  $svc: ${RED}$state${NC}   (see: sudo journalctl -u $svc -n 50)"
        ok=0
    fi
done

echo "  squelch-sdrtrunk: $(systemctl is-active squelch-sdrtrunk || true)   (inactive is normal until it's turned on in Status → SDRTrunk)"

if [ "$ok" = 1 ]; then
    echo -e "${GREEN}Squelch is updated and running ($(git log -1 --format='%h %s')).${NC}"
    if ! grep -qE '^[[:space:]]*SQUELCH_ALLOWED_USERS=.+' "$SCRIPT_DIR/squelch.env" 2>/dev/null; then
        # Every device on the tailnet (shared nodes, tagged servers) can use Squelch.
        echo -e "${YELLOW}Tip: set SQUELCH_ALLOWED_USERS=you@github in squelch.env so only your own Tailscale login gets in (see README, Security).${NC}"
    fi
else
    echo -e "${RED}Updated, but a service is not running. To go back to the previous version:"
    NEW_SCHEMA=$( [ -n "$DB" ] && [ -f "$DB" ] && schema_version "$DB" || echo 0)
    if [ "$NEW_SCHEMA" != "$OLD_SCHEMA" ] && [ -f "$DB.bak-v$OLD_SCHEMA" ]; then
        # The new code migrated the database; the old code refuses a newer one.
        echo -e "    sudo systemctl stop op25-web"
        echo -e "    rm -f '$DB-wal' '$DB-shm'"
        echo -e "    cp '$DB.bak-v$OLD_SCHEMA' '$DB'"
    fi
    echo -e "    git checkout $OLD_HEAD && ./update.sh --no-pull${NC}"
    exit 1
fi
