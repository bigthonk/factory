"""Compare ordered, pinned offers on two synthetic queues against cold admission."""

import json
from collections import Counter

from scheduling.pressure.gate import Work
from scheduling.quota.planner import Offer

from .gate import Reading, Scope
from .unclaimed import Candidate, UnclaimedGate


LIMITED = Scope("limited", "codex", "build", "short-1")
HEALTHY = Scope("healthy", "codex", "build", "short-1")


def queue(minute):
    offer = Offer("codex", "turns", 1)
    rows = []
    for repo in ("demo/apple", "demo/berry"):
        for number in range(1, 19):
            work = Work(repo, str(number), offer.provider, "build")
            scope = HEALTHY if work.identity == ("demo/berry", "18") else LIMITED
            allowed = minute < 2 or work.identity != ("demo/apple", "1")
            rows.append(Candidate(work, scope, offer, unclaimed=True, authorized=allowed))
    return rows


def compare(gate, minute, candidates, readings, revision, unchanged):
    calls = Counter()

    def check(scope):
        calls[scope] += 1
        return readings.get(scope)

    cold = [UnclaimedGate().scan(minute, [row], check, policy_revision=revision)[0]
            for row in candidates]
    baseline = sum(calls.values())
    calls.clear()
    bulk = gate.scan(minute, candidates, check, policy_revision=revision, unchanged=unchanged)
    checked = sum(calls.values())
    saved = sum(d.saved for d in bulk)
    if baseline != checked + saved or checked != sum(d.checked for d in bulk):
        raise AssertionError("local comparison accounting mismatch")

    def outcomes(decisions):
        return [(d.candidate, d.reason, d.retry_at) for d in decisions]

    return dict(minute=minute, cold=baseline, checked=checked, saved=saved,
                healthy_checks=calls[HEALTHY], reasons=dict(Counter(d.reason for d in bulk)),
                matching_decisions=outcomes(cold) == outcomes(bulk))


def replay():
    gate = UnclaimedGate()
    scans = []
    for minute in range(4):
        # No quota change at 1 or 2. At 2 a route rule changes for Apple alone.
        readings = {HEALTHY: Reading(HEALTHY, minute, "available", True)}
        if minute < 3:
            readings[LIMITED] = Reading(LIMITED, minute, "quota_exhausted", True, reset=5)
        else:
            readings[LIMITED] = Reading(LIMITED, minute, "available", True)
        scans.append(compare(gate, minute, queue(minute), readings,
                             "first" if minute < 2 else "second",
                             [LIMITED] if minute in (1, 2) else []))
    totals = {key: sum(scan[key] for scan in scans) for key in ("cold", "checked", "saved")}
    return dict(scans=scans, matching_decisions=all(s["matching_decisions"] for s in scans),
                provider_calls=0, **totals)


if __name__ == "__main__":
    report = replay()
    print(json.dumps(report, indent=2))
    if not report["matching_decisions"]:
        raise SystemExit("unclaimed decisions diverged")
