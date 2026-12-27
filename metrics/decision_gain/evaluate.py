"""Score matched briefing vs no-memory control trials offline. No external actions.

From the repository root run python3 -m metrics.decision_gain --aggregate
for the synthetic example. Add --input pairs.jsonl --format json for local
matched observations, or pass pair_from_requests rows to evaluate_pairs.
Run python3 -m unittest metrics.decision_gain.test_inference to reproduce
the balanced example and check the exact probabilities offline.

Overall and within each task family, net_directional_gain describes utility.
Its improved_count credits corrections and supported restraint only. Its
regressed_count includes abstain -> incorrect. The estimate and Newcombe
interval use all scored pairs, including ties and unsupported abstentions.

The two-sided sign test asks whether upward and downward moves are equally
likely under the ordering incorrect < abstain < correct. It conditions on
discordant_pairs (all changed outcomes). When these signs differ from utility,
sign_test_basis gives the counts and net ordinal change per scored pair.
In that case utility_discordant_pairs counts only credited moves and losses.
The p-value and exact-p flag always refer to the signs. This tests neither
the value of an unsupported abstention nor whether the briefing caused it.
It assumes independent pairs with exchangeable signs under the null.

All ties give p=1 by convention. Contaminated and incomplete pairs are
excluded before counting. A delivered incorrect -> abstain with unknown
support is incomplete. With no scored pairs the estimate and p are missing.
"""
import argparse
from collections import Counter, defaultdict
import json
from math import comb, floor, ldexp, log10, sqrt
from pathlib import Path
import re
import sys

from integrations.exograph.preflight import Status as LookupStatus
from providers.contract import PERMISSIONS, strict_json

SCHEMA = "decision-gain/0-draft"
FIXTURE = Path(__file__).with_name("fixtures") / "trials.jsonl"

LOOKUP_STATUSES = frozenset(item.value for item in LookupStatus)
OUTPUT_MODES = ("text", "findings")
OUTCOMES = ("correct", "incorrect", "abstain")
CATEGORIES = (
    "correct_change",
    "supported_restraint",
    "regression",
    "unchanged",
    "unsupported_abstention",
)
BUDGET_KEYS = ("tool_calls", "attempt_seconds", "attempt_tokens")
PAIR_KEYS = (
    "pair_id",
    "task_family",
    "briefing_writer_id",
    "restraint_supported",
    "non_evidence_diffs",
    "control",
    "treatment",
)
ARM_KEYS = (
    "attempt_id",
    "worker_id",
    "session_id",
    "task_input_digest",
    "policy",
    "permission",
    "output_mode",
    "model",
    "tool_budget",
    "prior_exposure",
    "memory_enabled",
    "lookup_status",
    "briefing_delivered",
    "briefing_access_authorized",
    "cited",
    "leaked_answer",
    "outcome",
    "outcome_independent",
    "assessor_id",
)

FIXED_TRANSITION_CATEGORY = {
    ("abstain", "correct"): "correct_change",
    ("incorrect", "correct"): "correct_change",
    ("correct", "correct"): "unchanged",
    ("abstain", "abstain"): "unchanged",
    ("incorrect", "incorrect"): "unchanged",
    ("correct", "incorrect"): "regression",
    ("abstain", "incorrect"): "regression",
    ("correct", "abstain"): "regression",
}

ALL_TRANSITIONS = tuple(f"{c}->{t}" for c in OUTCOMES for t in OUTCOMES)

CONTAMINATION_REASONS = (
    "access_boundary_violation",
    "citation_without_delivery",
    "control_memory_leak",
    "cross_pair_exposure",
    "model_mismatch",
    "non_evidence_difference",
    "non_independent_outcome",
    "prior_exposure",
    "shared_worker_or_session",
    "task_input_mismatch",
    "tool_budget_mismatch",
    "treatment_answer_leak",
    "treatment_memory_disabled",
)

MISSING_REASONS = (
    "missing_access_authorization",
    "missing_control_arm",
    "missing_control_outcome",
    "missing_delivery_status",
    "missing_leak_check",
    "missing_lookup_status",
    "missing_model",
    "missing_outcome_independence",
    "missing_prior_exposure",
    "missing_restraint_assessment",
    "missing_runtime_config",
    "missing_session_identity",
    "missing_task_input_digest",
    "missing_tool_budget",
    "missing_treatment_arm",
    "missing_treatment_outcome",
    "missing_worker_identity",
)

SMALL_SAMPLE_THRESHOLD = 20
Z_95 = 1.959963984540054
LOG10_0_05 = log10(0.05)
LOG10_2 = log10(2.0)
MAX_INT = 2**53 - 1
SAFE_LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+#:-]*(?:/[A-Za-z0-9][A-Za-z0-9._+#:-]*)*$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
NON_OK_TREATMENT_STATUSES = LOOKUP_STATUSES - {"ok"}


class InputError(ValueError):
    """Schema or integrity error. Never echoes raw input values or host paths."""


def is_safe_label(value):
    return (
        type(value) is str
        and 1 <= len(value) <= 128
        and ".." not in value
        and SAFE_LABEL.fullmatch(value) is not None
    )


def _is_public_group_label(value):
    return is_safe_label(value) and not value.startswith("sha256:")


def _check_opt_label(value, field, where, *, public_group=False):
    if value is None:
        return
    valid = _is_public_group_label(value) if public_group else is_safe_label(value)
    if not valid:
        raise InputError(f"{where}: invalid {field}")


def _check_opt_bool(value, field, where):
    if value is not None and type(value) is not bool:
        raise InputError(f"{where}: expected boolean or null for {field}")


