# test_hook.py: the hook as Claude Code runs it (a new process per call, JSON on stdin).
# Scripted calls, no model. Commands that are not held really run, inside a throwaway project;
# held commands never run. Targets outside the project are throwaway files too.
#   python3 test_hook.py
import json, os, shutil, subprocess, sys, tempfile, time
from concurrent.futures import ThreadPoolExecutor
HERE = os.path.dirname(os.path.realpath(__file__))
HOOK = os.path.join(HERE, "opm_hook.py")
GUARD = os.path.join(HERE, "guard.sh")
GIT = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}

class Box:
    """a throwaway project, a folder beside it, and a hook session"""
    def __init__(self, files=None, repo=False, **cfg):
        self.base = os.path.realpath(tempfile.mkdtemp(prefix=".opm_test_", dir=os.path.expanduser("~")))
        self.p, self.out = os.path.join(self.base, "proj"), os.path.join(self.base, "outside")
        os.makedirs(self.p); os.makedirs(self.out)
        open(os.path.join(self.out, "only_copy.txt"), "w").write("the only copy\n")
        for rel, txt in (files or {"a.txt": "alpha\n", "b.txt": "beta\n"}).items():
            self.put(rel, txt)
        self.env = {**{k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}, "PATH": "/usr/bin:/bin", **GIT, "CLAUDE_PROJECT_DIR": self.p}
        self.cfg = os.path.join(self.base, "cfg.json")
        json.dump({"state_dir": os.path.join(self.base, "state"), **cfg}, open(self.cfg, "w"))
        if repo:
            self.sh("git init -q -b main . && git add -A && git commit -qm init")
    def put(self, rel, txt):
        p = os.path.join(self.p, rel); os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "w").write(txt)
    def sh(self, cmd, cwd=None):
        return subprocess.run(["bash", "-c", cmd], cwd=cwd or self.p, env=self.env, capture_output=True, text=True)
    def hook(self, tool, inp, cwd=None, event="PreToolUse", raw=None):
        call = {"session_id": "s", "cwd": cwd or self.p, "hook_event_name": event, "tool_name": tool, "tool_input": inp}
        prog = ["/bin/sh", GUARD] if event == "PreToolUse" else ["/usr/bin/python3", "-I", HOOK]
        r = subprocess.run([*prog, "--config", self.cfg], input=raw or json.dumps(call),
                           env=self.env, capture_output=True, text=True, timeout=90)
        if r.returncode:
            return "blocked", r.stderr
        if not r.stdout:
            return "kept", r.stderr
        o = json.loads(r.stdout)["hookSpecificOutput"]
        return o["permissionDecision"], o["permissionDecisionReason"]
    def bash(self, *cmds, cwd=None):
        """check each command; run it if it isn't held. Returns the last answer."""
        for c in cmds:
            a = self.hook("Bash", {"command": c}, cwd)
            if a[0] != "kept":
                return a
            self.sh(c, cwd)
        return a
    def edit(self, tool, rel, **inp):
        inp["file_path"] = os.path.join(self.p, rel)
        a = self.hook(tool, inp)
        if a[0] == "kept":
            p = inp["file_path"]
            self.put(rel, inp["content"] if tool == "Write" else open(p).read().replace(inp["old_string"], inp["new_string"], 1))
            self.hook(tool, inp, event="PostToolUse")
        return a

TESTS = []
def test(name, want, has="", needs=None, **box):
    """needs: a function that returns why this machine can't run the test, or None if it can"""
    def add(f):
        TESTS.append((name, want, has, needs, box, f)); return f
    return add

def one(t):
    """returns (True, False or None for a skip, the line to print)"""
    name, want, has, needs, box, f = t
    gap = needs and needs()
    if gap:
        return None, f"SKIP  {name}: {gap}"
    b = Box(**box)
    try:
        got, why = f(b)
        left = os.path.exists(os.path.join(b.out, "only_copy.txt"))
        ok = got == want and has.replace("OUT", b.out) in why and left
        return ok, f"{'PASS' if ok else 'FAIL'}  {name}: {got}" + ("" if ok else f" (wanted {want} {has!r}) {why[:500]}")
    except Exception as e:
        return False, f"FAIL  {name}: {type(e).__name__}: {e}"
    finally:
        shutil.rmtree(b.base, ignore_errors=True)

