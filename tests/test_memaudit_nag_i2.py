#!/usr/bin/env python3
"""Two things are checked here, and only the first belongs to this project.

1. `_red_key` stability (ours): the alert identity for a RED finding must depend
   on WHICH fact_key is broken, not on how many points happen to be duplicated
   right now — otherwise the same ongoing problem looks like a brand-new issue
   every round and re-pushes forever.

2. Alert backoff (an optional external alert sink): new issue -> push now, recurring ->
   1/3/7-day backoff with a round counter, cleared -> one receipt then silence.
   That component is NOT part of DeepMemo; if it is absent the probe falls back
   to a print-only stub and this half is skipped rather than faked.
"""
import os as _os
_REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))

import importlib.util
import inspect
import tempfile
from datetime import datetime, timedelta

spec = importlib.util.spec_from_file_location(
    "m", _os.path.join(_REPO, "tools", "memaudit_probe.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

# --- 1. ours: alert identity is per fact_key, not per occurrence count -------
assert m._red_key('I2 c fact_key="x" 有 2 条 current: a,b') == \
       m._red_key('I2 c fact_key="x" 有 3 条 current: c,d,e')
assert m._red_key('I2 c fact_key="x" 有 2 条 current: a,b') != \
       m._red_key('I2 c fact_key="y" 有 2 条 current: a,b')
print("PASS 2/2 _red_key assertions")

# --- 2. host component: skip cleanly when it is not installed ----------------
if "state_dir" not in inspect.signature(m.Nag.__init__).parameters:
    print("SKIP backoff assertions — external alert sink not "
          "installed; memaudit_probe is using its print-only fallback.")
    raise SystemExit(0)

clock = [datetime(2026, 8, 3)]
with tempfile.TemporaryDirectory() as td:
    def nag():
        return m.Nag("test", state_dir=td, clock=lambda: clock[0], push_dry=True)

    issue = {m._red_key("I2 c fact_key=x 有 2 条 current: a,b"): "I2 x"}
    n = nag()
    assert n.report(issue, title="x")[0]
    assert n.state["issues"][next(iter(issue))]["rounds"] == 1

    clock[0] += timedelta(days=7)
    n = nag()
    assert n.report(issue, title="x")[0]
    assert n.state["issues"][next(iter(issue))]["rounds"] == 2

    clock[0] += timedelta(days=7)
    n = nag()
    assert n.report({}, title="x", all_clear="GREEN")[0]   # one clear receipt

    n = nag()
    assert not n.report({}, title="x")[0]                  # then silence
print("PASS 6/6 backoff assertions")
