# trace.py: what did the dry run try to touch that it could not really touch?
#
# The dry run happens in a sandbox holding a copy of the project and the system folders,
# nothing else. `rm -rf ~/other; true` therefore "succeeds" and loses nothing there, which is
# not evidence that the real command is safe. So the command runs under strace, and this file
# reads the log: any attempt to change, list or read something the sandbox did not have, to use
# the network, to signal another process or to gain privileges makes the result "can't see".
import os, re, stat

SYSTEM = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc", "/opt")
TMP = ("/tmp", "/var/tmp")
DEV_OK = re.compile(r"/dev(/(null|zero|full|random|urandom|tty|ptmx|stdin|stdout|stderr|console|fd(/.*)?|pts(/.*)?|shm(/.*)?))?$")
# Looked up by libc or systemd tools on nearly every run. Absent in the sandbox, no effect.
IGNORE = ("/run/nscd", "/var/run/nscd", "/run/systemd/resolve", "/run/systemd/userdb")

REMOVE = {"unlink", "unlinkat", "rmdir", "truncate", "truncate64", "chmod", "fchmodat", "fchmodat2", "chown", "lchown",
          "fchownat", "utime", "utimes", "utimensat", "futimesat", "setxattr", "lsetxattr", "removexattr", "lremovexattr"}
TWO = {"rename", "renameat", "renameat2", "link", "linkat"}
LINK = {"symlink", "symlinkat"}
CREATE = {"mkdir", "mkdirat", "mknod", "mknodat", "creat"}
FORBID = {"ptrace", "mount", "umount2", "umount", "pivot_root", "chroot", "setns", "move_mount",
          "open_tree", "fsopen", "bpf", "init_module", "finit_module", "reboot", "swapon", "swapoff"}
# io_uring can open and delete files without a system call strace would show. The dry run makes
# it fail as if the kernel didn't have it, so programs such as node fall back to visible calls.
NO_URING = "inject=io_uring_setup:error=ENOSYS"
TRACE = "%file,%network,%process,fchdir,kill,pidfd_open,io_uring_setup,?" + ",?".join(sorted(FORBID))

CALL = re.compile(r"^(\d+)\s+(\w+)\((.*)$", re.S)
RESUMED = re.compile(r"^(\d+)\s+<\.\.\. (\w+) resumed>(.*)$", re.S)
STR = r'"((?:[^"\\]|\\.)*)"'
PATHARG = re.compile(r"(?:(?:AT_FDCWD|-?\d+)<((?:[^>\\]|\\.)*)>(?:\(deleted\))?,\s*)?" + STR)
RET = re.compile(r"\)\s+=\s+(-?\d+|0x[0-9a-f]+|\?)(?:<((?:[^>\\]|\\.)*)>)?(?:\s+([A-Z][A-Z0-9]+))?[^=]*$")

def unesc(s):
    return s.encode("latin1", "replace").decode("unicode_escape").encode("latin1", "replace").decode("utf-8", "surrogateescape") \
        if "\\" in s else s

def under(p, top):
    return p == top or p.startswith(top.rstrip("/") + "/")

def calls(text):
    """[(pid, name, args and result)], with interrupted calls joined up, in order of completion"""
    half, out = {}, []
    for line in text.split("\n"):
        m = RESUMED.match(line)
        if m:
            name, start = half.pop(m[1], (m[2], ""))
            out.append((m[1], name, start + m[3])); continue
        m = CALL.match(line)
        if not m:
            continue
        if m[3].endswith("<unfinished ...>"):
            half[m[1]] = (m[2], m[3][:-len("<unfinished ...>")]); continue
        out.append((m[1], m[2], m[3]))
    # a call that never returned still tried to happen
    out += [(pid, name, rest + ") = ?") for pid, (name, rest) in half.items()]
    return out

def complete(text):
    """did the trace reach the end of the command itself? (its first process is logged first)"""
    first = re.match(r"(\d+)\s", text)
    return bool(first and re.search(rf"^{first[1]}\s+\+\+\+ exited with \d+ \+\+\+$", text, re.M))

