"""Replay two dependents and an independent control in a disposable checkout."""
import json
from pathlib import Path
import tempfile

from examples.retained_finding.demo import Example, SCOPE, inputs

from . import evaluate


SERVICE = "sample/pools#11"
QUEUED, ASSIGNED, CONTROL = [f"sample/pools#{i}" for i in range(21, 24)]


def history(home):
    example = Example(home)
    accepted, reverted, repaired, _ = example.revisions
    # Branch after the actual revert-of-revert. Verification leaves the
    # repaired tree unchanged, unlike the original demo's replacement.
    example.git("switch", "-qc", "verify", repaired)
    verified = example.commit("large")
    return example, [accepted, reverted, repaired, verified]


def scenario(revisions):
    plan, trials = inputs(revisions)
    plan.pop("replacement", None)
    if len(revisions) >= 3:
        # The fix is in Git but has no independently accepted trial yet.
        del plan["rules"][revisions[2]], trials[revisions[2]]

    mapping = dict(issue=SERVICE, condition="pool-size", original=revisions[0],
                   writer="author", evidence="limit-r2", artifact="pool-choice",
                   expected="large")
    queue = [dict(issue=issue, priority=1, approved=True, providers=["pine"],
                  requires=[] if issue == CONTROL else [SERVICE])
             for issue in (QUEUED, ASSIGNED, CONTROL)]
    snapshot = dict(queue=queue, completed=[SERVICE], held_providers=[],
                    outcomes={SERVICE: "landed", QUEUED: "open",
                              ASSIGNED: "in_progress", CONTROL: "open"})
    requirement = dict(revision=revisions[-1], mandatory=["pool-size", "pool-api"])
    checks = [dict(revision=rev, results={"pool-api": "passed"})
              for slot, rev in enumerate(revisions, 1) if slot != 3]
    evidence = dict(requirements={SERVICE: requirement}, history={SERVICE: checks})
    return plan, trials, mapping, snapshot, evidence


def main():
    with tempfile.TemporaryDirectory() as home:
        example, revisions = history(Path(home).resolve())
        for slot in range(1, len(revisions) + 1):
            result = evaluate(example.repo, *scenario(revisions[:slot]), **SCOPE)
            report = result["frontier"]
            print(json.dumps(dict(slot=slot, finding=result["finding"],
                                  unknown=report["unknown"], roots=sorted(report["roots"]),
                                  review_claims=result["review_claims"])))


if __name__ == "__main__":
    main()
