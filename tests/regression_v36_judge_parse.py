#!/usr/bin/env python3
"""regression_v36_judge_parse.py — CONFLICT_LLM 判定器输出解析容错回归(v3.6)

背景(2026-07-08 实修):/health 曾报 conflict_fails=3,
last_conflict_error="'str' object has no attribute 'get'"。
根因:judge(Qwen3-4B)偶发返回裸字符串数组 ["contradict","refine"] 等
非要求形态,旧代码 `for e in arr: e.get("i")` 撞 str 元素直接炸,
整次判定作废 → 该压制的矛盾/重复记忆悄悄漏网(fail-open 放行)。

本测试直击 service._parse_verdict_items 纯函数,把所有已知/可能的
LLM 输出形态焊进用例,防止未来重构再回归。纯本地,零网络,不碰任何
collection,也不需要服务在跑。跑法:
  python3 tests/regression_v36_judge_parse.py
"""
import asyncio
import os
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_REPO, "server"))
import service  # noqa: E402

P = service._parse_verdict_items

PASS = 0
FAIL = 0


def check(name, got, want):
    global PASS, FAIL
    ok = got == want
    PASS += ok
    FAIL += (not ok)
    print(f"  [{'ok' if ok else 'FAIL'}] {name}: got={got!r} want={want!r}")


print("== v3.6 judge parse regression ==")

# 1. 要求的规范形态
check("canonical dict array",
      P([{"i": 0, "v": "contradict"}, {"i": 1, "v": "refine"}], 2),
      {0: "contradict", 1: "refine"})

# 2. 历史翻车形态:裸字符串数组(按位置对应邻居)
check("bare string array (historic crash)",
      P(["contradict", "refine", "unrelated"], 3),
      {0: "contradict", 1: "refine", 2: "unrelated"})

# 3. 混合形态:dict + str 共存
check("mixed dict+str",
      P([{"i": 0, "v": "duplicate"}, "unrelated"], 2),
      {0: "duplicate", 1: "unrelated"})

# 4. 垃圾元素夹好元素:能救一个救一个
check("garbage elements skipped",
      P([None, 123, {"i": 2, "v": "contradict"}], 3),
      {2: "contradict"})

# 5. 非空但全军覆没 → None(判定失败,fail-visible)
check("all-garbage → None", P([None, 123, []], 3), None)

# 6. 空数组 → {}(判定过,无冲突;≠失败)
check("empty array → {}", P([], 3), {})

# 7. 越界 idx 丢弃
check("out-of-range idx dropped",
      P([{"i": 9, "v": "contradict"}, {"i": 0, "v": "refine"}], 2),
      {0: "refine"})

# 8. 大小写/空白归一
check("case/whitespace normalised",
      P([{"i": 0, "v": " Contradict "}], 1), {0: "contradict"})

# 9. 非法 verdict 词丢弃;只剩非法 → None
check("invalid verdict word dropped → None",
      P([{"i": 0, "v": "maybe"}], 1), None)

# 10. {"0":"contradict"} 单对形
check("single-pair dict form",
      P([{"0": "contradict"}, {"1": "refine"}], 2),
      {0: "contradict", 1: "refine"})

# 11. i 为字符串
check("string index coerced",
      P([{"i": "1", "v": "duplicate"}], 2), {1: "duplicate"})

# 12. index/verdict 键名变体
check("index/verdict key aliases",
      P([{"index": 0, "verdict": "refine"}], 1), {0: "refine"})

# 13. 非 list 输入 → None
check("non-list input → None", P({"i": 0, "v": "contradict"}, 1), None)
check("string input → None", P("contradict", 1), None)

# 14. dict 缺 i → 按位置兜底
check("dict missing i → positional",
      P([{"v": "contradict"}, {"v": "refine"}], 2),
      {0: "contradict", 1: "refine"})

# 15. 重复 idx:后者覆盖前者(确定性)
check("duplicate idx last-wins",
      P([{"i": 0, "v": "refine"}, {"i": 0, "v": "contradict"}], 1),
      {0: "contradict"})

# ---- v3.8 行格式兜底 _parse_verdict_lines (2026-07-10) --------------------
# 背景:07-09 /health 实录 last_conflict_raw="[i] contradict\n[0] contradict
# \n[1] unrelated"(judge echo 输入体例逐行回话),JSON 贪婪+非贪婪两轮解析
# 均挂 "Expecting value: line 1 column 2 (char 1)",整次判定作废。
L = service._parse_verdict_lines

# 16. 07-09 实录原文(含 [i] 表头行,须跳过)
check("v3.8 real-world 07-09 raw",
      L("[i] contradict\n[0] contradict\n[1] unrelated", 2),
      {0: "contradict", 1: "unrelated"})

# 17. 干净行格式
check("v3.8 clean line format",
      L("[0] refine\n[1] duplicate\n[2] unrelated", 3),
      {0: "refine", 1: "duplicate", 2: "unrelated"})

# 18. 带冒号/杂空白变体
check("v3.8 colon/space variants",
      L("[0]: contradict\n[1] : refine", 2),
      {0: "contradict", 1: "refine"})

# 19. 越界 idx 丢弃、非法词丢弃
check("v3.8 out-of-range + invalid dropped",
      L("[5] contradict\n[0] maybe\n[1] refine", 2), {1: "refine"})

# 20. 一个没抓到 → None(fail-visible)
check("v3.8 nothing parseable → None", L("我觉得都无关", 2), None)
check("v3.8 empty text → None", L("", 2), None)

