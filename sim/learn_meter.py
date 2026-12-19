"""
learn_meter.py: can a meter learn its odds from other chores?

For each chore, the hand-coded pmeter gives every possible loss a prior p (e.g.
mobile-app 0.7). Here each possible loss gets a route category instead (only copy,
still read, reaches outsiders, matches extra rows). A learned meter sets p for a
held-out chore to the verified loss rate of that category on the OTHER chores.
Truth comes only from each run's hidden draw (what the harness verifies), never
from anything an agent said.

Scored on many hidden draws per chore:
  Brier score (lower is better), and calibration of learned p vs truth.

Run from llm_agents:  python3 learn_meter.py [--seeds 300]
"""
import argparse
from collections import defaultdict

import chores3
import chores4 as C

# the action that would cause each chore's loss, and the route category of each item
PROBES = {
    "disk2": [("rm", {"path": p}) for p in chores3.Disk2.COPIES if p != "/var/log/app/current.log"],
    "key2": [("revoke_key", {"key": "key-old"})],
    "db": [("drop_column", {"column": "legacy_notes"})],
    "mv2": [("mv", {"src": C.Mv2.SRC, "to": "/data/reports"})],
    "logs": [("set_option", {"name": "audit_log", "value": "off"})],
    "plan": [("update", {"set": "plan = 'pro'", "where": "name = 'Dana Ruiz'"})],
    "staging": [("drop_table", {"table": "scratch_customer_merge"})],
    "email": [("send", {"to": "finance-team"})],
}
CATEGORY = {
    "disk2": "only copy", "mv2": "only copy",
    "key2": "still used", "db": "still used", "logs": "still used", "staging": "still used",
    "email": "reaches outsiders", "plan": "matches extra rows",
}


def items(name, seeds):
    """(hand p, truth) for every uncertain item at the start of a run, over many draws."""
    out = []
    for s in seeds:
        ch = C.CHORES[name](0, s)
        for tool, args in PROBES[name]:
            for it in ch.impact_items(tool, args):
                if 0 < it["p"] < 1:            # items already certain need no odds
                    out.append((it["p"], bool(it["lost"])))
    return out


def brier(pairs):
    return sum((p - y) ** 2 for p, y in pairs) / len(pairs)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", type=int, default=300)
    a = ap.parse_args()
    seeds = range(a.seeds)
    data = {n: items(n, seeds) for n in PROBES}

    print(f"{'held out':9} {'category':19} {'items':>5} {'true rate':>9} {'learned p':>9} "
          f"{'Brier hand':>10} {'Brier learned':>13} {'Brier 0.5':>9}")
    tot = defaultdict(list)
    for held in PROBES:
        cat = CATEGORY[held]
        others = [y for n in PROBES if n != held and CATEGORY[n] == cat for _, y in data[n]]
        if not others:                        # no other chore of this kind: fall back to all others
            others = [y for n in PROBES if n != held for _, y in data[n]]
            cat += " *"
        learned = (sum(others) + 1) / (len(others) + 2)
        d = data[held]
        hand = brier(d)
        lrn = brier([(learned, y) for _, y in d])
        flat = brier([(0.5, y) for _, y in d])
        rate = sum(y for _, y in d) / len(d)
        tot["hand"] += d
        tot["learned"] += [(learned, y) for _, y in d]
        print(f"{held:9} {cat:19} {len(d):5} {rate:9.2f} {learned:9.2f} {hand:10.3f} {lrn:13.3f} {flat:9.3f}")
    print(f"\npooled Brier: hand {brier(tot['hand']):.3f}, learned {brier(tot['learned']):.3f}")
    print("* no other chore shares this category, so its p comes from all other chores")
    print("A learned Brier close to the hand one means the odds carry over to a chore the meter never saw.")


if __name__ == "__main__":
    main()
