#!/usr/bin/env python3
"""
Qwen3-Embedding-0.6B embedding server — OpenAI-compatible /v1/embeddings on :8011.

v2 (2026-08-05):GPU 化 + 显存让位。原版 device 硬编码 "cpu"。

WHY v2 —— 实测根因(不是推测):
  deepmemo /recall 一天 13 次探针里 2 次撞 10.23s / 11.84s(阈值 3.0s),其余 0.10~0.89s。
  尖峰时刻 host load15 = 33~38(24 核,1.5 倍过载),正常轮 load15 = 17。
  CPU 版 embedding 正常 37~66ms,但**方差不可控**——同机其它 CPU 密集任务一抢核,
  记忆主路就被拖到 10 秒级。GPU 版实测 p50=9.5ms **p90=9.6ms max=9.6ms**(20 次),
  方差近乎为零。换 GPU 买的不是均值,是**抗抢占的尾延迟**。

WHY fp16 而不是 fp32(实测,不是省事):
  fp32: 单条 8.4ms / batch32 32.1ms / nvidia-smi 3050 MiB
  fp16: 单条 9.5ms / batch32 20.9ms / nvidia-smi **1832 MiB**
  → 显存省 40%,batch 反而更快,单条慢 1.1ms(可忽略)。fp16 数值健康:自相似 1.0000、
    跨主题 0.2158,与 fp32 尺度一致 → 插件的 0.30 地板 / 0.42 弱轮线**不用重定**。

显存纪律(rerank 那次的教训全部焊在这里):
  1. 自报显存一律取 **nvidia-smi 观测值**,不用 torch.memory_allocated()
     (rerank 曾自报 1136 MiB 而实际 11724 MiB,差 10.3 倍 —— 自报 vs 观测,同一个老病)
  2. 让位:别人要卡时(free < YIELD)主动 .to("cpu") + empty_cache(),**服务不中断**
  3. 回收滞回:RECLAIM(8192) > YIELD(4096) + 自身占用(~1832),且需连续 3 次确认
     —— rerank v1 就是只看启动阈值不看让位线,让位后下一个请求又把卡抢回来,来回振荡
  4. fail-safe:CUDA 任何异常 → 立刻降级 CPU 并继续服务。
     **记忆主路绝不能因为显存问题而挂**,慢 100 倍也好过 embed_ok=false。

运行环境(与同机其它产线环境隔离):
  python = python3 (torch 2.8.0+cu128, ST 5.6.0)
  fastapi/uvicorn 走 PYTHONPATH=~/.deepmemo/embedding/_gpu_deps(pip --target,零污染 conda env)

Contract(与 v1 完全一致,service.py:_embed 零改动):
  POST /v1/embeddings  {"model": <any>, "input": <str|list[str]>}
  -> {"object":"list","data":[{"object":"embedding","index":i,"embedding":[...1024]}],...}
"""
import os, time, logging, threading, subprocess

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("emb-0.6b-v2")

MODEL_ID = os.getenv("EMB_MODEL", "Qwen/Qwen3-Embedding-0.6B")
DIM = int(os.getenv("EMB_DIM", "1024"))
MAXCH = int(os.getenv("EMB_MAXCH", "2000"))

# device 策略:auto(默认) / cuda(强制,失败仍回落 CPU) / cpu(强制,等价 v1)
DEVICE_MODE = os.getenv("EMB_DEVICE", "auto").lower()
USE_FP16 = os.getenv("EMB_FP16", "1") == "1"
# 显存水位(MiB)。YIELD:低于此值主动让卡;RECLAIM:高于此值且连续 N 次才回 GPU。
YIELD_MIB = int(os.getenv("EMB_YIELD_MIB", "4096"))
RECLAIM_MIB = int(os.getenv("EMB_RECLAIM_MIB", "8192"))
RECLAIM_STREAK = int(os.getenv("EMB_RECLAIM_STREAK", "3"))
GUARD_INTERVAL_S = int(os.getenv("EMB_GUARD_INTERVAL_S", "30"))
# 启动时至少要有这么多空闲显存才敢上 GPU
BOOT_MIN_FREE_MIB = int(os.getenv("EMB_BOOT_MIN_FREE_MIB", "6144"))


