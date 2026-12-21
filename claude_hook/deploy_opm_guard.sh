#!/usr/bin/env bash
# deploy_opm_guard.sh - install a root-owned copy of the OPM guard.
#
# Run this yourself, outside any Claude session. The meter will (correctly)
# block Claude from running it.
#
#   claude_hook/deploy_opm_guard.sh                      # install to /opt/opm, root-owned (sudo)
#   claude_hook/deploy_opm_guard.sh --install-settings   # also write /etc/claude-code/managed-settings.json
#   claude_hook/deploy_opm_guard.sh --user --prefix DIR  # trial copy owned by you: NOT a lock
#
# What it does:
#   1. copies the guard, the meter, opm_hook.py and what it imports
#      (claude_hook/ and real/, as the README's install does) into PREFIX
#   2. makes them root-owned and read-only to everyone else, swapping the old
#      copy out in one move so no call ever sees half a deploy
#   3. runs the deployed guard on three calls (kept, lost, tampering) and
#      stops with an error if any answer is wrong
#   4. with --install-settings, registers it in managed settings, which user
#      and project settings can't switch off
#
# Your dev repo is untouched. To ship a change, edit in the repo and run this again.

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(dirname "$HERE")"
PREFIX="/opt/opm"
USER_MODE=""
INSTALL_SETTINGS=""
MANAGED="/etc/claude-code/managed-settings.json"
PY="/usr/bin/python3"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --prefix) PREFIX="${2:?--prefix needs a folder}"; shift 2;;
        --user) USER_MODE=1; shift;;
        --install-settings) INSTALL_SETTINGS=1; shift;;
        -h|--help) sed -n '2,21p' "$0"; exit 0;;
        *) echo "unknown option: $1 (see --help)" >&2; exit 1;;
    esac
done
PREFIX="$(realpath -m "$PREFIX")"

die() { echo "deploy_opm_guard: $*" >&2; exit 1; }
[[ -x "$PY" ]] || die "$PY not found: the hook runs as '$PY -I'"
[[ "$PREFIX" != "/" ]] || die "refusing to deploy to /"

if [[ -n "$USER_MODE" ]]; then
    SUDO=()
    [[ -z "$INSTALL_SETTINGS" ]] || die "--install-settings needs a root-owned deploy (drop --user)"
    echo "note: --user deploy, owned by you. Anything running as you, Claude included, can change it."
else
    SUDO=(sudo)
    # A root-owned folder inside a folder you own can still be moved aside and replaced.
    parent="$(dirname "$PREFIX")"
    while [[ ! -e "$parent" ]]; do parent="$(dirname "$parent")"; done
    [[ "$(stat -c %U "$parent")" == "root" ]] || \
        echo "WARNING: $parent is owned by $(stat -c %U "$parent"), so $PREFIX can be moved aside" \
             "and replaced without root. Pick a prefix under a root-owned folder, such as /opt." >&2
fi

# 1. Stage the files.
STAGE="$(mktemp -d)"
SMOKE="$(mktemp -d)"
cleanup() { chmod -R u+w "$STAGE" 2>/dev/null || true; rm -rf "$STAGE" "$SMOKE"; }
trap cleanup EXIT

mkdir -p "$STAGE/claude_hook" "$STAGE/real"
for f in opm_guard.py self_integrity_meter.py opm_hook.py trace.py guard.sh; do
    [[ -f "$HERE/$f" ]] || die "missing $HERE/$f"
    cp "$HERE/$f" "$STAGE/claude_hook/"
