#!/bin/bash
# Handby one-command macOS installer. Download it, read it, then run it:
#     bash install.sh
#
# What it does, in order (it stops at the first error):
#   1. Checks this is a Mac with Apple Silicon and macOS 15 or newer (the pinned packages need both).
#   2. Finds Python 3.12-3.14 (installs Python 3.13 with Homebrew, or python.org's signed .pkg, if
#      missing; asks first).
#   3. Checks the SHA-256 of every download (livekit-server, Kokoro voice models) before installing.
#   4. Copies the program into --prefix (default ~/Library/Application Support/Handby), makes a .venv
#      with requirements.txt.
#   4c. Recommends Herdr (desktop app for coding agents) and shows its one-line install, if it isn't here.
#   5. Runs `handby init` (asks your name, agent, network, Deepgram key) with --add-to-path unless
#      --no-path (adds one line to ~/.zprofile).
#   6. LAN mode, macOS Firewall on: allows livekit-server and Python (sudo; asks first). pf is never used.
#   7. Runs `handby doctor`.
#   8. Adds a login item for this user only (launchd LaunchAgent, no admin) unless --no-autostart. It
#      starts Handby right away.
#   9. Puts a Handby icon on the Desktop and opens the control panel in your browser (QR code for the
#      iPhone camera, status) unless --no-open.
# Contacts only: github.com (+ its download host), ghcr.io (+ pkg-containers.githubusercontent.com:
# livekit-server, Homebrew's bottle), pypi.org / files.pythonhosted.org, and, only if Python is missing,
# Homebrew or www.python.org, and claude.ai (Claude Code) or npmjs.org (+ Homebrew's Node.js: Codex) if no
# AI agent is installed. --offline contacts nothing and takes every file from --source and
# --downloads.
#
# Options: --prefix DIR --home DIR --source DIR --downloads DIR --offline --no-autostart --no-firewall
#          --no-path --no-open --yes (answer yes to every question; for CI) --agent claude|codex (which AI:
#          Claude Code or ChatGPT's Codex; else it uses what is installed, or asks). Anything else goes to `handby init`
#          (e.g. --non-interactive --network lan).
# Written for macOS's /bin/bash 3.2: no bash 4 features (no associative arrays, no ${x,,}, no mapfile).
set -euo pipefail

APP_NAME='Handby'; APP_SLUG='handby'  # must match relay/naming.py (tests/test_autostart_macos.py checks)
# ponytail: no tagged release yet (Task 13 fills it). Until then run install.sh from an extracted release.
RELEASE_URL=''; RELEASE_SHA256=''

# livekit-server 1.13.11, the SAME version install.ps1 pins. LiveKit publishes no macOS binaries on
# GitHub; this is Homebrew's bottle (arm64, built for macOS 15, runs on 15 and newer).
# sourced: formulae.brew.sh/api/formula/livekit.json bottle sha256 (= the blob digest); a download
# matched it on 2026-11-20. ghcr.io wants Homebrew's anonymous token, "Bearer QQ==".
LK_NAME='livekit-1.13.11.arm64_sequoia.bottle.tar.gz'
LK_URL='https://ghcr.io/v2/homebrew/core/livekit/blobs/sha256:1268330c7264fcc1626f673f5abb8cb1a1691344ac171f1941014c45fe4da214'
LK_SHA='1268330c7264fcc1626f673f5abb8cb1a1691344ac171f1941014c45fe4da214'
# Same files and hashes as install.ps1 (computed 2026-11-20; GitHub lists no digest for these assets)
KOKORO_URL='https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0'
MODEL_NAME='kokoro-v1.0.onnx'; MODEL_SHA='7d5df8ecf7d4b1878015a32686053fd0eebe2bc377234608764cc0ef3636a6c5'
VOICES_NAME='voices-v1.0.bin'; VOICES_SHA='bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d'
# python.org 3.13.17 universal installer (3.13.18 is source-only). sourced: python.org API sha256_sum;
# a download matched it on 2026-11-20. Apple-notarized by the PSF.
PY_PKG_NAME='python-3.13.17-macos11.pkg'
PY_PKG_URL='https://www.python.org/ftp/python/3.13.17/python-3.13.17-macos11.pkg'
PY_PKG_SHA='3053592af66128269efab37fe7851a4894920b27c442aeec99ce4d34d17c07e3'