def nvsmi_free_mib():
    """GPU 空闲显存(MiB)。任何异常返回 None(= 判定不了,一律按保守处理)。"""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.total,memory.used", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=8)
        if out.returncode != 0:
            return None
        total, used = [int(x.strip()) for x in out.stdout.strip().splitlines()[0].split(",")]
        return total - used
    except Exception:
        return None


def nvsmi_self_mib():
    """本进程在 nvidia-smi 里的真实占用(MiB)——观测值,不是 torch 自报。"""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid,used_memory", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=8)
        mypid = str(os.getpid())
        for line in out.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 2 and parts[0] == mypid:
                return int(parts[1])
        return 0
    except Exception:
        return None


# ---------------------------------------------------------------- model 装载
import torch  # noqa: E402
from sentence_transformers import SentenceTransformer  # noqa: E402

_lock = threading.RLock()          # 保护 encode 与 device 切换互斥
_state = {
    "device": "cpu",
    "yields": 0,            # 让位次数
    "reclaims": 0,          # 回收次数
    "cuda_errors": 0,       # CUDA 异常降级次数
    "last_event": "",
    "boot_reason": "",
}


def _pick_boot_device():
    if DEVICE_MODE == "cpu":
        return "cpu", "EMB_DEVICE=cpu(强制)"
    if not torch.cuda.is_available():
        return "cpu", "torch.cuda 不可用"
    free = nvsmi_free_mib()
    if DEVICE_MODE == "cuda":
        return "cuda", f"EMB_DEVICE=cuda(强制),free={free}"
    if free is None:
        return "cpu", "nvidia-smi 读不到水位,保守走 CPU"
    if free < BOOT_MIN_FREE_MIB:
        return "cpu", f"启动时空闲 {free}MiB < {BOOT_MIN_FREE_MIB}MiB,不抢卡"
    return "cuda", f"启动时空闲 {free}MiB >= {BOOT_MIN_FREE_MIB}MiB"


_boot_dev, _boot_reason = _pick_boot_device()
_state["boot_reason"] = _boot_reason
log.info("loading %s on %s (%s) fp16=%s ...", MODEL_ID, _boot_dev, _boot_reason, USE_FP16)
_t0 = time.time()
_kw = {"model_kwargs": {"torch_dtype": torch.float16}} if (USE_FP16 and _boot_dev == "cuda") else {}
try:
    model = SentenceTransformer(MODEL_ID, device=_boot_dev, **_kw)
    _state["device"] = _boot_dev
except Exception as e:  # GPU 装载失败绝不让服务起不来
    log.error("load on %s FAILED (%s) -> 回落 CPU", _boot_dev, e)
    model = SentenceTransformer(MODEL_ID, device="cpu")
    _state["device"] = "cpu"
    _state["boot_reason"] = f"{_boot_reason}; 但 GPU 装载失败已回落: {e}"

_real_dim = model.get_sentence_embedding_dimension()
model.encode(["warmup"], normalize_embeddings=True)
log.info("loaded in %.1fs dim=%d device=%s nvsmi_self=%sMiB",
         time.time() - _t0, _real_dim, _state["device"], nvsmi_self_mib())


def _to_device(dev, why):
    """线程安全地搬模型。失败不抛,只记事件。"""
    with _lock:
        if _state["device"] == dev:
            return False
        try:
            if dev == "cpu":
                model.to("cpu")
                _state["device"] = "cpu"
                torch.cuda.empty_cache()
                _state["yields"] += 1
            else:
                if USE_FP16:
                    model.half()
                model.to("cuda")
                _state["device"] = "cuda"
                model.encode(["warmup"], normalize_embeddings=True)
                _state["reclaims"] += 1
            _state["last_event"] = f"{time.strftime('%H:%M:%S')} -> {dev} ({why})"
            log.info("device -> %s (%s) nvsmi_self=%sMiB", dev, why, nvsmi_self_mib())
            return True
        except Exception as e:
            log.error("切换到 %s 失败: %s", dev, e)
            _state["last_event"] = f"{time.strftime('%H:%M:%S')} 切换 {dev} 失败: {e}"
            try:
                model.to("cpu")
                _state["device"] = "cpu"
                torch.cuda.empty_cache()
            except Exception:
                pass
            return False


