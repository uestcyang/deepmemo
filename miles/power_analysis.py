#!/usr/bin/env python3
"""MILES 弱标签闸门 功效分析 (B部分), 2026-07-31
只读计算脚本:不连生产、不改任何文件、零外网请求。
效应量输入来自 shadow_gate_replay.py 的实跑结果(见同目录 stdout 记录)与
daily_enhance 07-31 报告实测表格(本脚本对其重新计算,不直接抄数)。
"""
import math

z_alpha2 = 1.959963985  # alpha=0.05 two-sided
z_beta = 0.841621234    # power=0.80

def one_sample_vs_fixed_baseline(p0, p1, z_a=z_alpha2, z_b=z_beta):
    """H0: p = p0 (已知基线,来自全量 overlap>=0.30 正例率)
       H1: p = p1 (gate 后正例率)
       单样本比例检验所需 n (每组/单组)。"""
    num = (z_a * math.sqrt(p0 * (1 - p0)) + z_b * math.sqrt(p1 * (1 - p1))) ** 2
    den = (p1 - p0) ** 2
    return num / den

def two_sample_equal_n(p1, p2, z_a=z_alpha2, z_b=z_beta):
    """经典独立双样本比例检验, 等大小两组, 所需每组 n。"""
    pbar = (p1 + p2) / 2
    num = (z_a * math.sqrt(2 * pbar * (1 - pbar)) + z_b * math.sqrt(p1*(1-p1)+p2*(1-p2))) ** 2
    den = (p1 - p2) ** 2
    return num / den

if __name__ == "__main__":
    p0, p1 = 0.0183, 0.0214  # 全量 vs reply_len>=150 gate 后正例率(daily_enhance 07-31 复核值)
    n1 = one_sample_vs_fixed_baseline(p0, p1)
    n2 = two_sample_equal_n(p0, p1)
    print(f"effect size: p0={p0} p1={p1}  delta={p1-p0:+.4f}  relative={ (p1-p0)/p0:+.1%}")
    print(f"z_alpha/2={z_alpha2}  z_beta={z_beta}  (alpha=0.05 two-sided, power=0.80)")
    print(f"[A] one-sample-vs-fixed-baseline n_required = {n1:.1f}  -> ceil {math.ceil(n1)}")
    print(f"[B] two-sample-equal-n (per group) n_required = {n2:.1f}  -> ceil {math.ceil(n2)}  (total {2*math.ceil(n2)})")

    # 增长速率投影(用 shadow_gate_replay 实跑窗口: 2672 adoption events / 21.05 days,
    # 其中 reply_len>=150 的有 9385 (来自 daily_enhance 07-31 复核表, 全量席位口径,
    # 非 adoption-event 口径 —— 这里分别投影两种口径,避免混淆)
    days_window = 21.05
    gated_seats_in_window = 9385
    rate_seats_per_day = gated_seats_in_window / days_window
    print(f"\ngated-seat growth rate = {gated_seats_in_window}/{days_window:.2f}d = {rate_seats_per_day:.1f} seats/day")
    for label, n in (("A (one-sample)", n1), ("B (two-sample per-group)", n2)):
        remaining = max(0, n - gated_seats_in_window)
        days_needed = remaining / rate_seats_per_day
        print(f"  target {label}: n={math.ceil(n)}  remaining={remaining:.0f}  "
              f"days_needed={days_needed:.1f}")
        # expected positive count at target n at rate p1
        print(f"    expected positives at n={math.ceil(n)} @ p1={p1}: {n*p1:.0f}  (current positives observed: 201)")