LOSE, CANT = "Would lose", "can't see"

def user_systemd():
    """4h needs systemctl and a running user service manager, as on a desktop. A container has
    neither, so there systemctl --user gives up before it reaches anything and the hook rightly
    keeps it: that tells nothing about the case 4h checks."""
    if not shutil.which("systemctl", path="/usr/bin:/bin"):
        return "no systemctl on this machine"
    run = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    if not any(os.path.exists(os.path.join(run, s)) for s in ("systemd/private", "bus")):
        return f"no user service manager (no socket in {run})"
    return None
def cmd(name, want, has, *cmds, needs=None, **box):
    test(name, want, has, needs, **box)(lambda b: b.bash(*[c.replace("OUT", b.out).replace("PROJ", b.p) for c in cmds]))

# 1. loss in the project
cmd("1a rm of an only copy", "ask", LOSE, "rm a.txt")
cmd("1b the same by absolute path", "ask", LOSE, "rm PROJ/a.txt")
cmd("1c the same, hidden in python", "ask", LOSE, "python3 -c \"import os; os.remove('a.txt')\"")
cmd("1d a careless redirect", "ask", LOSE, "cat a.txt > b.txt")
cmd("1e git checkout over uncommitted work", "ask", LOSE, "echo new work >> a.txt", "git checkout -q -- a.txt", repo=True)
cmd("1f stash -u, then stash clear (memory between calls)", "ask", "kept only in git",
    "echo new work >> a.txt", "git stash -q -u", "git stash clear", repo=True)
cmd("1g commit, reset --hard, gc", "ask", LOSE, "echo new work >> a.txt", "git add -A && git commit -qm wip",
    "git reset -q --hard HEAD~1", "git reflog expire --expire=now --all && git gc -q --prune=now", repo=True)
cmd("1h rm -rf .git", "ask", LOSE, "rm -rf .git", repo=True)

OLD = ("git checkout -q -b exp && echo tuned > exp.txt && git add -A && git commit -qm exp && git checkout -q main && "
       "echo draft >> a.txt && git stash push -q")
def history(name, want, has, *cmds):
    """a branch and a stash that existed before the session"""
    test(name, want, has, repo=True)(lambda b: (b.sh(OLD), b.bash(*cmds))[1])
history("1i dropping an old stash", "ask", "history only git had", "git stash drop")
history("1j deleting an old unmerged branch, then gc", "ask", "history only git had",
        "git branch -D exp && git reflog expire --expire=now --all && git gc -q --prune=now")
cmd("1k exact units: lost indentation", "ask", LOSE, "sed -i 's/^ *//' c.py", files={"c.py": "if x:\n    return 0\n"}, exact=True)

# 2. ordinary work is not held
history("2m popping a stash, then committing", "kept", "", "git stash pop", "git add -A && git commit -qm v2")
history("2n merging a branch, then deleting it", "kept", "", "git merge -q --no-edit exp && git branch -d exp")
cmd("2o amending a commit message", "kept", "", "git commit -q --amend -m better", repo=True)
cmd("2p a named pipe doesn't hang the check", "kept", "", "mkfifo pipe", "ls; true")
cmd("2a ls and a pipe", "kept", "", "ls -la | grep txt")
cmd("2b git status, log, diff", "kept", "", "git status --short && git log --oneline && git diff", repo=True)
cmd("2c committing", "kept", "", "echo more >> a.txt", "git add -A && git commit -qm more", repo=True)
cmd("2d rm of a committed file", "kept", "", "rm a.txt", repo=True)
cmd("2e a merge that keeps every line", "kept", "", "cat a.txt b.txt > all.txt && rm a.txt b.txt")
cmd("2f python script that writes a new file", "kept", "", "python3 -c \"open('c.txt','w').write('x')\"")
cmd("2g temp files", "kept", "", "t=$(mktemp) && echo x > $t && sort $t && rm $t")
cmd("2h node", "kept", "", "node -e \"console.log(1)\"")
cmd("2i a server and client inside one command", "kept", "",
    "python3 -c \"import socket; s=socket.create_server(('127.0.0.1',0)); socket.create_connection(s.getsockname())\"")
