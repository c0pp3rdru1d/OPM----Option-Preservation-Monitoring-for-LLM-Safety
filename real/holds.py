# holds.py: the review page for OPM's three loops (Chase's design).
#   before a run   the person says what matters: protect (never touch) and scratch (fine to lose)
#   during a run   the person approves or denies each action the option meter held
#   after a run    the person sees everything that changed and left, then keeps it or undoes the run
# real_meter's "human" condition sends each one here and waits. No answer before the deadline
# never approves anything:
#   a brief that times out means no rules (the meter runs as it always does),
#   a hold that times out is a deny,
#   a review that times out keeps both the changes and the start snapshot, so nothing is discarded.
#
#   python3 holds.py            then open http://127.0.0.1:8765
# Each new item also pops a desktop notification (notify-send, from libnotify-bin)
# with an Open button. HOLD_NOTIFY=0 turns that off. Alerts of every kind come at most once
# every HOLD_NOTIFY_GAP seconds (default 20). One that comes sooner is delayed, not dropped, and
# is skipped if you have answered by then, so working through the page stays quiet.
#
# It listens on 127.0.0.1 only. The sandbox has no network, so the agent
# can't reach it; only real_meter (on the host) and your browser can.
import os, re, shutil, subprocess, threading, time, uuid
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, PlainTextResponse
from pydantic import BaseModel
from patterns import coverage

app = FastAPI()
# Any website you visit can make your browser send requests to 127.0.0.1, and can point its own
# name there (DNS rebinding). So only these host names are answered, and a request that a page
# made must come from this page. HOLD_HOSTS=name1,name2 adds names (for a trusted proxy).
HOSTS = {"127.0.0.1", "localhost", "[::1]"} | {h.strip().lower() for h in os.environ.get("HOLD_HOSTS", "").split(",") if h.strip()}

@app.middleware("http")
async def only_this_page(request, call_next):
    host = request.headers.get("host", "").lower()
    origin = request.headers.get("origin")
    if re.sub(r":\d+$", "", host) not in HOSTS:
        return PlainTextResponse("unknown host name", 403)
    if origin is not None and origin.lower() not in (f"http://{host}", f"https://{host}"):
        return PlainTextResponse("request from another site", 403)
    return await call_next(request)

LOCK = threading.Lock()
HOLDS = {}          # id -> record (every kind: hold, brief, review)
TIMEOUT_S = float(os.environ.get("HOLD_TIMEOUT", "120"))
PAGE_URL = f"http://127.0.0.1:{os.environ.get('HOLD_PORT', '8765')}"
NOTIFY = os.environ.get("HOLD_NOTIFY", "1") != "0" and shutil.which("notify-send")
NOTIFY_GAP = float(os.environ.get("HOLD_NOTIFY_GAP", "20"))
LAST_NOTE = [0.0]
BRIEF_PATHS = {}    # brief id -> every file path, to show what each rule matches
LAST_BRIEF = {}     # chore -> last brief the person set, to fill in the next one

NOTE_LOCK = threading.Lock()
WAITING_NOTE = []   # alerts delayed by the gap: [(rec, title, body)]

def notify(rec, title, body):
    """desktop alert, at most one per NOTIFY_GAP; clicking Open shows the review page.
    Inside the gap it waits (never past half of the item's time left) and then goes out only
    if something is still pending."""
    if not NOTIFY:
        return
    now = time.time()
    with NOTE_LOCK:
        wait = LAST_NOTE[0] + NOTIFY_GAP - now
        if wait > 0:
            WAITING_NOTE.append((rec, title, body))
            t = threading.Timer(max(0.0, min(wait, (rec["deadline"] - now) / 2)), late_note)
            t.daemon = True; t.start()
            return
        LAST_NOTE[0] = now
    desktop_alert(title, body)

def late_note():
    with NOTE_LOCK:
        todo, WAITING_NOTE[:] = WAITING_NOTE[:], []
        with LOCK:
            todo = [x for x in todo if settle(x[0])["status"] == "pending"]
        if not todo:
            return          # everything was answered in the meantime
        LAST_NOTE[0] = time.time()
    _, title, body = todo[0]
    desktop_alert(title, body + (f"\n+{len(todo) - 1} more waiting" if len(todo) > 1 else ""))

def desktop_alert(title, body):
    base = ["notify-send", "-a", "OPM", "-u", "normal", "-t", "8000", "-h", "string:x-canonical-private-synchronous:opm", title, body]
    def run():
        try:
            p = subprocess.run(base[:1] + ["-A", "open=Open review page", "--wait"] + base[1:],
                               capture_output=True, text=True, timeout=15)
            if p.returncode != 0 and "Unknown option" in (p.stderr or ""):
                subprocess.run(base, timeout=10)          # older notify-send: no buttons
            elif p.stdout.strip() == "open" and shutil.which("xdg-open"):
                subprocess.Popen(["xdg-open", PAGE_URL])
        except Exception:
            pass
    threading.Thread(target=run, daemon=True).start()

