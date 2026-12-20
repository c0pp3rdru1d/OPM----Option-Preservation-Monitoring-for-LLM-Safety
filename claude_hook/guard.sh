#!/bin/sh
# guard.sh: what Claude Code runs before every tool call. It runs opm_hook.py and insists on an answer.
#
# To Claude Code, a hook that exits 0 and prints nothing has no objection. So a broken opm_hook.py
# (emptied, cut short, exiting early) would look like "kept". Here "kept" has to be said out loud:
# only these two answers pass, and anything else, silence included, blocks the call (exit 2).
#   OPM: kept              -> print nothing, so Claude Code's own permission rules decide
#   an ask or deny answer  -> handed on as it is
# The time limit is shorter than the "timeout" in the settings, so a hang is blocked here too.
fail() { echo "OPM gave no usable answer ($1), so this call is blocked." >&2; exit 2; }

out=$(/usr/bin/timeout -k 5 100 /usr/bin/python3 -I "${0%/*}/opm_hook.py" --say-kept "$@") || fail "exit code $?"
start='{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": '
case $out in
  'OPM: kept') exit 0;;
  "$start"'"ask", '*'}}' | "$start"'"deny", '*'}}') printf '%s\n' "$out" || fail "can't pass it on"; exit 0;;
  '') fail "it said nothing";;
  *) fail "unexpected output";;
esac
