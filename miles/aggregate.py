#!/usr/bin/env python3
"""MILES 三元组数据聚合器(每日 cron)。
把各 agent 实例的 miles/*.jsonl 汇集到 ~/.deepmemo/miles/incoming/<machine>/,
统计 recall/adoption/feedback 量、join 质量、overlap 分布,写 stats.json。
纯只读拉取+本地统计,绝不动生产 qdrant/mem 服务。"""
import glob, json, os, subprocess, time

BASE = os.path.expanduser(os.getenv("MILES_HOME", "~/.deepmemo/miles"))
INC = os.path.join(BASE, "incoming")
# Optional second machine whose agent instances also emit telemetry.
# Unset (the default) => single-machine setup, the remote pull is skipped.
REMOTE = os.getenv("MILES_REMOTE", "").strip()


def pull_remote():
    """Read-only SSH pull of telemetry from the other machine. Best effort:
    any failure prints and returns — telemetry must never block the report."""
    if not REMOTE:
        return
    dst = os.path.join(INC, "remote"); os.makedirs(dst, exist_ok=True)
    # 客户端侧:default 在 ~/.deepmemo/miles/,profile bot 在 profiles/*/miles/(有则拉)
    cmd = ("find ~/.deepmemo/miles ~/.deepmemo/profiles/*/miles -name '*.jsonl*' "
           "2>/dev/null | head -40")
    try:
        r = subprocess.run(["ssh", "-o", "ConnectTimeout=10", REMOTE, cmd],
                           capture_output=True, text=True, timeout=30)
        for path in (r.stdout or "").split():
            name = os.path.basename(path)
            subprocess.run(["scp", "-q", f"{REMOTE}:{path}", os.path.join(dst, name)],
                           timeout=60)
    except Exception as e:
        print("remote pull failed:", e)

def pull_local():
    dst = os.path.join(INC, "host"); os.makedirs(dst, exist_ok=True)
    for path in glob.glob(os.path.expanduser("~/.deepmemo/miles/*.jsonl*")):
        subprocess.run(["cp", path, os.path.join(dst, os.path.basename(path))])

def stats():
    st = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "per_instance": {}, "totals":
          {"recall": 0, "adoption": 0, "feedback": 0, "cands": 0, "exact_join": 0,
           "latest_join": 0, "labels_pos_030": 0, "labels_all": 0}}
    for path in glob.glob(os.path.join(INC, "*", "*.jsonl")):
        for line in open(path, encoding="utf-8", errors="replace"):
            try:
                r = json.loads(line)
            except Exception:
                continue
            inst = r.get("instance", "?")
            pi = st["per_instance"].setdefault(inst, {"recall": 0, "adoption": 0, "feedback": 0})
            t = r.get("type")
            if t in pi:
                pi[t] += 1
                st["totals"][t] += 1
            if t == "recall":
                st["totals"]["cands"] += len(r.get("cands") or [])
            elif t == "adoption":
                st["totals"]["exact_join" if r.get("join") == "exact" else "latest_join"] += 1
                for l in r.get("labels") or []:
                    st["totals"]["labels_all"] += 1
                    if (l.get("overlap") or 0) >= 0.30:
                        st["totals"]["labels_pos_030"] += 1
    with open(os.path.join(BASE, "stats.json"), "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    print(json.dumps(st, ensure_ascii=False))

if __name__ == "__main__":
    pull_remote(); pull_local(); stats()
