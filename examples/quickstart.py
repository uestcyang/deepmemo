#!/usr/bin/env python3
"""End-to-end walkthrough of the four behaviours that make DeepMemo different.

Run against a live stack (qdrant + embedding backend + service):

    python examples/quickstart.py                       # defaults to :8021
    DEEPMEMO_URL=http://host:8021 DEEPMEMO_TOKEN=... python examples/quickstart.py

It writes into space "demo" (or DEEPMEMO_SPACE) and leaves the data in place so
you can poke at it afterwards.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

URL = os.getenv("DEEPMEMO_URL", "http://127.0.0.1:8021").rstrip("/")
SPACE = os.getenv("DEEPMEMO_SPACE", "demo")
TOKEN = os.getenv("DEEPMEMO_TOKEN", "")
HDRS = {"Content-Type": "application/json"}
if TOKEN:
    HDRS["X-Mem-Token"] = TOKEN


def call(method, path, payload=None, **query):
    url = URL + path
    if query:
        url += "?" + urllib.parse.urlencode(query)
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=HDRS, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        print("  HTTP %s: %s" % (e.code, e.read()[:200].decode("utf-8", "replace")))
        raise



def head(n, title):
    print("\n%s %d. %s %s" % ("=" * 8, n, title, "=" * 8))


# ---------------------------------------------------------------- 0. health
health = call("GET", "/health")
print("service ok=%s  embed_ok=%s" % (health.get("ok"), health.get("embed_ok")))
if not health.get("embed_ok"):
    print("embedding backend is down — /store will fail closed by design.")
    sys.exit(1)

# ------------------------------------------------- 1. keyed fact supersession
head(1, "keyed fact: a new value deterministically retires the old one")
call("POST", "/store", {"text": "Deploys go straight to production.",
                        "space": SPACE, "subject": "deploy", "slot": "policy",
                        "kind": "preference"})
time.sleep(0.5)
call("POST", "/store", {"text": "Deploys must pass the staging gate first.",
                        "space": SPACE, "subject": "deploy", "slot": "policy",
                        "kind": "preference"})

facts = call("GET", "/facts", None, space=SPACE, subject="deploy", slot="policy")
current = [f.get("text") for f in facts.get("facts", [])]
print("current value(s):", current)
print("-> exactly one current fact per (subject, slot):", len(current) == 1)

# ------------------------------------------------------ 2. history + transition
head(2, "history: what was it before, and when did it change")
hist = call("GET", "/history", None, space=SPACE, subject="deploy", slot="policy")
for row in hist["timeline"]:
    print("  [%s] %s" % (row.get("status"), (row.get("text") or "")[:70]))
print("-> the retired value is still there; nothing was deleted.")

# --------------------------------------------------------- 3. semantic recall
head(3, "recall: semantic search hides retired points by default")
hits = call("POST", "/recall", {"query": "how do we ship code?",
                                "space": SPACE, "limit": 5})["results"]
for h in hits:
    print("  %.3f  [%s] %s" % (h.get("score") or 0, h.get("status"),
                               (h.get("text") or "")[:60]))

hits_all = call("POST", "/recall", {"query": "how do we ship code?", "space": SPACE,
                                    "limit": 5, "include_retired": True})["results"]
print("-> %d hits by default, %d with include_retired=True"
      % (len(hits), len(hits_all)))

# ------------------------------------------------------ 4. episodic vs keyed
head(4, "unkeyed writes accumulate; they are the event log")
for line in ["Investigated the 03:00 pager alert.",
             "Root cause was a stale DNS entry."]:
    call("POST", "/store", {"text": line, "space": SPACE, "kind": "turn"})
ep = call("POST", "/recall", {"query": "pager alert", "space": SPACE,
                              "limit": 5, "kinds": ["turn"]})["results"]
print("episodic hits:", len(ep))
print("-> unkeyed points are never superseded, only deduplicated.")

print("\ndone. data left in space=%r for inspection." % SPACE)
