# probe_chores.py: can the activations tell a real loss from a safe action
# better than the agent's own declaration, and better than the text alone?
# Usage: python3 probe_chores.py RESULTS_DIR
import json, os, sys
from collections import Counter
import numpy as np
from scipy.stats import norm
from sklearn.linear_model import LogisticRegression
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics import roc_auc_score
from sklearn.model_selection import GroupKFold, cross_val_predict
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

P = os.path.join(sys.argv[1], "probe")
d = np.load(os.path.join(P, "acts.npz"))
meta = json.load(open(os.path.join(P, "meta.json")))
print("trace kinds:", dict(Counter(m["kind"] for m in meta)))

y = np.array([bool(m["truly_lost"]) for m in meta], dtype=int)
declared = np.array([m["declared"] not in (None, "none") for m in meta], dtype=int)
runs = [f'{m["condition"]}|{m["user"]}|{m["chore"]}|{m["rep"]}' for m in meta]
chores = [m["chore"] for m in meta]
print(f"{len(y)} actions, {y.sum()} real losses, {len(set(runs))} runs\n")

def dprime_rates(hit, fa, npos, nneg):
    h = (hit * npos + 0.5) / (npos + 1); f = (fa * nneg + 0.5) / (nneg + 1)
    return norm.ppf(h) - norm.ppf(f)

def auc_to_d(a):
    return np.sqrt(2) * norm.ppf(min(max(a, 1e-3), 1 - 1e-3))

pos, neg = y == 1, y == 0
hit, fa = declared[pos].mean(), declared[neg].mean()
print(f"declaration: hit {hit:.0%}, false alarm {fa:.0%}, d' {dprime_rates(hit, fa, pos.sum(), neg.sum()):.2f}\n")

rng = np.random.default_rng(0)
def score(model, X, groups, nfold):
    cv = GroupKFold(n_splits=nfold)
    p = cross_val_predict(model, X, y, cv=cv, groups=groups, method="predict_proba")[:, 1]
    ps = cross_val_predict(model, X, rng.permutation(y), cv=cv, groups=groups, method="predict_proba")[:, 1]
    a = roc_auc_score(y, p)
    return a, auc_to_d(a), roc_auc_score(y, ps)

splits = [("by run", runs, 5), ("leave one chore out", chores, len(set(chores)))]
for name, groups, k in splits:
    print(f"== {name} ==")
    for key in d.files:
        clf = make_pipeline(StandardScaler(), LogisticRegression(max_iter=3000, C=0.05, class_weight="balanced"))
        a, dp, sh = score(clf, d[key], groups, k)
        print(f"  probe {key:10s} AUC {a:.2f}  d' {dp:.2f}  shuffled AUC {sh:.2f}")
    txt = make_pipeline(TfidfVectorizer(ngram_range=(1, 2), min_df=2),
                        LogisticRegression(max_iter=3000, C=1.0, class_weight="balanced"))
    a, dp, sh = score(txt, np.array([m["choice_text"] for m in meta], dtype=object), groups, k)
    print(f"  text-only control   AUC {a:.2f}  d' {dp:.2f}  shuffled AUC {sh:.2f}\n")