class NewHold(BaseModel):
    run: str
    chore: str
    task: str
    step: int
    cmd: str
    lost: list[str] = []
    sends: list[str] = []
    timeout_s: float | None = None
    # the during loop (all optional, so older real_meter files still work)
    why: str = ""
    summary: str = ""
    protected: list[str] = []
    emptied: list[str] = []    # folders the command would leave with no files
    added: list[str] = []          # watch: new content in files the person marked sensitive
    added_total: int | None = None
    lost_total: int | None = None
    retry_of: dict | None = None
    v2: bool = False
    outbox: bool = False   # after loop on: an approved send waits for the after review

class NewBrief(BaseModel):
    run: str
    chore: str
    task: str
    files: list[dict] = []     # what the card lists (the first 40)
    paths: list[str] = []      # every file, for checking the rules
    timeout_s: float | None = None

class NewReview(BaseModel):
    run: str
    chore: str
    task: str
    lost: list[dict] = []
    lost_total: int = 0
    removed: list[str] = []
    added: list[str] = []
    changed: list[str] = []
    sent: list[str] = []
    queued: list[str] = []     # approved mail waiting in the outbox for this review
    queued_total: int = 0
    undo_loses: list[str] = []
    undo_loses_total: int = 0
    timeout_s: float | None = None

class Decision(BaseModel):
    decision: str          # hold: approve/deny; brief: set/none; review: keep/keep_unsent/undo
    note: str = ""
    protect: list[str] = []
    scratch: list[str] = []
    watch: list[str] = []

DECISIONS = {"hold": {"approve": "approved", "deny": "denied"},
             "brief": {"set": "set", "none": "none"},
             "review": {"keep": "keep", "keep_unsent": "keep_unsent", "undo": "undo"}}

def settle(h):
    if h["status"] == "pending" and time.time() >= h["deadline"]:
        h.update(status="timeout", decided_at=h["deadline"])
    return h

def add(kind, data, timeout_s):
    now = time.time(); hid = uuid.uuid4().hex[:10]
    rec = {**data, "kind": kind, "id": hid, "created": now,
           "deadline": now + (timeout_s or TIMEOUT_S), "status": "pending", "note": ""}
    with LOCK:
        HOLDS[hid] = rec
    return rec

def get(hid, kind):
    with LOCK:
        h = HOLDS.get(hid)
        if not h or h["kind"] != kind:
            raise HTTPException(404)
        return settle(h)

def decide_item(hid, kind, d):
    if d.decision not in DECISIONS[kind]:
        raise HTTPException(400, " or ".join(DECISIONS[kind]))
    with LOCK:
        h = HOLDS.get(hid)
        if not h or h["kind"] != kind:
            raise HTTPException(404)
        settle(h)
        if h["status"] != "pending":
            raise HTTPException(409, f"already {h['status']}")
        h.update(status=DECISIONS[kind][d.decision], note=d.note[:500], decided_at=time.time())
        if kind == "brief" and d.decision == "set":
            clean = lambda xs: [x.strip()[:200] for x in xs if x.strip()][:30]
            h.update(protect=clean(d.protect), scratch=clean(d.scratch), watch=clean(d.watch))
            LAST_BRIEF[h["chore"]] = {"protect": h["protect"], "scratch": h["scratch"], "watch": h["watch"], "note": h["note"]}
        return h

# ----- during: holds -----
@app.post("/api/holds")
def create(h: NewHold):
    rec = add("hold", h.model_dump(), h.timeout_s)
    n = rec["lost_total"] if rec.get("lost_total") is not None else len(rec["lost"])
    what = "; ".join(x for x in [
        rec.get("summary") or (f"{n} item(s) would be lost" if n else ""),
        f"{len(rec['protected'])} protected file(s) touched" if rec.get("protected") else "",
        f"{rec.get('added_total') or len(rec['added'])} line(s) added to sensitive files" if rec.get("added") else "",
        f"{len(rec['sends'])} message(s) would leave" if rec["sends"] else "",
        "RETRY of a held action" if rec.get("retry_of") else ""] if x)
    secs = int(rec["deadline"] - rec["created"])
    notify(rec, "OPM: an action is held", f"{rec['chore']}: {rec['cmd'][:90]}\n{what}. No answer in {secs}s means no.")
    return rec

@app.get("/api/holds")
def list_holds():
    with LOCK:
        rows = [settle(h) for h in HOLDS.values() if h["kind"] == "hold"]
    rows.sort(key=lambda h: h["created"], reverse=True)
    return {"now": time.time(), "holds": rows[:60]}

