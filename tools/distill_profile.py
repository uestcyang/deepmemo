#!/usr/bin/env python3
"""
用户画像蒸馏 — 常驻注入到每个 agent 实例,让它们越来越懂用户。

设计诉求(用户 2026-06-24/25 定):持续扩大 · 自动写入 · 定期聚类 · 数据齐全 · 响应快 · 一次建对自适应。
  - 自动写入/持续扩大: bot 每轮 sync_turn 已把对话写进 qdrant(本脚本只读)。
  - 定期聚类(cron 周期跑): 全部用户发言嵌入(host :8011)→ k-means 聚类组织,
    簇内去近重(cos>DUP_COS)压冗余=响应快,保留所有不同的话=数据齐全。
  - **自适应蒸馏(关键)**: 去重后语料若能一次喂完(≤BATCH_MAX)→ 单遍全局合成(连贯最好);
    超了 → 自动 map-reduce:按簇打包成多批,每批 map 出结构化小画像(带本批原话),
    再 reduce 合并成一份。两种规模都最优,无界可扩。
  - 防膨胀: 注入画像 9 维定长 + 硬兜底(每维 insight≤600字 / evidence≤6条 / 整份≤6500字),
    冷档案(qdrant)随便长但永不整库注入。

产物: profiles/profile_<space>.md(注入用) + profile_<space>.json(累积态,下轮在其上滚动)
注: 本地环境放开推断,不做隐私护栏;不标"稳定"(伪需求)。
"""
from __future__ import annotations
import sys
import glob, json, os, re, shutil, subprocess, time, urllib.request
import numpy as np
try:
    import torch
except ModuleNotFoundError:
    torch = None

CLAUDE      = os.getenv("DEEPMEMO_DISTILL_CLI", "claude")   # any CLI that reads a prompt on stdin and prints JSON
PROFILE_DIR = os.path.expanduser("~/.deepmemo/profiles")
QDRANT      = "http://127.0.0.1:6333"
EMBED_URL   = "http://127.0.0.1:8011/v1/embeddings"
MEM         = "http://127.0.0.1:8021"

def _admin_hdrs(extra=None):
    h = dict(extra or {})
    try:
        t = open(os.path.expanduser("~/.deepmemo/.admin_token")).read().strip()
        if t:
            h["X-Mem-Token"] = t
    except Exception:
        pass
    return h

# space -> qdrant collection. Deployment-specific, so keep it out of source:
#   DEEPMEMO_DISTILL_SPACES='{"shared":"deepmemo","tenant-b":"deepmemo_demo"}'
# Lesson: this is a SECOND copy of the server's space->collection map. New
# tenants were silently missed here twice, because nothing forces the two to
# agree. If you can, derive it from the server's /health instead of copying.
try:
    SPACES = json.loads(os.getenv("DEEPMEMO_DISTILL_SPACES", "") or '{"shared": "deepmemo"}')
except Exception:
    SPACES = {"shared": "deepmemo"}

# 2026-07-07 身份门禁(MemGhost/记忆注入防护 arXiv:2607.05189):蒸馏进 profile 前按 space 校验 user_id,
# 只有机主本人(可跨多个 bot transport→多个 user_id)的 role=user 才进 profile;未知发送者(群/外部注入)一律不进。
# 空 user_id=旧插件遗留放行。仅对 owner_ids.json 里已核实的 space 设防(map 里没有的 space 保持原行为=不设防)。
_OID_PATH = os.path.expanduser("~/.deepmemo/owner_ids.json")
try:
    OWNER_MAP = json.load(open(_OID_PATH, encoding="utf-8")) if os.path.isfile(_OID_PATH) else {}
except Exception:
    OWNER_MAP = {}
MODEL       = os.getenv("DEEPMEMO_DISTILL_MODEL", "MiniMax-M3")   # any long-context chat model
DUP_COS     = 0.95                                   # 簇内去近重阈值
BATCH_MAX   = int(os.getenv("BATCH_MAX", "120000"))  # 单批喂给模型的字数上限(超则 map-reduce);可env压低做测试
MAX_INSIGHT = 600                                    # 每维 insight 硬上限 (2026-07-03 200→600,修原版 '...' 截断)
MAX_EVID    = 6                                       # 每维 evidence 条数硬上限 (2026-07-03 4→6)

