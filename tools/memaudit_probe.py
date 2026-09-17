#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""memaudit_probe.py — deepmemo 只读审计探针 v1 (2026-07-10)

出身:一次架构调研里 ROI 最高的可抄结论 ——「审计 hash 链 + 独立抽查 agent」
在 deepmemo 的落地。实查发现溯源链大头本就在:
point id = sha256(text + 写入上下文) 派生、transition 变更史(v3.2)、relation 边
(v3.5)、instance/machine/session/ts 全在 payload——缺的只是"没人回头核对"。
本探针补上这一环:纯只读(仅 scroll/GET),零写入生产 collection,
探针自身状态只落 ~/.deepmemo/logs/。

检查项:
  I1 内容完整性   重算 point_id == 实际 id(payload 被篡改/位腐/字段漂移即红;
     仅对 2026-07-01 后写入的点判红——更老的点可能经 v3 迁移保留旧 id,只警)
  I2 keyed 唯一性 同一 fact_key 至多一条 status=current(supersession 核心不变量)
  I3 引用完整性   retired_by / supersedes / relation from_id/to_id 指向存在的点
  I4 transition   transition_to / transition_from 指向存在的点
  I5 schema 齐全  必填字段非缺(text/space/instance/ts/status/schema_ver)
  I6 判定盲区面   conflict_check=failed 占比 + 近7天新增(fail-open 是设计,
     但盲区必须可见;只报不红,红线交给 /health 的实时计数)

退出码:0=绿  1=红(违例详情在 log,并 touch logs/MEMAUDIT_RED 供外部巡检发现)
        2=探针自身故障(qdrant 不可达等——探针坏了也要可见,不许静默装绿)
