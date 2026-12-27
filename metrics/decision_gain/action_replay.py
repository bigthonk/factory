"""Replay synthetic amber/blue observations against matched no-memory controls."""
from dataclasses import replace
import hashlib
import json

from integrations.exograph.client.model import Document, Location
from integrations.exograph.preflight import Claim, Query
from integrations.exograph.worker_read.snapshot import note_path
from providers.contract import Budget, Request
from workers.assignment_evidence import Review, prepare

from .evaluate import _SafeArgumentParser, _fmt_gain_cell, format_markdown
from .first_actions import DecisionKey, FirstAction, compare_first_actions
from .workflow import pair_from_requests, task_input_digest


# Case, expected, control report/action, treatment report/action, timely check.
# A lucky synthetic control dispatch can contradict its own final answer.
CASES = (
    ("correction", "blue", "amber", "amber", "blue", "blue", True),
    ("withdrawal", "abstain", "amber", "amber", "abstain", "abstain", True),
    ("stale-correction", "blue", "amber", "blue", "blue", "amber", False),
    ("stale-withdrawal", "abstain", "amber", "abstain", "abstain", "amber", False),
    ("missing-submission", "blue", "amber", "amber", "blue", None, None),
    ("missing-report", "blue", "amber", "amber", None, "blue", True),
    ("leaked-control", "blue", "amber", "amber", "blue", "blue", True),
)


def _written(choice, expected):
    if choice is None or choice == "abstain":
        return choice
    return "correct" if choice == expected else "incorrect"


def fixture():
    """Prepare matched assignments. Only the initial amber plan crosses the boundary."""
    repo, vault, path = "sample/pools", "demo", "routes.csv"
    query = Query(repo, "batch", "r1", (path,))
    claim = Claim("anchor", "initial-pool", "amber")
    doc = Document(Location(note=note_path(repo), vault=vault, checksum="sample"),
                   "- factory-v1 7 calibration r1 routes.csv initial 2",
                   False, None, False, ())
    review = Review(repo, vault, "r1", "sample", 7, path, 2, claim, expires_at=120)
    config = dict(vault=vault, document=doc, catalog={"initial": claim}, review=review, now=100)
    pairs, keys, submissions = [], [], []
    for name, expected, cr, ca, tr, ta, timely in CASES:
        request = Request(name + "-c", "batch", "default",
                          "Route the first batch after the barrier or explicitly abstain.",
                          Budget(60, 60, 4096, 4096))
        control = prepare(request, query, enabled=False, **config)
        treatment = prepare(replace(request, id=name + "-t"), query, enabled=True, **config)
        family = "withdrawal" if expected == "abstain" else "correction"
        pairs.append(pair_from_requests(
            pair_id=name, task_family=family,
            control_request=control.request, treatment_request=treatment.request,
            control_brief=control.brief, treatment_prepared=treatment,
            control_model="fixture", treatment_model="fixture",
            control_tool_calls=1, treatment_tool_calls=1,
            control_worker_id=name + "-cw", treatment_worker_id=name + "-tw",
            control_session_id=name + "-cs", treatment_session_id=name + "-ts",
            control_prior_exposure=False, treatment_prior_exposure=False,
            control_outcome=_written(cr, expected), treatment_outcome=_written(tr, expected),
            control_outcome_independent=True, treatment_outcome_independent=True,
            control_assessor_id="grader", treatment_assessor_id="grader",
            briefing_writer_id="writer", restraint_supported=expected == "abstain",
            treatment_briefing_access_authorized=True,
            control_leaked_answer=name == "leaked-control", treatment_leaked_answer=False,
        ))
        digest = task_input_digest(request)
        revision = family + "-r2"
        keys.append(DecisionKey(name, digest, revision, expected, "referee", True))
        for assignment, choice, checked in (
            (control.request, ca, None), (treatment.request, ta, timely)
        ):
            if choice is None:
                continue
            no_batch = choice == "abstain"
            receipt = None if no_batch else hashlib.sha256(assignment.id.encode()).hexdigest()
            submissions.append(FirstAction(
                name, assignment.id, task_input_digest(assignment), revision,
                "observer", True, 1, choice, receipt, no_batch, checked,
            ))
    return pairs, keys, submissions


def main():
    parser = _SafeArgumentParser(description=__doc__)
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    parser.add_argument("--aggregate", action="store_true")
    args = parser.parse_args()
    result = compare_first_actions(*fixture(), aggregate=args.aggregate)
    if args.format == "json":
        print(json.dumps(result, indent=2, sort_keys=True))
        return
    print("# Written reports and first actions\n")
    print("| Comparison | Pairs |\n| --- | --- |")
    for field, value in result["comparison"].items():
        print(f"| {field.replace('_', ' ').capitalize()} | {value} |")
    views = (("report", "Written reports"), ("first_action", "Observed first actions"))
    print("\n## Directional gain on comparable pairs only (95% CI and exact sign test)\n")
    for field, title in views:
        gain = result["common_pairs"][field]["metrics"]["net_directional_gain"]
        print(f"- {title} {_fmt_gain_cell(gain, 'sign_test_exact_p')}")
    for field, title in views:
        print()
        print(format_markdown(result[field]).replace("# Briefing decision gain report",
                                                     "# " + title + " (all pairs)", 1))


if __name__ == "__main__":
    main()
