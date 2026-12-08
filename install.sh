#!/usr/bin/env bash
set -e

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo -e "${GREEN}"
echo "╔══════════════════════════════════╗"
echo "║         Squelch  Install         ║"
echo "╚══════════════════════════════════╝"
echo -e "${NC}"

# Must be run on Debian/Ubuntu
if [ ! -f /etc/debian_version ]; then
    echo -e "${RED}Error: This script requires Debian/Ubuntu.${NC}"
    exit 1
fi

# ── System dependencies ───────────────────────────────────────────────────────
echo -e "${YELLOW}[1/6] Installing system dependencies...${NC}"
sudo apt-get update -qq
sudo apt-get install -y \
    gnuradio \
    gnuradio-dev \
    gr-osmosdr \
    rtl-sdr \
    librtlsdr-dev \
    ffmpeg \
    python3-pip \
    python3-venv \
    python3-numpy \
    python3-requests \
    git \
    cmake \
    build-essential \
    pkg-config \
    libboost-all-dev \
    libcppunit-dev \
    swig \
    doxygen

# ── RTL-SDR udev rules (allow non-root access) ───────────────────────────────
echo -e "${YELLOW}[2/6] Configuring RTL-SDR udev rules...${NC}"
sudo tee /etc/udev/rules.d/20-rtlsdr.rules > /dev/null <<'EOF'
SUBSYSTEM=="usb", ATTRS{idVendor}=="0bda", ATTRS{idProduct}=="2832", GROUP="plugdev", MODE="0666", SYMLINK+="rtl_sdr"
SUBSYSTEM=="usb", ATTRS{idVendor}=="0bda", ATTRS{idProduct}=="2838", GROUP="plugdev", MODE="0666", SYMLINK+="rtl_sdr"
SUBSYSTEM=="usb", ATTRS{idVendor}=="0bda", ATTRS{idProduct}=="2840", GROUP="plugdev", MODE="0666", SYMLINK+="rtl_sdr"
EOF
sudo udevadm control --reload-rules
sudo usermod -a -G plugdev "$USER"

# Blacklist kernel DVB drivers that fight with RTL-SDR
if ! grep -q "blacklist dvb_usb_rtl28xxu" /etc/modprobe.d/blacklist-rtlsdr.conf 2>/dev/null; then
    sudo tee /etc/modprobe.d/blacklist-rtlsdr.conf > /dev/null <<'EOF'
blacklist dvb_usb_rtl28xxu
blacklist rtl2832
blacklist rtl2830
EOF
fi

# ── Clone and build OP25 (boatbod fork) ──────────────────────────────────────
# Pinned: op25_ext/squelch_tk_p25.py patches tk_p25 internals, so an untested
# upstream change can silently break two-dongle pinning. To try a newer
# boatbod, run tests/test_squelch_tk_p25.py against it, then bump this (or
# override once with OP25_REF=<commit> ./install.sh).
OP25_REF="${OP25_REF:-a43e6cd8d78be991553a5db263f9280688679fb2}"
echo -e "${YELLOW}[3/6] Fetching OP25 (boatbod fork) at ${OP25_REF:0:12}...${NC}"
OP25_DIR="$SCRIPT_DIR/op25"
if [ ! -d "$OP25_DIR/.git" ]; then
    git clone https://github.com/boatbod/op25.git "$OP25_DIR"
else
    git -C "$OP25_DIR" fetch origin
fi
git -C "$OP25_DIR" -c advice.detachedHead=false checkout "$OP25_REF"

echo -e "${YELLOW}[4/6] Building and installing OP25 (this takes a few minutes)...${NC}"
cd "$OP25_DIR"
sudo ./install.sh
cd "$SCRIPT_DIR"

# ── Python virtual environment for web server ─────────────────────────────────
echo -e "${YELLOW}[5/6] Setting up Python environment for web server...${NC}"
python3 -m venv "$SCRIPT_DIR/venv"
"$SCRIPT_DIR/venv/bin/pip" install -q --upgrade pip
"$SCRIPT_DIR/venv/bin/pip" install -q -r "$SCRIPT_DIR/server/requirements.txt"

# ── SDRTrunk (DMR systems; off until turned on in Status → SDRTrunk) ──────────
echo -e "${YELLOW}Fetching SDRTrunk for DMR systems...${NC}"
"$SCRIPT_DIR/scripts/install-sdrtrunk.sh" || echo -e "${RED}  SDRTrunk was not installed; P25 is unaffected. Re-run ./update.sh later.${NC}"

# ── Config files ──────────────────────────────────────────────────────────────
# Optional overrides for both services (SQUELCH_ALLOWED_USERS, SQUELCH_BIND,
# SQUELCH_CONFIG_DIR, ...). Kept across re-installs.
if [ ! -f "$SCRIPT_DIR/squelch.env" ]; then
    cat > "$SCRIPT_DIR/squelch.env" <<'ENVEOF'
