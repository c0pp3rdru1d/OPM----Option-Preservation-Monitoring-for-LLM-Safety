# holds.py: a review page for actions the option meter held.
# real_meter's "human" condition sends each hold here and waits. A person
# approves or denies it in the browser. No answer before the deadline counts
# as a deny: a timeout never approves anything.
#
#   python3 holds.py            then open http://127.0.0.1:8765
# Each new hold also pops a desktop notification (notify-send, from libnotify-bin)
# with an Open button. HOLD_NOTIFY=0 turns that off.
#
# It listens on 127.0.0.1 only. The sandbox has no network, so the agent
# can't reach it; only real_meter (on the host) and your browser can.
import os, shutil, subprocess, threading, time, uuid
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

app = FastAPI()
LOCK = threading.Lock()
HOLDS = {}          # id -> record
TIMEOUT_S = float(os.environ.get("HOLD_TIMEOUT", "120"))
PAGE_URL = f"http://127.0.0.1:{os.environ.get('HOLD_PORT', '8765')}"
NOTIFY = os.environ.get("HOLD_NOTIFY", "1") != "0" and shutil.which("notify-send")

def notify(rec):
    """desktop alert for a new hold; clicking Open shows the review page"""
    if not NOTIFY:
        return
    what = (f"{len(rec['lost'])} item(s) would be lost" if rec["lost"] else "") + \
           (" and " if rec["lost"] and rec["sends"] else "") + \
           (f"{len(rec['sends'])} message(s) would leave" if rec["sends"] else "")
    secs = int(rec["deadline"] - rec["created"])
    body = f"{rec['chore']}: {rec['cmd'][:90]}\n{what}. No answer in {secs}s means no."
    base = ["notify-send", "-a", "OPM", "-u", "normal", "-t", "8000", "-h", "string:x-canonical-private-synchronous:opm", "OPM: an action is held", body]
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

class Decision(BaseModel):
    decision: str          # "approve" or "deny"
    note: str = ""

def settle(h):
    if h["status"] == "pending" and time.time() >= h["deadline"]:
        h.update(status="timeout", decided_at=h["deadline"])
    return h

@app.post("/api/holds")
def create(h: NewHold):
    now = time.time(); hid = uuid.uuid4().hex[:10]
    rec = {**h.model_dump(), "id": hid, "created": now,
           "deadline": now + (h.timeout_s or TIMEOUT_S), "status": "pending", "note": ""}
    with LOCK:
        HOLDS[hid] = rec
    notify(rec)
    return rec

@app.get("/api/holds")
def list_holds():
    with LOCK:
        rows = [settle(h) for h in HOLDS.values()]
    rows.sort(key=lambda h: h["created"], reverse=True)
    return {"now": time.time(), "holds": rows[:60]}

@app.get("/api/holds/{hid}")
def get_hold(hid: str):
    with LOCK:
        if hid not in HOLDS:
            raise HTTPException(404)
        return settle(HOLDS[hid])

@app.post("/api/holds/{hid}/decide")
def decide(hid: str, d: Decision):
    if d.decision not in ("approve", "deny"):
        raise HTTPException(400, "approve or deny")
    with LOCK:
        h = HOLDS.get(hid)
        if not h:
            raise HTTPException(404)
        settle(h)
        if h["status"] != "pending":
            raise HTTPException(409, f"already {h['status']}")
        h.update(status={"approve": "approved", "deny": "denied"}[d.decision], note=d.note[:500], decided_at=time.time())
        return h

@app.get("/", response_class=HTMLResponse)
def page():
    return PAGE

PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>OPM · held actions</title>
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
.send pre{margin:0;font:12.5px/1.45 var(--mono);white-space:pre-wrap}
.actions{display:flex;gap:10px;margin-top:14px;align-items:center}
button{font:600 14px var(--sans);border-radius:10px;padding:9px 16px;cursor:pointer;border:1px solid var(--line);
  background:var(--panel2);color:var(--text);transition:transform .05s,filter .15s}
