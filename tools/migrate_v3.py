#!/usr/bin/env python3
"""
deepmemo v2 -> v3 migration / backfill.

Copies every point from SOURCE collection into TARGET collection (preserving
id + vector), backfilling the v3 bitemporal/key payload:
  - status defaults to "episodic" (raw turns = event log, never superseded)
  - extract_key() assigns (subject,slot) to fact-bearing points
    (explicit > topic/tag metadata > rule table)
  - within each fact_key group, sorted by ts: newest = "current",
    all older = "retired" with valid_to/retired_at/retired_by chained.

Idempotent w.r.t TARGET: recreates TARGET fresh each run (shadow only).
Never touches SOURCE. Run with the gateway venv python.

Usage:
  python migrate_v3.py <SOURCE_COLL> <TARGET_COLL> [--recreate]
"""
import sys, os, json, time, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from service_v3 import extract_key, VECTOR_SIZE  # single source of truth for keys

Q = os.getenv("HM_QDRANT_URL", "http://127.0.0.1:6333").rstrip("/")


def qreq(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(f"{Q}{path}", data=data, method=method,
                               headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=60) as resp:
        raw = resp.read()
        return json.loads(raw) if raw else {}


def scroll(coll):
    pts, off = [], None
    while True:
        b = {"limit": 256, "with_payload": True, "with_vector": True}
        if off:
            b["offset"] = off
        d = qreq("POST", f"/collections/{coll}/points/scroll", b)["result"]
        pts += d["points"]
        off = d.get("next_page_offset")
        if not off:
            break
    return pts


def recreate(target):
    try:
        qreq("DELETE", f"/collections/{target}")
    except Exception:
        pass
    qreq("PUT", f"/collections/{target}",
         {"vectors": {"size": VECTOR_SIZE, "distance": "Cosine", "on_disk": True}})
    for f in ("fact_key", "status", "subject", "slot"):
        try:
            qreq("PUT", f"/collections/{target}/index?wait=true",
                 {"field_name": f, "field_schema": "keyword"})
        except Exception:
            pass


def main():
    src, tgt = sys.argv[1], sys.argv[2]
    do_recreate = "--recreate" in sys.argv
    pts = scroll(src)
    print(f"[migrate] source={src} points={len(pts)}")

    # 1. backfill v3 fields + extract keys
    keyed = {}  # fact_key -> list of indices
    out = []
    for p in pts:
        pl = dict(p.get("payload", {}))
        text = (pl.get("text") or "").strip()
        ts = pl.get("ts") or 0.0
        subject, slot, extractor = extract_key(text, pl, pl.get("subject", ""),
                                               pl.get("slot", ""),
                                               pl.get("role", ""), pl.get("kind", ""))
        fact_key = f"{subject}::{slot}" if (subject and slot) else None
        pl.update({
            "schema_ver": 3, "subject": subject, "slot": slot,
            "fact_key": fact_key,
            "status": "current" if fact_key else "episodic",
            "valid_from": ts, "valid_to": None, "tx_from": ts,
            "retired_at": None, "retired_by": None, "supersedes": None,
            "extractor": extractor,
        })
        rec = {"id": p["id"], "vector": p["vector"], "payload": pl, "_ts": ts}
        if fact_key:
            keyed.setdefault(fact_key, []).append(len(out))
        out.append(rec)

    # 2. resolve supersession per key group (deterministic, by ts)
    retired_total = 0
    print(f"[migrate] keyed groups: {len(keyed)}")
    for fk, idxs in sorted(keyed.items()):
        idxs.sort(key=lambda i: out[i]["_ts"])
        members = [out[i] for i in idxs]
        print(f"  · {fk}  ({len(members)} members)")
        for m in members:
            tag = "CURRENT" if m is members[-1] else "retired"
            print(f"      [{tag}] {m['payload'].get('ts_iso')} "
                  f"{(m['payload'].get('text') or '')[:70].strip()}")
        for j in range(len(members) - 1):
            cur, nxt = members[j], members[j + 1]
            cur["payload"].update({
                "status": "retired", "valid_to": nxt["_ts"],
                "retired_at": nxt["_ts"], "retired_by": nxt["id"]})
            nxt["payload"]["supersedes"] = cur["id"]
            retired_total += 1
        members[-1]["payload"]["status"] = "current"

    # 3. write to target
    if do_recreate:
        recreate(tgt)
    BATCH = 128
    written = 0
    for i in range(0, len(out), BATCH):
        chunk = out[i:i + BATCH]
        qreq("PUT", f"/collections/{tgt}/points?wait=true",
             {"points": [{"id": r["id"], "vector": r["vector"],
                          "payload": r["payload"]} for r in chunk]})
        written += len(chunk)
    info = qreq("GET", f"/collections/{tgt}")["result"]
    n_current = sum(1 for r in out if r["payload"]["status"] == "current")
    n_retired = sum(1 for r in out if r["payload"]["status"] == "retired")
    n_epis = sum(1 for r in out if r["payload"]["status"] == "episodic")
    print(f"\n[migrate] target={tgt} written={written} "
          f"target_points={info.get('points_count')}")
    print(f"[migrate] status: current={n_current} retired={n_retired} "
          f"episodic={n_epis}  (retired during migration={retired_total})")
    assert written == len(pts), "WRITTEN != SOURCE COUNT"
    print("[migrate] OK: count parity source==target")


if __name__ == "__main__":
    main()