# Clustering 4k x 1024 vectors on CPU once starved every other job on the box,
# so this stage is GPU-only and refuses to fall back to CPU.
# If a higher-priority job owns the GPU it drops a marker file and the whole run
# is skipped - a skipped run is cheap, a CPU fallback is not. Neither a python
# env nor an env var may sneak CUDA back on.
GPU_REQUIRED_MESSAGE = "GPU_REQUIRED: distill_profile refuses CPU fallback"
GPU_EXCLUSIVE_MARKER = os.getenv("DEEPMEMO_GPU_EXCLUSIVE_MARKER",
                                 "/etc/deepmemo-gpu-exclusive")
GPU_EXCLUSIVE_MESSAGE = (
    "GPU_EXCLUSIVE: distill_profile skipped; GPU reserved for a higher-priority job"
)


def gpu_exclusive_active():
    return os.path.isfile(GPU_EXCLUSIVE_MARKER)


def require_gpu():
    if gpu_exclusive_active():
        raise RuntimeError(GPU_EXCLUSIVE_MESSAGE)
    if torch is None or not torch.cuda.is_available():
        raise RuntimeError(GPU_REQUIRED_MESSAGE)
    return torch.device("cuda")

# The distill CLI talks to a local upstream; clear inherited proxy env so a
# shell-level proxy wrapper cannot silently reroute it.
for _p in ("ALL_PROXY", "HTTPS_PROXY", "HTTP_PROXY", "SOCKS5_PROXY", "NO_PROXY"):
    os.environ.pop(_p, None)

# 高信号:纠正 / 显式偏好 / 红线 / 身份自述 / 知识自述 —— 画像金矿,着重看
HISIG = re.compile(
    r"不对|不是这样|不是这个|不该|重做|重来|错了|搞错|你误解|我说的是|我要的是|"
    r"我想要|我希望|我喜欢|我讨厌|记住|以后|每次|永远|千万|必须|一定要|严格|"
    r"红线|底线|不许|禁止|别这样|不要|应该是|其实是|纠正|关键是|重点是|本来就|"
    r"我是|我的专业|我学的|我的背景|我的经历|"
    r"我的工作|我做的是|我搞|我研究|"
    r"我懂|我了解|我知道|我清楚|我熟悉|我研究过|我看过|我读过|我学过|很懂|"
    r"有很深|有研究|有认识|内行|专业是", re.I)

# Topics the operator has explicitly banned from long-term memory / profiles.
# The raw turns may still sit in the audit chain, so the distiller must hard-filter
# them BEFORE they reach the profile model - otherwise a scheduled re-distill keeps
# writing deleted content back in.
#
# This list is deployment-specific and is deliberately NOT shipped in the repo.
# Hardcoding one person's sensitive topics (health, family, finances...) into
# source is itself a privacy leak - we learned that the hard way, see
# docs/LESSONS.md "Never hardcode a private wordlist".
# One regex fragment per line; see config/profile_redact.example.txt.
PROFILE_REDACT_FILE = os.getenv(
    "DEEPMEMO_PROFILE_REDACT_FILE",
    os.path.expanduser("~/.deepmemo/profile_redact.txt"))


def _load_profile_redact():
    pats = []
    try:
        with open(PROFILE_REDACT_FILE, encoding="utf-8") as fh:
            for ln in fh:
                ln = ln.strip()
                if ln and not ln.startswith("#"):
                    pats.append(ln)
    except FileNotFoundError:
        return None
    except OSError as e:
        # fail-closed: an unreadable redact file must NOT silently disable redaction
        raise SystemExit(f"profile redact file unreadable: {PROFILE_REDACT_FILE}: {e}")
    return re.compile("|".join(pats), re.I) if pats else None


PROFILE_REDACT = _load_profile_redact()

