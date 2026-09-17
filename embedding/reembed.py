#!/usr/bin/env python3
"""Re-embed every point in the deepmemo collections from 2048-dim (dead VL model
/ SHA256 hash garbage) to 1024-dim Qwen3-Embedding-0.6B. Preserves id + payload;
only the vector changes. Backs up raw points to JSON first, then recreates each
collection fresh at 1024 and re-upserts. Idempotent (re-runnable)."""
import json, os, sys, time, urllib.request

Q = os.getenv("HM_QDRANT_URL", "http://127.0.0.1:6333").rstrip("/")
EMB = os.getenv("EMB_URL", "http://127.0.0.1:8011/v1/embeddings")
DIM = 1024
BATCH = 64
COLLECTIONS = sys.argv[1:] or ["deepmemo", "deepmemo_demo",
                               "deepmemo_demo", "deepmemo_demo"]
BACKUP_DIR = os.path.expanduser("~/.deepmemo/embedding/reembed_backup")
os.makedirs(BACKUP_DIR, exist_ok=True)


def qreq(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(f"{Q}{path}", data=data, method=method,
                               headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=180) as resp:
        raw = resp.read()
        return json.loads(raw) if raw else {}


def embed_batch(texts):
    data = json.dumps({"model": "embedding", "input": texts}).encode()
    r = urllib.request.Request(EMB, data=data, method="POST",
                               headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=600) as resp:
        j = json.loads(resp.read())
    return [d["embedding"] for d in j["data"]]


def scroll(coll):
    pts, off = [], None
    while True:
        b = {"limit": 256, "with_payload": True, "with_vector": False}
        if off:
            b["offset"] = off
        d = qreq("POST", f"/collections/{coll}/points/scroll", b).get("result", {})
        pts += d.get("points", [])
        off = d.get("next_page_offset")
        if not off:
            break
    return pts


def recreate(coll):
    try:
        qreq("DELETE", f"/collections/{coll}")
    except Exception:
        pass
    qreq("PUT", f"/collections/{coll}",
         {"vectors": {"size": DIM, "distance": "Cosine", "on_disk": True}})
    for f in ("fact_key", "status", "subject", "slot"):
        try:
            qreq("PUT", f"/collections/{coll}/index?wait=true",
                 {"field_name": f, "field_schema": "keyword"})
        except Exception:
            pass


def main():
    for coll in COLLECTIONS:
        try:
            pts = scroll(coll)
        except Exception as e:
            print(f"[skip] {coll}: {e}", flush=True)
            continue
        with open(os.path.join(BACKUP_DIR, f"{coll}.json"), "w", encoding="utf-8") as f:
            json.dump(pts, f, ensure_ascii=False)
        items = [(p["id"], p.get("payload", {}),
                  (p.get("payload", {}).get("text") or "").strip()) for p in pts]
        good = [(i, pl, t) for (i, pl, t) in items if t]
        dropped = len(items) - len(good)
        print(f"[{coll}] scrolled={len(pts)} withtext={len(good)} dropped_empty={dropped} "
              f"(backed up to {BACKUP_DIR}/{coll}.json)", flush=True)
        recreate(coll)
        n, t0 = 0, time.time()
        for s in range(0, len(good), BATCH):
            chunk = good[s:s + BATCH]
            vecs = embed_batch([t for (_, _, t) in chunk])
            pts_out = [{"id": i, "vector": v, "payload": pl}
                       for ((i, pl, _), v) in zip(chunk, vecs)]
            qreq("PUT", f"/collections/{coll}/points?wait=true", {"points": pts_out})
            n += len(pts_out)
            print(f"[{coll}] {n}/{len(good)}  ({time.time()-t0:.0f}s)", flush=True)
        info = qreq("GET", f"/collections/{coll}")["result"]
        print(f"[{coll}] DONE points={info['points_count']} "
              f"dim={info['config']['params']['vectors']['size']}", flush=True)


if __name__ == "__main__":
    main()
