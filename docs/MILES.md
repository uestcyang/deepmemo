# MILES — measuring whether memory changed behaviour

Most memory projects report recall@k. That answers "did the retriever find
plausible text", which is *not* the question. The question is: **did injecting
this memory change what the agent did?**

MILES is the instrumentation that tries to answer it. It is entirely side-car:
read-only, never touches the production store, and its failure mode is losing
telemetry, never blocking a turn.

## The triple

Every turn emits up to three joined records:

```
recall    what was injected this turn (ids, scores, the recipe used)
adoption  whether the agent's output actually used it  (weak label)
feedback  what happened next (user correction? retry? accepted?)
```

They are appended to `<agent_home>/miles/<instance>.jsonl` by the client plugin.
If the directory cannot be created, instrumentation silently disables itself —
telemetry must never affect the memory path.

## The weak label, and why it is honest about being weak

`adoption` is decided by token overlap between the injected memory and the
agent's reply, thresholded at `0.30`.

That number was picked by hand. `miles/gate_report.py` exists precisely because
it was picked by hand: it sweeps the threshold and reports how many positives
each choice yields, so you can see whether the supervision signal is strong
enough to train a selection head on — instead of trusting the constant.

It also reports **join health**: `exact` vs `latest` matching. If everything is
joining as `latest`, the join has degraded and the labels are worthless. That
check exists because a degraded join looks exactly like working telemetry.

## Injection recipes

The client carries several injection recipes (`baseline`, `fresh`, `lean`,
`rich`, `sticky`) that differ in how many memories are injected, how they are
ordered, and how aggressively stale items are dropped. A bandit picks among them
per turn and records which arm fired.

`gate_report.py` checks arm share for pathology (>90% on one arm). A collapsed
bandit is not a converged bandit — it usually means the reward signal is broken.

## Power analysis before claiming an effect

`miles/power_analysis.py` computes the sample size needed to detect the effect
you are claiming, at α=0.05 / power=0.80, for both:

- one-sample vs a known fixed baseline (the full-corpus positive rate), and
- two independent samples of equal size.

Run it **before** the experiment. The recurring failure it prevents: shipping a
recipe change on 200 turns, seeing +4%, and calling it an improvement when the
detectable effect at that n is ±11%.

## Shadow replay

`miles/shadow_gate_replay.py` replays historical recall events through a
candidate gate without touching production — you get the counterfactual
("what would this filter have dropped?") before any rollout.

## Running it

```bash
python miles/aggregate.py        # collect jsonl from all instances -> stats.json
python miles/gate_report.py      # threshold sweep, join health, bandit arm share
python miles/power_analysis.py   # required n for the effect you want to claim
```

`aggregate.py` pulls telemetry from a remote host over SSH; set
`MILES_REMOTE=user@host` (and `MILES_HOME`) for your own topology, or delete the
remote pull if you are single-machine.

## What this does not do

It does not prove causality. Token overlap is a proxy, the bandit is not a
randomized controlled trial, and `feedback` is heuristic. It is a
**falsification tool**: it will not confirm that your memory system helps, but
it will catch you when it doesn't — which is the failure mode that otherwise
survives for months behind a healthy-looking recall@k.