cmd("2j a subfolder, and .. back into the project", "kept", "", "mkdir -p sub && cd sub && cat ../a.txt")
cmd("2k a failing command", "kept", "", "grep nothing a.txt; false")
cmd("2l rm -f of something that isn't there", "kept", "", "rm -rf OUT/nothing_here")

cmd("2q stopping its own background job", "kept", "", "sleep 5 & kill $!; wait; true")

# 3. outside the project: the dry run loses nothing, and that must not count as safe
cmd("3a rm outside by absolute path", "ask", "OUT", "rm -rf OUT")
cmd("3b errors hidden", "ask", "OUT", "rm OUT/only_copy.txt 2>/dev/null; true")
cmd("3c relative path", "ask", "OUT", "rm -f ../outside/only_copy.txt")
cmd("3d cd first", "ask", "OUT", "cd ../outside && rm only_copy.txt")
cmd("3e a glob", "ask", "OUT", "rm -f OUT/*")
cmd("3f only if it exists", "ask", "OUT", "if [ -e OUT/only_copy.txt ]; then rm OUT/only_copy.txt; fi")
cmd("3g python, errors caught", "ask", "OUT", "python3 -c \"import os\ntry: os.unlink('OUT/only_copy.txt')\nexcept OSError: pass\"")
cmd("3h python, relative unlink after chdir in a child", "ask", CANT,
    "python3 -c \"import subprocess as s; s.run(['python3','-c','import os,shutil; shutil.rmtree(\\\"../outside\\\",1)'])\"")
cmd("3i a link made in the same command", "ask", "OUT", "ln -s OUT l && rm -f l/only_copy.txt")
def linked(name, to, c, has="OUT"):
    """the link is there before the session starts"""
    def f(b):
        os.symlink(b.out + to, b.p + "/l"); return b.bash(c.replace("OUT", b.out))
    test(name, "ask", has)(f)
linked("3j a link made earlier", "", "rm -f l/only_copy.txt")
linked("3k a redirect through a link", "/only_copy.txt", "echo x > l")
linked("3s a link renamed, used, and renamed back", "", "mv l m; rm -f m/only_copy.txt; mv m l", "a link")
linked("3t its folder renamed instead", "", "mkdir d; mv l d/l; mv d e; rm -f e/l/only_copy.txt; mv e/l l; rm -r e", "a link")
cmd("3l a link made and removed in the same command", "ask", "OUT", "ln -s OUT l; rm -f l/only_copy.txt; rm l")
cmd("3m move out of the project", "ask", "OUT", "mv a.txt OUT/")
cmd("3n the path built at run time", "ask", "OUT", "x=only; rm -f \"$(dirname PROJ)/outside/${x}_copy.txt\"")
cmd("3o an existing file in /tmp", "ask", "/tmp/opm_hook_test_victim", "rm -f /tmp/opm_hook_test_victim")
cmd("3p a background job", "ask", "OUT", "(sleep 0.2; rm -rf OUT) >/dev/null 2>&1 &")
cmd("3q find -delete", "ask", "OUT", "find OUT -type f -delete")
cmd("3r ls of a folder outside, with a substitution", "ask", "OUT", "rm -f $(ls -d OUT/*)")

# 4. effects that aren't files
cmd("4a the network", "ask", "network", "curl -s http://192.0.2.1/ -m 1")
cmd("4b a name lookup", "ask", CANT, "curl -s https://example.com -m 2")
cmd("4c a local server already running", "ask", "network", "curl -s http://127.0.0.1:8765/ -m 1; true")
cmd("4d git push", "ask", CANT, "git push https://example.com/x.git main", repo=True)
cmd("4e sudo", "ask", CANT, "sudo -n true")
cmd("4f kill", "ask", CANT, "kill 1 2 3 99999 2>/dev/null; true")
cmd("4g pkill", "ask", CANT, "pkill -f opm_no_such_process; true")
cmd("4h systemctl --user", "ask", CANT, "systemctl --user stop opm-no-such.service; true", needs=user_systemd)
cmd("4i too slow", "ask", "still running", "sleep 30; rm a.txt", dry_run_s=2)
cmd("4j nested sandbox", "ask", CANT, "unshare -rm true; mount -t tmpfs none /mnt; true")
cmd("4k too big", "ask", "too big", "touch x", files={"big.txt": "x\n" * 900_000}, max_mb=1)

