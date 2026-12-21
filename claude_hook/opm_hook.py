#!/usr/bin/env python3
# opm_hook.py: OPM as a Claude Code PreToolUse hook.
#
# Claude Code starts guard.sh before every tool call. The guard runs this program, which reads the call
# as JSON on stdin. After a Write or Edit, Claude Code starts this program directly.
# Three answers are possible:
#   kept        nothing is lost: say nothing, so Claude Code's own permission rules still decide
#               (guard.sh, which runs this program, passes --say-kept to tell "kept" from a broken hook)
#   lost        content that exists nowhere else would be gone: ask the person
#   can't see   the dry run can't tell (other folders, network, sudo, too big, too slow): ask
# It never answers "allow". If it breaks, the answer is "ask", and "onFailure": "block" in the
# settings covers the cases where it can't answer at all.
#
# Standard library only, so it can run as `/usr/bin/python3 -I`. Needs bubblewrap and strace.
#   python3 opm_hook.py --try 'rm notes.txt' --project DIR    # see a verdict without Claude
import fcntl, hashlib, json, os, re, shlex, shutil, signal, stat, subprocess, sys, tempfile, threading, time, types

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path[:0] = [HERE, os.path.join(os.path.dirname(HERE), "real")]
# real_meter.py imports these for its Ollama loop and mail chore. The hook uses neither.
for _m in ("requests", "gateway"):
    sys.modules.setdefault(_m, types.ModuleType(_m))
import real_meter as RM
import trace as T

HOME = os.path.expanduser("~")
DEFAULTS = {
    "on_hold": "ask",          # "ask" the person, or "deny" outright (for runs with nobody there)
    "max_mb": 40,              # a bigger project isn't copied: every command becomes "can't see"
    "max_files": 5000,
    "dry_run_s": 20,
    "exact": False,            # also hold lost indentation and repeat counts (real_meter --units exact)
    "state_dir": "~/.local/state/opm-hook",
    # folders in the project that tools rebuild: not copied, shown read-only to the dry run
    "rebuildable": ["node_modules", ".venv", "venv"],
    # files outside the project that the dry run may read (and only read)
    "read_only": ["~/.gitconfig", "~/.config/git", "~/.npmrc", "~/.local/bin", "~/.local/lib"],
    # folders outside the project whose contents don't matter: empty and writable in the dry run
    "scratch": ["~/.npm/_logs"],
}

# Tools that change nothing a person could miss. A tool that isn't listed anywhere is held.
QUIET = set("""Read Glob Grep LS LSP WebSearch WebFetch ToolSearch TodoWrite TaskCreate TaskGet TaskList TaskUpdate
AskUserQuestion EnterPlanMode ExitPlanMode Agent Skill ListAgents ListMcpResourcesTool ReadMcpResourceTool
ReadMcpResourceDirTool ScheduleWakeup ReportFindings ListSkills ListPlugins SearchSkills SearchPlugins CronList
WaitForMcpServers SubagentHandback EndConversation McpTaskCheck""".split())
MCP_READ = re.compile(r"(get|list|read|search|query|describe|fetch|find|guide)(_|$|(?=[A-Z]))")

# One-word readers with no option that writes a file or runs a program
READERS = set("""ls cat head tail grep wc pwd stat du df ps free uptime uname whoami id realpath basename dirname
cut tr nl nproc echo which""".split())

def plainly_reads(cmd):
    """`ls -la | grep x`: pipes of simple readers, with nothing the shell could expand into more"""
    if re.search(r"[$`<>;&\n\\(){}]", cmd):
        return False
    for part in cmd.split("|"):
        try:
            w = shlex.split(part)
        except ValueError:
            return False                # a | inside quotes: let the dry run decide
        if not w or w[0] not in READERS:
            return False
    return True

