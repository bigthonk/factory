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


def _same_base_assignment(left: Request, right: Request) -> bool:
    return (
        left.id == right.id
        and left.issue == right.issue
        and left.policy == right.policy
        and left.permission == right.permission
        and left.output == right.output
        and left.budget == right.budget
        and left.exclude_providers == right.exclude_providers
        and task_input_digest(left) == task_input_digest(right)
    )


def task_input_digest(request: Request) -> str:
    """Compute a canonical SHA-256 digest of worker-visible non-memory prompt content."""
    if not isinstance(request, Request):
        raise TypeError("expected providers.contract.Request")
    payload = {
        "instructions": request.instructions,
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
    treatment_prepared: Prepared,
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
    """Build a privacy-preserving trial pair record from Factory Request/Prepared arms.

    Enforces the workers.assignment_evidence.prepare review boundary:
    - Requires the trusted Prepared object produced for this exact treatment assignment.
    - Accepts treatment memory fields as verified delivery only when treatment_request
      equals treatment_prepared.request identically, the Brief is OK with no warnings
      and nonempty text, memory_brief matches Brief.text, and memory_review is valid
      scope JSON.
    - Leak checks default to None (unverified -> missing_leak_check) unless explicitly
      supplied or directly observed via leaked memory fields on control.
    - Raw instructions, untrusted payloads, and brief text are never copied into output.
    """
    if not isinstance(control_request, Request) or not isinstance(treatment_request, Request):
        raise TypeError("control_request and treatment_request must be Request instances")
    if not isinstance(control_brief, Brief):
        raise TypeError("control_brief must be a Brief instance")
    if not isinstance(treatment_prepared, Prepared):
        raise TypeError("treatment_prepared must be a workers.assignment_evidence.Prepared instance")
    if control_request.id == treatment_request.id:
        raise ValueError("control and treatment requests must have distinct attempt IDs")

    treatment_brief = treatment_prepared.brief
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

    base_matches_prepared = _same_base_assignment(treatment_request, treatment_prepared.request)
    if not base_matches_prepared:
        non_evidence_diffs.append("prepared_request_mismatch")

    control_mem = _memory_fields(control_request)
    control_has_memory = bool(control_mem)
    effective_control_delivered = control_has_memory
    effective_control_leaked = True if control_has_memory else control_leaked_answer

    treatment_mem = _memory_fields(treatment_request)
    # Record observed delivery separately from review verification so unauthorized
    # or unverified memory fields injected into the request remain visible in the audit.
    treatment_delivered = bool(treatment_mem)
    if treatment_delivered:
        verified_delivery = (
            base_matches_prepared
            and treatment_request == treatment_prepared.request
            and set(treatment_mem) == set(RESERVED_MEMORY_KEYS)
            and treatment_brief.status is LookupStatus.OK
            and not treatment_brief.warnings
            and bool(treatment_brief.text)
            and treatment_mem.get("memory_brief") == treatment_brief.text
            and _valid_review_json(treatment_mem.get("memory_review"))
        )
        if not verified_delivery:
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
