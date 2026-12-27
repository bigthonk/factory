"""Replay the published synthetic offer using a trusted local Exograph 0.2.0."""
import argparse
import json
from tempfile import TemporaryDirectory

from examples.exograph_retry_executor.executor import Approval, RETRY
from experiments.proposal_intake.__main__ import OFFER, POLICY, SOURCES
from scheduling.exploration.compatibility.__main__ import fixture

from .adapter import schedule


def replay(binary):
    with TemporaryDirectory() as home:
        trial, budget = fixture(home)
        inputs = dict(current=SOURCES, approval=Approval(POLICY, RETRY), history=[],
                      binary=binary)
        report = schedule(trial, budget, OFFER, **inputs)
        if "attempt" in report:
            report["ledger"] = trial.ledger.attempt(report["attempt"]["attempt_id"])
            report["resubmission"] = schedule(trial, budget, OFFER, **inputs)["status"]
        return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, help="absolute path to the trusted executable")
    result = replay(parser.parse_args().binary)
    print(json.dumps(result, indent=2))
    if result["status"] != "measured":
        raise SystemExit(1)