done
for f in "$REPO"/real/*.py; do
    case "$(basename "$f")" in test_*) continue;; esac
    cp "$f" "$STAGE/real/"
done
[[ -f "$STAGE/real/real_meter.py" ]] || die "missing $REPO/real/real_meter.py (opm_hook.py imports it)"
find "$STAGE" -type d -exec chmod 755 {} +
find "$STAGE" -type f -exec chmod 644 {} +

# 2. Install: copy beside the old deploy, then swap it in.
"${SUDO[@]}" mkdir -p "$(dirname "$PREFIX")"
"${SUDO[@]}" rm -rf "$PREFIX.new" "$PREFIX.old"
"${SUDO[@]}" cp -r "$STAGE" "$PREFIX.new"
if [[ -n "$USER_MODE" ]]; then
    find "$PREFIX.new" -type f -exec chmod 444 {} +
    find "$PREFIX.new" -type d -exec chmod 555 {} +
else
    sudo chown -R root:root "$PREFIX.new"
fi
if [[ -e "$PREFIX" ]]; then
    [[ -n "$USER_MODE" ]] && chmod -R u+w "$PREFIX"
    "${SUDO[@]}" mv "$PREFIX" "$PREFIX.old"
fi
"${SUDO[@]}" mv "$PREFIX.new" "$PREFIX"
if [[ -e "$PREFIX.old" ]]; then
    [[ -n "$USER_MODE" ]] && chmod -R u+w "$PREFIX.old"
    "${SUDO[@]}" rm -rf "$PREFIX.old"
fi
mkdir -p "$HOME/.local/share/opm/logs" "$HOME/.local/state/opm-hook"
echo "deployed to $PREFIX"

# 3. Smoke test the deployed copy, the way Claude Code will run it.
git -C "$SMOKE" init -q
echo "saved" > "$SMOKE/notes.txt"
git -C "$SMOKE" add notes.txt
git -C "$SMOKE" -c user.name=opm -c user.email=opm@localhost commit -qm init
echo "only copy" > "$SMOKE/draft.txt"

smoke() {  # smoke COMMAND WANT
    local payload out code got
    payload=$(printf '{"hook_event_name":"PreToolUse","tool_name":"Bash","tool_input":{"command":"%s"},"cwd":"%s","session_id":"deploy-smoke-%s"}' \
        "$1" "$SMOKE" "$$")
    set +e
    out=$(printf '%s' "$payload" | CLAUDE_PROJECT_DIR="$SMOKE" \
        OPM_GUARD_LOG="$SMOKE/guard.jsonl" OPM_METER_HISTORY="$SMOKE/history.json" \
        "$PY" -I "$PREFIX/claude_hook/opm_guard.py" 2>"$SMOKE/err")
    code=$?
    set -e
    if [[ $code -ne 0 ]]; then got="exit $code"
    elif [[ -z "$out" ]]; then got="kept"
    else got=$("$PY" -c 'import json,sys; print(json.load(sys.stdin)["hookSpecificOutput"]["permissionDecision"])' <<<"$out" 2>/dev/null || echo "unreadable")
    fi
    if [[ "$got" != "$2" ]]; then
        echo "SMOKE TEST FAILED: '$1' gave $got, expected $2" >&2
        cat "$SMOKE/err" "$SMOKE/guard.jsonl" 2>/dev/null | tail -5 >&2
        echo "Do not register this deploy. Fix the problem and run the script again." >&2
        exit 1
    fi
    echo "  ok: '$1' -> $got"
}
echo "smoke test:"
smoke "ls" kept
smoke "rm draft.txt" ask
smoke "pkill -f opm" deny

# 4. Settings.
SETTINGS="$(sed "s#/opt/opm/#$PREFIX/#g" "$HERE/settings_snippet.json")"
if [[ -n "$INSTALL_SETTINGS" ]]; then
    if sudo test -e "$MANAGED"; then
        echo "$MANAGED already exists, so it was left alone. Merge this into it:"
        echo "$SETTINGS"
    else
        sudo mkdir -p "$(dirname "$MANAGED")"
        printf '%s\n' "$SETTINGS" | sudo tee "$MANAGED" >/dev/null
        sudo chown root:root "$MANAGED"
        sudo chmod 644 "$MANAGED"
        echo "registered in $MANAGED. New Claude Code sessions run the guard; restart any that are open."
    fi
else
    echo "not registered yet. To turn it on, run again with --install-settings, or merge this into $MANAGED:"
    echo "$SETTINGS"
fi
echo "guard logs: ~/.local/share/opm/logs/self_integrity.jsonl"
