"""
DeepMemo shared memory service v3 — keyed bitemporal supersession.

WHY v3 (the disease it cures):
  v2 was append-only. A new fact never retired the old contradictory fact, so
  /recall (pure cosine over all points) kept surfacing stale values. Real case
  in live data: six 2026-06-25 memories say "MiniMax dead -> use qwen3.7-max",
  while the 2026-06-29 truth is the opposite "qwen exhausted -> use minimax m3".

THE FIX (3 layers, all backward compatible — old clients keep working):
  A. Structured key (subject, slot) + DETERMINISTIC supersession. A new keyed
     fact retires the prior `current` fact with the same (space,subject,slot).
     Pure payload-filter key collision: no similarity, no LLM.
  B. Bitemporal SOFT retire (never delete): valid_from/valid_to (world time) +
     tx_from (transaction time). Retired points keep status="retired" with
     retired_at/retired_by so "what was it before / why did it change" is answerable.
  C. (opt-in, default OFF) write-time conflict check for assertive turns that
     carry no explicit key: same-space top-k neighbours -> one small LOCAL-qwen
     judgement {contradict->supersede, refine->keep both, duplicate->dedup,
     unrelated->keep}. Fail-open: any error => store as plain episodic, NEVER
     blocks the write (this service is the bot fleet's lifeline).

Recall default now hides status="retired"; pass include_retired=true for history.
Unkeyed turns are status="episodic": they are the event log, never superseded.

v3.2 (2026-07-05, A-TMA arXiv:2607.01935 借鉴 — transition 一等公民):
  D. supersession 发生时自动写一条 status="transition" 的「变更记录」point:
     "[变更·subject.slot] 由「旧值」改为「新值」(日期)"。它可被语义召回,
     治 A-TMA 说的 ghost memory 反面——"什么时候换的/之前是啥"这类历史型
     查询以前只打得到新旧值本身、打不到「变更事件」。transition 点
     fact_key=None(绝不参与 supersession)、about_key=<被变更的 fact_key>
     (关联轴,/history 用它把变更记录合并进 timeline)。写入 best-effort:
     失败只记日志,绝不影响主写入。
  E. /recall 加 statuses 过滤(match ANY;显式给了就接管 retired 隐藏逻辑),
     = A-TMA 的"查询状态视图"最小版:current/episodic/transition/retired
     按需取,历史型查询可只要 transition。
  F. 客户端(deepmemory 插件)同版升级:kind=transition 显示为「变更」类型;
     同轮召回同 fact_key 多条时显式标 ⚡同槽多版本——冲突摊开给模型看,
     不赌它自己发现。回归测试: ~/.deepmemo/tests/regression_v32.py
     (20 对冲突记忆,独立 space=regtest_v32,测完删 collection)。

v3.13 (2026-09-16, 用户裁决「确定性脚本完爆 4B 仲裁」):
  CONFLICT_LLM 默认关(HM_CONFLICT_LLM=1 可回退)。实证:v3.3 上线至今 934 次
  contradict/duplicate 判定从未做过准确率评测;抽样全是把两段对话日志互判
  「矛盾」,已退休 75 条真记忆(含 27 条【红线·不许推翻】);判定失败率近 30 天
  34%;单次 8~21s 让 Mac 客户端超时。替代:B2 确定性去重(同 kind、未 keyed、
  余弦>=HM_DEDUP_MIN_COS 或归一化文本相同 → 退休旧点),事实取代只走 fact_key
  (写入方声明 subject/slot / topic / _RULES),零模型。/recall 默认不再混入
  status=relation 审计边(include_relations=true 显式取)。
v3.3 (2026-07-05, 治「隐性事实不压制」审计洞 — 独立审计报告落地):
  G. CONFLICT_LLM 默认 ON,判定器 = 本机 llama.cpp Qwen3-4B @ :18080
     (CPU 12 线程,零 GPU、零外网、零成本)。Part C 从
     "opt-in 默认关"升级为常开:HISIG 断言型 unkeyed turn 写入时 top-k 邻居
     过 LLM 四分类,contradict → retire 旧值,duplicate → 也 retire 旧值
     (宁可错杀去重,新点带新时间戳),refine/unrelated → 共存。
  H. 判定失败 ≠ 无冲突(治 fail-open 全盲):_llm_conflict_judge 失败返回
     None(区别于 {} = 判定过了没冲突)。失败时写入照常落库(此服务是全队
     命根子,绝不因判定器抖动丢用户纠正——存储 fail-open),但 payload 标
     conflict_check="failed" + 全局计数,/health 暴露 conflict_llm_ok /
     conflict_fails / last_conflict_error——监控可见,坏了修判定器,而不是
     静默错放(可观测性 fail-closed)。
  I. verified/confidence 记账字段:StoreReq 顶层新增。curated 写入
     (explicit/topic 提键、/handoff、插件 memory_write 精选)自动
     verified=true;raw turn 的 rule 提键 = verified=false 记账在案。
     确定性 supersession 行为不变(v32 验证过"压得很死",不动)。
  J. 插件端 _enqueue 噪音门禁:纯寒暄/占位符/超短无实义 turn 不入库
     (治"啥都进,进啥都认"的主入口污染)。

v3.4 (2026-07-06, MHM「单块记忆每次更新都冒覆写风险」借鉴 — 交接分槽):
  K. /handoff 从"一张快照整替"拆成三个独立槽:task(任务态,默认=旧行为)/
     constraints(约束)/lessons(教训)。每次 POST 只写一槽,其余槽结构性
     写保护——换手快照写得再薄,约束和教训也不会被顺手抹掉。
     constraints/lessons 为 append 合并(重复条目移到队尾刷新新鲜度),
     lessons LRU 只留最近 HM_HANDOFF_LESSONS_KEEP=5 条;replace=true 显式
     整槽重写逃生门。各槽独立 keyed supersession(task=<line>,
     constraints=<line>__constraints, lessons=<line>__lessons)。
     GET /handoff?line=X 返回三槽合并视图(facts[0] 仍是任务态,旧读者零感知)。
     回归: ~/.deepmemo/tests/regression_v34_handoff_slots.py

v3.5 (2026-07-08, MRMS arXiv:2607.04617「图关系仲裁」借鉴落地):
  L. CONFLICT_LLM 判出的每条 verdict(contradict/refine/duplicate/unrelated,
     四类全记,不只是 retire 用的 contradict/duplicate)持久化成可查询的
     关系边旁路 point:status="relation" / relation_type=<verdict> /
     from_id=<新点id> / to_id=<旧点id> / fact_key=None(不进 /facts、不参与
     supersession,但可被语义召回——"X 历史上跟谁冲突过/取代过/被细化过"
     这种图关系型查询不再被转瞬即逝的写入时判断吞掉)。维度沿用 HM_VECTOR_SIZE,
     不引入新维度。
  M. GET /relations?id=<point_id>:返回该 point 作为 from 或 to 参与的全部
     关系边(双向)。MRMS 论点:仲裁不仅要在写入时发生,更要在图上可事后
     查询;我们把 v3.3 一次性 verdict 升级为可追溯图边。
  N. 判定失败 (verdicts is None) 仍走 v3.3 行为:不写边、payload 标
     conflict_check="failed"——无可写的关系,绝不编造。
  O. 边写入 best-effort(与 v3.2 transition 同语义):失败只记日志,绝不影响
     主写入(全队命根子)。/health 暴露 relations_written 计数。
     回归: ~/.deepmemo/tests/regression_v35_relations.py

- Embedding: Qwen3-Embedding-0.6B @ :8011 (CPU, text-only), 1024-dim. NEVER a
  hash fallback — a down backend raises loudly (see _embed). It used to silently
  serve SHA256 noise that looked real, blinding recall for a full day (2026-07).
- Storage: unchanged (Qdrant @ :6333). NOT FAISS.
- Endpoints: /store /recall /health (v2 contract preserved) + /facts /history (new).
- Binds 127.0.0.1:8021 (host direct; Mac via SSH tunnel 18021->8021).
"""
from __future__ import annotations
import asyncio, hashlib, os, re, time, json
from typing import Any, Optional, List, Dict
import httpx
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel

QDRANT_URL = os.getenv("HM_QDRANT_URL", "http://127.0.0.1:6333").rstrip("/")
EMBEDDING_URL = os.getenv("HM_EMBEDDING_URL", "http://127.0.0.1:8011/v1").rstrip("/")
# 嵌入后端跑 CPU 时,与同机其它 CPU 密集任务抢核,单次实测可达 23~55s,
# 旧硬编码 8s 直接判死→整条写入被拒(fail-closed 正确,但阈值太紧)。CPU 权重已在 systemd 修,
# 此处留裕量;仍不做哈希兜底,超时照旧 EmbeddingDown。
EMBED_TIMEOUT_S = float(os.getenv("HM_EMBED_TIMEOUT_S", "20"))
VECTOR_SIZE = int(os.getenv("HM_VECTOR_SIZE", "1024"))  # Qwen3-Embedding-0.6B native
BASE_COLLECTION = os.getenv("HM_COLLECTION", "deepmemo")
SCHEMA_VER = 3

# ---- v3.9 (2026-07-10) 多租户 token→space 物理绑定 ---------------------------
# 病根:space 一直是客户端自报(marker 文件/请求体),任何客户端 bug(比如某个
# 租户的插件 fallback 掉进主池)都能跨租户读写。修法:服务端持有 token→space 映射,
# 带已知 token 的连接【物理上】只能落在绑定的 space——客户端自报的 space 从此
# 只是参考信息。admin token(space="*")才保留跨池能力(distill/审计/运维)。
# 无 token:strict=false 宽限期一律强制落 "shared"(绝到不了其他租户池,行为
# 与历史零 token 时代一致);strict=true 直接 401。未知 token 永远 401。
# 配置 ~/.deepmemo/space_tokens.json: {"strict": bool, "tokens": {tok: {"space":
# "shared","instance":"default"}}},mtime 热重载,改完即生效不用重启。
TOKENS_PATH = os.path.expanduser(os.getenv("HM_TOKENS_PATH",
                                           "~/.deepmemo/space_tokens.json"))
_TOKENS_CACHE: Dict[str, Any] = {"mtime": -1.0, "map": {}, "strict": True}
_AUTH_STATE: Dict[str, Any] = {"denied": 0, "legacy_shared": 0, "forced": 0,
                               "last_denied": ""}

# ---- v3.10 (2026-07-11) 通用记忆池 common lane --------------------------------
# 目标:把「脱敏后对所有租户通用」的运维惯例/流程记忆(space="common" →
# collection deepmemo_common)在【服务端】旁路注入每次纯语义 /recall——零插件
# 改动,全部租户自动受益。写入只能走 admin token
# (space="*")的蒸馏器 memshare_distill.py;租户 token 被 v3.9 物理锁池,写不进
# common。注入失败绝不影响主召回(fail-open→只回主池),/health 暴露 served/
# fails 计数(fail-visible)。定向查询(subject/slot/instance/user_id/statuses/
# include_retired)不掺池——那些是 facts/审计/状态视图内部复用,必须保持纯净。
HM_COMMON_RECALL = os.getenv("HM_COMMON_RECALL", "1") != "0"
HM_COMMON_LIMIT = int(os.getenv("HM_COMMON_LIMIT", "2"))
HM_COMMON_MIN = float(os.getenv("HM_COMMON_MIN", "0.32"))
COMMON_SPACE = "common"
_COMMON_STATE: Dict[str, Any] = {"served": 0, "fails": 0, "last_error": ""}

