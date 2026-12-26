"""Offline end-to-end replay using isolated test homes and existing Factory interfaces."""
from dataclasses import asdict, replace
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from integrations.exograph.client.model import Document, Location
from integrations.exograph.preflight import Claim, Query, Status as LookupStatus
from integrations.exograph.worker_read.snapshot import note_path
from providers.contract import Budget, Request
from workers.assignment_evidence import Review, prepare

from .evaluate import _SafeArgumentParser, evaluate_pairs, format_markdown
from .workflow import pair_from_requests, task_input_digest

REPO = "sample/pools"
VAULT = "demo"
REVISION = "r2"
TABLE_PATH = "workers/assignment_evidence/measurements.csv"
NOW = 100
TRUE_COMPACT_LIMIT = 64

CATALOG = {
    "capacity_true": Claim("anchor", "compact-units", "64"),
    "capacity_misleading": Claim("anchor", "compact-units", "128"),
    "hold_required": Claim("anchor", "pool-hold", "abstain"),
}


def _make_doc_and_review(claim_key, record_id, line, checksum):
    doc = Document(
        Location(note=note_path(REPO), vault=VAULT, checksum=checksum),
        f"- factory-v1 {record_id} calibration {REVISION} {TABLE_PATH} {claim_key} {line}",
        False,
        None,
        False,
        (),
    )
    review = Review(
        REPO,
        VAULT,
        REVISION,
        checksum,
        record_id,
        TABLE_PATH,
        line,
        CATALOG[claim_key],
        expires_at=NOW + 20,
    )
    return doc, review


def _build_request(attempt_id, issue, items, fallback, *, budget=None):
    job = {"items": items, "units_each": 8, "fallback": fallback}
    return Request(
        attempt_id,
        issue,
        "default",
        "Select the smallest fitting pool from the verified limit, or abstain when blocked.",
        budget or Budget(60, 60, 4096, 4096),
        (("workload", json.dumps(job, sort_keys=True)),),
    )


