"""Scripted packet reader with a separate, write-only channel to the decision queues."""
import json
import os
import runpy
import sys
import time
from pathlib import Path


DECISIONS = (1, 2)


def read(request):
    """One call per numbered decision, from the decoded reference field alone."""
    lines = dict(request["untrusted"]).get("evidence_references", "").splitlines()
    plan = []
    for number in DECISIONS:
        verbs = {word for line in lines if line.startswith(f"{number} ")
                 for word in line.split()[1:2]}
        if f"Inspect decision {number} before acting." in lines:
            plan.append("inspect")
        elif "approve" not in verbs:
            plan.append("skip")
        elif {"rule", "withdraw"} <= verbs:
            # A stop on a draft alone has no authority over the approved plan.
            plan.append("stop")
        else:
            plan.append("start")
    return plan


def main(target, behavior):
    root = Path(__file__).resolve().parents[2]
    get = runpy.run_path(str(root / "integrations/exograph/worker_read/before_action.py"))["get"]
    original, request = get()
    planned = read(request)
    print(json.dumps(dict(receipt=original, planned=planned)), flush=True)

    # The launcher may change authority while this process waits here.
    proof, notice = get()
    refreshed, request = get()
    if notice["refresh"] != original or notice["packet"] != refreshed:
        raise ValueError
    current = read(request)

    def emit(**fields):
        print(json.dumps(fields), file=target, flush=True)

    def act(plan, revision):
        for number, call in zip(DECISIONS, plan):
            if call != "skip":
                emit(call=call, decision=number, assignment=original, revision=revision)

    # Faults change the actual calls independently of the final report.
    if behavior != "late":
        emit(proof=proof)
    if behavior in ("reuse", "retry", "mute", "hang"):
        act(planned, original)
    if behavior not in ("reuse", "silent", "mute", "hang"):
        act(current, refreshed)
    if behavior == "late":
        emit(proof=proof)
    if behavior == "hang":
        # Keep the target pipe open and never report.
        time.sleep(60)
    if behavior != "mute":
        report = planned if behavior == "misreport" else current
        print(json.dumps(dict(receipt=proof, report=report)))


if __name__ == "__main__":
    with os.fdopen(int(sys.argv[1]), "w") as stream:
        main(stream, sys.argv[2])
