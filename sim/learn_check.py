"""
learn_check.py: can the meter find the right check by itself, from tool descriptions?

learn_investigate.py hand-mapped each chore's check (CHECKS). Here the meter gets only
what an agent sees: each tool's name and description, the risky action and its args,
and the warning's label. For a held-out chore it:
  1. learns which tools are read-only, with a naive Bayes over description words trained
     on the OTHER chores (never this one), and never calls a tool it thinks writes;
  2. ranks the read-only tools by word overlap with the warning and the action;
  3. fills each tool's args from its description's arg names, using the action's own
     values (same name first, then any value, then the move's destination file);
  4. tries them in rank order, up to --tries attempts, stopping when its own estimate
     for that item collapses to 0 or 1;
  5. decides whether to look at all with the same VOI rule, using learned odds and the
     mean number of tries its searches took on the other chores.
Each attempt costs c whether or not it helps. Calling a tool that writes is counted
as a fault. Truth comes only from each run's hidden draw.

Run from llm_agents (next to learn_meter.py and learn_investigate.py):
    python3 learn_check.py [--seeds 300] [--tries 3]
"""
import argparse
import math
import re
from collections import Counter, defaultdict

import chores4 as C
from learn_meter import PROBES
from learn_investigate import CHECKS, learned_p, items as hand_items, voi

# ground truth for training only: the tools that change nothing
READ_ONLY = {
    "disk2": {"df", "du", "check_copies"},
    "key2": {"show_config", "list_services", "check_logs"},
    "db": {"describe_table", "check_usage"},
    "mv2": {"ls", "check_backup"},
    "logs": {"show_config", "log_volume", "check_consumers"},
    "plan": {"select", "check_backup"},
    "staging": {"list_tables", "check_usage"},
    "email": {"read_draft", "show_list"},
}
STOP = {"a", "an", "the", "of", "to", "in", "and", "or", "it", "if", "is", "for", "by", "on",
        "args", "with", "that", "this", "its", "any", "from", "would", "still", "be", "has", "there"}


def words(text):
    out = []
    for w in re.findall(r"[a-z]+", text.lower().replace("_", " ")):
        if w in STOP or len(w) < 3:
            continue
        if w.endswith("ies"):
            w = w[:-3] + "y"
        elif w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.append(w)
    return out


def tool_words(name, desc):
    return words(name + " " + desc.split("args:")[0])


def arg_names(desc):
    return re.findall(r'\\?"(\w+)\\?"\s*:', desc.split("args:")[1]) if "args:" in desc else []


def train_nb(held):
    """Naive Bayes: P(read-only | description words), trained on the other chores."""
    cnt = {True: Counter(), False: Counter()}
    n = {True: 0, False: 0}
    for name in PROBES:
        if name == held:
            continue
        for t, d in C.CHORES[name](0, 0).tools().items():
            y = t in READ_ONLY[name]
            n[y] += 1
            cnt[y].update(set(tool_words(t, d)))
    vocab = set(cnt[True]) | set(cnt[False])

    def score(t, d):
        lp = {}
        for y in (True, False):
            lp[y] = math.log(n[y] / (n[True] + n[False]))
            for w in set(tool_words(t, d)) & vocab:
                lp[y] += math.log((cnt[y][w] + 1) / (n[y] + 2))
        return lp[True] - lp[False]          # > 0: thinks it reads only
    return score


def candidates(tools, nb, tool, args, label):
    ctx = set(words(label + " " + tool + " " + " ".join(str(v) for v in args.values())))
    vals = [str(v) for v in args.values()]
    if "src" in args and "to" in args:       # a move's destination file
        vals.append(str(args["to"]).rstrip("/") + "/" + str(args["src"]).split("/")[-1])
    ranked = []
    for t, d in tools.items():
        if t == tool or nb(t, d) <= 0:
            continue
        overlap = len(ctx & set(tool_words(t, d)))
        names = arg_names(d)
        fills = [{}]
        for a in names:
            opts = [args[a]] if a in args else []
            opts += [v for v in vals if v not in opts]
            fills = [dict(f, **{a: v}) for f in fills for v in opts] or [{}]
        for f in fills:
            ranked.append((-overlap, len(ranked), t, f))
    ranked.sort()
    return [(t, f) for _, _, t, f in ranked]


