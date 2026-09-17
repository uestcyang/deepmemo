#!/usr/bin/env python3
"""memshare_distill — 通用记忆脱敏蒸馏器(M3 弱agent 常驻定时心跳)。

职责:把 shared 私池里「对所有用户/所有bot通用」的操作惯例,经 MiniMax-M3
判定+脱敏改写后,写入通用记忆池 space="common"(deepmemo_common)。
服务端 v3.10 common lane 会把该池旁路注入所有租户的 /recall——零插件改动。

安全设计(弱agent 能被托付的前提 = 危险动作全部脚手架化):
  * 只增不删:蒸馏器永远不动源记忆,只往 common 池 append(keyed supersession
    自然处理同槽更新);写坏最多脏 1 条通用记忆,人工抽检可删。
  * M3 只做两件事:通用性二分判定 + 脱敏改写;扫描范围/写入目标/上限/黑名单
    全部由确定性代码钉死。
  * 硬黑名单兜底:任何 M3 输出撞人名/邮箱/手机号/长数字串/租户名/业务名
    直接丢弃,不进池(纵深防御,不信任模型自觉)。
  * 每次运行 cap 写入 6 条、M3 调用 30 次;dedup 靠 common 池语义查重。
  * fail-visible:致命失败落旗标 logs/MEMSHARE_RED(供巡检发现),
    审计流水 logs/memshare_audit.jsonl 逐条可追。

用法:
  memshare_distill.py                 # 增量(state 记水位)
  memshare_distill.py --dry-run       # 只判定不写入(试跑/对比评估)
  memshare_distill.py --backfill-hours 96 --limit 40   # 回灌评估
cron(8h 心跳):29 3,11,19 * * *  见 crontab 注释 memshare_distill
"""
import argparse, json, os, re, sys, time, urllib.request, urllib.error

HOME = os.path.expanduser("~")
MEM = "http://127.0.0.1:8021"
QDRANT = "http://127.0.0.1:6333"
M3_URL = os.getenv("MEMSHARE_M3_URL", "http://127.0.0.1:8791/v1/messages")
M3_MODEL = "MiniMax-M3"
SRC_COLLECTION = "deepmemo"          # 源:shared 主池
SRC_SPACE = "shared"
DST_SPACE = "common"
STATE = os.path.join(HOME, "deepmemo", "memshare_state.json")
LOGDIR = os.path.join(HOME, "deepmemo", "logs")
AUDIT = os.path.join(LOGDIR, "memshare_audit.jsonl")
RED = os.path.join(LOGDIR, "MEMSHARE_RED")
TOKENS = os.path.join(HOME, "deepmemo", "space_tokens.json")

MAX_JUDGE = 30      # 每次运行 M3 调用上限
MAX_WRITE = 6       # 每次运行写入上限
DEDUP_SKIP = 0.90   # 与 common 池已有条目相似度≥此值 → 跳过
MIN_LEN, MAX_LEN = 8, 600

# 本地代理直连,清代理 env(与 distill_profile 同法)
for _p in ("ALL_PROXY", "HTTPS_PROXY", "HTTP_PROXY", "SOCKS5_PROXY",
           "all_proxy", "https_proxy", "http_proxy"):
    os.environ.pop(_p, None)

# 候选信号:显式规范/流程/路由类措辞(kind=preference 自动入围)
SIGNAL = re.compile(
    r"以后|从今|统一|规范|铁律|一律|默认|标准做法|所有\s*bot|所有用户|通用|"
    r"必须|禁止|严禁|不要再|别再|红线|走.{0,8}(机制|总线|代理|管线|流程)|"
    r"应该走|都要|凡是|任何时候|永远", re.I)
# Hard blocklist: anything matching this never reaches the shared pool, no
# matter what the judge model said. Two layers:
#
#   1. BUILTIN_BLOCK - generic PII shapes. Safe to ship, applies everywhere.
#   2. an optional deployment-specific file (real names, tenant ids, your own
#      business vocabulary). That list is NOT in this repo on purpose: a
#      blocklist is a list of exactly the words you do not want published, so
#      committing one leaks the very thing it protects.
#      See config/blocklist.example.txt.
BUILTIN_BLOCK = (
    r"[\w.+-]+@[\w-]+\.[\w.]+"        # email
    r"|\b1[3-9]\d{9}\b"                # CN mobile
    r"|\b\+?\d[\d ()-]{7,}\d\b"       # generic phone
    r"|\d{9,}"                          # long digit run (ids, account numbers)
    r"|\b(?:sk|pk|ghp|gho|xox[baprs])[-_][A-Za-z0-9]{16,}\b"   # api keys/tokens
)
BLOCK_FILE = os.getenv("DEEPMEMO_BLOCKLIST_FILE",
                       os.path.expanduser("~/.deepmemo/blocklist.txt"))


