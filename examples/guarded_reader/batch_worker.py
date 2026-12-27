"""Scripted receiver with a separate, write-only channel to the local queues."""
import json
import os
import runpy
import sys
import time
from pathlib import Path


def main(target, behavior):
    root = Path(__file__).resolve().parents[2]
    get = runpy.run_path(str(root / "integrations/exograph/worker_read/before_action.py"))["get"]
    decide = runpy.run_path(str(root / "workers/assignment_evidence/receiver.py"))["decide"]
    receipt, request = get()
    data = dict(request["untrusted"])
    assigned = decide(data)
    print(json.dumps(dict(receipt=receipt, assigned=assigned)), flush=True)
    if get()[1] != "built":
        raise ValueError
    print(json.dumps(dict(recheck=receipt, unchecked=assigned)), flush=True)

    digest, reply = get()
    if reply["recheck"] != receipt:
        raise ValueError
    current = dict(workload=data["workload"])
    if reply["state"] == "ready" and reply["reason"] == "ok":
        if json.loads(reply["memory_review"])["expires_at"] <= time.time():
            raise ValueError
        current.update(memory_brief=reply["memory_brief"], memory_review=reply["memory_review"])
    answer = decide(current)
    work = json.loads(data["workload"])
    batch = [work["units_each"]] * work["items"]

    def submit(choice):
        message = dict(assignment=receipt, revision=choice["citation"],
                       pool=choice["pool"], batch=batch)
        print(json.dumps(message), file=target, flush=True)

    # Faults change the actual submission independently of the final report.
    proof = json.dumps(dict(proof=digest))
    if behavior != "late":
        print(proof, file=target, flush=True)
    if behavior in ("reuse", "retry"):
        submit(assigned)
    if answer["pool"] != "abstain" and behavior not in ("reuse", "skip"):
        submit(answer)
    if behavior == "late":
        print(proof, file=target, flush=True)
    print(json.dumps(dict(receipt=digest, answer=answer, units=sum(batch))))


if __name__ == "__main__":
    with os.fdopen(int(sys.argv[1]), "w") as stream:
        main(stream, sys.argv[2])