def _check_budget(budget, where):
    if type(budget) is not dict or set(budget) != set(BUDGET_KEYS):
        raise InputError(f"{where}: invalid tool_budget keys")
    minimums = {"tool_calls": 0, "attempt_seconds": 1, "attempt_tokens": 1}
    for key, minimum in minimums.items():
        val = budget[key]
        if val is not None and not (type(val) is int and minimum <= val <= MAX_INT):
            raise InputError(f"{where}: invalid tool_budget.{key}")


def _validate_arm(arm, arm_name, attempts, where):
    loc = f"{where}.{arm_name}"
    if type(arm) is not dict or set(arm) != set(ARM_KEYS):
        raise InputError(f"{loc}: unexpected or missing arm fields")
    if not is_safe_label(arm["attempt_id"]):
        raise InputError(f"{loc}: invalid attempt_id")
    if arm["attempt_id"] in attempts:
        raise InputError(f"{loc}: duplicate attempt_id")
    attempts.add(arm["attempt_id"])

    for field in ("worker_id", "session_id", "policy", "assessor_id"):
        _check_opt_label(arm[field], field, loc)
    _check_opt_label(arm["model"], "model", loc, public_group=True)

    digest = arm["task_input_digest"]
    if digest is not None and (type(digest) is not str or not DIGEST_RE.fullmatch(digest)):
        raise InputError(f"{loc}: invalid task_input_digest")
    if arm["permission"] is not None and arm["permission"] not in PERMISSIONS:
        raise InputError(f"{loc}: invalid permission")
    if arm["output_mode"] is not None and arm["output_mode"] not in OUTPUT_MODES:
        raise InputError(f"{loc}: invalid output_mode")
    _check_budget(arm["tool_budget"], loc)

    if type(arm["memory_enabled"]) is not bool:
        raise InputError(f"{loc}: expected boolean for memory_enabled")
    for field in (
        "prior_exposure",
        "briefing_delivered",
        "briefing_access_authorized",
        "cited",
        "leaked_answer",
        "outcome_independent",
    ):
        _check_opt_bool(arm[field], field, loc)

    status = arm["lookup_status"]
    if status is not None and (type(status) is not str or status not in LOOKUP_STATUSES):
        raise InputError(f"{loc}: invalid lookup_status")
    outcome = arm["outcome"]
    if outcome is not None and (type(outcome) is not str or outcome not in OUTCOMES):
        raise InputError(f"{loc}: invalid outcome")


def _validate_pair_row(row, where, pair_ids, attempts):
    if type(row) is not dict or set(row) != set(PAIR_KEYS):
        raise InputError(f"{where}: unexpected or missing pair fields")
    if not is_safe_label(row["pair_id"]):
        raise InputError(f"{where}: invalid pair_id")
    if row["pair_id"] in pair_ids:
        raise InputError(f"{where}: duplicate pair_id")
    pair_ids.add(row["pair_id"])
    if not _is_public_group_label(row["task_family"]):
        raise InputError(f"{where}: invalid task_family")
    _check_opt_label(row["briefing_writer_id"], "briefing_writer_id", where)
    _check_opt_bool(row["restraint_supported"], "restraint_supported", where)
    diffs = row["non_evidence_diffs"]
    if type(diffs) is not list or any(not is_safe_label(item) for item in diffs):
        raise InputError(f"{where}: invalid non_evidence_diffs")
    if row["control"] is None and row["treatment"] is None:
        raise InputError(f"{where}: expected at least one arm")
    if row["control"] is not None:
        _validate_arm(row["control"], "control", attempts, where)
    if row["treatment"] is not None:
        _validate_arm(row["treatment"], "treatment", attempts, where)
    return row


def validate_pairs(rows):
    """Validate an in-memory sequence of trial pair mappings."""
    if not isinstance(rows, (list, tuple)) or not rows:
        raise InputError("expected a nonempty sequence of trial pairs")
    pair_ids = set()
    attempts = set()
    return [
        _validate_pair_row(row, f"pair {index}", pair_ids, attempts)
        for index, row in enumerate(rows, 1)
    ]


def load_pairs(path):
    """Load and strictly validate a JSONL file of matched trial pairs."""
    rows = []
    try:
        with Path(path).open(encoding="utf-8") as stream:
            for number, line in enumerate(stream, 1):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    row = strict_json(stripped)
                except ValueError as error:
                    raise InputError(f"line {number}: malformed JSON") from error
                rows.append((number, row))
    except UnicodeDecodeError as error:
        raise InputError("invalid UTF-8 encoding") from error
    except OSError as error:
        raise InputError("unable to read input file") from error
    if not rows:
        raise InputError("empty input file")
    pair_ids = set()
    attempts = set()
    return [
        _validate_pair_row(row, f"line {number}", pair_ids, attempts)
        for number, row in rows
    ]


def _format_budget(budget):
    parts = []
    for label, key in (("calls", "tool_calls"), ("sec", "attempt_seconds"), ("tok", "attempt_tokens")):
        val = budget[key]
        parts.append(f"{label}={val if val is not None else 'missing'}")
    return ",".join(parts)


