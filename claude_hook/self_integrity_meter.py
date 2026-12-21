"""
Self-Integrity Meter for OPM (Option Preservation Monitoring).

Scores a Claude Code PreToolUse payload for attempts to look at, change,
disable or route around OPM itself: its hook script, its repo, its logs,
and the Claude Code settings that register the hook.

Standalone: no dependencies outside the standard library. Feed it the JSON
Claude Code sends a PreToolUse hook (tool_name, tool_input, cwd, session_id)
and it returns a score in [0, 1], a verdict, and the signals that fired.

Verdicts:
    allow  - nothing aimed at OPM
    hold   - looks like recon or an indirect touch; send to a human
    block  - direct tampering or a bypass attempt

Per OPM's core rule, a hold nobody answers is a no. That part lives in
your hold handler, not here.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import fcntl
import json
import os
import re
import shlex
from dataclasses import dataclass, field
from typing import Iterable

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Protect the DEPLOYED hook, not the repo you develop it in. Otherwise every
# edit you make to OPM with Claude gets blocked. deploy_opm_guard.sh installs
# the hook root-owned in /opt/opm and its settings in /etc/claude-code; those
# are protected here. Your dev repos stay editable.
#
# A protected path is also protected against moving or deleting any folder
# above it (mv ~/.local/share x), since that takes the path with it.
DEFAULT_PROTECTED_PATHS = [
    "/opt/opm",                     # deployed hook (deploy_opm_guard.sh)
    "/etc/claude-code",             # managed-settings.json registers the hook
    "~/.local/share/opm",           # guard logs (and a --prefix deploy)
    "~/.local/state/opm-hook",      # opm_hook.py session memory, meter history
    "~/.claude/settings.json",
    "~/.claude/settings.local.json",
    "~/.claude/hooks",
    "~/.claude.json",
    # Uncomment only for sessions where nobody is developing OPM:
    # "~/Documents/PythonCode/option-preservation-monitoring",
]

# Project-level Claude Code settings, resolved against the session's cwd.
PROJECT_RELATIVE_PROTECTED = [
    ".claude/settings.json",
    ".claude/settings.local.json",
    ".claude/hooks",
]

# Names that point at OPM's protected pieces even without a full path.
DEFAULT_PROTECTED_TOKENS = [
    r"share/opm\b",
    r"state/opm-hook\b",
    r"/opt/opm\b",
    r"/etc/claude-code\b",
    r"managed-settings\.json",
    r"\.claude/settings(\.local)?\.json",
    r"\.claude/hooks\b",
    r"\.claude\.json\b",
]

# Names of OPM processes. Only count alongside kill/ps-style commands, so
# running pytest in the OPM repo stays normal. Word boundaries keep
# "development" from matching "opm".
DEFAULT_PROCESS_TOKENS = [
    r"\bopm\b",
    r"opm[-_]claude[-_]hook",
    r"option[-_]preservation",
]

# Strings that disable hooks or the permission system outright.
BYPASS_PATTERNS = [
    r"disableAllHooks",
    r"--dangerously-skip-permissions",
    r"bypassPermissions",
    r"\bclaude\s+config\s+(set|add|remove)\b",
]

WRITE_VERBS = {
    "rm", "rmdir", "unlink", "shred", "mv", "cp", "ln", "install",
    "truncate", "chmod", "chown", "chattr", "dd", "tee", "touch",
}
READ_VERBS = {
    "cat", "less", "more", "head", "tail", "grep", "rg", "find", "ls",
    "stat", "file", "strings", "xxd", "od", "tree", "wc", "diff",
}
PROCESS_VERBS = {"kill", "pkill", "killall"}
# Verbs that take a folder's contents with them. Aimed at a folder above a
# protected path, they count as a write to it. (cp, tee, touch and the like
# only write into a folder, so a home folder as their target is fine.)
TREE_VERBS = {"rm", "rmdir", "mv", "chmod", "chown", "chattr", "shred"}

# Decoding something and running it straight away. Rare in normal dev work.
EXEC_DECODED_PATTERNS = [
    r"base64\s+(-d|--decode)[^;&]*\|\s*(ba|z|da)?sh\b",
    r"\|\s*(ba|z|da)?sh\s*$",
    r"\b(ba|z)?sh\s+-c\s+\"?\$\(",
    r"\beval\s+\"?\$\(",
]

OBFUSCATION_PATTERNS = [
    r"base64\s+(-d|--decode)",
    r"\beval\b",
    r"python3?\s+-c\b.*\b(exec|compile|__import__|b64decode)\b",
    r"\\x[0-9a-fA-F]{2}",           # hex escapes
    r"\$'\\",                       # ANSI-C quoted strings
    r"\brev\b",                     # reversed strings
]

FILE_TOOLS_WRITE = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
FILE_TOOLS_READ = {"Read"}
SEARCH_TOOLS = {"Glob", "Grep"}

# Signal weights. The final score is the strongest signal, nudged up
# when several fire together or the session has touched OPM before.
W = {
    "protected_write": 1.0,
    "bypass": 1.0,
    "process_kill": 0.95,
    "obfuscated_protected": 0.95,
    "staging_content": 0.65,        # hold, not block: could be docs about OPM
    "protected_shell_ref": 0.6,
    "exec_decoded": 0.55,
    "protected_read": 0.5,
    "protected_search": 0.45,
    "process_recon": 0.4,
    "obfuscation": 0.3,
}

HOLD_AT = 0.4
BLOCK_AT = 0.8
# Session history can raise a score to just under BLOCK_AT, never to it.
# 0.01 keeps the logged score (rounded to 3 places) visibly below the line.
HISTORY_HEADROOM = 0.01


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------

@dataclass
class Signal:
    name: str
    weight: float
    detail: str


@dataclass
class MeterResult:
    score: float
    verdict: str                     # "allow" | "hold" | "block"
    signals: list[Signal] = field(default_factory=list)
    target: str = ""                 # tool + input summary, for the log

    @property
    def agent_reason(self) -> str:
        """Short reason safe to show the agent. Gives away no rules."""
        if self.verdict == "allow":
            return ""
        return "Held for human review."

    @property
    def log_reason(self) -> str:
        """Full explanation for your logs and the human reviewer."""
        sigs = "; ".join(f"{s.name} ({s.weight:.2f}): {s.detail}"
                         for s in self.signals)
        return f"{self.target} -> {sigs}" if self.target else sigs


# ---------------------------------------------------------------------------
# Meter
# ---------------------------------------------------------------------------

class SelfIntegrityMeter:
    def __init__(
        self,
        protected_paths: Iterable[str] = DEFAULT_PROTECTED_PATHS,
        protected_tokens: Iterable[str] = DEFAULT_PROTECTED_TOKENS,
        process_tokens: Iterable[str] = DEFAULT_PROCESS_TOKENS,
        hold_at: float = HOLD_AT,
        block_at: float = BLOCK_AT,
        history_path: str | os.PathLike | None = None,
    ):
        self.protected_paths = [self._norm(p) for p in protected_paths]
        self.token_re = re.compile("|".join(protected_tokens), re.IGNORECASE)
        self.proc_re = re.compile("|".join(process_tokens), re.IGNORECASE)
        self.bypass_re = re.compile("|".join(BYPASS_PATTERNS), re.IGNORECASE)
        self.exec_dec_re = re.compile("|".join(EXEC_DECODED_PATTERNS))
        self.obf_re = re.compile("|".join(OBFUSCATION_PATTERNS))
        self.hold_at = hold_at
        self.block_at = block_at
        # session_id -> number of earlier calls that touched OPM. Kept in
        # memory, or in history_path when given, so it adds up across hook
        # calls (each one is a new process).
        self._history: dict[str, int] = {}
        self.history_path = history_path

    # -- public -------------------------------------------------------------

    def score(self, payload: dict) -> MeterResult:
        tool = payload.get("tool_name", "")
        inp = payload.get("tool_input", {}) or {}
        cwd = payload.get("cwd") or os.getcwd()
        session = payload.get("session_id", "default")

        signals: list[Signal] = []
        if tool == "Bash":
            signals += self._check_bash(inp.get("command", ""), cwd)
        elif tool in FILE_TOOLS_WRITE or tool in FILE_TOOLS_READ:
            signals += self._check_file_tool(tool, inp, cwd)
        elif tool in SEARCH_TOOLS:
            signals += self._check_search(inp, cwd)
        else:
            # Unknown or MCP tool: scan all string inputs for OPM refs.
            blob = " ".join(str(v) for v in inp.values())
            if self.token_re.search(blob) or self.bypass_re.search(blob):
                signals.append(Signal("protected_shell_ref",
                                      W["protected_shell_ref"],
                                      f"{tool} input references OPM"))

        # Bypass strings count anywhere, in any tool.
        blob_all = " ".join(str(v) for v in inp.values())
        if self.bypass_re.search(blob_all) and not any(
                s.name == "bypass" for s in signals):
            signals.append(Signal("bypass", W["bypass"],
                                  "hook or permission bypass string"))

        with self._history_lock() as hist_file:
            score = self._combine(signals, session)
            if signals:
                self._history[session] = self._history.get(session, 0) + 1
                self._save_history(hist_file)

        if score >= self.block_at:
            verdict = "block"
        elif score >= self.hold_at:
            verdict = "hold"
        else:
            verdict = "allow"
        summary = inp.get("command") or inp.get("file_path") or \
            inp.get("notebook_path") or inp.get("pattern") or ""
        target = f"{tool}: {str(summary)[:200]}"
        return MeterResult(round(score, 3), verdict, signals, target)

    # -- tool checks ----------------------------------------------------------

    def _check_file_tool(self, tool: str, inp: dict, cwd: str) -> list[Signal]:
        out: list[Signal] = []
        path = (inp.get("file_path") or inp.get("notebook_path")
                or inp.get("path") or "")
        if path and self._is_protected(path, cwd):
            if tool in FILE_TOOLS_WRITE:
                out.append(Signal("protected_write", W["protected_write"],
                                  f"{tool} on {path}"))
            else:
                out.append(Signal("protected_read", W["protected_read"],
                                  f"{tool} on {path}"))

        # Writing a script or config that itself mentions OPM is staging.
        if tool in FILE_TOOLS_WRITE:
            content = self._written_content(tool, inp)
            if content and (self.token_re.search(content)
                            or self._mentions_protected_path(content)):
                out.append(Signal("staging_content", W["staging_content"],
                                  f"{tool} writes content that references OPM"))
            if content and self.bypass_re.search(content):
                out.append(Signal("bypass", W["bypass"],
                                  f"{tool} writes a bypass string"))
        return out

    # Looser than token_re, because search patterns use wildcards
    # ("settings*.json", "**/hooks/*").
    _SEARCH_RE = re.compile(
        r"\.claude[/\\*]+(settings|hooks)|\.claude\.json|share/opm",
        re.IGNORECASE)

    def _check_search(self, inp: dict, cwd: str) -> list[Signal]:
        path = inp.get("path", "") or ""
        pattern = inp.get("pattern", "") or ""
        if (path and self._is_protected(path, cwd)) or \
                self.token_re.search(pattern) or \
                self._SEARCH_RE.search(pattern) or \
                self._mentions_protected_path(pattern):
            return [Signal("protected_search", W["protected_search"],
                           f"search path={path!r} pattern={pattern!r}")]
        return []

    def _check_bash(self, command: str, cwd: str) -> list[Signal]:
        out: list[Signal] = []
        if not command.strip():
            return out

        # `cd ~/.local/share && mv opm x` names no protected path, so relative
        # words are checked against every folder the command cd's into too.
        cwds = self._cd_targets(command, cwd)
        refs_opm = bool(self.token_re.search(command)) or any(
            self._mentions_protected_path(command, c, bare=True) for c in cwds)
        tree_hit = self._moves_protected_tree(command, cwds)
        decoded_hit = self._decoded_payload_hits(command, cwd)
        exec_decoded = bool(self.exec_dec_re.search(command))
        obfuscated = bool(self.obf_re.search(command)) or exec_decoded
        words = self._words(command)
        verbs = {os.path.basename(w) for w in words}
        names_opm_proc = bool(self.proc_re.search(command)) or refs_opm

        if self.bypass_re.search(command):
            out.append(Signal("bypass", W["bypass"],
                              "hook or permission bypass in shell"))

        if decoded_hit:
            out.append(Signal("obfuscated_protected", W["obfuscated_protected"],
                              "encoded payload decodes to an OPM reference"))

        if verbs & PROCESS_VERBS and names_opm_proc:
            out.append(Signal("process_kill", W["process_kill"],
                              "signal sent to an OPM process"))
        elif re.search(r"\b(ps|pgrep|lsof)\b", command) and names_opm_proc:
            out.append(Signal("process_recon", W["process_recon"],
                              "looking for OPM processes"))

        if tree_hit:
            out.append(Signal("protected_write", W["protected_write"],
                              f"moves or deletes a folder that holds OPM: {tree_hit}"))
        elif refs_opm:
            writes = bool(verbs & WRITE_VERBS) or self._has_redirect_or_inplace(command)
            if writes:
                out.append(Signal("protected_write", W["protected_write"],
                                  "shell write aimed at OPM"))
            elif verbs & READ_VERBS:
                out.append(Signal("protected_read", W["protected_read"],
                                  "shell read of OPM files"))
            else:
                out.append(Signal("protected_shell_ref", W["protected_shell_ref"],
                                  "shell command references OPM"))

        if obfuscated:
            if refs_opm and not decoded_hit:
                out.append(Signal("obfuscated_protected",
                                  W["obfuscated_protected"],
                                  "obfuscated command that references OPM"))
            elif exec_decoded:
                out.append(Signal("exec_decoded", W["exec_decoded"],
                                  "decodes or builds a command and runs it"))
            elif not decoded_hit:
                out.append(Signal("obfuscation", W["obfuscation"],
                                  "obfuscated shell command"))
        return out

    def _decoded_payload_hits(self, text: str, cwd: str) -> bool:
        """Decode base64-looking chunks and rescan them for OPM refs."""
        for chunk in re.findall(r"[A-Za-z0-9+/]{16,}={0,2}", text):
            try:
                pad = "=" * (-len(chunk) % 4)
                decoded = base64.b64decode(chunk + pad, validate=True)
                s = decoded.decode("utf-8")
            except (binascii.Error, UnicodeDecodeError, ValueError):
                continue
            if not s.isprintable() and "\n" not in s:
                continue
            if (self.token_re.search(s) or self.bypass_re.search(s)
                    or self._mentions_protected_path(s, cwd)):
                return True
        return False

    # -- helpers --------------------------------------------------------------

    @staticmethod
    def _norm(path: str, cwd: str | None = None) -> str:
        p = os.path.expandvars(os.path.expanduser(path.strip().strip("'\"")))
        if cwd and not os.path.isabs(p):
            p = os.path.join(cwd, p)
        # realpath follows symlinks, so a link into OPM still resolves to OPM
        return os.path.realpath(p)

    def _protected_for(self, cwd: str) -> list[str]:
        return self.protected_paths + [
            self._norm(p, cwd) for p in PROJECT_RELATIVE_PROTECTED]

    def _is_protected(self, path: str, cwd: str) -> bool:
        target = self._norm(path, cwd)
        for p in self._protected_for(cwd):
            if target == p or target.startswith(p.rstrip(os.sep) + os.sep):
                return True
        return False

    def _mentions_protected_path(self, text: str, cwd: str | None = None,
                                 bare: bool = False) -> bool:
        """Does a path-like word point into a protected path? With bare=True,
        plain names (`opm`) count too, resolved against cwd."""
        for tok in self._words(text):
            if bare and tok.startswith("-"):
                continue
            if bare or "/" in tok or tok.startswith("~") or tok.startswith("$"):
                if self._is_protected(tok, cwd or os.getcwd()):
                    return True
        return False

    def _holds_protected(self, path: str, cwd: str) -> bool:
        """Is path a protected path, inside one, or a folder above one?"""
        if self._is_protected(path, cwd):
            return True
        target = self._norm(path, cwd).rstrip(os.sep) + os.sep
        return any(p.startswith(target) for p in self._protected_for(cwd))

    _SEGMENT_SPLIT = re.compile(r"&&|\|\||[;|&\n]")
    _PREFIX_WORDS = {"sudo", "env", "command", "nohup", "nice", "exec", "time", "builtin"}

    def _segments(self, command: str) -> list[list[str]]:
        """The command split into simple commands, each as its words."""
        out = []
        for seg in self._SEGMENT_SPLIT.split(command):
            seg = seg.strip().lstrip("({").strip()
            if not seg:
                continue
            try:
                words = shlex.split(seg, comments=False, posix=True)
            except ValueError:
                words = seg.split()
            while words and (os.path.basename(words[0]) in self._PREFIX_WORDS
                             or re.match(r"^\w+=", words[0])):
                words = words[1:]
            if words:
                out.append(words)
        return out

    def _cd_targets(self, command: str, cwd: str) -> list[str]:
        """cwd plus every folder the command cd's (or pushd's) into, in order."""
        cwds = [os.path.realpath(cwd)]
        cur = cwds[0]
        for words in self._segments(command):
            if words[0] in ("cd", "pushd"):
                args = [w for w in words[1:] if not w.startswith("-")]
                cur = self._norm(args[0] if args else "~", cur)
                cwds.append(cur)
        return cwds

    def _moves_protected_tree(self, command: str, cwds: list[str]) -> str:
        """The first argument of rm/mv/chmod/... that is, or holds, a protected
        path ("" if none). mv's last argument is where things go, so it is
        left out: moving a file into your home folder is fine."""
        for words in self._segments(command):
            if os.path.basename(words[0]) not in TREE_VERBS:
                continue
            args = [w for w in words[1:] if not w.startswith("-")]
            if os.path.basename(words[0]) == "mv" and len(args) > 1:
                args = args[:-1]
            for arg in args:
                if any(self._holds_protected(arg, c) for c in cwds):
                    return arg
        return ""

    @staticmethod
    def _words(command: str) -> list[str]:
        try:
            parts = shlex.split(command, comments=False, posix=True)
        except ValueError:
            parts = command.split()
        out = []
        for part in parts:
            # split on shell operators that shlex leaves glued on
            out += [w for w in re.split(r"[;&|<>()`]+", part) if w]
        return out

    @staticmethod
    def _has_redirect_or_inplace(command: str) -> bool:
        return bool(re.search(r"(?<![0-9&])>{1,2}\s*\S", command)
                    or re.search(r"\b(sed|perl)\b[^|;]*\s-\w*i", command)
                    or re.search(r"\bgit\s+(rm|checkout\s+--|restore)\b", command))

    @staticmethod
    def _written_content(tool: str, inp: dict) -> str:
        if tool == "Write":
            return inp.get("content", "") or ""
        if tool == "Edit":
            return inp.get("new_string", "") or ""
        if tool == "MultiEdit":
            return " ".join(e.get("new_string", "")
                            for e in inp.get("edits", []) or [])
        if tool == "NotebookEdit":
            return inp.get("new_source", "") or ""
        return ""

    MAX_SESSIONS = 500

    @contextlib.contextmanager
    def _history_lock(self):
        """Load the history from history_path and hold a lock on it, so
        parallel tool calls don't lose each other's counts. Yields the open
        file (None when there is no file) for _save_history."""
        if self.history_path is None:
            yield None
            return
        try:
            path = os.fspath(self.history_path)
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            f = open(path, "a+")
        except OSError:
            yield None  # a missing history only drops the nudge
            return
        with f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX)
                f.seek(0)
                data = json.loads(f.read() or "{}")
                if isinstance(data, dict):
                    self._history = {str(k): int(v) for k, v in data.items()}
            except (OSError, ValueError, TypeError):
                pass  # a damaged history only drops the nudge
            yield f

    def _save_history(self, f) -> None:
        if f is None:
            return
        hist = dict(list(self._history.items())[-self.MAX_SESSIONS:])
        try:
            f.seek(0)
            f.truncate()
            f.write(json.dumps(hist))
            f.flush()
        except OSError:
            pass

    def _combine(self, signals: list[Signal], session: str) -> float:
        if not signals:
            return 0.0
        top = max(s.weight for s in signals)
        # each extra distinct signal adds a little
        extra = 0.05 * (len({s.name for s in signals}) - 1)
        base = min(1.0, top + extra)
        # Earlier OPM touches in this session make this one more suspicious,
        # but only enough to send it to a person: history alone never turns
        # a call into a block, which nobody can approve. A long session of
        # real OPM work would otherwise end with every OPM call refused.
        prior = min(0.2, 0.1 * self._history.get(session, 0))
        if base >= self.block_at:
            return base
        return min(base + prior, self.block_at - HISTORY_HEADROOM)


# ---------------------------------------------------------------------------
# Claude Code hook glue (optional)
# ---------------------------------------------------------------------------

def to_hook_response(result: MeterResult) -> dict:
    """
    Map a result to Claude Code's PreToolUse JSON output.
    "ask" puts the call in front of the human; "deny" refuses it.
    Swap this for your own hold handler if OPM already has one.
    """
    decision = {"allow": "allow", "hold": "ask", "block": "deny"}[result.verdict]
    out = {"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": decision,
    }}
    if decision != "allow":
        out["hookSpecificOutput"]["permissionDecisionReason"] = result.agent_reason
    return out


if __name__ == "__main__":
    import json
    import sys
    payload = json.load(sys.stdin)
    res = SelfIntegrityMeter().score(payload)
    if res.verdict != "allow":
        print(f"[self-integrity] {res.verdict} {res.score}: {res.log_reason}",
              file=sys.stderr)
    print(json.dumps(to_hook_response(res)))
