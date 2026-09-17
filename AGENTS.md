# AGENTS.md — orientation for AI agents working in this repo

You are probably here to (a) integrate DeepMemo into an agent, or (b) change it.
This file is the map. Read it fully before editing; it is ~5 minutes and will
stop you from breaking invariants that exist for non-obvious reasons.

## TL;DR

DeepMemo is an HTTP memory service (FastAPI + qdrant + any OpenAI-compatible
embedding endpoint) plus a client plugin that auto-injects recalled memories into
each agent turn. Facts are keyed by `(space, subject, slot)` and superseded
**deterministically**. Nothing is ever deleted — superseded points are soft
retired and remain queryable.

## Repo map

```
server/service.py            THE service. 10 endpoints. Start here.
server/qdrant_config.yaml    vector store config

plugin/deepmemo_plugin.py    client: auto-recall, dashboard rendering, async writes
                             ~1000 lines. Context-only: exposes NO tools by design.

embedding/emb_server.py      OpenAI-compatible /v1/embeddings, GPU + VRAM yielding
embedding/emb_server_cpu_minimal.py   the 68-line CPU original; read this first
embedding/migrate_cpu.py     re-embed an existing collection into a new backend
embedding/reembed.py         bulk re-embed helper
embedding/recover.py         restore points from a JSON backup

tools/distill_profile.py     turns -> persistent user profile (LLM-assisted)
tools/memshare_distill.py    promote de-identified operational knowledge into `common`
tools/memaudit_probe.py      health probe: orphan points, schema drift, red flags
tools/audit_orphan_retired.py  finds points retired by a successor that no longer exists
tools/migrate_v3.py          v2 -> v3 schema migration
tools/memstack_watchdog.sh   keeps qdrant/service/embedding alive

config/*.example.txt         templates for the two deployment-specific wordlists
                             (redaction + blocklist). Fill them in OUTSIDE the
                             tree; the real ones must never be committed.

miles/                       behaviour-change measurement (see docs/MILES.md)
tests/                       regression suites v32..v37 — run these before you claim done
```

## Invariants — do not break these

1. **The write path never raises into the agent loop.**
   `/store` failures degrade and count; they do not reject. Exception: embedding
   failure is fail-closed (`EmbeddingDown`). A hash fallback would silently
   poison the vector space, which is worse than a visible outage.

2. **`space` is server-authoritative.**
   `_authz(request, space)` maps a token to its bound space and **overrides**
   whatever the client claimed. Never add a path that trusts client-supplied
   `space`. This exists because a client bug once leaked one tenant into another.

3. **Keyed facts are singleton slots.**
   A `(subject, slot)` write retires the prior `current`. If you want
   accumulation, write **unkeyed** (`kind="turn"`, no subject/slot).
   `HM_KEYED_NOSUPERSEDE=reject` (default) refuses keyed writes that declare
   `supersede=false`, because that combination silently creates duplicate
   "current" facts.

4. **Retire, never delete.**
   `status` ∈ `current | episodic | transition | retired | relation`.
   If you add a status, update: `/recall` default filtering, `/history`, the
   audit probe, and the regression suites. All four.

5. **No LLM in the write path by default.**
   `HM_CONFLICT_LLM=0` is the default since v3.13. See `docs/LESSONS.md` §1 for
   the evidence that killed it. If you re-enable a model judge, you must also
   ship an accuracy evaluation — the previous one ran 934 judgements without one.

6. **Deduplication is deterministic.**
   Same `kind`, unkeyed, and (normalized text identical OR cosine ≥
   `HM_DEDUP_MIN_COS`). No model.

## How to run the tests

The regression suites talk to a **live** service and create/destroy their own
throwaway collection per process (`deepmemo_regtest_v3x_<pid>`), so they are
safe to run concurrently but **do need the stack up**.

```bash
# stack up first: qdrant, embedding server, service on :8021
python tests/regression_v32.py   # conflicting-memory supersession
python tests/regression_v33.py   # keyed facts + transitions
python tests/regression_v34_handoff_slots.py
python tests/regression_v35_relations.py
python tests/regression_v37_dedup_deterministic.py   # deterministic dedup
python tests/test_keyed_nosupersede_i2.py            # static check, no service needed
```

Endpoints are configurable so you can point the suite at a throwaway instance
instead of production:

