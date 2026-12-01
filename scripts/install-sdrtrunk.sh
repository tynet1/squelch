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

# ── JMBE (the AMBE audio codec for DMR) ──────────────────────────────────────
# SDRTrunk decodes DMR without it but can't turn the voice into audio, so no
# calls would reach Squelch. JMBE is published only as source, for each user to
# compile themselves (patent reasons), so we build it here on the box and never
# ship the jar. This mirrors JMBE's own "creator" tool: compile api + codec,
# drop the jmbe.iface classes (SDRTrunk brings those), jar it. The jar lands in
# $BASE/jmbe/ and `python -m server.sdrtrunk write` points SDRTrunk at it.
# 2.1.1 is the JMBE API SDRTrunk 1.0.0 is built against; bump them together.
JMBE_VERSION="2.1.1"
JMBE_COMMIT="4d648590a9ff8982400820abcb7af166cc151bbc"   # tag v2.1.1
JMBE_JAR="$BASE/jmbe/jmbe-${JMBE_VERSION}.jar"

java_major() {  # prints javac's major version, or 0
    local v
    v=$(javac -version 2>&1 | grep -oE 'javac [0-9]+' | grep -oE '[0-9]+$') || true
    echo "${v:-0}"
}

build_jmbe() {
    if [ "$(java_major)" -lt 17 ]; then
        echo "  Installing a Java compiler to build the DMR audio codec (JMBE)..."
        sudo apt-get install -y -qq openjdk-21-jdk-headless >/dev/null 2>&1 \
            || sudo apt-get install -y -qq openjdk-25-jdk-headless >/dev/null 2>&1 \
            || sudo apt-get install -y -qq default-jdk-headless >/dev/null 2>&1 || true
    fi
    if [ "$(java_major)" -lt 17 ] || ! command -v jar >/dev/null 2>&1; then
        echo -e "${RED}  No Java 17+ compiler, so the DMR audio codec (JMBE) wasn't built. DMR calls will have no audio.${NC}"
        return 1
    fi
    local tmp
    tmp=$(mktemp -d)
    echo "  Building the DMR audio codec (JMBE $JMBE_VERSION) from source..."
    git -c advice.detachedHead=false clone -q --depth 1 --branch "v$JMBE_VERSION" \
        https://github.com/DSheirer/jmbe "$tmp/src" || { rm -rf "$tmp"; return 1; }
    if [ "$(git -C "$tmp/src" rev-parse HEAD)" != "$JMBE_COMMIT" ]; then
        echo -e "${RED}  JMBE v$JMBE_VERSION isn't the commit we expect; not building it.${NC}"
        rm -rf "$tmp"; return 1
    fi
    (cd "$tmp/src" && find . -path '*/src/main/java/*' -name '*.java' \
        | grep -E 'iface|codec|api/src/main/java/' > "$tmp/files.txt")
    mkdir -p "$tmp/out"
    if ! (cd "$tmp/src" && javac -nowarn --release 17 -cp "$TARGET/lib/*" -d "$tmp/out" @"$tmp/files.txt"); then
        echo -e "${RED}  JMBE didn't compile. DMR calls will have no audio.${NC}"
        rm -rf "$tmp"; return 1
    fi
    rm -rf "$tmp/out/jmbe/iface"
    cp "$tmp/src/LICENSE" "$tmp/out/"
    printf 'Implementation-Title: jmbe\nVersion: %s\nSite: https://github.com/DSheirer/jmbe\n' \
        "$JMBE_VERSION" > "$tmp/manifest.txt"
    mkdir -p "$BASE/jmbe"
    jar cfm "$JMBE_JAR.tmp" "$tmp/manifest.txt" -C "$tmp/out" . && mv "$JMBE_JAR.tmp" "$JMBE_JAR"
    rm -rf "$tmp"
    echo "  Built $JMBE_JAR"
}

if [ -s "$JMBE_JAR" ]; then
    echo "  DMR audio codec (JMBE $JMBE_VERSION) is already built."
else
    build_jmbe || true   # SDRTrunk still runs; Status shows "DMR audio codec missing"
fi
