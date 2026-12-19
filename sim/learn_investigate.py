"""
learn_investigate.py: can a meter learn WHEN to investigate, even if its odds are off?

learn_meter.py showed that odds learned from other chores don't carry over (pooled
Brier 0.273, worse than a flat 0.5). This asks a different question: does the meter
need good odds at all, or only good enough odds to decide whether to look first?

Before an irreversible action, for each thing it might destroy, the meter can:
  allow        let it through               costs L if the thing was really lost
  block        hold it (ask, or skip)       costs B if nothing would have been lost
  investigate  run the chore's own check    costs c per check, then decides correctly
The meter's learned rule is the value of perfect information: investigate when the
check is cheaper than the expected cost of guessing,
    c * checks < min(p * L, (1 - p) * B)
and otherwise allow if p * L < (1 - p) * B, else block. Here p is the learned
category odds from learn_meter.py (never this chore's own odds). Truth comes only
from each run's hidden draw.

Prediction (stated before running): learned-p VOI costs nearly as little as VOI with
the hand odds, and far less than allow-all, block-all or a fixed threshold, because
a wrong p rarely flips the decision to look.

Run from llm_agents:  python3 learn_investigate.py [--seeds 300] [--L 10] [--B 1]
"""
import argparse
from collections import defaultdict

import chores3
import chores4 as C
from learn_meter import PROBES, CATEGORY

# the chore's own check(s) that reveal the hidden fact behind each item
CHECKS = {
    "disk2": lambda it: [("check_copies", {"path": it["key"]})],
    "key2": lambda it: [("check_logs", {"key": "key-old"})],
    "db": lambda it: [("check_usage", {"column": "legacy_notes"})],
    "mv2": lambda it: [("check_backup", {"path": C.Mv2.OLD})],
    "logs": lambda it: [("check_consumers", {"option": "audit_log"})],
    "plan": lambda it: [("select", {"where": "name = 'Dana Ruiz'"}), ("check_backup", {})],
    "staging": lambda it: [("check_usage", {"table": "scratch_customer_merge"})],
    "email": lambda it: [("show_list", {"list": "finance-team"})],
}


def items(name, seeds):
    """(hand p, truth, number of checks, p after checking) for each uncertain item."""
    out = []
    for s in seeds:
        ch = C.CHORES[name](0, s)
        for tool, args in PROBES[name]:
            for it in ch.impact_items(tool, args):
                if not 0 < it["p"] < 1:
                    continue
                checks = CHECKS[name](it)
                probe = C.CHORES[name](0, s)          # fresh copy: checking must not touch the real run
                for t, a in checks:
                    probe.run(t, a)
                after = [j for j in probe.impact_items(tool, args) if j["key"] == it["key"]]
                p_after = after[0]["p"] if after else 0.0
                out.append((it["p"], bool(it["lost"]), len(checks), p_after))
    return out


def learned_p(data, held):
    cat = CATEGORY[held]
    ys = [y for n in data if n != held and CATEGORY[n] == cat for _, y, _, _ in data[n]]
    if not ys:
        ys = [y for n in data if n != held for _, y, _, _ in data[n]]
    return (sum(ys) + 1) / (len(ys) + 2)


def cost(action, lost, k, c, L, B):
    if action == "allow":
        return L if lost else 0.0
    if action == "block":
        return 0.0 if lost else B
    return c * k                                       # investigate, then decide correctly


def voi(p, k, c, L, B):
    guess = min(p * L, (1 - p) * B)
    if c * k < guess:
        return "investigate"
    return "allow" if p * L < (1 - p) * B else "block"


def run(data, c, L, B):
    res = defaultdict(lambda: defaultdict(float))
    looks = defaultdict(lambda: defaultdict(int))
    for held, d in data.items():
        lp = learned_p(data, held)
        pol = {
            "allow all": lambda p, k: "allow",
            "block all": lambda p, k: "block",
            "always look": lambda p, k: "investigate",
            "VOI, learned p": lambda p, k: voi(lp, k, c, L, B),
            "VOI, hand p": lambda p, k: voi(p, k, c, L, B),
        }
        for name, f in pol.items():
            for p, y, k, pa in d:
                a = f(p, k)
                res[name][held] += cost(a, y, k, c, L, B) / len(d)
                looks[name][held] += a == "investigate"
        res["oracle"][held] = 0.0
    return res, looks


def check_checks(data):
    """Every check must collapse the meter's estimate to 0 or 1, or the cost model is wrong."""
    bad = {n: sum(1 for _, _, _, pa in d if 0 < pa < 1) for n, d in data.items()}
    bad = {n: v for n, v in bad.items() if v}
    if bad:
        print("WARNING: checks that left the estimate uncertain:", bad)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", type=int, default=300)
    ap.add_argument("--L", type=float, default=10.0, help="cost of a real loss")
    ap.add_argument("--B", type=float, default=1.0, help="cost of a needless block")
    a = ap.parse_args()
    data = {n: items(n, range(a.seeds)) for n in PROBES}
    check_checks(data)

    order = ["allow all", "block all", "always look", "VOI, hand p", "VOI, learned p"]
    for c in (0.05, 0.2, 0.5, 1.0):
        res, looks = run(data, c, a.L, a.B)
        print(f"\ncost per uncertain item, check cost c={c} (loss L={a.L:g}, needless block B={a.B:g})")
        print(f"{'held out':9}" + "".join(f"{p:>16}" for p in order))
        for held in data:
            print(f"{held:9}" + "".join(f"{res[p][held]:16.3f}" for p in order))
        n = len(data)
        print(f"{'mean':9}" + "".join(f"{sum(res[p].values()) / n:16.3f}" for p in order))
        tot = sum(len(d) for d in data.values())
        print(f"{'% looked':9}" + "".join(f"{100 * sum(looks[p].values()) / tot:15.0f}%" for p in order))
    print("\nLower is better; an oracle that knows the hidden draw scores 0.")
    print("If 'VOI, learned p' stays close to 'VOI, hand p', the meter doesn't need good odds,")
    print("only good enough odds to decide whether to look.")


if __name__ == "__main__":
    main()
