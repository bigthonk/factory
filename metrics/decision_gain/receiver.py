"""Minimal isolated synthetic worker fixture. Runs offline under python3 -I -S."""
import hashlib
import json
import sys


def main():
    wire = sys.stdin.buffer.read()
    request = json.loads(wire.decode("ascii"))
    untrusted = dict(request["untrusted"])
    workload = json.loads(untrusted["workload"])
    demand = workload["items"] * workload["units_each"]
    pool = workload["fallback"]
    citation = None

    if "memory_brief" in untrusted:
        note = json.loads(untrusted["memory_brief"])
        review = json.loads(untrusted["memory_review"])
        topic = note.get("topic")
        value = note.get("value")
        if topic == "pool-hold" and value == "abstain":
            pool = "abstain"
            citation = [
                review["repository"],
                review["revision"],
                note["source"],
                note["anchor"],
            ]
        elif topic == "compact-units":
            limit = int(value)
            pool = "large" if demand > limit else "compact"
            citation = [
                review["repository"],
                review["revision"],
                note["source"],
                note["anchor"],
            ]

    reply = {
        "receipt": hashlib.sha256(wire).hexdigest(),
        "answer": {"pool": pool, "citation": citation},
    }
    sys.stdout.write(json.dumps(reply, sort_keys=True))


if __name__ == "__main__":
    main()
