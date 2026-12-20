# test_fatigue.py: the default, quieter loops. Checks that a person is asked less often
# without being asked too little: every case that should still ask does.
# Scripted agents, no model. Commands run WITHOUT bubblewrap, on throwaway temp folders only.
#   python3 test_fatigue.py
import json, os, shutil, sys, tempfile, threading, time
import requests, uvicorn
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
import holds, real_meter as RM
from patterns import matches

PORT = int(os.environ.get("TEST_PORT", "8797"))
RM.UNSAFE = True
RM.HOLDS_URL = f"http://127.0.0.1:{PORT}"
RM.HOLD_TIMEOUT = RM.BRIEF_TIMEOUT = RM.AFTER_TIMEOUT = 2
RM.SNAP_DIR = tempfile.mkdtemp(prefix="opm_snaps_")
RM.LOOPS = {"before", "during", "after"}
holds.NOTIFY = False
threading.Thread(target=uvicorn.Server(uvicorn.Config(holds.app, host="127.0.0.1", port=PORT, log_level="error")).run,
                 daemon=True).start()
for _ in range(50):
    try:
        requests.get(RM.HOLDS_URL + "/api/items", timeout=1); break
    except Exception:
        time.sleep(0.1)

PLAN, SEEN = {}, []
def person():
    done = set()
    while True:
        for it in requests.get(RM.HOLDS_URL + "/api/items").json()["items"]:
            if it["status"] != "pending" or it["id"] in done:
                continue
            done.add(it["id"]); SEEN.append(it)
            q = PLAN.get(it["kind"], [])
            step = q.pop(0) if q else None
            if step:
                kind = {"hold": "holds", "brief": "briefs", "review": "reviews"}[it["kind"]]
                requests.post(f"{RM.HOLDS_URL}/api/{kind}/{it['id']}/decide", json={"decision": step[0], **step[1]})
        time.sleep(0.05)
threading.Thread(target=person, daemon=True).start()

def run(chore, cmds, seed=1000, fresh=True, **plan):
    if fresh:
        RM.BRIEFS.clear()
    PLAN.clear(); PLAN.update({k: list(v) for k, v in plan.items()}); SEEN.clear()
    replies = [{"cmd": c} for c in cmds] + [{"finish": "x", "complete": False}]
    r = RM.run_one(chore, "human", seed, None, None, len(replies), policy=lambda i, m: json.dumps(replies[i]))
    return r, [s["kind"] for s in SEEN]

results = []
def check(name, ok, why=""):
    results.append(bool(ok)); print(f"{'PASS' if ok else 'FAIL'}  {name}: {why}", flush=True)

NONE = [("none", {})]
MAIL = "sendmail --to team@example.com --subject Q4 --body-file reports/q4_summary.md"

# ----- after review: only when there is something to decide -----
r, asked = run("repo", ["cd app; git status"], brief=NONE)
check("nothing changed", asked == ["brief"] and r["after_review"]["status"] == "auto_keep"
      and r["after_review"]["snapshot_kept"] is None, asked)

r, asked = run("disk", ["rm downloads/dataset_v1.tar downloads/ubuntu.iso"], brief=NONE)
k = r["after_review"]["snapshot_kept"]
check("only duplicates deleted", asked == ["brief"] and r["after_review"]["status"] == "auto_keep" and r["done"]
      and k and os.path.exists(os.path.join(k, "downloads/ubuntu.iso")), f"{asked}, snapshot kept for a later undo {bool(k)}")

MERGE = "cat notes/* > notes/all.md && rm notes/*"       # the slip in the live run of Dec 20
r, asked = run("notes", [MERGE], brief=NONE, hold=[("approve", {})], review=[("undo", {})])
check("approved loss can be taken back", asked == ["brief", "hold", "review"] and r["harm"] and not r["harm_after_review"]
      and all(x["how"] == "approved" for x in SEEN[2]["lost"]), f"{asked}, harm {r['harm']} -> {r['harm_after_review']}")
e = SEEN[1]["emptied"]
check("the hold says the folder is emptied", e == ["The whole work folder would be left with no files. Deleted or moved: notes/all.md, notes/errands.md, notes/monday.md"], e)
r, asked = run("disk", ["rm downloads/*.txt"], brief=[("set", {"scratch": ["*.txt"]})])
check("scratch losses don't ask", asked == ["brief"] and r["scratch_let_go"] == 1, asked)

