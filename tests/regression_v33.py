#!/usr/bin/env python3
import os as _os
_REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
_SERVICE_PY = _os.path.join(_REPO, "server", "service.py")
_TOKENS = _os.path.expanduser(
    _os.getenv("HM_TOKENS_PATH", "~/.deepmemo/space_tokens.json"))

"""deepmemo v3.3 回归测试 — 写入门禁 / verified 记账 / CONFLICT_LLM 常开.

跑法(host): python3 ~/.deepmemo/tests/regression_v33.py
独立 space=regtest_v33(绝不碰 shared),测完删 collection。
覆盖:
  T1 explicit 键 → verified=true 记账
  T2 rule 键(raw turn)→ verified=false 记账(supersession 行为不变)
  T3 调用方显式 verified=True 透传
  T4 /handoff → verified=true
  T5 Part C contradict:unkeyed HISIG 断言 retire 高相似矛盾旧点, conflict_check=ok
  T6 Part C duplicate:重复旧点也被 retire(v3.3 新行为)
  T7 judge 失败单元:_llm_conflict_judge → None(≠{}), _CONFLICT_STATE.fails 递增
  T8 插件噪音门禁单元:_is_noise 白名单式过滤
  T9 /health 暴露 conflict_llm_ok / conflict_fails
"""
import json
import sys
import time
import urllib.request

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
SPACE = "regtest_v33"
COL = f'{_os.getenv("HM_COLLECTION", "deepmemo")}_{SPACE}'

PASS = FAIL = SKIP = 0
FAILS = []
# CONFLICT_LLM 自 v3.13 起默认关闭(那个本地判定器已退役,见 docs/LESSONS.md §1)。
# 依赖它的断言在默认配置下必然失败 —— 标成 SKIP,不要让新用户以为装坏了。
# 要真跑这部分:起一个 OpenAI 兼容的判定器,HM_CONFLICT_LLM=1 指过去,再跑本套件。
LLM_ON = False


def nid(x):
    """qdrant 把 hex point id 规范化成 UUID(带连字符);比对前统一裸 hex。"""
    return str(x or "").replace("-", "").lower()


def has_id(id_list, raw_id):
    t = nid(raw_id)
    return any(nid(i) == t for i in (id_list or []))


def check(name, cond, detail="", needs_llm=False):
    global PASS, FAIL, SKIP
    if needs_llm and not LLM_ON:
        SKIP += 1
        print(f"  ⊘ {name}  (SKIP: CONFLICT_LLM 未开启)")
        return
    if cond:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        FAILS.append(f"{name} {detail}")
        print(f"  ✗ {name}  {detail}")


def call(method, path, body=None, base=BASE, _retried=False):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method,
                                 headers=_HDRS)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        # v3.2 自愈语义:collection 被上轮 teardown 删掉后,服务端缓存撞 404
        # 自动 clear,「下一请求」才重建 —— 对 404 重试一次是预期路径。
        if e.code == 404 and not _retried:
            time.sleep(0.8)
            return call(method, path, body, base, _retried=True)
        raise


def store(text, **kw):
    body = {"text": text, "space": SPACE, "instance": "regtest", "machine": "test"}
    body.update(kw)
    return call("POST", "/store", body)


def teardown():
    try:
        req = urllib.request.Request(f"{QDRANT}/collections/{COL}", method="DELETE")
        urllib.request.urlopen(req, timeout=15)
        print(f"[teardown] dropped {COL}")
    except Exception as e:
        print(f"[teardown] {e}")