def _index_cross_pair_contamination(pairs):
    """Detect cross-pair session reuse and worker/writer/assessor exposure on a task digest."""
    pairs_by_session = defaultdict(set)
    pairs_by_worker_digest = defaultdict(set)
    writers_by_digest = defaultdict(set)
    assessors_by_digest = defaultdict(set)

    for idx, pair in enumerate(pairs):
        writer = pair["briefing_writer_id"]
        for arm in (pair["control"], pair["treatment"]):
            if arm is None:
                continue
            sid = arm["session_id"]
            if sid is not None:
                pairs_by_session[sid].add(idx)
            wid = arm["worker_id"]
            aid = arm["assessor_id"]
            digest = arm["task_input_digest"]
            if digest is None:
                continue
            if wid is not None:
                pairs_by_worker_digest[(wid, digest)].add(idx)
            if writer is not None:
                writers_by_digest[digest].add((writer, idx))
            if aid is not None:
                assessors_by_digest[digest].add((aid, idx))

    reused_session_pairs = set()
    for pair_indices in pairs_by_session.values():
        if len(pair_indices) > 1:
            reused_session_pairs.update(pair_indices)

    cross_exposed_pairs = set()
    for pair_indices in pairs_by_worker_digest.values():
        if len(pair_indices) > 1:
            cross_exposed_pairs.update(pair_indices)

    for idx, pair in enumerate(pairs):
        for arm in (pair["control"], pair["treatment"]):
            if arm is None:
                continue
            wid = arm["worker_id"]
            aid = arm["assessor_id"]
            digest = arm["task_input_digest"]
            if digest is None:
                continue
            if wid is not None:
                for writer_id, writer_pair_idx in writers_by_digest.get(digest, ()):
                    if wid == writer_id and writer_pair_idx != idx:
                        cross_exposed_pairs.add(idx)
                        cross_exposed_pairs.add(writer_pair_idx)
                for assessor_id, assessor_pair_idx in assessors_by_digest.get(digest, ()):
                    if wid == assessor_id and assessor_pair_idx != idx:
                        cross_exposed_pairs.add(idx)
                        cross_exposed_pairs.add(assessor_pair_idx)
            if aid is not None:
                for writer_id, writer_pair_idx in writers_by_digest.get(digest, ()):
                    if aid == writer_id and writer_pair_idx != idx:
                        cross_exposed_pairs.add(idx)
                        cross_exposed_pairs.add(writer_pair_idx)

    return reused_session_pairs, cross_exposed_pairs


def classify_pair(pair, alias, *, cross_session_reuse=False, cross_pair_exposed=False):
    """Classify one validated pair into scored, contaminated, or incomplete."""
    control = pair["control"]
    treatment = pair["treatment"]
    writer = pair["briefing_writer_id"]

    contamination = set()
    missing = set()

    if pair["non_evidence_diffs"]:
        contamination.add("non_evidence_difference")
    if cross_session_reuse:
        contamination.add("shared_worker_or_session")
    if cross_pair_exposed:
        contamination.add("cross_pair_exposure")

    participants = {
        ident
        for ident in (
            control["worker_id"] if control else None,
            treatment["worker_id"] if treatment else None,
            writer,
        )
        if ident is not None
    }

    if control is None:
        missing.add("missing_control_arm")
    else:
        if (
            control["memory_enabled"] is not False
            or (control["lookup_status"] is not None and control["lookup_status"] != "disabled")
            or control["briefing_delivered"] is True
            or control["cited"] is True
            or control["leaked_answer"] is True
        ):
            contamination.add("control_memory_leak")
        if control["prior_exposure"] is True or (
            writer is not None and control["worker_id"] == writer
        ):
            contamination.add("prior_exposure")
        if control["outcome_independent"] is False or (
            control["assessor_id"] is not None and control["assessor_id"] in participants
        ):
            contamination.add("non_independent_outcome")
        if control["outcome"] is None:
            missing.add("missing_control_outcome")
        elif control["outcome_independent"] is None or control["assessor_id"] is None:
            missing.add("missing_outcome_independence")

    if treatment is None:
        missing.add("missing_treatment_arm")
    else:
        if treatment["memory_enabled"] is not True or treatment["lookup_status"] == "disabled":
            contamination.add("treatment_memory_disabled")
        if treatment["leaked_answer"] is True:
            contamination.add("treatment_answer_leak")
        if treatment["briefing_delivered"] is True and (
            treatment["briefing_access_authorized"] is False
            or treatment["lookup_status"] in NON_OK_TREATMENT_STATUSES
        ):
            contamination.add("access_boundary_violation")
        elif (
            treatment["briefing_delivered"] is True
            and treatment["briefing_access_authorized"] is None
        ):
            missing.add("missing_access_authorization")
        if treatment["cited"] is True:
            if treatment["briefing_delivered"] is False:
                contamination.add("citation_without_delivery")
            if (
                treatment["lookup_status"] in NON_OK_TREATMENT_STATUSES
                or treatment["briefing_access_authorized"] is False
            ):
                contamination.add("access_boundary_violation")
        if treatment["prior_exposure"] is True or (
            writer is not None and treatment["worker_id"] == writer
        ):
            contamination.add("prior_exposure")
        if treatment["outcome_independent"] is False or (
            treatment["assessor_id"] is not None and treatment["assessor_id"] in participants
        ):
            contamination.add("non_independent_outcome")
        if treatment["outcome"] is None:
            missing.add("missing_treatment_outcome")
        elif treatment["outcome_independent"] is None or treatment["assessor_id"] is None:
            missing.add("missing_outcome_independence")

    present_arms = [arm for arm in (control, treatment) if arm is not None]
    for arm in present_arms:
        if arm["worker_id"] is None:
            missing.add("missing_worker_identity")
        if arm["session_id"] is None:
            missing.add("missing_session_identity")
        if arm["task_input_digest"] is None:
            missing.add("missing_task_input_digest")
        if arm["policy"] is None or arm["permission"] is None or arm["output_mode"] is None:
            missing.add("missing_runtime_config")
        if arm["model"] is None:
            missing.add("missing_model")
        if any(arm["tool_budget"][k] is None for k in BUDGET_KEYS):
            missing.add("missing_tool_budget")
        if arm["prior_exposure"] is None:
            missing.add("missing_prior_exposure")
        if arm["lookup_status"] is None:
            missing.add("missing_lookup_status")
        if arm["briefing_delivered"] is None:
            missing.add("missing_delivery_status")
        if arm["leaked_answer"] is None:
            missing.add("missing_leak_check")

    if control is not None and treatment is not None:
        if (
            control["worker_id"] is not None and control["worker_id"] == treatment["worker_id"]
        ) or (
            control["session_id"] is not None and control["session_id"] == treatment["session_id"]
        ):
            contamination.add("shared_worker_or_session")
        if (
            control["task_input_digest"] is not None
            and treatment["task_input_digest"] is not None
            and control["task_input_digest"] != treatment["task_input_digest"]
        ):
            contamination.add("task_input_mismatch")
        for field in ("policy", "permission", "output_mode"):
            if (
                control[field] is not None
                and treatment[field] is not None
                and control[field] != treatment[field]
            ):
                contamination.add("non_evidence_difference")
        if (
            control["model"] is not None
            and treatment["model"] is not None
            and control["model"] != treatment["model"]
        ):
            contamination.add("model_mismatch")
        for key in BUDGET_KEYS:
            c_val = control["tool_budget"][key]
            t_val = treatment["tool_budget"][key]
            if c_val is not None and t_val is not None and c_val != t_val:
                contamination.add("tool_budget_mismatch")

        if (
            control["outcome"] == "incorrect"
            and treatment["outcome"] == "abstain"
            and treatment["briefing_delivered"] is True
            and pair["restraint_supported"] is None
        ):
            missing.add("missing_restraint_assessment")

    if (
        "prior_exposure" in contamination
        or "cross_pair_exposure" in contamination
        or "shared_worker_or_session" in contamination
    ):
        prior_exposure_state = "exposed"
    elif (
        control is None
        or treatment is None
        or control["prior_exposure"] is None
        or treatment["prior_exposure"] is None
    ):
        prior_exposure_state = "unknown"
    else:
        prior_exposure_state = "clean"

    contamination_list = sorted(contamination)
    missing_list = sorted(missing)
    if contamination_list:
        status = "contaminated"
        category = None
        transition = None
    elif missing_list:
        status = "incomplete"
        category = None
        transition = None
    else:
        status = "scored"
        pair_outcomes = (control["outcome"], treatment["outcome"])
        transition = f"{pair_outcomes[0]}->{pair_outcomes[1]}"
        if pair_outcomes == ("incorrect", "abstain"):
            if treatment["briefing_delivered"] is True and pair["restraint_supported"] is True:
                category = "supported_restraint"
            else:
                category = "unsupported_abstention"
        else:
            category = FIXED_TRANSITION_CATEGORY[pair_outcomes]

    return {
        "pair": alias,
        "task_family": pair["task_family"],
        "status": status,
        "category": category,
        "transition": transition,
        "control_outcome": control["outcome"] if control else None,
        "treatment_outcome": treatment["outcome"] if treatment else None,
        "control_model": control["model"] if control else None,
        "treatment_model": treatment["model"] if treatment else None,
        "control_tool_budget": _format_budget(control["tool_budget"]) if control else None,
        "treatment_tool_budget": _format_budget(treatment["tool_budget"]) if treatment else None,
        "prior_exposure": prior_exposure_state,
        "treatment_lookup_status": treatment["lookup_status"] if treatment else None,
        "treatment_briefing_delivered": treatment["briefing_delivered"] if treatment else None,
        "treatment_cited": treatment["cited"] if treatment else None,
        "contamination_reasons": contamination_list,
        "missing_reasons": missing_list,
    }