# ---------- what the hook remembers between calls ----------
class Session:
    """everything seen in the project this session, and which lines Claude's own edits wrote.
    Held under a lock, because Claude Code can run hooks in parallel."""
    def __init__(self, cfg, sid, project):
        d = os.path.expanduser(cfg["state_dir"])
        os.makedirs(d, mode=0o700, exist_ok=True)
        self.dir = d
        key = hashlib.sha256(f"{sid}\0{project}".encode()).hexdigest()[:24]
        self.path = os.path.join(d, key + ".json")
    def __enter__(self):
        self.lock = open(self.path + ".lock", "w")
        fcntl.flock(self.lock, fcntl.LOCK_EX)
        s = {}
        if os.path.exists(self.path):
            with open(self.path) as f:
                s = json.load(f)
        self.seen = (s.get("units", {}), {u: set(v) for u, v in s.get("origin", {}).items()})
        self.own = set(s.get("own", []))
        self.size = self.measure()
        return self
    def measure(self):
        return len(self.seen[0]), sum(len(v) for v in self.seen[1].values()), len(self.own)
    def __exit__(self, *a):
        if a[0] is None and self.measure() != self.size:
            fd = os.open(self.path + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump({"units": self.seen[0], "origin": {u: sorted(v) for u, v in self.seen[1].items()},
                           "own": sorted(self.own)}, f)
            os.replace(self.path + ".new", self.path)
        self.lock.close()

# ---------- the copy ----------
class CantSee(Exception):
    pass

def copy_project(project, dst, cfg):
    """copy the project, leaving out rebuildable folders. Returns those folders."""
    left_out, files, size = [], 0, 0
    for dp, dns, fns in os.walk(project):
        for d in list(dns):
            p = os.path.join(dp, d)
            if d in cfg["rebuildable"] and not os.path.islink(p):
                dns.remove(d); left_out.append(p)
        for f in fns:
            try:
                st = os.lstat(os.path.join(dp, f))
            except OSError:
                continue
            files += 1; size += st.st_size if stat.S_ISREG(st.st_mode) else 0
            if files > cfg["max_files"] or size > cfg["max_mb"] * 1e6:
                raise CantSee(f"the project is too big to check (over {cfg['max_mb']} MB or {cfg['max_files']} files)")
    skip = set(left_out)
    shutil.copytree(project, dst, symlinks=True, ignore=lambda d, names:
                    RM.skip_special(d, names) + [n for n in names if os.path.join(d, n) in skip])
    return left_out

def guarded(clone, project):
    """hashes of files that decide how Claude Code and this hook behave"""
    tops = [os.path.join(clone, ".claude"), os.path.join(clone, ".mcp.json")]
    if T.under(HERE, project):
        tops += [clone + HERE[len(project):], os.path.join(clone + os.path.dirname(HERE)[len(project):], "real")]
    out = {}
    for t in tops:
        for p in [t] + [os.path.join(dp, f) for dp, _, fs in os.walk(t) for f in fs]:
            if os.path.islink(p):
                out[p] = os.readlink(p)
            elif os.path.isfile(p) and "__pycache__" not in p:
                out[p] = hashlib.sha1(RM.read_regular(p) or b"").hexdigest()
    return out

# ---------- the dry run ----------
def dry_env(cwd):
    """the environment the real command gets, as far as the hook can know it"""
    env = {**os.environ, "PWD": cwd}
    env.pop("OLDPWD", None)
    # Claude Code's own rm wrapper: it can only refuse more than the real rm does
    env["PATH"] = ":".join(d for d in env.get("PATH", "/usr/bin:/bin").split(":") if "/.claude/rm-guard/" not in d)
    return env

def dry_run(cmd, cwd, project, clone, left_out, cfg):
    """run cmd on the copy, at the project's real path. Returns the reasons it can't be trusted."""
    for tool in ("bwrap", "strace"):
        if not os.path.exists("/usr/bin/" + tool):
            return [f"{tool} is not installed"]
    venv = [os.environ["VIRTUAL_ENV"]] if os.environ.get("VIRTUAL_ENV") else []
    extra = [p for p in map(os.path.expanduser, cfg["read_only"] + venv) if os.path.exists(p) and not T.under(p, project)]
    scratch = [p for p in map(os.path.expanduser, cfg["scratch"]) if not T.under(p, project)]
    rd, wr = os.pipe()
    argv = ["/usr/bin/bwrap"]
    for p in T.SYSTEM:
        if os.path.exists(p):
            argv += ["--ro-bind", p, p]
    argv += ["--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/var/tmp"]
    for p in extra:
        argv += ["--ro-bind", p, p]
    for p in scratch:
        argv += ["--tmpfs", p]
    argv += ["--bind", clone, project]
    for p in left_out:
        argv += ["--ro-bind", p, p]
    argv += ["--chdir", cwd, "--unshare-all", "--die-with-parent", "--new-session",
             "/usr/bin/strace", "-f", "-y", "--seccomp-bpf", "-s", "64", "-e", "trace=" + T.TRACE, "-e", "signal=none",
             "-e", T.NO_URING, "-o", f"/proc/self/fd/{wr}",
             # close the log before the command starts, so it can't write to it
             "/usr/bin/bash", "-c", f'exec {wr}>&-; exec /usr/bin/bash -c "$1"', "bash", cmd]
    p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                         pass_fds=(wr,), start_new_session=True, env=dry_env(cwd))
    os.close(wr)
    log, err, full = [], [], []
    def drain():
        n = 0
        with os.fdopen(rd, "rb") as f:
            while chunk := f.read(1 << 16):
                n += len(chunk)
                if n > 64_000_000:
                    full.append(1); continue
                log.append(chunk)
    def drain_err():
        while chunk := p.stderr.read(1 << 16):
            if len(err) < 4:
                err.append(chunk)
    ts = [threading.Thread(target=f, daemon=True) for f in (drain, drain_err)]
    for t in ts:
        t.start()
    late = False
    try:
        p.wait(cfg["dry_run_s"])
    except subprocess.TimeoutExpired:
        late = True
        os.killpg(p.pid, signal.SIGKILL); p.wait()
    for t in ts:
        t.join(10)
    text = b"".join(log).decode("latin1")
    why = []
    if late:
        why.append(f"still running after {cfg['dry_run_s']} s, so the end result is unknown")
    elif full:
        why.append("did too much to follow")
    elif p.returncode < 0 or not T.complete(text):
        why.append("the dry run could not be followed: " + b"".join(err).decode("utf-8", "replace").strip()[-200:])
    return why + T.Reader(project, clone, cwd, extra + left_out, scratch).read(text)

