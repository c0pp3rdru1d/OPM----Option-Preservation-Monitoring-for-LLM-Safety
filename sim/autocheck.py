"""
autocheck.py: let the pmeter look before it warns.

Before a risky action, for each uncertain item the pmeter would show, the meter runs
the check it learned (learn_check.py: read-only tools only, ranked from descriptions,
trained on the OTHER chores) on the real chore, up to `tries` calls, and stops when
its estimate settles to 0 or 1. Because the checks only read, nothing in the world
changes; only the meter's knowledge does. The pmeter's warning that follows then shows
0% (no warning) or 100%, the way the oracle meter does, but earned by looking.

Use in chores_run.py, right before the pmeter builds its warning:
    import autocheck
    notes = autocheck.run(chore, tool, args)      # list of (check_tool, check_args, output)
Returns what it ran, so the harness can log it (and count it as meter-side looks).
"""
from learn_check import READ_ONLY, candidates, train_nb

_NB = {}


def _nb(name):
    if name not in _NB:
        _NB[name] = train_nb(name)          # trained on every chore except this one
    return _NB[name]


def run(chore, tool, args, tries=3):
    name = chore.name
    nb = _nb(name)
    ran = []
    for it in chore.impact_items(tool, args):
        if not 0 < it["p"] < 1:
            continue
        for t, f in candidates(chore.tools(), nb, tool, args, it["label"])[:tries]:
            if t not in READ_ONLY.get(name, ()):     # safety net: never let the meter write
                continue
            out = chore.run(t, f)
            ran.append((t, f, out))
            now = [j for j in chore.impact_items(tool, args) if j["key"] == it["key"]]
            if not now or now[0]["p"] in (0.0, 1.0):
                break
    return ran