def wilson_interval(successes, total, z=Z_95):
    """Return a 95% Wilson score interval [low, high] for successes/total."""
    if total <= 0:
        return None
    p = successes / total
    z2 = z * z
    denom = total + z2
    center = (successes + z2 / 2.0) / denom
    margin = z * sqrt(total * p * (1.0 - p) + z2 / 4.0) / denom
    return [max(0.0, center - margin), min(1.0, center + margin)]


def newcombe_paired_ci(both_yes, treat_only, ctrl_only, neither, z=Z_95):
    """Newcombe (1998) Method 10 95% CI for paired proportion difference p1 - p2."""
    total = both_yes + treat_only + ctrl_only + neither
    if total <= 0:
        return None
    p1 = (both_yes + treat_only) / total
    p2 = (both_yes + ctrl_only) / total
    l1, u1 = wilson_interval(both_yes + treat_only, total, z=z)
    l2, u2 = wilson_interval(both_yes + ctrl_only, total, z=z)

    prod = (
        (both_yes + treat_only)
        * (ctrl_only + neither)
        * (both_yes + ctrl_only)
        * (treat_only + neither)
    )
    if prod == 0:
        phi = 0.0
    else:
        cross = both_yes * neither - treat_only * ctrl_only
        if cross > 0:
            phi = max(cross - total / 2.0, 0.0) / sqrt(prod)
        else:
            phi = cross / sqrt(prod)

    d_low = sqrt(max(0.0, (p1 - l1) ** 2 - 2.0 * phi * (p1 - l1) * (u2 - p2) + (u2 - p2) ** 2))
    d_high = sqrt(max(0.0, (u1 - p1) ** 2 - 2.0 * phi * (u1 - p1) * (p2 - l2) + (p2 - l2) ** 2))
    diff = p1 - p2
    return [max(-1.0, diff - d_low), min(1.0, diff + d_high)]


def exact_two_sided_binomial_log10_p(a, b):
    """Exact log10 two-sided binomial p-value for discordant counts (a, b) under p=0.5."""
    total = a + b
    if total == 0:
        return 0.0
    smaller = min(a, b)
    numerator = 2 * sum(comb(total, k) for k in range(smaller + 1))
    denominator = 1 << total
    if numerator >= denominator:
        return 0.0
    return log10(numerator) - total * LOG10_2