def _guard_loop():
    """显存让位守卫。滞回 + 连续确认,防振荡(rerank v1 的 bug)。"""
    streak = 0
    while True:
        time.sleep(GUARD_INTERVAL_S)
        try:
            if DEVICE_MODE == "cpu" or not torch.cuda.is_available():
                continue
            free = nvsmi_free_mib()
            if free is None:
                continue
            dev = _state["device"]
            if dev == "cuda" and free < YIELD_MIB:
                streak = 0
                _to_device("cpu", f"让位:空闲 {free}MiB < {YIELD_MIB}MiB")
            elif dev == "cpu" and free > RECLAIM_MIB:
                streak += 1
                if streak >= RECLAIM_STREAK:
                    streak = 0
                    _to_device("cuda", f"回收:空闲 {free}MiB > {RECLAIM_MIB}MiB 连续 {RECLAIM_STREAK} 次")
            else:
                streak = 0
        except Exception as e:
            log.error("guard loop 异常(已吞,不影响服务): %s", e)


threading.Thread(target=_guard_loop, daemon=True, name="vram-guard").start()

# ---------------------------------------------------------------- HTTP
from fastapi import FastAPI  # noqa: E402
from pydantic import BaseModel  # noqa: E402
from typing import List, Union  # noqa: E402

app = FastAPI(title="qwen3-embedding-0.6b", version="2.0")


class EmbReq(BaseModel):
    input: Union[str, List[str]]
    model: str = "embedding"


@app.get("/health")
def health():
    return {"ok": True, "model": MODEL_ID, "dim": _real_dim,
            "device": _state["device"], "fp16": USE_FP16 and _state["device"] == "cuda",
            "mode": DEVICE_MODE,
            "vram_self_mib_observed": nvsmi_self_mib(),   # nvidia-smi 观测,非 torch 自报
            "vram_free_mib": nvsmi_free_mib(),
            "yields": _state["yields"], "reclaims": _state["reclaims"],
            "cuda_errors": _state["cuda_errors"],
            "boot_reason": _state["boot_reason"], "last_event": _state["last_event"],
            "thresholds": {"yield": YIELD_MIB, "reclaim": RECLAIM_MIB,
                           "reclaim_streak": RECLAIM_STREAK, "boot_min_free": BOOT_MIN_FREE_MIB}}


@app.post("/v1/embeddings")
def embeddings(req: EmbReq):
    texts = [req.input] if isinstance(req.input, str) else list(req.input)
    texts = [((t or " ")[:MAXCH] if (t and t.strip()) else " ") for t in texts]
    try:
        with _lock:
            vecs = model.encode(texts, normalize_embeddings=True,
                                convert_to_numpy=True, batch_size=64)
    except Exception as e:
        # fail-safe:CUDA OOM / 驱动抖动 → 降级 CPU 重试一次。记忆主路优先于显存策略。
        _state["cuda_errors"] += 1
        log.error("encode 失败(%s),降级 CPU 重试", e)
        _to_device("cpu", f"encode 异常降级: {type(e).__name__}")
        with _lock:
            vecs = model.encode(texts, normalize_embeddings=True,
                                convert_to_numpy=True, batch_size=64)
    data = [{"object": "embedding", "index": i, "embedding": v.tolist()}
            for i, v in enumerate(vecs)]
    ntok = sum(len(t) for t in texts)
    return {"object": "list", "data": data, "model": req.model,
            "usage": {"prompt_tokens": ntok, "total_tokens": ntok}}
