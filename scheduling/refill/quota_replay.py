"""Compare cold and gated local refill on the same synthetic observations."""
import json
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context

from integrations.queue_export.example import example
from scheduling.pressure.gate import Work
from scheduling.quota.planner import Offer
from scheduling.resume_gate.gate import Claim, Gate, Reading
from .intake import Snapshot, refill


def fixture(minute):
    bundle = example()
    for project in bundle["projects"].values():
        for source in ("assignments", "prs", "dispatcher", "queue"):
            project[source]["observed"] = minute

    def candidate(repo, number, attempt, account, role="build"):
        work = Work(repo, f"work-{number:02}", "codex", role)
        return Claim(work, attempt, account, "window-1", Offer("codex", "turns", 1),
                     active=True, authorized=True, independent=role == "review")

    resumes = tuple(candidate("demo/apple", n, f"attempt-{n}", "limited",
                              "review" if n == 11 else "build") for n in range(12))
    backlog = (candidate("demo/berry", 0, "proposal-a", "limited"),
               candidate("demo/berry", 1, "proposal-b", "healthy"))
    return Snapshot(bundle, minute, resumes, backlog, build_slots=1, review_slots=1)


def compare(snapshot, minute, readings, gate, *, recoveries=(), limit=None):
    """Use only local readings. Count actual lookups separately on each path."""
    def run(**options):
        calls = 0

        def check(scope):
            nonlocal calls
            calls += 1
            return readings.get(scope)

        result = refill(snapshot, minute, check, **options)
        if calls != result["checks"]:
            raise AssertionError("lookup accounting mismatch")
        return result

    cold = run(limit=limit)
    gated = run(limit=limit, gate=gate, recoveries=recoveries)
    # Measure work lost to a short scan even if both paths hit the same bound.
    reference = run() if cold["stop"] == "limit" else cold

    def backlog(result):
        return {row["attempt"] for row in result["decisions"]
                if row["source"] == "backlog" and row["reason"] == "eligible"}

    missed = backlog(reference) - backlog(gated)
    unknown = any(result["gaps"] or any(row["reason"] == "unknown"
                                        for row in result["decisions"])
                  for result in (reference, gated))
    matches = None if gated["gaps"] else cold["decisions"] == gated["decisions"]
    return dict(minute=minute, cold=cold, gated=gated, matching_decisions=matches,
                audit_checks=0 if reference is cold else reference["checks"],
                confirmed_missed=sorted(missed),
                eligible_backlog_missed=None if unknown else len(missed))


def _pass(minute, state=None):
    gate = Gate() if state is None else Gate.restore(state)
    snapshot = fixture(minute)
    limited = snapshot.resumes[0].scope
    readings = {c.scope: Reading(c.scope, minute, "available", True)
                for c in snapshot.resumes + snapshot.backlog}
    notices = ()
    if minute < 62:
        readings[limited] = Reading(limited, minute, "quota_exhausted", True, reset=65)
    else:
        notices = (readings[limited],)
    row = compare(snapshot, minute, readings, gate, recoveries=notices)
    return row, gate.snapshot()


def replay():
    # Only the gate's JSON crosses the process boundary as scheduling state.
    with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as pool:
        first, state = pool.submit(_pass, 60).result()
    second, state = _pass(61, state)
    third, _ = _pass(62, state)
    rows = [first, second, third]
    return dict(passes=rows, restart_minute=61, model_calls=0,
                matching_decisions=all(row["matching_decisions"] for row in rows),
                cold_checks=sum(row["cold"]["checks"] for row in rows),
                gated_checks=sum(row["gated"]["checks"] for row in rows),
                skipped_checks=sum(row["gated"]["skipped_checks"] for row in rows))


if __name__ == "__main__":
    report = replay()
    print(json.dumps(report, indent=2))
    if not report["matching_decisions"]:
        raise SystemExit("refill decisions diverged")