PREFIX="$HOME/Library/Application Support/$APP_NAME"
HOME_DIR="$HOME/.$APP_SLUG"
SOURCE=''
DOWNLOADS="${TMPDIR:-/tmp}/$APP_SLUG-downloads"
OFFLINE=0; NO_AUTOSTART=0; NO_FIREWALL=0; NO_PATH=0; NO_OPEN=0; YES=0; AGENT=''
INIT_ARGS=()
while [ $# -gt 0 ]; do
    case "$1" in
        --prefix) PREFIX="$2"; shift ;;
        --home) HOME_DIR="$2"; shift ;;
        --source) SOURCE="$2"; shift ;;
        --downloads) DOWNLOADS="$2"; shift ;;
        --offline) OFFLINE=1 ;;
        --no-autostart) NO_AUTOSTART=1 ;;
        --no-firewall) NO_FIREWALL=1 ;;
        --no-path) NO_PATH=1 ;;
        --no-open) NO_OPEN=1 ;;
        --yes) YES=1 ;;
        --agent) AGENT="$2"; shift ;;
        *) INIT_ARGS+=("$1") ;;
    esac
    shift
done

say() { printf '==> %s\n' "$*"; }

# O-0135: everything also goes to a log; if anything fails, the log (with any traceback) is copied to the Desktop
LOG="${TMPDIR:-/tmp}/$APP_SLUG-install.log"; : > "$LOG"
export HANDBY_LOG="$LOG"
exec > >(tee -a "$LOG") 2>&1
PROBLEMS=0
problem() { say "$*"; PROBLEMS=$((PROBLEMS + 1)); }
trap 'say "stopped at line $LINENO: $BASH_COMMAND"' ERR
on_exit() {
    rc=$?
    if [ "$rc" != 0 ] || [ "$PROBLEMS" != 0 ]; then
        sleep 1; cp "$LOG" "$HOME/Desktop/$APP_NAME install log.txt" 2>/dev/null &&
            printf '\n==> Something went wrong. The full log is on your Desktop: "%s install log.txt"\n' "$APP_NAME"
    fi
}
trap on_exit EXIT
die() { printf 'install.sh: %s\n' "$*" >&2; exit 1; }
confirm() {  # confirm "question": 0 = yes. No terminal and no --yes = no.
    [ "$YES" = 1 ] && return 0
    local a=''
    ( : </dev/tty ) 2>/dev/null || return 1  # /dev/tty, not stdin: `curl ... | bash` uses stdin
    read -r -p "$1 [Y/n] " a </dev/tty || return 1
    case "$a" in ''|y|Y|yes|Yes) return 0 ;; *) return 1 ;; esac
}
sha256() { shasum -a 256 "$1" | awk '{print $1}'; }
fetch_verified() {  # fetch_verified name url sha [curl args...] -> prints the verified file's path
    local name="$1" url="$2" sha="$3"; shift 3
    local f="$DOWNLOADS/$name" fetched=0 got
    if [ ! -f "$f" ]; then
        [ "$OFFLINE" = 1 ] && die "--offline: $name is not in $DOWNLOADS"
        say "downloading $url" >&2
        curl -fsSL --proto '=https' --retry 3 "$@" -o "$f.part" "$url" || die "download failed: $url"
        mv -f "$f.part" "$f"
        fetched=1
    fi
    got="$(sha256 "$f")"
    if [ "$got" != "$sha" ]; then
        [ "$fetched" = 1 ] && rm -f "$f"
        die "SHA-256 mismatch for $name (got $got, pinned $sha). Nothing was installed."
    fi
    printf '%s\n' "$f"
}
find_python() {  # prints a Python 3.12-3.14 (the pinned wheels exist for those), preferring 3.13
    local c v
    for c in python3.13 /opt/homebrew/bin/python3.13 /usr/local/bin/python3.13 \
             /Library/Frameworks/Python.framework/Versions/3.13/bin/python3.13 \
             python3.12 python3.14 python3; do
        c="$(command -v "$c" 2>/dev/null)" || continue
        # /usr/bin/python3 is Apple's 3.9 stub; without the Command Line Tools it opens an install dialog
        [ "$c" = /usr/bin/python3 ] && continue
        v="$("$c" -c 'import sys; print(sys.executable if (3, 12) <= sys.version_info[:2] <= (3, 14) else "")' 2>/dev/null)" || continue
        [ -n "$v" ] && { printf '%s\n' "$v"; return 0; }
    done
    return 1
}
brew_exe() { command -v brew 2>/dev/null || { [ -x /opt/homebrew/bin/brew ] && echo /opt/homebrew/bin/brew; } || true; }