def _load_block():
    pats = [BUILTIN_BLOCK]
    try:
        with open(BLOCK_FILE, encoding="utf-8") as fh:
            for ln in fh:
                ln = ln.strip()
                if ln and not ln.startswith("#"):
                    pats.append(ln)
    except FileNotFoundError:
        pass
    except OSError as e:
        # fail-closed: an unreadable blocklist must not silently widen what ships
        raise SystemExit(f"blocklist unreadable: {BLOCK_FILE}: {e}")
    return re.compile("|".join(pats), re.I)


BLOCK = _load_block()
# 丢弃特征:附件行/引用块/任务流水号/URL —— 这些是某一次对话的产物,
# 不可能是「对所有人通用的操作惯例」。任务 id 的格式按你自己的约定改。
JUNK_EXTRA = os.getenv("DEEPMEMO_JUNK_EXTRA", "")   # 追加自己的流水特征
JUNK = re.compile("|".join(filter(None, [
    r"\[Quoted", r"task[-_ ]?id", r"^https?://",
    r"^\s*\w+:/\S+$",          # 裸附件路径行
    JUNK_EXTRA,
])), re.I)
SLOT_RX = re.compile(r"^[a-z][a-z0-9_]{2,31}$")

SYS_PROMPT = """你是记忆蒸馏器。输入是从某个用户私有记忆池捞出的一条记忆。判断它是否值得【脱敏后】放进「通用记忆池」(所有用户、所有bot共享的操作惯例库)。

通用 = 对任何用户都成立的操作惯例/工具路由/流程纪律。例:
- "画图/生成图片需求走派活机制交给图像模型出图" → u=1
- "汇报进度必须先查实体证据,查无实体就说没在跑" → u=1
不通用 = 个人信息、某个用户的业务内容、一次性任务进度、特定项目状态、闲聊情绪、带具体日期/任务id的流水。例:
- "八上册 v3.25 PDF 92页已完工" → u=0(一次性任务进度)
- "用户在某机构任职" → u=0(个人信息)

脱敏 = 删除人名/称呼/账号/群号/任务id/具体业务名/日期,保留可执行惯例本身;若删完后不剩可执行惯例,判 u=0。

只输出一行 JSON,无其他文字:
{"u":0或1,"k":"英文snake_case槽名(仅u=1)","t":"脱敏改写,≤120字(仅u=1)","r":"一句话理由"}"""