DIMS = ["社会身份", "知识水平与专长", "语言风格", "沟通偏好", "技术品味与价值观",
        "红线与雷点", "性格特征", "关系定位", "高频工作模式"]

SCHEMA = ('{\n'
          '  "summary": "3-4句话总览,抓最本质的几点",\n'
          '  "dimensions": {\n'
          f'    {", ".join(repr(d) for d in DIMS)} 各一个对象:\n'
          '    "<维度名>": {"insight":"一两句凝练洞察(合成,非流水账)","evidence":["真实原话片段1","片段2"],"confidence":"高|中|低"}\n'
          '  }\n}')

KNOW_RULE = ("**知识水平与专长**是最有指导价值的维度:逐个领域判断深度(专家/熟练/了解),insight 里**明确写"
             "助手该如何调整**——哪些领域别展开基础概念/可直接上术语前沿/可深聊,哪些他还不熟需要解释。"
             "依据=他的判断力/术语/对你的纠正/明确自述。**社会身份**只从他说的话挖(学历/职业/背景)。")

LEN_RULE = (f"**长度纪律(硬要求,防膨胀,是滚动压缩不是无限追加)**:每维 insight ≤480字、evidence ≤{MAX_EVID}条"
            "(只留最有代表性的,旧不如新就换掉);整份画像 ≤6500字;信息冲突以新证据为准、覆盖旧的;凝练合并别堆砌。")


def qscroll(coll, cap=20000):
    pts, off = [], None
    while True:
        body = {"limit": 256, "with_payload": True, "with_vector": True}
        if off:
            body["offset"] = off
        req = urllib.request.Request(f"{QDRANT}/collections/{coll}/points/scroll",
            data=json.dumps(body).encode(), headers=_admin_hdrs({"Content-Type": "application/json"}))
        r = json.load(urllib.request.urlopen(req, timeout=25))["result"]
        pts += r["points"]
        off = r.get("next_page_offset")
        if not off or len(pts) >= cap:
            break
    return pts


def embed(texts):
    out = []
    for i in range(0, len(texts), 32):
        chunk = texts[i:i + 32]
        req = urllib.request.Request(EMBED_URL,
            data=json.dumps({"input": chunk, "model": "x"}).encode(),
            headers=_admin_hdrs({"Content-Type": "application/json"}))
        d = json.load(urllib.request.urlopen(req, timeout=120))
        out += [e["embedding"] for e in d["data"]]
    X = np.asarray(out, dtype=np.float32)
    return X / (np.linalg.norm(X, axis=1, keepdims=True) + 1e-9)


def vectors_of(users):
    """直接用 qdrant 里已存的向量(避免重复 embed,这是未来最重的省力点);
    个别缺向量的才现算兜底。返回归一化后的矩阵。"""
    vecs = [u.get("vec") for u in users]
    miss = [i for i, v in enumerate(vecs) if not v]
    if miss:
        filled = embed([users[i]["text"] for i in miss])
        for k, i in enumerate(miss):
            vecs[i] = filled[k].tolist()
    X = np.asarray(vecs, dtype=np.float32)
    return X / (np.linalg.norm(X, axis=1, keepdims=True) + 1e-9)


def kmeans(X, k, iters=30):
    """GPU-only k-means. Initial centres remain NumPy-seeded for reproducibility."""
    device = require_gpu()
    rng = np.random.default_rng(42)
    init = rng.choice(len(X), k, replace=False)
    XT = torch.as_tensor(X, dtype=torch.float32, device=device)
    C = XT[torch.as_tensor(init, dtype=torch.long, device=device)].clone()
    lab = torch.zeros(len(X), dtype=torch.long, device=device)
    for _ in range(iters):
        lab = (XT @ C.T).argmax(dim=1)
        counts = torch.bincount(lab, minlength=k)
        newC = torch.zeros_like(C)
        newC.index_add_(0, lab, XT)
        nonempty = counts > 0
        newC[nonempty] /= counts[nonempty].unsqueeze(1)
        newC[~nonempty] = C[~nonempty]
        if torch.allclose(newC, C):
            break
        C = newC
    return lab.cpu().numpy(), XT