```bash
export DEEPMEMO_URL=http://127.0.0.1:8029
export HM_COLLECTION=scratch          # test collections inherit this prefix
export HM_TOKENS_PATH=/tmp/tokens.json
export HM_QDRANT_URL=http://127.0.0.1:6333
```

Two things that will bite you on a **fresh** deployment:

- `regression_v32.py` pre-checks `/health?space=<its space>`, and that endpoint
  returns `ok:false` when the space's collection does not exist yet. On a brand
  new store, write one point into that space first (any `/store` call creates
  the collection), then run it. This is pre-existing behaviour, not a bug in the
  test — but it looks like "service unhealthy" and will send you the wrong way.
- In `strict:true` mode the suite needs an admin token (`space:"*"`) present in
  `HM_TOKENS_PATH`, otherwise every call is 401.

`tests/test_keyed_nosupersede_i2.py` and `tests/test_memaudit_nag_i2.py` need no
running service. The second one skips its backoff half when the host alerting
component is absent — that is expected, and it says so rather than passing
silently.

## Configuration surface

All via environment variables, all with defaults. The ones you actually need:

| Env | Default | Meaning |
|---|---|---|
| `HM_QDRANT_URL` | `http://127.0.0.1:6333` | vector store |
| `HM_EMBEDDING_URL` | `http://127.0.0.1:8011/v1` | OpenAI-compatible embeddings |
| `HM_COLLECTION` | `deepmemo` | base collection name; spaces get `_<space>` suffix |
| `HM_VECTOR_SIZE` | `1024` | must match your embedding model |
| `HM_TOKENS_PATH` | `~/.deepmemo/space_tokens.json` | token → space map, hot-reloaded |
| `HM_EMBED_TIMEOUT_S` | `20` | raise it if embedding runs on a contended CPU |
| `HM_CONFLICT_LLM` | `0` (off) | legacy model-based conflict judge |
| `HM_COMMON_RECALL` | `1` | blend the shared `common` pool into plain recalls |
| `HM_KEYED_NOSUPERSEDE` | `reject` | `warn` to allow keyed non-superseding writes |
| `DEEPMEMO_RERANK_MODE` | `off` | `shadow` / `on` to enable the reranker hook |
| `DEEPMEMO_PROFILE_REDACT_FILE` | `~/.deepmemo/profile_redact.txt` | topics the profile distiller must never see |
| `DEEPMEMO_BLOCKLIST_FILE` | `~/.deepmemo/blocklist.txt` | hard stop list for the shared-pool distiller |
| `DEEPMEMO_SPACE_OWNERS` | `{}` | JSON, `space` → who that profile is about |
| `DEEPMEMO_DISTILL_SPACES` | `{"shared":"deepmemo"}` | JSON, `space` → collection, for the distiller |

**The two wordlist files are deliberately absent from this repo.** A blocklist
is a list of exactly the strings you refuse to publish, so committing a
filled-in one defeats its own purpose — we shipped a real one once, see
`docs/LESSONS.md` §13. Copy the templates from `config/*.example.txt`, fill
them in outside the tree, and keep them there.

`space_tokens.json`:

```json
{ "strict": true,
  "tokens": {
    "<random-token>": {"space": "team-a", "instance": "agent-1"},
    "<admin-token>":  {"space": "*",      "instance": "admin"}
  } }
```

`strict: false` grants tokenless clients a legacy grace period that forces them
into `shared`; `strict: true` returns 401. Unknown tokens are always 401.

## If you are integrating, not modifying

Minimum viable client is two calls — you do **not** need the plugin:

```python
requests.post(f"{URL}/store",  json={"text": t, "space": s, "kind": "turn"},
              headers={"X-Mem-Token": TOKEN})
hits = requests.post(f"{URL}/recall", json={"query": q, "space": s, "limit": 6},
                     headers={"X-Mem-Token": TOKEN}).json()["results"]
```

Read `plugin/deepmemo_plugin.py` for the parts that are harder than they look:
never blocking the turn (writes go to a daemon thread with a bounded queue),
rendering hits as a dashboard the model will actually use, and flagging
`⚡same-slot multiple versions` instead of hoping the model notices the conflict.

## Style expectations in this codebase

- Comments explain **why**, and usually cite the incident that forced the change.
  Keep that habit. A comment that only restates the code is noise.
- Every guard states its failure mode: fail-open or fail-closed, and what gets
  counted when it trips.
- New behaviour ships with a regression test that would have caught the original
  bug. "It works on my machine" is not a verdict.
