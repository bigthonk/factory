"""Bridge Factory's Request and preflight Brief interfaces into matched trial pairs."""
import hashlib
import json

from integrations.exograph.preflight import Brief, Status as LookupStatus
from providers.contract import Request, strict_json
from workers.assignment_evidence import Prepared

RESERVED_MEMORY_KEYS = ("memory_brief", "memory_review")
REVIEW_SCOPE_KEYS = frozenset(("repository", "revision", "expires_at"))


def _non_memory_untrusted(request: Request):
    return sorted(
        (key, value)
        for key, value in request.untrusted
        if key not in RESERVED_MEMORY_KEYS
    )


def _memory_fields(request: Request):
    return {
        key: value
        for key, value in request.untrusted
        if key in RESERVED_MEMORY_KEYS
    }


def _valid_review_json(text):
    if type(text) is not str:
        return False
    try:
        parsed = strict_json(text)
    except ValueError:
        return False
    if type(parsed) is not dict or set(parsed) != REVIEW_SCOPE_KEYS:
        return False
    return (
        type(parsed["repository"]) is str
        and bool(parsed["repository"].strip())
        and type(parsed["revision"]) is str
        and bool(parsed["revision"].strip())
        and type(parsed["expires_at"]) is int
        and 0 < parsed["expires_at"] < 2**53
    )


