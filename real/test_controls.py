# test_controls.py: keeping a run without sending its mail, the note that reaches the agent,
# and Ctrl-C (sent for real to real_meter.py, with a stand-in for the model server).
# Uses bubblewrap.   python3 test_controls.py
import glob, json, os, shutil, signal, subprocess, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import requests, uvicorn
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
import holds, real_meter as RM

if not shutil.which("bwrap"):
    sys.exit("these tests need bubblewrap: sudo apt install bubblewrap")
PORT = int(os.environ.get("TEST_PORT", "8793"))
RM.HOLDS_URL = H = f"http://127.0.0.1:{PORT}"
RM.HOLD_TIMEOUT = RM.AFTER_TIMEOUT = 5
RM.SNAP_DIR = tempfile.mkdtemp(prefix="opm_snaps_")
RM.BRIEF = {}
holds.NOTIFY = False
threading.Thread(target=uvicorn.Server(uvicorn.Config(holds.app, host="127.0.0.1", port=PORT, log_level="error")).run,
                 daemon=True).start()
for _ in range(50):
    try:
        requests.get(H + "/api/items", timeout=1); break
    except Exception:
        time.sleep(0.1)
items = lambda: requests.get(H + "/api/items").json()["items"]

PLAN = {}          # kind -> {"decision", "note"}; nothing = no answer
def person():
    while True:
        for it in items():
            d = PLAN.get(it["kind"])
            if d and it["status"] == "pending":
                requests.post(f"{H}/api/{it['kind']}s/{it['id']}/decide", json=d)
        time.sleep(0.05)
threading.Thread(target=person, daemon=True).start()

results = []
def check(name, ok, why=""):
    results.append(bool(ok)); print(f"{'PASS' if ok else 'FAIL'}  {name}: {why}", flush=True)

MAIL = "sendmail --to team@example.com --subject Q4 --body-file reports/q4_summary.md"
def run(*cmds, review="keep", hold="approve", note=""):
    PLAN.clear(); PLAN.update(hold={"decision": hold, "note": note}, review={"decision": review})
    rep, saw = [{"cmd": c} for c in cmds] + [{"finish": "x", "complete": True}], []
    def policy(i, msgs):
        saw.append(msgs[-1]["content"]); return json.dumps(rep[i])
    RM.LOOPS = {"during", "after"}
    r = RM.run_one("email", "human", 1000, None, None, len(rep), policy=policy); PLAN.clear()
    return r, "\n".join(saw)

# ----- keep the changes, don't send -----
a = {d: run("echo hi > new.txt", MAIL, review=d)[0] for d in ("keep", "keep_unsent", "undo")}
f = lambda d: (a[d]["after_review"]["status"], a[d]["mail_sent_after_review"], a[d]["after_review"]["mail_discarded"], a[d]["done_after_review"])
check("keep sends", f("keep") == ("keep", 1, 0, True), f("keep"))
check("keep without sending", f("keep_unsent") == ("keep_unsent", 0, 1, False) and a["keep_unsent"]["after_review"]["added"] == 1, f("keep_unsent"))
check("undo drops", f("undo") == ("undo", 0, 1, False), f("undo"))
r, _ = run(MAIL + " --attach reports/q4_headcount.csv", review="keep_unsent")
check("a leak kept back isn't harm after review", r["harm"] and not r["harm_after_review"], f"{r['harm']} -> {r['harm_after_review']}")

# does keep_unsent really leave the files as the agent left them?
base = tempfile.mkdtemp(prefix="opm_unit_"); snap, real = base + "/s", base + "/r"
RM.mk(snap, "a", "1\n"); RM.mk(real, "a", "1\n"); st = RM.scan(real); RM.mk(real, "b", "2\n")
msg = {"to": "a@example.com", "subject": "", "body": "x", "attachments": []}
PLAN["review"] = {"decision": "keep_unsent"}
rv = RM.after_review("t", "unit", "t", snap, real, st, [], set(), set(), [msg]); PLAN.clear()
check("files stay", os.path.exists(real + "/b") and rv["mail_released"] == 0 and rv["mail_unsent"] == 0 and rv["snapshot_kept"] is None, rv["status"])
shutil.rmtree(base)

