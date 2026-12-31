"""Offline demonstration with synthetic grants, approvals and instrument inputs."""
import argparse
from dataclasses import replace
import json
from pathlib import Path

from experiments.proposal_intake.gap_demo import GRANTS, SOURCES, SOUTH
from .adapter import Access, Approval, Survey, execute, initialize, recover, resolve


APPROVAL = Approval(
    request_id="gap-4fee009d614bf9078d5e9387ca53b02d59cb6000e3bd5465cd9cb5f80fe61935",
    attempt_id="a" * 32, recipient="survey-review", human_approved=True, disposable=True,
    max_attempts=1, max_cost=2, cost_unit="survey points", expires_at=20)
ACCESS = Access("a" * 32, "survey-review", GRANTS, SOURCES, observed_at=10, expires_at=15)
SAMPLES = {
    ("east", "calibrated sounding line"): "pass",
    ("west", "calibrated sounding line"): "pass",
    ("tank", "unchanged"): "pass",
}


class LostReply(Survey):
    def start(self):
        super().start()
        raise TimeoutError


def demo(path, case):
    if case == "recover":
        return recover(path, SOUTH, approval=APPROVAL, current=replace(ACCESS, observed_at=11),
                       now=11)
    approval = APPROVAL
    samples = SAMPLES.copy()
    if case in ("both-fail", "split"):
        samples["east", "calibrated sounding line"] = "fail"
    if case == "both-fail":
        samples["west", "calibrated sounding line"] = "fail"
    if case == "control":
        samples["tank", "unchanged"] = "fail"
    if case == "missing":
        del samples["tank", "unchanged"]
    if case == "stale":
        approval = replace(approval, expires_at=10)
    if case == "cost":
        approval = replace(approval, max_cost=1)

    survey = LostReply(samples) if case == "lost" else Survey(samples)
    inputs = dict(approval=approval, current=ACCESS, now=10)
    response = execute(path, SOUTH, instrument=survey, **inputs)
    if response["status"] in ("measured", "open"):
        ref = (response["result"]["result_refs"][0] if "result" in response
               else response["result_ref"])
        response = resolve(path, ref, **inputs)
    return dict(starts=survey.starts, **response)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ledger", type=Path)
    parser.add_argument("case", choices=("init", "recover", "both-pass", "both-fail", "split",
                                         "control", "missing", "stale", "cost", "lost"))
    args = parser.parse_args()
    if args.case == "init":
        initialize(args.ledger)
    else:
        print(json.dumps(demo(args.ledger, args.case), sort_keys=True))
