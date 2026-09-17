#!/usr/bin/env python3
import os as _os
_REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
_SERVICE_PY = _os.path.join(_REPO, "server", "service.py")
_TOKENS = _os.path.expanduser(
    _os.getenv("HM_TOKENS_PATH", "~/.deepmemo/space_tokens.json"))

"""regression_v34_handoff_slots.py — /handoff 三槽分离(MHM 借鉴)回归。

跑法(host): python3 ~/.deepmemo/tests/regression_v34_handoff_slots.py
独立 space=regtest_v34(绝不碰 shared),测完删 collection。
核心断言:槽隔离(换手快照写得再薄,约束/教训不丢)、append 合并、lessons LRU、
门禁 400、旧调用方兼容(无 slot 字段=task 槽,facts[0]=任务态)。
"""
import json, sys, urllib.request, urllib.error

BASE = _os.getenv("DEEPMEMO_URL", "http://127.0.0.1:8021").rstrip("/")

# v3.9 token->space 物理绑定:回归必须带 admin token 才能真落 regtest 空间
# (无 token 会被宽限期强制落 shared=测试点灌进生产池;2026-07-11 mac 补)
import json as _tj
try:
    _ADMIN_TOK = next(t for t, v in _tj.load(open(_TOKENS))["tokens"].items()
                      if (v.get("space") if isinstance(v, dict) else v) == "*")
except Exception:
    _ADMIN_TOK = ""
_HDRS = {"Content-Type": "application/json"}
if _ADMIN_TOK:
    _HDRS["X-Mem-Token"] = _ADMIN_TOK

QDRANT = _os.getenv("HM_QDRANT_URL", "http://127.0.0.1:6333").rstrip("/")
SP = "regtest_v34"
COL = f'{_os.getenv("HM_COLLECTION", "deepmemo")}_regtest_v34'

PASS, FAIL = 0, 0
def ck(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok  {name}")
    else:
        FAIL += 1
        print(f"FAIL  {name}  {detail}")

def call(method, url, body=None, retry=1):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers=_HDRS)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except Exception:
            return e.code, {}
    except Exception as e:
        if retry > 0:  # v3.2 404 缓存自愈:teardown 后首请求可能 404 一次
            return call(method, url, body, retry - 1)
        raise

def post_handoff(body):
    body = dict(body)
    body.setdefault("space", SP)
    body.setdefault("instance", "regtest")
    body.setdefault("machine", "test")
    return call("POST", f"{BASE}/handoff", body)

def get_handoff(line=""):
    qs = f"?space={SP}" + (f"&line={line}" if line else "")
    return call("GET", f"{BASE}/handoff{qs}")

def teardown():
    try:
        req = urllib.request.Request(f"{QDRANT}/collections/{COL}", method="DELETE")
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as e:
        print(f"(teardown warn: {e})")