def main():
    global LLM_ON
    LLM_ON = bool((call("GET", "/health") or {}).get("conflict_llm"))
    if not LLM_ON:
        print("[i] CONFLICT_LLM 关闭(v3.13 默认)——依赖判定器的断言将 SKIP。\n")

    print("== T1 explicit 键 → verified=true ==")
    r = store("测试:主力渲染节点是 node-a", subject="regtest_rig", slot="renderer")
    check("T1 keyed", r.get("fact_key") == "regtest_rig::renderer", str(r))
    pts = call("POST", f"/collections/{COL}/points/scroll",
               {"limit": 10, "with_payload": True,
                "filter": {"must": [{"key": "fact_key",
                                     "match": {"value": "regtest_rig::renderer"}}]}},
               base=QDRANT)["result"]["points"]
    check("T1 verified=true", pts and pts[0]["payload"].get("verified") is True)

    print("== T2 rule 键(raw turn)→ verified=false ==")
    r = store("以后廉价worker llm全部换成minimax m3", role="user", kind="turn")
    check("T2 rule keyed", (r.get("extractor") or "").startswith("rule:"), str(r))
    fk = r.get("fact_key")
    pts = call("POST", f"/collections/{COL}/points/scroll",
               {"limit": 10, "with_payload": True,
                "filter": {"must": [{"key": "fact_key", "match": {"value": fk}},
                                    {"key": "status", "match": {"value": "current"}}]}},
               base=QDRANT)["result"]["points"]
    check("T2 verified=false(记账在案)", pts and pts[0]["payload"].get("verified") is False)
    # 新值压旧值,两条路都合法:rule 同 key 确定性压制,或 rule 没接住时
    # Part C LLM 兜底 retire(v3.3 目标行为:隐性纠正也压得住)
    r2 = store("纠正:廉价worker llm其实应该换回qwen3.7", role="user", kind="turn")
    check("T2 新值压旧值(rule 或 llm 兜底)",
          (r2.get("fact_key") == fk and r2.get("superseded"))
          or has_id(r2.get("superseded"), r["id"]), str(r2), needs_llm=True)

    print("== T3 显式 verified=True 透传 ==")
    r = store("测试:结算口径以token-meter为准", subject="regtest_billing",
              slot="meter", verified=True, confidence="high")
    pts = call("POST", f"/collections/{COL}/points/scroll",
               {"limit": 5, "with_payload": True,
                "filter": {"must": [{"key": "fact_key",
                                     "match": {"value": "regtest_billing::meter"}}]}},
               base=QDRANT)["result"]["points"]
    check("T3 verified/confidence 落库",
          pts and pts[0]["payload"].get("verified") is True
          and pts[0]["payload"].get("confidence") == "high")

    print("== T4 /handoff → verified=true ==")
    call("POST", "/handoff", {"line": "regtest-line", "done": "测到T4",
                              "next_gate": "T5", "space": SPACE,
                              "instance": "regtest", "machine": "test"})
    pts = call("POST", f"/collections/{COL}/points/scroll",
               {"limit": 5, "with_payload": True,
                "filter": {"must": [{"key": "subject", "match": {"value": "handoff"}},
                                    {"key": "status", "match": {"value": "current"}}]}},
               base=QDRANT)["result"]["points"]
    check("T4 handoff verified=true", pts and pts[0]["payload"].get("verified") is True)

    print("== T5 Part C contradict(判定器常开)==")
    old = store("批量渲染管线在本地工作站上跑,速度较慢", role="user", kind="turn")
    check("T5 旧点 episodic 无键", old.get("fact_key") is None, str(old))
    time.sleep(0.5)
    # 高词汇重叠保证过 0.80 邻居门槛;HISIG(纠正/以后/换成/不再)触发 Part C
    new = store("纠正:批量渲染管线以后不在本地工作站上跑,全部换成 GPU 节点跑",
                role="user", kind="turn")
    check("T5 llm 提键+retire 旧点", new.get("llm_action") is not None
          and has_id(new.get("superseded"), old["id"]),
          f"llm_action={new.get('llm_action')} superseded={new.get('superseded')}",
          needs_llm=True)
    if new.get("llm_action") is None:
        # 诊断:是没过邻居门槛还是判定器挂了
        h = call("GET", "/health?space=" + SPACE)
        print(f"    [诊断] conflict_llm_ok={h.get('conflict_llm_ok')} "
              f"last_err={h.get('last_conflict_error')}")
    pts = call("POST", f"/collections/{COL}/points/scroll",
               {"limit": 10, "with_payload": True,
                "filter": {"must": [{"key": "status", "match": {"value": "retired"}}]}},
               base=QDRANT)["result"]["points"]
    check("T5 旧点已 retired", any(nid(p["id"]) == nid(old["id"]) for p in pts),
          needs_llm=True)
    check("T5 新点 conflict_check=ok/键已核",
          new.get("status") == "current", needs_llm=True)

    print("== T6 Part C duplicate 也 retire ==")
    # 逐字近重复(只加"记住,"触发 HISIG),duplicate 判定应 retire 旧份保新份
    d1 = store("回归实验的规则库复验必须跨三个seed各跑一遍", role="user", kind="turn")
    time.sleep(0.5)
    d2 = store("记住,回归实验的规则库复验必须跨三个seed各跑一遍",
               role="user", kind="turn")
    check("T6 duplicate retired", has_id(d2.get("superseded"), d1["id"]),
          f"llm_action={d2.get('llm_action')} superseded={d2.get('superseded')} "
          f"extractor={d2.get('extractor')}", needs_llm=True)

    print("== T7 judge 失败单元(死端口→None≠{{}})==")
    sys.path.insert(0, _os.path.join(_REPO, "server"))
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "svc", _SERVICE_PY)
    svc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(svc)
    svc.CONFLICT_LLM_URL = "http://127.0.0.1:1/v1"   # dead port
    import asyncio
    before = svc._CONFLICT_STATE["fails"]
    out = asyncio.run(svc._llm_conflict_judge(
        "测试新事实", [{"id": "x", "payload": {"text": "旧记忆"}}]))
    check("T7 judge fail → None", out is None, f"got {out!r}")
    check("T7 fails 计数递增", svc._CONFLICT_STATE["fails"] == before + 1)
    check("T7 last_error 有值", bool(svc._CONFLICT_STATE["last_error"]))

    print("== T8 插件噪音门禁单元 ==")
    import types
    ag = types.ModuleType("agent")
    mp = types.ModuleType("agent.memory_provider")
    class MemoryProvider:
        def __init__(self, *a, **k):
            pass
    mp.MemoryProvider = MemoryProvider
    sys.modules["agent"] = ag
    sys.modules["agent.memory_provider"] = mp
    import glob
    plugin_paths = glob.glob(_os.path.join(_REPO, "plugin", "deepmemo_plugin.py"))
    spec2 = importlib.util.spec_from_file_location("dm", plugin_paths[0])
    dm = importlib.util.module_from_spec(spec2)
    spec2.loader.exec_module(dm)
    prov = dm.DeepMemoryProvider.__new__(dm.DeepMemoryProvider)  # no __init__ side effects
    noise = ["嗯嗯", "好的", "哈哈哈", "[图片]", "👍👍", "。。。"]
    keep = ["同意", "重做", "以后批量渲染全部换成 GPU 节点跑",
            "qwen欠费了全部换成minimax m3", "纠正:主力是 node-a 不是工作站"]
    for t in noise:
        check(f"T8 滤噪 {t!r}", prov._is_noise(t) is True)
    for t in keep:
        check(f"T8 保留 {t!r}", prov._is_noise(t) is False)

    print("== T9 /health 判定器可观测 ==")
    h = call("GET", "/health")
    check("T9 conflict_llm on", h.get("conflict_llm") is True, str(h)[:200],
          needs_llm=True)
    check("T9 conflict_llm_ok=true", h.get("conflict_llm_ok") is True,
          f"err={h.get('conflict_llm_err')}", needs_llm=True)
    check("T9 计数字段暴露", "conflict_fails" in h and "conflict_judged_ok" in h)

    print(f"\n===== v3.3 回归: {PASS} passed / {FAIL} failed / {SKIP} skipped =====")
    for f in FAILS:
        print("  FAIL:", f)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    try:
        rc = main()
    finally:
        teardown()
    sys.exit(rc)
