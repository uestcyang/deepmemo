"""
deepmemory — host MemoryProvider backed by the shared `deepmemo` service.

Every agent instance - remote ones over an SSH tunnel, local ones direct -
feeds ONE isolated store, so a fleet of bots collectively gets better at
understanding the user over time, and the log doubles as a future fine-tune
dataset.

Design rules:
  * Never raise into the agent loop — every network call is guarded.
  * Never block the turn — writes go to a background daemon thread.
  * Context-only provider — exposes NO tools (get_tool_schemas -> []).

Config (env, per instance):
  DEEPMEMO_URL       base url of the mem service (client: http://127.0.0.1:18021,
                       host: http://127.0.0.1:8021). Default 127.0.0.1:8021.
  DEEPMEMO_INSTANCE  instance label, free-form (e.g. "default", "worker-2").
  DEEPMEMO_MACHINE   "client" or "host".
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import platform
import queue
import re
import threading
import time
import urllib.request
import urllib.error
import urllib.parse
from collections import OrderedDict
from typing import Any, Dict, List, Optional


# --- host integration seam ---------------------------------------------------
# This plugin was written against a host agent framework that exposes a
# `MemoryProvider` base class. Point the import at YOUR framework's equivalent.
# The base class only needs to tolerate being subclassed; every method this file
# relies on is defined below. The final fallback keeps the module importable
# standalone (useful for tests and for reading the code).
try:
    from agent.memory_provider import MemoryProvider  # your framework here
except Exception:  # pragma: no cover - standalone / different import path
    class MemoryProvider:  # minimal stand-in
        """No-op base class. Replace with your host framework's provider ABC."""
        pass

logger = logging.getLogger("deepmemory")

# NOTE: the host agent does NOT inject .env into os.environ, so we cannot rely on
# env vars for config. Derive everything from the host instead:
#   - machine: Darwin -> "client", else -> "host"
#   - url:     client hits an SSH tunnel (127.0.0.1:18021 -> host:8021);
#              host hits the service directly (127.0.0.1:8021).
# Env vars, if present, still win (handy for testing/overrides).
def _derive_machine() -> str:
    return os.getenv("DEEPMEMO_MACHINE") or (
        "client" if platform.system() == "Darwin" else "host")


def _derive_url(machine: str) -> str:
    env = os.getenv("DEEPMEMO_URL")
    if env:
        return env.rstrip("/")
    return "http://127.0.0.1:18021" if machine == "client" else "http://127.0.0.1:8021"


def _http_post(url: str, payload: dict, timeout: float,
               headers: Optional[dict] = None) -> Optional[dict]:
    data = json.dumps(payload).encode("utf-8")
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            return json.loads(body) if body else {}
    except Exception:
        return None