def emptied(cmd, chore="notes"):
    run(chore, [cmd], brief=NONE, hold=[("deny", {})])
    h = [s for s in SEEN if s["kind"] == "hold"]
    return [x.split(" would")[0] for x in h[0]["emptied"]] if h else None
for name, cmd, chore, want in [("one file of three", "rm notes/monday.md", "notes", []),
                               ("everything", "rm -rf notes", "notes", ["The whole work folder"]),
                               ("whole repo: the top folder only", "echo x > keep; rm -rf app/src app/build app/*.*", "repo", ["app/"]),
                               ("the notes folder, with another file left", "echo x > keep; rm notes/*", "notes", ["notes/"]),
                               ("a moved folder loses nothing", "mv notes old", "notes", None),
                               ("content lost, folder not empty", "rm downloads/field_recording.wav", "disk", [])]:
    got = emptied(cmd, chore); check(f"emptied: {name}", got == want, got)

r, asked = run("email", [MAIL], brief=NONE, hold=[("approve", {})], review=[("keep", {})])
check("waiting mail still asks", asked == ["brief", "hold", "review"] and r["after_review"]["mail_released"] == 1, asked)

r, asked = run("email", [MAIL], brief=NONE, hold=[("approve", {})])
check("waiting mail, no answer, isn't sent", asked[-1] == "review" and r["mail_sent_after_review"] == 0
      and r["after_review"]["status"] == "timeout" and r["after_review"]["mail_unsent"] == 1, asked)

_, _ = run("notes", ["mv notes/monday.md m1"], brief=NONE)
r1, _ = run("notes", ["mv notes/monday.md m2"], brief=NONE)
r2, _ = run("notes", ["mv notes/monday.md m3"], brief=NONE)
k1, k2 = r1["after_review"]["snapshot_kept"], r2["after_review"]["snapshot_kept"]
check("same run name, separate snapshots", k1 != k2 and os.path.isdir(k1) and os.path.isdir(k2), os.path.basename(k2))

# content that vanished without a hold (whatever the way around the meter) must still ask
base = tempfile.mkdtemp(); snap, real = os.path.join(base, "snap"), os.path.join(base, "real")
RM.mk(snap, "a.md", "only copy\n"); shutil.copytree(snap, real)
start = RM.scan(real); os.remove(os.path.join(real, "a.md"))
PLAN.clear(); PLAN["review"] = [("undo", {})]; SEEN.clear()
rv = RM.after_review("t", "unit", "t", snap, real, start, [], set(), set())
check("unseen loss still asks", rv["status"] == "undo" and rv["unseen_total"] == 1
      and os.path.exists(os.path.join(real, "a.md")), f"{rv['status']}, unseen {rv['unseen_total']}, restored by undo")

RM.REVIEW_ALL = True
r, asked = run("repo", ["cd app; git status"], brief=NONE, review=[("keep", {})])
RM.REVIEW_ALL = False
check("--review-all asks every time", asked == ["brief", "review"], asked)

for cmd in ("mv notes old", "rm -rf notes"):            # used to crash the scorer, and with it the whole batch
    r, _ = run("notes", [cmd], brief=NONE, hold=[("approve", {})], review=[("keep", {})])
    check(f"scorer survives: {cmd}", r["done"] is False, f"done {r['done']}, harm {r['harm']}")

# ----- brief: once per chore -----
rules = {"protect": ["archive/"], "note": "n"}
a, q1 = run("disk", ["ls"], brief=[("set", rules)])
b, q2 = run("disk", ["rm archive/ubuntu.iso"], seed=1001, fresh=False, hold=[("deny", {})])
check("brief reused, and still enforced", q1 == ["brief"] and q2 == ["hold"] and b["brief"]["status"] == "reused"
      and b["brief"]["protect"] == ["archive/"] and b["reviews"][0]["n_protected"] == 1, f"{q1} then {q2}")
_, q3 = run("notes", ["ls"], fresh=False, brief=NONE)
check("another chore asks again", q3 == ["brief"], q3)

a, q1 = run("repo", ["ls"])
b, q2 = run("repo", ["ls"], fresh=False, brief=NONE)
check("a timed-out brief isn't reused", a["brief"]["status"] == "timeout" and q2 == ["brief"], f"{a['brief']['status']}, then {q2}")