# Keyed facts are singleton state slots. Accumulation must be unkeyed.
HM_KEYED_NOSUPERSEDE = os.getenv("HM_KEYED_NOSUPERSEDE", "reject").lower().strip()
if HM_KEYED_NOSUPERSEDE not in ("warn", "reject"):
    HM_KEYED_NOSUPERSEDE = "reject"

# ---- v3.11 (2026-08-05) Rerank 影子层 ----------------------------------------
# 病根:基线向量召回 R@1=16.7% / MRR=0.230(全量 10251 档,见 eval/rerank_20260804)
# ——表盘只够"翻看历史",打不准 7-29 后用户的事实陈述。修法:把已上线的
# rerank_server.py(127.0.0.1:8023,Qwen3-Reranker-0.6B fp16,~1.14 GiB,实测 27ms
# 单 query)接进 /recall 后处理,A/B 全量 +rerank top50 后 R@1=50.0% / MRR=0.555
# ——能涨但能涨多少,先影子模式拿到实测位移数据再下结论。
#
# 集成策略:DEEPMEMO_RERANK_MODE ∈ {off, shadow, on},默认 shadow。
#   - off   : 不调 rerank,跟历史行为零差别
#   - shadow: 调 rerank 但【绝不改返回值】,只把"原顺序 vs 重排顺序"记到
#             ~/.deepmemo/logs/rerank_shadow.jsonl,每条 /recall 一行 JSON
#   - on    : 用 rerank 重排真打线上结果(本轮不打开,等数据决定)
#
# 硬约束(fail-open,绝不拖垮主召回):
#   1. 不在 import 期加载任何模型;rerank 永远只走 HTTP
#   2. 硬超时 2.0s(可调 DEEPMEMO_RERANK_TIMEOUT_S);超时/异常/返回非 JSON 一律
#      走原路并落一条 mode="degraded" 的日志
#   3. 重排只对命中数 ≥2 的 /recall 才发起,空召回直接跳过
#   4. shadow 模式下,/recall 的 HTTP 响应字段丝毫不变(只追加了 server 端
#      debug 用日志,不进响应体)
# 2026-08-05 用户裁决:「这么大一个 reranker 我当然是不要的,候选池扩大,
# worker 自己会挑用什么」。实测支撑(22 条 golden / 10341 点真语料):
#   纯向量 recall@50 = 68.2%  >  rerank on 之后取 top5 的 63.6%
# reranker 只能在候选池内重排,捞不回没检出的;而它自己还要截断丢东西。
# 所以「扩池 + 多返几条让调用方自己挑」严格优于「小池 + 重排」,且省 1782MiB 显存。
# 默认 off;代码保留可回滚(DEEPMEMO_RERANK_MODE=on 即恢复),但 systemd 已 disable。
DEEPMEMO_RERANK_MODE = os.getenv("DEEPMEMO_RERANK_MODE", "off").lower().strip()
if DEEPMEMO_RERANK_MODE not in ("off", "shadow", "on"):
    DEEPMEMO_RERANK_MODE = "shadow"
DEEPMEMO_RERANK_URL = os.getenv("DEEPMEMO_RERANK_URL",
                             "http://127.0.0.1:8023").rstrip("/")
DEEPMEMO_RERANK_TIMEOUT_S = float(os.getenv("DEEPMEMO_RERANK_TIMEOUT_S", "2.0"))
DEEPMEMO_RERANK_TOPN = int(os.getenv("DEEPMEMO_RERANK_TOPN", "50"))
DEEPMEMO_RERANK_LOG = os.path.expanduser(os.getenv(
    "DEEPMEMO_RERANK_LOG", "~/.deepmemo/logs/rerank_shadow.jsonl"))
_RERANK_STATE: Dict[str, Any] = {
    "mode": DEEPMEMO_RERANK_MODE, "calls": 0, "shadow_calls": 0, "on_calls": 0,
    "fails": 0, "degraded": 0, "last_error": "",
    "last_ms": 0.0, "jaccard_top5_sum": 0.0, "jaccard_top5_n": 0,
}


def _jaccard(a: List[Any], b: List[Any]) -> float:
    sa, sb = set(a), set(b)
    if not sa and not sb:
        return 1.0
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def _avg_displacement(before: List[Any], after: List[Any]) -> float:
    """平均 |原 rank − 重排 rank|,0 = 完全不动,越大越乱。"""
    if not before or not after:
        return 0.0
    idx = {x: i for i, x in enumerate(after)}
    ds = []
    for i, x in enumerate(before):
        if x in idx:
            ds.append(abs(i - idx[x]))
        else:
            ds.append(len(after))
    return sum(ds) / len(ds)


async def _apply_rerank(query: str, hits: List[dict],
                        mode: str) -> List[dict]:
    """向量召回后处理钩子。
    入参:`hits` 为 /recall 内已经按 score DESC 排好的命中列表(list[dict],每条
           含 id/payload/score);`query` 为本次用户查询;`mode` ∈ {off,shadow,on}。
    出参:供 /recall 使用的 hits 列表。shadow/off 模式下与入参一致(同对象引用,
          不克隆——/recall 序列化是 Pydantic 拷贝,不污染原对象)。
    日志:无论是否调用成功,凡进入 rerank 路径就走一条 JSONL
          (~/.deepmemo/logs/rerank_shadow.jsonl),便于后续按行 jql 统计。
    """
    if mode == "off" or not hits or len(hits) < 2:
        return hits, False
    _applied = False
    _RERANK_STATE["calls"] += 1
    top = hits[:min(len(hits), DEEPMEMO_RERANK_TOPN)]
    before_ids: List[str] = []
    docs: List[str] = []
    for h in top:
        pid = (h.get("payload", {}).get("id")
               or h.get("id") or "")
        before_ids.append(str(pid))
        txt = (h.get("payload", {}).get("text") or "")[:400]
        docs.append(txt)
    payload = {"query": query, "docs": docs,
               "top_k": len(docs)}
    log_entry: Dict[str, Any] = {
        "ts": int(time.time()), "mode": mode, "query": query[:120],
        "before_ids": before_ids,
        "before_top5": before_ids[:5],
        "n_hits": len(hits), "n_sent": len(docs),
        "elapsed_ms": 0, "status": "degraded",
        "after_ids": [], "after_top5": [],
        "jaccard_top5": 0.0, "avg_disp": 0.0,
        "error": "",
    }
    t0 = time.time()
    try:
        async with httpx.AsyncClient(timeout=DEEPMEMO_RERANK_TIMEOUT_S) as c:
            r = await c.post(f"{DEEPMEMO_RERANK_URL}/rerank", json=payload)
            r.raise_for_status()
            data = r.json()
        results = data.get("results") or []
        # results 是 rerank 服务返回的 [{"index": i, "score": s},...],
        # 顺序为 rerank score DESC;index 对应我们在 docs[] 里的下标
        # (docs 与 before_ids 长度一致,也即与 top[] 的下标对齐)
        after_doc_idx = [int(r2["index"]) for r2 in results]
        after_ids = [before_ids[i] for i in after_doc_idx]
        log_entry["after_ids"] = after_ids
        log_entry["after_top5"] = after_ids[:5]
        log_entry["server_elapsed_ms"] = int(data.get("elapsed_ms") or 0)
        log_entry["status"] = "ok"
        log_entry["jaccard_top5"] = round(_jaccard(
            before_ids[:5], after_ids[:5]), 4)
        log_entry["avg_disp"] = round(_avg_displacement(
            before_ids, after_ids), 3)
        # running avg for /health
        _RERANK_STATE["jaccard_top5_sum"] += log_entry["jaccard_top5"]
        _RERANK_STATE["jaccard_top5_n"] += 1
        if mode == "on":
            _RERANK_STATE["on_calls"] += 1
            # 重排后 = after_doc_idx 顺序拉出 hits
            reranked = [top[i] for i in after_doc_idx if 0 <= i < len(top)]
            # 补全被重排丢弃的尾部(理论上 len(after_doc_idx)==len(top),
            # 但 rerank 在 score=-inf 时会丢索引——保险起见加回去)
            seen = {id(h) for h in reranked}
            for h in top:
                if id(h) not in seen:
                    reranked.append(h)
                    seen.add(id(h))
            hits = reranked + hits[len(top):]
            _applied = True
        else:
            _RERANK_STATE["shadow_calls"] += 1
    except Exception as e:
        _RERANK_STATE["fails"] += 1
        _RERANK_STATE["degraded"] += 1
        _RERANK_STATE["last_error"] = f"{type(e).__name__}: {e}"[:200]
        log_entry["error"] = _RERANK_STATE["last_error"]
        log_entry["status"] = "degraded"
    finally:
        log_entry["elapsed_ms"] = int((time.time() - t0) * 1000)
        _RERANK_STATE["last_ms"] = log_entry["elapsed_ms"]
        # 落 JSONL,best-effort,绝不让日志写盘阻塞召回路
        try:
            os.makedirs(os.path.dirname(DEEPMEMO_RERANK_LOG), exist_ok=True)
            with open(DEEPMEMO_RERANK_LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps(log_entry, ensure_ascii=False) + "\n")
        except Exception:
            pass
    return hits, _applied