def log_audit(rec):
    os.makedirs(LOGDIR, exist_ok=True)
    rec["at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    with open(AUDIT, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def admin_token():
    d = json.load(open(TOKENS, encoding="utf-8"))
    for t, v in (d.get("tokens") or {}).items():
        sp = v.get("space") if isinstance(v, dict) else v
        if sp == "*":
            return t
    raise RuntimeError("no admin token in space_tokens.json")


def http(method, url, body=None, headers=None, timeout=30):
    req = urllib.request.Request(
        url, data=(json.dumps(body).encode() if body is not None else None),
        method=method, headers={"Content-Type": "application/json",
                                **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def scan_candidates(since_ts, limit_scan=400):
    """qdrant scroll shared 池:ts>水位、非 retired/relation/transition、
    非 handoff、非 regtest/通用池 来源。返回按 ts 升序的原始点。"""
    pts, offset = [], None
    flt = {"must": [{"key": "ts", "range": {"gt": since_ts}}],
           "must_not": [
               {"key": "status", "match": {"any": ["retired", "relation",
                                                   "transition"]}},
               {"key": "kind", "match": {"any": ["handoff"]}},
               {"key": "instance", "match": {"any": ["regtest", "通用池"]}}]}
    while len(pts) < limit_scan:
        body = {"filter": flt, "limit": 100, "with_payload": True}
        if offset:
            body["offset"] = offset
        r = http("POST", f"{QDRANT}/collections/{SRC_COLLECTION}/points/scroll",
                 body)
        res = r["result"]
        pts += res["points"]
        offset = res.get("next_page_offset")
        if not offset:
            break
    pts.sort(key=lambda p: p["payload"].get("ts") or 0)
    return pts


def prefilter(pts):
    out = []
    for p in pts:
        pl = p["payload"]
        t = (pl.get("text") or "").strip()
        if not (MIN_LEN <= len(t) <= MAX_LEN):
            continue
        if JUNK.search(t):
            continue
        role, kind = pl.get("role") or "", pl.get("kind") or ""
        if role == "assistant":       # bot 自述不进池,防自造规则
            continue
        if kind == "preference" or SIGNAL.search(t):
            out.append(p)
    return out


def m3_judge(text):
    body = {"model": M3_MODEL, "max_tokens": 300, "temperature": 0,
            "system": SYS_PROMPT,
            "messages": [{"role": "user", "content": f"记忆原文:\n{text}"}]}
    r = http("POST", M3_URL, body,
             headers={"x-api-key": "managed-by-mmfo-proxy",
                      "anthropic-version": "2023-06-01"}, timeout=90)
    parts = r.get("content") or []
    raw = "".join(c.get("text", "") for c in parts if c.get("type") == "text")
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        return None, raw
    try:
        return json.loads(m.group(0)), raw
    except Exception:
        return None, raw


def guard(verdict):
    """M3 输出的确定性护栏。返回 (ok, reason)。"""
    if not isinstance(verdict, dict):
        return False, "no-json"
    if verdict.get("u") not in (0, 1):
        return False, "bad-u"
    if verdict["u"] == 0:
        return True, "negative"
    t = (verdict.get("t") or "").strip()
    k = (verdict.get("k") or "").strip()
    if not t or len(t) > 200:
        return False, "bad-len"
    if BLOCK.search(t):
        return False, "blocklist-hit"
    if not SLOT_RX.match(k):
        return False, "bad-slot"
    return True, "positive"


def dedup_check(tok, text):
    try:
        r = http("POST", f"{MEM}/recall",
                 {"query": text, "space": DST_SPACE, "limit": 3},
                 headers={"X-Mem-Token": tok})
        for h in r.get("results") or []:
            if (h.get("score") or 0) >= DEDUP_SKIP:
                return h.get("score")
    except Exception:
        pass          # 查重失败按不重处理(写入侧有 keyed supersession 兜底)
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--backfill-hours", type=float, default=0)
    ap.add_argument("--limit", type=int, default=MAX_JUDGE)
    args = ap.parse_args()

    tok = admin_token()
    now = time.time()
    state = {"last_ts": now - 8.5 * 3600, "written_total": 0}
    if os.path.isfile(STATE):
        try:
            state.update(json.load(open(STATE, encoding="utf-8")))
        except Exception:
            pass
    since = (now - args.backfill_hours * 3600) if args.backfill_hours \
        else state["last_ts"]

    raw = scan_candidates(since)
    cands = prefilter(raw)[: args.limit]
    print(f"[memshare] scanned={len(raw)} candidates={len(cands)} "
          f"since={time.strftime('%m-%d %H:%M', time.localtime(since))}")

    written, judged = 0, 0
    max_ts = state["last_ts"]
    for p in cands:
        pl = p["payload"]
        text = (pl.get("text") or "").strip()
        max_ts = max(max_ts, pl.get("ts") or 0)
        v, raw_out = m3_judge(text)
        judged += 1
        ok, why = guard(v)
        # 双票制:u=1 必须两次独立判定一致才收(实测 M3 同题跨轮会翻票,
        # 单票会把过时/特定政策误放进通用池;2026-07-11 首日试跑实锤)
        if ok and isinstance(v, dict) and v.get("u") == 1:
            v2, _ = m3_judge(text)
            judged += 1
            if not (isinstance(v2, dict) and v2.get("u") == 1):
                ok, why = False, "vote-split"
        rec = {"src_id": str(p["id"])[:16], "src": text[:80],
               "verdict": v if isinstance(v, dict) else None,
               "guard": why, "dry_run": args.dry_run}
        if not ok or v["u"] == 0:
            rec["action"] = "skip"
            log_audit(rec)
            print(f"  - skip({why}): {text[:50]}")
            continue
        dup = dedup_check(tok, v["t"])
        if dup:
            rec["action"] = f"dup({dup:.2f})"
            log_audit(rec)
            print(f"  - dup {dup:.2f}: {v['t'][:50]}")
            continue
        if written >= MAX_WRITE:
            rec["action"] = "cap-reached"
            log_audit(rec)
            continue
        rec["action"] = "would-write" if args.dry_run else "write"
        if not args.dry_run:
            r = http("POST", f"{MEM}/store", {
                "text": v["t"], "space": DST_SPACE, "role": "note",
                "kind": "preference", "subject": "common_playbook",
                "slot": v["k"], "instance": "通用池", "machine": "all",
                "verified": False,
                "metadata": {"distiller": "memshare-m3-v1",
                             "src_id": str(p["id"]), "src_space": SRC_SPACE}},
                headers={"X-Mem-Token": tok})
            rec["new_id"] = (r.get("id") or "")[:16]
        written += 1
        log_audit(rec)
        print(f"  + {rec['action']} [{v['k']}] {v['t'][:60]}")

    if not args.dry_run and not args.backfill_hours:
        state["last_ts"] = max(max_ts, since)
        state["written_total"] = state.get("written_total", 0) + written
        state["last_run"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        state["last_result"] = {"scanned": len(raw), "cands": len(cands),
                                "judged": judged, "written": written}
        json.dump(state, open(STATE, "w", encoding="utf-8"),
                  ensure_ascii=False, indent=1)
    print(f"[memshare] judged={judged} written={written} dry={args.dry_run}")
    if os.path.isfile(RED):
        os.remove(RED)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        os.makedirs(LOGDIR, exist_ok=True)
        with open(RED, "w") as f:
            f.write(f"{time.strftime('%F %T')} memshare_distill FATAL: "
                    f"{type(e).__name__}: {e}\n")
        print(f"FATAL: {e}", file=sys.stderr)
        sys.exit(1)
