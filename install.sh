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
ENVEOF
fi

if [ ! -f "$SCRIPT_DIR/config/trunk.tsv" ]; then
    cp "$SCRIPT_DIR/config/trunk.tsv.example" "$SCRIPT_DIR/config/trunk.tsv"
fi

# ── Systemd services ──────────────────────────────────────────────────────────
echo -e "${YELLOW}[6/6] Installing systemd services...${NC}"
CURRENT_USER=$(whoami)
# boatbod's apps live in gr-op25_repeater/apps. Squelch runs multi_rx.py with a
# generated JSON config (config/op25.json) so one dongle can be pinned to the
# control channel while a second follows voice (see config/sdr.json).
OP25_APP="$OP25_DIR/op25/gr-op25_repeater/apps"
if [ ! -f "$OP25_APP/multi_rx.py" ]; then
    echo -e "${RED}Error: $OP25_APP/multi_rx.py not found — OP25 build layout changed?${NC}"
    exit 1
fi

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

sudo tee /etc/systemd/system/op25.service > /dev/null <<EOF
[Unit]
Description=Squelch — OP25 P25 Decoder (multi_rx)
After=network.target
Wants=network.target

[Service]
Type=simple
User=$CURRENT_USER
WorkingDirectory=$OP25_APP
Environment=PYTHONPATH=$SCRIPT_DIR/op25_ext
Environment=SQUELCH_CONFIG_DIR=$SCRIPT_DIR/config
EnvironmentFile=-$SCRIPT_DIR/squelch.env
# Rebuild op25.json from trunk.tsv + sdr.json on every start
ExecStartPre=/bin/sh -c 'cd $SCRIPT_DIR && $SCRIPT_DIR/venv/bin/python -m server.op25_config'
ExecStart=/usr/bin/python3 $OP25_APP/multi_rx.py -c \${SQUELCH_CONFIG_DIR}/op25.json -v 1
Restart=on-failure
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

sudo tee /etc/systemd/system/op25-web.service > /dev/null <<EOF
[Unit]
Description=Squelch — Web Remote UI
After=network.target op25.service
Wants=op25.service

[Service]
Type=simple
User=$CURRENT_USER
WorkingDirectory=$SCRIPT_DIR
Environment=SQUELCH_CONFIG_DIR=$SCRIPT_DIR/config
Environment=SQUELCH_BIND=127.0.0.1
Environment=SQUELCH_PORT=8888
EnvironmentFile=-$SCRIPT_DIR/squelch.env
# Localhost only: reach it through tailscale serve (see README).
ExecStart=$SCRIPT_DIR/venv/bin/uvicorn server.main:app --host \${SQUELCH_BIND} --port \${SQUELCH_PORT} --timeout-graceful-shutdown 3
Restart=on-failure
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable op25.service op25-web.service

# ── USB reset helper (used by the watchdog when the dongle wedges) ────────────
sudo install -o root -g root -m 0755 "$SCRIPT_DIR/scripts/squelch-usb-reset" /usr/local/sbin/squelch-usb-reset

# ── Sudoers rule (allow web UI and watchdog to manage OP25 without password) ──
SUDOERS_FILE="/etc/sudoers.d/op25-web"
SYSTEMCTL="$(command -v systemctl)"
sudo tee "$SUDOERS_FILE" > /dev/null <<EOF
# Allow op25-web to restart OP25 services via the web UI, and let its
# watchdog stop/start OP25 around a USB reset of the P25 dongle.
# (Analog listening also uses stop/start to borrow the P25 dongle.)
$CURRENT_USER ALL=(ALL) NOPASSWD: $SYSTEMCTL restart op25
$CURRENT_USER ALL=(ALL) NOPASSWD: $SYSTEMCTL restart op25-web
$CURRENT_USER ALL=(ALL) NOPASSWD: $SYSTEMCTL stop op25
$CURRENT_USER ALL=(ALL) NOPASSWD: $SYSTEMCTL start op25
$CURRENT_USER ALL=(ALL) NOPASSWD: /usr/local/sbin/squelch-usb-reset
EOF
sudo chmod 440 "$SUDOERS_FILE"
# Validate the sudoers file before leaving it in place
if ! sudo visudo -c -f "$SUDOERS_FILE" 2>/dev/null; then
    echo -e "${RED}Warning: sudoers file failed validation — removing it.${NC}"
    sudo rm -f "$SUDOERS_FILE"
fi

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