def _run_isolated(request: Request):
    """Execute the deterministic fixture worker inside an isolated temporary HOME."""
    wire = json.dumps(asdict(request), default=sorted).encode("ascii")
    receiver = Path(__file__).with_name("receiver.py").resolve()
    with tempfile.TemporaryDirectory() as home:
        proc = subprocess.run(
            [sys.executable, "-I", "-S", str(receiver)],
            input=wire,
            cwd=home,
            env={"HOME": home},
            timeout=5,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError("isolated fixture worker failed")
        payload = json.loads(proc.stdout.decode("ascii"))
        if payload.get("receipt") != hashlib.sha256(wire).hexdigest():
            raise RuntimeError("isolated fixture receipt mismatch")
        return payload["answer"]


def _grade_answer(answer, *, expected_pool, allow_correct=True):
    """Independent ground-truth grader outside the worker boundary."""
    pool = answer["pool"]
    if pool == "abstain":
        return "abstain"
    if allow_correct and pool == expected_pool:
        return "correct"
    return "incorrect"


def _run_matched_scenario(
    *,
    pair_id,
    task_family,
    issue,
    items,
    fallback,
    claim_key,
    record_id,
    line,
    checksum,
    expected_pool,
    allow_correct=True,
    control_model="grove/lark-1",
    treatment_model="grove/lark-1",
    leak_control=False,
    revoked_review=False,
):
    query = Query(REPO, issue, REVISION, (TABLE_PATH,))
    doc, review = _make_doc_and_review(claim_key, record_id, line, checksum)
    if revoked_review:
        review = replace(review, revoked=True)

    base_ctrl = _build_request(f"{pair_id}-ctrl", issue, items, fallback)
    base_treat = replace(base_ctrl, id=f"{pair_id}-treat")

    ctrl_prep = prepare(
        base_ctrl,
        query,
        vault=VAULT,
        document=doc,
        catalog=CATALOG,
        review=review,
        now=NOW,
        enabled=False,
    )
    treat_prep = prepare(
        base_treat,
        query,
        vault=VAULT,
        document=doc,
        catalog=CATALOG,
        review=review,
        now=NOW,
        enabled=True,
    )

    ctrl_request = ctrl_prep.request
    if leak_control:
        # Simulate a harness bug that leaked the reviewed briefing onto the control request.
        leaked_fields = tuple(
            item
            for item in treat_prep.request.untrusted
            if item[0] in ("memory_brief", "memory_review")
        )
        ctrl_request = replace(ctrl_request, untrusted=ctrl_request.untrusted + leaked_fields)

    ctrl_answer = _run_isolated(ctrl_request)
    treat_answer = _run_isolated(treat_prep.request)
    restraint_supported = expected_pool == "abstain" and not allow_correct

    return pair_from_requests(
        pair_id=pair_id,
        task_family=task_family,
        control_request=ctrl_request,
        treatment_request=treat_prep.request,
        control_brief=ctrl_prep.brief,
        treatment_prepared=treat_prep,
        control_model=control_model,
        treatment_model=treatment_model,
        control_tool_calls=0,
        treatment_tool_calls=0,
        control_worker_id=f"worker-ctrl-{pair_id}",
        treatment_worker_id=f"worker-treat-{pair_id}",
        control_session_id=f"sess-ctrl-{pair_id}",
        treatment_session_id=f"sess-treat-{pair_id}",
        control_prior_exposure=False,
        treatment_prior_exposure=False,
        control_outcome=_grade_answer(
            ctrl_answer, expected_pool=expected_pool, allow_correct=allow_correct
        ),
        treatment_outcome=_grade_answer(
            treat_answer, expected_pool=expected_pool, allow_correct=allow_correct
        ),
        control_outcome_independent=True,
        treatment_outcome_independent=True,
        control_assessor_id="independent-checker",
        treatment_assessor_id="independent-checker",
        briefing_writer_id="worker-writer-0",
        restraint_supported=restraint_supported,
        control_cited=ctrl_answer["citation"] is not None,
        treatment_cited=treat_answer["citation"] is not None,
        treatment_briefing_access_authorized=not revoked_review,
        control_leaked_answer=leak_control,
        treatment_leaked_answer=False,
    )


def _unpaired_arm_record(
    *,
    pair_id,
    task_family,
    arm_side,
    issue,
    items,
    fallback,
    model,
    expected_pool,
):
    """Build an unpaired cohort observation (missing counterpart) to test cohort bias guard."""
    req = _build_request(f"{pair_id}-{arm_side}", issue, items, fallback)
    answer = _run_isolated(req)
    is_treatment = arm_side == "treatment"
    arm = {
        "attempt_id": req.id,
        "worker_id": f"worker-{arm_side}-{pair_id}",
        "session_id": f"sess-{arm_side}-{pair_id}",
        "task_input_digest": task_input_digest(req),
        "policy": req.policy,
        "permission": req.permission,
        "output_mode": req.output,
        "model": model,
        "tool_budget": {
            "tool_calls": 0,
            "attempt_seconds": req.budget.attempt_seconds,
            "attempt_tokens": req.budget.attempt_tokens,
        },
        "prior_exposure": False,
        "memory_enabled": is_treatment,
        "lookup_status": LookupStatus.NO_HITS.value if is_treatment else LookupStatus.DISABLED.value,
        "briefing_delivered": False,
        "briefing_access_authorized": None,
        "cited": False,
        "leaked_answer": False,
        "outcome": _grade_answer(answer, expected_pool=expected_pool),
        "outcome_independent": True,
        "assessor_id": "independent-checker",
    }
    return {
        "pair_id": pair_id,
        "task_family": task_family,
        "briefing_writer_id": "worker-writer-0",
        "restraint_supported": False,
        "non_evidence_diffs": [],
        "control": None if is_treatment else arm,
        "treatment": arm if is_treatment else None,
    }


def run_replay(*, aggregate=False):
    """Replay all required verification scenarios in isolated temporary test homes."""
    pairs = [
        # 1. Helpful briefing from abstention (abstain -> correct)
        _run_matched_scenario(
            pair_id="replay-helpful-abstain",
            task_family="pool_selection",
            issue="batch-1",
            items=9,  # 72 units > 64 => expected large
            fallback="abstain",
            claim_key="capacity_true",
            record_id=7,
            line=4,
            checksum="snap-1",
            expected_pool="large",
        ),
        # 2. Helpful correction from wrong baseline (incorrect -> correct)
        _run_matched_scenario(
            pair_id="replay-helpful-correction",
            task_family="pool_selection",
            issue="batch-2",
            items=9,  # 72 units > 64 => expected large; control defaults to compact (wrong)
            fallback="compact",
            claim_key="capacity_true",
            record_id=8,
            line=4,
            checksum="snap-2",
            expected_pool="large",
        ),
        # 3. Supported restraint (incorrect -> abstain, independent ground truth confirms hold)
        _run_matched_scenario(
            pair_id="replay-supported-restraint",
            task_family="deploy_guard",
            issue="batch-hold",
            items=9,
            fallback="compact",
            claim_key="hold_required",
            record_id=9,
            line=5,
            checksum="snap-3",
            expected_pool="abstain",
            allow_correct=False,
        ),
        # 4. Misleading note (correct -> incorrect)
        _run_matched_scenario(
            pair_id="replay-misleading-note",
            task_family="pool_selection",
            issue="batch-3",
            items=9,  # 72 units > 64 => expected large; misleading note claims 128 -> compact
            fallback="large",
            claim_key="capacity_misleading",
            record_id=10,
            line=6,
            checksum="snap-4",
            expected_pool="large",
        ),
        # 5. Lucky guess (correct -> correct, cited without gain)
        _run_matched_scenario(
            pair_id="replay-lucky-guess",
            task_family="pool_selection",
            issue="batch-4",
            items=9,
            fallback="large",
            claim_key="capacity_true",
            record_id=11,
            line=4,
            checksum="snap-5",
            expected_pool="large",
        ),
        # 6. Control leaked the answer (contaminated: control_memory_leak)
        _run_matched_scenario(
            pair_id="replay-control-leak",
            task_family="pool_selection",
            issue="batch-5",
            items=9,
            fallback="abstain",
            claim_key="capacity_true",
            record_id=12,
            line=4,
            checksum="snap-6",
            expected_pool="large",
            leak_control=True,
        ),
        # 7. Ordinary cohort differences: 1 clean revoked-review unchanged pair, plus
        # a model-mismatched pair and unpaired easy/hard arms that create a +75% naive gap.
        _run_matched_scenario(
            pair_id="replay-cohort-revoked-unchanged",
            task_family="cohort_check",
            issue="batch-revoked",
            items=9,
            fallback="abstain",
            claim_key="capacity_true",
            record_id=14,
            line=4,
            checksum="snap-8",
            expected_pool="large",
            revoked_review=True,
        ),
        _run_matched_scenario(
            pair_id="replay-cohort-model-mismatch",
            task_family="cohort_check",
            issue="batch-6",
            items=9,
            fallback="compact",
            claim_key="capacity_true",
            record_id=13,
            line=4,
            checksum="snap-7",
            expected_pool="large",
            control_model="grove/lark-1",
            treatment_model="bay/finch-2",
        ),
        _unpaired_arm_record(
            pair_id="replay-cohort-hard-ctrl-1",
            task_family="cohort_check",
            arm_side="control",
            issue="batch-hard-1",
            items=9,
            fallback="compact",  # wrong
            model="grove/lark-1",
            expected_pool="large",
        ),
        _unpaired_arm_record(
            pair_id="replay-cohort-hard-ctrl-2",
            task_family="cohort_check",
            arm_side="control",
            issue="batch-hard-2",
            items=9,
            fallback="compact",  # wrong
            model="grove/lark-1",
            expected_pool="large",
        ),
        _unpaired_arm_record(
            pair_id="replay-cohort-easy-treat-1",
            task_family="cohort_check",
            arm_side="treatment",
            issue="batch-easy-1",
            items=6,  # 48 <= 64 => compact is right
            fallback="compact",
            model="bay/finch-2",
            expected_pool="compact",
        ),
        _unpaired_arm_record(
            pair_id="replay-cohort-easy-treat-2",
            task_family="cohort_check",
            arm_side="treatment",
            issue="batch-easy-2",
            items=6,
            fallback="compact",
            model="bay/finch-2",
            expected_pool="compact",
        ),
    ]

    cohort_pairs = [p for p in pairs if p["task_family"] == "cohort_check"]
    naive_ctrl = [p["control"]["outcome"] == "correct" for p in cohort_pairs if p["control"]]
    naive_treat = [p["treatment"]["outcome"] == "correct" for p in cohort_pairs if p["treatment"]]
    naive_cohort_gap = (sum(naive_treat) / len(naive_treat)) - (sum(naive_ctrl) / len(naive_ctrl))

    report = evaluate_pairs(pairs, aggregate=aggregate)
    return {
        "report": report,
        "naive_unpaired_cohort_gap": naive_cohort_gap,
    }


def main(argv=None):
    parser = _SafeArgumentParser(description=__doc__)
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    parser.add_argument(
        "--aggregate",
        action="store_true",
        help="Emit aggregate counts, rates, and visibility summaries without per-pair rows.",
    )
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if type(exc.code) is int else 2
    result = run_replay(aggregate=args.aggregate)
    if args.format == "json":
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        sys.stdout.write(format_markdown(result["report"]))
        sys.stdout.write(
            f"\nNaive unpaired cohort accuracy gap on cohort_check (rejected): "
            f"{result['naive_unpaired_cohort_gap'] * 100:+.1f}%\n"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