# 1. This Mac (HANDBY_UNAME lets the Windows test run the refusal path)
[ "${HANDBY_UNAME:-$(uname -s)}" = Darwin ] || die "this installer is for macOS; on Windows use install.ps1"
# hw.optional.arm64 is 1 on Apple Silicon even under Rosetta (where uname -m says x86_64)
[ "$(sysctl -n hw.optional.arm64 2>/dev/null || echo 0)" = 1 ] ||
    die "$APP_NAME needs a Mac with Apple Silicon (M1 or newer); the pinned onnxruntime/cryptography/livekit-server have no Intel macOS build"
MACOS="$(sw_vers -productVersion)"
[ "${MACOS%%.*}" -ge 15 ] || die "$APP_NAME needs macOS 15 (Sequoia) or newer; this Mac has $MACOS"
say "macOS $MACOS, Apple Silicon"

# 2. Python
mkdir -p "$DOWNLOADS"
PY="$(find_python || true)"
if [ -z "$PY" ]; then
    [ "$OFFLINE" = 1 ] && die "Python 3.12-3.14 not found, and --offline cannot install it"
    BREW="$(brew_exe)"
    if [ -n "$BREW" ]; then
        if confirm "Python 3.13 not found. Install it with Homebrew (brew install python@3.13)?"; then
            "$BREW" install python@3.13
        else
            die "Python is needed: install Python 3.13 from python.org, then run this again"
        fi
    else
        if confirm "Python 3.13 not found. Download python.org's installer (SHA-256 checked) and install it (asks for your password)?"; then
            PKG="$(fetch_verified "$PY_PKG_NAME" "$PY_PKG_URL" "$PY_PKG_SHA")"
            sudo installer -pkg "$PKG" -target /
        else
            die "Python is needed: install Python 3.13 from python.org, then run this again"
        fi
        # python.org's Python has no CA certificates until this runs (else HTTPS to Deepgram fails)
        CERTS="/Applications/Python 3.13/Install Certificates.command"
        if ! { [ -f "$CERTS" ] && /bin/sh "$CERTS"; }; then
            say "could not run '$CERTS': run it yourself, then '$APP_SLUG doctor'"
        fi
    fi
    PY="$(find_python || true)"
    [ -n "$PY" ] || die "Python installed but not found: open a new Terminal and run this again"
fi
say "Python: $PY"

# 3. Program source + every download, all verified before anything is installed
HERE="$(cd "$(dirname "$0")" && pwd)"
if [ -z "$SOURCE" ]; then
    if [ -f "$HERE/relay/main.py" ]; then
        SOURCE="$HERE"
    elif [ "$OFFLINE" = 1 ] || [ -z "$RELEASE_URL" ]; then
        die "No program files: download the $APP_NAME release zip, extract it, and run install.sh from that folder"
    else
        ZIP="$(fetch_verified "$APP_SLUG-release.zip" "$RELEASE_URL" "$RELEASE_SHA256")"
        X="$(mktemp -d)"
        unzip -q "$ZIP" -d "$X"
        SOURCE="$(dirname "$(find "$X" -maxdepth 3 -path '*/relay/main.py' | head -1)")"
        SOURCE="$(dirname "$SOURCE")"
        [ -f "$SOURCE/relay/main.py" ] || die "release zip has no relay/main.py"
    fi
fi
LK_FILE="$(fetch_verified "$LK_NAME" "$LK_URL" "$LK_SHA" -H 'Authorization: Bearer QQ==')"
MODEL_FILE="$(fetch_verified "$MODEL_NAME" "$KOKORO_URL/$MODEL_NAME" "$MODEL_SHA")"
VOICES_FILE="$(fetch_verified "$VOICES_NAME" "$KOKORO_URL/$VOICES_NAME" "$VOICES_SHA")"
say 'downloads verified (SHA-256)'

# 4. Program + venv
mkdir -p "$PREFIX"
if [ "$(cd "$SOURCE" && pwd -P)" != "$(cd "$PREFIX" && pwd -P)" ]; then
    for d in relay bin templates; do
        mkdir -p "$PREFIX/$d"
        rsync -a --exclude __pycache__ --exclude 'livekit-server*' "$SOURCE/$d/" "$PREFIX/$d/"
    done
    for f in requirements.txt LICENSE README.md install.sh; do
        [ -f "$SOURCE/$f" ] && cp -f "$SOURCE/$f" "$PREFIX/$f"
    done
    if [ -d "$SOURCE/requirements-lock" ]; then mkdir -p "$PREFIX/requirements-lock" && cp -f "$SOURCE/requirements-lock/"*.txt "$PREFIX/requirements-lock/"; fi