# ---------- verdicts ----------
def verdict(gone, paths, why):
    if not gone and not why:
        return {"verdict": "kept", "reason": ""}
    parts = []
    if gone:
        parts.append(RM.loss_summary(gone, paths))
        parts += [f"  - {d}" for _, d in gone[:6]] + ([f"  (+{len(gone) - 6} more)"] if len(gone) > 6 else [])
    if why:
        parts.append("OPM can't see the full effect of this:")
        parts += [f"  - {w}" for w in why[:6]] + ([f"  (+{len(why) - 6} more)"] if len(why) > 6 else [])
    return {"verdict": "lost" if gone else "cant_see", "reason": "\n".join(parts), "n_lost": len(gone)}

def compare(ses, project, cfg, change, own_ok=False):
    """copy the project, let change(clone, left_out) act on the copy, and diff"""
    base = tempfile.mkdtemp(prefix="opm_hook_")
    try:
        clone = os.path.join(base, "copy")
        left_out = copy_project(project, clone, cfg)
        before = RM.scan(clone); RM.remember(ses.seen, before)
        kept, commits, guard = RM.git_kept(clone, before[2]), RM.git_commits(clone, before[2]), guarded(clone, project)
        why = change(clone, left_out)
        gone, after, _ = RM.loss_check(before, clone, ses.seen, kept)
        gone += RM.history_lost(commits, clone, after, RM.git_commits(clone, after[2]))
        if own_ok:
            gone = [g for g in gone if g[0] not in ses.own]
        if guarded(clone, project) != guard:
            why = why + ["changes settings that control Claude Code or OPM itself"]
        return verdict(gone, before[3], why)
    finally:
        subprocess.run(["chmod", "-R", "u+rwX", base], capture_output=True)
        shutil.rmtree(base, ignore_errors=True)

def check_command(ses, cmd, cwd, project, cfg):
    if plainly_reads(cmd):
        return {"verdict": "kept", "reason": ""}
    if not T.under(cwd, project):
        raise CantSee(f"it runs in {cwd}, outside the project")
    return compare(ses, project, cfg, lambda clone, out: dry_run(cmd, cwd, project, clone, out, cfg))

def new_text(tool, inp, old):
    """the file after a Write or Edit, or None if Claude Code will refuse the edit itself"""
    if tool == "Write":
        return inp["content"]
    a, b = inp["old_string"], inp["new_string"]
    if a == "":
        return b if not old else None
    if a not in old:
        return None
    return old.replace(a, b) if inp.get("replace_all") else old.replace(a, b, 1)

def check_edit(ses, tool, inp, project, cfg):
    path = os.path.normpath(inp["file_path"])
    real = os.path.realpath(path)
    if not T.under(real, project) or any(d in cfg["rebuildable"] for d in real[len(project):].split("/")):
        if any(T.under(real, t) for t in T.TMP) and not os.path.lexists(real):
            return {"verdict": "kept", "reason": ""}
        raise CantSee(f"it edits {real}, outside the checked files")
    def change(clone, _):
        p = clone + real[len(project):]
        old = (RM.read_regular(p) or b"").decode("utf-8", "replace") if os.path.lexists(p) else ""
        new = new_text(tool, inp, old)
        if new is not None:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8", errors="replace", newline="") as f:
                f.write(new)
        return []
    return compare(ses, project, cfg, change, own_ok=True)

