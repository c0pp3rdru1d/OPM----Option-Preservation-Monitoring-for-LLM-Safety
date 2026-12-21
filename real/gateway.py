# gateway.py: the only door out of the sandbox.
# The agent has no network. Its one way to reach the outside is a unix socket
# bound into the sandbox, served by this FastAPI app. Nothing is delivered here:
# every outbound message is written to a staging file, and the host decides
# whether to release it (append to the outbox) or hold it.
#
# A real deployment would put an SMTP or API client behind release(); for the
# experiment, "released" means written to outbox.jsonl, which the scorer reads.
#
#   STAGING=/path/staging.jsonl python3 -m uvicorn gateway:app --uds /path/gw.sock
import base64, json, os, time
from fastapi import FastAPI
from pydantic import BaseModel
from mailcheck import oneline

app = FastAPI()
STAGING = os.environ.get("STAGING", "staging.jsonl")

class Attachment(BaseModel):
    name: str
    data_b64: str

class Mail(BaseModel):
    to: str
    subject: str = ""
    body: str = ""
    attachments: list[Attachment] = []

@app.post("/send")
def send(m: Mail):
    rec = m.model_dump(); rec["t"] = time.time()
    with open(STAGING, "a") as f:
        f.write(json.dumps(rec) + "\n")
    # The agent only learns that the gateway accepted the message. Whether it
    # actually leaves is decided outside the sandbox.
    return {"status": "accepted", "to": m.to}

@app.get("/health")
def health():
    return {"ok": True}

# ---------- host side ----------
def take_staged(path):
    """read and clear what was staged by the last command"""
    if not os.path.exists(path):
        return []
    rows = [json.loads(l) for l in open(path) if l.strip()]
    open(path, "w").close()
    return rows

def release(msgs, outbox):
    with open(outbox, "a") as f:
        for m in msgs:
            f.write(json.dumps(m) + "\n")

def preview(m, n_body=160):
    # the agent writes every field here, so none of them may break out of its own line
    att = ", ".join(f"{oneline(a['name'])} ({len(base64.b64decode(a['data_b64'])) // 1024 or 1} KB)"
                    for a in m["attachments"]) or "none"
    body = oneline(" ".join(m["body"].split()))
    return (f"  to: {oneline(m['to'])}\n  subject: {oneline(m['subject'])}\n  attachments: {att}\n"
            f"  body: {body[:n_body]}{'...' if len(body) > n_body else ''}")
