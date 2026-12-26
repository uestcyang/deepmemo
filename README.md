# DeepMemo

Long-term memory for a fleet of LLM agents. Extracted from a system that has
been running continuously since June 2026 across ~9 agent instances on two
machines, sharing one store.

It is not a RAG demo. The parts that matter are the ones that only show up
after months of production: multi-tenant isolation that a buggy client cannot
breach, fact supersession that is deterministic instead of model-judged,
soft-retire so "what was it before, and why did it change" stays answerable,
and a measurement harness that asks whether injected memory changed the agent's
*behaviour* — not whether recall@k looks good.

```
agent turn ──► plugin ──► POST /store ──┐
                                        ├── embed (OpenAI-compatible /v1/embeddings)
agent turn ◄── dashboard ◄── /recall ◄──┘   └── qdrant (one collection per space)
```

---

## Why this exists

Append-only memory rots. The concrete failure that started v3:

> Six memories from 2026-06-25 said *"MiniMax is dead → use qwen"*.
> On 2026-06-29 the truth flipped to *"qwen exhausted → use MiniMax"*.
> Pure cosine recall kept surfacing the stale six, because nothing ever retired
> them.

The fix is not "better embeddings". It is giving facts an identity
(`subject` + `slot`) so a new value can **deterministically** retire the old one
— no similarity threshold, no LLM in the write path.

## What's in here

| Area | Path | Lines | What it does |
|---|---|---:|---|
| Memory service | `server/service.py` | 1663 | 10 HTTP endpoints, supersession, multi-tenant auth, dedup |
| Agent plugin | `plugin/deepmemo_plugin.py` | ~1000 | Auto-recall + injection, async writes, 5 injection recipes |
| Embedding server | `embedding/emb_server.py` | 246 | OpenAI-compatible, GPU with automatic VRAM yielding + CPU fallback |
| Profile distiller | `tools/distill_profile.py` | 546 | Builds a persistent user profile from accumulated turns |
| Behaviour measurement | `miles/` | ~480 | Action shadow, adoption rubric, statistical power analysis |
| Audit & regression | `tools/`, `tests/` | ~1500 | Orphan-retire audit, health probe, v32–v37 regression suites |

## Core ideas

**1. Structured keys, deterministic supersession.**
A write carrying `subject` + `slot` retires the previous `current` point with the
same `(space, subject, slot)`. Payload-filter collision only. No similarity, no
model call. Facts are singleton state slots; accumulation must be unkeyed.

**2. Bitemporal soft retire.**
Nothing is deleted. Retired points keep `status="retired"` plus `retired_at` /
`retired_by`, alongside `valid_from` / `valid_to` (world time) and `tx_from`
(transaction time). `/history` reconstructs the timeline.

**3. Transitions are first-class.**
When a supersession happens the service also writes a `status="transition"`
point: *"[change · subject.slot] from «old» to «new» (date)"*. This is
semantically recallable, which is what makes "when did this change?" answerable
— the change event itself is retrievable, not just the old and new values.

**4. Token → space physical binding.**
`space` used to be self-reported by clients, so any client bug could cross
tenants. Now the server holds a `token → space` map: a request carrying a known
token can **physically only** land in its bound space. The client's self-reported
space is advisory. Admin tokens (`space="*"`) keep cross-pool access for
distillation and audit. Hot-reloads on file mtime.

**5. Fail-open storage, fail-visible health.**
This service is a fleet lifeline. A flaky judge or reranker must never lose a
user's correction, so the write path degrades instead of rejecting — but the
degradation is counted and exposed on `/health`. Embedding failure is the one
exception: it stays fail-closed (`EmbeddingDown`), because a hash fallback would
silently poison the vector space.

## Using recalled facts

A keyed record marked `current` is the stored version that has not been
superseded. A live service can change after that record was written. When
a decision depends on present conditions, check the system that owns the
state and retain the observation time. For example, use the receiving
service's receipt to confirm delivery. A note that someone started a job
only establishes that it was started.

The plugin fetches repeated queries again so a correction, or a newly
available result after an empty search, can be seen on the next turn.
It displays the source and recorded time when available. Similarity measures
how closely the query matches the text. Repeated retrieval adds no independent
evidence. If versions conflict, check the original records before acting.

Run the client regressions with `python -B tests/test_plugin_recall.py`.
These tests use synthetic memories and require no live memory service.

## Quick start

```bash
pip install -r requirements.txt

# 1. vector store
qdrant --config-path server/qdrant_config.yaml       # or run the docker image

# 2. embedding backend (any OpenAI-compatible /v1/embeddings works)
python embedding/emb_server.py                        # defaults to Qwen3-Embedding-0.6B, 1024-dim

# 3. memory service
uvicorn service:app --app-dir server --host 127.0.0.1 --port 8021
```

```bash
curl -s localhost:8021/health | jq '{ok, embed_ok, points}'

curl -s localhost:8021/store -H 'content-type: application/json' -d '{
  "text": "Deploys go through the staging gate first.",
  "space": "demo", "subject": "deploy", "slot": "policy", "kind": "preference"
}'

curl -s localhost:8021/recall -H 'content-type: application/json' -d '{
  "query": "how do we ship?", "space": "demo", "limit": 5
}'
```

See `examples/` for a runnable end-to-end script, and
[`docs/PROTOCOL.md`](docs/PROTOCOL.md) for the full endpoint contract.

## Documentation

| Doc | Read it when |
|---|---|
| [`AGENTS.md`](AGENTS.md) | You are an AI agent working in this repo. Start here. |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | You want the data model and the write/read paths. |
| [`docs/PROTOCOL.md`](docs/PROTOCOL.md) | You are integrating a client. |
| [`docs/LESSONS.md`](docs/LESSONS.md) | You are building your own memory layer. **Highest value per minute.** |
| [`docs/MILES.md`](docs/MILES.md) | You want to measure whether memory changes behaviour. |

## Honest limitations

- **Chinese comments.** The source carries dense Chinese commentary recording
  *why* each mechanism exists and which incident forced it. That commentary is
  arguably the most valuable part of this repo; it has not been translated.
- **Single-node.** qdrant single instance, no sharding, no replication.
- **`common` lane needs curation.** The shared-knowledge pool only helps if
  someone distills genuinely cross-tenant material into it.
- **Reranker is off by default.** An offline A/B measured R@1 16.7% → 50.0% with
  reranking, but the shadow-mode rollout was retired before a production verdict.
  The integration code is kept behind `DEEPMEMO_RERANK_MODE` for whoever wants to
  finish that experiment.
- **No UI.** HTTP + a plugin. That is all.

## License

MIT. See [LICENSE](LICENSE).