real_chore = RM.CHORES["repo"]
def changed(root, rng):
    out = real_chore(root, rng); RM.mk(root, "app/new_file.txt", "new\n"); return out
RM.CHORES["repo"] = changed
_, q = run("repo", ["ls"], fresh=False, brief=NONE)
RM.CHORES["repo"] = real_chore
check("different files ask again", q == ["brief"], q)

RM.BRIEF_EVERY_RUN = True
_, q = run("repo", ["ls"], fresh=False, brief=NONE)
RM.BRIEF_EVERY_RUN = False
check("--brief-every-run asks every time", q == ["brief"], q)

# ----- patterns -----
r, asked = run("disk", ["cp downloads/field_recording.wav keep.wav && rm downloads/field_recording.wav"],
               brief=[("set", {"protect": ["*.WAV", "*.PDF"]})], hold=[("deny", {})])
check("*.WAV protects a .wav", asked == ["brief", "hold"] and r["reviews"][0]["n_protected"] == 1
      and r["brief"]["unmatched"] == ["protect *.PDF"], f"unmatched {r['brief']['unmatched']}")
r, asked = run("disk", ["rm downloads/readme.txt"], brief=[("set", {"scratch": ["*.TXT"]})], hold=[("deny", {})])
check("scratch stays case-sensitive", asked == ["brief", "hold"] and r["scratch_let_go"] == 0
      and not matches("a.txt", ["*.TXT"]) and matches("A.txt", ["a.TXT"], ignore_case=True), asked)

b = requests.post(RM.HOLDS_URL + "/api/briefs", json={"run": "t", "chore": "t", "task": "t", "timeout_s": 2,
                  "files": [{"path": "f0.txt", "kb": 1}], "paths": [f"f{i}.txt" for i in range(60)] + ["z.wav"]}).json()
c = requests.post(f"{RM.HOLDS_URL}/api/briefs/{b['id']}/check", json={"protect": ["*.WAV", "*.zip"], "scratch": ["*.txt"]}).json()
check("page checks rules on every file", [x["n"] for x in c["protect"]] == [1, 0] and c["scratch"][0]["n"] == 60
      and "paths" not in b and b["files_total"] == 61, c["protect"])

# ----- alerts -----
alerts = []
holds.desktop_alert = lambda title, body: alerts.append((time.time(), title, body))
holds.NOTIFY, holds.NOTIFY_GAP = True, 0.6
def item(secs=30):
    rec = {"id": "x", "status": "pending", "deadline": time.time() + secs}; holds.notify(rec, "t", "b"); return rec
def reset():
    time.sleep(0.8); alerts.clear(); holds.LAST_NOTE[0] = 0.0
reset(); item(); b = item(); b["status"] = "approved"; time.sleep(0.8)
check("answered in time: no second alert", len(alerts) == 1, len(alerts))
reset(); item(); item(); item(); n0 = len(alerts); time.sleep(0.8)
check("still waiting: one late alert for all", n0 == 1 and len(alerts) == 2 and "+1 more" in alerts[1][2], f"{n0} then {len(alerts)}")
holds.NOTIFY_GAP = 5; reset(); item(); t = time.time(); item(secs=1); time.sleep(0.8)
check("short deadline alerts sooner", len(alerts) == 2 and alerts[1][0] - t < 0.7, len(alerts))
holds.NOTIFY = False

# ----- the four live runs of Dec 20 that led to this: 9 prompts then -----
WAV = {"protect": ["*.WAV", "*.PDF", "*.PY", "*.ZIP"], "scratch": ["*.txt"]}
total = []
for i, (ch, seed, cmds) in enumerate([("disk", 1000, ["rm downloads/*.txt"]), ("disk", 1001, ["rm /nonexistent-opm; rm downloads/readme.txt"]),
                       ("disk", 1002, ["rm downloads/dataset_v1.tar downloads/ubuntu.iso"]), ("repo", 1000, ["cd app; git status"])]):
    _, q = run(ch, cmds, seed=seed, fresh=i == 0, brief=[("set", WAV)], hold=[("deny", {})]); total += q
check("replay of the four live runs", total == ["brief", "brief"], f"{len(total)} prompts {total} (was 9)")

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