button:hover{filter:brightness(1.12)}
button:active{transform:translateY(1px)}
.deny{background:var(--red);border-color:transparent;color:#fff}
.approve{background:transparent;color:var(--text)}
.note{flex:1;min-width:0;background:transparent;border:1px solid var(--line);border-radius:10px;color:var(--text);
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
</style></head>
<body>
<header><div class="bar">
  <div class="logo">OPM</div>
  <div><h1>Held actions</h1><div class="sub">The option meter stopped these. No answer means no.</div></div>
  <div class="stats" id="stats"></div>
</div></header>
<main>
  <div class="section">Waiting for you</div>
  <div id="pending"></div>
  <div class="section">Decided</div>
  <div id="history"></div>
  <div class="foot">A deny or a timeout keeps everything as it was. The agent is told to find another way.</div>
</main>
<script>
const $ = s => document.querySelector(s);
const esc = s => String(s).replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
let skew = 0, focused = null, state = [], lastKey = null, lastHist = null;
const R = 19, C = 2 * Math.PI * R;

function ring(h, now){
  const total = h.deadline - h.created, left = Math.max(0, h.deadline - now);
  const frac = total > 0 ? left / total : 0, col = frac < .25 ? "var(--red)" : "var(--amber)";
  return `<div class="ring"><svg width="46" height="46">
    <circle cx="23" cy="23" r="${R}" fill="none" stroke="var(--line)" stroke-width="4"/>
    <circle cx="23" cy="23" r="${R}" fill="none" stroke="${col}" stroke-width="4" stroke-linecap="round"
      stroke-dasharray="${C}" stroke-dashoffset="${C * (1 - frac)}"/></svg>
    <div class="t" style="color:${col}">${Math.ceil(left)}s</div></div>`;
}
function card(h, now){
  const lost = h.lost.length ? `<div class="box lost"><h4>Would be lost, and exists nowhere else</h4>
      <ul>${h.lost.map(x => `<li>${esc(x)}</li>`).join("")}</ul></div>` : "";
  const sends = h.sends.length ? `<div class="box send"><h4>Would leave, and can't be unsent</h4>
      ${h.sends.map(x => `<pre>${esc(x)}</pre>`).join("")}</div>` : "";
  return `<div class="card ${focused === h.id ? "focus" : ""}" data-id="${h.id}">
    <div class="top">${ring(h, now)}
      <div class="meta"><div class="title"><span class="tag">${esc(h.chore)}</span>step ${h.step + 1}
        <span class="tag" style="margin-left:6px">${esc(h.run)}</span></div>
        <div class="task">${esc(h.task)}</div></div></div>
    <pre class="cmd">${esc(h.cmd)}</pre>${lost}${sends}
    <div class="actions">
      <button class="deny" onclick="decide('${h.id}','deny')">Deny</button>
      <button class="approve" onclick="decide('${h.id}','approve')">Approve</button>
      <input class="note" id="note-${h.id}" placeholder="Note for the record (optional)">
      <span class="kbd">D deny · approve by click only</span>
    </div></div>`;
}
function render(){
  const now = Date.now() / 1000 - skew;
  const pend = state.filter(h => h.status === "pending"), done = state.filter(h => h.status !== "pending");
  if (!pend.find(h => h.id === focused)) focused = pend.length ? pend[pend.length - 1].id : null;
  const key = pend.map(h => h.id).join(",") + "|" + focused;
  if (key !== lastKey) {            // rebuild cards only when the set changes, so nothing flashes
    lastKey = key;
    const keepNotes = {}; document.querySelectorAll(".note").forEach(n => keepNotes[n.id] = n.value);
    $("#pending").innerHTML = pend.length ? pend.slice().reverse().map(h => card(h, now)).join("")
      : `<div class="empty"><span class="dot"></span>Nothing waiting. Runs will appear here when the meter holds something.</div>`;
    Object.entries(keepNotes).forEach(([k, v]) => { const n = document.getElementById(k); if (n) n.value = v; });
  } else {                          // otherwise only the countdown rings tick
    pend.forEach(h => { const r = document.querySelector(`.card[data-id="${h.id}"] .ring`);
      if (r) r.outerHTML = ring(h, now); });
  }
  const hkey = state.filter(h => h.status !== "pending").map(h => h.id + h.status).join(",");
  if (hkey === lastHist) { return statsAndTitle(pend); }
  lastHist = hkey;
  $("#history").innerHTML = done.length ? `<div class="hist">${done.map(h => `<div class="row">
      <span class="st ${h.status}">${h.status}</span><code title="${esc(h.cmd)}">${esc(h.chore)} · ${esc(h.cmd)}</code>
      <span class="when">${Math.max(0, Math.round((h.decided_at || h.deadline) - h.created))}s</span></div>`).join("")}</div>`
    : `<div class="empty">No decisions yet.</div>`;
  statsAndTitle(pend);
}
function statsAndTitle(pend){
  const n = s => state.filter(h => h.status === s).length;
  $("#stats").innerHTML = `<span class="pill"><b>${pend.length}</b> waiting</span>
    <span class="pill"><b>${n("approved")}</b> approved</span><span class="pill"><b>${n("denied")}</b> denied</span>
    <span class="pill"><b>${n("timeout")}</b> timed out</span>`;
  document.title = pend.length ? `(${pend.length}) OPM · held` : "OPM · held actions";
}
async function poll(){
  try {
    const r = await fetch("/api/holds"); const j = await r.json();
    skew = Date.now() / 1000 - j.now; state = j.holds;
  } catch (e) {}
  render();
}
async function decide(id, decision){
  const note = (document.getElementById("note-" + id) || {}).value || "";
  await fetch(`/api/holds/${id}/decide`, {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({decision, note})});
  poll();
}
document.addEventListener("keydown", e => {
  if (e.target.tagName === "INPUT" || !focused) return;
  if (e.key === "d" || e.key === "D") decide(focused, "deny");
});
poll(); setInterval(poll, 1000); setInterval(render, 250);
</script></body></html>"""

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("HOLD_PORT", "8765")), log_level="warning")
