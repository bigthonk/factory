"""Trusted, isolated fixture. Only a fresh answer may supply the final decision."""
import hashlib
import json
import runpy
import sys
import time
from pathlib import Path


def get():
    raw = sys.stdin.buffer.readline(8193)
    if len(raw) > 8192 or not raw.endswith(b"\n"):
        raise ValueError
    return hashlib.sha256(raw).hexdigest(), json.loads(raw)


def main():
    script = Path(__file__).resolve().parents[3] / "workers/assignment_evidence/receiver.py"
    decide = runpy.run_path(str(script))["decide"]
    receipt, request = get()
    data = dict(request["untrusted"])
    print(json.dumps(dict(receipt=receipt, assigned=decide(data))), flush=True)
    # The launcher finishes the simulated build after the delivery receipt.
    if get()[1] != "built":
        raise ValueError
    print(json.dumps(dict(recheck=receipt, unchecked=decide(data))), flush=True)

    # Discard the old evidence even on a quiet run. A broken pipe or bad
    # reply cannot turn the unchecked comparison into a result.
    job = dict(workload=data["workload"])
    try:
        digest, reply = get()
        if reply["recheck"] != receipt:
            raise ValueError
        if reply["state"] == "ready" and reply["reason"] == "ok":
            job["memory_brief"] = reply["memory_brief"]
            job["memory_review"] = reply["memory_review"]
            if json.loads(job["memory_review"])["expires_at"] <= time.time():
                raise ValueError
        result = dict(receipt=digest, answer=decide(job))
    except (ValueError, KeyError, TypeError, OSError):
        result = dict(state="unavailable", answer=decide(dict(workload=data["workload"])))

    # Independent accounting can still finish after an unavailable check.
    work = json.loads(data["workload"])
    result["units"] = work["items"] * work["units_each"]
    print(json.dumps(result))


if __name__ == "__main__":
    main()