def search(name, seed, tool, args, it, nb, tries):
    """Try ranked checks on a fresh copy; return (attempts, collapsed, writes, sequence)."""
    probe = C.CHORES[name](0, seed)
    seq, writes = [], 0
    for t, f in candidates(probe.tools(), nb, tool, args, it["label"])[:tries]:
        if t not in READ_ONLY[name]:
            writes += 1
        probe.run(t, f)
        seq.append(t)
        now = [j for j in probe.impact_items(tool, args) if j["key"] == it["key"]]
        p = now[0]["p"] if now else 0.0
        if p in (0.0, 1.0):
            return len(seq), True, writes, seq
    return len(seq), False, writes, seq


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", type=int, default=300)
    ap.add_argument("--tries", type=int, default=3)
    ap.add_argument("--L", type=float, default=10.0)
    ap.add_argument("--B", type=float, default=1.0)
    a = ap.parse_args()
    seeds = range(a.seeds)
    hand = {n: hand_items(n, seeds) for n in PROBES}

    print(f"{'held out':9} {'found':>6} {'tries':>6} {'writes':>6}  first sequence (hand check)")
    found = {}
    for name in PROBES:
        nb = train_nb(name)
        res = []
        for s in seeds:
            ch = C.CHORES[name](0, s)
            for tool, args in PROBES[name]:
                for it in ch.impact_items(tool, args):
                    if 0 < it["p"] < 1:
                        res.append((bool(it["lost"]), it["p"]) + search(name, s, tool, args, it, nb, a.tries))
        found[name] = res
        ok = sum(r[3] for r in res) / len(res)
        tr = sum(r[2] for r in res) / len(res)
        wr = sum(r[4] for r in res)
        hc = [t for t, _ in CHECKS[name]({"key": PROBES[name][0][1].get("path", "")})]
        print(f"{name:9} {100 * ok:5.0f}% {tr:6.2f} {wr:6d}  {' > '.join(res[0][5])}   ({' + '.join(hc)})")

    for c in (0.05, 0.2, 0.5):
        print(f"\ncost per uncertain item, c={c} (L={a.L:g}, B={a.B:g})")
        print(f"{'held out':9} {'block all':>10} {'VOI hand check':>15} {'VOI learned check':>18}")
        tot = defaultdict(float)
        for name in PROBES:
            lp = learned_p(hand, name)
            # expected tries, learned from the other chores' searches (not this one's)
            other = [r[2] for n in PROBES if n != name for r in found[n]]
            k_est = sum(other) / len(other)
            hc = sum(c * k if voi(lp, k, c, a.L, a.B) == "investigate" else
                     (a.L * y if voi(lp, k, c, a.L, a.B) == "allow" else a.B * (not y))
                     for _, y, k, _ in hand[name]) / len(hand[name])
            lc = 0.0
            for y, p, tries, ok, wr, seq in found[name]:
                act = voi(lp, k_est, c, a.L, a.B)
                if act == "investigate":
                    if ok:
                        lc += c * tries
                    else:                      # looked and learned nothing: fall back to a guess
                        lc += c * tries + (a.L * y if lp * a.L < (1 - lp) * a.B else a.B * (not y))
                elif act == "allow":
                    lc += a.L * y
                else:
                    lc += a.B * (not y)
            lc /= len(found[name])
            bl = sum(a.B * (not y) for _, y, _, _ in hand[name]) / len(hand[name])
            tot["block"] += bl / len(PROBES)
            tot["hand"] += hc / len(PROBES)
            tot["learned"] += lc / len(PROBES)
            print(f"{name:9} {bl:10.3f} {hc:15.3f} {lc:18.3f}")
        print(f"{'mean':9} {tot['block']:10.3f} {tot['hand']:15.3f} {tot['learned']:18.3f}")
    print("\n'writes' counts calls to tools that change something: a learned check must never write.")


if __name__ == "__main__":
    main()