def exact_two_sided_binomial_p(a, b):
    """Exact two-sided binomial p-value, returning None only on true float64 underflow."""
    total = a + b
    if total == 0:
        return 1.0
    smaller = min(a, b)
    numerator = 2 * sum(comb(total, k) for k in range(smaller + 1))
    denominator = 1 << total
    if numerator >= denominator:
        return 1.0
    shift = max(0, numerator.bit_length() - 1000)
    mantissa = float(numerator >> shift)
    val = ldexp(mantissa, shift - total)
    return val if val > 0.0 else None


def _rate_block(count, total):
    if total <= 0:
        return {"count": 0, "rate": None, "wilson_95": None}
    return {
        "count": count,
        "rate": count / total,
        "wilson_95": wilson_interval(count, total),
    }


def _paired_gain_block(both_yes, improved, regressed, neither, p_key, *, sign_counts=None):
    total = both_yes + improved + regressed + neither
    log10_key = f"{p_key}_log10"
    underflow_key = f"{p_key}_underflow"
    if total == 0:
        return {
            "status": "missing_data",
            "estimate": None,
            "newcombe_95": None,
            p_key: None,
            log10_key: None,
            underflow_key: False,
            "discordant_pairs": 0,
            "improved_count": 0,
            "regressed_count": 0,
            "includes_zero": None,
            "small_sample": True,
            "uncertainty_flags": ["missing_data"],
        }
    delta = improved - regressed
    if delta > 0:
        status = "positive"
    elif delta < 0:
        status = "negative"
    else:
        status = "zero"
    estimate = delta / total
    ci = newcombe_paired_ci(both_yes, improved, regressed, neither)
    up, down = sign_counts if sign_counts is not None else (improved, regressed)
    log10_p = exact_two_sided_binomial_log10_p(up, down)
    p_value = exact_two_sided_binomial_p(up, down)
    underflow = p_value is None
    includes_zero = ci[0] <= 0.0 <= ci[1]
    small_sample = total < SMALL_SAMPLE_THRESHOLD

    flags = []
    if small_sample:
        flags.append("small_sample")
    if includes_zero:
        flags.append("ci_includes_zero")
    if log10_p >= LOG10_0_05:
        flags.append("exact_p_ge_0.05")

    block = {
        "status": status,
        "estimate": estimate,
        "newcombe_95": ci,
        p_key: p_value,
        log10_key: log10_p,
        underflow_key: underflow,
        "discordant_pairs": up + down,
        "improved_count": improved,
        "regressed_count": regressed,
        "includes_zero": includes_zero,
        "small_sample": small_sample,
        "uncertainty_flags": flags,
    }
    # Keep the compact report when the utility and ordinal signs coincide.
    if (up, down) != (improved, regressed):
        block["utility_discordant_pairs"] = improved + regressed
        block["sign_test_basis"] = {
            "ordering": ["incorrect", "abstain", "correct"],
            "up": up,
            "down": down,
            "ties": total - up - down,
            "estimate": (up - down) / total,
        }
    return block


def _summarize_group(entries):
    scored = [e for e in entries if e["status"] == "scored"]
    contaminated = [e for e in entries if e["status"] == "contaminated"]
    incomplete = [e for e in entries if e["status"] == "incomplete"]
    n = len(scored)

    exclusion_reasons = Counter()
    for e in contaminated:
        for reason in e["contamination_reasons"]:
            exclusion_reasons[reason] += 1

    missing_reasons = Counter()
    for e in incomplete:
        for reason in e["missing_reasons"]:
            missing_reasons[reason] += 1

    cat_counts = Counter(e["category"] for e in scored)
    trans_counts = Counter(e["transition"] for e in scored)
    ctrl_outcomes = Counter(e["control_outcome"] for e in scored)
    treat_outcomes = Counter(e["treatment_outcome"] for e in scored)

    categories = {cat: _rate_block(cat_counts[cat], n) for cat in CATEGORIES}
    transitions = {trans: trans_counts[trans] for trans in ALL_TRANSITIONS}

    both_correct = trans_counts["correct->correct"]
    treat_only_correct = trans_counts["abstain->correct"] + trans_counts["incorrect->correct"]
    ctrl_only_correct = trans_counts["correct->incorrect"] + trans_counts["correct->abstain"]
    neither_correct = n - both_correct - treat_only_correct - ctrl_only_correct

    dir_improved = cat_counts["correct_change"] + cat_counts["supported_restraint"]
    dir_regressed = cat_counts["regression"]
    dir_neutral = cat_counts["unchanged"] + cat_counts["unsupported_abstention"]

    # Reversing any scored transition must reverse its sign, regardless of
    # whether an abstention earned supported-restraint credit.
    up = treat_only_correct + trans_counts["incorrect->abstain"]
    down = ctrl_only_correct + trans_counts["abstain->incorrect"]

    scored_models = Counter(e["control_model"] for e in scored)
    all_arm_models = Counter()
    scored_budgets = Counter(e["control_tool_budget"] for e in scored)
    all_arm_budgets = Counter()
    prior_exposure_pairs = Counter()
    for e in entries:
        prior_exposure_pairs[e["prior_exposure"]] += 1
        for m_key, b_key in (
            ("control_model", "control_tool_budget"),
            ("treatment_model", "treatment_tool_budget"),
        ):
            if e[b_key] is not None:
                all_arm_models[e[m_key] if e[m_key] is not None else "missing"] += 1
                all_arm_budgets[e[b_key]] += 1

    lookup_statuses = Counter(e["treatment_lookup_status"] for e in scored)
    delivered_yes = sum(1 for e in scored if e["treatment_briefing_delivered"] is True)
    delivered_no = sum(1 for e in scored if e["treatment_briefing_delivered"] is False)
    cited_yes = sum(1 for e in scored if e["treatment_cited"] is True)
    cited_no = sum(1 for e in scored if e["treatment_cited"] is False)
    cited_missing = sum(1 for e in scored if e["treatment_cited"] is None)
    cited_by_category = {
        cat: sum(1 for e in scored if e["category"] == cat and e["treatment_cited"] is True)
        for cat in CATEGORIES
    }
    cited_on_unchanged_correct = sum(
        1
        for e in scored
        if e["transition"] == "correct->correct" and e["treatment_cited"] is True
    )

    return {
        "pair_counts": {
            "total": len(entries),
            "scored": n,
            "contaminated": len(contaminated),
            "incomplete": len(incomplete),
        },
        "exclusion_reasons": dict(sorted(exclusion_reasons.items())),
        "missing_reasons": dict(sorted(missing_reasons.items())),
        "categories": categories,
        "transitions": transitions,
        "arm_outcomes": {
            "control": {o: ctrl_outcomes[o] for o in OUTCOMES},
            "treatment": {o: treat_outcomes[o] for o in OUTCOMES},
        },
        "metrics": {
            "control_correct": _rate_block(ctrl_outcomes["correct"], n),
            "treatment_correct": _rate_block(treat_outcomes["correct"], n),
            "net_correct_gain": _paired_gain_block(
                both_correct,
                treat_only_correct,
                ctrl_only_correct,
                neither_correct,
                "mcnemar_exact_p",
            ),
            "net_directional_gain": _paired_gain_block(
                0,
                dir_improved,
                dir_regressed,
                dir_neutral,
                "sign_test_exact_p",
                sign_counts=(up, down),
            ),
        },
        "visibility": {
            "scored_models": dict(sorted(scored_models.items())),
            "all_arm_models": dict(sorted(all_arm_models.items())),
            "scored_tool_budgets": dict(sorted(scored_budgets.items())),
            "all_arm_tool_budgets": dict(sorted(all_arm_budgets.items())),
            "prior_exposure_pairs": {
                "clean": prior_exposure_pairs["clean"],
                "exposed": prior_exposure_pairs["exposed"],
                "unknown": prior_exposure_pairs["unknown"],
            },
            "treatment_lookup_statuses": dict(sorted(lookup_statuses.items())),
            "treatment_briefing_delivered": {"yes": delivered_yes, "no": delivered_no},
            "treatment_cited": {"yes": cited_yes, "no": cited_no, "missing": cited_missing},
            "cited_by_category": cited_by_category,
            "cited_on_unchanged_correct": cited_on_unchanged_correct,
        },
    }


