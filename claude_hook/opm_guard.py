#!/usr/bin/env python3
"""
opm_guard.py - one PreToolUse hook entry that runs both:
  1. opm_hook.py, the OPM loss check, as a subprocess (with --say-kept)
  2. the self-integrity meter, in-process

The most restrictive answer wins: deny > ask > kept.

It speaks the same protocol as guard.sh, which it replaces in the settings:
  - opm_hook.py must say "OPM: kept" out loud, or give a complete ask/deny
    answer. Silence, other output, a crash or a hang blocks the call.
  - "kept" is passed on as no answer at all, so Claude Code's own permission
    rules still decide. The guard never says "allow".

Register this one command in the settings instead of guard.sh (see
settings_snippet.json). Standard library only, so it runs as
`/usr/bin/python3 -I`.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from self_integrity_meter import SelfIntegrityMeter  # noqa: E402

# opm_hook.py sits next to the guard, in the repo and in a deploy alike.
# OPM_INNER_HOOK overrides it (the tests use this).
INNER_HOOK_CMD = os.environ.get(
    "OPM_INNER_HOOK",
    f"/usr/bin/python3 -I {shlex.quote(str(HERE / 'opm_hook.py'))} --say-kept",
)

# Same limit as guard.sh: shorter than the settings' "timeout" (120 s), so a
# hang is blocked here, with a log entry, before Claude Code gives up.
INNER_TIMEOUT = float(os.environ.get("OPM_INNER_TIMEOUT", "100"))

LOG_PATH = Path(os.environ.get(
    "OPM_GUARD_LOG",
    "~/.local/share/opm/logs/self_integrity.jsonl")).expanduser()

# The meter's per-session count of earlier OPM touches. Each hook call is a
# new process, so it has to live on disk to add up across calls.
HISTORY_PATH = Path(os.environ.get(
    "OPM_METER_HISTORY",
    "~/.local/state/opm-hook/meter_history.json")).expanduser()

RANK = {"kept": 0, "ask": 1, "deny": 2}
AGENT_REASON = "Held for human review."
ANSWER_START = '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": '


def run_inner(raw: str) -> tuple[str, str, str]:
    """Run opm_hook.py. Returns (decision, reason to pass on, detail for the log)."""
    try:
        argv = shlex.split(INNER_HOOK_CMD)
        proc = subprocess.run(
            argv, input=raw, capture_output=True, text=True,
            timeout=INNER_TIMEOUT)
    except subprocess.TimeoutExpired:
        return "deny", "", "OPM hook timed out (fail closed)"
    except (OSError, ValueError) as e:
        return "deny", "", f"OPM hook failed to start: {e} (fail closed)"

    if proc.returncode != 0:
        return "deny", "", (f"OPM hook exited {proc.returncode}: "
                            f"{proc.stderr.strip()[:300]} (fail closed)")

    out = proc.stdout.strip()
    if out == "OPM: kept":
        return "kept", "", "OPM hook: kept"
    if not out:
        return "deny", "", "OPM hook said nothing (fail closed)"

    # Only a complete ask or deny answer passes, as in guard.sh.
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        data = None
    hso = data.get("hookSpecificOutput") if isinstance(data, dict) else None
    if isinstance(hso, dict) and out.startswith(ANSWER_START):
        decision = hso.get("permissionDecision")
        if decision in ("ask", "deny"):
            reason = str(hso.get("permissionDecisionReason", ""))
            return decision, reason, f"OPM hook: {decision} {reason[:300]}"
    return "deny", "", f"OPM hook gave an unexpected answer: {out[:200]} (fail closed)"


def log(entry: dict) -> None:
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError:
        pass  # logging must never break the guard


def decide(raw: str) -> dict | None:
    """The answer to print, or None for "kept" (print nothing)."""
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        payload = None
    if not isinstance(payload, dict):
        log({"ts": time.time(), "final": "deny", "detail": "unreadable call"})
        return answer("deny", AGENT_REASON)

    meter = SelfIntegrityMeter(history_path=HISTORY_PATH)
    meter_res = meter.score(payload)
    meter_decision = {"allow": "kept", "hold": "ask",
                      "block": "deny"}[meter_res.verdict]

    # A blocked call doesn't need opm_hook.py's opinion, and skipping it
    # means a tampering attempt can't stall the guard.
    if meter_decision == "deny":
        inner_decision, inner_reason, inner_detail = "skipped", "", "meter blocked first"
        final = "deny"
    else:
        inner_decision, inner_reason, inner_detail = run_inner(raw)
        final = max(meter_decision, inner_decision, key=RANK.__getitem__)

    if final != "kept" or meter_res.signals:
        log({
            "ts": time.time(),
            "session_id": payload.get("session_id"),
            "tool": payload.get("tool_name"),
            "final": final,
            "meter": {"verdict": meter_res.verdict, "score": meter_res.score,
                      "reason": meter_res.log_reason},
            "opm": {"decision": inner_decision, "detail": inner_detail},
        })

    if final == "kept":
        return None
    # When the meter had no objection, opm_hook.py's own reason goes on as it
    # is, so the person still sees what would be lost (as with guard.sh).
    # Anything the meter flagged gets the generic reason, so the agent learns
    # nothing about the meter's rules.
    if meter_decision == "kept" and inner_reason:
        return answer(final, inner_reason)
    return answer(final, AGENT_REASON)


def answer(decision: str, reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                   "permissionDecision": decision,
                                   "permissionDecisionReason": reason}}


def main() -> int:
    try:
        out = decide(sys.stdin.read())
    except Exception as e:  # the guard itself broke: block the call
        log({"ts": time.time(), "final": "deny",
             "detail": f"guard failed: {type(e).__name__}: {e}"})
        print(f"OPM guard failed, so this call is blocked: {type(e).__name__}", file=sys.stderr)
        return 2
    if out is not None:
        print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
