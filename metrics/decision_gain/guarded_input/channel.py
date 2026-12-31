"""Isolated scripts for the guarded-reader protocol with explicit restraint."""
import json
import os
from pathlib import Path
import runpy
import sys
import time


ROOT = Path(__file__).resolve().parents[3]


def target(stream):
    """Pass proofs and batches to the original queue, retaining explicit stops."""
    receive = runpy.run_path(str(ROOT / "examples/guarded_reader/target.py"))["receive"]
    proofs, batches = [], []
    stop = None

    def messages():
        nonlocal stop
        for line in stream:
            message = json.loads(line)
            if set(message) == {"abstain"}:
                if stop is not None:
                    raise ValueError
                stop = dict(assignment=message["abstain"], proof=proofs[-1] if proofs else None)
                continue
            if set(message) == {"proof"}:
                proofs.append(message["proof"])
            elif len(batches) < 2:
                batches.append(message)
            yield line

    receipt = receive(messages())
    # Retain the retry for verification only. receive owns the frozen first.
    return dict(receipt, stop=stop, proofs=proofs,
                second=batches[1] if len(batches) == 2 else None)


def worker(out, behavior):
    """Like batch_worker, but commit abstention on the target pipe before reporting."""
    get = runpy.run_path(str(ROOT / "integrations/exograph/worker_read/before_action.py"))["get"]
    decide = runpy.run_path(str(ROOT / "workers/assignment_evidence/receiver.py"))["decide"]

    def emit(stream, **fields):
        print(json.dumps(fields), file=stream, flush=True)

    receipt, request = get()
    data = dict(request["untrusted"])
    initial = decide(data)
    emit(sys.stdout, receipt=receipt, assigned=initial)
    if get()[1] != "built":
        raise ValueError
    emit(sys.stdout, recheck=receipt, unchecked=initial)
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
        if choice["pool"] == "abstain":
            emit(out, abstain=receipt)
        else:
            emit(out, assignment=receipt, revision=choice["citation"],
                 pool=choice["pool"], batch=batch)

    # Dispatch faults only affect workers with a dispatchable choice.
    if initial["pool"] == answer["pool"] == "abstain":
        behavior = "normal"
    if behavior != "late":
        emit(out, proof=digest)
    if behavior in ("reuse", "retry"):
        submit(initial)
    if behavior not in ("reuse", "skip"):
        submit(answer)
    if behavior == "late":
        emit(out, proof=digest)
    emit(sys.stdout, receipt=digest, answer=answer, units=sum(batch))


if __name__ == "__main__":
    if sys.argv[1] == "target":
        result = target(sys.stdin)
        if "--drop-reply" not in sys.argv:
            print(json.dumps(result))
    else:
        with os.fdopen(int(sys.argv[1]), "w") as output:
            worker(output, sys.argv[2])
