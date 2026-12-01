#!/usr/bin/env bash
# Update an installed Squelch in place:
#   pull the latest code, refresh Python packages, rewrite the systemd units,
#   rebuild OP25 only if the pinned version (OP25_REF in install.sh) changed,
#   and restart both services.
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

op25_ref() { sed -n 's/^OP25_REF="\${OP25_REF:-\([0-9a-f]*\)}"$/\1/p' "$SCRIPT_DIR/install.sh"; }

# ── 1. Pull ───────────────────────────────────────────────────────────────────
OLD_HEAD=$(git rev-parse HEAD)
if [ "${1:-}" != "--no-pull" ]; then
    echo -e "${YELLOW}[1/5] Pulling the latest Squelch...${NC}"
    if ! git diff --quiet || ! git diff --cached --quiet; then
        git status --short
        die "You have local changes to tracked files (above). Commit, stash or undo them, then run update.sh again."
    fi
    branch=$(git rev-parse --abbrev-ref HEAD)
    [ "$branch" = "main" ] || echo -e "${YELLOW}  Note: on branch '$branch', not main.${NC}"
    git pull --ff-only || die "git pull could not fast-forward. Nothing was changed; sort out the branch and run update.sh again."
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
    SQUELCH_UPDATE_REEXEC=1 exec "$SCRIPT_DIR/update.sh" --no-pull
fi

# ── 2. Python packages ────────────────────────────────────────────────────────
echo -e "${YELLOW}[2/5] Refreshing Python packages...${NC}"
"$SCRIPT_DIR/venv/bin/pip" install -q -r "$SCRIPT_DIR/server/requirements.txt"

# ── 3. OP25, only if the pinned version changed ──────────────────────────────
WANT=$(op25_ref)
[ -n "$WANT" ] || die "Could not read OP25_REF from install.sh."
HAVE=$(git -C "$OP25_DIR" rev-parse HEAD 2>/dev/null || echo none)
if [ "$HAVE" = "$WANT" ]; then
    echo -e "${YELLOW}[3/5] OP25 is already at ${WANT:0:12}; no rebuild needed.${NC}"
else
    echo -e "${YELLOW}[3/5] OP25 pin changed (${HAVE:0:12} → ${WANT:0:12}); rebuilding (takes a few minutes)...${NC}"
    git -C "$OP25_DIR" fetch origin
    git -C "$OP25_DIR" -c advice.detachedHead=false checkout "$WANT"
    (cd "$OP25_DIR" && sudo ./install.sh)
fi

# ── 4. Systemd units, sudoers, USB reset helper ──────────────────────────────
echo -e "${YELLOW}[4/5] Rewriting systemd units...${NC}"
"$SCRIPT_DIR/scripts/install-services.sh"

# ── 5. Restart ────────────────────────────────────────────────────────────────
echo -e "${YELLOW}[5/5] Restarting op25 and op25-web...${NC}"
sudo systemctl restart op25 op25-web
sleep 3
ok=1
for svc in op25 op25-web; do
    state=$(systemctl is-active "$svc" || true)
    if [ "$state" = "active" ]; then
        echo -e "  $svc: ${GREEN}$state${NC}"
    else
        echo -e "  $svc: ${RED}$state${NC}   (see: sudo journalctl -u $svc -n 50)"
        ok=0
    fi
done

if [ "$ok" = 1 ]; then
    echo -e "${GREEN}Squelch is updated and running ($(git log -1 --format='%h %s')).${NC}"
else
    echo -e "${RED}Updated, but a service is not running. To go back to the previous version:"
    echo -e "    git checkout $OLD_HEAD && ./update.sh --no-pull${NC}"
    exit 1
fi
