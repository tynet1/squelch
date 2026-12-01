#!/usr/bin/env bash
# Download and unpack the pinned SDRTrunk release (DMR decoding, see
# server/sdrtrunk.py) into ./sdrtrunk/app. Safe to re-run: does nothing when
# the pinned version is already there. Used by install.sh and update.sh.
#
# Bump SDRTRUNK_VERSION and both checksums together (from the release's
# SHA256SUMS on https://github.com/DSheirer/sdrtrunk/releases).
set -e

SDRTRUNK_VERSION="1.0.0"
SHA256_x86_64="33e4b25cbb6c44d088ef220fc46482c150ef4a91ef18a723d1cf35b977c0c3d5"
SHA256_aarch64="243abf4b2e2da9a37e584fe2f6c91258926be63dc478e663d316bd520e0518f5"

RED='\033[0;31m'
NC='\033[0m'
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BASE="${SQUELCH_SDRTRUNK_DIR:-$SCRIPT_DIR/sdrtrunk}"

case "$(uname -m)" in
    x86_64|amd64)  ARCH=x86_64;  SUM=$SHA256_x86_64 ;;
    aarch64|arm64) ARCH=aarch64; SUM=$SHA256_aarch64 ;;
    *) echo -e "${RED}SDRTrunk: no release for $(uname -m); skipping (DMR won't be available).${NC}"; exit 0 ;;
esac

NAME="sdr-trunk-linux-${ARCH}-v${SDRTRUNK_VERSION}"
TARGET="$BASE/$NAME"
mkdir -p "$BASE/home"

if [ -x "$TARGET/bin/sdr-trunk" ]; then
    echo "  SDRTrunk $SDRTRUNK_VERSION is already installed."
else
    command -v unzip >/dev/null 2>&1 || sudo apt-get install -y -qq unzip
    URL="https://github.com/DSheirer/sdrtrunk/releases/download/v${SDRTRUNK_VERSION}/${NAME}.zip"
    TMP=$(mktemp -d)
    trap 'rm -rf "$TMP"' EXIT
    echo "  Downloading SDRTrunk $SDRTRUNK_VERSION ($ARCH, about 130 MB)..."
    curl -fsSL --retry 3 -o "$TMP/sdrtrunk.zip" "$URL"
    echo "$SUM  $TMP/sdrtrunk.zip" | sha256sum -c --quiet - || {
        echo -e "${RED}SDRTrunk download checksum mismatch; not installing it.${NC}"; exit 1; }
    unzip -q "$TMP/sdrtrunk.zip" -d "$TMP/unpacked"
    rm -rf "$TARGET"
    mv "$TMP/unpacked/$NAME" "$TARGET"
fi
ln -sfn "$NAME" "$BASE/app"