跑法:python3 ~/.deepmemo/memaudit_probe.py   (cron 每周一 05:10 自动)
"""
import hashlib
import json
import math
import os
import sys
import time
import urllib.request

sys.path.insert(0, os.path.expanduser("~/.deepmemo/bin"))
try:
    # Optional: your own alerting component with stateful backoff
    # ("new issue -> push now / old issue -> 1-3-7 day backoff / cleared -> one
    # receipt then shut up"). NOT part of this project — point
    # DEEPMEMO_ALERT_MODULE at yours, or leave it and get the print-only stub.
    _alert_mod = os.getenv("DEEPMEMO_ALERT_MODULE", "alert_sink")
    Nag = __import__(_alert_mod, fromlist=["Nag"]).Nag  # type: ignore
except Exception:  # pragma: no cover - standalone fallback
    class Nag:  # minimal drop-in so the probe runs without the host framework
        """Prints instead of pushing. Replace with your own alert sink.

        Contract used by this probe:
          .state -> dict with "issues": {key: {"rounds": int}}
          .report(issues=dict[key]=text, title=str, summary=str, all_clear=str,
                  level=str) -> (pushed: bool, why: str)
        """

        def __init__(self, name):
            self.name = name
            self.state = {"issues": {}}

        def report(self, issues=None, title="", summary="", all_clear="", level="warn", **_kw):
            issues = issues or {}
            if issues:
                print("[%s][%s] %s — %s" % (self.name, level, title, summary))
                for k, v in issues.items():
                    print("   - %s: %s" % (k, v))
                return True, "printed %d issue(s)" % len(issues)
            if all_clear:
                print("[%s] %s" % (self.name, all_clear))
            return False, "no issues"

def _admin_hdrs(extra=None):
    h = dict(extra or {})
    try:
        t = open(os.path.expanduser("~/.deepmemo/.admin_token")).read().strip()
        if t:
            h["X-Mem-Token"] = t
    except Exception:
        pass
    return h


QDRANT = os.environ.get("MEMAUDIT_QDRANT", "http://127.0.0.1:6333")
LOGDIR = os.path.expanduser("~/.deepmemo/logs")
LOG = os.path.join(LOGDIR, "memaudit.log")
STATE = os.path.join(LOGDIR, "memaudit_state.json")
REDFLAG = os.path.join(LOGDIR, "MEMAUDIT_RED")
# 2026-07-01 00:00 UTC = 1782864000:此后写入的点必为 v3 原生(迁移在 06-29),
# id 公式恒定可硬判;更早的点可能保留迁移前旧 id,只计 legacy 警告
NATIVE_V3_TS = 1782864000.0
RECENT_7D = 7 * 86400
_HEX32 = __import__("re").compile(r"[0-9a-f]{32}")

_lines = []


def log(msg):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    _lines.append(line)
    print(line)


def _req(method, path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    r = urllib.request.Request(QDRANT + path, data=data, method=method,
                               headers=_admin_hdrs({"Content-Type": "application/json"}))
    with urllib.request.urlopen(r, timeout=30) as resp:
        return json.loads(resp.read())


def point_id(text, ctx):
    raw = f"{text}:{json.dumps(ctx, sort_keys=True, ensure_ascii=False)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def norm_id(x):
    """service 写入的 id 是 32 位 hex;qdrant 按 UUID 规范化存储、回读带横杠
    (000e5497-...)。payload 里存的引用(retired_by/supersedes/from_id...)则是
    写入时的无横杠原串。统一剥横杠小写后再比,否则 100% 假阳(v1 首跑实锤)。"""
    return str(x).replace("-", "").lower()


def match_jitter(fn, ts, pid):
    """qdrant JSON f64 往返对需 17 位有效数字的 ts 会丢 1-2 ulp(v1 首跑 12%
    假阳实锤:写入 ...8116763,回读 ...8116765,slot=sha256(text) 自检证明文本
    原封未动)。±3 ulp 扫描:精度抖动必命中;真篡改改的是 text/ctx 字段,
    扫多少 ulp 都救不回,不损检出力。"""
    if fn(ts) == pid:
        return True
    up = down = ts
    for _ in range(3):
        up = math.nextafter(up, math.inf)
        down = math.nextafter(down, -math.inf)
        if fn(up) == pid or fn(down) == pid:
            return True
    return False


def scroll_all(col):
    pts, offset = [], None
    while True:
        body = {"limit": 1000, "with_payload": True, "with_vector": False}
        if offset is not None:
            body["offset"] = offset
        r = _req("POST", f"/collections/{col}/points/scroll", body)
        res = r.get("result", {})
        pts.extend(res.get("points", []))
        offset = res.get("next_page_offset")
        if offset is None:
            return pts


def audit_collection(col):
    """返回 (red_violations:list[str], warns:list[str], stats:dict)"""
    pts = scroll_all(col)
    ids = {norm_id(p["id"]) for p in pts}
    red, warn = [], []
    st = {"points": len(pts), "by_status": {}, "i1_checked": 0,
          "i1_mismatch_recent": 0, "i1_mismatch_legacy": 0,
          "i1_skipped_unknown": 0, "conflict_ok": 0, "conflict_failed": 0,
          "conflict_failed_7d": 0}
    now = time.time()
    cur_by_key = {}
    mismatch_by_inst = {}

    for p in pts:
        pid, pl = norm_id(p["id"]), p.get("payload") or {}
        status = pl.get("status") or ""
        st["by_status"][status] = st["by_status"].get(status, 0) + 1
        text, ts = pl.get("text", ""), pl.get("ts")

        # ---- I5 schema(warn-only;只盯 v3 原生窗口内的点) ----
        missing = [k for k in ("text", "ts", "status", "schema_ver")
                   if pl.get(k) in (None, "")]
        if missing and (ts or 0) >= NATIVE_V3_TS:
            warn.append(f"I5 {col}/{pid[:8]} missing={missing}")

        # ---- I1 integrity: 按 kind/role 选 id 公式(status 会被 retire 改写:
        #      relation 边也可能带 retired 态,公式跟出身走不跟现状走) ----
        fn = None
        if pl.get("kind") == "relation" or pl.get("extractor") == "relation_edge":
            fn = (lambda t, _pl=pl: point_id(_pl.get("text", ""),
                  {"c": col, "f": _pl.get("from_id"),
                   "t": _pl.get("to_id"), "ts": t}))
        elif status == "transition" or pl.get("role") == "transition":
            fn = (lambda t, _pl=pl: point_id(_pl.get("text", ""),
                  {"c": col, "k": _pl.get("about_key"), "t": t}))
        elif status in ("episodic", "current", "retired"):
            if all(k in pl for k in ("instance", "session_id", "role", "ts")):
                fn = (lambda t, _pl=pl: point_id(_pl.get("text", ""),
                      {"c": col, "i": _pl["instance"], "s": _pl["session_id"],
                       "r": _pl["role"], "t": t}))
        else:
            st["i1_skipped_unknown"] += 1
        if fn is not None and isinstance(ts, (int, float)):
            st["i1_checked"] += 1
            if not match_jitter(fn, float(ts), pid):
                inst = pl.get("instance", "?")
                mismatch_by_inst[inst] = mismatch_by_inst.get(inst, 0) + 1
                if (ts or 0) >= NATIVE_V3_TS:
                    st["i1_mismatch_recent"] += 1
                    red.append(f"I1 {col}/{pid[:8]} id≠recompute "
                               f"(inst={inst} ts={pl.get('ts_iso')}) — payload 漂移/篡改")
                else:
                    st["i1_mismatch_legacy"] += 1

        # ---- I2 keyed uniqueness ----
        if status == "current" and pl.get("fact_key"):
            cur_by_key.setdefault(pl["fact_key"], []).append(pid)

        # ---- I3 引用完整性 ----
        for field in ("retired_by", "supersedes"):
            v = pl.get(field)
            if not v:
                continue
            nv = norm_id(v)
            if not _HEX32.fullmatch(nv):
                # 历史遗留:v3.8 前 metadata 可遮蔽保留字段,有调用方把
                # supersedes 当语义词用("weekly_report"/列表)。非 id 形态
                # 记 warn 不判红;v3.8 起服务端已把撞名 metadata 降级 x_<key>,
                # 新数据不会再出现。
                warn.append(f"I3 {col}/{pid[:8]} {field} 非 id 形态(遗留遮蔽): "
                            f"{str(v)[:40]!r}")
            elif nv not in ids:
                red.append(f"I3 {col}/{pid[:8]} {field}={str(v)[:8]} 不存在")
        if status == "relation":
            for field in ("from_id", "to_id"):
                v = pl.get(field)
                if v and norm_id(v) not in ids:
                    red.append(f"I3 {col}/{pid[:8]} relation.{field}={str(v)[:8]} 不存在")

        # ---- I4 transition 引用 ----
        if status == "transition":
            for field in ("transition_to", "transition_from"):
                v = pl.get(field)
                if v and norm_id(v) not in ids:
                    red.append(f"I4 {col}/{pid[:8]} {field}={str(v)[:8]} 不存在")

        # ---- I6 判定盲区 ----
        cc = pl.get("conflict_check")
        if cc == "ok":
            st["conflict_ok"] += 1
        elif cc == "failed":
            st["conflict_failed"] += 1
            if (ts or 0) >= now - RECENT_7D:
                st["conflict_failed_7d"] += 1

    for key, plist in cur_by_key.items():
        if len(plist) > 1:
            red.append(f"I2 {col} fact_key={key!r} 有 {len(plist)} 条 current: "
                       + ",".join(x[:8] for x in plist))
    if mismatch_by_inst:
        warn.append(f"I1 mismatch 按 instance 分布: {mismatch_by_inst}")
    return red, warn, st


def main():
    os.makedirs(LOGDIR, exist_ok=True)
    log("== memaudit probe start ==")
    try:
        cols = [c["name"] for c in
                _req("GET", "/collections")["result"]["collections"]
                if c["name"].startswith("deepmemo")]
    except Exception as e:
        log(f"PROBE-BROKEN qdrant 不可达: {e}")
        _flush(2)
    all_red, all_warn, summary = [], [], {}
    for col in sorted(cols):
        try:
            red, warn, st = audit_collection(col)
            all_red += red
            all_warn += warn
            summary[col] = st
            log(f"[{col}] points={st['points']} statuses={st['by_status']} "
                f"I1 checked={st['i1_checked']} mismatch(recent/legacy)="
                f"{st['i1_mismatch_recent']}/{st['i1_mismatch_legacy']} "
                f"skipped_unknown={st['i1_skipped_unknown']} | conflict ok/failed"
                f"(7d)={st['conflict_ok']}/{st['conflict_failed']}"
                f"({st['conflict_failed_7d']})")
        except Exception as e:
            log(f"PROBE-BROKEN collection={col}: {e}")
            _flush(2)
    for w in all_warn:
        log(f"WARN {w}")
    for r in all_red:
        log(f"RED  {r}")
    issue_map = {_red_key(r): r for r in all_red}
    nag = Nag("memaudit")
    rounds = [nag.state.get("issues", {}).get(k, {}).get("rounds", 0) + 1
              for k in issue_map]
    sustained = max(rounds) if rounds else 0
    try:
        with open(STATE, "w") as f:
            json.dump({"ts": time.time(), "iso": time.strftime("%F %T"),
                       "red": len(all_red), "warn": len(all_warn),
                       "red_keys": sorted(issue_map), "sustained_rounds": sustained,
                       "summary": summary}, f, ensure_ascii=False, indent=1)
    except Exception as e:
        log(f"state write failed (non-fatal): {e}")
    if all_red:
        try:
            with open(REDFLAG, "w") as f:
                f.write(f"{time.strftime('%F %T')} {len(all_red)} violations\n"
                        + "\n".join(all_red[:50]) + "\n")
        except Exception:
            pass
        log(f"== RESULT: RED ({len(all_red)} violations, {len(all_warn)} warns) ==")
        # 告警出口。此前 RED 只落 MEMAUDIT_RED 旗标文件,而全机 grep 该文件名
        # 零消费者 —— 一批 I2 违规就这么躺了两天没人知道。
        # 约定:凡往 stdout 打 `[ALERT] xxx` 的 cron,由外部的告警采集器捞走。
        # 必须是最后一行 —— 采集器通常只 tail 日志末尾若干行。
        escalation = (f"同一批违规已持续 {sustained} 周,闸在空转;"
                      if sustained >= 2 else "")
        log(f"[ALERT] deepmemo memaudit {len(all_red)} 条不变量违规({_red_digest(all_red)});"
            f"{escalation}详情 ~/.deepmemo/logs/MEMAUDIT_RED,复跑 python3 ~/.deepmemo/memaudit_probe.py")
        nag.report(issue_map, title="deepmemo memaudit",
                   summary=(f"{escalation}{len(all_red)} 条不变量违规; {_red_digest(all_red)}"),
                   all_clear="deepmemo memaudit 已 GREEN,历史 RED 状态清零。")
        _flush(1)
    else:
        if os.path.exists(REDFLAG):
            try:
                os.rename(REDFLAG, REDFLAG + ".last")  # 恢复绿后留档不删证据
            except Exception:
                pass
        log(f"== RESULT: GREEN ({len(all_warn)} warns) ==")
        nag.report({}, title="deepmemo memaudit",
                   all_clear="deepmemo memaudit 已 GREEN,历史 RED 状态清零。")
        _flush(0)


def _red_key(red):
    import re
    parts = red.split(" current:", 1)[0]
    parts = re.sub(r" 有 \d+ 条$", "", parts)
    return hashlib.sha256(parts.encode("utf-8")).hexdigest()[:20]


def _red_digest(reds):
    """把 RED 列表压成一句人话摘要(按不变量编号计数),供 [ALERT] 单行使用。"""
    import collections
    c = collections.Counter((r.split() or ["?"])[0] for r in reds)
    return " ".join(f"{k}×{v}" for k, v in sorted(c.items()))


# ---- 自检(2026-08-05 补)-------------------------------------------------
# 治"告警管子自己坏了没人知道":探针能报红,不代表那行 [ALERT] 真能被采集器捞到。
# 本自检不碰 qdrant 数据、不写 REDFLAG,只验证告警链路的每个确定性环节。
# SENTINEL = 你那个把 [ALERT] 行推出去的采集器脚本;没配则跳过 T4。
SENTINEL = os.path.expanduser(os.getenv("DEEPMEMO_ALERT_SENTINEL", ""))


def selftest():
    import re as _re
    ok, fail = [], []

    def chk(name, cond, detail=""):
        (ok if cond else fail).append(f"{name}{(' — ' + detail) if detail else ''}")

    # 1. qdrant 可达且能列出 deepmemo*
    try:
        cols = [c["name"] for c in
                _req("GET", "/collections")["result"]["collections"]
                if c["name"].startswith("deepmemo")]
        chk("T1 qdrant 可达", len(cols) > 0, f"{len(cols)} 个 collection")
    except Exception as e:
        chk("T1 qdrant 可达", False, repr(e)[:80])

    # 2. 日志/状态目录可写(不可写 = 探针跑了等于没跑)
    try:
        os.makedirs(LOGDIR, exist_ok=True)
        p = os.path.join(LOGDIR, ".selftest_write")
        with open(p, "w") as f:
            f.write("x")
        os.remove(p)
        chk("T2 LOGDIR 可写", True, LOGDIR)
    except Exception as e:
        chk("T2 LOGDIR 可写", False, repr(e)[:80])

    # 3. [ALERT] 行必须匹配采集器的正则(判据本体在采集器里,这里对齐复制一份)
    sample = (f"2026-01-01 00:00:00 [ALERT] deepmemo memaudit 3 条不变量违规"
              f"(I2×3);详情 ~/.deepmemo/logs/MEMAUDIT_RED")
    rx = _re.compile(r"^.*\[ALERT\]\s*(.+)$", _re.M)
    chk("T3 [ALERT] 行匹配采集器正则", bool(rx.search(sample)))

    # 4. 采集器正则没漂移(直接从采集器源码里抠出来比对,防两边各改各的)
    if not SENTINEL:
        ok.append("T4 skipped — DEEPMEMO_ALERT_SENTINEL 未配置")
    else:
        try:
            src = open(SENTINEL, encoding="utf-8").read()
            chk("T4 采集器仍在用同一条 ALERT 正则",
                r'\[ALERT\]\s*(.+)' in src, SENTINEL)
        except Exception as e:
            chk("T4 采集器仍在用同一条 ALERT 正则", False, repr(e)[:80])

    # 5. 本探针在 crontab 里,且 stdout 重定向到采集器会读的日志文件
    try:
        import subprocess
        ct = subprocess.run(["crontab", "-l"], capture_output=True, text=True).stdout
        line = [l for l in ct.splitlines()
                if "memaudit_probe.py" in l and not l.strip().startswith("#")]
        chk("T5 memaudit 已在 crontab", bool(line))
        chk("T6 stdout 有重定向出口(采集器靠 tail 日志抓 ALERT)",
            bool(line) and (">>" in line[0] or ">" in line[0]),
            line[0].strip()[:90] if line else "")
    except Exception as e:
        chk("T5 memaudit 已在 crontab", False, repr(e)[:80])

    # 6. _red_digest 纯函数正确性
    d = _red_digest(["I2 a 有 2 条 current", "I2 b 有 3 条", "I3 c 悬空引用"])
    chk("T7 _red_digest 计数正确", d == "I2×2 I3×1", d)

    # 7. 上一轮状态文件可解析(红/绿要能被外部读出来)
    try:
        stt = json.load(open(STATE))
        chk("T8 memaudit_state.json 可解析",
            "red" in stt and "iso" in stt,
            f"上次 {stt.get('iso')} red={stt.get('red')} warn={stt.get('warn')}")
    except Exception as e:
        chk("T8 memaudit_state.json 可解析", False, repr(e)[:80])

    for s in ok:
        print(f"  PASS {s}")
    for s in fail:
        print(f"  FAIL {s}")
    print(f"selftest: {len(ok)} passed, {len(fail)} failed")
    if fail:
        print(f"[ALERT] memaudit 探针自检失败 {len(fail)} 项:{fail[0][:80]}")
    return 1 if fail else 0


def _flush(code):
    try:
        with open(LOG, "a") as f:
            f.write("\n".join(_lines) + "\n")
    except Exception:
        pass
    sys.exit(code)


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    main()