fi
VPY="$PREFIX/.venv/bin/python"
[ -x "$VPY" ] || { say 'creating .venv'; "$PY" -m venv "$PREFIX/.venv"; }
PIP_ARGS=(-m pip install --disable-pip-version-check -q -r "$PREFIX/requirements.txt")
# O-0138 S12 (UNTESTED ON MAC): every package checked against the hash pinned in requirements-lock (Apple silicon)
LOCK="$PREFIX/requirements-lock/macos_arm64.txt"
PYVER="$("$VPY" -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
if [ -f "$LOCK" ] && [ "$(uname -m)" = arm64 ] && [ "$PYVER" = 3.13 ]; then
    PIP_ARGS=(-m pip install --disable-pip-version-check -q --require-hashes --only-binary=:all: -r "$LOCK")
    say 'Python packages: each one checked against its pinned SHA-256'
else
    say "no hash lock for this Mac / Python $PYVER: installing the pinned versions without hash checks"
fi
[ "$OFFLINE" = 1 ] && PIP_ARGS+=(--no-index --find-links "$DOWNLOADS/wheels")
say 'installing Python packages'
"$VPY" "${PIP_ARGS[@]}"

STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
tar -xzf "$LK_FILE" -C "$STAGE"
LK_BIN="$STAGE/livekit/1.13.11/bin/livekit-server"
[ -f "$LK_BIN" ] || die "the livekit bottle has no livekit-server"
# skip an identical file: replacing a running binary is fine on macOS, but keep re-runs quiet
cmp -s "$LK_BIN" "$PREFIX/bin/livekit-server" 2>/dev/null || install -m 755 "$LK_BIN" "$PREFIX/bin/livekit-server"
mkdir -p "$HOME_DIR/models"
cmp -s "$MODEL_FILE" "$HOME_DIR/models/$MODEL_NAME" 2>/dev/null || cp -f "$MODEL_FILE" "$HOME_DIR/models/$MODEL_NAME"
cmp -s "$VOICES_FILE" "$HOME_DIR/models/$VOICES_NAME" 2>/dev/null || cp -f "$VOICES_FILE" "$HOME_DIR/models/$VOICES_NAME"

# 4b. an AI agent, signed in (O-0135; UNTESTED ON MAC): several installed -> pick one; one -> that one; none -> asks
#     "Claude or ChatGPT (Codex)?" (--agent claude|codex answers; Enter = Claude) and installs it with its vendor's
#     method (Codex: npm, Node.js via Homebrew first if missing), then its browser sign-in when someone is at a
#     terminal. With no terminal (the pkg) the setup page's "Sign in" button does it. Not fatal.
CLI="$PREFIX/bin/$APP_SLUG.py"
if [ "$OFFLINE" = 1 ]; then
    say "offline: skipping the AI agent check"
else
    SA_ARGS=(setup-agent --home "$HOME_DIR")
    [ "$YES" = 1 ] && SA_ARGS+=(--yes)
    [ -n "$AGENT" ] && SA_ARGS+=(--agent "$AGENT")
    "$VPY" "$CLI" "${SA_ARGS[@]}" || say "the AI agent step is not finished; the setup page shows what is left"
    export PATH="$HOME/.local/bin:$PATH"  # the native installer's folder: found by init, doctor and the relay
    NPM_PREFIX="$(npm prefix -g 2>/dev/null || true)"  # Codex lives in npm's global bin
    [ -n "$NPM_PREFIX" ] && export PATH="$PATH:$NPM_PREFIX/bin"
fi

# 4c. Herdr (recommended, O-0168; NOT RUN ON A MAC): only the one-line install is shown. Herdr's Mac core is a signed
#     bundle its own installer sets up, so we don't copy it. Never fails.
# >>> herdr
if [ ! -d "$HOME/Applications/Herdr.app" ] && [ ! -d /Applications/Herdr.app ] && ! command -v hc >/dev/null 2>&1; then
    say 'Recommended: Herdr, a desktop app for terminals and coding agents that keep running (it updates itself).'
    say '  To install it, paste this in Terminal:  curl -fsSL https://releases.herdr.dev/app/install.sh | sh'
fi
# <<< herdr

# 5. init (BV_HOME so doctor and the shims use this home; a stray BV_CONFIG would point elsewhere)
export BV_HOME="$HOME_DIR"
unset BV_CONFIG
CLI_ARGS=(init --home "$HOME_DIR")
[ "$NO_PATH" = 1 ] || CLI_ARGS+=(--add-to-path)
"$VPY" "$CLI" "${CLI_ARGS[@]}" ${INIT_ARGS[@]+"${INIT_ARGS[@]}"}
# 5b. Deepgram is optional: without a key, speech-to-text runs on this computer (local Whisper, step 5c).
# No browser sign-in here any more (it was the step that hung or failed): a key can be pasted on the setup page.
# 5c. the local speech-to-text model (Whisper small), so the first use isn't a long wait
if [ "$OFFLINE" = 0 ]; then
    say 'downloading the voice model for speech-to-text (about 460 MB, once; a few minutes)'
    "$VPY" -c 'import sys; sys.path.insert(0, sys.argv[1]); from pathlib import Path; from relay.local_stt import LocalSTT; LocalSTT(Path(sys.argv[2]).joinpath(sys.argv[3]))._load()' "$PREFIX" "$HOME_DIR" models ||
        problem 'could not download the voice model now; it downloads the first time you talk'
