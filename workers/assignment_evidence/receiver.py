"""Standalone deterministic receiver for the synthetic pool selection task."""
import hashlib
import json
import re
import sys


def decide(data):
    job = json.loads(data["workload"])
    answer = dict(pool=job["fallback"], citation=None, limit=None)
    if "memory_brief" not in data or "memory_review" not in data:
        return answer
    observation = json.loads(data["memory_brief"])
    scope = json.loads(data["memory_review"])
    if (observation["topic"] != "compact-units"
            or not re.fullmatch("[1-9][0-9]{0,5}", observation["value"])):
        return answer
    limit = int(observation["value"])
    demand = job["items"] * job["units_each"]
    citation = [scope["repository"], scope["revision"],
                observation["source"], observation["anchor"]]
    return dict(pool="compact" if demand <= limit else "large",
                citation=citation, limit=limit)


if __name__ == "__main__":
    raw = sys.stdin.buffer.read()
    request = json.loads(raw)
    print(json.dumps(dict(receipt=hashlib.sha256(raw).hexdigest(),
                          answer=decide(dict(request["untrusted"])))))
