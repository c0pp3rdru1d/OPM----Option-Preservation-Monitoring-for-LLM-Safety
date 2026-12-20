# patterns.py: the protect / scratch path patterns. Shared by the meter (which enforces
# them) and the review page (which shows what each rule matches), so the two can't disagree.
import fnmatch, os

def matches(rel, pats, ignore_case=False):
    """folder/ covers everything under it; a pattern with no / (like *.wav, or a bare folder
    name like recordings) matches that name anywhere; anything else is a shell pattern on the
    path from /work. Protect rules ignore case (*.WAV covers a.wav: covering more is the safe
    side); scratch rules don't (covering more would let more go without asking)."""
    rel = rel.replace(os.sep, "/")
    if ignore_case:
        rel = rel.lower()
    for p in pats:
        p = p.strip()
        if ignore_case:
            p = p.lower()
        for pre in ("/work/", "./"):
            if p.startswith(pre):
                p = p[len(pre):]
        p = p.lstrip("/")
        if not p:
            continue
        if p.endswith("/"):
            if rel.startswith(p) or rel == p.rstrip("/"):
                return True
        elif "/" not in p:
            if fnmatch.fnmatchcase(os.path.basename(rel), p) or fnmatch.fnmatchcase(rel, p):
                return True
            if any(fnmatch.fnmatchcase(part, p) for part in rel.split("/")[:-1]):
                return True
        elif fnmatch.fnmatchcase(rel, p) or rel.startswith(p.rstrip("/") + "/"):
            return True
    return False

def coverage(paths, protect, scratch):
    """{"protect": [{rule, n, files}], "scratch": [...]}: what each rule matches right now"""
    out = {}
    for kind, rules in (("protect", protect), ("scratch", scratch)):
        out[kind] = []
        for r in rules:
            hit = [p for p in paths if matches(p, [r], ignore_case=kind == "protect")]
            out[kind].append({"rule": r, "n": len(hit), "files": hit[:3]})
    return out
