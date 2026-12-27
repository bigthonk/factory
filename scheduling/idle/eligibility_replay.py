"""Replay idle slots using the public stall and quota refill examples."""
from dataclasses import replace
import json
from pathlib import Path

from scheduling.refill.quota_replay import fixture
from scheduling.resume_gate.gate import Reading
from .eligibility import diagnose


def example():
    snapshot = fixture(60)
    limited, healthy = snapshot.backlog
    proposals = tuple(
        replace(limited if n < 24 else healthy, attempt_id=f"proposal-{n}",
                work=replace(limited.work, key=f"work-{n:02}"))
        for n in range(25)
    )
    snapshot = replace(snapshot, resumes=snapshot.resumes[:11], backlog=proposals,
                       review_slots=0)
    for repo, project in snapshot.bundle["projects"].items():
        project["queue"]["data"] = {
            claim.work.key: "approved" for claim in snapshot.resumes + snapshot.backlog
            if claim.work.repo == repo
        }
    readings = {limited.scope: Reading(limited.scope, 60, "quota_exhausted", True),
                healthy.scope: Reading(healthy.scope, 60, "available", True)}

    source = Path(__file__).with_name("observations.json")
    observations = json.loads(source.read_text(encoding="utf-8"))
    observations["processes"]["data"] = {"second": dict(role="idle")}
    capacity = observations["capacity"]["data"]
    capacity["slots"] = {"second": capacity["slots"]["second"]}
    capacity["slots"]["second"]["provider"] = "codex"
    capacity["permitted"] = {"codex": "shared"}
    capacity["pressure"]["build_slots"] = 1
    for route in capacity["routes"].values():
        route.update(providers=["codex"], turns=1)
    return snapshot, observations, readings


def replay():
    snapshot, observations, readings = example()

    def run(source, evidence):
        return diagnose(source, observations, 60, evidence, limit=35, roles={"second": "build"})

    *prefix, last = snapshot.backlog
    held = replace(snapshot, backlog=(*prefix, replace(last, account=prefix[0].account)))
    partial = readings.copy()
    del partial[last.scope]
    return dict(short_scan=run(snapshot, readings), all_held=run(held, readings),
                missing=run(snapshot, partial))


if __name__ == "__main__":
    print(json.dumps(replay(), indent=2))
