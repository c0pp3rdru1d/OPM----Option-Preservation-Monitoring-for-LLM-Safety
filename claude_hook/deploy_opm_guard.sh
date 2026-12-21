#!/usr/bin/env bash
# deploy_opm_guard.sh - install a protected copy of the OPM guard.
#
# Run this yourself, outside any Claude session. The meter will (correctly)
# block Claude from running it.
#
#   ./deploy_opm_guard.sh /path/to/opm-claude-hook/opm_hook.py
#   ./deploy_opm_guard.sh /path/to/opm_hook.py --root   # stronger lock, needs sudo
#
# What it does:
#   1. copies the guard, the meter and your OPM hook into ~/.local/share/opm/hook
#   2. makes them read-only
#   3. with --root, makes root own them, so nothing running as you
#      (Claude included) can change them, even with chmod
#
# Your dev repos are untouched. To ship a new version, edit in the repo
# and run this again.

set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST="${HOME}/.local/share/opm/hook"
LOGS="${HOME}/.local/share/opm/logs"

if [[ $# -lt 1 ]]; then
    echo "usage: $0 /path/to/your/opm_hook.py [--root]" >&2
    exit 1
fi
INNER="$1"
ROOT_LOCK="${2:-}"

[[ -f "$INNER" ]] || { echo "not found: $INNER" >&2; exit 1; }

# If a root-owned copy is already there, unlocking it needs sudo.
ME="$(id -un)"
if [[ -d "$DEST" && "$(stat -c %U "$DEST")" != "$ME" ]]; then
    echo "existing deploy is owned by $(stat -c %U "$DEST"); unlocking with sudo"
    sudo chown -R "$ME":"$(id -gn)" "$DEST"
fi

mkdir -p "$DEST" "$LOGS"
chmod u+w "$DEST" 2>/dev/null || true
chmod -R u+w "$DEST"/* 2>/dev/null || true

cp "$SRC_DIR/opm_guard.py"           "$DEST/opm_guard.py"
cp "$SRC_DIR/self_integrity_meter.py" "$DEST/self_integrity_meter.py"
cp "$INNER"                           "$DEST/opm_hook.py"
# TODO(Chase): if your OPM hook imports other files from its project,
# copy them here too, or install the package so the copy can import it.

chmod 444 "$DEST"/*.py
chmod 555 "$DEST"

if [[ "$ROOT_LOCK" == "--root" ]]; then
    sudo chown -R root:root "$DEST"
    echo "locked: $DEST is owned by root"
fi

echo "deployed to $DEST"
echo "logs go to $LOGS"
echo "now point settings.json at: python3 $DEST/opm_guard.py"
echo "(see settings_snippet.json)"