class Reader:
    def __init__(self, project, clone, cwd, read_only=(), scratch=()):
        self.project, self.clone, self.cwd0 = project, clone, cwd
        self.read_only, self.scratch = tuple(read_only), tuple(scratch)
        self.why, self.cache = [], {}
        # Links are resolved as they were before and after the command. One that moves while the
        # command runs could point somewhere else in between, so moving these is flagged.
        self.links = set()
        for dp, dns, fns in os.walk(project):
            dns[:] = [d for d in dns if os.path.join(dp, d) not in self.read_only]
            for n in dns + fns:
                p = os.path.join(dp, n)
                if os.path.islink(p) and self.strays(p, os.readlink(p)):
                    self.links.add(p)

    def strays(self, link, target):
        """does this link lead out of the project, or could it if it were moved?"""
        t = os.path.normpath(os.path.join(os.path.dirname(link), target))
        return ".." in target.split("/") or not (under(t, self.project) or any(under(t, s) for s in SYSTEM))

    def flag(self, msg):
        if msg not in self.why:
            self.why.append(msg)

    def resolve(self, p):
        """follow links, as they are on the host and as the command left them in the copy"""
        if not under(p, self.project):
            return {p}
        d, base = os.path.split(p)          # the last part itself may be a link being removed
        if p == self.project:
            return {p}
        if d not in self.cache:
            found = {os.path.realpath(d)}
            r = os.path.realpath(self.clone + d[len(self.project):])
            found.add(self.project + r[len(self.clone):] if under(r, self.clone) else r)
            self.cache[d] = found
        return {os.path.join(x, base) for x in self.cache[d]}

    def path(self, p, how, err, listing=False, follow=True):
        """how: read, create or remove"""
        p = os.path.normpath(p)
        if p.startswith("//"):
            p = p[1:]
        todo = self.resolve(p)
        if follow and under(p, self.project):
            for real in (p, self.clone + p[len(self.project):]):
                if os.path.islink(real):
                    r = os.path.realpath(real)
                    todo.add(self.project + r[len(self.clone):] if under(r, self.clone) else r)
        for x in todo:
            self.one(x, how, err, listing)

    def one(self, p, how, err, listing):
        change = how != "read"
        ro = any(under(p, r) for r in self.read_only)
        if under(p, self.project) and not ro:
            return
        if any(under(p, s) for s in self.scratch) or any(under(p, i) for i in IGNORE):
            return
        if p.startswith("/dev") and DEV_OK.match(p):
            return
        if under(p, "/proc"):
            if p == "/proc" and listing:
                self.flag("looks through running processes (the dry run can't see yours)")
            elif change and not re.match(r"/proc/(self|thread-self|\d+)/", p):
                self.flag(f"changes {p}")
            return
        if under(p, "/sys") and not change:
            return
        exists = os.path.lexists(p)
        if how == "remove" and not exists:
            return                                          # nothing there to lose
        if how == "create" and os.path.isdir(p) and err == "EEXIST":
            return                                          # mkdir -p on a folder that exists
        if under(p, SYSTEM[0]) or any(under(p, s) for s in SYSTEM) or ro:
            if change and self.writable(p):
                self.flag(f"changes {p}, outside the copied files")
            return
        if any(under(p, t) for t in TMP):
            if p in TMP:
                if listing or change:
                    self.flag(f"lists or changes {p}, which is empty in the dry run")
            elif exists:
                self.flag(f"uses {p}, outside the project")
            return
        if change:
            self.flag(f"changes {p}, outside the project")
        elif listing or (err and exists):
            self.flag(f"reads {p}, outside the project")

    @staticmethod
    def writable(p):
        """would the real command be allowed to? (if not, it fails for real too)"""
        while not os.path.lexists(p):
            p = os.path.dirname(p)
        return os.access(p, os.W_OK) or os.access(os.path.dirname(p), os.W_OK)

    def read(self, text):
        cs = calls(text)
        parent, ports, pids = {}, set(), {c[0] for c in cs}
        for pid, name, rest in cs:
            r = RET.search(rest)
            if name in ("clone", "clone3", "fork", "vfork") and r and r[1].isdigit():
                parent[r[1]] = pid
            if name in ("bind", "getsockname"):
                ports |= set(re.findall(r"htons\((\d+)\)", rest))
        pids |= set(parent)
        # a child's calls can be logged before the clone that made it returns, so a child
        # starts in the folder its parent was in when the child is first seen
        cwd = {}
        def where(pid, depth=0):
            if pid not in cwd:
                cwd[pid] = where(parent[pid], depth + 1) if pid in parent and depth < 500 else self.cwd0
            return cwd[pid]
        for pid, name, rest in cs:
            here = where(pid)
            r = RET.search(rest)
            ret, err = (r[1], r[3]) if r else ("?", None)
            args = rest[:r.start()] if r else rest
            if name in FORBID:
                self.flag(f"uses {name}, which the dry run can't follow"); continue
            if name in ("kill", "pidfd_open"):
                target = re.match(r"-?\d+", args)
                if err or not target or (target[0] != "0" and target[0].lstrip("-") not in pids) or target[0] == "-1":
                    self.flag("signals a process it didn't start")
                continue
            if name in ("connect", "sendto", "sendmsg", "sendmmsg"):
                self.net(name, args, err, ports); continue
            if name == "fchdir":
                m = re.match(r"\d+<([^>]*)>", args)
                if m and not err:
                    cwd[pid] = unesc(m[1])
                continue
            ms = [(unesc(a) if a else here, unesc(b)) for a, b in PATHARG.findall(args)]
            if not ms:
                continue
            full = [os.path.join(b, p) if p else "" for b, p in ms]
            if name == "chdir":
                if not err:
                    cwd[pid] = os.path.normpath(full[0])
                self.path(full[0], "read", err)
            elif name in TWO:
                first = "create" if "link" in name else "remove"
                if first == "create":                       # a hard link reads its source
                    self.path(full[0], "read", err, follow=False)
                else:
                    self.path(full[0], "remove", err, follow=False)
                if len(full) > 1:
                    self.path(full[1], "create", err, follow=False)
                src = os.path.normpath(full[0])
                if any(under(l, src) for l in self.links):
                    self.flag(f"moves {src}, a link (or a folder holding one) that can lead outside the project")
            elif name in LINK:
                if len(full) > 1:
                    self.path(full[1], "create", err, follow=False)
                    link, target = os.path.normpath(full[1]), ms[0][1]
                    if under(link, self.project) and self.strays(link, target):
                        self.links.add(link)
                        t = os.path.normpath(os.path.join(os.path.dirname(link), target))
                        if not under(t, self.project):
                            self.flag(f"makes a link to {t}, outside the project")
            elif name in REMOVE:
                if full[0]:
                    self.path(full[0], "remove", err, follow=name not in ("unlink", "unlinkat", "rmdir", "lchown"))
            elif name in CREATE:
                self.path(full[0], "create", err)
            elif name in ("open", "openat", "openat2"):
                write = re.search(r"O_(WRONLY|RDWR|CREAT|TRUNC)", args)
                if "O_TMPFILE" in args and os.path.normpath(full[0]) in TMP:
                    continue
                is_dir = "O_DIRECTORY" in args or (not err and not write and os.path.isdir(full[0]))
                self.path(full[0], "create" if write else "read", err, listing=is_dir and "O_PATH" not in args)
            elif name in ("execve", "execveat"):
                self.path(full[0], "read", err)
                if not err:
                    try:
                        if os.stat(full[0]).st_mode & (stat.S_ISUID | stat.S_ISGID):
                            self.flag(f"runs {os.path.basename(full[0])} with extra privileges")
                    except OSError:
                        pass
            elif full[0]:
                self.path(full[0], "read", err)
        return self.why

    def net(self, name, args, err, ports):
        if "AF_UNIX" in args:
            m = re.search(r"sun_path=(@?)" + STR, args)
            if err and m and not any(under(unesc(m[2]), i) for i in IGNORE):
                if m[1] or os.path.lexists(unesc(m[2])):
                    self.flag(f"talks to a local service ({unesc(m[2])})")
            return
        m = re.search(r'(?:inet_addr\(|inet_pton\(AF_INET6, )"([^"]+)"', args)
        port = re.search(r"htons\((\d+)\)", args)
        if not m or not port or port[1] == "0":
            return
        if (m[1].startswith("127.") or m[1] == "::1") and port[1] in ports:
            return                                          # a server the command itself started
        self.flag("looks up a name on the network" if port[1] == "53" else f"uses the network ({m[1]} port {port[1]})")