def organize(users):
    """全部用户发言 → 聚类 + 簇内去近重。返回 {cluster_id: [user,...]} (簇内按时间)。"""
    n = len(users)
    if n < 12:
        return {0: users}
    X = vectors_of(users)          # 用 qdrant 存量向量,不再重 embed
    k = max(2, min(48, n // 8))
    lab, XT = kmeans(X, k)
    clusters = {}
    for j in range(k):
        idx = list(np.where(lab == j)[0])
        if not idx:
            continue
        idx.sort(key=lambda i: (not users[int(i)]["hisig"], -len(users[int(i)]["text"])))
        kept = []
        for i in idx:
            if kept:
                prior = torch.as_tensor(kept, dtype=torch.long, device=XT.device)
                if bool(torch.any(XT[prior] @ XT[i] > DUP_COS).item()):
                    continue
            kept.append(i)
        clusters[j] = [users[int(i)] for i in sorted(kept, key=lambda i: users[int(i)]["ts"])]
    del XT
    return clusters


def render_clusters(clusters):
    def mark(u):
        return ("★ " if u["hisig"] else "") + u["text"]
    lines = []
    for cid, members in clusters.items():
        lines.append(f"〔主题簇 {cid}〕")
        lines += ["- " + mark(u) for u in members]
    return "\n".join(lines)


def pack(clusters, max_chars):
    """把若干簇贪心打包成多个批次,每批字数 ≤ max_chars(整簇不拆,保主题内聚)。"""
    items = sorted(clusters.items(), key=lambda kv: -sum(len(u["text"]) for u in kv[1]))
    batches, sizes = [], []
    for cid, members in items:
        sz = sum(len(u["text"]) for u in members) + 20 * len(members)
        placed = False
        for b in range(len(batches)):
            if sizes[b] + sz <= max_chars:
                batches[b][cid] = members; sizes[b] += sz; placed = True; break
        if not placed:
            batches.append({cid: members}); sizes.append(sz)
    return batches


def _claude_bin():
    # claude CLI 偶尔 npm 自更新会瞬间换掉二进制 → 每次现解析,带 glob 兜底
    for c in (CLAUDE, shutil.which("claude")):
        if c and os.path.exists(c):
            return c
    for c in sorted(glob.glob(os.path.expanduser("~/.npm-global/bin/claude")) +
                    glob.glob(os.path.expanduser("~/.nvm/versions/node/*/bin/claude")), reverse=True):
        if os.path.exists(c):
            return c
    return CLAUDE


def run_claude(prompt, tries=3):
    last = ""
    for k in range(tries):
        try:
            # argv 超过 ARG_MAX(>=2MB)会爆 Argument list too long → 改 stdin 喂
            out = subprocess.run([_claude_bin(), "-p", "-", "--model", MODEL, "--output-format", "json"],
                                 input=prompt, capture_output=True, text=True, timeout=600, env={**os.environ})
            r = json.loads(out.stdout).get("result", "").strip()
            if r:
                return r, ""
            last = (out.stderr or out.stdout or "")[:200]
        except FileNotFoundError as e:        # 自更新换二进制的窗口
            last = f"bin missing: {e}"; time.sleep(5); continue
        except Exception as e:
            last = str(e)[:200]
        time.sleep(3)
    return "", last


def _strip_fence(text):
    """去掉 ```json ... ``` 围栏(prompt 里写了"无围栏",模型仍会偶尔加)。"""
    return re.sub(r"^\s*```[a-zA-Z]*\s*|\s*```\s*$", "", text.strip())


def _balanced(text):
    r"""从第一个 { 起做括号配平截取 —— 比贪婪 \{.*\} 更抗"JSON 后面还有解说词"。
    配平时要跳过字符串内部的括号,否则 summary 里一个 '}' 就把截取点带偏。"""
    i = text.find("{")
    if i < 0:
        return None
    depth, instr, esc = 0, False, False
    for j in range(i, len(text)):
        c = text[j]
        if esc:
            esc = False; continue
        if c == "\\":
            esc = True; continue
        if c == '"':
            instr = not instr; continue
        if instr:
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return text[i:j + 1]
    return None


def _fix_inner_quotes(s):
    """修 LLM 最常犯的一种坏 JSON:字符串值里出现**未转义的裸双引号**。
    实据(distill.log 真实样本):
      {"summary":"the operator runs a "side project" in some vertical,...
    判据:处在字符串内时遇到 '"',向后看第一个非空白字符 —— 若不是 , : } ] 之一,
    说明这个引号不是收尾引号,而是正文里的引号,转义掉它。
    (纯字符扫描,不猜语义;修不好就原样返回,交给上层继续 fallback。)"""
    out, instr, esc = [], False, False
    for k, c in enumerate(s):
        if esc:
            out.append(c); esc = False; continue
        if c == "\\":
            out.append(c); esc = True; continue
        if c == '"':
            if not instr:
                instr = True; out.append(c); continue
            nxt = ""
            for c2 in s[k + 1:]:
                if not c2.isspace():
                    nxt = c2; break
            if nxt in (",", ":", "}", "]", ""):
                instr = False; out.append(c)
            else:
                out.append('\\"')          # 正文里的引号 -> 转义
            continue
        out.append(c)
    return "".join(out)


def extract_json(text):
    """多策略解析。v1 只有 S2 一条路,实测 2026-06~08 共 52 次蒸馏解析失败
    (shared 19/103 = 18.4%),其中 50 次模型是有正常输出的、纯粹卡在转义上,
    且全程静默(画像不更新,无人知晓)。这里按代价从低到高逐条兜。"""
    if not text:
        return None
    t = _strip_fence(text)
    cands = []
    m = re.search(r"\{.*\}", t, re.S)
    if m:
        cands.append(m.group(0))            # S2 原策略,放最前保持行为兼容
    b = _balanced(t)
    if b and b not in cands:
        cands.append(b)                     # S3 括号配平
    for c in list(cands):
        cands.append(re.sub(r",\s*([}\]])", r"\1", c))   # S4 去尾逗号
        cands.append(_fix_inner_quotes(c))                # S5 修裸引号
    for c in cands:
        for strict in (True, False):        # S6 strict=False 容忍串内裸控制字符
            try:
                d = json.loads(c, strict=strict)
                if isinstance(d, dict):
                    return d
            except Exception:
                pass
    return None


def _extract_json_selftest():
    """真实回归用例:前 4 条全部取自 distill.log 里真出现过的坏输出形态。"""
    cases = [
        ("裸引号(真实样本)",
         '{"summary":"the operator runs a "side project" in some vertical","dimensions":[]}',
         True),
        ("围栏", '```json\n{"summary":"a","dimensions":[]}\n```', True),
        ("JSON 后带解说词", '{"summary":"a","dimensions":[]}\n以上是画像。', True),
        ("尾逗号", '{"summary":"a","dimensions":[],}', True),
        ("串内含 } 且带裸引号",
         '{"summary":"他说\u0022收工}\u0022 就下班","dimensions":[]}', True),
        ("正常 JSON(行为兼容)", '{"summary":"ok","dimensions":[1,2]}', True),
        ("空输入", "", False),
        ("429 报错文本(必须仍判失败,别装成功)",
         "API Error: Request rejected (429) 已达到 Token Plan 用量上限", False),
    ]
    ok = fail = 0
    for name, raw, want in cases:
        got = extract_json(raw) is not None
        if got == want:
            ok += 1; print("  PASS %s" % name)
        else:
            fail += 1; print("  FAIL %s -> %s(期望 %s)" % (name, got, want))
    print("extract_json selftest: %d passed, %d failed" % (ok, fail))
    return 1 if fail else 0


def _gpu_selftest():
    """No production I/O: proves CUDA is available and the GPU clustering path preserves all rows."""
    device = require_gpu()
    rng = np.random.default_rng(7)
    X = rng.normal(size=(256, 128)).astype(np.float32)
    X /= np.linalg.norm(X, axis=1, keepdims=True) + 1e-9
    rows = [{"text": f"t{i}", "ts": i, "hisig": i % 17 == 0, "vec": X[i].tolist()} for i in range(len(X))]
    clusters = organize(rows)
    kept = sum(len(m) for m in clusters.values())
    if not clusters or kept <= 0 or kept > len(rows):
        print(f"gpu_selftest FAIL device={device} clusters={len(clusters)} kept={kept}")
        return 1
    print(f"gpu_selftest PASS device={torch.cuda.get_device_name(device)} clusters={len(clusters)} kept={kept}")
    return 0


def synth_single(prev, corpus):
    return (
        "你是一名资深用户画像分析师。基于一个人说过的所有话,蒸馏出精准、可操作的『用户画像』,"
        "让 AI 助手贴合他的风格偏好、踩准红线,并**按他的真实知识水平对话(他是专家的领域别科普基础)**。"
        "数据来自本地、可放开推断;按主题簇组织,★是高信号。\n\n"
        f"== 现有画像(在它基础上增补修正、累积,不要推倒重来) ==\n{prev}\n\n"
        f"== 这个人说过的话 ==\n{corpus}\n\n"
        f"== 严格只输出一个 JSON(无解释/无围栏) ==\n{SCHEMA}\n\n"
        f"{KNOW_RULE}\nevidence 用真实原话;没把握标 confidence 低。红线维度把他反感/纠正过的写清。中文。\n{LEN_RULE}")


def map_batch(corpus):
    return (
        "你是用户画像分析师。下面是某用户一部分发言(按主题簇组织,★是高信号)。"
        "**只就这一部分**抽取关于他的结构化观察,别脑补这批没有的东西。\n\n"
        f"== 这批发言 ==\n{corpus}\n\n"
        f"== 严格只输出一个 JSON(无解释/无围栏);某维度本批无信息就给空 insight ==\n{SCHEMA}\n\n"
        f"{KNOW_RULE}\nevidence 必须是本批真实出现的原话。中文。每维 insight 简洁≤180字。")


def reduce_partials(prev, partials_json):
    return (
        "你是资深用户画像分析师。下面是同一个人的『现有画像』+ 多个『分片观察』(各来自他不同主题的发言,"
        "已带原话证据)。把它们**合并成一份**精准、可操作、无重复的最终画像。\n\n"
        f"== 现有画像 ==\n{prev}\n\n"
        f"== 各分片观察(JSON 数组) ==\n{partials_json}\n\n"
        f"== 严格只输出一个 JSON(无解释/无围栏) ==\n{SCHEMA}\n\n"
        f"{KNOW_RULE}\n跨分片同类信息要融合去重,矛盾以更具体/更近的为准;evidence 保留各分片里最有代表性的真实原话。"
        f"中文。红线维度写清他反感/纠正过的。\n{LEN_RULE}")


def cap(data):
    for v in (data.get("dimensions") or {}).values():
        if not isinstance(v, dict):
            continue
        ins = v.get("insight") or ""
        if len(ins) > MAX_INSIGHT:
            v["insight"] = ins[:MAX_INSIGHT] + "…"
        ev = v.get("evidence")
        if isinstance(ev, list) and len(ev) > MAX_EVID:
            v["evidence"] = ev[:MAX_EVID]
    return data


def render_md(space, data):
    # space -> one-line description of WHO that tenant's profile is about.
    # Deployment-specific, so it is loaded from env, not hardcoded:
    #   DEEPMEMO_SPACE_OWNERS='{"tenant-b":"a different person, do not merge"}'
    # Lesson: this used to be a binary "if not tenant-b then the owner" ternary.
    # When a third tenant appeared, every profile it produced was labelled with
    # the wrong identity - explicit map + explicit default, no implicit else.
    try:
        _WHO = json.loads(os.getenv("DEEPMEMO_SPACE_OWNERS", "") or "{}")
    except Exception:
        _WHO = {}
    who = f"用户({_WHO[space]})" if space in _WHO else "用户(the operator)"
    lines = [f"## 关于{who}的长期画像（蒸馏自历次跨实例交互，让你贴合他、按他的真实水平对话）"]
    if data.get("summary"):
        lines.append(data["summary"].strip())
    for d in DIMS:
        v = (data.get("dimensions") or {}).get(d)
        if not v:
            continue
        ins = (v.get("insight") or "").strip()
        if not ins:
            continue
        conf = v.get("confidence", "")
        tag = f"（{conf}）" if conf and conf != "高" else ""
        lines.append(f"- **{d}**：{ins}{tag}")
    return "\n".join(lines)


def distill(space, coll):
    _allow = set(OWNER_MAP.get(space) or [])
    pts = qscroll(coll)
    rows = []
    for p in pts:
        pl = p.get("payload") or {}
        if pl.get("role") != "user":
            continue
        _uid = pl.get("user_id") or ""
        if _allow and _uid and _uid not in _allow:
            continue  # 未知发送者→不进 profile(身份门禁)
        t = (pl.get("text") or "").strip()
        if not t or len(t) < 2:
            continue
        if PROFILE_REDACT and PROFILE_REDACT.search(t):
            continue
        rows.append({"text": t[:400], "ts": pl.get("ts", 0), "hisig": bool(HISIG.search(t)),
                     "vec": p.get("vector")})
    rows.sort(key=lambda r: r["ts"])
    if not rows:
        print(f"[{space}] 无用户发言,跳过"); return

    clusters = organize(rows)
    kept = sum(len(m) for m in clusters.values())
    n_hi = sum(1 for m in clusters.values() for u in m if u["hisig"])
    batches = pack(clusters, BATCH_MAX)
    print(f"[{space}] 全部 user={len(rows)} 去重后={kept} 高信号={n_hi} 簇={len(clusters)} 批次={len(batches)}")

    jpath = os.path.join(PROFILE_DIR, f"profile_{space}.json")
    prev = open(jpath, encoding="utf-8").read() if os.path.isfile(jpath) else "{}"

    if len(batches) <= 1:                                   # 单遍全局合成
        res, err = run_claude(synth_single(prev, render_clusters(clusters)))
        data = extract_json(res)
        mode = "single"
    else:                                                   # map-reduce
        partials = []
        for bi, b in enumerate(batches):
            r, e = run_claude(map_batch(render_clusters(b)))
            pj = extract_json(r)
            if pj:
                partials.append(pj)
            print(f"[{space}]   map 批次{bi+1}/{len(batches)} {'ok' if pj else 'FAIL '+e[:60]}")
        if not partials:
            print(f"[{space}] 所有 map 失败,跳过"); return
        res, err = run_claude(reduce_partials(prev, json.dumps(partials, ensure_ascii=False)))
        data = extract_json(res)
        mode = f"map-reduce({len(partials)}批)"

    if not data or "dimensions" not in data:
        print(f"[{space}] JSON 解析失败 {err if not data else ''} 前200:{(res or '')[:200]}"); return

    data = cap(data)
    os.makedirs(PROFILE_DIR, exist_ok=True)
    json.dump(data, open(jpath, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    md = render_md(space, data)
    req = urllib.request.Request(f"{MEM}/profile",
        data=json.dumps({"space": space, "profile": md}).encode(),
        headers=_admin_hdrs({"Content-Type": "application/json"}))
    urllib.request.urlopen(req, timeout=10).read()
    print(f"[{space}] ✅ 画像已更新 [{mode}]  md={len(md)}字  维度={len(data.get('dimensions', {}))}")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(_extract_json_selftest())
    if "--gpu-selftest" in sys.argv:
        if gpu_exclusive_active():
            print(f"REFUSED gpu_exclusive=1 marker={GPU_EXCLUSIVE_MARKER}")
            sys.exit(75)
        sys.exit(_gpu_selftest())
    if gpu_exclusive_active():
        print(f"SKIP gpu_exclusive=1 marker={GPU_EXCLUSIVE_MARKER}")
        sys.exit(0)
    require_gpu()
    for space, coll in SPACES.items():
        try:
            distill(space, coll)
        except Exception as e:
            import traceback; print(f"[{space}] 异常 {e}"); traceback.print_exc()