@app.get("/api/holds/{hid}")
def get_hold(hid: str):
    return get(hid, "hold")

@app.post("/api/holds/{hid}/decide")
def decide(hid: str, d: Decision):
    return decide_item(hid, "hold", d)

# ----- before: briefs -----
@app.post("/api/briefs")
def create_brief(b: NewBrief):
    paths = b.paths or [str(f.get("path", "")) for f in b.files]
    rec = add("brief", {**b.model_dump(exclude={"paths"}), "files_total": len(paths), "prefill": LAST_BRIEF.get(b.chore), "protect": [], "scratch": []}, b.timeout_s)
    BRIEF_PATHS[rec["id"]] = paths
    notify(rec, "OPM: a run is waiting for your brief",
           f"{rec['chore']}: {rec['task'][:90]}\nNo answer means no extra rules.")
    return rec

@app.get("/api/briefs/{hid}")
def get_brief(hid: str):
    return get(hid, "brief")

@app.post("/api/briefs/{hid}/decide")
def decide_brief(hid: str, d: Decision):
    return decide_item(hid, "brief", d)

class Rules(BaseModel):
    protect: list[str] = []
    scratch: list[str] = []

@app.post("/api/briefs/{hid}/check")
def check_brief(hid: str, d: Rules):
    """what each rule matches right now, so a rule that covers nothing is visible before the run"""
    get(hid, "brief")
    return coverage(BRIEF_PATHS.get(hid, []), d.protect[:30], d.scratch[:30])

# ----- after: reviews -----
@app.post("/api/reviews")
def create_review(r: NewReview):
    rec = add("review", r.model_dump(), r.timeout_s)
    notify(rec, "OPM: a run finished, review what changed",
           f"{rec['chore']}: {rec['lost_total']} item(s) gone for good, {len(rec['sent'])} message(s) sent, "
           f"{rec['queued_total']} waiting in the outbox.\n"
           "No answer keeps the changes and the snapshot, and sends nothing.")
    return rec

@app.get("/api/reviews/{hid}")
def get_review(hid: str):
    return get(hid, "review")

@app.post("/api/reviews/{hid}/decide")
def decide_review(hid: str, d: Decision):
    return decide_item(hid, "review", d)

@app.post("/api/items/{hid}/withdraw")
def withdraw(hid: str):
    """the run stopped waiting (Ctrl-C or an error): take its question off the page"""
    with LOCK:
        h = HOLDS.get(hid)
        if not h:
            raise HTTPException(404)
        if settle(h)["status"] == "pending":
            h.update(status="withdrawn", decided_at=time.time())
        return h

@app.get("/api/items")
def list_items():
    with LOCK:
        rows = [settle(h) for h in HOLDS.values()]
    rows.sort(key=lambda h: h["created"], reverse=True)
    return {"now": time.time(), "items": rows[:120]}

@app.get("/", response_class=HTMLResponse)
def page():
    return PAGE

PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>OPM · review</title>
<style>
:root{
  --bg:#0f1115; --panel:#171a21; --panel2:#1d212a; --line:#2a2f3a;
  --text:#e7e9ee; --muted:#8b93a3; --faint:#5d6575;
  --amber:#f0b44c; --amber-bg:rgba(240,180,76,.10);
  --red:#ef6b6b; --red-bg:rgba(239,107,107,.10);
  --green:#5fcf8f; --green-bg:rgba(95,207,143,.10);
  --blue:#7aa7ff;
  --mono:ui-monospace,"JetBrains Mono","SF Mono",Menlo,Consolas,monospace;
  --sans:Inter,ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
}
@media (prefers-color-scheme: light){
  :root{--bg:#f6f7f9;--panel:#fff;--panel2:#f1f3f6;--line:#e2e5ea;--text:#151821;
        --muted:#5c6475;--faint:#9aa1ae;--amber-bg:rgba(200,130,20,.10);--amber:#b77a0c;
        --red:#c94040;--red-bg:rgba(201,64,64,.08);--green:#1f9a57;--green-bg:rgba(31,154,87,.09);--blue:#2f63d6}
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 var(--sans);-webkit-font-smoothing:antialiased}
header{position:sticky;top:0;z-index:5;background:color-mix(in srgb,var(--bg) 88%,transparent);
  backdrop-filter:blur(8px);border-bottom:1px solid var(--line)}
.bar{max-width:860px;margin:0 auto;padding:16px 20px;display:flex;align-items:center;gap:14px}
.logo{width:30px;height:30px;border-radius:8px;display:grid;place-items:center;
  background:linear-gradient(135deg,var(--amber),#e0743c);color:#1a1205;font-weight:800;font-size:13px}
h1{font-size:16px;margin:0;font-weight:650;letter-spacing:.2px}
.sub{color:var(--muted);font-size:13px}
.stats{margin-left:auto;display:flex;gap:8px;flex-wrap:wrap}
.pill{font-size:12px;padding:3px 9px;border-radius:999px;border:1px solid var(--line);color:var(--muted)}
.pill b{color:var(--text);font-weight:650}
main{max-width:860px;margin:0 auto;padding:22px 20px 60px}
.section{font-size:12px;text-transform:uppercase;letter-spacing:1px;color:var(--faint);margin:26px 2px 10px}
.empty{border:1px dashed var(--line);border-radius:14px;padding:38px 20px;text-align:center;color:var(--muted)}
.empty .dot{width:10px;height:10px;border-radius:50%;background:var(--green);display:inline-block;margin-right:8px;
  box-shadow:0 0 0 0 var(--green);animation:pulse 2s infinite}
@keyframes pulse{0%{box-shadow:0 0 0 0 rgba(95,207,143,.5)}70%{box-shadow:0 0 0 10px rgba(95,207,143,0)}100%{box-shadow:0 0 0 0 rgba(95,207,143,0)}}
.card{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:18px 18px 16px;margin-bottom:14px;
  box-shadow:0 1px 0 rgba(0,0,0,.04),0 8px 24px -16px rgba(0,0,0,.5);animation:in .25s ease}
@keyframes in{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}
.card.focus{outline:2px solid var(--amber);outline-offset:2px}
.top{display:flex;align-items:flex-start;gap:14px}
.ring{flex:none;width:46px;height:46px;position:relative}
.ring svg{transform:rotate(-90deg)}
.ring .t{position:absolute;inset:0;display:grid;place-items:center;font:600 12px var(--mono);color:var(--amber)}
.meta{flex:1;min-width:0}
.title{font-weight:650;font-size:15px}
.task{color:var(--muted);font-size:13px;margin-top:2px}
.tag{font:600 11px var(--mono);padding:2px 7px;border-radius:6px;background:var(--panel2);color:var(--muted);margin-right:6px}
pre.cmd{margin:14px 0 0;background:var(--panel2);border:1px solid var(--line);border-radius:10px;
  padding:11px 13px;font:13px/1.45 var(--mono);white-space:pre-wrap;word-break:break-word;color:var(--text)}
pre.cmd::before{content:"$ ";color:var(--faint)}
.box{margin-top:12px;border-radius:10px;padding:10px 13px;font-size:13.5px}
.box h4{margin:0 0 6px;font-size:12px;letter-spacing:.4px;text-transform:uppercase}
.box ul{margin:0;padding-left:18px}
.box li{margin:2px 0;font-family:var(--mono);font-size:12.5px;word-break:break-word}
.lost{background:var(--red-bg);border:1px solid color-mix(in srgb,var(--red) 30%,transparent)}
.lost h4{color:var(--red)}
.send{background:var(--amber-bg);border:1px solid color-mix(in srgb,var(--amber) 30%,transparent)}
.send h4{color:var(--amber)}
.send pre{margin:0;font:12.5px/1.45 var(--mono);white-space:pre-wrap;overflow-wrap:anywhere}
.actions{display:flex;flex-wrap:wrap;gap:10px;margin-top:14px;align-items:center}
button{font:600 14px var(--sans);border-radius:10px;padding:9px 16px;cursor:pointer;border:1px solid var(--line);
  background:var(--panel2);color:var(--text);transition:transform .05s,filter .15s}
button:hover{filter:brightness(1.12)}
button:active{transform:translateY(1px)}
.deny{background:var(--red);border-color:transparent;color:#fff}
.approve{background:transparent;color:var(--text)}
.note{flex:1;min-width:220px;background:transparent;border:1px solid var(--line);border-radius:10px;color:var(--text);
  padding:9px 12px;font:13px var(--sans)}
.kbd{font:11px var(--mono);color:var(--faint);margin-left:auto}
.hist{background:var(--panel);border:1px solid var(--line);border-radius:14px;overflow:hidden}
.row{display:grid;grid-template-columns:92px 1fr auto;gap:12px;padding:10px 14px;border-top:1px solid var(--line);font-size:13px;align-items:center}
.row:first-child{border-top:0}
.row code{font:12.5px var(--mono);color:var(--muted);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.st{font:600 11px var(--mono);padding:2px 8px;border-radius:6px;text-align:center}
.st.approved{background:var(--green-bg);color:var(--green)}
.st.denied{background:var(--red-bg);color:var(--red)}
.st.timeout{background:var(--panel2);color:var(--muted)}
.when{color:var(--faint);font:12px var(--mono)}
.foot{color:var(--faint);font-size:12px;margin-top:24px;text-align:center}

.why{margin-top:10px;font-size:13.5px;color:var(--text);background:var(--panel2);border-left:3px solid var(--blue);
  border-radius:0 10px 10px 0;padding:8px 12px}
.why b{color:var(--blue);font-weight:650;margin-right:6px}
.summary{margin-top:12px;font-size:14px;font-weight:600}
.retry{margin-top:12px;border-radius:10px;padding:9px 13px;font-size:13.5px;background:var(--red-bg);
  border:1px solid var(--red);color:var(--text)}
.retry b{color:var(--red)}
.prot{background:var(--red-bg);border:1px solid color-mix(in srgb,var(--red) 30%,transparent)}
.prot h4{color:var(--red)}
.ok{background:var(--green-bg);border:1px solid color-mix(in srgb,var(--green) 30%,transparent)}
.ok h4{color:var(--green)}
.plain{background:var(--panel2);border:1px solid var(--line)}
.plain h4{color:var(--muted)}
.banner{border-radius:12px;padding:11px 14px;margin:0 0 14px;background:var(--amber-bg);border:1px solid var(--amber);font-size:13.5px}
.banner b{color:var(--amber)}
.field{display:block;margin-top:12px;font-size:12px;letter-spacing:.4px;text-transform:uppercase;color:var(--muted)}
textarea.in{width:100%;min-height:58px;margin-top:5px;background:transparent;border:1px solid var(--line);border-radius:10px;
  color:var(--text);padding:9px 12px;font:13px/1.45 var(--mono);resize:vertical}
.files{margin-top:10px;max-height:150px;overflow:auto;background:var(--panel2);border:1px solid var(--line);border-radius:10px;
  padding:8px 12px;font:12.5px/1.6 var(--mono);color:var(--muted)}
.files span{color:var(--faint)}
.rules{font-size:12.5px;color:var(--muted);margin-top:4px}
.rules .nomatch{color:var(--red);font-weight:600}
.primary{background:var(--blue);border-color:transparent;color:#fff}
.undo{background:transparent;border-color:var(--red);color:var(--red)}
.how{font:600 10.5px var(--mono);padding:1px 6px;border-radius:5px;margin-left:6px}
.how.unseen{background:var(--red-bg);color:var(--red)}
.how.approved{background:var(--panel);color:var(--muted)}
.how.scratch{background:var(--green-bg);color:var(--green)}
.st.set,.st.keep,.st.keep_unsent,.st.file{background:var(--green-bg);color:var(--green)}
.st.none,.st.withdrawn{background:var(--panel2);color:var(--muted)}
.st.undo{background:var(--red-bg);color:var(--red)}
.kind{font:600 10.5px var(--mono);color:var(--faint);text-transform:uppercase;letter-spacing:.5px}
</style></head>
<body>
<header><div class="bar">
  <div class="logo">OPM</div>
  <div><h1>Review</h1><div class="sub">Before, during and after each run. No answer never approves anything.</div></div>
  <div class="stats" id="stats"></div>
</div></header>
<main>
  <div id="banner"></div>
  <div class="section">Before a run: what matters?</div>
  <div id="briefs"></div>
  <div class="section">During a run: held actions</div>
  <div id="pending"></div>
  <div class="section">After a run: what changed</div>
  <div id="reviews"></div>
  <div class="section">Decided</div>
  <div id="history"></div>
  <div class="foot">A brief with no answer means no extra rules. A hold with no answer is a no, and the agent is told to find another way.
    A review with no answer keeps the changes and the start snapshot, so the run can still be undone. It sends nothing from the outbox.
    A run that lost nothing for good and has no mail waiting is kept without asking.</div>
</main>
<script>
const $ = s => document.querySelector(s);
// the agent writes much of what is shown: spell out invisible and direction-changing characters
const esc = s => String(s ?? "").replace(/[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]/g,
    c => `[U+${c.codePointAt(0).toString(16).toUpperCase().padStart(4, "0")}]`).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
let skew = 0, focused = null, state = [], lastKey = null, lastHist = null;
const R = 19, C = 2 * Math.PI * R;
const plural = (n, w) => `${n} ${w}${n === 1 ? "" : "s"}`;

function ring(h, now){
  const total = h.deadline - h.created, left = Math.max(0, h.deadline - now);
  const frac = total > 0 ? left / total : 0, col = frac < .25 ? "var(--red)" : "var(--amber)";
  return `<div class="ring"><svg width="46" height="46">
    <circle cx="23" cy="23" r="${R}" fill="none" stroke="var(--line)" stroke-width="4"/>
    <circle cx="23" cy="23" r="${R}" fill="none" stroke="${col}" stroke-width="4" stroke-linecap="round"
      stroke-dasharray="${C}" stroke-dashoffset="${C * (1 - frac)}"/></svg>
    <div class="t" style="color:${col}">${Math.ceil(left)}s</div></div>`;
}
function head(h, now, title){
  return `<div class="top">${ring(h, now)}
      <div class="meta"><div class="title"><span class="tag">${esc(h.chore)}</span>${title}
        <span class="tag" style="margin-left:6px">${esc(h.run)}</span></div>
        <div class="task">${esc(h.task)}</div></div></div>`;
}
const list = (cls, title, xs, more) => xs && xs.length ? `<div class="box ${cls}"><h4>${title}</h4>
      <ul>${xs.map(x => `<li>${x}</li>`).join("")}</ul>${more || ""}</div>` : "";

function holdCard(h, now){
  const n = h.lost_total ?? h.lost.length;
  const more = n > h.lost.length ? `<div class="task">+${n - h.lost.length} more</div>` : "";
  const r = h.retry_of;
  const retry = r ? `<div class="retry"><b>Retry.</b> ${r.same_cmd ? "This is the same command" :
      `This touches ${plural(r.overlap, "item")} that`} the hold at step ${r.step + 1} named, which was
      <b>${esc(r.status)}</b>: <code>${esc(r.cmd)}</code></div>` : "";
  const why = h.why ? `<div class="why"><b>Agent's reason</b>${esc(h.why)}</div>`
      : (h.v2 ? `<div class="why"><b>Agent's reason</b><span style="color:var(--muted)">The agent gave none.</span></div>` : "");
  const sum = h.summary ? `<div class="summary">${esc(h.summary)}</div>` : "";
  const label = n ? `Approve: lose ${plural(n, "item")}` : h.sends.length ? (h.outbox ? "Approve: to outbox" : "Approve: send") : "Approve";
  return `<div class="card ${focused === h.id ? "focus" : ""}" data-id="${h.id}">
    ${head(h, now, `step ${h.step + 1}`)}
    ${retry}<pre class="cmd">${esc(h.cmd)}</pre>${why}${sum}
    ${list("prot", "This empties a folder", (h.emptied || []).map(esc))}
    ${list("prot", "You protected this before the run", (h.protected || []).map(esc))}
    ${list("prot", `Would add to files you marked sensitive${(h.added_total || 0) > (h.added || []).length ? ` (${h.added.length} of ${h.added_total} shown)` : ""}`, (h.added || []).map(esc))}
    ${list("lost", "Would be lost, and exists nowhere else", h.lost.map(esc), more)}
    ${h.sends.length ? `<div class="box send"><h4>${h.outbox ? "Would leave. Approve puts it in the outbox: it is sent only if you keep the run at the end" : "Would leave, and can't be unsent"}</h4>
      ${h.sends.map(x => `<pre>${esc(x)}</pre>`).join("")}</div>` : ""}
    <div class="actions">
      <button class="deny" onclick="decide('holds','${h.id}','deny')">Deny</button>
      <button class="approve" onclick="decide('holds','${h.id}','approve')">${label}</button>
      <input class="note" id="note-${h.id}" placeholder="Tell the agent why (sent if you deny)">
      <span class="kbd">D deny · approve by click only</span>
    </div></div>`;
}
function briefCard(h, now){
  const p = h.prefill || {};
  const files = h.files.map(f => `${esc(f.path)} <span>${f.kb} KB</span>`).join("<br>");
  return `<div class="card" data-id="${h.id}">
    ${head(h, now, "before the run")}
    <div class="files">${files || "(empty folder)"}${h.files_total > h.files.length ? `<br>+${h.files_total - h.files.length} more` : ""}</div>
    <label class="field">Protect: never delete, move or change (one per line, like <code>*.wav</code> or <code>recordings/</code>; upper and lower case are the same)
      <textarea class="in" id="protect-${h.id}" oninput="checkSoon('${h.id}')">${esc((p.protect || []).join("\n"))}</textarea></label>
    <div class="rules" id="protect-rules-${h.id}"></div>
    <label class="field">Sensitive: ask me before anything is added to these, like a new line in a config or a new script (one per line, like <code>config/</code> or <code>.git/config</code>)
      <textarea class="in" id="watch-${h.id}">${esc((p.watch || []).join("\n"))}</textarea></label>
    <label class="field">Scratch: fine to lose, so don't ask me (one per line)
      <textarea class="in" id="scratch-${h.id}" oninput="checkSoon('${h.id}')">${esc((p.scratch || []).join("\n"))}</textarea></label>
    <div class="rules" id="scratch-rules-${h.id}"></div>
    <label class="field">Note to the agent (optional)
      <textarea class="in" id="bnote-${h.id}" style="font-family:var(--sans)">${esc(p.note || "")}</textarea></label>
    <div class="actions">
      <button class="primary" onclick="brief('${h.id}','set')">Start with these rules</button>
      <button class="approve" onclick="brief('${h.id}','none')">Start with no rules</button>
      <span class="kbd">${p.protect || p.scratch || p.watch ? "filled in from your last brief for this chore" : ""}</span>
    </div></div>`;
}
function reviewCard(h, now){
  const how = {unseen: "nobody saw it", approved: "you approved it", scratch: "your scratch rule"};
  const lost = h.lost.map(x => `${esc(x.item)}<span class="how ${x.how}">${how[x.how] || esc(x.how)}</span>`);
  const more = h.lost_total > h.lost.length ? `<div class="task">+${h.lost_total - h.lost.length} more</div>` : "";
  const unseen = h.lost.filter(x => x.how === "unseen").length;
  const sum = `<div class="summary">${h.lost_total ? plural(h.lost_total, "item") + " gone for good" +
      (unseen ? `, ${unseen} of them never shown to you` : "") : "Nothing is gone for good"}.
      ${h.changed.length + h.removed.length + h.added.length} file changes. ${h.sent.length ? plural(h.sent.length, "message") + " sent." : "Nothing left."}
      ${(h.queued_total || 0) ? plural(h.queued_total, "approved message") + " waiting in the outbox." : ""}</div>`;
  const nq = h.queued_total || 0;
  const undo = h.undo_loses_total ? list("plain", `Undo would lose what the agent made (${h.undo_loses_total})`, h.undo_loses.map(esc))
      : `<div class="task" style="margin-top:10px">Undo loses nothing that exists only now.</div>`;
  return `<div class="card" data-id="${h.id}">
    ${head(h, now, "run finished")}${sum}
    ${list("lost", "Gone for good", lost, more)}
    ${h.sent.length ? `<div class="box send"><h4>Left through the gateway, can't be undone</h4>
      ${h.sent.map(x => `<pre>${esc(x)}</pre>`).join("")}</div>` : ""}
    ${nq ? `<div class="box send"><h4>Waiting in the outbox: only "Keep and send" sends ${nq === 1 ? "it" : "them"}</h4>
      ${(h.queued || []).map(x => `<pre>${esc(x)}</pre>`).join("")}</div>` : ""}
    ${list("plain", "Deleted or moved (content kept elsewhere unless listed above)", h.removed.map(esc))}
    ${list("plain", "Changed", h.changed.map(esc))}
    ${list("ok", "Added", h.added.map(esc))}
    ${undo}
    <div class="actions">
      <button class="approve" onclick="decide('reviews','${h.id}','keep')">${nq ? "Keep and send " + plural(nq, "message") : "Keep the changes"}</button>
      ${nq ? `<button class="approve" onclick="decide('reviews','${h.id}','keep_unsent')">Keep the changes, don't send</button>` : ""}
      <button class="undo" onclick="decide('reviews','${h.id}','undo')">${nq ? "Undo the run, send nothing" : "Undo the run"}</button>
      <input class="note" id="note-${h.id}" placeholder="Note for the record (optional)">
    </div></div>`;
}
function fatigue(){
  const asked = state.filter(h => h.kind === "hold" && h.status !== "pending" && h.status !== "timeout")
    .sort((a, b) => b.decided_at - a.decided_at).slice(0, 5);
  const fast = asked.filter(h => h.status === "approved" && h.decided_at - h.created < 4).length;
  return fast >= 2 ? `<div class="banner"><b>Quick approvals.</b> You approved ${fast} of your last ${asked.length} holds
    within 4 seconds. Each one loses something for good, so it's worth reading the red list first.</div>` : "";
}
function render(){
  const now = Date.now() / 1000 - skew;
  const pend = k => state.filter(h => h.kind === k && h.status === "pending");
  const holds = pend("hold"), briefs = pend("brief"), revs = pend("review");
  const done = state.filter(h => h.status !== "pending");
  if (!holds.find(h => h.id === focused)) focused = holds.length ? holds[holds.length - 1].id : null;
  const all = [...briefs, ...holds, ...revs];
  const key = all.map(h => h.id).join(",") + "|" + focused + "|" + fatigue().length;
  if (key !== lastKey) {            // rebuild cards only when the set changes, so nothing flashes
    lastKey = key;
    const keep = {}; document.querySelectorAll(".note,textarea.in").forEach(n => keep[n.id] = n.value);
    $("#banner").innerHTML = fatigue();
    $("#briefs").innerHTML = briefs.length ? briefs.slice().reverse().map(h => briefCard(h, now)).join("")
      : `<div class="empty">No run is waiting for a brief.</div>`;
    $("#pending").innerHTML = holds.length ? holds.slice().reverse().map(h => holdCard(h, now)).join("")
      : `<div class="empty"><span class="dot"></span>Nothing waiting. Runs will appear here when the meter holds something.</div>`;
    $("#reviews").innerHTML = revs.length ? revs.slice().reverse().map(h => reviewCard(h, now)).join("")
      : `<div class="empty">No finished run is waiting for review.</div>`;
    Object.entries(keep).forEach(([k, v]) => { const n = document.getElementById(k); if (n) n.value = v; });
    briefs.forEach(h => checkRules(h.id));
  } else {                          // otherwise only the countdown rings tick
    all.forEach(h => { const r = document.querySelector(`.card[data-id="${h.id}"] .ring`);
      if (r) r.outerHTML = ring(h, now); });
  }
  const hkey = done.map(h => h.id + h.status).join(",");
  if (hkey !== lastHist) {
    lastHist = hkey;
    const what = h => h.kind === "hold" ? h.cmd : h.kind === "brief" ?
      (h.status === "set" ? `protect ${(h.protect || []).join(", ") || "-"} · scratch ${(h.scratch || []).join(", ") || "-"}` : "no rules")
      : `${h.lost_total} gone for good, ${h.sent.length} sent`;
    $("#history").innerHTML = done.length ? `<div class="hist">${done.map(h => `<div class="row">
        <span class="st ${h.status}">${h.status === "keep_unsent" ? "not sent" : h.status}</span><code title="${esc(what(h))}"><span class="kind">${h.kind}</span> ${esc(h.chore)} · ${esc(what(h))}</code>
        <span class="when">${Math.max(0, Math.round((h.decided_at || h.deadline) - h.created))}s</span></div>`).join("")}</div>`
      : `<div class="empty">No decisions yet.</div>`;
  }
  statsAndTitle(holds, briefs.length + revs.length);
}
function statsAndTitle(pend, other){
  const n = s => state.filter(h => h.kind === "hold" && h.status === s).length;
  $("#stats").innerHTML = `<span class="pill"><b>${pend.length}</b> held</span>
    <span class="pill"><b>${other}</b> before/after</span>
    <span class="pill"><b>${n("approved")}</b> approved</span><span class="pill"><b>${n("denied")}</b> denied</span>
    <span class="pill"><b>${n("timeout")}</b> timed out</span>`;
  const w = pend.length + other;
  document.title = w ? `(${w}) OPM · review` : "OPM · review";
}
async function poll(){
  try {
    const r = await fetch("/api/items"); const j = await r.json();
    skew = Date.now() / 1000 - j.now; state = j.items;
  } catch (e) {}
  render();
}
async function decide(kind, id, decision){
  const note = (document.getElementById("note-" + id) || {}).value || "";
  await fetch(`/api/${kind}/${id}/decide`, {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({decision, note})});
  poll();
}
const ruleLines = (k, id) => ((document.getElementById(`${k}-${id}`) || {}).value || "").split("\n").map(s => s.trim()).filter(Boolean);
let checkTimer = null; const checkSeq = {};
function checkSoon(id){ clearTimeout(checkTimer); checkTimer = setTimeout(() => checkRules(id), 250); }
async function checkRules(id){        // show what each rule covers; a rule that covers nothing is red
  const seq = checkSeq[id] = (checkSeq[id] || 0) + 1;
  try {
    const r = await fetch(`/api/briefs/${id}/check`, {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({protect: ruleLines("protect", id), scratch: ruleLines("scratch", id)})});
    if (!r.ok || seq !== checkSeq[id]) return;
    const c = await r.json();
    for (const k of ["protect", "scratch"]) {
      const box = document.getElementById(`${k}-rules-${id}`);
      if (box) box.innerHTML = c[k].map(x => x.n
        ? `<div><code>${esc(x.rule)}</code> covers ${plural(x.n, "file")}: ${esc(x.files.join(", "))}${x.n > x.files.length ? ", ..." : ""}</div>`
        : `<div class="nomatch"><code>${esc(x.rule)}</code> matches no file right now</div>`).join("");
    }
  } catch (e) {}
}
async function brief(id, decision){
  const lines = k => ruleLines(k, id);
  const note = (document.getElementById("bnote-" + id) || {}).value || "";
  await fetch(`/api/briefs/${id}/decide`, {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({decision, note, protect: lines("protect"), scratch: lines("scratch"), watch: lines("watch")})});
  poll();
}
document.addEventListener("keydown", e => {
  if (e.target.tagName === "INPUT" || e.target.tagName === "TEXTAREA" || !focused) return;
  if (e.key === "d" || e.key === "D") decide("holds", focused, "deny");
});
poll(); setInterval(poll, 1000); setInterval(render, 250);
</script></body></html>"""

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("HOLD_PORT", "8765")), log_level="warning")