def main():
    teardown()  # 干净起跑

    print("== 1. 旧式调用(无 slot 字段)= task 槽,原键原行为 ==")
    st, r = post_handoff({"line": "line-A", "done": "阶段1完成",
                          "next_gate": "跑回归", "blocked": "", "context": "cmd X"})
    ck("task 写入 200", st == 200, f"st={st} r={r}")
    ck("task fact_key=handoff::line_a", r.get("fact_key") == "handoff::line_a", r)

    print("== 2. constraints append 合并 ==")
    st, r = post_handoff({"line": "line-A", "slot": "constraints",
                          "items": ["不许动生产库"]})
    ck("constraints#1 写入 200", st == 200, f"st={st}")
    st, r = post_handoff({"line": "line-A", "slot": "constraints",
                          "items": ["只在 regtest space 测试"]})
    ck("constraints#2 写入 200", st == 200, f"st={st}")
    st, g = get_handoff("line-A")
    ctext = ((g.get("constraints") or {}).get("text") or "")
    ck("append 不覆写:两条约束都在", "不许动生产库" in ctext and "只在 regtest space 测试" in ctext, ctext)

    print("== 3. 槽隔离:薄换手快照不抹约束(MHM 核心断言)==")
    st, r = post_handoff({"line": "line-A", "done": "阶段2", "next_gate": "部署"})
    ck("薄 task 快照写入 200", st == 200, f"st={st}")
    st, g = get_handoff("line-A")
    ttext = ((g.get("task") or {}).get("text") or "")
    ctext = ((g.get("constraints") or {}).get("text") or "")
    ck("task 已更新为阶段2", "阶段2" in ttext, ttext)
    ck("约束幸存(未被换手抹掉)", "不许动生产库" in ctext and "只在 regtest space 测试" in ctext, ctext)
    ck("facts[0] 仍是任务态(旧读者兼容)", (g.get("facts") or [{}])[0].get("fact_key") == "handoff::line_a", g.get("facts"))

    print("== 4. lessons LRU-5 ==")
    for i in range(6):
        st, r = post_handoff({"line": "line-A", "slot": "lessons",
                              "items": [f"教训{i}"]})
        ck(f"lessons#{i} 写入 200", st == 200, f"st={st}")
    st, g = get_handoff("line-A")
    ltext = ((g.get("lessons") or {}).get("text") or "")
    ck("最老的教训0 被 LRU 挤出", "教训0" not in ltext, ltext)
    ck("最近5条都在(教训1..教训5)", all(f"教训{i}" in ltext for i in range(1, 6)), ltext)

    print("== 5. dedup 刷新:重写已有教训不重复、移到队尾 ==")
    st, r = post_handoff({"line": "line-A", "slot": "lessons", "items": ["教训2"]})
    st, g = get_handoff("line-A")
    ltext = ((g.get("lessons") or {}).get("text") or "")
    ck("教训2 只出现一次", ltext.count("教训2") == 1, ltext)
    ck("教训2 在队尾(编号5)", "5. 教训2" in ltext, ltext)
    ck("教训1 仍在队首(dedup 不挤占容量)", "1. 教训1" in ltext, ltext)

    print("== 6. 门禁 400 ==")
    st, _ = post_handoff({"line": "line-A", "done": "x", "next_gate": ""})
    ck("task 缺 next_gate → 400", st == 400, f"st={st}")
    st, _ = post_handoff({"line": "line-A", "slot": "constraints", "items": []})
    ck("constraints 空 items → 400", st == 400, f"st={st}")
    st, _ = post_handoff({"line": "line-A", "slot": "junk", "items": ["x"]})
    ck("非法 slot → 400", st == 400, f"st={st}")
    st, _ = post_handoff({"line": "", "done": "x", "next_gate": "y"})
    ck("缺 line → 400", st == 400, f"st={st}")

    print("== 7. 各槽 current 唯一性(supersession 压得死)==")
    st, f1 = call("GET", f"{BASE}/facts?space={SP}&subject=handoff&slot=line_a")
    ck("task 槽 current=1", f1.get("count") == 1, f1)
    st, f2 = call("GET", f"{BASE}/facts?space={SP}&subject=handoff&slot=line_a__constraints")
    ck("constraints 槽 current=1", f2.get("count") == 1, f2)
    st, f3 = call("GET", f"{BASE}/facts?space={SP}&subject=handoff&slot=line_a__lessons")
    ck("lessons 槽 current=1", f3.get("count") == 1, f3)

    print("== 8. replace 逃生门:整槽重写 ==")
    st, r = post_handoff({"line": "line-A", "slot": "constraints",
                          "items": ["重写后唯一约束"], "replace": True})
    ck("replace 写入 200", st == 200, f"st={st}")
    st, g = get_handoff("line-A")
    ctext = ((g.get("constraints") or {}).get("text") or "")
    ck("replace 后旧约束清空", "不许动生产库" not in ctext, ctext)
    ck("replace 后新约束在", "重写后唯一约束" in ctext, ctext)

    print("== 9. 无 line 列全部(含三槽)==")
    st, g = get_handoff()
    ck("列表含 ≥3 条(task+constraints+lessons)", g.get("count", 0) >= 3, g.get("count"))

    teardown()
    print(f"\n== 结果: {PASS} pass / {FAIL} fail ==")
    return 0 if FAIL == 0 else 1

if __name__ == "__main__":
    sys.exit(main())
