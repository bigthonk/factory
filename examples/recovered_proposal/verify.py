"""Private, two-process handoff for the synthetic retry trial."""
import argparse
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
import json
import multiprocessing
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from examples.exograph_retry_executor import executor
from examples.proposal_roundtrip.roundtrip import PROJECT
from experiments.proposal_intake.__main__ import OFFER, POLICY, SOURCES
from experiments.repeat_guard.guard import Proposal, Trial, assess

from .recovery import receipt_for, reconcile


class LostReply(TemporaryDirectory):
    def __exit__(self, *args):
        super().__exit__(*args)
        raise TimeoutError


def _count_launches():
    # Each worker exits after its one task. Count actual command launches,
    # excluding the parent's creation of the two Python workers.
    launches = []
    sys.addaudithook(lambda event, args: launches.append(event)
                     if event == "subprocess.Popen" else None)
    return launches


def _original(binary, fixture, approval, expire):
    launches = _count_launches()
    history = []
    verify_read = executor.verify_read
    reads = 0

    def validate(response, text):
        nonlocal reads
        reads += 1
        if expire and reads == 2:
            raise TimeoutError  # Stop before validating the rebuilt read.
        verify_read(response, text)

    stop = (patch.object(executor, "verify_read", validate) if expire
            else patch.object(executor, "TemporaryDirectory", LostReply))
    with stop:
        report = executor.run(OFFER, current=SOURCES, approval=approval, history=history,
                              binary=binary, fixture=fixture)
    if report["status"] != "outage" or [t.outcome for t in history] != ["outage"]:
        raise AssertionError("expected one charged outage")
    # Carry the actual history through the parent's private pipe. The guard's
    # read-only revision maps need conversion to ordinary dicts for transport.
    rows = [(dict(vars(t.proposal), evidence_revisions=dict(t.proposal.evidence_revisions)),
             t.outcome) for t in history]
    return len(launches), rows, report, receipt_for(approval, fixture, report)


def _replacement(fixture, approval, rows, report, receipt):
    launches = _count_launches()
    history = [Trial(Proposal(**proposal), outcome) for proposal, outcome in rows]
    result = reconcile(OFFER, current=SOURCES, approval=approval, fixture=fixture,
                       history=history, report=report, receipt=receipt)
    original = history[0].proposal
    item = json.loads(original.candidate)
    item["request"].update(id="another-offer", question="Did one retry leave two copies?")
    rewritten = replace(original, candidate=json.dumps(item))
    advice = assess(PROJECT, rewritten, history)
    return dict(result, replay=advice.status, recovery_launches=len(launches),
                history=[t.outcome for t in history])


def _fresh(function, *args):
    with ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn")) as pool:
        return pool.submit(function, *args).result()


def verify(binary, *, expire=False):
    approval = executor.Approval(POLICY, executor.RETRY)
    with TemporaryDirectory() as directory, patch.dict(os.environ, {"HOME": directory}):
        fixture = Path(directory).absolute() / "attempt"
        count, rows, report, receipt = _fresh(_original, binary, fixture, approval, expire)
        result = _fresh(_replacement, fixture, approval, rows, report, receipt)
    result.update(original_launches=count, stage=report["diagnostic"]["last_confirmed"])
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, help="trusted absolute Exograph 0.2.0 path")
    args = parser.parse_args()
    result = verify(args.binary)
    print(json.dumps(result, indent=2))
    if (result["status"] != "equivalent" or result["replay"] != "equivalent"
            or result["original_launches"] != 8 or result["recovery_launches"] != 0):
        raise SystemExit(1)
