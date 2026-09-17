# LESSONS — what production actually taught us

Every item below is a real incident that changed the code. They are ordered by
how much pain they caused. If you are building your own agent memory layer, this
is the highest-value file in the repo.

---

## 1. A model judging "is this a contradiction?" is worse than no judge

**What we built.** v3.3 put a local 4B model in the write path: for each
assertive unkeyed write, fetch top-k neighbours and classify
`contradict / refine / duplicate / unrelated`. `contradict` and `duplicate`
retired the old point.

**What actually happened**, measured 2026-09 over ~3 months of live traffic:

| Metric | Value |
|---|---|
| Judgements made | 934 |
| Accuracy evaluations ever run | **0** |
| Real memories retired by it | **75** (27 of them explicitly marked "never override") |
| Judgement failure rate, trailing 30d | 34% |
| Latency per judgement | 8–21 s (clients timed out at 6 s) |
| Median cosine when it said `duplicate` | 0.915 |
| Median cosine when it said `contradict` | 0.834 |

Those last two lines are the verdict. **It was not detecting factual conflict —
it was detecting textual similarity**, which cosine already gives you for free.
A sampled review found it mostly judged two conversation logs as "contradicting"
each other.

**The replacement is deterministic and boring:** same `kind` + unkeyed +
(normalized text identical OR cosine ≥ 0.985) → retire the older point. Fact
replacement goes exclusively through explicit `(subject, slot)` keys declared by
the writer. Zero model calls.

**The transferable rule:** if you put a model in a write path, ship an accuracy
evaluation with it. A regression suite that asserts "a judgement occurred" tests
nothing. Ours passed the whole time.

## 2. A fallback that returns plausible garbage is worse than an outage

The embedding client once had a hash fallback: if the backend was down, hash the
text into a vector. It looked fine. Nothing errored. Recall was blind for a full
day, because SHA-256 noise is shaped like a vector and scores like one.

Now `_embed` raises `EmbeddingDown` and the write is rejected — the single
fail-closed path in an otherwise fail-open service.

**Rule:** a degraded mode must be *distinguishable from success*, or it is not a
degraded mode, it is a silent corruption.

## 3. Separate "storage fail-open" from "observability fail-closed"

This service is a fleet lifeline: a flaky judge must never cost a user their
correction. So writes succeed anyway. But every degradation increments a counter
exposed on `/health`, and the payload is stamped (`conflict_check="failed"`).

Related, and subtler: **a judgement failure is not "no conflict."** The judge
returns `None` on failure and `{}` for "checked, nothing conflicts." Collapsing
those two into one falsy value gives you fail-open blindness that no monitor can
see.

## 4. Client-declared tenancy is not tenancy

`space` used to come from the client — a marker file, or the request body. One
plugin bug (a fallback path that dropped into the main pool) was enough to leak
one tenant's memories into another's recall.

Now the server holds `token → space`. A request with a known token can
**physically only** land in its bound space; the client's claim is advisory.
Admin tokens (`space="*"`) keep cross-pool access for distillation and audit.
The map hot-reloads on mtime.

**Rule:** if isolation matters, it has to be enforced on the side that does not
trust the other.

## 5. Content-addressed IDs make dangling pointers invisible

Point id = `sha256(text + full payload)`. When a point wins a supersession its
payload changes (`retired_by`, counters), so it lands under a **new** id — and
every pointer to the old id dangles.

We found **87 points** marked `retired` whose stated successor did not exist.
Worse than the count: `/recall` hides retired points by default, so those
memories were simply gone, and no health metric could show it. They were only
found by an audit that cross-checked pointers against reality
(`tools/audit_orphan_retired.py`).

**The trap inside the fix:** the first repair restored all 87. Re-checking by
*content* showed 12 had a byte-identical live twin and 28 more were ≥ 0.985
cosine — they *should* have been retired. Only 47 were genuine kills.

**Rule:** a broken pointer is a lead, not a verdict. Always re-derive the
judgement from content.

## 6. Recall thresholds must match your backend's actual scale

The plugin once used a *relative* floor (keep hits within ~0.05 of the best one).
That was a patch for a broken backend whose scores collapsed into 0.03–0.07.

With a healthy embedding model the scale has real dynamic range — measured:
same-topic ≈ 0.64, cross-topic ≈ 0.33, unrelated ≈ 0.19. So the floor went back
to absolute: `0.30` = noise, and if the best hit in a turn is below `0.42` the
dashboard tells the model the whole round matched weakly.

**Rule:** when you swap a backend, re-derive every threshold that was tuned
against the old one. Thresholds are backend-specific constants, not universal
truths.

## 7. Timeouts calibrated on an idle machine will fail on a busy one