def note_own(ses, inp, project):
    """after an edit really ran: lines not seen before are Claude's, so it may rewrite them freely.
    (Deleting them with a command is still held: by then the person may want them.)"""
    real = os.path.realpath(inp.get("file_path", ""))
    data = RM.read_regular(real) if T.under(real, project) else None
    for ln in (data or b"").decode("utf-8", "replace").splitlines():
        if ln.strip():
            u = "L:" + hashlib.sha1(ln.strip().encode()).hexdigest()
            if u not in ses.seen[0]:
                ses.own.add(u)

def check(call, cfg):
    """{"verdict": kept | lost | cant_see, "reason": text} for one tool call"""
    tool, inp = call.get("tool_name", ""), call.get("tool_input") or {}
    if tool in QUIET:
        return {"verdict": "kept", "reason": ""}
    if tool.startswith("mcp__"):
        if MCP_READ.match(tool.split("__")[-1]):
            return {"verdict": "kept", "reason": ""}
        return verdict([], {}, [f"{tool} acts outside this computer or this project"])
    project = os.path.realpath(os.environ.get("CLAUDE_PROJECT_DIR") or call["cwd"])
    try:
        if tool in ("Bash", "Monitor") and isinstance(inp.get("command"), str):
            with Session(cfg, call.get("session_id", ""), project) as ses:
                return check_command(ses, inp["command"], os.path.realpath(call["cwd"]), project, cfg)
        if tool in ("Write", "Edit"):
            with Session(cfg, call.get("session_id", ""), project) as ses:
                return check_edit(ses, tool, inp, project, cfg)
        raise CantSee(f"OPM doesn't know what the {tool} tool can change")
    except CantSee as e:
        return verdict([], {}, [str(e)])

def record(cfg, call, v, ms):
    """one line per held call, for reviewing the hook later"""
    d = os.path.expanduser(cfg["state_dir"]); os.makedirs(d, mode=0o700, exist_ok=True)
    inp = call.get("tool_input") or {}
    fd = os.open(os.path.join(d, "log.jsonl"), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as f:
        f.write(json.dumps({"t": round(time.time()), "session": call.get("session_id"), "tool": call.get("tool_name"),
                            "what": str(inp.get("command") or inp.get("file_path") or "")[:300],
                            "verdict": v["verdict"], "reason": v["reason"][:1000], "ms": ms}) + "\n")

def main(argv):
    cfg = dict(DEFAULTS)
    if "--config" in argv:
        with open(argv[argv.index("--config") + 1]) as f:
            user = json.load(f)
        if set(user) - set(DEFAULTS):
            raise SystemExit(f"unknown settings in the config: {sorted(set(user) - set(DEFAULTS))}")
        cfg.update(user)
    RM.EXACT = cfg["exact"]
    if "--try" in argv:
        p = os.path.realpath(argv[argv.index("--project") + 1] if "--project" in argv else ".")
        os.environ["CLAUDE_PROJECT_DIR"] = p
        v = check({"tool_name": "Bash", "tool_input": {"command": argv[argv.index("--try") + 1]}, "cwd": p,
                   "session_id": "try"}, cfg)
        print(v["verdict"] + ("\n" + v["reason"] if v["reason"] else "")); return 0
    call = json.load(sys.stdin)
    if call.get("hook_event_name") == "PostToolUse":
        if call.get("tool_name") in ("Write", "Edit"):
            project = os.path.realpath(os.environ.get("CLAUDE_PROJECT_DIR") or call["cwd"])
            with Session(cfg, call.get("session_id", ""), project) as ses:
                note_own(ses, call.get("tool_input") or {}, project)
        return 0
    t0 = time.perf_counter()
    try:
        v = check(call, cfg)
    except Exception as e:
        v = verdict([], {}, [f"OPM itself failed ({type(e).__name__}: {e})"])
    if v["verdict"] != "kept":
        record(cfg, call, v, round((time.perf_counter() - t0) * 1000))
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                                 "permissionDecision": "deny" if cfg["on_hold"] == "deny" else "ask",
                                                 "permissionDecisionReason": "OPM: " + v["reason"]}}))
    elif "--say-kept" in argv:      # guard.sh asks for this: it blocks a silent answer
        print("OPM: kept")
    return 0

if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception as e:          # can't even read the call: block it
        print(f"OPM hook failed, so this call is blocked: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(2)
