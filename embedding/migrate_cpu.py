#!/usr/bin/env python3
"""One-shot CPU migration: re-embed all deepmemo collections to 1024-dim
Qwen3-Embedding-0.6B. Key speedup vs the HTTP path: encode with GLOBAL
length-sorting (ST pads per-batch, so length-homogeneous chunks kill the
padding waste that made 64-at-a-time crawl) + all CPU threads + 2000-char cap.
Same model as the serving server -> vectors are consistent. Idempotent."""
import json, os, sys, time, urllib.request
os.environ.setdefault("HF_HUB_OFFLINE", "1")
for k in ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
    os.environ.pop(k, None)
import torch
torch.set_num_threads(int(os.getenv("NTHREADS", str(os.cpu_count() or 8))))
from sentence_transformers import SentenceTransformer

Q = "http://127.0.0.1:6333"
DIM = 1024
MAXCH = int(os.getenv("MAXCH", "2000"))
CHUNK = 384
COLLS = sys.argv[1:] or ["deepmemo", "deepmemo_demo",
                         "deepmemo_demo", "deepmemo_demo"]
BK = os.path.expanduser("~/.deepmemo/embedding/reembed_backup")
os.makedirs(BK, exist_ok=True)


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


print(f"loading model (CPU, {torch.get_num_threads()} threads)...", flush=True)
_t = time.time()
m = SentenceTransformer("Qwen/Qwen3-Embedding-0.6B", device="cpu")
print(f"loaded in {time.time()-_t:.0f}s", flush=True)

for c in COLLS:
    try:
        pts = scroll(c)
    except Exception as e:
        print(f"[skip] {c}: {e}", flush=True)
        continue
    json.dump(pts, open(f"{BK}/{c}.json", "w", encoding="utf-8"), ensure_ascii=False)
    good = [(p["id"], p.get("payload", {}),
             (p.get("payload", {}).get("text") or "").strip()[:MAXCH]) for p in pts]
    good = [(i, pl, t) for (i, pl, t) in good if t]
    print(f"[{c}] scrolled={len(pts)} embed={len(good)} (cap {MAXCH}ch, backed up)", flush=True)
    if not good:
        recreate(c)
        print(f"[{c}] empty -> recreated 1024", flush=True)
        continue
    order = sorted(range(len(good)), key=lambda k: len(good[k][2]))  # global length sort
    vecs = [None] * len(good)
    t0 = time.time()
    for s in range(0, len(order), CHUNK):
        idxs = order[s:s + CHUNK]
        embs = m.encode([good[k][2] for k in idxs], normalize_embeddings=True,
                        convert_to_numpy=True, batch_size=32)
        for k, v in zip(idxs, embs):
            vecs[k] = v.tolist()
        print(f"[{c}] embedded {min(s+CHUNK, len(order))}/{len(order)}  ({time.time()-t0:.0f}s)", flush=True)
    recreate(c)
    pts_out = [{"id": good[k][0], "vector": vecs[k], "payload": good[k][1]}
               for k in range(len(good))]
    for s in range(0, len(pts_out), 256):
        qreq("PUT", f"/collections/{c}/points?wait=true", {"points": pts_out[s:s + 256]})
    info = qreq("GET", f"/collections/{c}")["result"]
    print(f"[{c}] DONE points={info['points_count']} "
          f"dim={info['config']['params']['vectors']['size']}", flush=True)
print("ALL DONE", flush=True)
