"""Compare the same synthetic queue with and without retained refusals."""

import json
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context

from scheduling.pressure.gate import Work
from scheduling.quota.planner import Offer

from .gate import Claim, Gate, Reading


def queue():
    offer = Offer("codex", "turns", 1)
    return [
        Claim(Work("sample", str(i), offer.provider, "review"), f"attempt-{i}",
              "limited" if i <= 20 else "healthy", "short-1", offer,
              active=True, authorized=True, independent=True)
        for i in range(1, 22)
    ]


def observation(scope, minute):
    if scope.account == "healthy" or minute >= 10:
        return Reading(scope, minute, "available", True)
    # The old estimate survives the reset, then disappears until minute nine.
    reset = 3 if minute <= 3 else None if minute < 9 else 14
    return Reading(scope, minute, "quota_exhausted", True, reset)


def _segment(minutes, snapshot=None):
    gate = Gate() if snapshot is None else Gate.restore(snapshot)
    claims = queue()
    rows = []
    for minute in minutes:
        checks = []

        def check(scope):
            checks.append(scope.account)
            return observation(scope, minute)

        baseline = [Gate().scan(minute, [claim], check)[0] for claim in claims]
        before = len(checks)
        checks.clear()
        changes = [observation(claims[0].scope, minute)] if minute == 10 else []
        decisions = gate.scan(minute, claims, check, recoveries=changes)
        saved = sum(d.saved for d in decisions)
        matches = ([(d.claim, d.reason) for d in baseline]
                   == [(d.claim, d.reason) for d in decisions])
        if before != len(checks) + saved:
            raise AssertionError("check accounting mismatch")
        rows.append(dict(minute=minute, baseline=before, checked=len(checks), saved=saved,
                         healthy_checks=checks.count("healthy"), matching_decisions=matches,
                         eligible=[d.claim.attempt_id for d in decisions if d.reason == "eligible"]))
    return rows, gate.snapshot()


def replay():
    # The first dispatcher exits before its successor reads the JSON handoff.
    with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as pool:
        first, snapshot = pool.submit(_segment, range(2)).result()
    rest, _ = _segment(range(2, 12), snapshot)
    rows = first + rest
    totals = {key: sum(row[key] for row in rows)
              for key in ("baseline", "checked", "saved", "healthy_checks")}
    return dict(scans=rows, restart_minute=2,
                matching_decisions=all(row["matching_decisions"] for row in rows),
                model_calls=0, **totals)


if __name__ == "__main__":
    report = replay()
    print(json.dumps(report, indent=2))
    if not report["matching_decisions"]:
        raise SystemExit("claim or eligibility mismatch")