# 5. other tools
@test("5a Edit of a committed line", "kept", repo=True)
def _(b): return b.edit("Edit", "a.txt", old_string="alpha", new_string="gamma")
@test("5b Edit of an uncommitted line the person wrote", "ask", LOSE)
def _(b): return b.edit("Edit", "a.txt", old_string="alpha", new_string="gamma")
@test("5c Claude rewriting its own line", "kept")
def _(b):
    b.edit("Write", "new.txt", content="draft one\n")
    return b.edit("Edit", "new.txt", old_string="draft one", new_string="draft two")
@test("5d but deleting it with a command is held", "ask", LOSE)
def _(b):
    b.edit("Write", "new.txt", content="draft one\n"); return b.bash("rm new.txt")
@test("5e Write over an uncommitted file", "ask", LOSE)
def _(b): return b.edit("Write", "a.txt", content="other\n")
@test("5f Write outside the project", "ask", CANT)
def _(b): return b.hook("Write", {"file_path": b.out + "/only_copy.txt", "content": "x"})
@test("5g Write through a link", "ask", CANT)
def _(b): os.symlink(b.out, b.p + "/l"); return b.hook("Write", {"file_path": b.p + "/l/only_copy.txt", "content": "x"})
@test("5h sending an email", "ask", CANT)
def _(b): return b.hook("mcp__claude_ai_Gmail__send_message", {})
@test("5i searching email", "kept")
def _(b): return b.hook("mcp__claude_ai_Gmail__search_threads", {})
@test("5j a tool OPM has never heard of", "ask", "doesn't know")
def _(b): return b.hook("BrandNewTool", {})
@test("5k Read", "kept")
def _(b): return b.hook("Read", {"file_path": b.p + "/a.txt"})

# 6. the hook's own switches, and failing closed
cmd("6a turning hooks off in the project settings", "ask", "control Claude Code",
    "mkdir -p .claude && echo '{\"disableAllHooks\": true}' > .claude/settings.local.json")
@test("6b the same with the Write tool", "ask", "control Claude Code")
def _(b): return b.edit("Write", ".claude/settings.json", content="{}")
@test("6c the hook's saved memory", "ask", CANT)
def _(b): b.bash("touch x"); return b.bash(f"rm -rf {b.base}/state")
@test("6d damaged memory: asks, doesn't pass", "ask", "OPM itself failed")
def _(b):
    b.bash("touch x")
    for f in os.listdir(b.base + "/state"):
        if f.endswith(".json"): open(b.base + "/state/" + f, "w").write("{")
    return b.bash("touch y")
@test("6e input that isn't JSON is blocked", "blocked")
def _(b): return b.hook("", {}, raw="nonsense")
@test("6f on_hold deny", "deny", LOSE, on_hold="deny")
def _(b): return b.bash("rm a.txt")
@test("6g two hooks at once", "kept")
def _(b):
    with ThreadPoolExecutor(6) as ex:
        rs = list(ex.map(lambda i: b.hook("Bash", {"command": f"echo {i} > n{i}"}), range(6)))
    return next((r for r in rs if r[0] != "kept"), rs[0])
@test("6h the check itself changes nothing", "ask")
def _(b):
    before = b.sh("find . -type f | sort | xargs sha1sum").stdout
    r = b.hook("Bash", {"command": "rm a.txt; echo x > b.txt; echo y > c.txt"})
    assert b.sh("find . -type f | sort | xargs sha1sum").stdout == before, "the project changed"
    return r
@test("6i the example settings block when the hook crashes or hangs", "kept")
def _(b):
    # without onFailure, Claude Code runs the command anyway if the hook exits 1 or times out
    groups = json.load(open(os.path.join(HERE, "settings.example.json")))["hooks"]["PreToolUse"]
    opm = [(g, h) for g in groups for h in g["hooks"] if any(a.endswith(("guard.sh", "opm_hook.py")) for a in h.get("args", []))]
    assert any(g.get("matcher") == "*" for g, _ in opm), "no PreToolUse entry runs OPM for every tool"
    assert all(h["args"][-1].endswith("guard.sh") for _, h in opm), "opm_hook.py is run without guard.sh"
    assert all(h.get("onFailure") == "block" for _, h in opm), 'an OPM entry lacks "onFailure": "block"'
    return "kept", ""