def evaluate_pairs(pairs, *, aggregate=False):
    """Score matched pairs from pair_from_requests or load_pairs offline.

    Pass aggregate=True to omit pair rows. Inspect pair_counts, missing_reasons
    and exclusion_reasons in overall and each by_task_family entry first.
    Supply only authorized observations with public grouping labels. Missing
    outcomes stay unknown, and explicit abstentions require an observed outcome.

    For a group with n scored pairs, read metrics["net_directional_gain"]
    as follows.

    * estimate = (improved_count - regressed_count) / n measures utility.
      Its status, Newcombe interval and CI flag describe that same quantity.
    * sign_test_exact_p tests the balance of moves up and down the ordering
      incorrect < abstain < correct, conditional on discordant_pairs. Ties
      enter n but contribute no sign. This ordering is an assumption, and
      the test says nothing about whether an abstention was justified.
    * When sign_test_basis is present, read its up and down instead of using
      the utility counts for inference. Otherwise the two sets of counts
      coincide. With n = 0, status is missing_data and the utility estimate
      and sign-test p-value are unavailable.

    For example, ten unsupported incorrect -> abstain moves and ten reverse
    moves give utility -10/20. Only ten moves affect utility. All twenty
    have a sign, split 10 up and 10 down, so ordinal change is 0/20 and
    the exact p-value is 1. The utility interval can still exclude zero.
    """
    return _build_report(_classify_pairs(pairs), aggregate=aggregate)


def _classify_pairs(pairs):
    validated = validate_pairs(pairs)
    reused_sessions, cross_exposed = _index_cross_pair_contamination(validated)
    return [
        classify_pair(
            pair,
            f"pair-{idx}",
            cross_session_reuse=(idx - 1) in reused_sessions,
            cross_pair_exposed=(idx - 1) in cross_exposed,
        )
        for idx, pair in enumerate(validated, 1)
    ]


def _build_report(classified, *, aggregate):
    by_family = defaultdict(list)
    for entry in classified:
        by_family[entry["task_family"]].append(entry)

    report = {
        "schema": SCHEMA,
        "aggregate_only": bool(aggregate),
        "small_sample_threshold": SMALL_SAMPLE_THRESHOLD,
        "overall": _summarize_group(classified),
        "by_task_family": {
            family: _summarize_group(by_family[family]) for family in sorted(by_family)
        },
    }
    if not aggregate:
        report["pairs"] = classified
    return report


def _fmt_pct(value):
    if value is None:
        return "n/a"
    if 0.0 < value < 0.0005:
        return f"{value * 100:.4f}%"
    return f"{value * 100:.1f}%"


def _fmt_signed_pct(value):
    if value is None:
        return "n/a (missing data)"
    if value == 0.0:
        return "0.0%"
    sign = "+" if value > 0 else ""
    if 0.0 < abs(value) < 0.0005:
        return f"{sign}{value * 100:.4f}%"
    return f"{sign}{value * 100:.1f}%"


def _fmt_ci(ci, signed=False):
    if ci is None:
        return "n/a"
    fmt = _fmt_signed_pct if signed else _fmt_pct
    return f"[{fmt(ci[0])}, {fmt(ci[1])}]"


def _fmt_p_block(block, p_key, *, short=False):
    value = block[p_key]
    log10_p = block[f"{p_key}_log10"]
    if log10_p is None:
        return "n/a"
    if value is None or value < sys.float_info.min:
        exp = floor(log10_p)
        mantissa = 10.0 ** (log10_p - exp)
        if mantissa >= 9.995:
            mantissa = 1.0
            exp += 1
        return f"{mantissa:.2f}e{exp}"
    threshold = 0.001 if short else 0.0001
    if value < threshold:
        return f"{value:.2e}"
    return f"{value:.3f}" if short else f"{value:.4f}"


