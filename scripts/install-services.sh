#!/usr/bin/env bash
# Write op25.service, op25-web.service, squelch-sdrtrunk.service, the USB reset helper and the sudoers
# rule. Shared by install.sh and update.sh so both write the same units.
# Usage: scripts/install-services.sh   (run as the user Squelch runs as)
set -e

RED='\033[0;31m'
NC='\033[0m'
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OP25_DIR="$SCRIPT_DIR/op25"

CURRENT_USER=$(whoami)
# boatbod's apps live in gr-op25_repeater/apps. Squelch runs multi_rx.py with a
# generated JSON config (config/op25.json) so one dongle can be pinned to the
# control channel while a second follows voice (see config/sdr.json).
OP25_APP="$OP25_DIR/op25/gr-op25_repeater/apps"
if [ ! -f "$OP25_APP/multi_rx.py" ]; then
    echo -e "${RED}Error: $OP25_APP/multi_rx.py not found — OP25 build layout changed?${NC}"
    exit 1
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
# Skip (not fail) while the radios are released (Status → Radios).
ExecCondition=/bin/sh -c 'cd $SCRIPT_DIR && $SCRIPT_DIR/venv/bin/python -m server.radios check'
# OP25 needs none of the secrets in squelch.env; keep them out of its process.
UnsetEnvironment=ANTHROPIC_API_KEY SQUELCH_LAN_PASSWORD RR_APP_KEY SQUELCH_NTFY_TOKEN
# If memory runs out (Whisper, Ollama...), the kernel kills something else first.
OOMScoreAdjust=-500
# Rebuild op25.json from trunk.tsv + sdr.json on every start
ExecStartPre=/bin/sh -c 'cd $SCRIPT_DIR && $SCRIPT_DIR/venv/bin/python -m server.op25_config'
ExecStart=/usr/bin/python3 $OP25_APP/multi_rx.py -c \${SQUELCH_CONFIG_DIR}/op25.json -v 1
Restart=on-failure
RestartSec=5
# A stop sends SIGTERM; a shell wrapper (or the JVM) then exits 143 (128+15).
# That is a clean stop, not a failure.
SuccessExitStatus=143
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
# Holds Whisper when transcripts are on: under memory pressure it goes
# before OP25 (and systemd restarts it).
OOMScoreAdjust=200
# Localhost only: reach it through tailscale serve (see README).
ExecStart=$SCRIPT_DIR/venv/bin/uvicorn server.main:app --host \${SQUELCH_BIND} --port \${SQUELCH_PORT} --no-proxy-headers --timeout-graceful-shutdown 3
Restart=on-failure
RestartSec=5
# A stop sends SIGTERM; a shell wrapper (or the JVM) then exits 143 (128+15).
# That is a clean stop, not a failure.
SuccessExitStatus=143
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

# SDRTrunk (DMR systems, see server/sdrtrunk.py) on a dongle of its own. The
# unit is always installed; ExecCondition skips it until it is turned on and
# given a dongle (Status → SDRTrunk), so it costs nothing until then.
SDRTRUNK_DIR="${SQUELCH_SDRTRUNK_DIR:-$SCRIPT_DIR/sdrtrunk}"
sudo tee /etc/systemd/system/squelch-sdrtrunk.service > /dev/null <<EOF
[Unit]
Description=Squelch — SDRTrunk DMR decoder (headless)
After=network.target op25.service op25-web.service
Wants=op25-web.service

[Service]
Type=simple
User=$CURRENT_USER
WorkingDirectory=$SCRIPT_DIR
Environment=SQUELCH_CONFIG_DIR=$SCRIPT_DIR/config
Environment=SQUELCH_PORT=8888
Environment=SQUELCH_SDRTRUNK_DIR=$SDRTRUNK_DIR
EnvironmentFile=-$SCRIPT_DIR/squelch.env
# SDRTrunk needs none of the secrets in squelch.env.
UnsetEnvironment=ANTHROPIC_API_KEY SQUELCH_LAN_PASSWORD RR_APP_KEY SQUELCH_NTFY_TOKEN
# No window; SDRTrunk keeps its playlist, logs and settings under home/SDRTrunk.
Environment="JAVA_OPTS=-Djava.awt.headless=true -Duser.home=$SDRTRUNK_DIR/home"
# Skip (not fail) while SDRTrunk is off or has no dongle of its own.
ExecCondition=$SCRIPT_DIR/venv/bin/python -m server.sdrtrunk check
# Rebuild SDRTrunk's playlist and tuner list from config/sdrtrunk.json.
ExecStartPre=$SCRIPT_DIR/venv/bin/python -m server.sdrtrunk write
ExecStart=$SDRTRUNK_DIR/app/bin/sdr-trunk
Restart=on-failure
RestartSec=10
# The JVM exits 143 (128+SIGTERM) on a normal stop.
SuccessExitStatus=143
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

# Secrets on disk: squelch.env holds the LAN password; config/ holds
# squelch.db and backups/ (ntfy token). Only the Squelch user needs them.
[ -f "$SCRIPT_DIR/squelch.env" ] && chmod 600 "$SCRIPT_DIR/squelch.env"
[ -d "$SCRIPT_DIR/config" ] && chmod 700 "$SCRIPT_DIR/config"

sudo systemctl daemon-reload
sudo systemctl enable op25.service op25-web.service squelch-sdrtrunk.service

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
$CURRENT_USER ALL=(ALL) NOPASSWD: $SYSTEMCTL restart squelch-sdrtrunk
$CURRENT_USER ALL=(ALL) NOPASSWD: $SYSTEMCTL stop squelch-sdrtrunk
$CURRENT_USER ALL=(ALL) NOPASSWD: $SYSTEMCTL start squelch-sdrtrunk
EOF
sudo chmod 440 "$SUDOERS_FILE"
# Validate the sudoers file before leaving it in place
if ! sudo visudo -c -f "$SUDOERS_FILE" 2>/dev/null; then
    echo -e "${RED}Warning: sudoers file failed validation — removing it.${NC}"
    sudo rm -f "$SUDOERS_FILE"
fi

