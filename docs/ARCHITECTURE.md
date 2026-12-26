# ARCHITECTURE

## Components

```
┌──────────────┐   HTTP    ┌──────────────┐   HTTP   ┌──────────────┐
│ agent host   │──────────►│  service.py  │─────────►│  embeddings  │
│  + plugin    │◄──────────│  (FastAPI)   │          │  /v1/...     │
└──────────────┘           └───────┬──────┘          └──────────────┘
                                   │ REST
                                   ▼
                            ┌──────────────┐
                            │    qdrant    │  one collection per space
                            └──────────────┘
```

Three processes, no message bus, no scheduler. The service is stateless apart
from two files it reads: `space_tokens.json` (hot-reloaded on mtime) and the
per-space profile text.

## Collections

`HM_COLLECTION` (default `deepmemo`) is the base name.

| space | collection |
|---|---|
| `shared` / empty / `default_shared` | `deepmemo` |
| `team-a` | `deepmemo_team_a` |
| `common` | `deepmemo_common` |

Space names are sanitized to `[a-z0-9_]`. Isolation is physical — one collection
per tenant, not a payload filter.

## The point

Every memory is one qdrant point: a vector plus a payload.

| Field | Meaning |
|---|---|
| `text` | the memory itself |
| `kind` | `turn` · `preference` · `fact` · `handoff` · `transition` … |
| `role` | who produced it |
| `status` | `current` · `episodic` · `transition` · `retired` · `relation` |
| `fact_key` | `subject::slot`, or `None` for unkeyed points |
| `about_key` | for transitions: which fact this change describes |
| `valid_from` / `valid_to` | world time — when the fact was true |
| `tx_from` | transaction time — when we learned it |
| `retired_at` / `retired_by` | soft-retire bookkeeping |
| `verified` / `confidence` | caller-declared provenance (tri-state / string) |
| `instance` / `machine` / `user_id` / `session_id` | origin |

Point id is `sha256(text + payload)` — content-addressed, so an identical write
is idempotent. **Consequence worth internalizing:** when a point's payload
changes it lands under a new id, and anything referencing the old id dangles.
See `docs/LESSONS.md` §5 and `tools/audit_orphan_retired.py`.

### Status semantics

- **`current`** — a keyed record with no recorded supersession in its space.
  At most one per `fact_key`. This status alone cannot verify a live condition.
- **`episodic`** — unkeyed. The event log. Never superseded, only deduplicated.
- **`transition`** — a change record written automatically on supersession.
  `fact_key=None` (must never itself be superseded), `about_key` points at the
  fact that changed.
- **`retired`** — superseded or deduplicated. Hidden from `/recall` by default,
  fully visible via `/history` or `statuses=["retired"]`.
- **`relation`** — audit edges from the legacy conflict judge
  (`from_id` / `to_id` / `relation_type`). Out of the recall pool unless
  `include_relations=true`.

## Write path

```
POST /store
  ├─ _authz(token) ──────────── space is overridden here, not negotiated
  ├─ embed(text) ────────────── FAIL-CLOSED: down backend => 503, never a hash
  ├─ keyed? (subject && slot)
  │    ├─ yes ─ find current point with same fact_key
  │    │         ├─ retire it (status=retired, retired_at/by, valid_to)
  │    │         ├─ write the new point as current
  │    │         └─ write a transition point         (best effort, never blocks)
  │    └─ no ── dedup check (same kind, cos >= 0.985 or identical normalized text)
  │               └─ retire the older twin if matched
  └─ upsert
```

Everything after `embed` is fail-open: a failure is counted on `/health` and
stamped into the payload, but the write lands. The service is a fleet lifeline;
losing a user's correction is a worse outcome than storing it imperfectly.

## Read path