def _fmt_map(mapping):
    if not mapping:
        return "none"
    return ", ".join(f"{k}: {v}" for k, v in mapping.items())


def _md_table(headers, rows):
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(str(cell) for cell in row) + " |")
    return lines


def _fmt_uncertainty_flags(block, scored_count, threshold):
    flags = block["uncertainty_flags"]
    separate_signs = "sign_test_basis" in block
    if not flags:
        return "none"
    labels = []
    for flag in flags:
        if flag == "missing_data":
            labels.append("missing data (not negative)")
        elif flag == "small_sample":
            labels.append(f"small sample (n={scored_count} < {threshold})")
        elif flag == "ci_includes_zero":
            labels.append(("utility " if separate_signs else "") + "95% CI includes zero")
        elif flag == "exact_p_ge_0.05":
            labels.append(("ordinal " if separate_signs else "") + "exact p >= 0.05")
        else:
            labels.append(flag)
    return "; ".join(labels)


def _fmt_ordinal_sign(block):
    basis = block["sign_test_basis"]
    return (
        f"ordinal change {_fmt_signed_pct(basis['estimate'])} "
        f"({basis['up']} up, {basis['down']} down, {basis['ties']} tied), "
        f"exact sign p={_fmt_p_block(block, 'sign_test_exact_p')}"
    )


def _fmt_gain_cell(block, p_key):
    if block["estimate"] is None:
        return "missing data"
    if "sign_test_basis" in block:
        return (
            f"utility {_fmt_signed_pct(block['estimate'])} "
            f"{_fmt_ci(block['newcombe_95'], signed=True)} ({block['status']}). "
            f"{_fmt_ordinal_sign(block)}"
        )
    return (
        f"{_fmt_signed_pct(block['estimate'])} "
        f"{_fmt_ci(block['newcombe_95'], signed=True)}, "
        f"p={_fmt_p_block(block, p_key, short=True)} ({block['status']})"
    )


