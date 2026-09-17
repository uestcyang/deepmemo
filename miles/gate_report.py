#!/usr/bin/env python3
"""MILES 门槛/健康只读报告 (v1, 2026-07-31)

纯只读:只读 ~/.deepmemo/miles/incoming/{mac,host}/*.jsonl 与各实例 bandit_*.json。
绝不写、绝不改召回行为。用途:

  1. 「2k recall 事件」门槛进度(skill deepmemo-embedding-backend 里定的下一道门)
  2. adoption join 健康度(exact vs latest;全 latest = join 退化)
  3. **adoption overlap 阈值扫描** —— 现行 0.30 是拍脑袋定的弱标签边界,
     这里给出不同阈值下的正例数,用来判断「训小选择头」的监督信号够不够
  4. bandit 四件套③:臂占比是否病态(>90%)

用法: python3 miles_gate_report.py [--incoming DIR] [--bandit-glob GLOB]
"""
import argparse
import glob
import json
import os
from collections import Counter, defaultdict

GATE_RECALL = 2000          # skill 里写死的开门条件
LIVE_THRESHOLD = 0.30       # 生产在用的 adoption 弱标签阈值
SWEEP = [0.05, 0.10, 0.15, 0.20, 0.25, 0.30, 0.40, 0.50]


def load(incoming):
    recs = defaultdict(list)
    files = sorted(glob.glob(os.path.join(incoming, "*", "*.jsonl")))
    if not files:
        raise SystemExit(f"[FATAL] no jsonl under {incoming}/*/*.jsonl")
    for fp in files:
        host = os.path.basename(os.path.dirname(fp))
        inst = os.path.basename(fp)[:-6]
        with open(fp, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    recs["_bad"].append(1)
                    continue
                d["_host"], d["_inst"] = host, inst
                recs[d.get("type", "?")].append(d)
    return recs, files


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--incoming",
                    default=os.path.expanduser("~/.deepmemo/miles/incoming"))
    ap.add_argument("--bandit-glob",
                    default=os.path.expanduser("~/.deepmemo/miles/bandit_*.json"))
    a = ap.parse_args()

    recs, files = load(a.incoming)
    recall, adoption = recs["recall"], recs["adoption"]
    bad = len(recs.get("_bad", []))

    print("=" * 66)
    print("MILES GATE / HEALTH REPORT   (read-only)")
    print(f"sources: {len(files)} jsonl   corrupt lines: {bad}")
    print("=" * 66)

    # ---- 1. gate ----
    n = len(recall)
    print(f"\n[1] RECALL-EVENT GATE  {n}/{GATE_RECALL}  "
          f"-> {'CROSSED' if n >= GATE_RECALL else 'not yet'}")
    per = Counter(r["_inst"] for r in recall)
    for k, v in per.most_common():
        print(f"      {k:10s} {v:5d}")

    # ---- 2. join health ----
    joins = Counter(d.get("join", "?") for d in adoption)
    tot = sum(joins.values()) or 1
    print(f"\n[2] ADOPTION JOIN  n={tot}")
    for k, v in joins.most_common():
        print(f"      {k:10s} {v:5d}  {v/tot:6.1%}")
    if joins.get("latest", 0) / tot > 0.30:
        print("      !! latest-join 占比过高 = exact join 在退化,查 query 指纹")

    # ---- 3. adoption overlap threshold sweep (核心) ----
    ov = [lb.get("overlap", 0.0)
          for d in adoption for lb in (d.get("labels") or [])]
    print(f"\n[3] ADOPTION OVERLAP SWEEP   labeled seats={len(ov)}")
    if ov:
        print(f"      {'thresh':>7s} {'pos':>7s} {'pos_rate':>9s}")
        for t in SWEEP:
            p = sum(1 for x in ov if x >= t)
            mark = "   <= LIVE" if abs(t - LIVE_THRESHOLD) < 1e-9 else ""
            print(f"      {t:7.2f} {p:7d} {p/len(ov):9.2%}{mark}")
        nz = [x for x in ov if x > 0]
        print(f"      nonzero seats: {len(nz)} ({len(nz)/len(ov):.1%})   "
              f"all-zero: {len(ov)-len(nz)}")
        if nz:
            nz.sort()
            q = lambda p: nz[min(len(nz) - 1, int(len(nz) * p))]
            print(f"      nonzero pctiles  p50={q(.5):.3f} "
                  f"p90={q(.9):.3f} p99={q(.99):.3f} max={nz[-1]:.3f}")

    # ---- 4. bandit health ----
    print("\n[4] BANDIT ARM HEALTH  (四件套③: 单臂占比 >90% = 病态)")
    for p in sorted(glob.glob(a.bandit_glob)):
        try:
            d = json.load(open(p))
        except Exception as e:
            print(f"      {p}: UNREADABLE {e}")
            continue
        arms = d.get("arms", {})
        tp = sum(x.get("pulls", 0) for x in arms.values()) or 1
        inst = os.path.basename(p)[7:-5]
        worst = max(arms.items(), key=lambda kv: kv[1].get("pulls", 0))
        share = worst[1].get("pulls", 0) / tp
        flag = "  !! PATHOLOGICAL" if share > 0.90 else ""
        wins = sum(x.get("wins", 0) for x in arms.values())
        print(f"      {inst:10s} pulls={tp:5d} wins={wins:4d} "
              f"({wins/tp:5.1%})  top={worst[0]}@{share:.0%}{flag} "
              f"updated={d.get('updated', '?')[:16]}")
        if tp == 0:
            print("      !! pulls=0 → adoption join 可能断了")


if __name__ == "__main__":
    main()