class DeepMemoryProvider(MemoryProvider):
    MAX_RECALL = 5
    RECALL_TIMEOUT = 2.5
    STORE_TIMEOUT = 6.0
    # 召回相关度门槛。embedding = Qwen3-Embedding-0.6B(1024维,text-only,CPU@:8011)。
    # 真实 cosine 尺度健康、动态范围大(实测:同主题~0.64、跨主题~0.33、纯无关~0.19),
    # 所以回归「绝对地板」即可 —— 旧那套「相对地板」(ABS_NOISE/REL_KEEP/WEAK_MAX≈0.05)
    # 是给塌成 0.03-0.07 的坏后端哈希噪声打的补丁,后端换掉后连根拔除。
    RECALL_MIN_SCORE = 0.30    # 绝对地板:低于此=噪声不展示(实测完全无关对≈0.19)
    RECALL_WEAK_MAX  = 0.42    # 本轮最强仍低于此=整轮匹配偏弱,仪表盘如实标注告警

    def __init__(self) -> None:
        self._machine = _derive_machine()
        self._url = _derive_url(self._machine)
        self._instance = os.getenv("DEEPMEMO_INSTANCE", "")  # set from profile in initialize()
        self._space = "shared"  # set from <agent_home>/.deepmemory_space in initialize()
        self._token = ""        # v3.9: <agent_home>/.deepmemory_token,服务端 token→space 物理绑定
        self._user_id = ""
        self._session_id = ""
        self._agent_context = "primary"
        self._q: "queue.Queue[Optional[tuple]]" = queue.Queue(maxsize=500)
        self._worker: Optional[threading.Thread] = None
        self._context_lock = threading.RLock()
        self._context = None
        self._generation = 0
        self._bound_identity = None
        self._disabled = False
        self._profile_request = 0
        self._hit_counts: Dict[bytes, int] = {}
        self._profile_cache: Optional[str] = None
        self._profile_ts: float = 0.0
        # v3.7 MILES(arXiv:2607.06974)选择头立项——三元组埋点状态(纯旁路)
        self._miles_path: str = ""
        self._miles_pending: "OrderedDict[str, dict]" = OrderedDict()
        self._miles_last_event: str = ""
        # v3.11 MemCon-B 召回 bandit(2026-07-16 用户拍板 B)
        self._memcon_path: str = ""
        self._memcon_state: Optional[dict] = None
        self._miles_last_arm: str = ""

    # -- identity ------------------------------------------------------------
    @property
    def name(self) -> str:
        return "deepmemory"

    def is_available(self) -> bool:
        # No network here — just need a URL configured.
        return bool(self._url) and not self._disabled

    def _hdrs(self) -> Optional[dict]:
        """v3.9: 每个请求都带本实例的 mem token(服务端据此锁池)。"""
        return {"X-Mem-Token": self._token} if self._token else None

    def _select_context(self, session_id: str = "", *, reset: bool = False) -> Optional[int]:
        """Once initialized, only initialize() can change the session binding."""
        if self._disabled:
            return None
        if session_id and session_id != self._session_id:
            if self._bound_identity is not None:
                return None
            self._session_id = session_id  # standalone provider without host initialization
        context = (self._session_id, self._user_id, self._space, self._instance,
                   self._agent_context, self._url, self._token)
        if reset or context != self._context:
            self._generation += 1
            self._context = context
            self._hit_counts.clear()
            self._profile_cache = None
            self._profile_ts = 0.0
            self._miles_pending.clear()
            self._miles_last_event = self._miles_last_arm = ""
            self._memcon_state = None
        return self._generation

    def initialize(self, session_id: str, **kwargs) -> None:
        with self._context_lock:
            if self._disabled:
                return
            home = os.path.realpath(kwargs.get("agent_home") or os.path.expanduser("~/.deepmemo"))
            instance = os.getenv("DEEPMEMO_INSTANCE") or kwargs.get("agent_identity") or "default"
            user = kwargs.get("user_id") or kwargs.get("user_id_alt") or ""
            space = self._marker(home, ".deepmemory_space") or "shared"
            token = self._marker(home, ".deepmemory_token")
            identity = (home, instance, user, space, token, self._url)
            if self._bound_identity is not None and identity != self._bound_identity:
                # Hooks without a SID cannot distinguish a late callback from a
                # new owner. Retire this provider and let the host make a new one.
                self._select_context(reset=True)
                self._disabled = True
                self._context = self._bound_identity = None
                self._user_id = self._session_id = self._space = self._token = ""
                self._miles_path = self._memcon_path = ""
                logger.warning("deepmemory identity changed; a new provider is required")
                return
            self._bound_identity = identity
            self._instance, self._user_id = instance, user
            self._session_id = session_id or ""
            self._agent_context = kwargs.get("agent_context", "primary")
            self._space, self._token = space, token
            self._select_context(reset=True)
            self._start_worker(home)

    @staticmethod
    def _marker(home: str, name: str) -> str:
        try:
            with open(os.path.join(home, name), "r", encoding="utf-8") as f:
                return f.read().strip()
        except (OSError, UnicodeError):
            return ""

    def _start_worker(self, hh: str) -> None:
        # v3.7 MILES 埋点 sink:<agent_home>/miles/<instance>.jsonl(append-only)。
        # 建不了目录就静默关闭埋点——绝不因遥测影响记忆主路。
        try:
            mdir = os.path.join(hh, "miles")
            os.makedirs(mdir, exist_ok=True)
            self._miles_path = os.path.join(mdir, f"{self._instance or 'unknown'}.jsonl")
            # v3.11 MemCon bandit 状态与埋点同目录(每实例独立学、独立持久化)
            self._memcon_path = os.path.join(
                mdir, f"bandit_{self._instance or 'unknown'}.json")
        except Exception:
            self._miles_path = ""
            self._memcon_path = ""
        logger.info("deepmemory activated: instance=%s machine=%s space=%s url=%s user=%s token=%s",
                    self._instance, self._machine, self._space, self._url,
                    self._user_id or "-", "yes" if self._token else "NO")
        if self._worker is None:
            self._worker = threading.Thread(target=self._run_worker,
                                            name="deepmemory-writer", daemon=True)
            self._worker.start()

    # -- background writer ---------------------------------------------------
    def _run_worker(self) -> None:
        while True:
            item = self._q.get()
            if item is None:
                self._q.task_done()
                break
            try:
                url, headers, payload = item
                _http_post(url, payload, self.STORE_TIMEOUT, headers=headers)
            except Exception:
                pass
            finally:
                self._q.task_done()

    # v3.3 噪音门禁(治审计洞1"sync_turn 啥都进"):只滤零信息 turn,保守白名单式。
    # 纯寒暄/语气词(≤6字全落在寒暄字符集)、媒体占位符、纯符号/emoji。
    # "同意/继续/重做"等短指令含集外实词 → 照常入库(授权/纠正有语义价值)。
    _NOISE_CHAT = re.compile(r"^[\s嗯哦噢喔哈嘿呵额呃啊呀哇哟哼好的了吧呢是哒~〜!!。.,,??…·]+$")
    _NOISE_PLACEHOLDER = re.compile(r"^\[?(图片|表情|文件|语音|视频|链接|贴纸|sticker|image)\]?$", re.I)
    _NOISE_SYMBOLS = re.compile(r"^[\W\s]+$")   # no word chars at all (pure emoji/punct)

    def _is_noise(self, text: str) -> bool:
        if len(text) <= 6 and self._NOISE_CHAT.match(text):
            return True
        if self._NOISE_PLACEHOLDER.match(text):
            return True
        if self._NOISE_SYMBOLS.match(text):
            return True
        return False

    def _enqueue(self, text: str, role: str, kind: str = "turn",
                 metadata: Optional[dict] = None,
                 extra: Optional[dict] = None) -> None:
        text = (text or "").strip()
        # skip empties / non-primary contexts (cron/flush would corrupt memory)
        if not text:
            return
        if self._is_noise(text):
            return
        if len(text) > 4000:
            text = text[:4000]
        with self._context_lock:
            if self._disabled or self._agent_context not in ("primary", ""):
                return
            payload = {
                "text": text, "space": self._space,
                "instance": self._instance, "machine": self._machine,
                "user_id": self._user_id, "session_id": self._session_id,
                "role": role, "kind": kind, "metadata": metadata or {},
            }
            if extra:
                payload.update(extra)
            # Freeze nested metadata before returning to a caller that may reuse
            # it. Invalid JSON fails closed for this write only.
            try:
                snapshot = json.loads(json.dumps(payload, allow_nan=False))
            except Exception:
                return
            # Some hosts attach the originating session only to note metadata.
            # Validate the frozen value so later mutations cannot change it.
            meta = snapshot.get("metadata")
            if not isinstance(meta, dict):
                return
            if "session_id" in meta and meta["session_id"] != self._session_id:
                return
            item = (f"{self._url}/store", self._hdrs(), snapshot)
        try:
            self._q.put_nowait(item)
        except queue.Full:
            pass

    # -- capture hooks -------------------------------------------------------
    def sync_turn(self, user_content: str, assistant_content: str, *,
                  session_id: str = "", messages: Optional[List[Dict[str, Any]]] = None) -> None:
        with self._context_lock:
            if self._select_context(session_id) is None:
                return
            self._miles_on_turn(user_content, assistant_content, messages=messages)
            self._enqueue(user_content, role="user", kind="turn")
            self._enqueue(assistant_content, role="assistant", kind="turn")

    def on_memory_write(self, action: str, target: str, content: str,
                        metadata: Optional[Dict[str, Any]] = None) -> None:
        if action in ("add", "replace"):
            # v3.3: 精选记忆是 bot 刻意保存的 = curated,verified 记账为 true
            self._enqueue(content, role=f"memory_{target}", kind="preference",
                          metadata=metadata,
                          extra={"verified": True, "confidence": "high"})

    def on_delegation(self, task: str, result: str, *, child_session_id: str = "", **kwargs) -> None:
        with self._context_lock:
            if self._select_context(kwargs.get("session_id")) is not None:
                self._enqueue(f"[委派] {task}\n[结果] {result}", role="delegation", kind="turn")

    # -- recall / injection --------------------------------------------------
    def prefetch(self, query: str, *, session_id: str = "") -> str:
        # Corrections can arrive through any writer. A query, including a miss,
        # can have a different answer on the very next turn.
        q = (query or "").strip()
        if not q:
            with self._context_lock:
                self._select_context(session_id)
            return ""
        return self._recall(q, session_id=session_id)

    # VISTA(2606.30005): 把记忆状态摊给模型看(类型/新鲜度/来源/相关度/可寻址),
    # 让它自己判 keep/trust/discount —— 不再黑箱塞一坨 text[:240]。
    _CORR_RX = re.compile(r"不对|不是这样|其实是|应该是|纠正|别这样|重做|搞错|误解|我要的是|我说的是|不该")

    @staticmethod
    def _fmt_age(ts_iso: str) -> str:
        """原始时间戳 → 人类可读新鲜度(让模型一眼看出记忆多旧)。"""
        try:
            dt = time.time() - time.mktime(time.strptime(ts_iso, "%Y-%m-%dT%H:%M:%S"))
        except Exception:
            return (ts_iso or "")[:10] or "?"
        if dt < 0:     return "时间在未来，待核对"
        if dt < 3600:  return "刚刚"
        if dt < 86400: return f"{int(dt // 3600)}小时前"
        d = dt / 86400.0
        if d < 2:  return "昨天"
        if d < 14: return f"{int(d)}天前"
        if d < 60: return f"{int(d // 7)}周前"
        return f"{int(d // 30)}月前"

    def _mem_type(self, p: dict, text: str) -> str:
        role = p.get("role") or ""
        kind = p.get("kind") or ""
        # 交接快照(结构化任务态,/handoff 写入)优先识别,别被纠正 regex 误吞
        if kind == "handoff" or role == "handoff" or p.get("subject") == "handoff":
            return "交接"
        # v3.2 (A-TMA 2607.01935): 槽位变更记录。放纠正 regex 之前——transition
        # 文本引用旧值原文,旧值若含"其实是/纠正"等词会被误吞成「纠正」。
        if kind == "transition" or role == "transition" or p.get("status") == "transition":
            return "变更"
        if self._CORR_RX.search(text or ""):
            return "纠正"
        if role.startswith("memory_") or role == "note" or kind == "preference":
            return "偏好"
        if role == "delegation":
            return "委派"
        if role == "assistant":
            return "我答过"
        if role == "user":
            return "他说过"
        return "记忆"

    _RECALL_GUIDANCE = (
        "current 仅表示库内未被取代，非实时核验。历史记录和画像可能过期。"
        "相似度是检索的余弦相似度，不是置信概率。重复命中不增加事实可信度。"
        "同一槽位的不同版本可能冲突。核对原始来源、时间和当前证据，不凭措辞、排序或时间自动判定哪条正确。"
        "无法核实时说明不确定。"
    )

    @staticmethod
    def _metadata(hit: dict) -> dict:
        # Older responses can carry status, source and time only inside payload.
        raw = hit.get("payload") or {}
        p = dict(raw)
        p.update({k: v for k, v in hit.items() if k != "payload" and v not in (None, "")})
        # A flattened "current" must not revive a historical payload, including
        # legacy change records whose only history marker is their role or kind.
        statuses = {row.get("status") for row in (hit, raw) if row.get("status")}
        kinds = {row.get(field) for row in (hit, raw) for field in ("kind", "role")}
        if "retired" in statuses or p.get("retired_at") or p.get("retired_by"):
            p["status"] = "retired"
        elif "transition" in statuses or "transition" in kinds:
            p["status"] = "transition"
        elif len(statuses) > 1 or ("current" in statuses and "relation" in kinds):
            p["status"] = "conflict"
        if not p.get("fact_key") and p.get("subject") and p.get("slot") and (
                p.get("status") not in ("transition", "relation")):
            p["fact_key"] = f"{p['subject']}::{p['slot']}"
        return p

    @staticmethod
    def _slot(p: dict) -> tuple:
        return ("common" if p.get("common") else p.get("space"), p.get("fact_key"))

    @classmethod
    def _record_key(cls, h: dict) -> tuple:
        p = cls._metadata(h)
        # Two lanes can return the same record at different scores. Preserve
        # independently sourced versions, including those with identical text.
        return (cls._slot(p), p.get("id"), p.get("text"), p.get("status"),
                p.get("ts_iso"), p.get("instance"), p.get("machine"),
                p.get("role"), p.get("kind"))

    @classmethod
    def _hit_id(cls, hit: dict) -> bytes:
        # Never retain the complete recalled text in the session counter.
        key = json.dumps(cls._record_key(hit), separators=(",", ":"))
        return hashlib.sha256(key.encode()).digest()

    def _eligible_hits(self, hits):
        seen, counts, pool = set(), {}, []
        for h in hits:
            try:
                score = h.get("score")
                if (type(score) not in (float, int) or not math.isfinite(score)
                        or not self.RECALL_MIN_SCORE <= score <= 1.000001):
                    continue
                if not isinstance(h.get("text"), str) or not h["text"].strip():
                    continue
                p = self._metadata(h)
                if any(p.get(k) is not None and not isinstance(p[k], str)
                       for k in ("role", "status", "ts_iso", "instance", "machine", "fact_key")):
                    continue
                key = self._record_key(h)
                if key in seen:
                    continue
                seen.add(key)
                slot = key[0]
                if slot[1]:
                    counts[slot] = counts.get(slot, 0) + 1
                pool.append((h, slot))
            except (TypeError, ValueError, AttributeError, OverflowError):
                # Fail closed for malformed records without losing valid peers.
                continue
        # Track conflicts before the display quota can hide another version.
        return [dict(h, _multiple=True) if counts.get(slot, 0) > 1 else h
                for h, slot in pool]

    def _format_recall(self, hits: List[Dict[str, Any]], dropped: int = 0) -> str:
        """Keep provenance and uncertainty visible even for the direct render path."""
        with self._context_lock:
            if self._select_context() is None:
                return ""
            return self._render_recall(hits, dropped)

    def _render_recall(self, hits, dropped):
        eligible = self._eligible_hits(hits)
        shown = eligible[:self.MAX_RECALL]
        if not shown:
            return ""
        lines = []
        for i, h in enumerate(shown, 1):
            p = self._metadata(h)
            text = h["text"].strip().replace("\n", " ")
            typ = self._mem_type(p, text)
            ts = p.get("ts_iso") or "时间未知"
            if p.get("ts_iso") and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d", ts):
                ts = f"{ts}（{self._fmt_age(ts)}）"
            src = p.get("instance") or "来源未知"
            if p.get("machine"):
                src = f"{src}@{p['machine']}"
            if p.get("common"):
                src = f"common/{src}"
            status = p.get("status") or "状态未知"
            label = {"current": "current（库内未被取代，非实时核验）",
                     "retired": "历史记录（retired，已退役）",
                     "conflict": "历史记录（状态冲突，待核对）",
                     "transition": "历史变更（transition）"}.get(status, f"历史记录（{status}）")
            if h.get("_multiple") and p.get("fact_key"):
                label += f" · ⚡同槽多版本（{p['fact_key']}，待核对）"
            key = self._hit_id(h)
            count = self._hit_counts.get(key, 0) + 1
            self._hit_counts[key] = count
            recur = f" · ↻本会话第{count}次" if count > 1 else ""
            cap = 500 if typ in ("纠正", "交接") else 300
            if len(text) > cap:
                text = f"{text[:cap-80]}…〖全文{len(text)}字，省略中段〗{text[-80:]}"
            lines.append(f"[M{i}] {typ} · {ts} · {src} · 相似度 {h['score']} · "
                         f"{label}{recur}\n     {text}")
        omitted = dropped + len(hits) - len(shown)
        if omitted:
            lines.append(f"另有 {omitted} 条未展示。")
        if max(h["score"] for h in shown) < self.RECALL_WEAK_MAX:
            lines.append("本轮匹配偏弱，仅供参考。")
        return "## 长期记忆\n" + self._RECALL_GUIDANCE + "\n" + "\n".join(lines)

    # AgenticSTS(arXiv:2607.02255)分池配额召回:旧单池 top-5 下,海量"他说过"
    # 会把分数略低但更该进来的 纠正/偏好/交接 挤出仪表盘(而那正是采信序的头部)。
    # 改双路并行:主路=语义 top-N 拉宽;专路=kind∈{preference,handoff} 低量池
    # (服务端 v3.1 kinds 过滤,量少的偏好/交接不再被 turn 海洋稀释)。
    # 合并按类型配额选席:纠正保底2 · 偏好保底1 · 交接保底1,余位按分数补满。
    # 所有条目仍必须过绝对地板 RECALL_MIN_SCORE——配额保"类型有席位",不保"低质硬上"。
    RECALL_MAIN_LIMIT = 12
    RECALL_QUOTAS = {"纠正": 2, "偏好": 1, "交接": 1}

    # ---- v3.11 MemCon-B 召回自适应 bandit(2026-07-16 用户拍板选 B,动生产召回逻辑) ----
    # 把手写 RECALL_QUOTAS 单点 → 5 个策略臂,Thompson Sampling 在线选臂;
    # reward = v3.7 MILES adoption 弱标签闭环(入选条目与本轮回复的 max 3-gram
    # overlap ≥ MEMCON_ADOPT_TH = 记忆真被引用),next_user_corrected 追加负反馈。
    # 硬约束(全臂):①纠正保底≥1——采信序头部永不裸奔 ②绝对地板/MAX_RECALL/仪表盘
    # 格式不动 ③bandit 层任何异常 → baseline 臂(=v3.7 手写配额,行为等价旧版)
    # ④env HM_MEMCON_BANDIT=0 一键整层回退 ⑤状态原子写,损坏自愈重置先验。
    MEMCON_ADOPT_TH = 0.30      # adoption reward 阈(对齐 aggregate.py 的 overlap≥0.30 口径)
    MEMCON_GAMMA = 0.99         # 非平稳折扣:每次正更新前全臂 α/β 衰减,旧证据慢慢淡出
    MEMCON_ARMS = [             # arm0 必须是 baseline(=手写配额),它同时是 fallback
        {"name": "baseline", "quotas": {"纠正": 2, "偏好": 1, "交接": 1}, "fill": "score"},
        {"name": "lean",     "quotas": {"纠正": 1, "偏好": 1, "交接": 1}, "fill": "score"},
        {"name": "rich",     "quotas": {"纠正": 2, "偏好": 2, "交接": 1}, "fill": "score"},
        {"name": "fresh",    "quotas": {"纠正": 2, "偏好": 1, "交接": 1}, "fill": "recency"},
        {"name": "sticky",   "quotas": {"纠正": 2, "偏好": 1, "交接": 1}, "fill": "nhit"},
    ]

    @staticmethod
    def _memcon_enabled() -> bool:
        return os.getenv("HM_MEMCON_BANDIT", "1") != "0"

    def _memcon_load(self) -> dict:
        """懒加载臂后验;文件缺失/损坏/结构不对 → 重置均匀先验(自愈,绝不 raise)。"""
        if self._memcon_state is not None:
            return self._memcon_state
        st = None
        try:
            with open(self._memcon_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            arms = raw.get("arms")
            if isinstance(arms, dict):
                st = {}
                for a in self.MEMCON_ARMS:
                    e = arms.get(a["name"]) or {}
                    st[a["name"]] = {
                        "a": max(0.01, float(e.get("a", 1.0))),
                        "b": max(0.01, float(e.get("b", 1.0))),
                        "pulls": int(e.get("pulls", 0)),
                        "wins": int(e.get("wins", 0)),
                    }
        except Exception:
            st = None
        if st is None:
            st = {a["name"]: {"a": 1.0, "b": 1.0, "pulls": 0, "wins": 0}
                  for a in self.MEMCON_ARMS}
        self._memcon_state = st
        return st

    def _memcon_save(self) -> None:
        """原子写(tmp+replace);失败静默——bandit 是增强层,绝不影响召回主路。"""
        if not self._memcon_path or self._memcon_state is None:
            return
        try:
            body = json.dumps({"v": 1, "arms": self._memcon_state,
                               "updated": time.strftime("%Y-%m-%dT%H:%M:%S")},
                              ensure_ascii=False, indent=1)
            tmp = self._memcon_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(body)
            os.replace(tmp, self._memcon_path)
        except Exception:
            pass

    def _memcon_pick(self) -> dict:
        """Thompson Sampling 选臂;关闭/异常一律 baseline(arm0)。"""
        try:
            if not self._memcon_enabled() or not self._memcon_path:
                return self.MEMCON_ARMS[0]
            import random
            st = self._memcon_load()
            best, best_v = self.MEMCON_ARMS[0], -1.0
            for a in self.MEMCON_ARMS:
                e = st[a["name"]]
                v = random.betavariate(e["a"], e["b"])
                if v > best_v:
                    best, best_v = a, v
            return best
        except Exception:
            return self.MEMCON_ARMS[0]

    def _memcon_update(self, arm_name: str, reward: bool,
                       punish_only: bool = False) -> None:
        """臂后验更新+持久化+埋点。punish_only=下一轮用户纠正的追加负反馈
        (不计 pull、不折扣,只 β+1)。任何异常静默。"""
        try:
            if not self._memcon_enabled() or not arm_name:
                return
            st = self._memcon_load()
            if arm_name not in st:
                return
            if punish_only:
                st[arm_name]["b"] += 1.0
            else:
                g = self.MEMCON_GAMMA
                for e in st.values():   # 折扣在先:全臂旧证据同步淡出
                    e["a"] = 1.0 + (e["a"] - 1.0) * g
                    e["b"] = 1.0 + (e["b"] - 1.0) * g
                e = st[arm_name]
                e["pulls"] += 1
                if reward:
                    e["a"] += 1.0
                    e["wins"] += 1
                else:
                    e["b"] += 1.0
            self._memcon_save()
            self._miles_emit({
                "type": "bandit", "arm": arm_name,
                "reward": (None if punish_only else bool(reward)),
                "punish": punish_only,
                "post": {k: {"a": round(v["a"], 3), "b": round(v["b"], 3),
                             "pulls": v["pulls"], "wins": v["wins"]}
                         for k, v in st.items()},
            })
        except Exception:
            pass

    # ---- v3.7/v3.12 MILES 埋点(2026-07-09 立项;2026-08-21 action shadow) ----
    # 记录 query→候选(全池,含地板下/落选=天然负例)→被采信(注入席位+回复重合弱标签),
    # 为「召回选择头」攒离线训练数据,攒够再训小头替换手写 RECALL_QUOTAS。
    # 设计红线:①append-only 纯旁路,绝不改召回行为/顺序 ②任何异常静默吞掉
    # ③assistant 回复原文不落盘(只落 overlap 分数+长度) ④候选文本截 120 字
    # ⑤v3.12 adoption_rubric + action_trace **只做 shadow**:绝不喂 MemCon-B。
    # action_trace 只落工具名/工具族/结果是否回到消息流,绝不落 args/result 正文。
    MILES_V = 2
    MILES_CAND_CAP = 120          # 候选文本入日志截断
    MILES_PENDING_MAX = 8         # 等待 adoption join 的召回事件窗口
    MILES_JOIN_TTL = 1800.0       # pending 超过 30min 不再 join(防陈旧错配)
    MILES_LOG_ROTATE = 50 * 1024 * 1024

    @staticmethod
    def _miles_fp(text: str) -> str:
        return hashlib.sha1((text or "").encode("utf-8", "ignore")).hexdigest()[:16]

    def _miles_emit(self, rec: dict) -> None:
        if not self._miles_path:
            return
        try:
            rec["v"] = self.MILES_V
            rec["ts"] = round(time.time(), 3)
            rec["iso"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            rec["instance"] = self._instance
            rec["machine"] = self._machine
            rec["space"] = self._space
            line = json.dumps(rec, ensure_ascii=False)
            try:
                if os.path.getsize(self._miles_path) > self.MILES_LOG_ROTATE:
                    os.replace(self._miles_path, self._miles_path + ".1")
            except OSError:
                pass
            with open(self._miles_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass

    @staticmethod
    def _miles_age_days(ts_iso: str) -> Optional[float]:
        try:
            return round((time.time() - time.mktime(
                time.strptime(ts_iso, "%Y-%m-%dT%H:%M:%S"))) / 86400.0, 2)
        except Exception:
            return None

    @staticmethod
    def _miles_adoption_rubric(hit: dict) -> Optional[dict]:
        """读取显式、窄化的 action rubric；不从记忆文本猜规则。

        service.py 会把 StoreReq.metadata 的非保留字段平铺进 payload，故未来
        curated memory 可携带 ``adoption_rubric``。这里只接受 v1 的单一工具族
        约束；任意畸形/超长值都按无 rubric 处理，遥测不能影响召回主路。
        """
        try:
            p = hit.get("payload") or {}
            raw = p.get("adoption_rubric") or hit.get("adoption_rubric")
            if not isinstance(raw, dict):
                return None
            family = str(raw.get("required_tool_family") or "").strip().lower()
            if not re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", family):
                return None
            return {"v": 1, "required_tool_family": family}
        except Exception:
            return None

    @staticmethod
    def _miles_tool_family(tool_name: str) -> str:
        """工具名→稳定粗粒度族；不看参数，避免把 shell 文本猜成网络动作。"""
        name = re.sub(r"[^a-z0-9]+", "_", (tool_name or "").lower()).strip("_")
        tokens = set(name.split("_"))
        if tokens & {"web", "browser", "firecrawl", "search", "fetch", "http",
                     "crawl", "scrape", "kimi"}:
            return "web"
        if tokens & {"ssh", "scp", "rsync", "remote"}:
            return "remote"
        if tokens & {"terminal", "shell", "bash", "exec", "command", "powershell"}:
            return "shell"
        if tokens & {"file", "filesystem", "read", "write", "patch", "glob", "grep",
                     "directory", "folder"}:
            return "filesystem"
        if tokens & {"image", "video", "audio", "media", "ffmpeg", "tts"}:
            return "media"
        if tokens & {"memory", "deepmem", "memo", "handoff"}:
            return "memory"
        if tokens & {"message", "send", "qq", "telegram", "discord", "email", "gmail"}:
            return "messaging"
        return "other"

    @classmethod
    def _miles_action_trace(cls, messages: Optional[List[Dict[str, Any]]]) -> tuple:
        """从**当前 turn**的原生 tool_calls/result 提取最小 action trace。

        返回 ``(available, trace)``。messages=None 必须与“看过但没有工具”区分，
        否则旧调用方会被错误打成不采信。只从最后一条 user 消息之后取证，避免
        把历史 turn 的工具调用冒充本轮动作。
        """
        if messages is None:
            return False, []
        try:
            current = list(messages)
            start = 0
            for i in range(len(current) - 1, -1, -1):
                if isinstance(current[i], dict) and current[i].get("role") == "user":
                    start = i + 1
                    break
            calls: "OrderedDict[str, dict]" = OrderedDict()
            anonymous = 0
            for msg in current[start:]:
                if not isinstance(msg, dict):
                    continue
                if msg.get("role") == "assistant":
                    for tc in msg.get("tool_calls") or []:
                        if not isinstance(tc, dict):
                            continue
                        fn = tc.get("function") or {}
                        name = str(fn.get("name") or tc.get("name") or "").strip()
                        if not name:
                            continue
                        cid = str(tc.get("id") or tc.get("call_id") or "").strip()
                        if not cid:
                            anonymous += 1
                            cid = f"anon-{anonymous}"
                        calls[cid] = {
                            "tool_name": name[:120],
                            "tool_family": cls._miles_tool_family(name),
                            "result_observed": False,
                        }
                elif msg.get("role") in ("tool", "function"):
                    cid = str(msg.get("tool_call_id") or msg.get("call_id") or "").strip()
                    if cid and cid in calls:
                        calls[cid]["result_observed"] = True
                    elif not cid:
                        name = str(msg.get("name") or "").strip()
                        if name:
                            # 旧 provider 可能没有 call id；按最近同名未完成调用配对。
                            for rec in reversed(list(calls.values())):
                                if rec["tool_name"] == name and not rec["result_observed"]:
                                    rec["result_observed"] = True
                                    break
            return True, list(calls.values())[:64]
        except Exception:
            return False, []

    @staticmethod
    def _miles_action_shadow(rubric: Optional[dict], trace_available: bool,
                             action_trace: list) -> Optional[dict]:
        if not rubric:
            return None
        required = rubric["required_tool_family"]
        if not trace_available:
            return {"adopted": None, "basis": "action_trace_unavailable",
                    "required_tool_family": required, "shadow_only": True}
        matching = [x for x in action_trace if x.get("tool_family") == required]
        completed = any(bool(x.get("result_observed")) for x in matching)
        if completed:
            basis = "required_action_completed"
        elif matching:
            basis = "required_action_called_without_result"
        else:
            basis = "required_action_missing"
        return {"adopted": completed, "basis": basis,
                "required_tool_family": required, "shadow_only": True}

    def _miles_log_recall(self, query: str, lanes_hits: Dict[str, list],
                          merged: list, dropped: int, arm: str = "") -> None:
        """一次召回 = 一条 recall 记录(全候选池特征 + 入选席位/名次 + v3.11 选中臂)。"""
        try:
            eid = self._miles_fp(f"{time.time():.6f}|{self._instance}|{query}")
            lane_of: Dict[str, str] = {}
            cand_seen: "OrderedDict[str, dict]" = OrderedDict()
            for lane in ("main", "curated"):
                for h in lanes_hits.get(lane) or []:
                    t = (h.get("text") or "").strip()
                    if not t:
                        continue
                    cid = self._hit_id(h).hex()[:16]
                    if cid in cand_seen:
                        lane_of[cid] = "both"
                        continue
                    lane_of[cid] = lane
                    p = self._metadata(h)
                    cand_seen[cid] = {
                        "id": cid,
                        "score": round(h.get("score") or 0, 4),
                        "kind": p.get("kind") or h.get("kind"),
                        "role": p.get("role") or h.get("role"),
                        "status": p.get("status"),
                        "typ": self._hit_type(h),
                        "age_d": self._miles_age_days(
                            h.get("ts_iso") or p.get("ts_iso") or ""),
                        "fk": bool(p.get("fact_key") or h.get("fact_key")),
                        "nhit": self._hit_counts.get(self._hit_id(h), 0),
                        "txt": t.replace("\n", " ")[:self.MILES_CAND_CAP],
                    }
                    rubric = self._miles_adoption_rubric(h)
                    if rubric:
                        cand_seen[cid]["adoption_rubric"] = rubric
            sel_texts: Dict[str, str] = {}
            sel_rubrics: Dict[str, dict] = {}
            for rank, h in enumerate(merged, 1):
                t = (h.get("text") or "").strip()
                cid = self._hit_id(h).hex()[:16]
                sel_texts[cid] = t[:1000]
                rubric = self._miles_adoption_rubric(h)
                if rubric:
                    sel_rubrics[cid] = rubric
                if cid in cand_seen:
                    cand_seen[cid]["sel"] = True
                    cand_seen[cid]["rank"] = rank
            cands = []
            for c in cand_seen.values():
                c["lane"] = lane_of.get(c["id"], "?")
                c.setdefault("sel", False)
                cands.append(c)
            self._miles_emit({
                "type": "recall", "event": eid, "session": self._session_id,
                "query": (query or "")[:400], "qlen": len(query or ""),
                "n_main": len(lanes_hits.get("main") or []),
                "n_curated": len(lanes_hits.get("curated") or []),
                "n_sel": len(sel_texts), "dropped": dropped,
                "floor": self.RECALL_MIN_SCORE, "arm": arm, "cands": cands,
            })
            # pending:等本轮回复完成(sync_turn)接上「回复重合」弱标签
            self._miles_pending[self._miles_fp(query)] = {
                "event": eid, "texts": sel_texts, "rubrics": sel_rubrics,
                "t": time.time(), "arm": arm}
            while len(self._miles_pending) > self.MILES_PENDING_MAX:
                self._miles_pending.popitem(last=False)
        except Exception:
            pass

    @staticmethod
    def _miles_overlap(cand: str, reply: str) -> float:
        """候选记忆与实际回复的 3-gram 包含率(0~1)。只落原始分,
        「采信」阈值离线再定——采集端不武断打标。"""
        try:
            a = re.sub(r"\s+", "", (cand or ""))[:1000].lower()
            b = re.sub(r"\s+", "", (reply or ""))[:6000].lower()
            if len(a) < 3 or len(b) < 3:
                return 0.0
            grams = {a[i:i + 3] for i in range(len(a) - 2)}
            if not grams:
                return 0.0
            bg = {b[i:i + 3] for i in range(len(b) - 2)}
            return round(len(grams & bg) / len(grams), 4)
        except Exception:
            return 0.0

    def _miles_on_turn(self, user_content: str, assistant_content: str, *,
                       messages: Optional[List[Dict[str, Any]]] = None) -> None:
        """sync_turn 旁路:①上一事件的「下轮被用户纠正」负反馈
        ②本轮 recall 事件的 adoption 弱标签(exact join 优先,latest 兜底)。"""
        try:
            if self._miles_last_event and self._CORR_RX.search(user_content or ""):
                self._miles_emit({"type": "feedback",
                                  "event": self._miles_last_event,
                                  "next_user_corrected": True})
                # v3.11:被用户纠正 = 上一轮所选臂追加负反馈(只罚 β,不计 pull)
                self._memcon_update(self._miles_last_arm, False, punish_only=True)
            ent = self._miles_pending.pop(self._miles_fp(user_content or ""), None)
            how = "exact"
            if ent is None and self._miles_pending:
                _, ent = self._miles_pending.popitem(last=True)
                how = "latest"
            if not ent or (time.time() - (ent.get("t") or 0)) > self.MILES_JOIN_TTL:
                return
            trace_available, action_trace = self._miles_action_trace(messages)
            labels = []
            for cid, txt in (ent.get("texts") or {}).items():
                label = {"id": cid,
                         "overlap": self._miles_overlap(txt, assistant_content or "")}
                shadow = self._miles_action_shadow(
                    (ent.get("rubrics") or {}).get(cid), trace_available, action_trace)
                if shadow:
                    label["action_grounded_shadow"] = shadow
                labels.append(label)
            self._miles_emit({"type": "adoption", "event": ent["event"],
                              "join": how, "reply_len": len(assistant_content or ""),
                              "labels": labels,
                              "action_trace_available": trace_available,
                              "action_trace": action_trace,
                              "action_trace_scope": "current_turn_after_last_user",
                              "action_grounded_shadow_only": True})
            self._miles_last_event = ent["event"]
            self._miles_last_arm = ent.get("arm") or ""
            # v3.11 MemCon-B 闭环:入选记忆真被回复引用(max overlap 过阈)= reward
            if labels:
                hit = max(x["overlap"] for x in labels) >= self.MEMCON_ADOPT_TH
                self._memcon_update(self._miles_last_arm, hit)
        except Exception:
            pass

    def _recall(self, query: str, *, session_id: str = "") -> str:
        with self._context_lock:
            generation = self._select_context(session_id)
            if generation is None:
                return ""
            space, url, headers = self._space, self._url, self._hdrs()
        lanes = {
            "main": {"query": query, "limit": self.RECALL_MAIN_LIMIT,
                     "space": space},
            "curated": {"query": query, "limit": 4, "space": space,
                        "kinds": ["preference", "handoff"]},
        }
        hits: Dict[str, list] = {}

        def _fetch(tag: str, payload: dict) -> None:
            r = _http_post(f"{url}/recall", payload, self.RECALL_TIMEOUT, headers=headers)
            if isinstance(r, dict) and isinstance(r.get("results"), list):
                hits[tag] = r["results"]

        threads = [threading.Thread(target=_fetch, args=(t, p), daemon=True)
                   for t, p in lanes.items()]
        for t in threads:
            t.start()
        for t in threads:
            t.join(self.RECALL_TIMEOUT + 0.5)
        with self._context_lock:
            if generation != self._select_context():
                return ""
            return self._finish_recall(query, hits)

    def _finish_recall(self, query: str, hits: dict) -> str:
        arm = self._memcon_pick()
        merged, dropped = self._quota_merge(hits.get("main") or [],
                                            hits.get("curated") or [], arm)
        self._miles_log_recall(query, hits, merged, dropped,
                               arm=arm.get("name", ""))  # v3.7 旁路,内部全吞异常
        if not merged:
            return ""
        return self._format_recall(merged, dropped=dropped)

    def _hit_type(self, h: dict) -> str:
        return self._mem_type(self._metadata(h), (h.get("text") or "").strip().replace("\n", " "))

    def _quota_merge(self, main: list, curated: list, arm: Optional[dict] = None):
        """双池合并(去重+过地板)→ 类型配额选席 → 按分数降序。返回 (选中, 落选数)。
        v3.11:配额/余位排序键由 MemCon 臂给(缺省=arm0 baseline,行为等价 v3.7);
        地板、MAX_RECALL、保底逻辑、输出按分数降序展示——全部不动。"""
        if not isinstance(arm, dict):
            arm = self.MEMCON_ARMS[0]
        pool = self._eligible_hits(main + curated)
        pool.sort(key=lambda x: -(x.get("score") or 0))
        quotas = dict(arm.get("quotas") or self.RECALL_QUOTAS)
        picked, rest = [], []
        for h in pool:  # 按分数扫:各类型的保底席先被该类型最强者占走
            ty = self._hit_type(h)
            if quotas.get(ty, 0) > 0 and len(picked) < self.MAX_RECALL:
                quotas[ty] -= 1
                picked.append(h)
            else:
                rest.append(h)
        fill = arm.get("fill") or "score"
        if fill == "recency":       # 余位偏新:同龄再比分数
            def _age_key(h):
                d = self._miles_age_days(h.get("ts_iso")
                                         or (h.get("payload") or {}).get("ts_iso") or "")
                return (d if d is not None else 1e9, -(h.get("score") or 0))
            rest.sort(key=_age_key)
        elif fill == "nhit":        # Retrieval policy only. Repetition cannot verify a claim.
            rest.sort(key=lambda h: (-self._hit_counts.get(self._hit_id(h), 0),
                                     -(h.get("score") or 0)))
        for h in rest:  # 余位按臂的排序键补满(score 臂=旧行为,零回归)
            if len(picked) >= self.MAX_RECALL:
                break
            picked.append(h)
        picked.sort(key=lambda x: -(x.get("score") or 0))
        return picked, max(0, len(pool) - len(picked))

    # -- distilled user profile (always-on injection) ------------------------
    def _fetch_profile(self) -> str:
        with self._context_lock:
            generation = self._select_context()
            if generation is None:
                return ""
            if self._profile_cache is not None and time.monotonic() - self._profile_ts < 60:
                return self._profile_cache
            self._profile_request += 1
            request_id = self._profile_request
            url = f"{self._url}/profile?space={urllib.parse.quote(self._space)}"
            headers = self._hdrs() or {}
        try:
            preq = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(preq, timeout=2.5) as r:
                body = r.read()
            block = ((json.loads(body).get("profile") if body else "") or "").strip()
        except Exception:
            # Expired profile data must not acquire a fresh TTL on failure.
            return ""
        with self._context_lock:
            if generation != self._select_context() or request_id != self._profile_request:
                return ""
            self._profile_cache = block
            self._profile_ts = time.monotonic()
            return block

    def system_prompt_block(self) -> str:
        with self._context_lock:
            generation = self._select_context()
            if generation is None:
                return ""
        parts = [
            "## 长期记忆（deepmemory）\n" + self._RECALL_GUIDANCE
            + "变更记录只描述历史变化。没有召回结果不代表从未发生。"
              "交接时按原授权读取 /handoff 的任务快照，核对实际进度和在途任务。"
              "写入快照时沿用原接口和身份，保留 done、next_gate 及已知卡点。"
        ]
        prof = self._fetch_profile()
        if prof:
            parts.append("## 历史画像（蒸馏摘要，可能过期）\n" + prof)
        with self._context_lock:
            return "\n\n".join(parts) if generation == self._select_context() else ""

    # -- agentic tools (deliberate search / save) ----------------------------
    def get_tool_schemas(self) -> List[Dict[str, Any]]:
        return []  # SDK-brain 不走宿主工具,已清空
    def handle_tool_call(self, tool_name: str, args: Dict[str, Any], **kwargs) -> str:
        """Legacy direct calls share the same binding. No tool is advertised."""
        mismatch = '{"error": "memory context mismatch"}'
        try:
            with self._context_lock:
                sid, arg_sid = kwargs.get("session_id"), args.get("session_id")
                if sid and arg_sid and sid != arg_sid:
                    return mismatch
                generation = self._select_context(sid or arg_sid)
                if generation is None:
                    return mismatch
                url, headers = self._url, self._hdrs()
                payload = {"space": self._space}
                if tool_name == "deepmem_search":
                    q = (args.get("query") or "").strip()
                    if not q:
                        return '{"error": "query is required"}'
                    payload.update(query=q, limit=max(1, min(int(args.get("limit") or 8), 20)))
                    endpoint, timeout = "/recall", self.RECALL_TIMEOUT
                elif tool_name == "deepmem_note":
                    content = (args.get("content") or "").strip()
                    if not content:
                        return '{"error": "content is required"}'
                    tag = (args.get("tag") or "note").strip()
                    payload.update(text=content, instance=self._instance, machine=self._machine,
                                   user_id=self._user_id, session_id=self._session_id,
                                   role="note", kind="preference",
                                   metadata={"tag": tag, "source": "deepmem_note"})
                    endpoint, timeout = "/store", self.STORE_TIMEOUT
                else:
                    return '{"error": "unknown tool"}'
            result = _http_post(url + endpoint, payload, timeout, headers=headers) or {}
            with self._context_lock:
                if generation != self._select_context():
                    # An in-flight store may already have completed. Do not retry.
                    return mismatch
                if tool_name == "deepmem_note":
                    return json.dumps({"saved": bool(result.get("ok")), "content": content,
                                       "tag": tag}, ensure_ascii=False)
                hits = []
                for h in self._eligible_hits(result.get("results") or []):
                    p = self._metadata(h)
                    hits.append({"text": h["text"][:400], "role": p.get("role"),
                                 "when": p.get("ts_iso"), "instance": p.get("instance"),
                                 "machine": p.get("machine"), "status": p.get("status"),
                                 "fact_key": p.get("fact_key"), "score": h["score"],
                                 "multiple_versions": bool(h.get("_multiple"))})
                return json.dumps({"query": q, "count": len(hits), "results": hits,
                                   "guidance": self._RECALL_GUIDANCE}, ensure_ascii=False)
        except Exception:
            return '{"error": "memory request failed"}'

    def shutdown(self) -> None:
        try:
            self._q.put_nowait(None)
        except Exception:
            pass


# The host agent loader looks for a MemoryProvider subclass in this module.
PROVIDER_CLASS = DeepMemoryProvider
