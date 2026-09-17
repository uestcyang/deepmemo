# PROTOCOL — endpoint contract

Base URL defaults to `http://127.0.0.1:8021`. All requests may carry
`X-Mem-Token: <token>`; the server maps that token to a space and **overrides**
any `space` in the body or query string.

Auth outcomes:

| Situation | `strict: true` | `strict: false` |
|---|---|---|
| Known token | bound to its space | bound to its space |
| Admin token (`space: "*"`) | may address any space | same |
| No token | `401` | forced into `shared` |
| Unknown token | `401` | `401` |

---

## `POST /store`

Write one memory point.

```jsonc
{
  "text": "Deploys go through the staging gate first.",  // required
  "space": "shared",            // server-authoritative; token wins
  "instance": "unknown",        // which agent instance wrote it
  "machine": "unknown",
  "user_id": "",
  "session_id": "",
  "role": "interaction",        // interaction | user | assistant | note ...
  "kind": "turn",               // turn | preference | fact | handoff | transition ...
  "metadata": {},

  // structured key — presence of BOTH turns this into a superseding fact write
  "subject": "",
  "slot": "",
  "supersede": true,            // keyed writes retire the prior `current` by default

  "verified": null,             // tri-state: null = not asserted
  "confidence": ""              // caller's self-reported high | med | low
}
```

Behaviour:

- **Keyed** (`subject` + `slot`): retires the previous `current` point with the
  same `(space, subject, slot)` and writes an extra `status="transition"` point
  describing the change. Pure payload-filter match — no similarity, no model.
- **Unkeyed**: stored as `status="episodic"`. Never superseded. This is the
  event log.
- **Deduplication** (unkeyed only, `HM_DEDUP=1`): same `kind` and (normalized
  text identical OR cosine ≥ `HM_DEDUP_MIN_COS`, default `0.985`, over the top
  `HM_DEDUP_TOPK` neighbours) retires the older point.
- `supersede:false` on a keyed write is **rejected** by default
  (`HM_KEYED_NOSUPERSEDE=reject`) because it silently produces two "current"
  facts for one slot. Set `warn` to allow it.

Errors: `EmbeddingDown` → `503`. This is the one fail-closed path; everything
else degrades and is counted on `/health`.

## `POST /recall`

Semantic retrieval.

```jsonc
{
  "query": "how do we ship?",   // required
  "space": "shared",
  "limit": 6,
  "instance": null,             // optional filters
  "user_id": null,
  "include_retired": false,     // default hides status=retired
  "include_relations": false,   // audit edges stay out of the pool by default
  "subject": null,              // targeted (non-semantic) lookup
  "slot": null,
  "kinds":   null,              // match ANY — dedicated low-volume lanes
  "roles":   null,              // match ANY
  "statuses": null              // match ANY; if given it OWNS visibility and
                                // include_retired no longer applies
}
```

Returns `{"results": [...]}`; each hit carries `score`, `text`, `kind`, `role`,
`instance`, `ts_iso`, `status`, `fact_key`, and the raw `payload`.

Notes:
- With `HM_COMMON_RECALL=1`, plain semantic recalls get up to `HM_COMMON_LIMIT`
  extra hits from the shared `common` pool (min score `HM_COMMON_MIN`). Targeted
  queries (`subject` / `slot` / `instance` / `user_id` / `statuses` /
  `include_retired`) are **not** blended — those feed audit and internal views
  and must stay pure.
- `kinds` / `roles` exist so a low-volume lane (e.g. `preference`, `handoff`)
  cannot be drowned out by the high-volume `turn` lane.

## `GET /facts`

`?space=&subject=&slot=&limit=100`

Deterministic listing of **current** keyed facts. No vectors. Answers
"what is X *now*".

## `GET /history`

`?space=&subject=&slot=`

Full timeline for one `(subject, slot)`: current + retired + the transition
records, ordered in time. Answers "what was it before, and why did it change".
Both `subject` and `slot` are required.

## `GET /relations`

`?space=&id=&limit=100&relation_type=`

Lists every relation edge a point participates in, **bidirectionally** — it is
found whether it is the `from_id` (the verdict written out) or the `to_id` (the
older point being arbitrated). Pure payload filter on keyword indexes;
deterministic, no vector search.

## `POST /handoff`

Structured task-state handoff between agents/sessions.

```jsonc
{
  "line": "project-x",          // required: the production line / task name
  "slot": "task",               // task (default) | constraints | lessons
  "done": "",                   // task slot: required by the gate
  "next_gate": "",              // task slot: required by the gate
  "blocked": "",                // empty = nothing blocking
  "context": "",                // key commands/paths so the next agent skips archaeology
  "items": [],                  // constraints/lessons: entries to append
  "replace": false,             // true = overwrite the whole slot (explicit escape hatch)
  "space": "shared", "instance": "unknown", "machine": "unknown", "session_id": ""
}
```

The `task` slot is gated: `done` and `next_gate` must be non-empty. This is
deliberate — a handoff that says "in progress" is the failure mode this endpoint
exists to prevent.

## `GET /handoff`

`?space=&line=`

No `line` → every line, every slot. With `line` → that line's three slots merged;
`facts[0]` remains the task-state snapshot so older readers keep working, with
`task` / `constraints` / `lessons` also exposed as structured fields.

## `GET /profile` · `POST /profile`

`GET ?space=` → `{"space", "profile"}`.
`POST {"space", "profile"}` → replaces that space's distilled user profile.
Both are space-locked: a tenant connection physically cannot read or write
another tenant's profile.

## `GET /health`

Returns counts and liveness, including: `ok`, `embed_ok`, per-collection point
counts, `dedup` counters (`ok` / `fails` / `retired` / `last_error`),
`dedup_on`, `dedup_min_cos`, conflict-judge state, `common` lane
`served` / `fails`, rerank mode, and the auth counters
(`denied` / `legacy_shared` / `forced`).

Design rule: anything that degrades silently in the write path **must** surface
a counter here. Fail-open storage, fail-visible health.