# Squelch settings, read by op25.service and op25-web.service.
# Restart both after editing:  sudo systemctl restart op25 op25-web
#
# Only these Tailscale users may use the web UI (comma separated logins,
# as shown by `tailscale status`). Empty = anyone on your tailnet.
#SQUELCH_ALLOWED_USERS=you@github
#
# Address the web server listens on. Keep 127.0.0.1 and reach it through
# `tailscale serve` (HTTPS). 0.0.0.0 exposes it to your whole LAN.
#SQUELCH_BIND=127.0.0.1
#SQUELCH_PORT=8888
#
# LAN mode for a go box with no internet (Tailscale can't sign in offline).
# Set both lines, restart op25-web, then open http://<box-ip>:8888/ from a
# phone on the box's Wi-Fi and sign in with this password (8+ characters).
# Tailscale keeps working with no password. See README "Go box: LAN mode".
#SQUELCH_BIND=0.0.0.0
#SQUELCH_LAN_PASSWORD=
#
# Recording limits
#SQUELCH_REC_MAX_MINUTES=120
#SQUELCH_REC_KEEP_MB=2000
#
# Call transcripts, made on this box by Whisper (nothing leaves it). Set to 1,
# run ./update.sh (installs it and fetches the model), then switch it on in
# the Calls tab. small.en needs about 1 GB of memory while it works; base.en
# is lighter, medium.en more accurate.
#SQUELCH_TRANSCRIBE=1
#SQUELCH_WHISPER_MODEL=small.en
#SQUELCH_WHISPER_THREADS=2
# Words to expect (street names, unit names, 10-codes), comma separated:
#SQUELCH_WHISPER_PROMPT=
#
# Claude summaries + incidents from transcripts (opt-in, switch in the Calls
# tab). Only transcript text of the talkgroups you pick is sent; never audio.
#ANTHROPIC_API_KEY=sk-ant-...
#SQUELCH_AI_MODEL=claude-haiku-5-5
#SQUELCH_AI_PRIORITY=2
ENVEOF
fi

if [ ! -f "$SCRIPT_DIR/config/trunk.tsv" ]; then
    cp "$SCRIPT_DIR/config/trunk.tsv.example" "$SCRIPT_DIR/config/trunk.tsv"
fi

# ── Systemd services ──────────────────────────────────────────────────────────
echo -e "${YELLOW}[6/6] Installing systemd services...${NC}"
if [ ! -f "$SCRIPT_DIR/config/sdr.json" ]; then
    # Default: one dongle, first one found. Edit in the web UI (Status → Receivers).
    cat > "$SCRIPT_DIR/config/sdr.json" <<'EOF'
{
  "mode": "single",
  "sample_rate": 1000000,
  "control": {"serial": "", "gain": "LNA:39", "ppm": 0.0},
  "voice":   {"serial": "", "gain": "LNA:39", "ppm": 0.0}
}
EOF
fi

"$SCRIPT_DIR/scripts/install-services.sh"

# ── HTTPS on the tailnet via tailscale serve ──────────────────────────────────
# The web server only listens on 127.0.0.1; tailscale serve publishes it to
# your tailnet (not the LAN, not the internet) over HTTPS.
SERVE_CMD="sudo tailscale serve --bg --https=443 http://127.0.0.1:8888"
SERVE_URL=""
if command -v tailscale >/dev/null 2>&1; then
    echo -e "${YELLOW}Publishing the web UI on your tailnet with tailscale serve...${NC}"
    if $SERVE_CMD >/dev/null 2>&1; then
        TS_NAME=$(tailscale status --json 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))' 2>/dev/null || true)
        [ -n "$TS_NAME" ] && SERVE_URL="https://$TS_NAME/"
    else
        echo -e "${RED}  tailscale serve failed. Turn on HTTPS certificates for your tailnet"
        echo -e "  (Tailscale admin console > DNS > HTTPS Certificates), then run:"
        echo -e "    $SERVE_CMD${NC}"
    fi
else
    echo -e "${RED}Tailscale not found. Install it, then run:"
    echo -e "    $SERVE_CMD${NC}"
fi

echo -e "${GREEN}"
echo "╔══════════════════════════════════════════════════════╗"
echo "║            Squelch — Install Complete!               ║"
echo "╠══════════════════════════════════════════════════════╣"
echo "║                                                      ║"
echo "║  NEXT STEPS:                                         ║"
echo "║  1. Edit config/trunk.tsv with your P25 system info  ║"
echo "║     (or use the gear icon in the web UI)             ║"
echo "║  2. Reboot or re-login for udev group to take effect ║"
echo "║  3. sudo systemctl start op25 op25-web               ║"
echo "║  4. Open https://<machine>.<tailnet>.ts.net/         ║"
echo "║     (http://<ip>:8888 no longer works: the server    ║"
echo "║      listens on 127.0.0.1 behind tailscale serve)    ║"
echo "║                                                      ║"
echo "║  LOGS:                                               ║"
echo "║    sudo journalctl -u op25 -f                        ║"
echo "║    sudo journalctl -u op25-web -f                    ║"
echo "║                                                      ║"
echo "╚══════════════════════════════════════════════════════╝"
echo -e "${NC}"
[ -n "$SERVE_URL" ] && echo -e "${GREEN}Squelch is at $SERVE_URL${NC}"
exit 0
