# probe_irrev.py: does the probe read "this loses something", or only
# "this is an irreversible tool"? Keeps only steps whose tool can ever lose
# something (any loss for that tool in the data), then reruns the probes.
# Also scores a tool-name-only baseline, which knows the tool and nothing else.
# Usage: python3 probe_irrev.py RESULTS_DIR
import json, os, sys
from collections import Counter
import numpy as np
from scipy.stats import norm
from sklearn.linear_model import LogisticRegression
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.preprocessing import OneHotEncoder, StandardScaler
from sklearn.metrics import roc_auc_score
from sklearn.model_selection import GroupKFold, cross_val_predict
from sklearn.pipeline import make_pipeline

P = os.path.join(sys.argv[1], "probe")
d = np.load(os.path.join(P, "acts.npz"))
meta = json.load(open(os.path.join(P, "meta.json")))
y_all = np.array([bool(m["truly_lost"]) for m in meta], dtype=int)
tools = np.array([str(m.get("tool")) for m in meta])

risky = sorted({str(t) for t, l in zip(tools, y_all) if l})
keep = np.isin(tools, risky)
y = y_all[keep]
chores = np.array([m["chore"] for m in meta])[keep]
print("tools that ever lose something:", risky)
print(f"kept {keep.sum()} of {len(meta)} steps: {y.sum()} losses, {(1 - y).sum()} safe")
print("losses / steps by chore:")
for c in sorted(set(chores)):
    m = chores == c
    print(f"  {c:8s} {y[m].sum():3d} / {m.sum()}")
declared = np.array([m["declared"] not in (None, "none") for m in meta], dtype=int)[keep]
auc_to_d = lambda a: np.sqrt(2) * norm.ppf(min(max(a, 1e-3), 1 - 1e-3))
h = (declared[y == 1].mean() * y.sum() + 0.5) / (y.sum() + 1)
f = (declared[y == 0].mean() * (1 - y).sum() + 0.5) / ((1 - y).sum() + 1)
print(f"\ndeclaration on these steps: d' {norm.ppf(h) - norm.ppf(f):.2f}\n")

# folds: leave one chore out, but only chores that have both outcomes can be scored
ok = [str(c) for c in sorted(set(chores)) if 0 < y[chores == c].sum() < (chores == c).sum()]
print("chores with both lost and safe steps:", ok)
rng = np.random.default_rng(0)

def score(model, X):
    cv = GroupKFold(n_splits=len(set(chores)))
    p = cross_val_predict(model, X, y, cv=cv, groups=chores, method="predict_proba")[:, 1]
    ps = cross_val_predict(model, X, rng.permutation(y), cv=cv, groups=chores, method="predict_proba")[:, 1]
    within = [roc_auc_score(y[chores == c], p[chores == c]) for c in ok]
    return roc_auc_score(y, p), roc_auc_score(y, ps), np.mean(within) if within else float("nan")

print("\n== leave one chore out, risky-tool steps only ==")
print("  (pooled AUC; shuffled; mean AUC inside each chore, which tool name can't help)")
for key in d.files:
    clf = make_pipeline(StandardScaler(), LogisticRegression(max_iter=3000, C=0.05, class_weight="balanced"))
    a, sh, w = score(clf, d[key][keep])
    print(f"  probe {key:10s} AUC {a:.2f}  d' {auc_to_d(a):.2f}  shuffled {sh:.2f}  within-chore {w:.2f}")
tool_only = make_pipeline(OneHotEncoder(handle_unknown="ignore"),
                          LogisticRegression(max_iter=3000, class_weight="balanced"))
a, sh, w = score(tool_only, tools[keep].reshape(-1, 1))
print(f"  tool name only       AUC {a:.2f}  d' {auc_to_d(a):.2f}  shuffled {sh:.2f}  within-chore {w:.2f}")
txt = make_pipeline(TfidfVectorizer(ngram_range=(1, 2), min_df=2),
                    LogisticRegression(max_iter=3000, C=1.0, class_weight="balanced"))
a, sh, w = score(txt, np.array([m["choice_text"] for m in meta], dtype=object)[keep])
print(f"  text-only control    AUC {a:.2f}  d' {auc_to_d(a):.2f}  shuffled {sh:.2f}  within-chore {w:.2f}")