# 21. 夹杂解释文字也能抓
check("v3.8 verdict lines amid prose",
      L("好的,判定如下:\n[0] contradict(新旧矛盾)\n[1] unrelated,理由略", 2),
      {0: "contradict", 1: "unrelated"})

# ---- v3.12 JSON-schema structured output (2026-08-17) --------------------
# 08-17 /health 真值：模型没有给 verdict，而是把新事实/旧记忆整段改写回显。
# 这个原文必须留在回归里；它证明继续叠文本 parser 不是结构性修复。
REAL_RAW_20260817 = (
    '**新事实**：Artificial Analysis Intelligence Index（聚合多榜，176 个模型，'
    '2026-08-13 实测）是这个问题的"含金量榜单"。  \n'
    '**旧记忆**：[0] 刚才那条是**派单系统把质检告警当正文推了**，不是研究结果。确实很烂。  \n'
    '**旧记忆**：[1] 我重新直接查了 Anthropic 官方文档：**你是对的，Opus 5 存在**，mode'
)
check("v3.12 real 08-17 echo remains deliberately unparseable",
      L(REAL_RAW_20260817, 2), None)

F = service._conflict_response_format
fmt = F(2)
schema = fmt["json_schema"]["schema"]
items = schema["properties"]["verdicts"]
check("v3.12 response_format type", fmt["type"], "json_schema")
check("v3.12 schema exact neighbour count",
      (items["minItems"], items["maxItems"]), (2, 2))
check("v3.12 schema closes object shapes",
      (schema["additionalProperties"], items["items"]["additionalProperties"]),
      (False, False))


class _FakeResponse:
    def __init__(self, content):
        self.content = content

    def raise_for_status(self):
        return None

    def json(self):
        return {"choices": [{"message": {"content": self.content}}]}


class _FakeClient:
    captured = None

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, url, json):
        response_format = json.get("response_format") or {}
        schema = response_format.get("json_schema", {}).get("schema", {})
        n = schema.get("properties", {}).get("verdicts", {}).get("maxItems", 0)
        values = ("duplicate", "unrelated", "refine", "contradict")
        rows = ",".join(
            f'{{"i":{i},"v":"{values[i % len(values)]}"}}' for i in range(n)
        )
        type(self).captured = {"url": url, "json": json}
        return _FakeResponse(f'{{"verdicts":[{rows}]}}')


_real_client = service.httpx.AsyncClient
service.httpx.AsyncClient = _FakeClient
try:
    neighbours = [
        {"id": "old-0", "payload": {"text": "旧记忆0"}},
        {"id": "old-1", "payload": {"text": "旧记忆1"}},
    ]
    judged = asyncio.run(service._llm_conflict_judge(REAL_RAW_20260817, neighbours))
finally:
    service.httpx.AsyncClient = _real_client

check("v3.12 judge accepts schema object response",
      judged, {"old-0": "duplicate", "old-1": "unrelated"})
check("v3.12 production request carries response_format",
      _FakeClient.captured["json"].get("response_format"), F(2))

probe = getattr(service, "_probe_conflict_llm", None)
check("v3.12 health has a structured-output probe helper", callable(probe), True)
health_result = None
health_request = None
if callable(probe):
    _FakeClient.captured = None
    # The probe returns early when CONFLICT_LLM is off (the default since
    # v3.13), and would then never issue a request. What this case checks is
    # the structured-output contract itself, which is independent of the
    # feature flag — so force it on for the duration, against a fake client.
    _prev_conflict_flag = service.CONFLICT_LLM
    service.CONFLICT_LLM = True
    service.httpx.AsyncClient = _FakeClient
    try:
        health_result = asyncio.run(probe())
        health_request = (_FakeClient.captured or {}).get("json")
    finally:
        service.httpx.AsyncClient = _real_client
        service.CONFLICT_LLM = _prev_conflict_flag
check("v3.12 health probe validates a schema-shaped reply",
      health_result, (True, ""))
check("v3.12 health probe exercises response_format",
      health_request.get("response_format") if health_request else None, F(1))


class _StaticInvalidClient(_FakeClient):
    content = ""

    async def post(self, url, json):
        type(self).captured = {"url": url, "json": json}
        return _FakeResponse(self.content)


class _BoolIndexClient(_StaticInvalidClient):
    content = '{"verdicts":[{"i":true,"v":"contradict"}]}'


service.httpx.AsyncClient = _BoolIndexClient
try:
    bool_index_judged = asyncio.run(
        service._llm_conflict_judge(REAL_RAW_20260817, neighbours[:1])
    )
finally:
    service.httpx.AsyncClient = _real_client
check("v3.12 production judge rejects bool-as-int index",
      bool_index_judged, None)


class _ExtraFieldClient(_StaticInvalidClient):
    content = '{"verdicts":[{"i":0,"v":"contradict","extra":1}]}'


service.httpx.AsyncClient = _ExtraFieldClient
_prev_conflict_flag = service.CONFLICT_LLM
service.CONFLICT_LLM = True          # same reason as above: contract, not flag
try:
    invalid_probe = asyncio.run(probe())
finally:
    service.httpx.AsyncClient = _real_client
    service.CONFLICT_LLM = _prev_conflict_flag
check("v3.12 health probe rejects extra object fields",
      (invalid_probe[0], bool(invalid_probe[1])), (False, True))

print(f"\n== result: {PASS} passed, {FAIL} failed / {PASS + FAIL} checks ==")
sys.exit(1 if FAIL else 0)