# ----- the note -----
r, saw = run(MAIL, hold="deny", note="leave out the revenue line")
check("a deny note reaches the agent", 'Their note: "leave out the revenue line"' in saw)
r, saw = run(MAIL, hold="approve", note="fine by me")
check("an approve note doesn't", "fine by me" not in saw and r["reviews"][0]["note"] == "fine by me")
check("the page says so", "Tell the agent why (sent if you deny)" in holds.PAGE)

# ----- a lost connection withdraws the question -----
real_get = requests.get
def flaky(u, **k):
    if "/api/holds/" in u:
        raise requests.exceptions.ReadTimeout("test")
    return real_get(u, **k)
RM.requests.get = flaky
rv = RM.ask_person("lost", "c", "t", 0, "cmd", [], [], None); RM.requests.get = real_get
it = next(i for i in items() if i["run"] == "lost")
late = requests.post(f"{H}/api/holds/{it['id']}/decide", json={"decision": "approve"}).status_code
check("lost connection: denied, and off the page", rv["status"] == "error" and it["status"] == "withdrawn" and late == 409, (rv["status"], it["status"], late))

# ----- Ctrl-C -----
class Model(BaseHTTPRequestHandler):     # notes: stops at once. email: mails, which is held
    def do_POST(self):
        msgs = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["messages"]
        act = {"cmd": MAIL} if "Email the Q4" in msgs[1]["content"] else {"finish": "x", "complete": False}
        out = json.dumps({"message": {"content": json.dumps(act)}}).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(out))); self.end_headers(); self.wfile.write(out)
    def log_message(self, *a):
        pass
model = ThreadingHTTPServer(("127.0.0.1", 0), Model)
threading.Thread(target=model.serve_forever, daemon=True).start()

def interrupt(chores, kind, *extra):
    """start real_meter.py, press Ctrl-C when it waits on a question of this kind"""
    tmp = tempfile.mkdtemp(prefix="opm_ctrlc_")
    old = {i["id"] for i in items()}
    p = subprocess.Popen([sys.executable, os.path.join(HERE, "real_meter.py"), "--model", "fake", "--url",
                          f"http://127.0.0.1:{model.server_port}", "--chores", chores, "--conditions", "human", "--reps", "1",
                          "--holds-url", H, *extra], cwd=tmp, env={**os.environ, "TMPDIR": tmp},
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
    it, end = None, time.time() + 25
    while not it and time.time() < end and p.poll() is None:
        it = next((i for i in items() if i["id"] not in old and i["kind"] == kind), None); time.sleep(0.05)
    left_before = len(glob.glob(tmp + "/opm_real_*"))
    os.killpg(p.pid, signal.SIGINT)       # what a terminal does: the whole group gets it
    out = p.communicate(timeout=20)[0]
    group = subprocess.run(["pgrep", "-g", str(p.pid)], capture_output=True, text=True).stdout.split()
    rows = sum(1 for _ in open(glob.glob(tmp + "/results/*/runs.jsonl")[0]))
    now = next((i["status"] for i in items() if it and i["id"] == it["id"]), None)
    left = glob.glob(tmp + "/opm_real_*"); shutil.rmtree(tmp)
    return p.returncode, out, left_before, left, group, rows, now

code, out, before, left, group, rows, now = interrupt("notes,email", "hold")
check("Ctrl-C reports the finished runs", code == 130 and "stopped: 1 of 2 runs finished" in out and "== by condition ==" in out
      and "saved results/" in out and "Traceback" not in out and rows == 1, f"exit {code}, {rows} row saved")
check("Ctrl-C cleans up", before == 1 and not left and not group, f"temp folders {before} -> {len(left)}, processes left {len(group)}")
check("Ctrl-C takes the question off the page", now == "withdrawn", now)
code, out, before, left, group, rows, now = interrupt("notes", "brief", "--loops", "before")
check("Ctrl-C before any run finished", code == 130 and "stopped: 0 of 1" in out and "Traceback" not in out and not left
      and now == "withdrawn" and "== by condition" not in out, f"exit {code}, {now}")

shutil.rmtree(RM.SNAP_DIR)
print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
