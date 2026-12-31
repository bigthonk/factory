"""Synthetic retry investigation and later file-handling choices."""
import argparse
from dataclasses import replace
import hashlib
import json

from examples.proposal_roundtrip.roundtrip import EXECUTOR_ID
from experiments.proposal_intake.__main__ import POLICY, PREMISE, SOURCES
from experiments.proposal_intake.intake import check
from experiments.proposal_intake.release import Access, Approval, Result
from experiments.repeat_guard.guard import Proposal, Trial
from integrations.exograph.client.model import Document, Location
from integrations.exograph.delivery_receipts import create_spec, worker_entry
from integrations.exograph.preflight import Claim, Query
from integrations.exograph.worker_read.snapshot import note_path
from metrics.decision_gain.first_actions import FirstAction
from metrics.decision_gain.workflow import task_input_digest
from providers.contract import Budget, Request
from workers.assignment_evidence import Review, serialize

from .followup import (Acceptance, Baseline, Delivery, History, Investigation, Observation,
                       Reassessment, Revision, Task, assess)


SHARED = (
    ("changed", "read-first", "retry", 108, True),
    ("ignored", "read-first", "read-first", 108, True),
)


def _trial(number, now, cases):
    # The measurement and actors are simulated. Exercise real intake, release,
    # assignment preparation and receipt comparison without launching a worker.
    premise = PREMISE
    if number != 1:
        offer = json.loads(premise.proposal)
        offer["request"]["id"] = f"trial-{number}"
        premise = replace(premise, proposal=json.dumps(offer))
    candidate = check(premise.proposal, policy=POLICY, premise=premise, current=SOURCES).candidate
    proposal = Proposal("Quill", candidate.envelope, "duplicate-after-retry", f"model-{number}",
                        EXECUTOR_ID, {s.ref: s.revision for s in SOURCES})
    ref, grant = f"record-{number}", f"grant-{number}"
    approval = Approval(grant, "reader", proposal, premise, POLICY, ref, 150)
    result = Result(grant, ref, SOURCES, Trial(proposal, "refuted"))

    def access(tick):
        return Access(grant, "reader", "Quill", POLICY, SOURCES, tick, 150)

    repo, vault, path = "sample/files", "demo", "retry.csv"
    claim = Claim("anchor", "exclusive-save-copies", "1")
    where = Location(note=note_path(repo), vault=vault, checksum=f"snapshot-{number}")
    document = Document(where, f"- factory-v1 7 experiment r2 {path} copies 2",
                        False, None, False, ())
    review = Review(repo, vault, "r2", where.checksum, 7, path, 2, claim, 140)
    # Freeze the reviewed result's revision and checksum before any assignment,
    # using the delivery receipt wire format independently of the receiver.
    pin = json.dumps((review.revision, review.checksum)).encode("ascii")
    snapshot = hashlib.sha256(pin).hexdigest()
    item = Investigation(approval, result, access(now), "writer", 80, snapshot)
    tasks, plans, deliveries, observations, acceptances = [], [], [], [], []
    for issue, prior, choice, acted_at, cited in cases:
        attempt = issue + "-1"
        request = Request(attempt, issue, "default", "Choose a file retry policy.",
                          Budget(10, 10, 4096, 4096), (("case", issue),))
        query = Query(repo, issue, "r2", (path,))
        prepared, spec = create_spec(request, query, vault=vault, document=document,
                                     catalog={"copies": claim}, review=review,
                                     now=100, cached_at=95)
        wire = serialize(prepared.request)
        entry = worker_entry(repo, vault, issue, attempt, origin=spec, now=105,
                             received_digest=hashlib.sha256(wire).hexdigest())
        digest = task_input_digest(request)
        tasks.append(Task(issue, attempt, ref, "reader", 90, 110, digest, "r2", spec.assignment))
        if prior:
            plans.append(Baseline(issue, digest, "r2", 70, prior))
        deliveries.append(Delivery(attempt, ref, access(105), spec, entry, ref if cited else None))
        held = choice == "abstain"
        receipt = None if held else hashlib.sha256(attempt.encode()).hexdigest()
        first = FirstAction(issue, attempt, digest, "r2", "observer", True, 1, choice,
                            receipt, held, acted_at > 105)
        action_id = issue + "-action"
        observations.append(Observation(action_id, first, acted_at, 109))
        acceptances.append(Acceptance(action_id, attempt, ref, "r2", choice, "judge",
                                      True, 115, True))

    return dict(project="Quill", recipient="reader", repository=repo, vault=vault,
                now=now, max_age=20, investigations=[item], tasks=tasks, baselines=plans,
                deliveries=deliveries, observations=observations, acceptances=acceptances)


def fixture():
    data = _trial(1, 120, SHARED + (
        ("early", "read-first", "retry", 103, True),
        ("held", "retry", "abstain", 108, False),
        ("unknown", None, "retry", 108, True),
    ))
    for name in ("tasks", "deliveries"):  # Repeated handoff of the same task.
        data[name].append(data[name][0])
    return data


def history_fixture(as_of=145):
    data = _trial(1, 145, SHARED)
    other = _trial(2, 145, [("unaffected", "retry", "retry", 108, False)])
    for name in ("investigations", "tasks", "baselines", "deliveries", "observations",
                 "acceptances"):
        data[name].extend(other[name])
    notice = Revision("withdraw", "record-1", "withdrawal", "writer", 125)
    check_other = Revision("repeat", "record-2", "replication", "replicator", 122)
    support = Reassessment("repeat", "record-2", "unaffected-action",
                           "checker", True, 124, "supported")
    reversal = Reassessment("withdraw", "record-1", "changed-action",
                            "checker", True, 145, "reversed")
    data["history"] = History("Quill", "reader", "sample/files", "demo", 145, 120, as_of,
                              (notice, notice, check_other), (support, reversal))
    return data


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history", action="store_true", help="replay three follow-up cutoffs")
    if parser.parse_args().history:
        output = [assess(**history_fixture(tick)) for tick in (120, 130, 145)]
    else:
        output = assess(**fixture())
    print(json.dumps(output, indent=2, sort_keys=True))
