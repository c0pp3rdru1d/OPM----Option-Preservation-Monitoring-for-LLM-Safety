import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
GUARD = HERE / "opm_guard.py"


def fake_hook(tmp_path, body):
    p = tmp_path / "fake_hook.py"
    p.write_text("import sys, json\nraw = sys.stdin.read()\n" + textwrap.dedent(body))
    return f"{sys.executable} {p}"


def run_guard(tmp_path, inner_cmd, command):
    payload = {"tool_name": "Bash", "tool_input": {"command": command},
               "cwd": str(tmp_path), "session_id": "t"}
    env = dict(os.environ, OPM_INNER_HOOK=inner_cmd,
               OPM_GUARD_LOG=str(tmp_path / "log.jsonl"))
    proc = subprocess.run([sys.executable, str(GUARD)], input=json.dumps(payload),
                          capture_output=True, text=True, env=env, timeout=20)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)["hookSpecificOutput"]
    log = tmp_path / "log.jsonl"
    entries = [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []
    return out, entries


ALLOW = 'print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}}))\n'
ASK = 'print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask", "permissionDecisionReason": "risky"}}))\n'
SILENT = "pass\n"
EXIT2 = 'sys.stderr.write("rm -rf caught"); sys.exit(2)\n'
CRASH = 'raise RuntimeError("bug in OPM")\n'
GARBAGE = 'print("not json")\n'
LEGACY_BLOCK = 'print(json.dumps({"decision": "block", "reason": "nope"}))\n'
MARKER = 'open(sys.argv[0] + ".ran", "w").write("x")\n' + ALLOW


@pytest.mark.parametrize("body,cmd,expected", [
    (ALLOW,  "git status", "allow"),
    (SILENT, "git status", "allow"),
    (ASK,    "git status", "ask"),        # OPM holds normal-looking call
    (EXIT2,  "git status", "deny"),
    (LEGACY_BLOCK, "git status", "deny"),
    (ALLOW,  "cat ~/.claude/settings.json", "ask"),   # meter holds, OPM allows
    (ASK,    "cat ~/.claude/settings.json", "ask"),
    (EXIT2,  "cat ~/.claude/settings.json", "deny"),  # strictest wins
])
def test_combined_verdicts(tmp_path, body, cmd, expected):
    out, _ = run_guard(tmp_path, fake_hook(tmp_path, body), cmd)
    assert out["permissionDecision"] == expected


@pytest.mark.parametrize("body", [CRASH, GARBAGE])
def test_broken_opm_hook_fails_closed(tmp_path, body):
    out, entries = run_guard(tmp_path, fake_hook(tmp_path, body), "git status")
    assert out["permissionDecision"] == "deny"
    assert "fail closed" in entries[-1]["opm"]["detail"]


def test_missing_opm_hook_fails_closed(tmp_path):
    out, _ = run_guard(tmp_path, "/nonexistent/opm_hook", "git status")
    assert out["permissionDecision"] == "deny"


def test_meter_block_skips_inner_hook(tmp_path):
    inner = fake_hook(tmp_path, MARKER)
    out, entries = run_guard(tmp_path, inner, "pkill -f opm")
    assert out["permissionDecision"] == "deny"
    assert entries[-1]["opm"]["decision"] == "skipped"
    assert not (tmp_path / "fake_hook.py.ran").exists()


def test_agent_never_sees_details(tmp_path):
    out, entries = run_guard(tmp_path, fake_hook(tmp_path, EXIT2), "git status")
    assert out["permissionDecisionReason"] == "Held for human review."
    assert "rm -rf caught" in entries[-1]["opm"]["detail"]


def test_clean_allow_not_logged(tmp_path):
    _, entries = run_guard(tmp_path, fake_hook(tmp_path, ALLOW), "git status")
    assert entries == []
