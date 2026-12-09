#!/data/data/com.termux/files/usr/bin/bash
# Bring Ophelia over to a new phone (made for the rooted Pixel 8 Pro).
#
# On the OLD phone first:   ophelia stop && ophelia migrate export
# Move the ophelia-move-*.tar.gz it makes into this phone's Downloads
# (Quick Share / USB), then here in Termux:
#   pkg install -y git && git clone <your Ophelia repo> ~/Ophelia
#   termux-setup-storage            # once, so Termux can read Downloads
#   bash ~/Ophelia/scripts/pixel-setup.sh [ophelia-move-....tar.gz]
#
# Installs Termux packages + Ophelia (Python 3.10-3.12, prebuilt wheels),
# restores her from the archive, sets up auto-start, and with root stops
# Android from killing her. It doesn't start her: check first, then start.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
ARCHIVE="${1:-}"

# shellcheck source=termux-pip-env.sh
source "$ROOT/scripts/termux-pip-env.sh"

echo ""
echo "=== Ophelia: moving in ==="

echo "[1/6] Termux packages..."
pkg update -y
pkg install -y python python-pip git tmux termux-api \
    clang rust binutils libffi openssl pkg-config
pkg install -y python-psutil 2>/dev/null || true

echo "[2/6] Python for Ophelia (3.10-3.12)..."
termux_fix_rust_path
termux_enable_plain_pip
termux_ensure_compatible_python
export TERMUX_PYTHON="${PYTHON:-$(termux_resolve_python)}"
echo "      using $TERMUX_PYTHON ($("$TERMUX_PYTHON" --version 2>&1))"

echo "[3/6] Ophelia + dependencies..."
termux_preinstall_native_wheels
"$TERMUX_PYTHON" -m pip install -U setuptools wheel
termux_pip_install_editable "$ROOT"

echo "[4/6] Her memories, identity and settings..."
"$TERMUX_PYTHON" -m ophelia migrate import ${ARCHIVE:+"$ARCHIVE"}

echo "[5/6] Auto-start (Termux:Boot) and wake lock..."
bash "$ROOT/scripts/termux-survival.sh" || true

echo "[6/6] Keeping Android from killing her (root)..."
if command -v su >/dev/null 2>&1; then
    "$TERMUX_PYTHON" -m ophelia migrate harden || \
        echo "      Some steps failed. Grant Termux root in Magisk, then: ophelia migrate harden"
else
    echo "      No root yet. After rooting (and granting Termux in Magisk): ophelia migrate harden"
    echo "      Without root: Settings > Developer options > Disable child process restrictions,"
    echo "      and Settings > Apps > Termux > Battery > Unrestricted."
fi

cat <<'EOF'

Done. Before starting her here:
  1. Make sure she is STOPPED on the old phone (two copies fight over Telegram).
  2. Install Tailscale on this phone and sign in (same account) if she uses
     the music remote or anything else over Tailscale.
  3. Install Termux:API and Termux:Boot from F-Droid if you haven't.
  4. Check:  ophelia check
     Phone:  ophelia phone status   (should say: shell mode auto -> root via su)
  5. Start:  ophelia start
EOF
