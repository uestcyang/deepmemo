#!/usr/bin/env python3
"""audit_orphan_retired.py —— 「孤儿退休」审计(deepmemo v3.13 补漏,2026-09-16)

要治的病:某点 status=retired 且 retired_by 指向的赢家点**已不在库里**。
根因:_point_id = sha256(text + json(payload))[:32],id 依赖整个 payload,
赢家点后续任何 payload 变动都会换新 id 落库,旧指针随即悬空。
后果:该记忆被 /recall 默认隐藏,而"取代它"的内容不存在 = 净丢失,
      且 /health 与任何计数都看不出来。

⚠️ 判据纪律(2026-09-16 踩过的坑,别再犯):
   指针悬空只是**发现线索**,不是恢复判据。能不能恢复必须回到 v3.13 的 B2 规则
   重新按内容算一次 —— 只看指针就恢复,实测会把 12 条库里已有逐字相同活点的
   记忆重新放出来。

用法:
    python3 audit_orphan_retired.py            # 只报告(默认,安全)
    python3 audit_orphan_retired.py --apply    # 按 B2 规则修正
退出码:0=无孤儿;1=有孤儿待处理(报告模式);2=已修正
"""
import json, urllib.request, collections, sys, time

BASE = "http://127.0.0.1:6333"
THR = float(__import__("os").getenv("HM_DEDUP_MIN_COS", "0.985"))
COLLECTIONS = ("deepmemo", "deepmemo_demo", "deepmemo_demo")
APPLY = "--apply" in sys.argv


def req(path, body=None, method="POST"):
    r = urllib.request.Request(
        BASE + path,
        data=(json.dumps(body).encode() if body is not None else None),
        headers={"Content-Type": "application/json"}, method=method)
    return json.load(urllib.request.urlopen(r, timeout=300))["result"]


def scroll(coll, with_vec=False):
    out, nxt = [], None
    while True:
        b = {"limit": 1000, "with_payload": True, "with_vectors": with_vec}
        if nxt:
            b["offset"] = nxt
        d = req(f"/collections/{coll}/points/scroll", b)
        out += d.get("points", [])
        nxt = d.get("next_page_offset")
        if not nxt:
            break
    return out


def norm(t):
    return " ".join((t or "").split())


def main():
    total_orphan = total_restored = total_reretired = 0
    for coll in COLLECTIONS:
        try:
            pts = scroll(coll, with_vec=True)
        except Exception as e:
            print(f"[{coll}] SKIP: {e}")
            continue
        ids = {str(p["id"]) for p in pts}
        orphans = []
        for p in pts:
            pl = p.get("payload") or {}
            if pl.get("status") != "retired":
                continue
            if pl.get("fact_key"):          # keyed 事实更替是确定性的,不在此列
                continue
            rb = pl.get("retired_by")
            if not rb or str(rb) in ids:    # 赢家还在 => 退休仍然成立
                continue
            orphans.append(p)
        if not orphans:
            print(f"== {coll}: 孤儿退休 0 条  OK")
            continue
        total_orphan += len(orphans)
        restore, reretire = [], []
        for p in orphans:
            v = p.get("vector")
            if isinstance(v, dict):
                v = list(v.values())[0]
            if not v:
                restore.append((p, None))
                continue
            mykind = (p["payload"].get("kind") or "")
            mytext = norm(p["payload"].get("text"))
            hits = req(f"/collections/{coll}/points/search", {
                "vector": v, "limit": 5, "with_payload": True,
                "filter": {"must_not": [
                    {"key": "status", "match": {"value": "relation"}},
                    {"key": "status", "match": {"value": "transition"}},
                    {"key": "status", "match": {"value": "retired"}}]}})
            live = None
            for h in hits:
                if str(h["id"]) == str(p["id"]):
                    continue
                hp = h.get("payload") or {}
                if (hp.get("kind") or "") != mykind:
                    continue
                exact = norm(hp.get("text")) == mytext
                if exact or h["score"] >= THR:
                    live = (h, exact, h["score"])
                    break
            (reretire if live else restore).append((p, live))
        print(f"== {coll}: 孤儿退休 {len(orphans)} 条 "
              f"-> 该恢复 {len(restore)} / 该退回(真重复) {len(reretire)}")
        for p, _ in restore[:3]:
            print("   [恢复]", (p["payload"].get("text") or "")[:80].replace("\n", " "))
        if not APPLY:
            continue
        for p, _ in restore:
            pl = p["payload"]
            st = "relation" if pl.get("kind") == "relation" else "episodic"
            req(f"/collections/{coll}/points/payload", {
                "payload": {"status": st, "retired_at": None, "retired_by": None,
                            "restored_at": time.time(),
                            "restore_reason": "orphan_retire_v313"},
                "points": [p["id"]]})
        for p, live in reretire:
            h, exact, sc = live
            req(f"/collections/{coll}/points/payload", {
                "payload": {"status": "retired", "retired_at": time.time(),
                            "retired_by": h["id"], "conflict_check": "dedup",
                            "restore_reason": None,
                            "retire_reason": ("dedup_v313_exact_text" if exact
                                              else f"dedup_v313_cos_{sc:.4f}")},
                "points": [p["id"]]})
        total_restored += len(restore)
        total_reretired += len(reretire)
    if not total_orphan:
        print("ORPHAN_RETIRE: clean")
        return 0
    if APPLY:
        print(f"APPLIED restored={total_restored} reretired={total_reretired}")
        return 2
    print(f"ORPHAN_RETIRE: {total_orphan} 条待处理(加 --apply 修正)")
    return 1


if __name__ == "__main__":
    sys.exit(main())