fi
CFG_FILE="$HOME_DIR/config.json"
MODE="$("$VPY" -c 'import json, sys; print(json.load(open(sys.argv[1]))["network"]["mode"])' "$CFG_FILE")"

# 6. firewall (LAN only; the macOS Application Firewall is per app, and off by default)
if [ "$MODE" = lan ]; then say "LAN mode is for a trusted home network only: on shared Wi-Fi, use Tailscale"; fi
if [ "$MODE" = lan ] && [ "$NO_FIREWALL" = 0 ]; then
    FW="$PREFIX/relay/firewall.py"
    if /usr/libexec/ApplicationFirewall/socketfilterfw --getglobalstate 2>/dev/null | grep -qi 'enabled'; then
        if confirm "LAN mode: allow livekit-server and Python through the macOS Firewall (asks for your password)?"; then
            sudo "$VPY" "$FW" add "$CFG_FILE"
            say 'firewall: allowed'
        else
            say 'skipped the firewall: macOS will ask "accept incoming connections?" the first time; click Allow'
        fi
    else
        say 'macOS Firewall is off: nothing to allow'
    fi
fi

# 6b. P6: the safety helper (another OS user that holds the phone keys, approvals and Stop) comes only with the .pkg
#     (it needs root once). Run on its own, this installer leaves Handby in "not isolated" mode and says so.
if [ "$SOURCE" != "/Library/Application Support/$APP_NAME/installer" ] && [ ! -f /Library/LaunchDaemons/local.$APP_SLUG.helper.plist ]; then
    say "safety helper not installed (install.sh alone can't): the agent could undo the safety gates; use the $APP_NAME .pkg to add it"
fi

# 7. doctor (before autostart: the login item starts Handby, and doctor would call its ports busy)
if ! "$VPY" "$CLI" doctor; then say "the setup page shows what still needs fixing"; fi

# 8. autostart
if [ "$NO_AUTOSTART" = 0 ]; then
    "$VPY" -c 'import sys; sys.path.insert(0, sys.argv[1]); from relay import autostart; from relay.config import load_config; autostart.install(load_config(sys.argv[2]))' "$PREFIX" "$CFG_FILE" ||
        problem 'could not add the login item; starting it for now'
    say "$APP_NAME is starting now and at every login (log: $HOME_DIR/up.log)"
    # 9. the setup page: O-0220 its first step is "Allow computer control" (the macOS permissions, each with a
    #    live check and an Ask button), then the big QR for the iPhone camera; no terminal needed from here on
    if [ "$NO_OPEN" = 0 ]; then  # a Desktop icon that opens the control panel later
        "$VPY" -c 'import sys; sys.path.insert(0, sys.argv[1]); from relay import setup; from relay.config import load_config; print("Desktop icon:", setup.desktop_shortcut(load_config(sys.argv[2])))' "$PREFIX" "$CFG_FILE" || true
    fi
    if [ "$NO_OPEN" = 0 ] && "$VPY" "$CLI" pair --wait 90; then
        say "Done. On the page that just opened: first allow each permission under \"Allow computer control\", then scan the code with your iPhone camera. You can close this window."
        exit 0
    fi
    # O-0135: the setup page must come up even if the login item did not start it
    if [ "$NO_OPEN" = 0 ]; then
        problem "$APP_NAME did not start by itself; starting it now"
        nohup "$VPY" "$CLI" up >>"$HOME_DIR/up.log" 2>&1 &
        if "$VPY" "$CLI" pair --wait 60; then
            say "Done. On the page that just opened: first allow each permission under \"Allow computer control\", then scan the code with your iPhone camera."
            exit 0
        fi
        problem "the setup page did not come up (why: $HOME_DIR/up.log)"
        tail -20 "$HOME_DIR/up.log" 2>/dev/null || true
    fi
    say "Done. To pair your iPhone, open a new Terminal and run: $APP_SLUG pair"
else
    say "Done. Open a new Terminal, then: $APP_SLUG up   and   $APP_SLUG pair"
fi
