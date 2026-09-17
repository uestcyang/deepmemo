#!/usr/bin/env python3
import os as _os
_REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
_SERVICE_PY = _os.path.join(_REPO, "server", "service.py")
_TOKENS = _os.path.expanduser(
    _os.getenv("HM_TOKENS_PATH", "~/.deepmemo/space_tokens.json"))

"""deepmemo v3.13 回归 — 4B 语义仲裁默认关 + 确定性近重复去重 + 召回不混关系边.
独立 space=regtest_v37(绝不碰 shared),测完删 collection。退出码 0=全过。
判据:
  T0 服务端进程实际 CONFLICT_LLM=False(/health),DEDUP_ON=True
  T1 未 keyed 同 kind 文本完全相同 → 旧点 retired(retired_by=新点),新点 conflict_check=dedup
  T2 相关但不同的断言(HISIG 命中) → 两条共存,conflict_check 不是 ok/failed(证明没走 LLM)
  T3 同文本不同 kind → 不去重
  T4 keyed 事实 supersession 仍确定性生效(transition 写出)
  T5 全程 /health conflict_llm ok/fails 计数不变(零 LLM 调用)
  T6 /recall 默认不返回 status=relation;include_relations=true 才返回
"""
import json, sys, time, urllib.request, urllib.error
BASE = _os.getenv("DEEPMEMO_URL", "http://127.0.0.1:8021").rstrip("/"); QDRANT = _os.getenv("HM_QDRANT_URL", "http://127.0.0.1:6333").rstrip("/")
import os as _os
SPACE = f"regtest_v37_{_os.getpid()}"; COL = f'{_os.getenv("HM_COLLECTION", "deepmemo")}_{SPACE}'   # 按进程唯一,并发实例不互删
try:
    _ADMIN_TOK = next(t for t, v in json.load(open(_TOKENS))["tokens"].items()
                      if (v.get("space") if isinstance(v, dict) else v) == "*")
except Exception:
    _ADMIN_TOK = ""
H = {"Content-Type": "application/json"}
if _ADMIN_TOK: H["X-Mem-Token"] = _ADMIN_TOK
PASS = FAIL = 0; FAILS = []
def ck(name, cond, detail=""):
    global PASS, FAIL
    if cond: PASS += 1; print(f"  PASS {name}")
    else: FAIL += 1; FAILS.append(f"{name} {detail}"); print(f"  FAIL {name} {detail}")
def call(method, path, body=None, hdrs=H):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=120) as r: return json.load(r)
def qpoint(pid):
    body = {"ids": [pid], "with_payload": True, "with_vector": False}
    req = urllib.request.Request(f"{QDRANT}/collections/{COL}/points", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    r = json.load(urllib.request.urlopen(req, timeout=30))["result"]
    return (r[0]["payload"] if r else None)
def store(text, kind="turn", role="user", subject="", slot=""):
    b = {"text": text, "space": SPACE, "instance": "regtest", "machine": "regtest", "role": role, "kind": kind}
    if subject: b["subject"] = subject; b["slot"] = slot
    return call("POST", "/store", b)
def teardown():
    try:
        urllib.request.urlopen(urllib.request.Request(f"{QDRANT}/collections/{COL}", method="DELETE"), timeout=30)
    except Exception: pass
def main():
    h = call("GET", "/health?deep=1")
    ck("T0 conflict_llm off in running service", h.get("conflict_llm") is False, str({k: h.get(k) for k in ("conflict_llm", "dedup_on")}))
    ck("T0 dedup_on", h.get("dedup_on") is True)
    c0 = h.get("conflict_probe") or {}
    base_ok = h.get("conflict_ok", None); base_fail = h.get("conflict_fails", None)
    stamp = str(int(time.time()))
    A = f"以后批处理一律走 CPU,训练任务需要显存时必须让位。regtest_v37 {stamp}"
    r1 = store(A); ck("T1 first store ok", r1.get("ok") and r1.get("fact_key") is None, str(r1)[:200])
    time.sleep(0.3)
    r2 = store(A, role="assistant")   # 同文本、同 kind、不同 role
    old = qpoint(r1["id"]); new = qpoint(r2["id"])
    ck("T1 old retired by new", old and old.get("status") == "retired" and str(old.get("retired_by")) == str(r2["id"]), str({"status": (old or {}).get("status"), "by": (old or {}).get("retired_by"), "new": r2["id"]}))
    ck("T1 new conflict_check=dedup", new and new.get("conflict_check") == "dedup", str((new or {}).get("conflict_check")))
    ck("T1 llm_action says dedup", "dedup" in str(r2.get("llm_action")), str(r2.get("llm_action")))
    ck("T1 no synthetic auto:: key promotion", new and not new.get("fact_key"), str((new or {}).get("fact_key")))
    B = f"以后批处理一律走 GPU,训练任务需要显存时必须让位。regtest_v37 {stamp}"
    r3 = store(B)
    n2 = qpoint(r2["id"]); n3 = qpoint(r3["id"])
    ck("T2 related-but-different coexist", n2 and n2.get("status") != "retired" and n3 and n3.get("status") != "retired", str({"a": (n2 or {}).get("status"), "b": (n3 or {}).get("status")}))
    ck("T2 no LLM verdict path taken", (n3 or {}).get("conflict_check") not in ("ok", "failed"), str((n3 or {}).get("conflict_check")))
    r4 = store(A, kind="preference", role="memory_user")
    n4 = qpoint(r4["id"]); n2b = qpoint(r2["id"])
    ck("T3 different kind not deduped", n4 and n4.get("conflict_check") != "dedup" and n2b and n2b.get("status") != "retired", str({"new": (n4 or {}).get("conflict_check"), "old": (n2b or {}).get("status")}))
    r5 = store(f"regtest_v37 主力 worker 是 minimax {stamp}", subject="regtest_v37", slot="worker")
    r6 = store(f"regtest_v37 主力 worker 是 mimo {stamp}", subject="regtest_v37", slot="worker")
    p5 = qpoint(r5["id"])
    ck("T4 keyed supersession deterministic", p5 and p5.get("status") == "retired" and r6.get("transition_id"), str({"old": (p5 or {}).get("status"), "transition": r6.get("transition_id")}))
    h2 = call("GET", "/health?deep=1")
    ck("T5 zero LLM judge calls", h2.get("conflict_ok", None) == base_ok and h2.get("conflict_fails", None) == base_fail, str({"before": (base_ok, base_fail), "after": (h2.get("conflict_ok"), h2.get("conflict_fails"))}))
    rc = call("POST", "/recall", {"query": A, "space": SPACE, "limit": 30})
    rels = [x for x in rc.get("results", []) if (x.get("status") == "relation" or (x.get("payload") or {}).get("kind") == "relation")]
    ck("T6 recall hides relation edges by default", not rels, f"got {len(rels)} relation rows")
    rc2 = call("POST", "/recall", {"query": A, "space": SPACE, "limit": 30, "include_relations": True})
    rels2 = [x for x in rc2.get("results", []) if (x.get("status") == "relation" or (x.get("payload") or {}).get("kind") == "relation")]
    ck("T6 include_relations returns dedup edge", len(rels2) >= 1 and any("duplicate" in (x.get("text") or "") for x in rels2), f"got {len(rels2)}")
    print(f"\n===== v3.13 回归: {PASS} passed / {FAIL} failed =====")
    for f in FAILS: print("  FAIL:", f)
    return 0 if FAIL == 0 else 1
if __name__ == "__main__":
    try: rc = main()
    finally: teardown()
    sys.exit(rc)
