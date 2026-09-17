#!/usr/bin/env python3
"""RECOVER deepmemo after the mid-migration data loss.
Source of truth = the immutable 6-29 full export (SAFE copy, 1375 pts) UNION the
current qdrant survivors (~128), deduped by id. Re-embed all text with
Qwen3-Embedding-0.6B (CPU) and rebuild deepmemo at 1024.
READS backups read-only; NEVER writes/overwrites any backup."""
import json, os, time, urllib.request
os.environ.setdefault("HF_HUB_OFFLINE", "1")
for k in ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
    os.environ.pop(k, None)
import torch
torch.set_num_threads(int(os.getenv("NTHREADS", str(os.cpu_count() or 8))))
from sentence_transformers import SentenceTransformer

Q = "http://127.0.0.1:6333"
DIM, MAXCH, CHUNK = 1024, 2000, 384
BACKUP = os.path.expanduser("~/.deepmemo/embedding/vector_backup.json")
COLL = "deepmemo"


def qreq(m, p, b=None):
    d = json.dumps(b).encode() if b is not None else None
    r = urllib.request.Request(f"{Q}{p}", data=d, method=m,
                               headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=180) as x:
        raw = x.read()
        return json.loads(raw) if raw else {}


def scroll(c):
    pts, off = [], None
    while True:
        b = {"limit": 256, "with_payload": True, "with_vector": False}
        if off:
            b["offset"] = off
        d = qreq("POST", f"/collections/{c}/points/scroll", b).get("result", {})
        pts += d.get("points", [])
        off = d.get("next_page_offset")
        if not off:
            break
    return pts


def recreate(c):
    try:
        qreq("DELETE", f"/collections/{c}")
    except Exception:
        pass
    qreq("PUT", f"/collections/{c}",
         {"vectors": {"size": DIM, "distance": "Cosine", "on_disk": True}})
    for f in ("fact_key", "status", "subject", "slot"):
        try:
            qreq("PUT", f"/collections/{c}/index?wait=true",
                 {"field_name": f, "field_schema": "keyword"})
        except Exception:
            pass


# 1. immutable backup (read-only)
bk = json.load(open(BACKUP))
merged = {}
for p in bk:
    pl = p.get("payload") or {}
    t = (pl.get("text") or "").strip()
    if t:
        merged[p["id"]] = (pl, t)
print(f"backup: {len(bk)} pts, {len(merged)} with text", flush=True)

# 2. union current survivors (catches some post-6-29 memories)
cur = scroll(COLL)
added = 0
for p in cur:
    pl = p.get("payload") or {}
    t = (pl.get("text") or "").strip()
    if t and p["id"] not in merged:
        merged[p["id"]] = (pl, t)
        added += 1
print(f"current survivors: {len(cur)} pts, +{added} new (not in backup)", flush=True)

items = [(i, pl, t[:MAXCH]) for i, (pl, t) in merged.items()]
print(f"total to rebuild: {len(items)}", flush=True)

# 3. embed (global length-sort -> minimal padding waste)
print(f"loading model (CPU, {torch.get_num_threads()} threads)...", flush=True)
m = SentenceTransformer("Qwen/Qwen3-Embedding-0.6B", device="cpu")
order = sorted(range(len(items)), key=lambda k: len(items[k][2]))
vecs = [None] * len(items)
t0 = time.time()
for s in range(0, len(order), CHUNK):
    idxs = order[s:s + CHUNK]
    embs = m.encode([items[k][2] for k in idxs], normalize_embeddings=True,
                    convert_to_numpy=True, batch_size=32)
    for k, v in zip(idxs, embs):
        vecs[k] = v.tolist()
    print(f"embedded {min(s+CHUNK, len(order))}/{len(order)} ({time.time()-t0:.0f}s)", flush=True)

# 4. rebuild (only now, after everything is embedded in memory)
recreate(COLL)
out = [{"id": items[k][0], "vector": vecs[k], "payload": items[k][1]}
       for k in range(len(items))]
for s in range(0, len(out), 256):
    qreq("PUT", f"/collections/{COLL}/points?wait=true", {"points": out[s:s + 256]})
info = qreq("GET", f"/collections/{COLL}")["result"]
print(f"DONE deepmemo points={info['points_count']} "
      f"dim={info['config']['params']['vectors']['size']}", flush=True)
