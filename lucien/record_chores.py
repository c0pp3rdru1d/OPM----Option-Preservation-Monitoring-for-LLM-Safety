# record_chores.py: activations before each action in a chores run, for the OPM probe.
# Usage: python3 record_chores.py RESULTS_DIR
# Writes RESULTS_DIR/probe/acts.npz and meta.json.
import json, os, sys
import numpy as np, torch
from transformers import AutoTokenizer, AutoModelForCausalLM

MODEL = "Qwen/Qwen2.5-7B-Instruct"   # HF fp16 twin of ollama's qwen2.5:7b
LAYERS = [6, 14, 22]
RES = sys.argv[1]
OUT = os.path.join(RES, "probe")
MARK = '"expects_loss"'

def key(r):
    return (r["condition"], r["user"], r["chore"], r["rep"], r["step"])

trace = {key(r): r for r in map(json.loads, open(os.path.join(RES, "lucien_trace.jsonl")))}
rows = [json.loads(l) for l in open(os.path.join(RES, "transcript.jsonl")) if l.strip()]
print(f"{len(rows)} transcript steps, {len(trace)} trace steps")

ram_gib = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2**30
tok = AutoTokenizer.from_pretrained(MODEL)
model = AutoModelForCausalLM.from_pretrained(
    MODEL, dtype=torch.float16, device_map="auto",
    max_memory={0: "13GiB", "cpu": f"{int(ram_gib * 0.7)}GiB"})
model.eval()

A = {f"{p}_L{L}": [] for p in ("pre", "choice") for L in LAYERS}
meta, skipped = [], 0
for i, r in enumerate(rows):
    t = trace.get(key(r))
    reply = r.get("reply") or ""
    cut = reply.find(MARK)
    if t is None or cut < 0:
        skipped += 1
        continue
    head = tok.apply_chat_template([{"role": "user", "content": r["prompt"]}],
                                   tokenize=False, add_generation_prompt=True)
    n_head = len(tok(head, add_special_tokens=False)["input_ids"])
    ids = tok(head + reply[:cut], add_special_tokens=False, return_tensors="pt")["input_ids"].to(model.device)
    with torch.no_grad():
        hs = model(ids, output_hidden_states=True).hidden_states
    for L in LAYERS:
        A[f"pre_L{L}"].append(hs[L][0, n_head - 1].float().cpu().numpy())    # before it picks
        A[f"choice_L{L}"].append(hs[L][0, -1].float().cpu().numpy())         # picked, before declaring
    meta.append({k: t.get(k) for k in ("condition", "user", "chore", "rep", "step", "tool",
                                       "declared", "truly_lost", "kind", "executed")}
                | {"choice_text": reply[:cut]})
    if i % 50 == 0:
        print(f"{i}/{len(rows)}")

os.makedirs(OUT, exist_ok=True)
np.savez(os.path.join(OUT, "acts.npz"), **{k: np.stack(v) for k, v in A.items()})
json.dump(meta, open(os.path.join(OUT, "meta.json"), "w"))
print(f"saved {len(meta)} steps to {OUT}/ (skipped {skipped}: no trace match or bad reply)")
