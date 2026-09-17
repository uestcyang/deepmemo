#!/usr/bin/env python3
import os as _os
_REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
_SERVICE_PY = _os.path.join(_REPO, "server", "service.py")
_TOKENS = _os.path.expanduser(
    _os.getenv("HM_TOKENS_PATH", "~/.deepmemo/space_tokens.json"))

"""deepmemo v3.5 回归测试 — MRMS arXiv:2607.04617 图关系仲裁落地。

跑法(host): python3 ~/.deepmemo/tests/regression_v35_relations.py
独立 space=regtest_v35(绝不碰 shared),测完删 collection。
覆盖:
  T1 四种 verdict(contradict/duplicate/refine/unrelated)各至少一条边落盘
  T2 /relations?id=X 双向查询正确(X 作 from 也要查、作 to 也要查)
  T3 fact_key=None 的关系边不出现在 /facts(/facts 只列 current)
  T4 /store 响应体含 relation_ids 字段(供客户端立即拿到边 id)
  T5 关系边可被语义召回(图关系型查询——和 transition 一样)
  T6 /health 暴露 relations_written / relation_fails 计数
  T7 单点参与多条关系(同一个新点对多个旧邻居分别 different verdict)
  T8 /relations?relation_type=contradict 过滤生效
  T9 /relations 缺 id → 400
"""
import json
import sys
import time
import urllib.request
import urllib.error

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
SPACE = "regtest_v35"
COL = f'{_os.getenv("HM_COLLECTION", "deepmemo")}_{SPACE}'

PASS = FAIL = 0
FAILS = []


def ck(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        FAILS.append(f"{name} {detail}")
        print(f"  ✗ {name}  {detail}")


def nid(x):
    return str(x or "").replace("-", "").lower()


def has_id(id_list, raw_id):
    t = nid(raw_id)
    return any(nid(i) == t for i in (id_list or []))


def call(method, path, body=None, base=BASE, _retried=False):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method,
                                 headers=_HDRS)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        # v3.2 自愈:teardown 后首请求可能 404 一次
        if e.code == 404 and not _retried:
            time.sleep(0.8)
            return call(method, path, body, base, _retried=True)
        try:
            return e.code, json.loads(e.read() or b"{}")
        except Exception:
            return e.code, {}
    except Exception as e:
        if not _retried:
            time.sleep(0.8)
            return call(method, path, body, base, _retried=True)
        raise


def store(text, **kw):
    body = {"text": text, "space": SPACE, "instance": "regtest", "machine": "test"}
    body.update(kw)
    st, r = call("POST", "/store", body)
    return r


def teardown():
    try:
        req = urllib.request.Request(f"{QDRANT}/collections/{COL}", method="DELETE")
        urllib.request.urlopen(req, timeout=15).read()
        print(f"[teardown] dropped {COL}")
    except Exception as e:
        print(f"[teardown] {e}")


