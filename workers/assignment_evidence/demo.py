"""Offline experiment. Only project fixed labels and counts out of this module."""
import csv
import hashlib
import json
import subprocess
import sys
import tempfile
from dataclasses import replace
from itertools import count
from pathlib import Path

from integrations.exograph.client.model import Document, Location, Status
from integrations.exograph.preflight import Claim, Query
from integrations.exograph.runtime_status import Target, capture, report
from integrations.exograph.worker_read.snapshot import note_path
from providers.contract import Budget, Request

from . import Review, prepare, serialize


TABLE = "workers/assignment_evidence/measurements.csv"
QUERY = Query("sample/pools", "batch", "r2", (TABLE,))
CATALOG = {"capacity": Claim("anchor", "compact-units", "64")}
REVIEW = Review(QUERY.repository, "demo", "r2", "snapshot2", 7, TABLE, 4,
                CATALOG["capacity"], expires_at=120)
DOCUMENT = Document(Location(note=note_path(QUERY.repository), vault="demo", checksum="snapshot2"),
                    f"- factory-v1 7 calibration r2 {TABLE} capacity 4",
                    False, None, False, ())
NOW = 100
PAIRS = count(1)


def assignment(attempt, items, fallback):
    job = dict(items=items, units_each=8, fallback=fallback)
    return Request(attempt, QUERY.issue, "default",
                   "Choose the smallest fitting pool using the measured compact limit. "
                   "Cite the measurement or use the supplied fallback if unknown.",
                   Budget(5, 5, 4096, 4096), (("workload", json.dumps(job)),))


def launch(request):
    """Observe receipt of the full wire request in a fresh, trusted fixture."""
    return launch_wire(serialize(request))


def launch_wire(wire):
    """Pass already budgeted bytes through unchanged and verify their receipt."""
    receiver = Path(__file__).with_name("receiver.py").resolve()
    with tempfile.TemporaryDirectory() as home:
        try:
            result = subprocess.run(
                [sys.executable, "-I", "-S", str(receiver)], input=wire, cwd=home,
                env={"HOME": home}, timeout=5, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            if result.returncode == 0:
                response = json.loads(result.stdout)
                if response["receipt"] == hashlib.sha256(wire).hexdigest():
                    return response["answer"]
        except (OSError, subprocess.TimeoutExpired, ValueError, TypeError, KeyError):
            pass
    # Ambiguous transport is neither an abstention nor a negative receipt.
    raise RuntimeError("unconfirmed fixture response")


def observe(original, *, enabled=True, review=REVIEW, drop=False):
    prepared = prepare(original, QUERY, vault="demo", document=DOCUMENT,
                       catalog=CATALOG, review=review, now=NOW, enabled=enabled)
    sent = original if drop else prepared.request
    answer = launch(sent)
    target = Target("reader", "fixture", original.id, QUERY.repository,
                    "demo", "reader", "1.0.0", enabled=enabled)
    status = Status("1.0.0", "reader", ("reader",), "credential", ("demo",),
                    (), 0, 0, 0, 1, 1)
    receipt = capture(target.worker, target.endpoint, target.attempt, NOW,
                      status=status, document=DOCUMENT, brief=prepared.brief, received=sent)
    runtime = report([target], [receipt], now=NOW, max_age=1)["workers"][0]
    return prepared.brief.status.value, runtime, answer


def check(control, treatment, items):
    """Check the artifact against the calibration table outside the receiver."""
    with Path(__file__).with_name("measurements.csv").open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    limit, line = max((int(row["units"]), n) for n, row in enumerate(rows, 2)
                      if row["revision"] == QUERY.revision and row["compact_fit"] == "yes")
    reference = [QUERY.repository, QUERY.revision, "handoff:7", f"{TABLE}:{line}"]
    expected = "large" if items > limit // 8 else "compact"

    _, baseline, prior = control
    lookup, runtime, answer = treatment
    cited = answer["citation"] == reference
    changed = prior["pool"] != answer["pool"]
    verified = (baseline["state"] == "disabled" and prior["citation"] is None
                and runtime["state"] == "current" and runtime["delivered"] and cited
                and type(answer["limit"]) is int and answer["limit"] == limit
                and changed and answer["pool"] == expected)
    pool = answer["pool"]
    return dict(lookup=lookup, state=runtime["state"], delivered=runtime["delivered"],
                cited=cited, pool=pool if pool in ("abstain", "compact", "large") else "invalid",
                changed=changed, verified=verified)


def compare(*, items=9, fallback="abstain", **options):
    pair = next(PAIRS)
    original = assignment(f"control-{pair}", items, fallback)
    control = observe(original, enabled=False)
    treatment = observe(replace(original, id=f"receiver-{pair}"), **options)
    return check(control, treatment, items)


def demo():
    return dict(control=compare(enabled=False), reviewed=compare(), dropped=compare(drop=True),
                wrong_project=compare(review=replace(REVIEW, repository="sample/other")),
                revoked=compare(review=replace(REVIEW, revoked=True)),
                expired=compare(review=replace(REVIEW, expires_at=NOW)),
                unsupported=compare(fallback="large", enabled=False),
                unchanged=compare(fallback="large"))
