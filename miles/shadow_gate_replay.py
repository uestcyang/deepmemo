#!/usr/bin/env python3
"""MILES bandit reward 影子闸门(reply_len>=150)回放对比器 (v1, 2026-07-31)

纯只读:只读 ~/.deepmemo/miles/incoming/{mac,host}/*.jsonl(已有的、由
aggregate.py 每日 cron 同步的 MILES 三元组埋点)。不连生产库、不改任何文件、
不重启任何 bot 进程、零外网请求。

背景:生产 bandit reward 计算(deepmemory/__init__.py::_miles_on_turn /
_memcon_update)对每个 adoption 事件都无条件计算
    hit = max(overlap over labels) >= MEMCON_ADOPT_TH(0.30)
并用 hit 去更新 Thompson-Sampling 臂的 Beta(a,b) 后验——不看 reply_len。
daily_enhance 07-31 报告实测:reply_len<150 的席位里回复短到 3-gram 分母
必然接近 0,overlap 系统性趋零 = 假负例主导那个区间的标签。

本脚本不改生产计算,而是利用**生产已经在记的** adoption 记录里的
`reply_len` 与逐候选 `overlap`(v3.7 起就有,与 reply_len 闸门无关,一直都在),
离线重放两条计数轨迹:
  - "生产"轨迹 = 现状,reply_len<150 的事件照常计入 pull/win/loss
  - "影子"轨迹 = reply_len<150 的事件整个跳过(不计 pull,不算赢也不算输)
两条轨迹用同一份历史事件、同一个已选中的臂(臂的选择本身不受影子重放影响,
影子只改「同一次选择该记不记入学习信号」),所以可以直接比 arm 胜率/
累计reward/悔值,而不需要改动或重启任何生产进程。

用法:
  python3 shadow_gate_replay.py [--incoming DIR] [--gate 150] [--adopt-th 0.30]
                                 [--since ISO] [--out shadow_events.jsonl]

输出:
  1. stdout 每实例 + 汇总的 生产 vs 影子 对比表(pull数/胜率/累计reward/悔值)
  2. --out 指定的 jsonl:逐事件明细(event id, instance, arm, 生产reward,
     影子reward或null, reply_len, max_overlap, ts)——这就是任务要求的
     「独立文件」影子数据,供一周后重放对比用同一份历史重新过一遍即可,
     不需要任何新的常驻记录器或定时器。
"""
import argparse
import glob
import json
import os
from collections import defaultdict, OrderedDict