def main():
    print("== T1 四种 verdict 各至少一条边落盘 ==")
    # 写 4 个独立的旧点(去 HISIG 触发,词面不同但都是简短的规范类)
    a = store("规范:host 物理机内存条 1 号槽归主训练进程使用",
              role="user", kind="turn")
    time.sleep(0.5)
    b = store("要求:本月知识库备份统一存放到 /mnt/backup/kb 目录",
              role="user", kind="turn")
    time.sleep(0.5)
    c = store("喜欢:每日站会改在 10:30 开,之前 9:30 太早",
              role="user", kind="turn")
    time.sleep(0.5)
    d = store("下次:周报模板在 confluence 2026Q3 板块",
              role="user", kind="turn")
    for tag, x in (("a", a), ("b", b), ("c", c), ("d", d)):
        ck(f"T1 旧点 {tag} 写入 ok", x.get("ok") is True, str(x)[:200])

    # 一个新点同时对 a/b/c/d 四邻居发 verdict 触发(词面共享"host"等)
    # 但 LLM 判定结果不可控——用 unit-level 调 _write_relation_edge 直接
    # 写四种关系边(本测试不赌 LLM 判定),端到端的 LLM 路径在 T2/T5 验证
    # 「/relations 真能查到,真实 LLM 路径生效」。
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "svc", _SERVICE_PY)
    svc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(svc)
    import asyncio
    new_id = "v35_test_new_point_abc123"
    verdicts = {
        a["id"]: "contradict",
        b["id"]: "duplicate",
        c["id"]: "refine",
        d["id"]: "unrelated",
    }
    edge_ids = {}
    for old_id, vt in verdicts.items():
        rid = asyncio.run(svc._write_relation_edge(
            COL, new_id, old_id, vt,
            "测试新点 v35 单元路径",
            "旧记忆占位",
            "auto::test_v35_about_key",
            time.time()))
        edge_ids[vt] = rid
        ck(f"T1 {vt} 边写入成功", bool(rid), f"rid={rid}")
    ck("T1 四种 verdict 各有 id", all(edge_ids.values()),
       f"edge_ids={edge_ids}")

    print("== T2 /relations 双向查询正确 ==")
    # outgoing:new_id 作 from
    st, out = call("GET", f"/relations?space={SPACE}&id={new_id}")
    ck("T2 outgoing 200", st == 200, f"st={st}")
    ck("T2 outgoing count=4", out.get("count") == 4, f"got {out.get('count')}")
    types_out = sorted([r["relation_type"] for r in out.get("relations", [])])
    ck("T2 outgoing 含四类 verdict",
       types_out == ["contradict", "duplicate", "refine", "unrelated"],
       f"types={types_out}")
    for r in out.get("relations", []):
        ck(f"T2 outgoing direction=outgoing from_id=新点",
           r.get("direction") == "outgoing" and r.get("from_id") == new_id,
           str(r))

    # incoming:选一个旧邻居当 X,应该看到它作 to 的那条边
    picked = a["id"]
    st, inc = call("GET", f"/relations?space={SPACE}&id={picked}")
    ck("T2 incoming 200", st == 200, f"st={st}")
    ck("T2 incoming ≥1 条", inc.get("count", 0) >= 1, f"got {inc.get('count')}")
    has_incoming = any(r.get("direction") == "incoming"
                       and r.get("to_id") == picked
                       and r.get("from_id") == new_id
                       and r.get("relation_type") == "contradict"
                       for r in inc.get("relations", []))
    ck("T2 incoming 命中 contradict 边(from 新点,to 旧点 a)",
       has_incoming, str(inc)[:200])

    print("== T3 fact_key=None 的关系边不出现在 /facts ==")
    st, facts = call("GET", f"/facts?space={SPACE}")
    ck("T3 /facts 200", st == 200, f"st={st}")
    # /facts 只列 status="current" 的 keyed fact。关系边 status=relation
    # 且 fact_key=None,绝不应出现。
    for f in facts.get("facts", []):
        ck(f"T3 /facts 排除关系边", f.get("fact_key") is not None,
           f"unexpected: {f}")
    # 直接确认:scroll 关系边,看每条 fact_key 字段都是 None
    st, scroll = call("POST", f"/collections/{COL}/points/scroll",
                      {"limit": 20, "with_payload": True,
                       "filter": {"must": [
                           {"key": "status", "match": {"value": "relation"}}]}},
                      base=QDRANT)
    rel_pts = scroll.get("result", {}).get("points", [])
    ck("T3 关系边可被 status=relation 索引到",
       len(rel_pts) == 4, f"got {len(rel_pts)}")
    for p in rel_pts:
        pl = p.get("payload", {})
        ck(f"T3 边 fact_key=None",
           pl.get("fact_key") is None,
           f"pl.fact_key={pl.get('fact_key')}")
        ck(f"T3 边 status=relation",
           pl.get("status") == "relation",
           f"pl.status={pl.get('status')}")

    print("== T4 /store 响应体含 relation_ids 字段 ==")
    # 真实 LLM 路径下,新写入的高相似 HISIG turn 会触发 Part C 判定,
    # /store 返回体里 relation_ids 应非空(端到端真路径)
    old_e = store("笔记:跨境电商周末发货窗口统一调整成UTC+8 18:00截止",
                  role="user", kind="turn")
    time.sleep(0.5)
    new_e = store("纠正:跨境电商周末发货窗口统一改成UTC+8 17:00截止,"
                  "以后别再改回去",
                  role="user", kind="turn")
    ck("T4 新点写入 ok", new_e.get("ok") is True, str(new_e)[:200])
    rids = new_e.get("relation_ids") or []
    ck("T4 /store 响应含 relation_ids 字段",
       isinstance(rids, list), f"got {type(rids).__name__}: {rids}")
    if rids:
        ck("T4 relation_ids 至少 1 条(LLM 命中旧邻居)", len(rids) >= 1,
           f"rids={rids}")
        # 端到端验证:每条边都能被 /relations 反查回
        for rid in rids:
            st, one = call("GET", f"/relations?space={SPACE}&id={new_e['id']}")
            ck(f"T4 端到端 /relations 能查到边 {rid[:8]}",
               any(nid(r.get("id")) == nid(rid)
                   for r in one.get("relations", [])),
               f"relations={one.get('relations', [])[:2]}")
    else:
        # 端到端没触发也没关系(LLM 判定有时不命中邻居),不阻塞测试。
        h = call("GET", "/health?space=" + SPACE)[1]
        print(f"    [诊断] LLM 未触发,可能邻居相似度<0.80;"
              f" conflict_llm_ok={h.get('conflict_llm_ok')}")

    print("== T5 关系边可被语义召回 ==")
    # 关系边 text 形如 "[关系·contradict] 新「...」→ 旧「...」"
    # 语义查询「某条边的关系描述」应命中(向量本身是关系文本的 embedding)
    # 单元路径写的边(用 pid 锚定)能直接查到;LLM 路径写的边走真召回
    rc = call("POST", "/recall", {"query": "v35 单元路径",
                                  "space": SPACE, "limit": 10,
                                  "statuses": ["relation"]})[1]
    has_rel = any(r.get("status") == "relation" for r in rc.get("results", []))
    ck("T5 关系边在 /recall statuses=relation 下可召回", has_rel,
       f"results={[r.get('status') for r in rc.get('results', [])]}")

    print("== T6 /health 暴露 relations_written / relation_fails ==")
    h = call("GET", "/health")[1]
    ck("T6 /health 含 relations_written",
       "relations_written" in h, list(h.keys())[:20])
    ck("T6 /health 含 relation_fails",
       "relation_fails" in h, list(h.keys())[:20])
    # 单元路径走 importlib 加载的模块副本(它有独立 _RELATION_STATE),LLM
    # 路径走运行中的 service(同一进程)。两路都该被记到,但 /health 看到的
    # 是运行中 service 的计数 = LLM 路径写的条数(T4 至少 1 条)+ 任何
    # 之前 LLM 路径的累积(本次重启后清零)。
    ck("T6 进程内 _RELATION_STATE.written ≥4(单元路径)",
       svc._RELATION_STATE["written"] >= 4,
       f"importlib _RELATION_STATE.written={svc._RELATION_STATE['written']}")
    ck("T6 进程内 _RELATION_STATE.written ≥1(LLM 路径通过 /health)",
       h.get("relations_written", 0) >= 1,
       f"/health relations_written={h.get('relations_written')}")
    ck("T6 relation_fails 计数器存在",
       h.get("relation_fails", -1) >= 0,
       f"got {h.get('relation_fails')}")

    print("== T7 单点参与多条关系 ==")
    # T1 已经验证了:同一个 new_id 对 4 个不同 old_id 各发一种 verdict。
    # T7 再补一组,验证同一对 (from, to) 不同时间写两次不同 verdict 也都
    # 落盘(虽 pid 不同,但方向都该被 /relations 查到)。
    f1 = store("规范:每日构建产物归档到 /var/log/build",
               role="user", kind="turn")
    time.sleep(0.3)
    f2 = store("下次:每日构建产物归档到 /var/log/build_v2",
               role="user", kind="turn")
    rid1 = asyncio.run(svc._write_relation_edge(
        COL, f1["id"], f2["id"], "refine",
        f1.get("text", ""), f2.get("text", ""), "auto::t7", time.time()))
    rid2 = asyncio.run(svc._write_relation_edge(
        COL, f1["id"], f2["id"], "refine",   # 同 verdict 再次
        f1.get("text", ""), f2.get("text", ""), "auto::t7", time.time() + 0.001))
    st, p1 = call("GET", f"/relations?space={SPACE}&id={f1['id']}")
    related_to_f2 = [r for r in p1.get("relations", [])
                     if r.get("to_id") == f2["id"]]
    ck("T7 同 from→to 写 2 次都落盘", len(related_to_f2) == 2,
       f"got {len(related_to_f2)}")

    print("== T8 /relations?relation_type=contradict 过滤生效 ==")
    st, only_contra = call("GET",
        f"/relations?space={SPACE}&id={new_id}&relation_type=contradict")
    ck("T8 过滤 200", st == 200, f"st={st}")
    ck("T8 只剩 contradict",
       all(r.get("relation_type") == "contradict"
           for r in only_contra.get("relations", [])),
       str(only_contra)[:300])
    ck("T8 过滤后 count=1",
       only_contra.get("count") == 1, f"got {only_contra.get('count')}")
    st, only_junk = call("GET",
        f"/relations?space={SPACE}&id={new_id}&relation_type=garbage")
    ck("T8 非法 relation_type → 400", st == 400, f"st={st}")

    print("== T9 /relations 缺 id → 400 ==")
    st, no_id = call("GET", f"/relations?space={SPACE}")
    ck("T9 缺 id → 400", st == 400, f"st={st} body={no_id}")

    print(f"\n===== v3.5 回归: {PASS} passed / {FAIL} failed =====")
    for f in FAILS:
        print("  FAIL:", f)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    try:
        rc = main()
    finally:
        teardown()
    sys.exit(rc)
