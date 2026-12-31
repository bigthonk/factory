"""One independent output check against a pinned, public synthetic probe."""

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Optional

from review.test_receipts.receipt import identifier, receipt
from workers.build_isolation import Artifact, Evidence, result_for, run


@dataclass(frozen=True)
class TestPlan:
    run_id: str
    claim: Artifact
    output: str


@dataclass(frozen=True)
class Attempt:
    plan: TestPlan
    launch: Evidence
    started_at: str
    ended_at: str
    record: Optional[str] = None


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def observe(source: Path, build: Artifact, plan: TestPlan, *, access: str) -> Optional[Attempt]:
    """Keep the test owner's claim separate from the builder's launch request."""
    if access != "public-synthetic" or not isinstance(plan, TestPlan):
        return None
    try:
        identifier(plan.run_id)
        identifier(plan.output)
    except ValueError:
        return None

    start = _now()
    launch = run(source, build, ["--check", plan.output], access=access)
    attempt = Attempt(plan, launch, start, _now())
    outcome = result_for(build, launch)
    if outcome not in ("passed", "failed") or result_for(plan.claim, launch) == "unknown":
        return attempt
    # Record what the test owner claims, even if it won't earn credit.
    return replace(attempt, record=_record(plan.claim, attempt, outcome))


def _record(artifact, attempt, outcome):
    plan = attempt.plan
    case = "emits:" + plan.output
    run = dict(run_id=plan.run_id, platform="linux", revision=artifact.revision)
    inventory = dict(run, suites={"probe": [case]})
    report = dict(run, suite="probe", selection="all",
                  started_at=attempt.started_at, ended_at=attempt.ended_at,
                  state="finished", results={case: outcome})
    try:
        with TemporaryDirectory() as directory:
            required = Path(directory) / "inventory.json"
            observed = Path(directory) / "report.json"
            required.write_text(json.dumps(inventory), encoding="utf-8")
            observed.write_text(json.dumps(report), encoding="utf-8")
            result = receipt(required, [observed])
        return json.dumps(dict(artifact=asdict(artifact), receipt=result), sort_keys=True)
    except (OSError, ValueError):
        return None


def verify(build: Artifact, attempt: Optional[Attempt], *, access: str) -> dict:
    """Reconcile an authorized attempt with the build currently under review."""
    def withheld(reason, verdict="unknown"):
        return dict(verdict=verdict, reason=reason, artifact=None, receipt=None)

    if access != "public-synthetic":
        return withheld("access")
    if attempt is None:
        return withheld("missing_attempt")
    if attempt.launch is None:
        return withheld("missing_launch")

    outcome = result_for(build, attempt.launch)
    if outcome == "incompatible":
        return withheld("build_mismatch", "incompatible")
    if outcome == "unknown":
        return withheld(attempt.launch.reason if attempt.launch.reason != "exit" else "provenance")

    claimed = result_for(attempt.plan.claim, attempt.launch)
    if claimed == "unknown":
        return withheld("provenance")
    if claimed == "incompatible":
        return withheld("claim_mismatch", "incompatible")

    # Reconstruct from the reviewed build and the actual exit. Compare the
    # whole local envelope, including the run, case, times and counts.
    expected = _record(build, attempt, outcome)
    if expected is None or attempt.record is None:
        return withheld("receipt_unavailable")
    if expected != attempt.record:
        return withheld("receipt_disagrees")
    record = json.loads(expected)
    if record["receipt"]["verdict"] != outcome:
        return withheld("receipt_disagrees")
    return dict(verdict=outcome, reason="exit", **record)