def load_all(incoming):
    """按 instance 分组,保持文件内原始追加顺序(= 时间顺序)。"""
    by_inst = defaultdict(list)
    files = sorted(glob.glob(os.path.join(incoming, "*", "*.jsonl")))
    if not files:
        raise SystemExit(f"[FATAL] no jsonl under {incoming}/*/*.jsonl")
    bad = 0
    for fp in files:
        with open(fp, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    bad += 1
                    continue
                inst = d.get("instance") or os.path.basename(fp)[:-6]
                by_inst[inst].append(d)
    return by_inst, files, bad


def build_events(by_inst, adopt_th):
    """逐 instance 重建事件:event id -> {arm, reply_len, max_overlap,
    prod_reward(生产实际记的 reward,来自紧随 adoption 之后的非-punish
    bandit 记录), ts}。

    join 方式:
      arm      : recall 记录里 event==eid 时的 arm 字段(recall 时就定的臂)
      prod_rwd : adoption 记录之后紧邻的第一条 type=bandit 且 punish!=True
                 的记录(生产代码里 _miles_on_turn 对同一事件是
                 adoption-emit 后同步紧跟 memcon_update-emit,单线程写,
                 文件内顺序即调用顺序,可位置配对)
    """
    events = OrderedDict()
    n_punish = 0
    for inst, recs in by_inst.items():
        recall_arm = {}
        awaiting = None  # eid of the adoption emitted, waiting for its bandit pair
        for r in recs:
            t = r.get("type")
            if t == "recall":
                eid = r.get("event")
                if eid:
                    recall_arm[eid] = r.get("arm", "")
            elif t == "adoption":
                eid = r.get("event")
                labels = r.get("labels") or []
                max_ov = max((l.get("overlap", 0.0) for l in labels), default=None)
                ev = {
                    "instance": inst, "event": eid,
                    "arm": recall_arm.get(eid, ""),
                    "reply_len": r.get("reply_len", 0),
                    "max_overlap": max_ov,
                    "ts": r.get("ts") or r.get("iso"),
                    "prod_reward": None,   # filled by the paired bandit record, if any
                    "has_labels": bool(labels),
                }
                events[(inst, eid)] = ev
                awaiting = eid if labels else None
            elif t == "bandit":
                if r.get("punish"):
                    n_punish += 1
                    awaiting = None
                    continue
                if awaiting is not None:
                    key = (inst, awaiting)
                    if key in events:
                        events[key]["prod_reward"] = r.get("reward")
                        # sanity cross-check: recall-time arm should equal bandit-time arm
                        events[key]["arm_bandit"] = r.get("arm")
                    awaiting = None
    return list(events.values()), n_punish


def summarize(events, gate, adopt_th):
    """对每条曲线(prod / shadow)算 pull/win/胜率/累计reward/悔值,per-arm 和汇总。"""
    def new_arm_stats():
        return {"pulls": 0, "wins": 0}

    prod_arms = defaultdict(new_arm_stats)
    shadow_arms = defaultdict(new_arm_stats)
    prod_series, shadow_series = [], []  # (t_idx, arm, reward) in event order

    scored = [e for e in events if e["prod_reward"] is not None]
    scored.sort(key=lambda e: (e["ts"] is None, e["ts"]))

    for e in scored:
        arm = e["arm"] or e.get("arm_bandit") or "?"
        rwd = bool(e["prod_reward"])
        prod_arms[arm]["pulls"] += 1
        if rwd:
            prod_arms[arm]["wins"] += 1
        prod_series.append((arm, rwd))

        if (e["reply_len"] or 0) >= gate:
            shadow_arms[arm]["pulls"] += 1
            if rwd:
                shadow_arms[arm]["wins"] += 1
            shadow_series.append((arm, rwd))

    def curve_metrics(series, arms):
        n = len(series)
        cum_reward = sum(1 for _, r in series if r)
        win_rate = cum_reward / n if n else 0.0
        per_arm = {a: {"pulls": s["pulls"], "wins": s["wins"],
                        "win_rate": (s["wins"] / s["pulls"] if s["pulls"] else 0.0)}
                   for a, s in arms.items()}
        # regret proxy: at each step t, best empirical arm mean *seen so far*
        # (using data up to and including t, since this is a historical replay,
        # not an online decision) minus the realized reward of the arm actually
        # pulled at t. Cumulative sum = "回顾式" regret against the best-known arm.
        running_pulls = defaultdict(int)
        running_wins = defaultdict(int)
        regret_cum = 0.0
        regret_curve = []
        for arm, rwd in series:
            running_pulls[arm] += 1
            running_wins[arm] += 1 if rwd else 0
            best_rate = max(
                (running_wins[a] / running_pulls[a] for a in running_pulls if running_pulls[a] > 0),
                default=0.0)
            regret_cum += best_rate - (1.0 if rwd else 0.0)
            regret_curve.append(regret_cum)
        return {
            "n": n, "cum_reward": cum_reward, "win_rate": round(win_rate, 4),
            "per_arm": per_arm,
            "cum_regret": round(regret_cum, 3),
            "final_regret_per_pull": round(regret_cum / n, 4) if n else None,
        }

    return {
        "prod": curve_metrics(prod_series, prod_arms),
        "shadow": curve_metrics(shadow_series, shadow_arms),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--incoming", default=os.path.expanduser("~/.deepmemo/miles/incoming"))
    ap.add_argument("--gate", type=int, default=150)
    ap.add_argument("--adopt-th", type=float, default=0.30)
    ap.add_argument("--out", default=None, help="写逐事件明细 jsonl(独立文件,只读产出)")
    a = ap.parse_args()

    by_inst, files, bad = load_all(a.incoming)
    events, n_punish = build_events(by_inst, a.adopt_th)

    print("=" * 74)
    print("MILES SHADOW GATE REPLAY  (read-only, reply_len >= %d gate)" % a.gate)
    print(f"sources: {len(files)} jsonl   corrupt lines: {bad}   instances: {len(by_inst)}")
    print(f"total adoption events joined: {len(events)}   "
          f"scored (prod bandit-paired): {sum(1 for e in events if e['prod_reward'] is not None)}   "
          f"correction-punish events (unaffected by gate, excluded from this table): {n_punish}")
    print("=" * 74)

    # overall
    overall = summarize(events, a.gate, a.adopt_th)
    print("\n[OVERALL]  prod vs shadow")
    for k in ("prod", "shadow"):
        m = overall[k]
        print(f"  {k:7s} n={m['n']:5d}  cum_reward={m['cum_reward']:5d}  "
              f"win_rate={m['win_rate']:.2%}  cum_regret={m['cum_regret']:8.2f}  "
              f"regret/pull={m['final_regret_per_pull']}")
    print("\n  per-arm win_rate (prod -> shadow):")
    arms = sorted(set(overall["prod"]["per_arm"]) | set(overall["shadow"]["per_arm"]))
    for arm in arms:
        p = overall["prod"]["per_arm"].get(arm, {"pulls": 0, "wins": 0, "win_rate": 0.0})
        s = overall["shadow"]["per_arm"].get(arm, {"pulls": 0, "wins": 0, "win_rate": 0.0})
        print(f"    {arm:10s} prod: {p['pulls']:4d} pulls, {p['win_rate']:6.1%}   "
              f"shadow: {s['pulls']:4d} pulls, {s['win_rate']:6.1%}   "
              f"delta={s['win_rate']-p['win_rate']:+.1%}")

    # per instance
    print("\n[PER INSTANCE]")
    per_inst_events = defaultdict(list)
    for e in events:
        per_inst_events[e["instance"]].append(e)
    for inst in sorted(per_inst_events):
        m = summarize(per_inst_events[inst], a.gate, a.adopt_th)
        p, s = m["prod"], m["shadow"]
        print(f"  {inst:10s} prod n={p['n']:4d} win={p['win_rate']:6.1%} regret/pull={p['final_regret_per_pull']}"
              f"   |  shadow n={s['n']:4d} win={s['win_rate']:6.1%} regret/pull={s['final_regret_per_pull']}"
              f"   (dropped {p['n']-s['n']} short-reply events, "
              f"{(p['n']-s['n'])/p['n']:.1%})" if p['n'] else "")

    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            for e in events:
                rec = {
                    "event": e["event"], "instance": e["instance"], "arm": e["arm"],
                    "prod_reward": e["prod_reward"],
                    "shadow_reward": (e["prod_reward"] if (e["reply_len"] or 0) >= a.gate
                                       and e["prod_reward"] is not None else None),
                    "reply_len": e["reply_len"], "max_overlap": e["max_overlap"],
                    "ts": e["ts"], "gated_out": (e["reply_len"] or 0) < a.gate,
                }
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        print(f"\n[OUT] wrote {len(events)} event records -> {a.out}")


if __name__ == "__main__":
    main()