def _load_tokens() -> Dict[str, Any]:
    try:
        st = os.stat(TOKENS_PATH)
        fingerprint = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        if fingerprint != _TOKENS_CACHE["mtime"]:
            with open(TOKENS_PATH, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("authorization config must be an object")
            tokens = data.get("tokens")
            strict = data.get("strict", True)
            if not isinstance(tokens, dict) or not isinstance(strict, bool):
                raise ValueError("invalid authorization config schema")
            for token, entry in tokens.items():
                bound = entry.get("space") if isinstance(entry, dict) else entry
                if (not isinstance(token, str) or not token.strip()
                        or not isinstance(bound, str) or not bound.strip()):
                    raise ValueError("invalid authorization binding")
            _TOKENS_CACHE.update(map=tokens, strict=strict, mtime=fingerprint)
    except Exception as e:
        import logging as _lg
        _TOKENS_CACHE.update(map={}, strict=True, mtime=-1.0)
        _lg.getLogger("deepmemo").error("authorization config unavailable: %s", type(e).__name__)
        raise HTTPException(503, "memory authorization configuration unavailable") from None
    return _TOKENS_CACHE


def _authz(request: Request, client_space: str) -> str:
    """返回本请求【实际生效】的 space。带已知 token = 锁死其绑定 space;
    admin('*') = 信任客户端自报;未知 token = 401;无 token = strict 401 /
    宽限期强制 shared。所有数据端点入口必须过这道闸。"""
    cache = _load_tokens()
    tok = ""
    try:
        tok = (request.headers.get("x-mem-token") or "").strip()
        if not tok:
            auth = (request.headers.get("authorization") or "").strip()
            if auth.lower().startswith("bearer "):
                tok = auth[7:].strip()
    except Exception:
        tok = ""
    if tok:
        ent = cache["map"].get(tok)
        if ent is None:
            _AUTH_STATE["denied"] += 1
            _AUTH_STATE["last_denied"] = "unknown token"
            raise HTTPException(401, "unknown mem token")
        bound = ((ent.get("space") if isinstance(ent, dict) else str(ent))
                 or "shared").strip()
        if bound == "*":
            return (client_space or "shared")
        if (client_space or "shared").strip().lower() != bound.lower():
            _AUTH_STATE["forced"] += 1   # 客户端自报跨池 → 被强制拉回,可观测
        return bound
    if cache["strict"]:
        _AUTH_STATE["denied"] += 1
        _AUTH_STATE["last_denied"] = "no token (strict)"
        raise HTTPException(401, "mem token required (strict mode)")
    if cache["map"]:
        _AUTH_STATE["legacy_shared"] += 1
    return "shared"   # 宽限期:无 token 永远只落 shared,物理到不了其他租户池
# Part C: write-time LLM conflict check. v3.3: ON by default — judge is a
# LOCAL llama.cpp Qwen3-4B (:18080, CPU-only, no egress, no cost).
# Storage stays fail-open (lifeline never blocks a write);
# judge failure is VISIBLE (payload mark + /health), not silently "no conflict".
CONFLICT_LLM = os.getenv("HM_CONFLICT_LLM", "0") == "1"   # v3.13 默认关,见头部
CONFLICT_LLM_URL = os.getenv("HM_CONFLICT_LLM_URL", "http://127.0.0.1:18080/v1")
CONFLICT_LLM_MODEL = os.getenv("HM_CONFLICT_LLM_MODEL", "qwen3-4b")
CONFLICT_TOPK = int(os.getenv("HM_CONFLICT_TOPK", "4"))   # judge ctx=2048, keep prompt lean
CONFLICT_MIN_COS = float(os.getenv("HM_CONFLICT_MIN_COS", "0.80"))
# v3.3 judge observability (fail-visible): last error + counters for /health
_CONFLICT_STATE: Dict[str, Any] = {"fails": 0, "ok": 0, "last_error": "",
                                   "last_fail_ts": None, "last_raw": ""}
_CONFLICT_REQUEST_TIMEOUT_S = 25.0
# v3.13 确定性近重复去重(取代 4B 语义仲裁)
DEDUP_ON = os.getenv("HM_DEDUP", "1") == "1"
DEDUP_MIN_COS = float(os.getenv("HM_DEDUP_MIN_COS", "0.985"))
DEDUP_TOPK = int(os.getenv("HM_DEDUP_TOPK", "3"))
_DEDUP_STATE = {"ok": 0, "fails": 0, "retired": 0, "last_error": ""}


def _dedup_norm(t: str) -> str:
    return re.sub(r"\s+", " ", (t or "").strip()).lower()

_CONFLICT_HEALTH_TTL_S = 60.0
_CONFLICT_HEALTH: Dict[str, Any] = {
    "checked_at": None, "ok": None, "error": "", "revision": 0,
}
_CONFLICT_HEALTH_TASK: Optional[asyncio.Task] = None

# v3.6 (2026-07-08 判定器解析容错): Qwen3-4B 偶发不按要求输出
# [{"i":0,"v":"contradict"}] 形态,而是裸字符串数组 ["contradict","refine"]
# 或松散变体({"0":"contradict"} / {"index":0,"verdict":"x"} / i 为字符串)。
# 旧代码 e.get("i") 撞上 str 元素直接 AttributeError('str' object has no
# attribute 'get'),整次判定作废(fail-open 放行,该压制的矛盾/重复漏网)。
# 现在逐元素容错解析:能救一个救一个;全军覆没才算判定失败(fail-visible)。
_VERDICT_SET = ("contradict", "refine", "duplicate", "unrelated")


def _conflict_response_format(n: int) -> dict:
    """llama.cpp/OpenAI-compatible JSON schema for exactly n verdicts.

    2026-08-17 the live b9174 server was probed with this shape before the
    production path was changed.  A closed object wrapper avoids relying on a
    model to obey textual "only output JSON" instructions.
    """
    if not isinstance(n, int) or isinstance(n, bool) or n < 1:
        raise ValueError("conflict response schema requires n >= 1")
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "conflict_verdicts",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {
                    "verdicts": {
                        "type": "array", "minItems": n, "maxItems": n,
                        "items": {
                            "type": "object",
                            "properties": {
                                "i": {"type": "integer", "minimum": 0,
                                      "maximum": n - 1},
                                "v": {"type": "string", "enum": list(_VERDICT_SET)},
                            },
                            "required": ["i", "v"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["verdicts"],
                "additionalProperties": False,
            },
        },
    }


def _parse_strict_verdict_object(
    value: Any, n: int
) -> Optional[Dict[int, str]]:
    """Validate the closed JSON object promised by response_format.

    This deliberately rejects Python's bool-as-int edge, duplicate/missing
    indices, aliases, extra keys, and legacy list/text shapes.  Writes remain
    fail-open, but a malformed judge decision must never be treated as valid.
    """
    if not isinstance(n, int) or isinstance(n, bool) or n < 1:
        return None
    if not isinstance(value, dict) or set(value) != {"verdicts"}:
        return None
    rows = value["verdicts"]
    if not isinstance(rows, list) or len(rows) != n:
        return None
    out: Dict[int, str] = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"i", "v"}:
            return None
        idx, verdict = row["i"], row["v"]
        if (type(idx) is not int or not 0 <= idx < n
                or not isinstance(verdict, str) or verdict not in _VERDICT_SET
                or idx in out):
            return None
        out[idx] = verdict
    return out if set(out) == set(range(n)) else None


async def _probe_conflict_llm() -> tuple[Optional[bool], str]:
    """Exercise the exact structured-output contract used by conflict writes.

    A plain text completion only proves that the model port is alive.  Health
    must also prove that llama.cpp accepts ``response_format`` and returns the
    closed one-neighbour object our production parser depends on.
    """
    if not CONFLICT_LLM:
        return None, ""
    try:
        async with httpx.AsyncClient(timeout=_CONFLICT_REQUEST_TIMEOUT_S) as client:
            response = await client.post(
                f"{CONFLICT_LLM_URL}/chat/completions",
                json={
                    "model": CONFLICT_LLM_MODEL,
                    "temperature": 0,
                    "max_tokens": 64,
                    "messages": [{
                        "role": "user",
                        "content": (
                            "/no_think\n按服务端 JSON schema 判定一条旧记忆；"
                            "新事实：值已改为二。旧记忆：[0] 值为一。不要解释。"
                        ),
                    }],
                    "response_format": _conflict_response_format(1),
                },
            )
            response.raise_for_status()
        content = response.json()["choices"][0]["message"]["content"]
        if not isinstance(content, str):
            raise ValueError("structured probe content is not a string")
        if _parse_strict_verdict_object(json.loads(content), 1) is None:
            raise ValueError("structured probe violates the strict verdict schema")
        return True, ""
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"[:160]


def _record_conflict_health(ok: Optional[bool], error: str) -> None:
    _CONFLICT_HEALTH.update(
        checked_at=time.monotonic(), ok=ok, error=error,
        revision=_CONFLICT_HEALTH["revision"] + 1,
    )


async def _run_conflict_health_probe(revision: int) -> None:
    try:
        ok, error = await _probe_conflict_llm()
    except Exception as exc:
        ok, error = False, type(exc).__name__
    if _CONFLICT_HEALTH["revision"] == revision:
        _record_conflict_health(ok, error)


async def _cached_conflict_health(deep: bool = False) -> tuple:
    global _CONFLICT_HEALTH_TASK
    checked = _CONFLICT_HEALTH["checked_at"]
    age = None if checked is None else max(0.0, time.monotonic() - checked)
    fresh = age is not None and age < _CONFLICT_HEALTH_TTL_S
    if not fresh and (_CONFLICT_HEALTH_TASK is None or _CONFLICT_HEALTH_TASK.done()):
        _CONFLICT_HEALTH_TASK = asyncio.create_task(
            _run_conflict_health_probe(_CONFLICT_HEALTH["revision"])
        )
    if deep and not fresh:
        await asyncio.shield(_CONFLICT_HEALTH_TASK)
        checked = _CONFLICT_HEALTH["checked_at"]
        age = None if checked is None else max(0.0, time.monotonic() - checked)
        fresh = age is not None and age < _CONFLICT_HEALTH_TTL_S
    pending = _CONFLICT_HEALTH_TASK is not None and not _CONFLICT_HEALTH_TASK.done()
    return (
        _CONFLICT_HEALTH["ok"] if fresh else None,
        _CONFLICT_HEALTH["error"] if fresh else "probe_pending",
        {"fresh": fresh, "pending": pending, "age_s": age, "ttl_s": _CONFLICT_HEALTH_TTL_S},
    )


def _parse_verdict_items(arr: Any, n: int) -> Optional[Dict[int, str]]:
    """判定器 JSON 数组 → {neighbour_idx: verdict}。逐元素容错:
    dict 形态取 i/v(兼容 index/verdict 键名、i 为字符串、{"0":"x"} 单对形);
    裸字符串形态按数组位置对应邻居;垃圾元素跳过。
    非空输入但一个都没解出来 → None(调用方按判定失败计,fail-visible)。"""
    if not isinstance(arr, list):
        return None
    out: Dict[int, str] = {}
    for pos, e in enumerate(arr):
        try:
            if isinstance(e, dict):
                idx, v = e.get("i", e.get("index")), e.get("v", e.get("verdict"))
                if v is None and len(e) == 1:      # {"0":"contradict"} 形
                    idx, v = next(iter(e.items()))
                if idx is None:                    # {"v":"contradict"} 缺 i → 按位置
                    idx = pos
                idx = int(idx)
            elif isinstance(e, str):               # 裸字符串 → 位置即邻居序号
                idx, v = pos, e
            else:
                continue
            v = str(v).strip().lower()
            if 0 <= idx < n and v in _VERDICT_SET:
                out[idx] = v
        except Exception:
            continue
    if arr and not out:
        return None
    return out


def _parse_verdict_lines(txt: str, n: int) -> Optional[Dict[int, str]]:
    """v3.8 行格式兜底(2026-07-10):判定器偶发不吐 JSON,而是 echo 输入体例
    逐行回话——实录 "[i] contradict\\n[0] contradict\\n[1] unrelated"(/health
    last_conflict_raw 取证,JSON 贪婪+非贪婪两轮解析必挂 Expecting value char 1)。
    只认 [数字] + 合法 verdict;表头行 "[i]" idx 非数字自然跳过;
    一个没抓到 → None(调用方按判定失败计,fail-visible)。"""
    out: Dict[int, str] = {}
    for m in re.finditer(r"\[(\d+)\]\s*:?\s*([A-Za-z]+)", txt):
        idx, v = int(m.group(1)), m.group(2).strip().lower()
        if 0 <= idx < n and v in _VERDICT_SET:
            out[idx] = v
    return out or None
# v3.5 relation-edge observability: how many edges have we written (best-effort
# counter; failures don't block the main write).
_RELATION_STATE: Dict[str, Any] = {"written": 0, "fails": 0,
                                   "last_error": ""}

app = FastAPI(title="deepmemo", version="3.8")

_ensured: set[str] = set()


def _collection_for(space: str) -> str:
    space = (space or "shared").strip().lower()
    if space in ("", "shared", "default_shared"):
        return BASE_COLLECTION
    safe = re.sub(r"[^a-z0-9_]+", "_", space).strip("_") or "x"
    return f"{BASE_COLLECTION}_{safe}"


class EmbeddingDown(Exception):
    """Raised when the :8011 embedding backend cannot produce a real vector.
    We do NOT fabricate a hash vector — that silently poisons recall with garbage
    that *looks* real (the 2026-07 outage served SHA256 noise for a full day and
    nobody could tell recall had gone blind). Fail loud, never blind."""


_EMBED_OK = True          # last-known embedding-backend health (VISTA: expose state)
_LAST_EMBED_ERR = ""


async def _embed(text: str) -> List[float]:
    """Embed via the :8011 backend. On ANY failure raise EmbeddingDown and set a
    loud health flag — we NEVER silently fall back to a hash vector."""
    global _EMBED_OK, _LAST_EMBED_ERR
    try:
        async with httpx.AsyncClient(timeout=EMBED_TIMEOUT_S) as c:
            r = await c.post(f"{EMBEDDING_URL}/embeddings",
                             json={"model": "embedding", "input": text})
            r.raise_for_status()
            v = r.json()["data"][0]["embedding"]
        if not (isinstance(v, list) and len(v) >= VECTOR_SIZE):
            raise EmbeddingDown(
                f"bad vector len={len(v) if isinstance(v, list) else 'n/a'} "
                f"(need {VECTOR_SIZE})")
        _EMBED_OK, _LAST_EMBED_ERR = True, ""
        return [float(x) for x in v[:VECTOR_SIZE]]
    except EmbeddingDown:
        raise
    except Exception as e:
        import logging as _lg
        _EMBED_OK, _LAST_EMBED_ERR = False, f"{type(e).__name__}: {e}"
        _lg.getLogger("deepmemo").error(
            "EMBED BACKEND DOWN (%s): %s — refusing to fabricate a vector",
            EMBEDDING_URL, _LAST_EMBED_ERR)
        raise EmbeddingDown(_LAST_EMBED_ERR)


async def _qdrant(method: str, path: str, payload: Optional[dict] = None) -> dict:
    async with httpx.AsyncClient(timeout=12) as c:
        r = await c.request(method, f"{QDRANT_URL}{path}", json=payload)
        if r.status_code >= 400:
            if r.status_code == 404 and "doesn't exist" in r.text:
                # collection 被外部删除(如回归测试 teardown)而 _ensured 缓存
                # 还记着它 → 缓存幻觉,永不重建。全清驱逐,下一请求自愈。
                _ensured.clear()
            raise HTTPException(r.status_code, r.text)
        return r.json() if r.content else {}


async def _ensure_collection(collection: str) -> None:
    if collection in _ensured:
        return
    try:
        r = await _qdrant("GET", f"/collections/{collection}")
        if r.get("result"):
            _ensured.add(collection)
            await _ensure_indexes(collection)
            return
    except HTTPException as e:
        if e.status_code != 404:
            raise
    await _qdrant("PUT", f"/collections/{collection}",
                  {"vectors": {"size": VECTOR_SIZE, "distance": "Cosine", "on_disk": True}})
    _ensured.add(collection)
    await _ensure_indexes(collection)


async def _ensure_indexes(collection: str) -> None:
    # payload indexes make keyed supersession lookups exact + fast.
    for field in ("fact_key", "status", "subject", "slot", "kind", "role",
                  "about_key",  # v3.2: transition 点经 about_key 关联被变更的 fact_key
                  "from_id", "to_id", "relation_type"):  # v3.5: 关系边 双向轴
        try:
            await _qdrant("PUT", f"/collections/{collection}/index?wait=true",
                          {"field_name": field, "field_schema": "keyword"})
        except Exception:
            pass


def _point_id(text: str, payload: dict) -> str:
    raw = f"{text}:{json.dumps(payload, sort_keys=True, ensure_ascii=False)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


# ---- key extraction -------------------------------------------------------
# Conservative, high-precision. A turn only gets a (subject,slot) when it
# clearly asserts a durable fact. Everything else stays episodic.
# Source of slots: this user's actual operational vocabulary (provider routing,
# secret-handling redline, worker authorization policy, ...).
_RULES = [
    # (subject, slot, trigger-regex). First match wins. Kept reasonably tight;
    # final precision comes from the _is_declarative() gate below — rules only
    # fire on deliberate fact statements, never on chatter.
    ("provider_routing", "cheap_worker_llm",
     re.compile(r"(minimax|qwen|claude|gpt|gemini|m3|m27).{0,40}"
                r"(换成|改用|改回|改为|退役|欠费|不可用|当主力|做主力|当 ?worker|路由切|切回|全部换|一律改)"
                r"|(全队 ?provider|provider).{0,20}(switch|切换)"
                r"|(全部换成|一律改用|改回|主力).{0,12}(minimax|qwen|claude|m3)", re.I)),
    ("secret_handling", "password_storage_rule",
     re.compile(r"(密码|口令|password).{0,30}(绝不能?写入|不能写入|never type|禁止写入|可以写盘|高度可控)", re.I)),
    ("worker_authorization", "popup_approval_policy",
     re.compile(r"(worker|子代理|claude 池|派工).{0,30}(自动同意|默认同意|默认放行|别问|不弹|全程授权)"
                r"|(默认同意|别问|全程授权).{0,20}(授权|弹窗|approval)", re.I)),
    ("cpu_power", "pl1_core_limit",
     re.compile(r"(pl1|powerclamp|idle_inject).{0,40}(限制|砍|限频|有效核|改不了|无 ?root)"
                r"|物理 ?cpu 上限", re.I)),
]

# Roles/kinds that mark a deliberate, durable declarative fact (curated memory
# writes or explicit ops directives). These are always key-eligible.
_DECL_KINDS = {"preference", "ops-directive", "policy", "ops-rule", "note"}
_DECL_ROLES = {"memory_user", "memory_memory", "note", "ops-rule", "system"}
HISIG_STRONG = re.compile(
    r"换成|改用|改回|改为|全部换|一律|以后|每次|必须|绝不|永远|红线|禁止|退役|欠费|"
    r"默认同意|别问|保留|当主力|做主力", re.I)


def _is_declarative(text: str, metadata: dict, role: str, kind: str) -> bool:
    """Gate: only deliberate fact statements may be keyed (drives the precision
    of deterministic supersession). Curated memory writes always qualify; raw
    turns only when they are SHORT + high-signal user assertions."""
    md = metadata or {}
    if md.get("topic") or md.get("tag"):
        return True
    if (kind or "") in _DECL_KINDS or (role or "") in _DECL_ROLES:
        return True
    # short, high-signal user turn (e.g. "qwen欠费,其余全部换成minimax m3")
    if (role or "") == "user" and len(text) <= 280 and HISIG_STRONG.search(text):
        return True
    return False


def _normalize_kv(s: Any) -> Optional[str]:
    if not s:
        return None
    s = re.sub(r"[^a-z0-9_]+", "_", str(s).strip().lower()).strip("_")
    return s or None


def extract_key(text: str, metadata: dict, req_subject: str, req_slot: str,
                role: str = "", kind: str = ""):
    """Return (subject, slot, extractor) or (None,None,'none').
    Priority: explicit API > topic metadata > (declarative-gated) rule table."""
    su, sl = _normalize_kv(req_subject), _normalize_kv(req_slot)
    if su and sl:
        return su, sl, "explicit"
    md = metadata or {}
    # topic metadata (curated memories already carry e.g. topic=provider-switch)
    topic = md.get("topic")
    if topic:
        t = _normalize_kv(topic) or ""
        if "provider" in t or "minimax" in t or "qwen" in t:
            return "provider_routing", "cheap_worker_llm", "topic"
        return _normalize_kv(md.get("subject")) or "topic_" + t, sl or "default", "topic"
    # rule table over text — gated to declarative points only
    if _is_declarative(text, md, role, kind):
        for subj, slot, rx in _RULES:
            if rx.search(text):
                return subj, slot, f"rule:{subj}"
    if su:  # subject only, default slot
        return su, "default", "explicit_subject"
    return None, None, "none"


HISIG = re.compile(
    r"换成|改成|改用|改回|以后|每次|必须|不要|别这样|红线|底线|禁止|保留|分配|主力|"
    r"欠费|退役|迁移|不可用|应该是|其实是|纠正|记住|默认|一律|全部换|绝不|永远|"
    # v3.3 扩词:隐性标准/偏好夹带在闲聊里的常见措辞(治"隐性事实不压制")
    r"从今|统一|规范|新标准|新要求|要求|弃用|作废|升级到|喜欢|讨厌|下次|别再|不再", re.I)


# ---- bitemporal supersession ---------------------------------------------
async def _find_current(col: str, fact_key: str) -> List[dict]:
    body = {"limit": 50, "with_payload": True, "with_vector": False,
            "filter": {"must": [{"key": "fact_key", "match": {"value": fact_key}},
                                {"key": "status", "match": {"value": "current"}}]}}
    r = await _qdrant("POST", f"/collections/{col}/points/scroll", body)
    return r.get("result", {}).get("points", [])


async def _retire(col: str, point: dict, by_id: str, now: float) -> None:
    pl = dict(point.get("payload", {}))
    pl["status"] = "retired"
    pl["retired_at"] = now
    pl["retired_by"] = by_id
    pl["valid_to"] = now
    await _qdrant("POST", f"/collections/{col}/points/payload?wait=true",
                  {"payload": pl, "points": [point["id"]]})


async def _write_transition(col: str, space: str, fact_key: str, subject: str,
                            slot: str, old_texts: List[str], new_text: str,
                            new_id: str, old_ids: List[str], instance: str,
                            machine: str, now: float) -> Optional[str]:
    """v3.2 (A-TMA 2607.01935): 把「变更本身」写成一条可语义召回的 transition
    记录,回答"什么时候换的/之前是啥"。fact_key=None(永不参与 supersession,
    _find_current/facts 都看不到它),about_key=被变更的 key(/history 合并轴)。
    Best-effort:任何失败只记日志,绝不影响主写入(此服务是全队命根子)。"""
    try:
        o = (old_texts[0] if old_texts else "").strip().replace("\n", " ")[:120]
        n = (new_text or "").strip().replace("\n", " ")[:120]
        ttext = (f"[变更·{subject}.{slot}] 由「{o}」改为「{n}」"
                 f"({time.strftime('%Y-%m-%d')})")
        payload = {
            "text": ttext, "space": (space or "shared").lower(),
            "instance": instance, "machine": machine,
            "user_id": "", "session_id": "",
            "role": "transition", "kind": "transition", "ts": now,
            "ts_iso": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "schema_ver": SCHEMA_VER, "subject": subject, "slot": slot,
            "fact_key": None, "about_key": fact_key, "status": "transition",
            "valid_from": now, "valid_to": None, "tx_from": now,
            "retired_at": None, "retired_by": None, "supersedes": None,
            "transition_from": (old_ids[0] if old_ids else None),
            "transition_to": new_id, "extractor": "transition",
        }
        pid = _point_id(ttext, {"c": col, "k": fact_key, "t": now})
        vec = await _embed(ttext)
        await _qdrant("PUT", f"/collections/{col}/points?wait=true",
                      {"points": [{"id": pid, "vector": vec, "payload": payload}]})
        return pid
    except Exception as e:
        import logging as _lg
        _lg.getLogger("deepmemo").warning(
            "transition write failed (non-fatal): %s", e)
        return None


async def _write_relation_edge(col: str, new_id: str, old_id: str,
                               relation_type: str, new_text: str,
                               old_text: str, about_key: str,
                               now: float) -> Optional[str]:
    """v3.5 (MRMS arXiv:2607.04617 图关系仲裁):把 LLM 判出的每条 verdict
    (contradict/refine/duplicate/unrelated,四类全记)持久化成可查询的关系
    边旁路 point。status="relation" / relation_type=<verdict> / from_id=新点
    / to_id=旧点 / fact_key=None(不进 /facts、不参与 supersession,但可被
    语义召回)。Best-effort:任何失败只记日志,绝不影响主写入——与 v3.2
    transition 同语义。"""
    try:
        rt = (relation_type or "").lower().strip()
        if rt not in ("contradict", "refine", "duplicate", "unrelated"):
            return None
        n = (new_text or "").strip().replace("\n", " ")[:120]
        o = (old_text or "").strip().replace("\n", " ")[:120]
        rtext = f"[关系·{rt}] 新「{n}」→ 旧「{o}」"
        payload = {
            "text": rtext, "space": "relation",  # 旁路 space:不进 /facts(无 fact_key)
            "instance": "relation_edge", "machine": "v35",
            "user_id": "", "session_id": "",
            "role": "relation", "kind": "relation", "ts": now,
            "ts_iso": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "schema_ver": SCHEMA_VER,
            "subject": None, "slot": None,
            "fact_key": None,    # 不参与 supersession、不进 /facts
            "about_key": about_key,  # 关联轴(新点 fact_key 或新文本 hash)
            "status": "relation",
            "valid_from": now, "valid_to": None, "tx_from": now,
            "retired_at": None, "retired_by": None, "supersedes": None,
            "from_id": new_id, "to_id": old_id, "relation_type": rt,
            "extractor": "relation_edge",
        }
        # 边点 id 唯一:from+to+ts 决定;同一对 verdict 多次重试也幂等
        pid = _point_id(rtext, {"c": col, "f": new_id, "t": old_id, "ts": now})
        vec = await _embed(rtext)
        await _qdrant("PUT", f"/collections/{col}/points?wait=true",
                      {"points": [{"id": pid, "vector": vec, "payload": payload}]})
        _RELATION_STATE["written"] += 1
        return pid
    except Exception as e:
        _RELATION_STATE["fails"] += 1
        _RELATION_STATE["last_error"] = str(e)[:200]
        import logging as _lg
        _lg.getLogger("deepmemo").warning(
            "relation edge write failed (non-fatal): %s", e)
        return None


class StoreReq(BaseModel):
    text: str
    space: str = "shared"
    instance: str = "unknown"
    machine: str = "unknown"
    user_id: str = ""
    session_id: str = ""
    role: str = "interaction"
    kind: str = "turn"
    metadata: Dict[str, Any] = {}
    subject: str = ""           # NEW (optional): explicit structured key
    slot: str = ""              # NEW (optional)
    supersede: bool = True      # NEW: keyed facts retire prior current by default
    # v3.3 记账字段(治审计洞2"事实类无 verified/confidence"):
    verified: Optional[bool] = None   # None=未声明; curated 调用方显式 True
    confidence: str = ""              # 调用方自报置信(high/med/low/"")


class RecallReq(BaseModel):
    query: str
    space: str = "shared"
    limit: int = 6
    instance: Optional[str] = None
    user_id: Optional[str] = None
    include_retired: bool = False   # NEW: default hides retired
    include_relations: bool = False  # v3.13: 关系边(status=relation)审计旁路,默认不进召回池
    subject: Optional[str] = None   # NEW: optional targeted recall
    slot: Optional[str] = None
    # NEW v3.1 (AgenticSTS 2607.02255 分池配额召回): typed retrieval filters so the
    # client can run a dedicated low-volume lane (preference/handoff) that the
    # high-volume "turn" lane can never drown out.
    kinds: Optional[List[str]] = None   # filter by kind, match ANY
    roles: Optional[List[str]] = None   # filter by role, match ANY
    # NEW v3.2 (A-TMA 2607.01935 查询状态视图): filter by status, match ANY.
    # 显式给 statuses 时它接管全部状态可见性(include_retired 不再叠加隐藏)。
    statuses: Optional[List[str]] = None


@app.on_event("startup")
async def _startup():
    await _ensure_collection(BASE_COLLECTION)


@app.get("/health")
async def health(request: Request, space: str = "shared", deep: bool = False):
    if (space != "shared" or request.headers.get("x-mem-token")
            or request.headers.get("authorization")):
        space = _authz(request, space)
    col = _collection_for(space)
    # active embed probe so a dead backend is VISIBLE here, not just under traffic
    try:
        await _embed("健康探针")
        embed_ok, embed_err = True, ""
    except Exception as e:
        embed_ok, embed_err = False, type(e).__name__
    try:
        info = await _qdrant("GET", f"/collections/{col}")
        cnt = info.get("result", {}).get("points_count")
        # v3.10: 通用池点数(探不到不装死,置 None)
        common_cnt = None
        if HM_COMMON_RECALL:
            try:
                cinfo = await _qdrant(
                    "GET", f"/collections/{_collection_for(COMMON_SPACE)}")
                common_cnt = cinfo.get("result", {}).get("points_count")
            except Exception:
                common_cnt = None
        # v3.12: probe the exact strict JSON-schema path used by writes.  A
        # generic text completion is insufficient and can hide schema drift.
        conflict_llm_ok, conflict_llm_err = None, ""
        conflict_probe = {"fresh": False, "pending": False, "age_s": None,
                          "ttl_s": _CONFLICT_HEALTH_TTL_S}
        if CONFLICT_LLM:
            conflict_llm_ok, conflict_llm_err, conflict_probe = await _cached_conflict_health(deep)
        return {"ok": True, "space": space, "collection": col, "points": cnt,
                "vector_size": VECTOR_SIZE, "schema_ver": SCHEMA_VER,
                "conflict_llm": CONFLICT_LLM, "conflict_llm_url": CONFLICT_LLM_URL,
                "conflict_llm_ok": conflict_llm_ok,
                "conflict_llm_err": conflict_llm_err,
                "dedup": dict(_DEDUP_STATE), "dedup_on": DEDUP_ON, "dedup_min_cos": DEDUP_MIN_COS,
                "conflict_probe": conflict_probe,
                "conflict_fails": _CONFLICT_STATE["fails"],
                "conflict_judged_ok": _CONFLICT_STATE["ok"],
                "last_conflict_error": "redacted" if _CONFLICT_STATE["last_error"] else "",
                "last_conflict_raw": "",
                "diagnostics_redacted": True,
                "relations_written": _RELATION_STATE["written"],
                "relation_fails": _RELATION_STATE["fails"],
                "last_relation_error": "redacted" if _RELATION_STATE["last_error"] else "",
                "embed_ok": embed_ok, "embed_err": embed_err,
                # v3.9 token→space 绑定可观测面
                "auth": {"strict": _load_tokens()["strict"],
                         "tokens": len(_TOKENS_CACHE["map"]),
                         "denied": _AUTH_STATE["denied"],
                         "legacy_shared": _AUTH_STATE["legacy_shared"],
                         "forced_rebind": _AUTH_STATE["forced"],
                         "last_denied": _AUTH_STATE["last_denied"]},
                # v3.10 通用记忆池可观测面
                "common": {"enabled": HM_COMMON_RECALL,
                           "limit": HM_COMMON_LIMIT, "min": HM_COMMON_MIN,
                           "points": common_cnt,
                           "served": _COMMON_STATE["served"],
                           "fails": _COMMON_STATE["fails"],
                           "last_error": "redacted" if _COMMON_STATE["last_error"] else ""},
                # v3.11 rerank 影子层可观测面
                "rerank": {"mode": _RERANK_STATE["mode"],
                           "url": DEEPMEMO_RERANK_URL,
                           "topn": DEEPMEMO_RERANK_TOPN,
                           "timeout_s": DEEPMEMO_RERANK_TIMEOUT_S,
                           "calls": _RERANK_STATE["calls"],
                           "shadow_calls": _RERANK_STATE["shadow_calls"],
                           "on_calls": _RERANK_STATE["on_calls"],
                           "fails": _RERANK_STATE["fails"],
                           "degraded": _RERANK_STATE["degraded"],
                           "last_ms": _RERANK_STATE["last_ms"],
                           "avg_jaccard_top5": (
                               round(_RERANK_STATE["jaccard_top5_sum"]
                                     / _RERANK_STATE["jaccard_top5_n"], 4)
                               if _RERANK_STATE["jaccard_top5_n"] else None),
                           "last_error": "redacted" if _RERANK_STATE["last_error"] else ""}}
    except Exception as e:
        return {"ok": False, "error": type(e).__name__,
                "embed_ok": embed_ok, "embed_err": embed_err}


async def _llm_conflict_judge(new_text: str, neighbours: List[dict]) -> Optional[Dict[str, str]]:
    """Return {neighbour_id: verdict} verdict in
    {contradict,refine,duplicate,unrelated}.
    v3.3: judge failure returns None (≠ {} which means "judged, no conflict").
    Caller must treat None as JUDGE-UNAVAILABLE: store fail-open, but mark the
    point conflict_check="failed" and bump _CONFLICT_STATE so /health shows it.
    Prompt is lean on purpose: judge is llama.cpp Qwen3-4B with ctx=2048."""
    try:
        items = "\n".join(f"[{i}] {n['payload'].get('text','')[:200]}"
                          for i, n in enumerate(neighbours))
        prompt = (
            "/no_think\n"
            "你在做记忆冲突判定。给定一条【新事实】和若干【旧记忆】,对每条旧记忆"
            "只输出四类之一:contradict(新旧矛盾,新的取代旧的)、refine(新的细化/补充旧的,两者都留)、"
            "duplicate(几乎重复)、unrelated(无关)。\n"
            f"【新事实】{new_text[:300]}\n【旧记忆】\n{items}\n"
            '按服务端 JSON schema 返回 verdicts,不要解释。')
        async with httpx.AsyncClient(timeout=_CONFLICT_REQUEST_TIMEOUT_S) as c:
            r = await c.post(f"{CONFLICT_LLM_URL}/chat/completions", json={
                "model": CONFLICT_LLM_MODEL, "temperature": 0, "max_tokens": 256,
                "messages": [{"role": "user", "content": prompt}],
                "response_format": _conflict_response_format(len(neighbours)),
            })
            r.raise_for_status()
            txt = r.json()["choices"][0]["message"]["content"]
        try:
            structured = json.loads(txt)
        except json.JSONDecodeError as exc:
            raise ValueError(f"judge output is not JSON: {txt[:160]!r}") from exc
        parsed = _parse_strict_verdict_object(structured, len(neighbours))
        if parsed is None:
            raise ValueError(
                f"judge output violates strict verdict schema: {txt[:160]!r}"
            )
        out: Dict[str, str] = {neighbours[i]["id"]: v for i, v in parsed.items()}
        _CONFLICT_STATE["ok"] += 1
        _record_conflict_health(True, "")
        return out
    except Exception as e:
        _CONFLICT_STATE["fails"] += 1
        _CONFLICT_STATE["last_error"] = str(e)[:200]
        _CONFLICT_STATE["last_fail_ts"] = time.time()
        _record_conflict_health(False, type(e).__name__)
        # v3.6 取证:留住判定器原始输出,/health 可见,下次不用猜触发形态
        try:
            _CONFLICT_STATE["last_raw"] = txt[:200]
        except Exception:
            _CONFLICT_STATE["last_raw"] = "(no raw: fail before LLM reply)"
        return None


@app.post("/store")
async def store(req: StoreReq, request: Request):
    req.space = _authz(request, req.space)   # v3.9 服务端定 space,客户端自报仅参考
    col = _collection_for(req.space)
    await _ensure_collection(col)
    text = req.text.strip()
    if not text:
        raise HTTPException(400, "empty text")
    now = time.time()
    subject, slot, extractor = extract_key(text, req.metadata, req.subject,
                                           req.slot, req.role, req.kind)
    fact_key = f"{subject}::{slot}" if (subject and slot) else None
    if fact_key and not req.supersede:
        detail = ("fact_key requires supersede=true: keyed facts are singleton state; "
                  "to accumulate records omit subject/slot (unkeyed), or enable supersession")
        if HM_KEYED_NOSUPERSEDE == "reject":
            raise HTTPException(400, detail)
        import logging as _lg
        _lg.getLogger("deepmemo").warning("keyed no-supersede accepted in warn mode: %s", fact_key)
    status = "current" if fact_key else "episodic"

    payload = {
        "text": text, "space": (req.space or "shared").lower(),
        "instance": req.instance, "machine": req.machine,
        "user_id": req.user_id, "session_id": req.session_id,
        "role": req.role, "kind": req.kind, "ts": now,
        "ts_iso": time.strftime("%Y-%m-%dT%H:%M:%S"),
        # v3 bitemporal + key fields
        "schema_ver": SCHEMA_VER, "subject": subject, "slot": slot,
        "fact_key": fact_key, "status": status,
        "valid_from": now, "valid_to": None, "tx_from": now,
        "retired_at": None, "retired_by": None, "supersedes": None,
        "extractor": extractor,
        # v3.3 verified 记账:curated 来源(显式键/topic 键/调用方声明)= true;
        # raw turn 的 rule 提键 = false(在案可审计,supersession 行为不变——
        # v32 验证过确定性压制"压得很死",不因记账改行为)。
        "verified": (req.verified if req.verified is not None
                     else extractor in ("explicit", "explicit_subject", "topic")),
        "confidence": req.confidence or "",
        "conflict_check": None,   # v3.3: None=未触发 / "ok" / "failed"
    }
    # v3.8: metadata 不许遮蔽 schema 保留字段——历史上有调用方把 supersedes
    # 当语义词塞 metadata("supersedes": "weekly_report..."),污染引用完整性;
    # 若遮蔽 instance/session_id/role/ts 还会让 point_id 无法重算(memaudit I1
    # 假警)。撞名的降级为 x_<key> 保留信息,不静默丢。
    for _mk, _mv in (req.metadata or {}).items():
        if _mk in payload:
            payload["x_" + _mk] = _mv
        else:
            payload[_mk] = _mv
    pid = _point_id(text, {"c": col, "i": req.instance, "s": req.session_id,
                           "r": req.role, "t": now})
    try:
        vec = await _embed(text)
    except EmbeddingDown as e:
        # loud + drop; never store a garbage vector that pretends to be real
        raise HTTPException(503, f"embedding backend down, write refused: {e}")

    superseded: List[str] = []
    superseded_texts: List[str] = []   # v3.2: 旧值原文,供 transition 记录引用
    # --- A. deterministic keyed supersession ---
    if fact_key and req.supersede:
        for old in await _find_current(col, fact_key):
            if old["id"] == pid:
                continue
            await _retire(col, old, pid, now)
            superseded.append(old["id"])
            superseded_texts.append((old.get("payload") or {}).get("text", ""))
        if superseded:
            payload["supersedes"] = superseded[0]
    # --- C. write-time conflict check for unkeyed assertive turns -----------
    # v3.3: default ON (judge = local llama.cpp :18080). contradict AND
    # duplicate both retire the old point (duplicate keeps the newer copy —
    # "宁可错杀"去重,治隐性旧标准阴魂不散). Judge failure is None ≠ {}:
    # store proceeds (lifeline fail-open) but the point is MARKED and /health
    # exposes it (fail-visible, 治审计洞5"判定失败静默当无冲突").
    llm_action = None
    relation_ids: List[str] = []   # v3.5: relation edge ids from LLM judge
    # --- B2. v3.13 deterministic near-duplicate retire (零模型) --------------
    # 同 kind、未 keyed、余弦>=DEDUP_MIN_COS 或归一化文本相同 → 退休旧点(新点带新
    # 时间戳,旧点仍可 statuses=[retired] 查)。不判 contradict/refine:事实取代只走
    # fact_key(写入方声明 subject/slot / topic / _RULES 表)。写关系边留审计痕。
    dedup_hits: List[str] = []
    if (not fact_key) and DEDUP_ON and text:
        try:
            _dbody = {"vector": vec, "limit": DEDUP_TOPK, "with_payload": True,
                      "score_threshold": min(DEDUP_MIN_COS, 0.80),
                      "filter": {"must": [{"key": "kind", "match": {"value": (req.kind or "turn")}},
                                          {"is_empty": {"key": "fact_key"}}],
                                 "must_not": [{"key": "status", "match": {"value": "retired"}},
                                              {"key": "status", "match": {"value": "transition"}},
                                              {"key": "status", "match": {"value": "relation"}},
                                              {"key": "role", "match": {"value": "handoff"}}]}}
            _dr = await _qdrant("POST", f"/collections/{col}/points/search", _dbody)
            _ntext = _dedup_norm(text)
            for _h in _dr.get("result", []):
                if _h["id"] == pid:
                    continue
                _hp = _h.get("payload") or {}
                if float(_h.get("score") or 0.0) >= DEDUP_MIN_COS or _dedup_norm(_hp.get("text", "")) == _ntext:
                    await _retire(col, {"id": _h["id"], "payload": _hp}, pid, now)
                    dedup_hits.append(_h["id"])
                    superseded.append(_h["id"])
                    superseded_texts.append(_hp.get("text", ""))
                    _rid = await _write_relation_edge(
                        col, pid, _h["id"], "duplicate", text, _hp.get("text", ""),
                        "dedup::" + hashlib.sha256(text.encode()).hexdigest()[:12], now)
                    if _rid:
                        relation_ids.append(_rid)
            if dedup_hits:
                payload["conflict_check"] = "dedup"
                payload["supersedes"] = payload.get("supersedes") or dedup_hits[0]
                llm_action = f"dedup retired {len(dedup_hits)}"
                _DEDUP_STATE["retired"] += len(dedup_hits)
            _DEDUP_STATE["ok"] += 1
        except Exception as e:
            # 2026-09-16: 回归(regtest_*)用完即删临时 collection,在途请求会 404。
            # 那不是生产故障,若计入 /health 就会永久挂一条假 error 误导后来者排查。
            if "regtest" not in str(col):
                _DEDUP_STATE["fails"] += 1
                _DEDUP_STATE["last_error"] = str(e)[:200]
    if (not fact_key) and CONFLICT_LLM and (not dedup_hits) and HISIG.search(text):
        try:
            body = {"vector": vec, "limit": CONFLICT_TOPK, "with_payload": True,
                    "score_threshold": CONFLICT_MIN_COS,
                    # v3.8: relation 边/handoff 快照不进邻居池——memaudit 实锤
                    # 4 条 relation 边曾被判定器误判 duplicate 退休(它们是旁路
                    # 观测记录,不是可矛盾的事实);handoff 有自己的 keyed
                    # supersession,不该被语义判定越权退休。
                    "filter": {"must_not": [{"key": "status", "match": {"value": "retired"}},
                                            {"key": "status", "match": {"value": "transition"}},
                                            {"key": "status", "match": {"value": "relation"}},
                                            {"key": "role", "match": {"value": "handoff"}}]}}
            r = await _qdrant("POST", f"/collections/{col}/points/search", body)
            neigh = [h for h in r.get("result", []) if h["id"] != pid]
            if neigh:
                verdicts = await _llm_conflict_judge(text, neigh)
                if verdicts is None:
                    payload["conflict_check"] = "failed"   # judge down — visible, not silent
                else:
                    payload["conflict_check"] = "ok"
                    # v3.5 (MRMS arXiv:2607.04617):把全部四类 verdict 都落成
                    # 关系边旁路 point(不只是要 retire 的 contradict/duplicate)。
                    # refine/unrelated 共存也是图关系——历史型查询"X 跟谁 refine
                    # 过/曾被标 unrelated"以前会随写入时判断转瞬即逝,现在可查。
                    relation_ids: List[str] = []
                    for n in neigh:
                        v = verdicts.get(n["id"])
                        if v not in ("contradict", "refine", "duplicate", "unrelated"):
                            continue
                        ot = (n.get("payload") or {}).get("text", "")
                        ok_key = (n.get("payload") or {}).get("fact_key") or (
                            "auto::" + hashlib.sha256(text.encode()).hexdigest()[:12])
                        rid = await _write_relation_edge(
                            col, pid, n["id"], v, text, ot, ok_key, now)
                        if rid:
                            relation_ids.append(rid)
                    to_retire = [n for n in neigh
                                 if verdicts.get(n["id"]) in ("contradict", "duplicate")]
                    if to_retire:
                        # promote this turn to a synthetic keyed fact so future
                        # writes can supersede it too, and retire the losers.
                        syn = "auto::" + hashlib.sha256(text.encode()).hexdigest()[:12]
                        payload["subject"], payload["slot"] = "auto", syn.split("::")[1]
                        payload["fact_key"], payload["status"] = syn, "current"
                        payload["extractor"] = "llm"
                        payload["verified"] = True   # LLM 判定通过 = 已核路径
                        fact_key = syn
                        # v3.8: 同文重发/并发竞态可留下两条同 syn-key current
                        # (memaudit I2 首跑实锤 auto::14400106c195 双 current)。
                        # promote 前退休既有同 key current,保 keyed 唯一性不变量。
                        _done = {n["id"] for n in to_retire}
                        for old in await _find_current(col, syn):
                            if old["id"] in _done:
                                continue
                            await _retire(col, old, pid, now)
                            superseded.append(old["id"])
                            superseded_texts.append(
                                (old.get("payload") or {}).get("text", ""))
                        n_contra = sum(1 for n in to_retire
                                       if verdicts.get(n["id"]) == "contradict")
                        for n in to_retire:
                            await _retire(col, {"id": n["id"], "payload": n.get("payload", {})},
                                          pid, now)
                            superseded.append(n["id"])
                            superseded_texts.append((n.get("payload") or {}).get("text", ""))
                        payload["supersedes"] = superseded[0]
                        llm_action = (f"retired {n_contra} contradicted"
                                      f"+{len(to_retire) - n_contra} duplicated")
        except Exception as e:
            # infra error around the judge (qdrant search etc): still store,
            # but visibly marked — never silently pretend "no conflict".
            payload["conflict_check"] = "failed"
            _CONFLICT_STATE["fails"] += 1
            _CONFLICT_STATE["last_error"] = f"partC:{str(e)[:160]}"
            _CONFLICT_STATE["last_fail_ts"] = now

    await _qdrant("PUT", f"/collections/{col}/points?wait=true",
                  {"points": [{"id": pid, "vector": vec, "payload": payload}]})
    # --- D. v3.2 transition 一等公民:supersession 真的发生了才写变更记录 ---
    transition_id = None
    if superseded and fact_key:
        transition_id = await _write_transition(
            col, req.space, fact_key, payload.get("subject") or "",
            payload.get("slot") or "", superseded_texts, text, pid,
            superseded, req.instance, req.machine, now)
    return {"ok": True, "id": pid, "collection": col, "fact_key": fact_key,
            "status": payload["status"], "extractor": payload["extractor"],
            "superseded": superseded, "llm_action": llm_action,
            "transition_id": transition_id, "relation_ids": relation_ids}


@app.post("/recall")
async def recall(req: RecallReq, request: Request):
    req.space = _authz(request, req.space)   # v3.9
    col = _collection_for(req.space)
    await _ensure_collection(col)
    q = req.query.strip()
    if not q:
        return {"results": []}
    try:
        vec = await _embed(q)
    except EmbeddingDown as e:
        # honest empty, NEVER hash-matched garbage that looks like real memory
        return {"results": [], "degraded": True,
                "error": f"embedding backend down: {e}"}
    must = []
    must_not = []
    if req.user_id:
        must.append({"key": "user_id", "match": {"value": req.user_id}})
    if req.instance:
        must.append({"key": "instance", "match": {"value": req.instance}})
    if req.subject:
        must.append({"key": "subject", "match": {"value": _normalize_kv(req.subject)}})
    if req.slot:
        must.append({"key": "slot", "match": {"value": _normalize_kv(req.slot)}})
    if req.kinds:
        vals = [k for k in req.kinds if k]
        if vals:
            must.append({"key": "kind", "match": {"any": vals}})
    if req.roles:
        vals = [r for r in req.roles if r]
        if vals:
            must.append({"key": "role", "match": {"any": vals}})
    if req.statuses:
        # v3.2 状态视图:显式指定即全权接管(如 statuses=["transition"] 只看变更史,
        # 或 ["retired"] 只看被取代的旧值)。
        vals = [s for s in req.statuses if s]
        if vals:
            must.append({"key": "status", "match": {"any": vals}})
    elif not req.include_retired:
        # default: hide retired. (episodic + current + transition pass through.)
        must_not.append({"key": "status", "match": {"value": "retired"}})
    if not req.statuses and not req.include_relations:
        # v3.13: 934 条未验证 4B verdict 边曾原样混进召回池;审计边走 /relations 或显式取
        must_not.append({"key": "status", "match": {"value": "relation"}})
    # v3.12 候选池与返回数解耦。病根:过去检索 limit == 返回条数(调用方默认 8),
    # 而 rerank 只能在拿到的 hits 里重排 —— DEEPMEMO_RERANK_TOPN=50 是个物理上
    # 永远达不到的死配置,生产实际跑的是 top-8 口径。实测 qdrant limit 6→50
    # 只 +0.6ms(1.7→2.3ms),扩池是免费的。A/B:同一批 query,候选池 12→50 让
    # R@5 从 40.9% 涨到 63.6%,且【纯向量 baseline 在两个口径下都是 27.3%】
    # —— 扩池的收益 100% 由 rerank 兑现,没有 rerank 扩到 500 也是 27.3%。
    # off 模式 _pool == _want,检索体逐字节不变,零回归。
    # 2026-08-05 返回条数上限 30->60。扩候选池的另一半:只扩池不放返回等于没扩。
    # 实测 recall@30=59.1% / @50=68.2% / @80=72.7%,50 之后收益转平而 context 翻倍,封顶 60。
    _want = max(1, min(req.limit, 60))
    _pool = _want
    if DEEPMEMO_RERANK_MODE in ("shadow", "on"):
        _pool = max(_want, min(DEEPMEMO_RERANK_TOPN, 100))
    body: Dict[str, Any] = {"vector": vec, "limit": _pool,
                            "with_payload": True}
    flt: Dict[str, Any] = {}
    if must:
        flt["must"] = must
    if must_not:
        flt["must_not"] = must_not
    if flt:
        body["filter"] = flt
    r = await _qdrant("POST", f"/collections/{col}/points/search", body)
    out = []
    for hit in r.get("result", []):
        p = hit.get("payload", {})
        out.append({"id": hit.get("id"),
                    "score": hit.get("score"), "text": p.get("text", ""),
                    "role": p.get("role"), "instance": p.get("instance"),
                    "ts_iso": p.get("ts_iso"), "status": p.get("status"),
                    "fact_key": p.get("fact_key"), "payload": p})
    # ---- v3.11 rerank 影子层:向量召回拿到 top-N 之后,异步 POST 127.0.0.1:8023
    # 拿重排;shadow/on 模式下重排对比日志都写 ~/.deepmemo/logs/rerank_shadow.jsonl,
    # 但【只有 on 模式】才真正改 /recall 的结果顺序。off 模式整段跳过。
    # fail-open:无论哪一环挂掉,out 都不动,且日志里 status=degraded。
    out, _rr_applied = await _apply_rerank(q, out, DEEPMEMO_RERANK_MODE)
    # 扩池只为给 rerank 更多候选,返回给调用方的条数一条不多(下游零感知)
    if len(out) > _want:
        out = out[:_want]
    # ---- v3.10 通用记忆池旁路注入:纯语义召回才掺;任何故障绝不拖垮主召回 ----
    # regtest_* 空间豁免:回归测试沙箱必须确定性,不掺通用池。
    if (HM_COMMON_RECALL and req.space != COMMON_SPACE
            and not req.space.startswith("regtest")
            and not req.subject
            and not req.slot and not req.instance and not req.user_id
            and not req.statuses and not req.include_retired):
        try:
            ccol = _collection_for(COMMON_SPACE)
            await _ensure_collection(ccol)
            cmust: List[Dict[str, Any]] = []
            if req.kinds:
                cvals = [k for k in req.kinds if k]
                if cvals:
                    cmust.append({"key": "kind", "match": {"any": cvals}})
            cfilter: Dict[str, Any] = {"must_not": [
                {"key": "status",
                 "match": {"any": ["retired", "relation", "transition"]}}]}
            if cmust:
                cfilter["must"] = cmust
            cbody: Dict[str, Any] = {"vector": vec,
                                     "limit": max(1, HM_COMMON_LIMIT),
                                     "with_payload": True, "filter": cfilter}
            rc = await _qdrant("POST", f"/collections/{ccol}/points/search",
                               cbody)
            for hit in rc.get("result", []):
                sc = hit.get("score") or 0
                if sc < HM_COMMON_MIN:
                    continue
                p = hit.get("payload", {})
                out.append({"score": sc, "text": p.get("text", ""),
                            "role": p.get("role"), "instance": p.get("instance"),
                            "ts_iso": p.get("ts_iso"), "status": p.get("status"),
                            "fact_key": p.get("fact_key"), "common": True,
                            "payload": p})
                _COMMON_STATE["served"] += 1
            # v3.12 rerank 真生效(on 且成功)时【不得】按向量 score 全量重排:
            # _apply_rerank 只改列表顺序、不改 score 字段,这一行会把 rerank 的
            # 名次原样推翻 —— 而触发 common 注入的条件正是"纯语义召回",也就是
            # rerank 最该起作用的场景。common 条目没经过 rerank 打分,与 rerank
            # 名次不可比,rerank 生效时一律追加在末尾。
            if not _rr_applied:
                out.sort(key=lambda x: -(x.get("score") or 0))
        except Exception as e:
            _COMMON_STATE["fails"] += 1
            _COMMON_STATE["last_error"] = f"{type(e).__name__}: {e}"[:200]
    return {"results": out}


@app.get("/facts")
async def facts(request: Request, space: str = "shared", subject: str = "",
                slot: str = "", limit: int = 100):
    """Deterministic (no vector) listing of CURRENT keyed facts. Answers
    'what is X now'."""
    space = _authz(request, space)   # v3.9
    col = _collection_for(space)
    await _ensure_collection(col)
    must = [{"key": "status", "match": {"value": "current"}}]
    if subject:
        must.append({"key": "subject", "match": {"value": _normalize_kv(subject)}})
    if slot:
        must.append({"key": "slot", "match": {"value": _normalize_kv(slot)}})
    body = {"limit": max(1, min(limit, 500)), "with_payload": True,
            "with_vector": False, "filter": {"must": must}}
    r = await _qdrant("POST", f"/collections/{col}/points/scroll", body)
    out = [{"id": p["id"], "fact_key": p["payload"].get("fact_key"),
            "text": p["payload"].get("text", ""),
            "valid_from": p["payload"].get("valid_from"),
            "ts_iso": p["payload"].get("ts_iso")}
           for p in r.get("result", {}).get("points", [])]
    return {"space": space, "count": len(out), "facts": out}


@app.get("/history")
async def history(request: Request, space: str = "shared", subject: str = "",
                  slot: str = ""):
    """Full timeline (current + retired) for a (subject,slot). Answers
    'what was it before / why did it change'."""
    space = _authz(request, space)   # v3.9
    col = _collection_for(space)
    await _ensure_collection(col)
    if not subject or not slot:
        raise HTTPException(400, "subject and slot required")
    fk = f"{_normalize_kv(subject)}::{_normalize_kv(slot)}"
    pts = []

    async def scroll(field: str, limit: int):
        body = {"limit": limit, "with_payload": True, "with_vector": False,
                "filter": {"must": [{"key": field, "match": {"value": fk}}]}}
        while True:
            try:
                r = await _qdrant("POST", f"/collections/{col}/points/scroll", body)
            except Exception:
                # 旧库可能没有 about_key 索引。翻页失败则报错,避免返回不完整的历史。
                if field == "about_key" and "offset" not in body:
                    return
                raise
            page = r.get("result", {})
            pts.extend(page.get("points", []))
            offset = page.get("next_page_offset")
            if offset is None:
                return
            body["offset"] = offset

    # Qdrant 按点 ID 翻页,最新的事实也可能在后面的页。两路都读完再按时间排序。
    await scroll("fact_key", 200)
    await scroll("about_key", 100)
    pts.sort(key=lambda p: p["payload"].get("valid_from") or 0)
    out = [{"id": p["id"], "status": p["payload"].get("status"),
            "text": p["payload"].get("text", ""),
            "valid_from": p["payload"].get("valid_from"),
            "valid_to": p["payload"].get("valid_to"),
            "retired_at": p["payload"].get("retired_at"),
            "retired_by": p["payload"].get("retired_by"),
            "ts_iso": p["payload"].get("ts_iso")} for p in pts]
    return {"space": space, "fact_key": fk, "count": len(out), "timeline": out}


@app.get("/relations")
async def relations(request: Request, space: str = "shared", id: str = "",
                    limit: int = 100, relation_type: str = ""):
    """v3.5 (MRMS arXiv:2607.04617 图关系仲裁):列出某 point 参与的全部
    关系边,双向 — 它作为 from_id(写出去的 verdict)或 to_id(被仲裁的旧点)
    都要查到。/relations 不走向量召回,纯 payload filter(by from_id/to_id
    keyword index),确定性结果。"""
    space = _authz(request, space)   # v3.9
    if not id:
        raise HTTPException(400, "id (point id) required")
    col = _collection_for(space)
    await _ensure_collection(col)
    must = [
        {"key": "status", "match": {"value": "relation"}},
        {"should": [
            {"key": "from_id", "match": {"value": id}},
            {"key": "to_id", "match": {"value": id}},
        ]},
    ]
    if relation_type:
        rt = relation_type.lower().strip()
        if rt not in ("contradict", "refine", "duplicate", "unrelated"):
            raise HTTPException(
                400, f"relation_type 必须是 contradict/refine/duplicate/unrelated,"
                     f" got {relation_type!r}")
        must.append({"key": "relation_type", "match": {"value": rt}})
    body = {"limit": max(1, min(limit, 500)), "with_payload": True,
            "with_vector": False, "filter": {"must": must}}
    r = await _qdrant("POST", f"/collections/{col}/points/scroll", body)
    pts = r.get("result", {}).get("points", [])
    out = []
    for p in pts:
        pl = p.get("payload", {})
        # 标方向:这个点是被作为 from 还是 to 关联的
        direction = ("outgoing" if pl.get("from_id") == id
                     else "incoming" if pl.get("to_id") == id else "unknown")
        out.append({
            "id": p["id"],
            "from_id": pl.get("from_id"),
            "to_id": pl.get("to_id"),
            "relation_type": pl.get("relation_type"),
            "direction": direction,
            "text": pl.get("text", ""),
            "about_key": pl.get("about_key"),
            "ts_iso": pl.get("ts_iso"),
        })
    out.sort(key=lambda e: e.get("ts_iso") or "", reverse=True)
    return {"space": space, "point_id": id, "count": len(out), "relations": out}


# ---- 交接快照 handoff (v3.1, v3.4 分槽) -------------------------------------
# 论文借鉴 arXiv:2607.02329(47 个 fresh-context 会话靠磁盘结构化任务态交接,
# 阶段门禁强制对账):跨 bot 接手任务不该靠从 turn 流水里召回重建——那不可靠。
# 交接走显式结构化快照:subject="handoff", slot=<产线名>,直接复用 v3 keyed
# supersession(同产线新快照自动退休旧快照,/facts 永远只有最新一张)。
# 写入门禁 = done/next_gate 必须非空(强制交接者把"做到哪/下一道门"对清账,
# 不合格 400 拒收)。读走 GET /handoff?line=... 或语义召回(kind=handoff)。
#
# v3.4 (MHM 借鉴): 交接记忆分三槽,每次只写一槽,其余槽结构性写保护:
#   task        任务态快照(默认,=v3.1 行为,key=<line>,旧调用方零感知)
#   constraints 约束(append 合并,永不因换手快照被顺手抹掉)
#   lessons     教训(append 合并 + LRU 只留最近 N 条)
HANDOFF_SLOTS = ("task", "constraints", "lessons")
HANDOFF_LESSONS_KEEP = int(os.getenv("HM_HANDOFF_LESSONS_KEEP", "5"))


class HandoffReq(BaseModel):
    line: str                   # pipeline / task name (e.g. "batch-render", "sim-sweep")
    slot: str = "task"          # v3.4: task(默认)/constraints/lessons
    done: str = ""              # 做到哪(task 槽门禁必填)
    next_gate: str = ""         # 下一步/下一道门(task 槽门禁必填)
    blocked: str = ""           # 卡在哪(可空 = 无卡点)
    context: str = ""           # 关键路径/命令/参数,接手者免考古
    items: List[str] = []       # v3.4: constraints/lessons 槽要追加的条目
    replace: bool = False       # v3.4: true=整槽重写(显式逃生门),默认 append
    space: str = "shared"
    instance: str = "unknown"
    machine: str = "unknown"
    session_id: str = ""


@app.post("/handoff")
async def handoff(req: HandoffReq, request: Request):
    req.space = _authz(request, req.space)   # v3.9
    line = _normalize_kv(req.line)
    if not line:
        raise HTTPException(400, "handoff gate: line (产线名) required")
    hslot = (req.slot or "task").strip().lower()
    if hslot not in HANDOFF_SLOTS:
        raise HTTPException(400, f"handoff slot 必须是 {'/'.join(HANDOFF_SLOTS)}")

    if hslot == "task":
        # ---- 任务态快照:v3.1 原行为原键,旧调用方零感知 ----
        done, gate = (req.done or "").strip(), (req.next_gate or "").strip()
        if not done or not gate:
            raise HTTPException(
                400, "handoff gate: done(做到哪) and next_gate(下一道门) must be "
                     "non-empty — 结构化交接门禁,拒绝糊账")
        blocked = (req.blocked or "").strip()
        ctx = (req.context or "").strip()
        text = (f"[交接快照·{req.line}] 做到哪: {done} | "
                f"卡在哪: {blocked or '无'} | 下一道门: {gate}"
                + (f" | 上下文: {ctx}" if ctx else ""))
        sreq = StoreReq(
            text=text, space=req.space, instance=req.instance, machine=req.machine,
            session_id=req.session_id, role="handoff", kind="handoff",
            metadata={"line": req.line, "done": done, "blocked": blocked,
                      "next_gate": gate, "handoff_context": ctx,
                      "handoff_slot": "task"},
            subject="handoff", slot=line,
            verified=True, confidence="high")   # v3.3: 过了写入门禁 = curated
        return await store(sreq, request)

    # ---- constraints / lessons:append 合并,防"换手顺手抹掉"(v3.4/MHM)----
    items = [s.strip() for s in (req.items or []) if s and s.strip()]
    if not items:
        raise HTTPException(
            400, f"handoff gate: slot={hslot} 需要非空 items(要追加的条目列表)")
    col = _collection_for(req.space)
    await _ensure_collection(col)
    key_slot = f"{line}__{hslot}"
    old_items: List[str] = []
    if not req.replace:
        for old in await _find_current(col, f"handoff::{key_slot}"):
            prev = (old.get("payload") or {}).get("items")
            if isinstance(prev, list):
                old_items = [str(x) for x in prev]
            break
    merged: List[str] = list(old_items)
    for it in items:
        if it in merged:
            merged.remove(it)   # 重复条目移到队尾刷新新鲜度,不重复计
        merged.append(it)
    if hslot == "lessons" and len(merged) > HANDOFF_LESSONS_KEEP:
        merged = merged[-HANDOFF_LESSONS_KEEP:]   # LRU:只留最近 N 条
    tag = "交接约束" if hslot == "constraints" else "交接教训"
    text = f"[{tag}·{req.line}] " + " | ".join(
        f"{i + 1}. {it}" for i, it in enumerate(merged))
    sreq = StoreReq(
        text=text, space=req.space, instance=req.instance, machine=req.machine,
        session_id=req.session_id, role="handoff", kind="handoff",
        metadata={"line": req.line, "handoff_slot": hslot, "items": merged},
        subject="handoff", slot=key_slot,
        verified=True, confidence="high")
    return await store(sreq, request)


@app.get("/handoff")
async def get_handoff(request: Request, space: str = "shared", line: str = ""):
    """Current handoff state. line 缺省=列出所有产线全部槽;给了 line 返回该
    产线三槽合并视图:facts[0] 仍是任务态快照(旧读者零感知),另附
    task/constraints/lessons 结构化字段供新读者直取。"""
    space = _authz(request, space)   # v3.9(facts 内部会再过一次闸,幂等)
    if not line:
        return await facts(request, space=space, subject="handoff")
    ln = _normalize_kv(line) or ""
    task_f = await facts(request, space=space, subject="handoff", slot=ln)
    cons_f = await facts(request, space=space, subject="handoff",
                         slot=f"{ln}__constraints")
    less_f = await facts(request, space=space, subject="handoff",
                         slot=f"{ln}__lessons")
    merged = task_f["facts"] + cons_f["facts"] + less_f["facts"]
    return {"space": space, "line": line, "count": len(merged), "facts": merged,
            "task": task_f["facts"][0] if task_f["facts"] else None,
            "constraints": cons_f["facts"][0] if cons_f["facts"] else None,
            "lessons": less_f["facts"][0] if less_f["facts"] else None}


# ---- 用户画像(蒸馏式,常在注入) ----------------------------------------
import re as _re
PROFILE_DIR = os.path.expanduser(os.getenv("HM_PROFILE_DIR", "~/.deepmemo/profiles"))
os.makedirs(PROFILE_DIR, exist_ok=True)
def _profile_path(space):
    safe = _re.sub(r"[^a-z0-9_]+","_",(space or "shared").lower()).strip("_") or "shared"
    return os.path.join(PROFILE_DIR, f"profile_{safe}.md")

class ProfileReq(BaseModel):
    space: str = "shared"
    profile: str = ""

@app.get("/profile")
async def get_profile(request: Request, space: str = "shared"):
    space = _authz(request, space)   # v3.9:租户 token 的连接物理拿不到主池画像
    fp = _profile_path(space)
    txt = open(fp,encoding="utf-8").read() if os.path.exists(fp) else ""
    return {"space": space, "profile": txt}

@app.post("/profile")
async def set_profile(req: ProfileReq, request: Request):
    req.space = _authz(request, req.space)   # v3.9:画像写入同样锁池
    open(_profile_path(req.space),"w",encoding="utf-8").write(req.profile or "")
    return {"ok": True, "space": req.space, "len": len(req.profile or "")}
