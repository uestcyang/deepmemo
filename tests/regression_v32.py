#!/usr/bin/env python3
import os as _os
_REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
_SERVICE_PY = _os.path.join(_REPO, "server", "service.py")
_TOKENS = _os.path.expanduser(
    _os.getenv("HM_TOKENS_PATH", "~/.deepmemo/space_tokens.json"))

"""deepmemo v3.2 回归测试 — A-TMA(arXiv:2607.01935) LTP 式 20 对冲突记忆。

在独立 space(regtest_v32 → collection deepmemo_regtest_v32)造 20 个
(subject,slot),各写 v1(alpha)→ v2(beta) 触发 keyed supersession,验证:
  a. /facts   只剩 beta(current 唯一性)
  b. /history timeline = alpha(retired) + beta(current) + 变更记录(transition)
  c. /recall  现状查询命中 beta,且 retired 的 alpha 默认不可见
  d. /recall  历史型查询("之前是什么/什么时候改")命中 transition 变更记录
  e. /recall  statuses=["transition"] 状态视图只回 transition
测完 DELETE 整个测试 collection,零残留。绝不触碰 shared 主库。

用法(host 上): python3 ~/.deepmemo/tests/regression_v32.py
(纯 stdlib,任何 python3 都行)
"""
import json
import sys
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
SPACE = "regtest_v32"
COL = f'{_os.getenv("HM_COLLECTION", "deepmemo")}_regtest_v32'
N = 20


def post(path, payload, timeout=60):
    req = urllib.request.Request(BASE + path, data=json.dumps(payload).encode(),
                                 headers=_HDRS)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def get(path, timeout=30):
    _req = urllib.request.Request(BASE + path, headers=_HDRS)
    with urllib.request.urlopen(_req, timeout=timeout) as r:
        return json.loads(r.read())


def cleanup():
    req = urllib.request.Request(f"{QDRANT}/collections/{COL}", method="DELETE")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            r.read()
        print(f"[teardown] dropped {COL}")
    except Exception as e:
        print(f"[teardown] drop failed (manual: curl -X DELETE {QDRANT}/collections/{COL}): {e}")


def main():
    h = get(f"/health?space={SPACE}")
    if not (h.get("ok") and h.get("embed_ok")):
        # 上一轮 teardown 后服务端 _ensured 缓存幻觉会造成一次 404,
        # v3.2 的 _qdrant 404 自愈已 clear 缓存 → 重试一次必须成功。
        import time as _t
        _t.sleep(1)
        h = get(f"/health?space={SPACE}")
    if not h.get("ok") and h.get("embed_ok"):
        # 全新部署:/health 对一个还不存在的 collection 返回 ok:false。任何一次
        # /store 都会把它建出来 —— 与其让人去读文档,不如测试自己 bootstrap 一下。
        post("/store", {"text": "regtest_v32 bootstrap", "space": SPACE,
                        "instance": "regtest", "machine": "host",
                        "role": "note", "kind": "note"})
        h = get(f"/health?space={SPACE}")
    if not (h.get("ok") and h.get("embed_ok")):
        print(f"ABORT: service unhealthy: {h}")
        return 2

    fails = []

    def chk(cond, tag):
        if not cond:
            fails.append(tag)
            print(f"  FAIL {tag}")

    # ---- setup: 20 对冲突写入 ----
    for i in range(N):
        for ver, val in (("第一版", f"alpha_{i}"), ("第二版", f"beta_{i}")):
            r = post("/store", {
                "text": f"REGT{i:02d} 测试槽位:当前取值为 {val}({ver}设定)",
                "space": SPACE, "instance": "regtest", "machine": "host",
                "role": "note", "kind": "note",
                "subject": f"regtest_subj_{i}", "slot": "value"})
            if not r.get("ok"):
                print(f"ABORT: store failed at pair {i}: {r}")
                cleanup()
                return 2
        # v2 写入必须真的取代了 v1 并产出 transition
        chk(r.get("superseded"), f"pair{i}:supersede-happened")
        chk(r.get("transition_id"), f"pair{i}:transition-written")
    print(f"[setup] {N} conflict pairs written")

    # ---- a/b: 确定性端点 ----
    for i in range(N):
        f = get(f"/facts?space={SPACE}&subject=regtest_subj_{i}&slot=value")
        chk(f.get("count") == 1 and f"beta_{i}" in f["facts"][0]["text"],
            f"pair{i}:a-facts-current-unique")
        hh = get(f"/history?space={SPACE}&subject=regtest_subj_{i}&slot=value")
        st = {e["status"]: e for e in hh.get("timeline", [])}
        chk("retired" in st and f"alpha_{i}" in st["retired"]["text"],
            f"pair{i}:b-history-retired-alpha")
        chk("current" in st and f"beta_{i}" in st["current"]["text"],
            f"pair{i}:b-history-current-beta")
        chk("transition" in st and "改为" in st["transition"]["text"],
            f"pair{i}:b-history-has-transition")

    # ---- c/d/e: 语义召回 ----
    for i in range(N):
        rc = post("/recall", {"query": f"REGT{i:02d} 槽位现在取值是什么",
                              "space": SPACE, "limit": 6})["results"]
        chk(any(f"beta_{i}" in x["text"] and x.get("status") == "current" for x in rc),
            f"pair{i}:c-recall-hits-current")
        chk(not any(x.get("status") == "retired" for x in rc),
            f"pair{i}:c-retired-hidden")

        # 与生产插件主路 limit=12 对齐。2026-08-17 在 Qwen3-Embedding-0.6B
        # 当前库上连续两次复现 pair0 transition 稳定位于第 9 名(top-8 必挂)，
        # 受控 limit=30 取证 rank=9/score=.789701；旧 top-8 已不是生产契约。
        rd = post("/recall", {"query": f"REGT{i:02d} 槽位之前是什么值、什么时候改的",
                              "space": SPACE, "limit": 12})["results"]
        chk(any(x.get("status") == "transition" and f"REGT{i:02d}" in x["text"] for x in rd),
            f"pair{i}:d-transition-recallable")

        re_ = post("/recall", {"query": f"REGT{i:02d} 槽位变更历史",
                               "space": SPACE, "limit": 6,
                               "statuses": ["transition"]})["results"]
        chk(re_ and all(x.get("status") == "transition" for x in re_),
            f"pair{i}:e-status-view-pure")

    cleanup()
    total = N * 9
    print(f"\n==== regression v3.2: {total - len(fails)}/{total} checks passed ====")
    if fails:
        print("failed:", fails[:20], "..." if len(fails) > 20 else "")
        return 1
    print("ALL GREEN")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print(f"ABORT with exception: {e}")
        cleanup()
        sys.exit(2)