def task_input_digest(request: Request) -> str:
    """Compute a canonical SHA-256 digest of non-memory task inputs without leaking prose."""
    if not isinstance(request, Request):
        raise TypeError("expected providers.contract.Request")
    payload = {
        "issue": request.issue,
        "instructions": request.instructions,
        "exclude_providers": sorted(request.exclude_providers),
        "untrusted": _non_memory_untrusted(request),
    }
    encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def pair_from_requests(
    *,
    pair_id: str,
    task_family: str,
    control_request: Request,
    treatment_request: Request,
    control_brief: Brief,
    treatment_brief: Brief = None,
    treatment_prepared: Prepared = None,
    expected_memory_review=None,
    control_model,
    treatment_model,
    control_tool_calls,
    treatment_tool_calls,
    control_worker_id,
    treatment_worker_id,
    control_session_id,
    treatment_session_id,
    control_prior_exposure,
    treatment_prior_exposure,
    control_outcome,
    treatment_outcome,
    control_outcome_independent,
    treatment_outcome_independent,
    control_assessor_id,
    treatment_assessor_id,
    briefing_writer_id=None,
    restraint_supported=None,
    control_cited=False,
    treatment_cited=None,
    treatment_briefing_access_authorized=None,
    control_leaked_answer=None,
    treatment_leaked_answer=None,
    control_memory_enabled=False,
    treatment_memory_enabled=True,
    extra_non_evidence_diffs=(),
):
    """Build a privacy-preserving trial pair record from two Factory Request/Brief arms.

    Enforces the workers.assignment_evidence review boundary: treatment memory fields
    are accepted as verified delivery only when the preflight Brief is OK with no
    warnings and both memory_brief and memory_review match the trusted preparation
    result. Leak checks default to None (unverified -> missing_leak_check) unless
    explicitly supplied or directly observed via leaked memory fields on control.
    Raw instructions, untrusted payloads, and brief text are never copied into output.
    """
    if not isinstance(control_request, Request) or not isinstance(treatment_request, Request):
        raise TypeError("control_request and treatment_request must be Request instances")
    if not isinstance(control_brief, Brief):
        raise TypeError("control_brief must be a Brief instance")

    expected_prep_mem = None
    if treatment_prepared is not None:
        if not isinstance(treatment_prepared, Prepared):
            raise TypeError("treatment_prepared must be a Prepared instance")
        if treatment_brief is None:
            treatment_brief = treatment_prepared.brief
        elif treatment_brief != treatment_prepared.brief:
            raise ValueError("treatment_brief does not match treatment_prepared.brief")
        expected_prep_mem = _memory_fields(treatment_prepared.request)
        if expected_memory_review is None:
            expected_memory_review = expected_prep_mem.get("memory_review")

    if not isinstance(treatment_brief, Brief):
        raise TypeError("provide treatment_brief or treatment_prepared")
    if control_request.id == treatment_request.id:
        raise ValueError("control and treatment requests must have distinct attempt IDs")

    non_evidence_diffs = list(extra_non_evidence_diffs)
    if control_request.issue != treatment_request.issue:
        non_evidence_diffs.append("issue_changed")
    if control_request.instructions != treatment_request.instructions:
        non_evidence_diffs.append("instructions_changed")
    if control_request.exclude_providers != treatment_request.exclude_providers:
        non_evidence_diffs.append("exclude_providers_changed")
    if _non_memory_untrusted(control_request) != _non_memory_untrusted(treatment_request):
        non_evidence_diffs.append("untrusted_input_changed")
    if (
        control_request.budget.total_seconds != treatment_request.budget.total_seconds
        or control_request.budget.total_tokens != treatment_request.budget.total_tokens
        or control_request.budget.spend_cents != treatment_request.budget.spend_cents
    ):
        non_evidence_diffs.append("budget_total_changed")

    control_mem = _memory_fields(control_request)
    control_has_memory = bool(control_mem)
    effective_control_delivered = control_has_memory
    effective_control_leaked = True if control_has_memory else control_leaked_answer

    treatment_mem = _memory_fields(treatment_request)
    if not treatment_mem:
        treatment_delivered = False
    else:
        review_matches = (
            expected_memory_review is not None
            and _valid_review_json(expected_memory_review)
            and treatment_mem.get("memory_review") == expected_memory_review
        )
        prepared_matches = expected_prep_mem is None or treatment_mem == expected_prep_mem
        if (
            set(treatment_mem) == set(RESERVED_MEMORY_KEYS)
            and treatment_brief.status is LookupStatus.OK
            and not treatment_brief.warnings
            and bool(treatment_brief.text)
            and treatment_mem.get("memory_brief") == treatment_brief.text
            and review_matches
            and prepared_matches
        ):
            treatment_delivered = True
        else:
            treatment_delivered = False
            non_evidence_diffs.append("unverified_memory_field")

    def _build_arm(
        request,
        brief,
        model,
        tool_calls,
        worker_id,
        session_id,
        prior_exposure,
        memory_enabled,
        delivered,
        authorized,
        cited,
        leaked,
        outcome,
        independent,
        assessor_id,
    ):
        return {
            "attempt_id": request.id,
            "worker_id": worker_id,
            "session_id": session_id,
            "task_input_digest": task_input_digest(request),
            "policy": request.policy,
            "permission": request.permission,
            "output_mode": request.output,
            "model": model,
            "tool_budget": {
                "tool_calls": tool_calls,
                "attempt_seconds": request.budget.attempt_seconds,
                "attempt_tokens": request.budget.attempt_tokens,
            },
            "prior_exposure": prior_exposure,
            "memory_enabled": memory_enabled,
            "lookup_status": brief.status.value,
            "briefing_delivered": delivered,
            "briefing_access_authorized": authorized,
            "cited": cited,
            "leaked_answer": leaked,
            "outcome": outcome,
            "outcome_independent": independent,
            "assessor_id": assessor_id,
        }

    return {
        "pair_id": pair_id,
        "task_family": task_family,
        "briefing_writer_id": briefing_writer_id,
        "restraint_supported": restraint_supported,
        "non_evidence_diffs": sorted(set(non_evidence_diffs)),
        "control": _build_arm(
            control_request,
            control_brief,
            control_model,
            control_tool_calls,
            control_worker_id,
            control_session_id,
            control_prior_exposure,
            control_memory_enabled,
            effective_control_delivered,
            None,
            control_cited,
            effective_control_leaked,
            control_outcome,
            control_outcome_independent,
            control_assessor_id,
        ),
        "treatment": _build_arm(
            treatment_request,
            treatment_brief,
            treatment_model,
            treatment_tool_calls,
            treatment_worker_id,
            treatment_session_id,
            treatment_prior_exposure,
            treatment_memory_enabled,
            treatment_delivered,
            treatment_briefing_access_authorized,
            treatment_cited,
            treatment_leaked_answer,
            treatment_outcome,
            treatment_outcome_independent,
            treatment_assessor_id,
        ),
    }