```
POST /recall
  ├─ _authz(token)
  ├─ targeted? (subject/slot/instance/user_id/statuses/include_retired)
  │    └─ yes -> pure payload filter, no pool blending (audit views stay clean)
  ├─ vector search, pool size = max(limit, rerank_topn) when reranking is armed
  ├─ status filter (default: hide retired; explicit `statuses` takes over)
  ├─ optional rerank (off | shadow | on)
  └─ optional `common` blend (only for plain semantic recalls)
        └─ appended at the tail when rerank is active — never resorted
```

Deterministic reads (`/facts`, `/history`, `/relations`, `/handoff`) never touch
the vector index at all. They are payload filters over keyword indexes, so
"what is X now" and "what was it before" are exact, not approximate.

## Multi-tenancy

`space_tokens.json`:

```json
{ "strict": true,
  "tokens": {
    "tok_a": {"space": "team-a", "instance": "agent-1"},
    "tok_admin": {"space": "*", "instance": "admin"}
  } }
```

`_authz(request, claimed_space)` returns the bound space and ignores the claim.
Admin tokens (`space="*"`) may address any space — that is how distillation and
audit tooling works. `strict:false` forces tokenless clients into `shared`
(legacy grace); `strict:true` rejects them. Unknown tokens are always rejected.
Counters `denied` / `legacy_shared` / `forced` are exposed on `/health`.

## The `common` lane

`space="common"` is a pool of de-identified operational knowledge that benefits
every tenant. The server blends up to `HM_COMMON_LIMIT` hits from it into plain
semantic recalls, above `HM_COMMON_MIN`.

Only an admin token can write to it (`tools/memshare_distill.py`); tenant tokens
are physically locked out by the same mechanism above. Blend failures are
fail-open — you just get your own pool — and counted.

## Client plugin

`plugin/deepmemo_plugin.py` is context-only: `get_tool_schemas()` returns `[]`.
It injects memory rather than offering the model a search tool.

Three properties matter more than the retrieval:

1. **Never raises into the agent loop.** Every network call is guarded.
2. **Never blocks the turn.** Writes go to a bounded queue drained by a daemon
   thread; a full queue drops rather than waits.
3. **Preserves the evidence for each hit.** The dashboard shows the source,
   timestamp, recorded status and cosine similarity. Similarity measures query
   relevance. Repeated retrieval adds no factual confidence. Treat transitions,
   retired records and distilled profiles as historical context.

Every nonempty query fetches fresh results, including after a miss. The two
retrieval lanes collapse duplicate records using full text, identity and origin.
Distinct versions of a slot are flagged before display quotas are applied.
Check the original sources and current evidence to resolve a disagreement.
Wording, rank and timestamps alone cannot settle it.

Initialize a separate provider per identity. Pass the real session ID to
`initialize`. If the ID becomes known later, call `initialize` again with that
ID before issuing reads and writes. An incoming callback cannot select the
bound session. A note whose metadata includes a different `session_id` is
discarded. For callbacks without an ID, drain the old callbacks before
switching sessions or keep one provider per session. Call `shutdown()` when
retiring a provider so its writer can exit after processing queued items.

Bind one identity for the lifetime of a provider. Calling `initialize` again with the
same identity supports a new session and resets hit counts, pending feedback and
the 60-second profile cache. After initialization, callbacks with a different
explicit session ID are ignored. A change of user, home, instance, space, token
or server disables that provider because some callbacks have no session ID.
Create a new provider for the new identity. The server still authorizes requests
against its token binding, including access to the shared recall lane.

Late responses from earlier sessions are discarded, including responses to
legacy direct calls. Only the newest concurrent profile request can populate
the cache. A failed refresh leaves the profile out of the prompt. If status
fields disagree, historical markers take precedence and ambiguous state is
flagged for review. Each queued write keeps its original identity and a JSON
snapshot of its data. Invalid JSON drops only that write.

A noise gate keeps pure greetings, placeholders and very short contentless turns
out of the store — the main pollution source for "everything goes in, so
everything looks like a memory".
