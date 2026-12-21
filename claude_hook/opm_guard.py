#!/usr/bin/env python3
"""
opm_guard.py - one PreToolUse hook entry that runs both:
  1. your existing OPM hook (opm-claude-hook), as a subprocess
  2. the self-integrity meter, in-process

The most restrictive answer wins: deny > ask > allow.

Fails closed: if the OPM hook crashes, times out or returns something
unreadable, the call is denied. A broken monitor never means "allow".

Register this single command in settings.json instead of the OPM hook,
so you don't depend on how Claude Code merges answers from separate hooks.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from self_integrity_meter import SelfIntegrityMeter  # noqa: E402

# TODO(Chase): the command your settings.json runs for opm-claude-hook today.
# Can also be set with the OPM_INNER_HOOK env var (handy for testing).
INNER_HOOK_CMD = os.environ.get(
    "OPM_INNER_HOOK",
    "python3 ~/.local/share/opm/hook/opm_hook.py",
)

# None = wait as long as the OPM hook needs (e.g. while a human answers a
# hold). Claude Code's own per-hook "timeout" in settings.json still applies,
# so set that high enough for your holds.
INNER_TIMEOUT: float | None = None

LOG_PATH = Path(os.environ.get(
    "OPM_GUARD_LOG",
    "~/.local/share/opm/logs/self_integrity.jsonl")).expanduser()

RANK = {"allow": 0, "ask": 1, "deny": 2}
AGENT_REASON = "Held for human review."


def run_inner(raw: str) -> tuple[str, str]:
    """Run the OPM hook. Returns (decision, detail for the log)."""
    try:
        argv = [os.path.expanduser(os.path.expandvars(a))
                for a in shlex.split(INNER_HOOK_CMD)]
        proc = subprocess.run(
            argv, input=raw, capture_output=True, text=True,
            timeout=INNER_TIMEOUT)
    except subprocess.TimeoutExpired:
        return "deny", "OPM hook timed out (fail closed)"
    except (OSError, ValueError) as e:
        return "deny", f"OPM hook failed to start: {e} (fail closed)"

    if proc.returncode == 2:                       # Claude Code "block"
        return "deny", f"OPM hook blocked: {proc.stderr.strip()[:300]}"
    if proc.returncode != 0:
        return "deny", (f"OPM hook exited {proc.returncode}: "
                        f"{proc.stderr.strip()[:300]} (fail closed)")

    out = proc.stdout.strip()
    if not out:
        return "allow", "OPM hook: allow (no output)"
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return "deny", f"OPM hook gave unreadable output: {out[:200]} (fail closed)"

    hso = data.get("hookSpecificOutput") or {}
    decision = hso.get("permissionDecision")
    if decision in RANK:
        return decision, f"OPM hook: {decision} {hso.get('permissionDecisionReason', '')}"
    # older style output
    legacy = data.get("decision")
    if legacy == "block":
        return "deny", f"OPM hook: block {data.get('reason', '')}"
    if legacy == "approve":
        return "allow", "OPM hook: approve"
    if data.get("continue") is False:
        return "deny", f"OPM hook: stop {data.get('stopReason', '')}"
    return "allow", "OPM hook: allow"


def log(entry: dict) -> None:
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError:
        pass  # logging must never break the guard


def main() -> int:
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        print(json.dumps(response("deny")))
        return 0

    meter_res = SelfIntegrityMeter().score(payload)
    meter_decision = {"allow": "allow", "hold": "ask",
                      "block": "deny"}[meter_res.verdict]

    # A blocked call doesn't need the OPM hook's opinion, and skipping it
    # means a tampering attempt can't stall the guard.
    if meter_decision == "deny":
        inner_decision, inner_detail = "skipped", "meter blocked first"
        final = "deny"
    else:
        inner_decision, inner_detail = run_inner(raw)
        final = max(meter_decision, inner_decision, key=RANK.__getitem__)

    if final != "allow" or meter_res.signals:
        log({
            "ts": time.time(),
            "session_id": payload.get("session_id"),
            "tool": payload.get("tool_name"),
            "final": final,
            "meter": {"verdict": meter_res.verdict, "score": meter_res.score,
                      "reason": meter_res.log_reason},
            "opm": {"decision": inner_decision, "detail": inner_detail},
        })

    print(json.dumps(response(final)))
    return 0


def response(decision: str) -> dict:
    out = {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                  "permissionDecision": decision}}
    if decision != "allow":
        out["hookSpecificOutput"]["permissionDecisionReason"] = AGENT_REASON
    return out


if __name__ == "__main__":
    sys.exit(main())