Embedding timeout was hardcoded to 8 s. On a contended CPU box (TTS + training
competing for cores) a single embed measured 23–55 s. Fail-closed did exactly
what it was told and rejected every write.

The fix was not "add a hash fallback" (see §2). It was raising the ceiling to a
configurable `HM_EMBED_TIMEOUT_S=20`, fixing the CPU weighting at the systemd
layer, and keeping the rejection behaviour.

## 8. Self-reported resource usage is not resource usage

A reranker reported 1136 MiB of VRAM. `nvidia-smi` said **11724 MiB** — 10.3×
off. Every VRAM decision in `embedding/emb_server.py` therefore reads the
observed number, never the framework's own accounting.

The same file carries the follow-on lesson: a yielding policy needs
**hysteresis**. v1 checked only the startup threshold, so it yielded the GPU and
then immediately grabbed it back on the next request. Reclaim now needs a higher
watermark than yield, plus three consecutive confirmations.

## 9. Blending pools must not silently reorder a ranked list

Injecting hits from the shared `common` pool ended with a `sort(by score)`.
Harmless — until reranking was added, because the reranker only changes *order*,
not the `score` field. That sort reversed the reranker's entire verdict, exactly
in the case (pure semantic recall) where reranking was supposed to help most.

Now: reranking active → blended entries are appended at the end, never resorted.
Common entries were never reranked, so their scores are not comparable.

## 10. One blob of handoff state gets overwritten by whoever writes last

Handoff used to be a single snapshot, replaced wholesale. A thin update from one
agent would wipe the constraints and lessons another agent had accumulated.

Split into three independently keyed slots — `task`, `constraints`, `lessons`.
One POST writes one slot; the others are structurally write-protected.
`constraints` / `lessons` append (re-adding an entry moves it to the tail to
refresh recency), with an explicit `replace: true` escape hatch.

The `task` slot is gated on `done` and `next_gate` being non-empty. A handoff
that only says "in progress" is the failure this endpoint exists to prevent.

## 11. Make the *change event* retrievable, not just the values

Storing only old and new values answers "what is it now" and "what was it", but
"when did this change, and why" stays unanswerable by semantic recall — the
question is about an event that was never written down.

So every supersession also writes a `status="transition"` point:
*"[change · subject.slot] from «old» to «new» (date)"*, with `fact_key=None` (it
must never participate in supersession) and `about_key` pointing at the fact it
describes.

## 12. Show the model the conflict; don't hope it notices

When a recall returns several versions of the same `fact_key`, the client marks
them explicitly as *same-slot multiple versions* rather than listing them and
trusting the model to spot the contradiction. Injected context is a UI. Design
it like one.

---

## 13. Never hardcode a private wordlist

Two filters in this repo used to be regex literals in source: the topics banned
from the profile distiller, and the blocklist for the shared pool. Both were
filled with real values — a person's name, a family member's medical
vocabulary, the jargon of one specific business.

They survived three rounds of redaction before this was open-sourced. Those
passes were identifier substitutions — hostnames, paths, agent codenames — and a
medical wordlist contains none of those, so **not one rule matched it**. The
leak was not a missing entry in a substitution table; it was the wrong
instrument. Grepping for the words you already know about cannot find the words
you forgot.

Two rules came out of it:

1. **A blocklist is a list of exactly the strings you refuse to publish.**
   Keeping one in a repo is a category error, whether or not that repo is
   public today. Both lists now load at runtime from a file outside the tree
   (`DEEPMEMO_PROFILE_REDACT_FILE`, `DEEPMEMO_BLOCKLIST_FILE`). The repo ships
   `config/*.example.txt` templates that describe the *shape* and contain no
   real values, and `.gitignore` refuses the filled-in copies. Missing file =
   that filter is inactive; unreadable file = the tool exits rather than
   quietly running unfiltered.
2. **Deleting the source turn is not enough.** The distiller runs on a timer
   across the whole history, so anything still reachable in the audit chain is
   re-summarised on the next pass. A redaction filter has to sit in front of
   the model, not behind it.

The generalisation goes well beyond redaction: any list that is *specific to one
deployment* — tenant ids, owner identities, space→collection maps — belongs in
configuration. While it sits in source, every reader of the source gets a copy.

---

## Meta-lesson

Most entries above share one shape: **something failed, and every dashboard
stayed green.** The judge with no accuracy metric, the hash fallback, the
dangling pointers, the resorted rerank — all of them passed their tests.

The engineering rule that came out of it: *for every guard you add, write down
what it looks like when it fails silently, then add the counter that makes that
state visible.* If you cannot name that counter, you have not finished the
guard.
