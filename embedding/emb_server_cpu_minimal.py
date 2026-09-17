#!/usr/bin/env python3
"""
Qwen3-Embedding-0.6B embedding server — OpenAI-compatible /v1/embeddings on :8011.
Replaces the deleted Qwen3-VL-Embedding-2B (deep_memory_os) backend.

WHY 0.6B (text-only) instead of VL-2B:
  - deepmemory stores ONLY text (preferences/corrections/decisions); the VL
    model's multimodal capability was never used — pure wasted VRAM.
  - 0.6B runs comfortably on CPU (~1-2GB RAM), ZERO GPU footprint → never
    competes with the AIQ autonomous line or Wan renders for the host's 24G.
  - native 1024-dim, normal cosine behaviour (relevant ~0.4-0.75, noise ~0.1-0.3),
    top Chinese MTEB — so the mem-plugin can use a sane absolute floor again.

Contract expected by deepmemo service (service.py:_embed):
  POST /v1/embeddings  {"model": <any>, "input": <str|list[str]>}
  -> {"object":"list","data":[{"object":"embedding","index":i,"embedding":[...1024]}],
      "model":..., "usage":{...}}
Binds 127.0.0.1:8011.
"""
import os, time, logging
from typing import List, Union
from fastapi import FastAPI
from pydantic import BaseModel
from sentence_transformers import SentenceTransformer

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("emb-0.6b")

MODEL_ID = os.getenv("EMB_MODEL", "Qwen/Qwen3-Embedding-0.6B")
DIM = int(os.getenv("EMB_DIM", "1024"))
# cap input length so store/recall stay consistent with the bulk migration (which
# also caps at 2000 chars); topic-level recall doesn't need the full 4000-char body.
MAXCH = int(os.getenv("EMB_MAXCH", "2000"))

log.info("loading %s on CPU ...", MODEL_ID)
_t0 = time.time()
model = SentenceTransformer(MODEL_ID, device="cpu")
_real_dim = model.get_sentence_embedding_dimension()
log.info("loaded in %.1fs, dim=%d", time.time() - _t0, _real_dim)
# warm up so the first real recall isn't slow
model.encode(["warmup"], normalize_embeddings=True)
log.info("warmed up; serving on :8011")

app = FastAPI(title="qwen3-embedding-0.6b", version="1.0")


class EmbReq(BaseModel):
    input: Union[str, List[str]]
    model: str = "embedding"


@app.get("/health")
def health():
    return {"ok": True, "model": MODEL_ID, "dim": _real_dim, "device": "cpu"}


@app.post("/v1/embeddings")
def embeddings(req: EmbReq):
    texts = [req.input] if isinstance(req.input, str) else list(req.input)
    texts = [((t or " ")[:MAXCH] if (t and t.strip()) else " ") for t in texts]  # cap + no-empty
    vecs = model.encode(texts, normalize_embeddings=True,
                        convert_to_numpy=True, batch_size=64)
    data = [{"object": "embedding", "index": i, "embedding": v.tolist()}
            for i, v in enumerate(vecs)]
    ntok = sum(len(t) for t in texts)
    return {"object": "list", "data": data, "model": req.model,
            "usage": {"prompt_tokens": ntok, "total_tokens": ntok}}