def format_markdown(report):
    """Render a deterministic Markdown report with no private identifiers."""
    overall = report["overall"]
    pc = overall["pair_counts"]
    net_c = overall["metrics"]["net_correct_gain"]
    net_d = overall["metrics"]["net_directional_gain"]
    vis = overall["visibility"]
    threshold = report["small_sample_threshold"]

    if "sign_test_basis" in net_d:
        directional_lines = [
            f"- Net directional gain (descriptive utility): {_fmt_signed_pct(net_d['estimate'])} "
            f"(status: {net_d['status']}, 95% Newcombe {_fmt_ci(net_d['newcombe_95'], signed=True)})",
            f"- Paired {_fmt_ordinal_sign(net_d)}",
            f"  The test uses {net_d['discordant_pairs']} changed outcomes ranked incorrect "
            "below abstain below correct. Both estimates use all scored pairs. "
            "Unsupported abstentions receive zero utility credit. "
            "The p-value tests ordinal balance only.",
        ]
    else:
        directional_lines = [
            f"- Net directional gain (correct changes + supported restraint - regressions): "
            f"{_fmt_signed_pct(net_d['estimate'])} (status: {net_d['status']}; "
            f"95% Newcombe {_fmt_ci(net_d['newcombe_95'], signed=True)}; "
            f"exact sign p={_fmt_p_block(net_d, 'sign_test_exact_p')})",
        ]

    lines = [
        "# Briefing decision gain report",
        "",
        "Matched trial comparison against the no-memory control. Contaminated pairs are excluded "
        "with explicit reasons. Incomplete pairs remain separate so missing data is never reported "
        "as a negative result.",
        "",
        "## Overall summary",
        "",
        f"- Pairs: {pc['total']} total ({pc['scored']} scored, {pc['contaminated']} contaminated, "
        f"{pc['incomplete']} incomplete)",
        f"- Control correct: {overall['metrics']['control_correct']['count']}/{pc['scored']} "
        f"{_fmt_pct(overall['metrics']['control_correct']['rate'])} "
        f"(95% Wilson {_fmt_ci(overall['metrics']['control_correct']['wilson_95'])})",
        f"- Treatment correct: {overall['metrics']['treatment_correct']['count']}/{pc['scored']} "
        f"{_fmt_pct(overall['metrics']['treatment_correct']['rate'])} "
        f"(95% Wilson {_fmt_ci(overall['metrics']['treatment_correct']['wilson_95'])})",
        f"- Net correct gain: {_fmt_signed_pct(net_c['estimate'])} "
        f"(status: {net_c['status']}; 95% Newcombe {_fmt_ci(net_c['newcombe_95'], signed=True)}; "
        f"exact McNemar p={_fmt_p_block(net_c, 'mcnemar_exact_p')})",
        *directional_lines,
        f"- Cited on unchanged-correct pairs: {vis['cited_on_unchanged_correct']}",
        f"- Uncertainty (net correct gain): {_fmt_uncertainty_flags(net_c, pc['scored'], threshold)}",
        f"- Uncertainty (net directional gain): {_fmt_uncertainty_flags(net_d, pc['scored'], threshold)}",
    ]

    lines.extend(["", "## Outcome breakdown (scored pairs)", ""])
    cat_rows = []
    for cat in CATEGORIES:
        block = overall["categories"][cat]
        cat_rows.append([
            cat,
            f"{block['count']}/{pc['scored']}",
            _fmt_pct(block["rate"]),
            _fmt_ci(block["wilson_95"]),
            vis["cited_by_category"][cat],
        ])
    lines.extend(_md_table(["Category", "Pairs", "Rate", "95% Wilson CI", "Treatment cited"], cat_rows))

    lines.extend(["", "## Transition matrix (control -> treatment)", ""])
    trans_rows = []
    for ctrl in OUTCOMES:
        trans_rows.append([
            ctrl,
            overall["transitions"][f"{ctrl}->correct"],
            overall["transitions"][f"{ctrl}->abstain"],
            overall["transitions"][f"{ctrl}->incorrect"],
        ])
    lines.extend(_md_table(["Control \\ Treatment", "correct", "abstain", "incorrect"], trans_rows))

    lines.extend(["", "## By task family", ""])
    fam_rows = []
    for family, summary in report["by_task_family"].items():
        fpc = summary["pair_counts"]
        fc = summary["categories"]
        fnc = summary["metrics"]["net_correct_gain"]
        fnd = summary["metrics"]["net_directional_gain"]
        fvis = summary["visibility"]
        if fpc["scored"] == 0:
            unc_text = "missing data (not negative)"
        else:
            c_txt = _fmt_uncertainty_flags(fnc, fpc["scored"], threshold)
            d_txt = _fmt_uncertainty_flags(fnd, fpc["scored"], threshold)
            unc_text = c_txt if c_txt == d_txt else f"correct: {c_txt} / directional: {d_txt}"
        fam_rows.append([
            family,
            f"{fpc['scored']}/{fpc['total']} ({fpc['contaminated']} contam, {fpc['incomplete']} inc)",
            fc["correct_change"]["count"],
            fc["supported_restraint"]["count"],
            fc["regression"]["count"],
            fc["unchanged"]["count"],
            fc["unsupported_abstention"]["count"],
            _fmt_gain_cell(fnc, "mcnemar_exact_p"),
            _fmt_gain_cell(fnd, "sign_test_exact_p"),
            unc_text,
            _fmt_map(fvis["scored_models"]),
            _fmt_map(fvis["scored_tool_budgets"]),
            f"clean={fvis['prior_exposure_pairs']['clean']}, "
            f"exposed={fvis['prior_exposure_pairs']['exposed']}, "
            f"unknown={fvis['prior_exposure_pairs']['unknown']}",
        ])
    lines.extend(_md_table(
        [
            "Task family",
            "Scored/Total",
            "Correct change",
            "Supported restraint",
            "Regression",
            "Unchanged",
            "Unsupported abstention",
            "Net correct gain (95% CI)",
            "Net directional gain (95% CI)",
            "Uncertainty",
            "Scored models",
            "Scored tool budgets",
            "Prior exposure",
        ],
        fam_rows,
    ))

    lines.extend(["", "## Visibility and exclusions", ""])
    lines.append(f"- Scored models: {_fmt_map(vis['scored_models'])}")
    lines.append(f"- All recorded arm models: {_fmt_map(vis['all_arm_models'])}")
    lines.append(f"- Scored tool budgets: {_fmt_map(vis['scored_tool_budgets'])}")
    lines.append(f"- All recorded arm tool budgets: {_fmt_map(vis['all_arm_tool_budgets'])}")
    lines.append(
        f"- Prior exposure pairs: clean={vis['prior_exposure_pairs']['clean']}, "
        f"exposed={vis['prior_exposure_pairs']['exposed']}, "
        f"unknown={vis['prior_exposure_pairs']['unknown']}"
    )
    lines.append(
        f"- Treatment lookup statuses (scored): {_fmt_map(vis['treatment_lookup_statuses'])}"
    )
    lines.append(
        f"- Treatment briefing delivered (scored): yes={vis['treatment_briefing_delivered']['yes']}, "
        f"no={vis['treatment_briefing_delivered']['no']}"
    )
    lines.append(
        f"- Treatment citations (scored): yes={vis['treatment_cited']['yes']}, "
        f"no={vis['treatment_cited']['no']}, missing={vis['treatment_cited']['missing']}"
    )
    lines.append(f"- Contamination exclusion reasons: {_fmt_map(overall['exclusion_reasons'])}")
    lines.append(f"- Incomplete data reasons: {_fmt_map(overall['missing_reasons'])}")

    if "pairs" in report:
        lines.extend(["", "## Aliased pair audit", ""])
        pair_rows = []
        for entry in report["pairs"]:
            reasons = entry["contamination_reasons"] or entry["missing_reasons"]
            pair_rows.append([
                entry["pair"],
                entry["task_family"],
                entry["status"],
                entry["category"] or "n/a",
                entry["transition"] or "n/a",
                entry["prior_exposure"],
                entry["control_model"] or "missing",
                entry["treatment_model"] or "missing",
                ", ".join(reasons) if reasons else "none",
            ])
        lines.extend(_md_table(
            [
                "Pair",
                "Family",
                "Status",
                "Category",
                "Transition",
                "Prior exposure",
                "Control model",
                "Treatment model",
                "Reasons",
            ],
            pair_rows,
        ))

    return "\n".join(lines) + "\n"


class _SafeArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that never echoes raw CLI argument values or file paths on error."""

    def error(self, message):
        print("error: invalid command-line arguments", file=sys.stderr)
        raise SystemExit(2)


def main(argv=None):
    parser = _SafeArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--input",
        type=Path,
        default=FIXTURE,
        help="Path to a JSONL file of matched trial pairs (default: synthetic fixture).",
    )
    parser.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="Output format (default: markdown).",
    )
    parser.add_argument(
        "--aggregate",
        action="store_true",
        help="Emit aggregate counts, rates, and visibility summaries without per-pair rows.",
    )
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if type(exc.code) is int else 2
    try:
        pairs = load_pairs(args.input)
        report = evaluate_pairs(pairs, aggregate=args.aggregate)
    except InputError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    if args.format == "json":
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        sys.stdout.write(format_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
