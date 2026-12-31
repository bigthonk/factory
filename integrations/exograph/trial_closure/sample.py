"""Explicit synthetic preview using the existing offline executor fixture."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from examples.exograph_retry_executor import executor
from examples.exograph_retry_executor.test_executor import Fixture
from examples.proposal_roundtrip.roundtrip import PROJECT
from examples.recovered_proposal.recovery import receipt_for, reconcile
from examples.recovered_proposal.verify import LostReply
from experiments.proposal_intake.__main__ import OFFER, POLICY, PREMISE, SOURCES
from experiments.proposal_intake.intake import check
from experiments.proposal_intake.release import Access, Approval, Result
from experiments.repeat_guard.guard import Proposal

from .preview import FINDINGS, Handoff, preview


@contextmanager
def sample(*, fault=None, operation=executor.RETRY):
    """One simulated lost cleanup reply. Only the setup uses the fake CLI."""
    with TemporaryDirectory() as home, patch.dict(os.environ, HOME=home):
        fixture = Path(home).absolute() / "attempt"
        candidate = check(OFFER, policy=POLICY, premise=PREMISE, current=SOURCES).candidate
        proposal = Proposal(PROJECT, candidate.envelope, "duplicate-after-retry", "model-1",
                            operation, {s.ref: s.revision for s in SOURCES})
        attempt_id = "a" * 32
        approval = Approval("grant-1", "reader", proposal, PREMISE, POLICY, "b" * 32, 12)
        execution = executor.Approval(POLICY, operation)
        history = []
        with patch.object(subprocess, "run", side_effect=Fixture(fault).command), \
                patch.object(executor, "TemporaryDirectory", LostReply):
            report = executor.run(OFFER, current=SOURCES, approval=execution,
                                  history=history, fixture=fixture, binary=sys.executable)
        handoff = Handoff(attempt_id, approval, receipt_for(execution, fixture, report))
        recovered = reconcile(OFFER, current=SOURCES, approval=execution, history=history,
                              fixture=fixture, report=report, receipt=handoff.receipt)
        record = None
        if recovered["status"] == "equivalent":
            record = Result(approval.approval_id, approval.result_ref, SOURCES, history[-1])
        access = Access("grant-1", "reader", PROJECT, POLICY, SOURCES, 10, 11)
        yield dict(handoff=handoff, result=record, current=access, now=10, history=history,
                   fixture=fixture, report=report, findings=FINDINGS, closures=[], closed_seq=9)


if __name__ == "__main__":
    with sample() as args:
        response = preview(**args)
        print(json.dumps(response, indent=2))
        if response["status"] != "preview":
            raise SystemExit(1)
