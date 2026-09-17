#!/usr/bin/env python3
import os as _os
_REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
_SERVICE_PY = _os.path.join(_REPO, "server", "service.py")
_TOKENS = _os.path.expanduser(
    _os.getenv("HM_TOKENS_PATH", "~/.deepmemo/space_tokens.json"))

import asyncio
import importlib.util
import os
from fastapi import HTTPException

PATH = _SERVICE_PY

def load(mode):
    os.environ["HM_KEYED_NOSUPERSEDE"] = mode
    spec = importlib.util.spec_from_file_location("svc_" + mode, PATH)
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    mod.StoreReq.model_rebuild(_types_namespace=vars(mod))
    return mod

class Request:
    headers = {}

async def exercise(mode):
    m = load(mode)
    m._authz = lambda request, space: space
    async def ensure(col): pass
    async def embed(text): return [0.0] * m.VECTOR_SIZE
    writes=[]
    async def qdrant(method,path,body=None):
        if method == "PUT": writes.append(body)
        return {"result": []}
    m._ensure_collection=ensure; m._embed=embed; m._qdrant=qdrant
    req=m.StoreReq(text="lesson",space="regtest_i2_unit",subject="deepmemo_d8",slot="cand0",supersede=False)
    if mode == "reject":
        try: await m.store(req,Request())
        except HTTPException as e:
            assert e.status_code == 400
            assert "omit subject/slot" in e.detail
            assert writes == []
            return 3
        raise AssertionError("reject mode accepted invalid combination")
    out=await m.store(req,Request())
    assert out["fact_key"] == "deepmemo_d8::cand0"
    assert len(writes) == 1
    return 2

checks=asyncio.run(exercise("reject"))+asyncio.run(exercise("warn"))
assert load("invalid").HM_KEYED_NOSUPERSEDE == "reject"; checks += 1
print(f"PASS {checks}/6 assertions")