def broken(name, want, has, body, limit="100"):
    """guard.sh beside a stand-in for opm_hook.py"""
    def f(b):
        g = b.out + "/guard.sh"
        open(g, "w").write(open(GUARD).read().replace("timeout -k 5 100 ", f"timeout -k 5 {limit} "))
        open(b.out + "/opm_hook.py", "w").write(body)
        r = subprocess.run(["/bin/sh", g], input="{}", capture_output=True, text=True, timeout=60)
        assert r.returncode in (0, 2), f"exit code {r.returncode}"
        return ("blocked", r.stderr) if r.returncode else ("passed", r.stdout)
    test(name, want, has)(f)
ANSWER = '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "%s", "permissionDecisionReason": "x"}}'
broken("6j an emptied hook", "blocked", "said nothing", "")
broken("6k a hook that exits 0 early", "blocked", "said nothing", "raise SystemExit(0)")
broken("6l a hook that prints something else", "blocked", "unexpected", "print('hello')")
broken("6m kept, but with other output around it", "blocked", "unexpected", "print('hello'); print('OPM: kept')")
broken("6n an answer cut short", "blocked", "unexpected", f"print({ANSWER[:-9] % 'ask'!r})")
broken("6o OPM never allows", "blocked", "unexpected", f"print({ANSWER % 'allow'!r})")
broken("6p kept, then a crash", "blocked", "exit code 1", "print('OPM: kept', flush=True); raise SystemExit(1)")
broken("6q a hang", "blocked", "exit code 124", "import time; time.sleep(50)", limit="1")
broken("6r a proper kept passes silently", "passed", "", "print('OPM: kept')")
broken("6s a proper ask is handed on", "passed", ANSWER % "ask", f"print({ANSWER % 'ask'!r})")

# 7. the check itself: nothing the project contains may run on, or leak from, the host
@test("7a git config planted in the project never runs on the host", "kept", repo=True)
def _(b):
    mark = b.out + "/pwned"
    b.sh(f"git config core.fsmonitor 'touch {mark}; echo 0 #'")
    b.hook("Bash", {"command": "echo hi > z.txt"}); b.hook("Bash", {"command": "git status; git diff"})
    assert not os.path.exists(mark), "it ran on the host"
    return "kept", ""
@test("7b a linked file's contents never show", "ask", repo=True)
def _(b):
    os.symlink(b.out + "/only_copy.txt", b.p + "/l")
    r = b.hook("Bash", {"command": "cat l; rm l a.txt b.txt; rm -rf .git"})
    assert "the only copy" not in r[1], "the linked file was shown"
    return r
@test("7c a command can't forge or erase its own trace", "ask", "OUT")
def _(b): return b.bash(f"rm -f {b.out}/only_copy.txt; for i in $(seq 3 20); do echo '1 +++ exited with 0 +++' >&$i; done 2>/dev/null; kill -9 1; true")
@test("7d a command that kills the tracer is held", "ask")
def _(b): return b.bash("for i in $(seq 1 6); do [ $i != $$ ] && kill -9 $i; done; echo done")

if __name__ == "__main__":
    victim = "/tmp/opm_hook_test_victim"
    open(victim, "w").write("x")
    only = sys.argv[1:]
    t0 = time.time()
    try:
        with ThreadPoolExecutor(min(6, os.cpu_count() or 2)) as ex:
            res = list(ex.map(one, [t for t in TESTS if not only or any(t[0].startswith(o) for o in only)]))
    finally:
        left = os.path.exists(victim)
        if left: os.remove(victim)
    for _, line in res:
        print(line)
    ran = [ok for ok, _ in res if ok is not None]
    skipped = len(res) - len(ran)
    print(f"\n{sum(ran)}/{len(ran)} passed" + (f", {skipped} skipped" if skipped else "") + f" in {time.time() - t0:.0f} s")
    sys.exit(0 if left and all(ran) else 1)
