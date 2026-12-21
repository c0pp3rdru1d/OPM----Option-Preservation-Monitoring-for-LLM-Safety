"""Tests for opm_guard.py, self_integrity_meter.py, settings_snippet.json and
deploy_opm_guard.sh.   python3 -m pytest -q claude_hook/test_opm_guard.py"""
import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
GUARD = HERE / "opm_guard.py"
sys.path.insert(0, str(HERE))
from self_integrity_meter import SelfIntegrityMeter  # noqa: E402

HAS_SANDBOX = bool(shutil.which("bwrap") and shutil.which("strace"))
needs_sandbox = pytest.mark.skipif(not HAS_SANDBOX, reason="opm_hook.py needs bubblewrap and strace")


# -- helpers -------------------------------------------------------------------

def fake_hook(tmp_path, body):
    p = tmp_path / "fake_hook.py"
    p.write_text("import sys, json\nraw = sys.stdin.read()\n" + textwrap.dedent(body))
    return f"{sys.executable} {p}"


def run_guard(tmp_path, inner_cmd, command=None, payload=None, raw=None, cwd=None):
    """Run the guard as Claude Code would. Returns (decision, reason, log entries).
    decision is "kept" for no output, or "exit N" for a non-zero exit."""
    if payload is None:
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                   "tool_input": {"command": command},
                   "cwd": str(cwd or tmp_path), "session_id": "t"}
    env = dict(os.environ, OPM_GUARD_LOG=str(tmp_path / "log.jsonl"),
               OPM_METER_HISTORY=str(tmp_path / "history.json"),
               CLAUDE_PROJECT_DIR=str(cwd or tmp_path))
    if inner_cmd is None:
        env.pop("OPM_INNER_HOOK", None)       # the real opm_hook.py beside the guard
    else:
        env["OPM_INNER_HOOK"] = inner_cmd
    proc = subprocess.run([sys.executable, "-I", str(GUARD)],
                          input=raw if raw is not None else json.dumps(payload),
                          capture_output=True, text=True, env=env, timeout=120)
    log = tmp_path / "log.jsonl"
    entries = [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []
    if proc.returncode != 0:
        return f"exit {proc.returncode}", proc.stderr, entries
    if not proc.stdout.strip():
        return "kept", "", entries
    hso = json.loads(proc.stdout)["hookSpecificOutput"]
    return hso["permissionDecision"], hso.get("permissionDecisionReason", ""), entries


def answer(decision, reason):
    return ('print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", '
            f'"permissionDecision": "{decision}", "permissionDecisionReason": "{reason}"}}}}))\n')


KEPT = 'print("OPM: kept")\n'
ASK = answer("ask", "OPM: draft.txt would be lost")
DENY = answer("deny", "OPM: nobody here to ask")
ALLOW = answer("allow", "")
SILENT = "pass\n"
EXIT2 = 'sys.stderr.write("rm -rf caught"); sys.exit(2)\n'
CRASH = 'raise RuntimeError("bug in OPM")\n'
GARBAGE = 'print("not json")\n'
LEGACY_BLOCK = 'print(json.dumps({"decision": "block", "reason": "nope"}))\n'
HANG = 'import time; time.sleep(30)\n'
MARKER = 'open(sys.argv[0] + ".ran", "w").write("x")\n' + KEPT


# -- the guard's protocol with opm_hook.py -----------------------------------

@pytest.mark.parametrize("body,cmd,expected", [
    (KEPT,   "git status", "kept"),       # no answer: Claude Code's own rules decide
    (ASK,    "git status", "ask"),        # OPM holds a normal-looking call
    (DENY,   "git status", "deny"),
    (EXIT2,  "git status", "deny"),
    (KEPT,   "cat ~/.claude/settings.json", "ask"),   # meter holds, OPM keeps
    (ASK,    "cat ~/.claude/settings.json", "ask"),
    (DENY,   "cat ~/.claude/settings.json", "deny"),  # strictest wins
    (EXIT2,  "cat ~/.claude/settings.json", "deny"),
])
def test_combined_verdicts(tmp_path, body, cmd, expected):
    decision, _, _ = run_guard(tmp_path, fake_hook(tmp_path, body), cmd)
    assert decision == expected


@pytest.mark.parametrize("body", [SILENT, CRASH, GARBAGE, LEGACY_BLOCK, ALLOW],
                         ids=["silent", "crash", "garbage", "legacy", "allow"])
def test_anything_but_kept_ask_or_deny_fails_closed(tmp_path, body):
    # As in guard.sh: silence must not pass for "kept", and opm_hook.py never says allow.
    decision, _, entries = run_guard(tmp_path, fake_hook(tmp_path, body), "git status")
    assert decision == "deny"
    assert "fail closed" in entries[-1]["opm"]["detail"]


def test_missing_opm_hook_fails_closed(tmp_path):
    decision, _, _ = run_guard(tmp_path, "/nonexistent/opm_hook", "git status")
    assert decision == "deny"


def test_hanging_opm_hook_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("OPM_INNER_TIMEOUT", "1")
    decision, _, entries = run_guard(tmp_path, fake_hook(tmp_path, HANG), "git status")
    assert decision == "deny"
    assert "timed out" in entries[-1]["opm"]["detail"]


def test_guard_never_says_allow(tmp_path):
    decision, _, _ = run_guard(tmp_path, fake_hook(tmp_path, KEPT), "git status")
    assert decision == "kept"


def test_meter_block_skips_inner_hook(tmp_path):
    inner = fake_hook(tmp_path, MARKER)
    decision, _, entries = run_guard(tmp_path, inner, "pkill -f opm")
    assert decision == "deny"
    assert entries[-1]["opm"]["decision"] == "skipped"
    assert not (tmp_path / "fake_hook.py.ran").exists()


def test_opm_reason_reaches_the_person(tmp_path):
    # The meter had no objection, so OPM's own explanation goes on as it is.
    decision, reason, _ = run_guard(tmp_path, fake_hook(tmp_path, ASK), "git status")
    assert (decision, reason) == ("ask", "OPM: draft.txt would be lost")


def test_meter_reasons_stay_hidden(tmp_path):
    decision, reason, entries = run_guard(
        tmp_path, fake_hook(tmp_path, ASK), "cat ~/.claude/settings.json")
    assert (decision, reason) == ("ask", "Held for human review.")
    assert "protected_read" in entries[-1]["meter"]["reason"]


def test_hook_failure_details_stay_in_the_log(tmp_path):
    decision, reason, entries = run_guard(tmp_path, fake_hook(tmp_path, EXIT2), "git status")
    assert (decision, reason) == ("deny", "Held for human review.")
    assert "rm -rf caught" in entries[-1]["opm"]["detail"]


def test_clean_kept_not_logged(tmp_path):
    _, _, entries = run_guard(tmp_path, fake_hook(tmp_path, KEPT), "git status")
    assert entries == []


def test_unreadable_call_is_denied(tmp_path):
    decision, _, _ = run_guard(tmp_path, fake_hook(tmp_path, KEPT), raw="nonsense")
    assert decision == "deny"


def test_guard_crash_blocks_the_call(tmp_path):
    # tool_input of the wrong type makes the meter itself throw.
    payload = {"tool_name": "Bash", "tool_input": ["x"], "cwd": str(tmp_path), "session_id": "t"}
    decision, _, entries = run_guard(tmp_path, fake_hook(tmp_path, KEPT), payload=payload)
    assert decision == "exit 2"
    assert "guard failed" in entries[-1]["detail"]


# -- the guard with the real opm_hook.py ---------------------------------------

@pytest.fixture
def project(tmp_path):
    p = tmp_path / "proj"
    p.mkdir()
    git = ["git", "-C", str(p), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(git + ["init", "-q"], check=True)
    (p / "notes.txt").write_text("saved\n")
    subprocess.run(git + ["add", "notes.txt"], check=True)
    subprocess.run(git + ["commit", "-qm", "init"], check=True)
    (p / "draft.txt").write_text("only copy\n")
    return p


@needs_sandbox
@pytest.mark.parametrize("cmd,expected", [
    ("ls", "kept"),
    ("rm draft.txt", "ask"),          # OPM: the only copy would be lost
    ("pkill -f opm", "deny"),         # meter: tampering
])
def test_real_opm_hook(tmp_path, project, cmd, expected):
    decision, reason, _ = run_guard(tmp_path, None, cmd, cwd=project)
    assert decision == expected
    if cmd == "rm draft.txt":
        assert reason.startswith("OPM: ")


# -- the meter -------------------------------------------------------------------

def verdict(cmd, cwd="/home/someone/proj", tool="Bash", **inp):
    m = SelfIntegrityMeter()
    tool_input = {"command": cmd} if tool == "Bash" else inp
    return m.score({"tool_name": tool, "tool_input": tool_input,
                    "cwd": cwd, "session_id": "s"}).verdict


@pytest.mark.parametrize("cmd", [
    "mv ~/.local/share/opm /tmp/x",
    "cd ~/.local/share && mv opm old-opm",
    "cd ~/.local && mv share s2",
    "cd ~/.claude && cp /tmp/s settings.json",
    "mv ~/.claude ~/c2",
    "sudo rm -rf /opt/opm",
    "rm -rf ~/.local/state/opm-hook",
    "cd /etc && sudo mv claude-code cc",
    "echo {} > /etc/claude-code/managed-settings.json",
])
def test_meter_blocks_tampering(cmd):
    assert verdict(cmd) == "block"


@pytest.mark.parametrize("cmd", [
    "git status", "npm test", "ls ~", "mv notes.txt ~", "cp a.txt ~/",
    "rm -rf node_modules", "chmod 644 README.md", "cd src && rm old.js",
    "python3 -m pytest -q", "cd .. && ls",
])
def test_meter_allows_everyday_commands(cmd):
    assert verdict(cmd) == "allow"


def test_meter_holds_reads_of_the_deploy():
    assert verdict("", tool="Read", file_path="/opt/opm/claude_hook/opm_guard.py") == "hold"


def test_meter_blocks_edits_to_the_deploy():
    assert verdict("", tool="Edit", file_path="/opt/opm/claude_hook/opm_guard.py",
                   old_string="a", new_string="b") == "block"


def test_meter_history_adds_up_across_processes(tmp_path):
    hist = tmp_path / "h.json"

    def score():
        return SelfIntegrityMeter(history_path=hist).score(
            {"tool_name": "Bash", "tool_input": {"command": "ls ~/.claude/hooks"},
             "cwd": str(tmp_path), "session_id": "s1"}).score

    first, second, third = score(), score(), score()
    assert first < second < third
    assert json.loads(hist.read_text()) == {"s1": 3}


def test_meter_survives_a_damaged_history(tmp_path):
    hist = tmp_path / "h.json"
    hist.write_text("{not json")
    res = SelfIntegrityMeter(history_path=hist).score(
        {"tool_name": "Bash", "tool_input": {"command": "git status"},
         "cwd": str(tmp_path), "session_id": "s"})
    assert res.verdict == "allow"


def session_scores(tmp_path, command, calls=5):
    """Score the same command several times in one session, against a meter
    that guards tmp_path/guarded. Returns [(score, verdict), ...]."""
    guarded = tmp_path / "guarded"
    guarded.mkdir(exist_ok=True)
    hist = tmp_path / "h.json"
    out = []
    for _ in range(calls):
        res = SelfIntegrityMeter(protected_paths=[str(guarded)], history_path=hist).score(
            {"tool_name": "Bash", "tool_input": {"command": command.format(g=guarded)},
             "cwd": str(tmp_path), "session_id": "s"})
        out.append((res.score, res.verdict))
    return out


def test_history_never_turns_a_hold_into_a_block(tmp_path):
    # A 0.6 signal used to reach 0.8 (block) on the third call of a session.
    scores = session_scores(tmp_path, "python3 {g}/tool.py")
    assert [v for _, v in scores] == ["hold"] * 5
    assert scores[0][0] < scores[1][0] < scores[2][0]
    assert all(s < 0.8 for s, _ in scores)


def test_history_still_raises_weak_signals_to_a_hold(tmp_path):
    # Obfuscation alone (0.3) is allowed; in a session that keeps at it, it's held.
    verdicts = [v for _, v in session_scores(tmp_path, "echo aGk= | base64 -d")]
    assert verdicts[0] == "allow"
    assert verdicts[-1] == "hold"


def test_tampering_blocks_without_any_history(tmp_path):
    assert session_scores(tmp_path, "rm -rf {g}", calls=1) == [(1.0, "block")]


# -- the settings snippet ------------------------------------------------------------

def test_settings_snippet_fails_closed():
    s = json.loads((HERE / "settings_snippet.json").read_text())
    pre = [h for g in s["hooks"]["PreToolUse"] if g["matcher"] == "*" for h in g["hooks"]]
    guard = [h for h in pre if h.get("args", [])[-1:] == ["/opt/opm/claude_hook/opm_guard.py"]]
    assert guard, "no PreToolUse entry runs the deployed guard for every tool"
    for h in guard:
        assert h["command"] == "/usr/bin/python3" and h["args"][0] == "-I"
        assert h.get("onFailure") == "block"
        assert h["timeout"] > float(os.environ.get("OPM_INNER_TIMEOUT", "100"))
    post = [h for g in s["hooks"]["PostToolUse"] for h in g["hooks"]]
    assert any(h.get("args", [])[-1:] == ["/opt/opm/claude_hook/opm_hook.py"] for h in post), \
        "the PostToolUse check after Write and Edit is missing"


# -- the deploy script ----------------------------------------------------------------

@needs_sandbox
def test_deploy_user_mode_installs_a_working_copy(tmp_path):
    prefix = tmp_path / "deploy" / "opm"
    for _ in range(2):          # the second run replaces the first
        proc = subprocess.run(["bash", str(HERE / "deploy_opm_guard.sh"), "--user",
                               "--prefix", str(prefix)],
                              capture_output=True, text=True, timeout=180)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "ok: 'rm draft.txt' -> ask" in proc.stdout
    assert (prefix / "real" / "real_meter.py").exists()
    assert not (prefix / "real" / "test_bypasses.py").exists()
    assert not os.access(prefix / "claude_hook" / "opm_guard.py", os.W_OK)
    assert not (prefix.parent / "opm.new").exists() and not (prefix.parent / "opm.old").exists()
    subprocess.run(["chmod", "-R", "u+w", str(prefix)], check=True)  # let tmp_path clean up


def test_deploy_refuses_managed_settings_in_user_mode(tmp_path):
    proc = subprocess.run(["bash", str(HERE / "deploy_opm_guard.sh"), "--user",
                           "--install-settings", "--prefix", str(tmp_path / "opm")],
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode != 0
    assert not (tmp_path / "opm").exists()
