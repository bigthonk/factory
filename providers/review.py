"""Read-only review by another provider, blind to earlier conclusions, with quota-interruption recovery."""
import argparse
import copy
from dataclasses import asdict, dataclass, replace
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Dict, Optional, Tuple

from contract import (
    OPERATOR_CAUSES, PROVIDERS, STATUSES, Budget, Outcome, Request,
    is_count, strict_json, valid_output,
)
from clients import client_type, fake_clients
from config import Config, Policy, parse_config
from selection import OBSERVED, Result, eligible_routes, run as run_selection

INSTRUCTIONS = (
    "Review the change against the acceptance criteria. Do not modify files. "
    "Report each defect with severity, path, line and claim."
)

VERDICT_STATES = ("no_verdict", "partial_findings", "completed_review")
SEVERITIES = ("blocker", "should-fix", "nit")
SEVERITY_RANK = {name: index for index, name in enumerate(SEVERITIES)}
FINDING_SOURCES = ("prior", "partial", "completed")
CHECKPOINT_VERSION = 1
ALLOWED_CHANGE_KEYS = frozenset(
    {"id", "issue", "author_provider", "revision", "criteria", "diff", "author_identity"}
)
REQUIRED_CHANGE_KEYS = ("id", "issue", "author_provider", "revision", "criteria", "diff")
DEFAULT_PLAN_BUDGET = Budget(
    attempt_seconds=60,
    total_seconds=180,
    attempt_tokens=2000,
    total_tokens=6000,
    spend_cents=0,
)

# Causes that can be satisfied by switching when the operator policy lists them.
_RESERVE_FALLBACK_MAP = {
    "quota_exhausted": "quota_exhausted",
    "quota_reserve_protected": "quota_exhausted",
    "quota_unavailable": "quota_unavailable",
    "quota_balance_unknown": "quota_unavailable",
    "auth_required": "auth_required",
    "timeout": "timeout",
    "malformed": "malformed",
    "failed": "failed",
    "disconnected": "failed",
}


def _flat(text):
    """Words only, so diff markers, comments and wrapping do not hide a quote."""
    return " ".join(re.findall(r"\w+", text.lower()))


def _nonempty_str(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(name + " must be a nonempty string")
    return value


def _normalize_identity(value, name="identity"):
    return _nonempty_str(value, name).strip().casefold()


def _is_nonneg_number(value):
    return (
        isinstance(value, (int, float))
        and type(value) is not bool
        and math.isfinite(value)
        and value >= 0
    )


def _usage_tokens(usage):
    """Return (count, exact), matching providers/selection.py accounting."""
    usage = usage or {}
    parts = (usage.get("input_tokens") or 0) + (usage.get("output_tokens") or 0)
    total = usage.get("total_tokens")
    return max(parts, total or 0), total is not None


def _validate_change(change):
    if not isinstance(change, dict):
        raise ValueError("change must be an object")
    missing = [key for key in REQUIRED_CHANGE_KEYS if key not in change]
    extra = sorted(set(change) - ALLOWED_CHANGE_KEYS)
    if missing or extra:
        raise ValueError("change fields invalid: missing %s, unknown %s" % (sorted(missing), extra))
    for key in ("id", "issue", "revision", "criteria", "diff"):
        _nonempty_str(change[key], "change." + key)
    if change["author_provider"] not in PROVIDERS:
        raise ValueError("unknown author provider")
    if "author_identity" in change and change["author_identity"] is not None:
        _nonempty_str(change["author_identity"], "change.author_identity")
    return copy.deepcopy(change)


def _validate_finding_payload(row):
    """Validate a single finding dict (FINDINGS_SCHEMA fields plus optional id)."""
    if not isinstance(row, dict):
        raise ValueError("finding must be an object")
    allowed = {"severity", "path", "line", "claim", "id"}
    required = {"severity", "path", "line", "claim"}
    keys = set(row)
    if not required <= keys or not keys <= allowed:
        raise ValueError("finding has missing or unknown fields")
    if row["severity"] not in SEVERITIES:
        raise ValueError("invalid finding severity")
    _nonempty_str(row["path"], "finding.path")
    _nonempty_str(row["claim"], "finding.claim")
    if not is_count(row["line"], 1):
        raise ValueError("finding.line must be a positive integer")
    finding_id = row.get("id")
    if finding_id is not None:
        _nonempty_str(finding_id, "finding.id")
    return {
        "id": finding_id,
        "severity": row["severity"],
        "path": row["path"],
        "line": row["line"],
        "claim": row["claim"],
    }


def _finding_fingerprint(finding):
    digest = hashlib.sha256(
        json.dumps(
            [finding["path"], finding["line"], finding["claim"]],
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()[:12]
    return "%s:%d:%s" % (finding["path"], finding["line"], digest)


def _same_defect(first, second):
    return (
        first["path"] == second["path"]
        and first["line"] == second["line"]
        and first["claim"] == second["claim"]
    )


def _make_tracked_finding(raw, *, revision, source, route=None, confirmed=True):
    item = _validate_finding_payload(raw)
    if source not in FINDING_SOURCES:
        raise ValueError("invalid finding source")
    if type(confirmed) is not bool:
        raise ValueError("finding.confirmed must be true or false")
    finding_id = item["id"] or _finding_fingerprint(item)
    return {
        "id": finding_id,
        "severity": item["severity"],
        "path": item["path"],
        "line": item["line"],
        "claim": item["claim"],
        "revision": revision,
        "source": source,
        "route": route,
        "confirmed": confirmed,
    }


def _check_blind_quotes(change, prior):
    visible = " %s " % _flat(" ".join(str(value) for value in change.values()))
    claims = [_flat(row["claim"]) for row in prior]
    if any(claim and " %s " % claim in visible for claim in claims):
        raise ValueError("the change already quotes an earlier conclusion")


class BlindReview:
    """Holds earlier conclusions back until independent findings are recorded."""

    def __init__(self, change, prior, prior_author_providers=()):
        if change["author_provider"] not in PROVIDERS:
            raise ValueError("unknown author provider")
        extra_authors = frozenset(prior_author_providers)
        if not extra_authors <= set(PROVIDERS):
            raise ValueError("unknown prior author provider")
        self._author_providers = frozenset({change["author_provider"]}) | extra_authors
        self._change = copy.deepcopy(change)
        self._prior = copy.deepcopy(prior)
        self._findings = None
        _check_blind_quotes(change, prior)

    def _request_id(self):
        return "review-%s-%s" % (self._change["id"], self._change["revision"])

    def request(self, budget, policy="review"):
        """Build the reviewer's request. It never mentions that a prior review exists."""
        change = self._change
        return Request(
            id=self._request_id(),
            issue=change["issue"],
            policy=policy,
            instructions=INSTRUCTIONS,
            budget=budget,
            untrusted=tuple((key, change[key]) for key in ("criteria", "revision", "diff")),
            permission="read-only",
            output="findings",
            exclude_providers=self._author_providers,
        )

    def record(self, result):
        outcome = result.outcome
        if self._findings is not None:
            raise ValueError("independent findings are already recorded")
        if result.state != "succeeded" or outcome is None or outcome.request != self._request_id():
            raise ValueError("no completed review of this revision")
        if outcome.provider in self._author_providers:
            raise ValueError("the author's provider cannot review its own change")
        self._findings = copy.deepcopy(outcome.output["findings"])

    def prior_conclusions(self):
        if self._findings is None:
            raise PermissionError("record independent findings first")
        return copy.deepcopy(self._prior)

    def compare(self):
        """Match by location only. Whether two claims agree is for a person."""
        prior = {(row["path"], row["line"]) for row in self.prior_conclusions()}
        found = {(row["path"], row["line"]) for row in self._findings}
        name = "{0[0]}:{0[1]}".format
        return {
            "both": sorted(map(name, prior & found)),
            "only_independent": sorted(map(name, found - prior)),
            "only_prior": sorted(map(name, prior - found)),
        }


@dataclass(frozen=True)
class AttemptAssessment:
    """Observable classification of one independent review attempt."""

    verdict_state: str  # no_verdict, partial_findings or completed_review
    provider_status: Optional[str]
    reason: str
    is_complete: bool
    is_clean: bool
    missing_data: bool
    operator_stop: bool
    model_verified: bool = False
    replayed: bool = False
    findings: Tuple[Dict[str, Any], ...] = ()
    route: Optional[str] = None
    provider: Optional[str] = None
    model: Optional[str] = None
    request_id: Optional[str] = None

    def to_dict(self):
        data = asdict(self)
        data["findings"] = [copy.deepcopy(item) for item in self.findings]
        return data


@dataclass(frozen=True)
class RecoveryPlan:
    """Next permitted action for an unfinished independent review."""

    action: str  # resume, reassign, wait_for_resume, refresh_observation, pause, pause_for_operator, completed
    revision: str
    reason: str
    route: Optional[str] = None
    provider: Optional[str] = None
    model: Optional[str] = None
    earliest_resume_at: Optional[int] = None
    requires_fresh_observation: bool = False
    reassignment: bool = False
    missing_data: bool = False
    handoff: Optional[Dict[str, Any]] = None
    route_decisions: Tuple[Dict[str, Any], ...] = ()
    resume_candidates: Tuple[Dict[str, Any], ...] = ()
    counts: Tuple[Tuple[str, int], ...] = ()
    unresolved_blockers: int = 0

    def to_dict(self):
        return {
            "action": self.action,
            "revision": self.revision,
            "reason": self.reason,
            "route": self.route,
            "provider": self.provider,
            "model": self.model,
            "earliest_resume_at": self.earliest_resume_at,
            "requires_fresh_observation": self.requires_fresh_observation,
            "reassignment": self.reassignment,
            "missing_data": self.missing_data,
            "handoff": copy.deepcopy(self.handoff),
            "route_decisions": [copy.deepcopy(item) for item in self.route_decisions],
            "resume_candidates": [copy.deepcopy(item) for item in self.resume_candidates],
            "counts": dict(self.counts),
            "unresolved_blockers": self.unresolved_blockers,
        }


def _extract_partial_findings(outcome, partial_findings):
    """Return validated partial findings captured before an interruption."""
    captured = []
    if partial_findings is not None:
        if not isinstance(partial_findings, (list, tuple)):
            raise ValueError("partial_findings must be a list or tuple")
        for row in partial_findings:
            captured.append(_validate_finding_payload(row))
    if outcome is not None and isinstance(outcome.output, dict):
        rows = outcome.output.get("findings")
        if isinstance(rows, list):
            # Keep individually valid rows even if the envelope is malformed.
            # A local ID is allowed here but never makes a provider verdict valid.
            for row in rows:
                try:
                    captured.append(_validate_finding_payload(row))
                except ValueError:
                    continue
    return tuple(captured)


def classify_attempt(
    outcome,
    *,
    expected_request_id=None,
    expected_route=None,
    route_config=None,
    author_providers=(),
    author_identities=(),
    reviewer_identity=None,
    partial_findings=None,
    disconnected=False,
):
    """Classify one review attempt as no_verdict, partial_findings or completed_review.

    Never treats timeout, quota stop, disconnect, missing outcome, paid access,
    model mismatch, capability gap or non-independent authorship as a completed
    or clean review.
    """
    excluded_providers = frozenset(author_providers)
    excluded_identities = frozenset(
        _normalize_identity(item, "author_identity") for item in author_identities
    )
    normalized_reviewer = (
        _normalize_identity(reviewer_identity, "reviewer_identity")
        if reviewer_identity is not None
        else None
    )
    if outcome is not None and not isinstance(outcome, Outcome):
        raise ValueError("outcome must be an Outcome or None")
    captured = _extract_partial_findings(outcome, partial_findings)
    if outcome is None:
        return AttemptAssessment(
            "partial_findings" if captured else "no_verdict", None,
            "missing_outcome", False, False, True, False, findings=captured,
        )

    status = outcome.status
    base = dict(
        provider_status=status, route=outcome.route, provider=outcome.provider,
        model=outcome.model, request_id=outcome.request,
        model_verified=outcome.reported_model is not None and outcome.reported_model == outcome.model,
    )

    stale = expected_request_id is not None and outcome.request != expected_request_id

    def incomplete(reason, *, stop=False, missing=False, retain=False):
        rows = captured if retain else ()
        if stale:
            reason, stop, missing = "stale_revision", False, False
        return AttemptAssessment(
            verdict_state="partial_findings" if rows else "no_verdict",
            reason=reason, is_complete=False, is_clean=False, missing_data=missing,
            operator_stop=stop, findings=rows, **base,
        )

    if outcome.access != "subscription":
        return incomplete("paid_calls_not_permitted", stop=True)
    if outcome.cost_cents is not None and (
        not is_count(outcome.cost_cents) or outcome.cost_cents > 0
    ):
        return incomplete("unexpected_billing", stop=True)
    if outcome.reported_model is not None and not base["model_verified"]:
        return incomplete("model_mismatch", stop=True)
    if expected_route is not None and outcome.route != expected_route:
        return incomplete("route_mismatch", stop=True)
    if route_config is not None:
        if outcome.model != route_config.model:
            base["model_verified"] = False
            return incomplete("model_mismatch", stop=True)
        if (outcome.route, outcome.provider, outcome.access) != (
            route_config.name, route_config.provider, route_config.access
        ):
            return incomplete("route_mismatch", stop=True)
        if not {"text", "structured_output"} <= client_type(route_config).capabilities:
            return incomplete("capability_missing", stop=True)
    if outcome.provider in excluded_providers:
        return incomplete("provider_excluded", stop=True)
    if normalized_reviewer in excluded_identities:
        return incomplete("author_identity_excluded", stop=True)
    if excluded_identities and normalized_reviewer is None:
        return incomplete("reviewer_identity_missing", stop=True, missing=True)
    if status in OPERATOR_CAUSES or status == "cancelled":
        return incomplete(status, stop=True, retain=status not in ("model_mismatch", "unexpected_billing"))
    if status != "succeeded":
        return incomplete(status, retain=True, missing=status == "quota_unavailable")
    if disconnected:
        return incomplete("disconnected", retain=True)
    if not valid_output("findings", outcome.output):
        return incomplete("malformed", retain=True)
    if stale:
        # A completed old verdict is inapplicable. Separate adapter partials
        # can still contain evidence from an interruption.
        captured = _extract_partial_findings(None, partial_findings)
        return incomplete("stale_revision", retain=True)

    return AttemptAssessment(
        verdict_state="completed_review", reason="completed", is_complete=True,
        is_clean=not captured, missing_data=not base["model_verified"],
        operator_stop=False, findings=tuple(
            _validate_finding_payload(row) for row in outcome.output["findings"]
        ), **base,
    )


def _inspect_observation(route, observations, *, now, max_observation_age, reserve, required_units, route_block):
    """Evaluate one route's observable capacity, freshness, overage proof and reserve.

    Distinguishes missing/stale data from confirmed negative capacity results,
    and retains recorded reset timing when newer observations omit it.
    """
    if not isinstance(observations, dict):
        raise ValueError("observations must be a mapping")
    raw = observations.get(route.name)
    if raw is not None and not isinstance(raw, dict):
        raise ValueError("observation for %s must be an object" % route.name)
    row = raw or {}
    state = row.get("state")
    if state is not None and state not in OBSERVED:
        raise ValueError("unknown observation for " + route.name)
    for key in ("observed_at", "reset_at", "remaining", "reserve"):
        if row.get(key) is not None and not is_count(row[key]):
            raise ValueError("%s must be a nonnegative integer" % key)
    observed_at = row.get("observed_at")
    reset = row.get("reset_at")
    overages = row.get("overages_off")
    block = route_block or {}
    recorded_reset = block.get("reset_at")
    prior = block.get("status")
    watermark = max(
        (t for t in (block.get("recorded_at"), block.get("blocked_observed_at")) if t is not None),
        default=None,
    )

    def decision(status, detail=None, *, missing=False, at=None, blocked=False):
        cause = _RESERVE_FALLBACK_MAP.get(status, "failed")
        effective = status if status in OBSERVED else (
            cause if cause in OBSERVED else "quota_unavailable"
        )
        return {
            "effective_state": effective, "effective_overages_off": overages is True,
            "status": status, "detail": detail or status, "missing_data": missing,
            "reset_at": at, "blocked_static": status if blocked else None,
            "fallback_cause": None if blocked or status == "available" else cause,
        }

    def unknown(detail):
        # Losing a reading cannot turn a known timeout into permission to
        # switch under a policy that only allows quota_unavailable.
        return decision(prior or "quota_unavailable", detail, missing=True, at=recorded_reset)

    if state == "unexpected_billing" or prior == "unexpected_billing":
        return decision("unexpected_billing", blocked=True)
    if overages is False:
        return decision("overages_not_ruled_out", "overages_enabled", blocked=True)
    if state is None:
        return unknown("observation_missing" if raw is None else "status_missing")
    if now is not None and observed_at is not None and observed_at > now:
        return unknown("observation_in_future")
    if max_observation_age is not None:
        if observed_at is None:
            return unknown("observation_timestamp_missing")
        if now - observed_at > max_observation_age:
            return unknown("observation_stale")

    if prior and (watermark is None or observed_at is None or observed_at <= watermark):
        # With no time reference, only explicit operator clearance can unblock.
        return decision(
            prior, "stale_post_failure_observation", missing=prior == "quota_unavailable",
            at=recorded_reset if recorded_reset is not None else reset,
        )
    if reset is None:
        reset = recorded_reset
    # A fresh reading at or after a reset already satisfies the refresh.
    # Its negative result supersedes the expired timer.
    if reset is not None and observed_at is not None and observed_at >= reset:
        reset = None
    if state != "available":
        return decision(state, at=reset, missing=state == "quota_unavailable" or overages is not True)
    if overages is not True:
        return decision("overages_not_ruled_out", "overages_status_unknown", missing=True, blocked=True)

    remaining = row.get("remaining")
    reserve = max(reserve, row.get("reserve") or 0)
    if remaining is None and (reserve or required_units > 1):
        return decision("quota_balance_unknown", missing=True, at=reset)
    if remaining is not None:
        if remaining < required_units:
            return decision("quota_exhausted", "remaining_below_required", at=reset)
        if remaining - required_units < reserve:
            return decision("quota_reserve_protected", at=reset)
    return decision("available")


def _static_block(config, request, route):
    """Static eligibility checks for independent read-only review recovery."""
    if route.provider in request.exclude_providers:
        return "provider_excluded"
    if not request.capabilities <= client_type(route).capabilities:
        return "capability_missing"
    if request.permission == "workspace-write" and route.permission != "workspace-write":
        return "permission_not_granted"
    if route.access == "metered_api":
        return "metered_not_authorized" if not config.allow_metered_api else "paid_calls_not_permitted"
    return None


def _attempt_fingerprint(result, disconnected, partial, intermediate, reviewer, context=None):
    payload = [
        asdict(result) if result is not None else None, bool(disconnected), partial, context,
        sorted((str(key), value) for key, value in (intermediate or {}).items()), reviewer,
    ]
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _validate_usage(outcome):
    if not _is_nonneg_number(outcome.seconds):
        raise ValueError("invalid elapsed time")
    if outcome.usage is not None and (
        not isinstance(outcome.usage, dict) or any(
            value is not None and not is_count(value) for value in outcome.usage.values()
        )
    ):
        raise ValueError("invalid usage")


class _RecordingClient:
    """Keep each outcome because selection.Result only exposes the final one."""

    def __init__(self, client, captured, stops):
        self.client = client
        self.captured = captured
        self.stops = stops

    def invoke(self, route, request, attempt, cancel_after):
        outcome = self.client.invoke(route, request, attempt, cancel_after)
        _validate_usage(outcome)
        # Block a switch on a misleading fallback status from a nonconforming adapter.
        checked = classify_attempt(outcome, expected_request_id=request.id, route_config=route)
        self.captured[attempt] = outcome
        if checked.operator_stop or checked.reason == "stale_revision":
            # Local guard reasons are outside contract.STATUSES. Use a terminal
            # status for selection only, then expose the original evidence.
            self.stops[attempt] = checked.reason
            stop = checked.reason if checked.reason in OPERATOR_CAUSES + ("cancelled",) else "approval_required"
            return replace(outcome, status=stop)
        return outcome


class ReviewRecovery:
    """Preserves an unfinished independent review target, findings and exact counts across quota stops."""

    def __init__(
        self,
        change,
        unresolved_findings=(),
        *,
        policy="review",
        prior_conclusions=None,
        prior_author_providers=(),
        author_identities=(),
        completed_reviews=0,
    ):
        validated_change = _validate_change(change)
        _nonempty_str(policy, "policy")
        if not is_count(completed_reviews, 0):
            raise ValueError("completed_reviews must be a nonnegative integer")

        extra_providers = frozenset(prior_author_providers)
        if not extra_providers <= set(PROVIDERS):
            raise ValueError("unknown prior author provider")
        author_providers = frozenset({validated_change["author_provider"]}) | extra_providers

        identities = {_normalize_identity(item, "author_identity") for item in author_identities}
        if validated_change.get("author_identity"):
            identities.add(_normalize_identity(validated_change["author_identity"], "change.author_identity"))
        author_id_set = frozenset(identities)

        prior_copy = copy.deepcopy(prior_conclusions) if prior_conclusions is not None else None
        if prior_copy is not None:
            if not isinstance(prior_copy, (list, tuple)):
                raise ValueError("prior_conclusions must be a list of findings")
            for finding in prior_copy:
                _validate_finding_payload(finding)
            _check_blind_quotes(validated_change, prior_copy)

        tracked_initial = [
            _make_tracked_finding(
                row,
                revision=validated_change["revision"],
                source="prior",
                route=None,
                confirmed=True,
            )
            for row in unresolved_findings
        ]

        self._change = validated_change
        self._policy = policy
        self._author_providers = author_providers
        self._author_identities = author_id_set
        self._prior_conclusions = prior_copy

        self._seen_revisions = [self._change["revision"]]
        self._superseded_revisions = []
        self._unresolved = {}
        self._resolved = {}
        for tracked in tracked_initial:
            self._merge_finding(tracked)

        self._completed_reviews = completed_reviews
        self._head_completed_reviews = 0
        self._interrupted_attempts = 0
        self._head_interrupted_attempts = 0
        self._no_verdict_attempts = 0
        self._partial_findings_attempts = 0
        self._stale_attempts_rejected = 0
        self._head_verdict_state = None
        self._last_route = None
        self._last_completed_findings = None
        self._route_blocks = {}
        self._operator_stop = None
        self._recorded_attempts = {}
        self._head_unknown_durations = 0
        self._head_seconds_used = 0.0
        self._head_tokens_used = 0
        self._head_inexact_token_floors = []
        self._history = []

    @property
    def change(self):
        return copy.deepcopy(self._change)

    @property
    def revision(self):
        return self._change["revision"]

    @property
    def policy(self):
        return self._policy

    @property
    def author_providers(self):
        return self._author_providers

    @property
    def author_identities(self):
        return self._author_identities

    @property
    def head_verdict_state(self):
        return self._head_verdict_state

    @property
    def operator_stop(self):
        return copy.deepcopy(self._operator_stop)

    @property
    def unresolved_findings(self):
        rows = list(self._unresolved.values())
        rows.sort(key=lambda item: (SEVERITY_RANK[item["severity"]], item["path"], item["line"], item["id"]))
        return copy.deepcopy(rows)

    @property
    def open_blockers(self):
        return [item for item in self.unresolved_findings if item["severity"] == "blocker"]

    @property
    def resolved_findings(self):
        rows = list(self._resolved.values())
        rows.sort(key=lambda item: (SEVERITY_RANK[item["severity"]], item["path"], item["line"], item["id"]))
        return copy.deepcopy(rows)

    @property
    def is_target_clear(self):
        """True only when current head has a completed independent review, no open findings and no operator stop."""
        return (
            self._head_completed_reviews > 0
            and len(self._unresolved) == 0
            and self._operator_stop is None
        )

    @property
    def history(self):
        return copy.deepcopy(self._history)

    @property
    def superseded_revisions(self):
        return copy.deepcopy(self._superseded_revisions)

    @property
    def counts(self):
        return {
            "completed_reviews": self._completed_reviews,
            "head_completed_reviews": self._head_completed_reviews,
            "interrupted_attempts": self._interrupted_attempts,
            "head_interrupted_attempts": self._head_interrupted_attempts,
            "no_verdict_attempts": self._no_verdict_attempts,
            "partial_findings_attempts": self._partial_findings_attempts,
            "total_attempts": self._completed_reviews + self._interrupted_attempts,
            "stale_attempts_rejected": self._stale_attempts_rejected,
            "unresolved_findings": len(self._unresolved),
            "unresolved_blockers": sum(
                1 for item in self._unresolved.values() if item["severity"] == "blocker"
            ),
            "partial_findings_preserved": sum(
                1 for item in self._unresolved.values() if not item["confirmed"]
            ),
            "resolved_findings": len(self._resolved),
        }

    def request_id(self):
        return self._request_id_for_revision(self.revision)

    def _request_id_for_revision(self, revision):
        return "review-%s-%s" % (self._change["id"], revision)

    def request(self, budget, policy=None):
        """Build a read-only findings request for the current head revision."""
        if not isinstance(budget, Budget):
            raise ValueError("budget must be a Budget")
        if budget.spend_cents != 0:
            raise ValueError("independent review cannot authorize paid spend")
        chosen_policy = self._policy if policy is None else _nonempty_str(policy, "policy")
        change = self._change
        return Request(
            id=self.request_id(),
            issue=change["issue"],
            policy=chosen_policy,
            instructions=INSTRUCTIONS,
            budget=budget,
            untrusted=tuple((key, change[key]) for key in ("criteria", "revision", "diff")),
            permission="read-only",
            output="findings",
            exclude_providers=self._author_providers,
        )

    def _remaining_budget(self, budget):
        """Compute remaining Budget for the current head after prior attempts, or None if exhausted."""
        if not isinstance(budget, Budget):
            raise ValueError("budget must be a Budget")
        if budget.spend_cents != 0:
            raise ValueError("independent review cannot authorize paid spend")
        rem_seconds = budget.total_seconds - self._head_seconds_used - self._head_unknown_durations * budget.attempt_seconds
        tokens_spent = self._head_tokens_used + sum(
            max(floor, budget.attempt_tokens) for floor in self._head_inexact_token_floors
        )
        rem_tokens = budget.total_tokens - tokens_spent
        if rem_seconds < budget.attempt_seconds or rem_tokens < budget.attempt_tokens:
            return None
        return Budget(
            attempt_seconds=budget.attempt_seconds,
            total_seconds=int(rem_seconds),
            attempt_tokens=budget.attempt_tokens,
            total_tokens=rem_tokens,
            spend_cents=0,
        )

    def _charge_usage(self, seconds, usage):
        self._head_seconds_used += float(seconds)
        used, exact = _usage_tokens(usage)
        if exact:
            self._head_tokens_used += used
        else:
            self._head_inexact_token_floors.append(used)

    def _disambiguated_id(self, tracked):
        base = "%s#%s" % (tracked["id"], _finding_fingerprint(tracked))
        candidate = base
        suffix = 2
        while candidate in self._unresolved or candidate in self._resolved:
            existing = self._unresolved.get(candidate) or self._resolved.get(candidate)
            if existing is not None and _same_defect(existing, tracked):
                return candidate
            candidate = "%s#%d" % (base, suffix)
            suffix += 1
        return candidate

    def _merge_finding(self, tracked):
        """Merge a finding without losing distinct colliding IDs or breaking reopen invariants."""
        tracked = copy.deepcopy(tracked)
        key = tracked["id"]

        # 1. Exact ID match in unresolved
        if key in self._unresolved:
            existing = self._unresolved[key]
            if _same_defect(existing, tracked):
                if SEVERITY_RANK[tracked["severity"]] < SEVERITY_RANK[existing["severity"]]:
                    existing["severity"] = tracked["severity"]
                if tracked["confirmed"] and not existing["confirmed"]:
                    existing["confirmed"] = True
                    existing["source"] = tracked["source"]
                    if tracked["route"] is not None:
                        existing["route"] = tracked["route"]
                return
            # Distinct defect sharing the same ID -> preserve BOTH under distinct stable IDs.
            key = self._disambiguated_id(tracked)
            tracked["id"] = key
            if key in self._unresolved:
                self._merge_finding(tracked)
                return

        # 2. Same defect already open under another ID (e.g. completed finding confirming partial finding)
        for existing_id, existing in self._unresolved.items():
            if _same_defect(existing, tracked):
                if SEVERITY_RANK[tracked["severity"]] < SEVERITY_RANK[existing["severity"]]:
                    existing["severity"] = tracked["severity"]
                if tracked["confirmed"] and not existing["confirmed"]:
                    existing["confirmed"] = True
                    existing["source"] = tracked["source"]
                    if tracked["route"] is not None:
                        existing["route"] = tracked["route"]
                return

        # 3. Check resolved findings for reopening or ID collision
        if key in self._resolved:
            prev = self._resolved[key]
            if _same_defect(prev, tracked):
                # Reopen cleanly: remove from _resolved so _resolved and _unresolved remain disjoint.
                self._resolved.pop(key)
                if SEVERITY_RANK[prev["severity"]] < SEVERITY_RANK[tracked["severity"]]:
                    tracked["severity"] = prev["severity"]
                self._unresolved[key] = tracked
                return
            # Different defect colliding with a resolved finding's ID -> disambiguate.
            key = self._disambiguated_id(tracked)
            tracked["id"] = key

        for res_id, prev in list(self._resolved.items()):
            if _same_defect(prev, tracked):
                self._resolved.pop(res_id)
                tracked["id"] = res_id
                if SEVERITY_RANK[prev["severity"]] < SEVERITY_RANK[tracked["severity"]]:
                    tracked["severity"] = prev["severity"]
                self._unresolved[res_id] = tracked
                return

        self._unresolved[key] = tracked

    def _record_route_block(
        self,
        route_name,
        status,
        recorded_at,
        reset_at=None,
        blocked_observed_at=None,
        attempt_key=None,
    ):
        if not route_name:
            return
        existing = self._route_blocks.get(route_name)
        if existing and existing.get("status") == "unexpected_billing":
            return
        prev_reset = existing.get("reset_at") if existing else None
        self._route_blocks[route_name] = {
            "status": status,
            "attempt_key": attempt_key,
            "recorded_at": recorded_at,
            "blocked_observed_at": blocked_observed_at,
            "revision": self.revision,
            "reset_at": reset_at if reset_at is not None else prev_reset,
        }

    def _is_reassignment_authorized(self, route_name, pol, *, plan, selection_result):
        """Trust the dispatcher plan or selection log, never alternative membership alone."""
        chain = (pol.primary,) + pol.alternatives
        start = pol.primary
        if plan is not None:
            if (
                plan.revision != self.revision or plan.action not in ("resume", "reassign")
                or plan.route not in chain or not plan.handoff
                or plan.handoff.get("request") != self.request_id()
                or not plan.route_decisions
                or plan.route_decisions[-1]["route"] != plan.route
                or plan.route_decisions[-1]["status"] != "selected"
            ):
                return False
            start = plan.route
            if tuple(d["route"] for d in plan.route_decisions) != chain[:chain.index(start) + 1]:
                return False
            for i, decision in enumerate(plan.route_decisions[:-1]):
                if i and decision["status"] == "passed_over":
                    continue
                if decision["status"] != "unavailable" or decision["fallback_cause"] not in pol.fallback_on:
                    return False
        if selection_result is None:
            return route_name == start
        attempts = [e for e in selection_result.log if e["event"] == "attempted"]
        if attempts and attempts[-1]["route"] != route_name:
            return False
        if selection_result.state == "succeeded" and selection_result.route != route_name:
            return False
        current = start
        for event in selection_result.log:
            if event["event"] == "attempted" and event["route"] == route_name:
                # Selection can inspect more unavailable routes after its last invocation.
                break
            if event["event"] in ("attempted", "unavailable"):
                if event["route"] not in chain or chain.index(event["route"]) < chain.index(current):
                    return False
                current = event["route"]
                if current != route_name and (event.get("status") or event.get("reason")) not in pol.fallback_on:
                    return False
            elif event["event"] == "switched":
                if (
                    event["reason"] not in pol.fallback_on or event["source"] != current
                    or event["route"] not in chain or chain.index(event["route"]) <= chain.index(current)
                ):
                    return False
                current = event["route"]
        return current == route_name and (
            route_name == start or any(
                e["event"] == "switched" and e["route"] == route_name for e in selection_result.log
            )
        )

    @staticmethod
    def _intermediate_attempts(
        earlier,
        *,
        captured_outcomes,
        partial_findings_for_last_interrupted=(),
        intermediate_findings=None,
    ):
        """Extract earlier attempts without charging them to a revision."""
        for idx, entry in enumerate(earlier):
            route_name = entry.get("route")
            attempt_num = entry.get("attempt", idx + 1)
            status = entry.get("status", "failed")
            previous = captured_outcomes.get(attempt_num)
            captured = list(_extract_partial_findings(previous, None))
            if intermediate_findings:
                if attempt_num in intermediate_findings:
                    captured.extend(intermediate_findings[attempt_num])
                elif route_name in intermediate_findings:
                    captured.extend(intermediate_findings[route_name])
            if idx == len(earlier) - 1 and partial_findings_for_last_interrupted:
                captured.extend(partial_findings_for_last_interrupted)

            yield route_name, status, previous, [_validate_finding_payload(row) for row in captured]

    def _record_intermediate_attempts(self, attempts, observed_at, observations):
        for route_name, status, previous, validated_partial in attempts:
            verdict_state = "partial_findings" if validated_partial else "no_verdict"

            self._interrupted_attempts += 1
            self._head_interrupted_attempts += 1
            if verdict_state == "partial_findings":
                self._partial_findings_attempts += 1
                if self._head_verdict_state != "completed_review":
                    self._head_verdict_state = "partial_findings"
                for item in validated_partial:
                    self._merge_finding(
                        _make_tracked_finding(
                            item,
                            revision=self.revision,
                            source="partial",
                            route=route_name,
                            confirmed=False,
                        )
                    )
            else:
                self._no_verdict_attempts += 1
                if self._head_verdict_state is None:
                    self._head_verdict_state = "no_verdict"

            if previous is None:
                # External selection logs omit usage and elapsed time.
                self._head_unknown_durations += 1
                self._head_inexact_token_floors.append(0)
            else:
                self._charge_usage(previous.seconds, previous.usage)
            self._last_route = route_name
            obs_row = observations.get(route_name) if isinstance(observations, dict) else None
            obs_at = obs_row.get("observed_at") if isinstance(obs_row, dict) else None
            obs_reset = obs_row.get("reset_at") if isinstance(obs_row, dict) else None
            self._record_route_block(
                route_name,
                status,
                observed_at,
                reset_at=obs_reset,
                blocked_observed_at=obs_at,
            )
            self._history.append(
                {
                    "revision": self.revision,
                    "route": route_name,
                    "verdict_state": verdict_state,
                    "provider_status": status,
                    "reason": status,
                    "observed_at": observed_at,
                    "findings_added": len(validated_partial),
                }
            )

    def _preserve_stale_findings(self, rows, revision, route):
        # Late evidence can add defects, but cannot change or reopen known ones.
        for row in rows:
            if any(
                _same_defect(row, known)
                for findings in (self._unresolved, self._resolved)
                for known in findings.values()
            ):
                continue
            self._merge_finding(_make_tracked_finding(
                row, revision=revision, source="partial", route=route, confirmed=False,
            ))

    @staticmethod
    def _resolution_ids(resolved_ids):
        ids = list(resolved_ids)
        for fid in ids:
            _nonempty_str(fid, "resolved_id")
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate finding id in resolved_ids")
        return ids

    def record_attempt(
        self,
        result_or_outcome,
        config,
        *,
        policy=None,
        plan=None,
        observed_at=None,
        blocked_observed_at=None,
        reset_at=None,
        partial_findings=None,
        intermediate_findings=None,
        disconnected=False,
        reviewer_identity=None,
        resolved_ids=(),
        attempt_id=None,
        observations=None,
        _captured_outcomes=None,
    ):
        """Record an observed provider outcome or selection.Result under trusted config."""
        if not isinstance(config, Config):
            raise ValueError("config must be a trusted Config")
        chosen_policy = self._policy if policy is None else _nonempty_str(policy, "policy")
        if chosen_policy not in config.policies:
            raise ValueError("unknown policy")
        if observed_at is not None and not is_count(observed_at, 0):
            raise ValueError("observed_at must be a nonnegative integer")
        if blocked_observed_at is not None and not is_count(blocked_observed_at, 0):
            raise ValueError("blocked_observed_at must be a nonnegative integer")
        if reset_at is not None and not is_count(reset_at, 0):
            raise ValueError("reset_at must be a nonnegative integer")
        if plan is not None and not isinstance(plan, RecoveryPlan):
            raise ValueError("plan must be a RecoveryPlan or None")
        if reviewer_identity is not None:
            _normalize_identity(reviewer_identity, "reviewer_identity")
        if attempt_id is not None:
            _nonempty_str(attempt_id, "attempt_id")

        validated_partial_arg = ()
        if partial_findings is not None:
            if not isinstance(partial_findings, (list, tuple)):
                raise ValueError("partial_findings must be a list or tuple")
            validated_partial_arg = tuple(_validate_finding_payload(row) for row in partial_findings)
        if intermediate_findings is not None:
            if not isinstance(intermediate_findings, dict):
                raise ValueError("intermediate_findings must be a mapping")
            for rows in intermediate_findings.values():
                if not isinstance(rows, (list, tuple)):
                    raise ValueError("intermediate_findings values must be lists or tuples")
                for row in rows:
                    _validate_finding_payload(row)

        outcome = None
        selection_result = None
        if isinstance(result_or_outcome, Result):
            selection_result = result_or_outcome
            outcome = selection_result.outcome
        elif isinstance(result_or_outcome, Outcome) or result_or_outcome is None:
            outcome = result_or_outcome
        else:
            raise ValueError("expected a selection.Result, contract.Outcome, or None")

        # A successful fallback can still have partial findings from its predecessor.
        attempted = [
            e for e in selection_result.log if e["event"] == "attempted"
        ] if selection_result is not None else []
        successful_fallback = len(attempted) > 1 and outcome is not None and outcome.status == "succeeded"
        final_partial_arg = None if successful_fallback else partial_findings
        earlier = self._intermediate_attempts(
            attempted[:-1],
            captured_outcomes=_captured_outcomes or {},
            partial_findings_for_last_interrupted=validated_partial_arg if successful_fallback else (),
            intermediate_findings=intermediate_findings,
        )

        assessment = classify_attempt(
            outcome,
            expected_request_id=self.request_id(),
            route_config=config.routes.get(outcome.route) if outcome is not None else None,
            expected_route=attempted[-1]["route"] if attempted else None,
            author_providers=self._author_providers,
            author_identities=self._author_identities,
            reviewer_identity=reviewer_identity,
            partial_findings=final_partial_arg,
            disconnected=disconnected,
        )

        stale_result = selection_result is not None and selection_result.request != self.request_id()
        if stale_result or assessment.reason == "stale_revision":
            self._stale_attempts_rejected += 1
            request = selection_result.request if stale_result else outcome.request
            revision = next((
                rev for rev in self._seen_revisions[:-1] if self._request_id_for_revision(rev) == request
            ), None)
            # Accept evidence only from a known prior request for this change.
            # Neither an unrelated result nor mixed request IDs identify one.
            consistent = all(
                item is None or item.request == request for item in (selection_result, outcome)
            )
            final_route = outcome.route if outcome is not None else selection_result.route
            rows = ()
            if revision is not None and consistent:
                for route, _, _, partial in earlier:
                    self._preserve_stale_findings(partial, revision, route)
                rows = assessment.findings
                self._preserve_stale_findings(rows, revision, final_route)
            return replace(
                assessment, reason="stale_revision", request_id=request,
                verdict_state="partial_findings" if rows else "no_verdict", findings=rows,
                is_complete=False, is_clean=False, missing_data=False, operator_stop=False,
                route=final_route,
                provider_status=outcome.status if outcome is not None else selection_result.reason,
            )

        if outcome is not None:
            _validate_usage(outcome)
        if not isinstance(disconnected, bool):
            raise ValueError("disconnected must be a boolean")
        # Idempotent replay detection before mutating counts or state.
        digest = _attempt_fingerprint(
            result_or_outcome, disconnected, validated_partial_arg, intermediate_findings, reviewer_identity
        )
        # A dispatch ID identifies one immutable verdict. A redelivery may
        # supply a missing reset, but cannot silently change its authorization
        # or close additional findings after the review has been recorded.
        resolved_ids = self._resolution_ids(resolved_ids)
        evidence = _attempt_fingerprint(
            None, False, (), None, None,
            context=[chosen_policy, plan.to_dict() if plan else None, sorted(resolved_ids)],
        )
        prefix = json.dumps(self.request_id()) + ":"
        fingerprint = prefix + ("id:" + attempt_id if attempt_id else "fp:" + digest)
        cached = self._recorded_attempts.get(fingerprint)
        if cached is not None:
            if cached["digest"] != digest or cached["evidence"] != evidence:
                raise ValueError("attempt conflicts with recorded evidence")
            fields = copy.deepcopy(cached["assessment"])
            block = self._route_blocks.get(fields["route"])
            if block and block.get("attempt_key") == fingerprint:
                additions = {"reset_at": reset_at, "blocked_observed_at": blocked_observed_at}
                for key, value in additions.items():
                    if value is not None and block.get(key) not in (None, value):
                        raise ValueError("conflicting replay " + key)
                for key, value in additions.items():
                    if value is not None:
                        block[key] = value
                if block["recorded_at"] is None:
                    block["recorded_at"] = observed_at
            fields["replayed"] = True
            fields["findings"] = tuple(fields["findings"])
            return AttemptAssessment(**fields)

        if self._head_completed_reviews:
            raise ValueError("review already completed for this revision")
        if self._operator_stop is not None:
            raise PermissionError(
                "operator stop (%s) must be cleared before recording new attempts"
                % self._operator_stop["reason"]
            )

        # Pre-invocation pause from selection.run (no client was called).
        if selection_result is not None and outcome is None:
            reason = selection_result.reason or "missing_outcome"
            verdict_state = "partial_findings" if validated_partial_arg else "no_verdict"
            is_missing = reason in ("quota_unavailable", "missing_outcome")
            assessment = AttemptAssessment(
                verdict_state=verdict_state,
                provider_status=reason if reason in STATUSES else None,
                reason=reason,
                is_complete=False,
                is_clean=False,
                missing_data=is_missing,
                operator_stop=(reason in OPERATOR_CAUSES or selection_result.state == "cancelled"),
                model_verified=False,
                findings=validated_partial_arg,
                route=selection_result.route,
                request_id=selection_result.request,
            )
            for item in assessment.findings:
                self._merge_finding(
                    _make_tracked_finding(
                        item,
                        revision=self.revision,
                        source="partial",
                        route=assessment.route,
                        confirmed=False,
                    )
                )
            if assessment.operator_stop:
                self._operator_stop = {
                    "reason": assessment.reason,
                    "route": assessment.route,
                    "revision": self.revision,
                }
            if self._head_verdict_state != "completed_review":
                if verdict_state == "partial_findings" or self._head_verdict_state is None:
                    self._head_verdict_state = verdict_state
            self._history.append(
                {
                    "revision": self.revision,
                    "route": assessment.route,
                    "verdict_state": verdict_state,
                    "provider_status": assessment.provider_status,
                    "reason": assessment.reason,
                    "observed_at": observed_at,
                    "findings_added": len(assessment.findings),
                    "pre_invocation": True,
                }
            )
            self._recorded_attempts[fingerprint] = dict(digest=digest, evidence=evidence, assessment=assessment.to_dict())
            return assessment

        pol = config.policies[chosen_policy]
        allowed_policy_routes = {pol.primary, *pol.alternatives}
        if outcome is None and plan is not None:
            if plan.revision != self.revision or plan.action not in ("resume", "reassign"):
                raise ValueError("missing outcome requires a current dispatch plan")
            assessment = replace(
                assessment, route=plan.route, provider=plan.provider, model=plan.model,
                request_id=self.request_id(),
            )
        if outcome is not None:
            rejection = None
            if outcome.route not in config.routes or outcome.route not in allowed_policy_routes:
                rejection = "unapproved_route"
            elif not assessment.operator_stop and not self._is_reassignment_authorized(
                outcome.route, pol, plan=plan, selection_result=selection_result
            ):
                rejection = "reassignment_not_authorized"
            if rejection:
                # Reject the verdict, but retain independently observable defects
                # as unconfirmed evidence. Never trust a rejected resolution.
                retained = assessment.findings
                if assessment.is_complete and final_partial_arg:
                    retained = _extract_partial_findings(outcome, final_partial_arg)
                assessment = replace(
                    assessment, verdict_state="partial_findings" if retained else "no_verdict",
                    reason=rejection, is_complete=False, is_clean=False, operator_stop=True,
                    findings=retained,
                )

        # A cancelled selection can retain a quota failure or a late result.
        cancelled_override = selection_result is not None and selection_result.state == "cancelled"
        if cancelled_override or (
            selection_result is not None and selection_result.state != "succeeded" and assessment.is_complete
        ):
            reason = "cancelled" if cancelled_override else selection_result.reason or "failed"
            preserved = assessment.findings
            assessment = replace(
                assessment, verdict_state="partial_findings" if preserved else "no_verdict",
                provider_status=reason, reason=reason, is_complete=False, is_clean=False,
                operator_stop=True, findings=preserved,
            )

        # Stage the whole dispatch when resolving findings. Earlier attempts
        # can introduce new IDs, deduplicate findings or disambiguate collisions.
        # A bad external recording must leave the original checkpoint untouched.
        resolved_list = resolved_ids if assessment.is_complete else []
        staged = copy.deepcopy(self) if resolved_list else self
        if len(attempted) > 1:
            staged._record_intermediate_attempts(earlier, observed_at, observations)
        elif assessment.is_complete:
            for item in validated_partial_arg:
                staged._merge_finding(
                    _make_tracked_finding(
                        item, revision=self.revision, source="partial",
                        route=assessment.route, confirmed=False,
                    )
                )

        resolution_error = None
        if resolved_list:
            if not set(resolved_list) <= staged._unresolved.keys():
                resolution_error = ValueError("unknown unresolved finding id")
                if _captured_outcomes is None:
                    raise resolution_error
                # run_recovery has already spent the calls. Record the entire
                # dispatch with no resolutions before reporting the error.
                resolved_list = []
            self.__dict__.update(staged.__dict__)

        if outcome is not None:
            self._charge_usage(outcome.seconds, outcome.usage)
        else:
            self._head_unknown_durations += 1
            self._head_inexact_token_floors.append(0)

        self._last_route = assessment.route or self._last_route

        if assessment.verdict_state == "completed_review":
            self._completed_reviews += 1
            self._head_completed_reviews += 1
            self._head_verdict_state = "completed_review"
            self._last_completed_findings = [copy.deepcopy(item) for item in assessment.findings]

            for fid in resolved_list:
                closed = self._unresolved.pop(fid)
                closed["resolved_in_revision"] = self.revision
                closed["resolved_by_route"] = assessment.route
                closed["resolved_by_provider"] = assessment.provider
                self._resolved[fid] = closed

            for item in assessment.findings:
                self._merge_finding(
                    _make_tracked_finding(
                        item,
                        revision=self.revision,
                        source="completed",
                        route=assessment.route,
                        confirmed=True,
                    )
                )

            if assessment.route in self._route_blocks:
                if self._route_blocks[assessment.route].get("status") != "unexpected_billing":
                    del self._route_blocks[assessment.route]

            # Findings repeated by the final reviewer reopen even if their
            # earlier partial IDs appeared in resolved_ids.
            assessment = replace(assessment, is_clean=not self._unresolved)
        else:
            self._interrupted_attempts += 1
            self._head_interrupted_attempts += 1
            if assessment.verdict_state == "partial_findings":
                self._partial_findings_attempts += 1
                if self._head_verdict_state != "completed_review":
                    self._head_verdict_state = "partial_findings"
                for item in assessment.findings:
                    self._merge_finding(
                        _make_tracked_finding(
                            item,
                            revision=self.revision,
                            source="partial",
                            route=assessment.route,
                            confirmed=False,
                        )
                    )
            else:
                self._no_verdict_attempts += 1
                if self._head_verdict_state is None:
                    self._head_verdict_state = "no_verdict"

            if assessment.operator_stop:
                self._operator_stop = {
                    "reason": assessment.reason,
                    "route": assessment.route,
                    "revision": self.revision,
                }
            if assessment.route is not None:
                if assessment.reason == "missing_outcome":
                    block_status = "quota_unavailable"
                elif cancelled_override and outcome is not None and outcome.status in OBSERVED:
                    block_status = outcome.status
                elif assessment.reason == "unexpected_billing":
                    block_status = "unexpected_billing"
                else:
                    block_status = assessment.reason
                self._record_route_block(
                    assessment.route,
                    block_status,
                    observed_at,
                    reset_at=reset_at,
                    blocked_observed_at=blocked_observed_at,
                    attempt_key=fingerprint,
                )

        self._history.append(
            {
                "revision": self.revision,
                "route": assessment.route,
                "provider": assessment.provider,
                "model": assessment.model,
                "verdict_state": assessment.verdict_state,
                "provider_status": assessment.provider_status,
                "reason": assessment.reason,
                "observed_at": observed_at,
                "findings_added": len(assessment.findings),
            }
        )
        self._recorded_attempts[fingerprint] = dict(digest=digest, evidence=evidence, assessment=assessment.to_dict())
        if resolution_error is not None:
            raise resolution_error
        return assessment

    def clear_operator_stop(self, route=None):
        """Explicit operator clearance after investigating a stop or billing flag."""
        stop = self._operator_stop
        if stop and route is None:
            stopped_route = stop.get("route")
            if self._route_blocks.get(stopped_route, {}).get("status") == stop["reason"]:
                route = stopped_route
        self._operator_stop = None
        if route is not None:
            self._route_blocks.pop(route, None)

    def update_head(self, new_change, *, author_identity=None):
        """Move review target to a new head revision atomically, preserving blockers and author history."""
        validated = _validate_change(new_change)
        if validated["id"] != self._change["id"] or validated["issue"] != self._change["issue"]:
            raise ValueError("new head must belong to the same change and issue")
        if validated["revision"] in self._seen_revisions:
            raise ValueError("new head revision must be unseen")
        new_identities = set(self._author_identities)
        if validated.get("author_identity"):
            new_identities.add(_normalize_identity(validated["author_identity"], "change.author_identity"))
        if author_identity is not None:
            new_identities.add(_normalize_identity(author_identity, "author_identity"))
        if self._prior_conclusions is not None:
            _check_blind_quotes(validated, self._prior_conclusions)

        # All validations passed; apply state transition atomically.
        self._superseded_revisions.append(
            {
                "revision": self.revision,
                "verdict_state": self._head_verdict_state or "no_verdict",
                "completed_reviews": self._head_completed_reviews,
                "interrupted_attempts": self._head_interrupted_attempts,
            }
        )
        self._change = validated
        self._seen_revisions.append(validated["revision"])
        self._author_providers = self._author_providers | frozenset({validated["author_provider"]})
        self._author_identities = frozenset(new_identities)
        self._head_completed_reviews = 0
        self._head_interrupted_attempts = 0
        self._head_verdict_state = None
        self._last_completed_findings = None
        self._head_unknown_durations = 0
        self._head_seconds_used = 0.0
        self._head_tokens_used = 0
        self._head_inexact_token_floors = []

    def prior_conclusions(self):
        if self._prior_conclusions is None:
            return None
        if self._last_completed_findings is None:
            raise PermissionError("record independent findings first")
        return copy.deepcopy(self._prior_conclusions)

    def compare(self):
        if self._prior_conclusions is None:
            raise ValueError("no prior conclusions configured")
        prior = {(row["path"], row["line"]) for row in self.prior_conclusions()}
        found = {(row["path"], row["line"]) for row in self._last_completed_findings}
        name = "{0[0]}:{0[1]}".format
        return {
            "both": sorted(map(name, prior & found)),
            "only_independent": sorted(map(name, found - prior)),
            "only_prior": sorted(map(name, prior - found)),
        }

    def _effective_plan_inputs(
        self,
        config,
        observations,
        *,
        now,
        quota_reserves,
        required_units,
        max_observation_age,
        budget,
        policy_name,
    ):
        if not isinstance(config, Config):
            raise ValueError("config must be a Config")
        if policy_name not in config.policies:
            raise ValueError("unknown policy")
        if now is not None and not is_count(now, 0):
            raise ValueError("now must be a nonnegative integer")
        if not is_count(required_units, 1):
            raise ValueError("required_units must be a positive integer")
        if max_observation_age is not None and not is_count(max_observation_age, 0):
            raise ValueError("max_observation_age must be a nonnegative integer")
        if max_observation_age is not None and now is None:
            raise ValueError("now is required when max_observation_age is set")
        reserves = {}
        if quota_reserves is not None:
            if not isinstance(quota_reserves, dict):
                raise ValueError("quota_reserves must be a mapping")
            for key, amount in quota_reserves.items():
                _nonempty_str(key, "quota_reserves key")
                if not is_count(amount, 0):
                    raise ValueError("quota reserve for %s must be a nonnegative integer" % key)
                reserves[key] = amount

        base_budget = DEFAULT_PLAN_BUDGET if budget is None else budget
        remaining_budget = self._remaining_budget(base_budget)
        req = self.request(remaining_budget if remaining_budget is not None else base_budget, policy=policy_name)
        safe_config = replace(config, allow_metered_api=False)
        pol = config.policies[policy_name]

        inspected = {}
        effective_obs = {}
        for name in (pol.primary,) + pol.alternatives:
            route = config.routes[name]
            reserve_amt = max(reserves.get(name, 0), reserves.get(route.provider, 0))
            info = _inspect_observation(
                route,
                observations,
                now=now,
                max_observation_age=max_observation_age,
                reserve=reserve_amt,
                required_units=required_units,
                route_block=self._route_blocks.get(name),
            )
            inspected[name] = info
            effective_obs[name] = {
                "state": info["effective_state"],
                "overages_off": info["effective_overages_off"],
            }
        return safe_config, req, pol, inspected, effective_obs, remaining_budget

    def _build_step_config(self, safe_config, config, req, pol, inspected, start_index, policy_name):
        """Build execution config starting at chain[start_index] without circumventing fallback_on."""
        chain = (pol.primary,) + pol.alternatives
        step_alternatives = []
        for alt_name in chain[start_index + 1 :]:
            alt_route = config.routes[alt_name]
            alt_info = inspected[alt_name]
            alt_static = _static_block(config, req, alt_route) or alt_info["blocked_static"]
            if alt_static is not None:
                continue
            if alt_info["effective_state"] == "available":
                step_alternatives.append(alt_name)
                continue
            alt_cause = alt_info["fallback_cause"]
            if alt_cause not in pol.fallback_on:
                # Never allow selection.run to advance past an alternative whose true cause is unauthorized.
                if alt_info["status"] in OBSERVED and alt_info["effective_state"] == alt_info["status"]:
                    step_alternatives.append(alt_name)
                break
            if alt_info["effective_state"] in pol.fallback_on:
                step_alternatives.append(alt_name)
            # Otherwise the alternative's true cause IS in fallback_on (e.g. prior timeout/failed),
            # so omitting it advances cleanly to later authorized alternatives without mislabeling it.

        step_policy = Policy(
            primary=chain[start_index],
            alternatives=tuple(step_alternatives),
            fallback_on=pol.fallback_on,
        )
        return replace(
            safe_config,
            policies=dict(safe_config.policies, **{policy_name: step_policy}),
        )

    def plan_recovery(
        self,
        config,
        observations,
        *,
        now=None,
        quota_reserves=None,
        required_units=1,
        max_observation_age=None,
        budget=None,
        policy=None,
        reviewer_identity=None,
    ):
        """Produce the earliest permitted resume or an eligible independent reassignment."""
        chosen_policy = self._policy if policy is None else _nonempty_str(policy, "policy")
        normalized_reviewer = (
            _normalize_identity(reviewer_identity, "reviewer_identity")
            if reviewer_identity is not None
            else None
        )
        safe_config, req, pol, inspected, effective_obs, remaining_budget = self._effective_plan_inputs(
            config,
            observations,
            now=now,
            quota_reserves=quota_reserves,
            required_units=required_units,
            max_observation_age=max_observation_age,
            budget=budget,
            policy_name=chosen_policy,
        )
        counts_tuple = tuple(self.counts.items())
        open_blockers = self.counts["unresolved_blockers"]

        if self._head_completed_reviews > 0:
            return RecoveryPlan(
                action="completed",
                revision=self.revision,
                reason="review_completed",
                counts=counts_tuple,
                unresolved_blockers=open_blockers,
            )

        if self._operator_stop is not None:
            return RecoveryPlan(
                action="pause_for_operator",
                revision=self.revision,
                reason=self._operator_stop["reason"],
                route=self._operator_stop.get("route"),
                counts=counts_tuple,
                unresolved_blockers=open_blockers,
            )

        if normalized_reviewer is not None and normalized_reviewer in self._author_identities:
            return RecoveryPlan(
                action="pause_for_operator",
                revision=self.revision,
                reason="author_identity_excluded",
                route=None,
                counts=counts_tuple,
                unresolved_blockers=open_blockers,
            )

        if remaining_budget is None:
            return RecoveryPlan(
                action="pause",
                revision=self.revision,
                reason="budget_exhausted",
                route=None,
                missing_data=False,
                counts=counts_tuple,
                unresolved_blockers=open_blockers,
            )

        route_decisions = []
        resume_candidates = []
        missing_data_seen = False
        last_reason = None
        last_fallback_cause = None
        last_why = None
        chain = (pol.primary,) + pol.alternatives

        for index, name in enumerate(chain):
            route = config.routes[name]
            info = inspected[name]
            static_reason = _static_block(config, req, route)
            if static_reason is None and info["blocked_static"] is not None:
                static_reason = info["blocked_static"]

            if static_reason is not None:
                entry = {
                    "route": name,
                    "provider": route.provider,
                    "model": route.model,
                    "status": "blocked" if index == 0 else "passed_over",
                    "reason": static_reason,
                    "detail": info["detail"] if static_reason == info["blocked_static"] else static_reason,
                    "missing_data": info["missing_data"] if static_reason == info["blocked_static"] else False,
                }
                route_decisions.append(entry)
                if entry["missing_data"]:
                    missing_data_seen = True
                if index == 0:
                    return RecoveryPlan(
                        action="pause",
                        revision=self.revision,
                        reason=static_reason,
                        route=None,
                        missing_data=entry["missing_data"],
                        handoff=None,
                        route_decisions=tuple(route_decisions),
                        counts=counts_tuple,
                        unresolved_blockers=open_blockers,
                    )
                continue

            if info["effective_state"] == "available":
                if self._author_identities and normalized_reviewer is None:
                    return RecoveryPlan(
                        action="pause_for_operator", revision=self.revision,
                        reason="reviewer_identity_missing", missing_data=True,
                        counts=counts_tuple, unresolved_blockers=open_blockers,
                    )
                is_alternative = index > 0
                step_config = self._build_step_config(
                    safe_config, config, req, pol, inspected, index, chosen_policy
                )
                handoff = eligible_routes(step_config, req, effective_obs)
                if not handoff["eligible"] or handoff["eligible"][0]["route"] != name:
                    pause_reason = handoff["pause_reasons"][0] if handoff["pause_reasons"] else "selection_refused"
                    route_decisions.append(
                        {
                            "route": name,
                            "provider": route.provider,
                            "model": route.model,
                            "status": "paused",
                            "reason": pause_reason,
                            "detail": pause_reason,
                            "missing_data": False,
                        }
                    )
                    return RecoveryPlan(
                        action="pause",
                        revision=self.revision,
                        reason=pause_reason,
                        route=None,
                        handoff=handoff,
                        route_decisions=tuple(route_decisions),
                        counts=counts_tuple,
                        unresolved_blockers=open_blockers,
                    )

                if is_alternative:
                    handoff["eligible"][0]["reasons"] = [
                        "operator_alternative",
                        last_fallback_cause or last_reason,
                    ]
                action = "reassign" if (is_alternative and name != self._last_route) else "resume"
                reason = last_reason if is_alternative else "primary_available"
                route_decisions.append(
                    {
                        "route": name,
                        "provider": route.provider,
                        "model": route.model,
                        "status": "selected",
                        "reason": reason,
                        "detail": "available",
                        "missing_data": False,
                    }
                )
                return RecoveryPlan(
                    action=action,
                    revision=self.revision,
                    reason=reason,
                    route=name,
                    provider=route.provider,
                    model=route.model,
                    earliest_resume_at=None,
                    requires_fresh_observation=False,
                    reassignment=is_alternative,
                    missing_data=False,
                    handoff=handoff,
                    route_decisions=tuple(route_decisions),
                    resume_candidates=tuple(resume_candidates),
                    counts=counts_tuple,
                    unresolved_blockers=open_blockers,
                )

            # Route is currently unavailable.
            fallback_cause = info["fallback_cause"]
            last_reason = info["status"]
            last_fallback_cause = fallback_cause
            if info["missing_data"]:
                missing_data_seen = True

            route_decisions.append(
                {
                    "route": name,
                    "provider": route.provider,
                    "model": route.model,
                    "status": "unavailable",
                    "reason": info["status"],
                    "fallback_cause": fallback_cause,
                    "detail": info["detail"],
                    "missing_data": info["missing_data"],
                    "reset_at": info["reset_at"],
                }
            )
            # Quota timers cannot repair authentication or client failures.
            # An alternative also needs policy permission for its observed cause.
            if (
                info["reset_at"] is not None
                and fallback_cause in ("quota_exhausted", "quota_unavailable")
                and (index == 0 or fallback_cause in pol.fallback_on)
            ):
                needs_refresh = now is not None and info["reset_at"] <= now
                resume_candidates.append(
                    {
                        "route": name,
                        "provider": route.provider,
                        "model": route.model,
                        "reset_at": info["reset_at"],
                        "needs_refresh_now": needs_refresh,
                        "reassignment": index > 0,
                        "policy_order": index,
                    }
                )

            if not pol.alternatives:
                last_why = "no_alternative_authorized"
                break
            if fallback_cause not in pol.fallback_on:
                last_why = "cause_not_authorized"
                break
            last_why = "alternatives_used_up"

        # selection has no observation vocabulary for prior timeout/failed.
        # A non-actionable plan must never advertise an eligible alternative.
        handoff = eligible_routes(safe_config, req, effective_obs)
        handoff.update(eligible=[], pause_reasons=[last_reason or "quota_unavailable"])
        if resume_candidates:
            resume_candidates.sort(key=lambda item: (item["reset_at"], item["policy_order"]))
            best = resume_candidates[0]
            if best["needs_refresh_now"]:
                return RecoveryPlan(
                    action="refresh_observation",
                    revision=self.revision,
                    reason="observation_refresh_required",
                    route=best["route"],
                    provider=best["provider"],
                    model=best["model"],
                    earliest_resume_at=now,
                    requires_fresh_observation=True,
                    reassignment=best["reassignment"],
                    missing_data=True,
                    handoff=handoff,
                    route_decisions=tuple(route_decisions),
                    resume_candidates=tuple(resume_candidates),
                    counts=counts_tuple,
                    unresolved_blockers=open_blockers,
                )
            return RecoveryPlan(
                action="wait_for_resume",
                revision=self.revision,
                reason=last_reason or "quota_exhausted",
                route=best["route"],
                provider=best["provider"],
                model=best["model"],
                earliest_resume_at=best["reset_at"],
                requires_fresh_observation=True,
                reassignment=best["reassignment"],
                missing_data=missing_data_seen,
                handoff=handoff,
                route_decisions=tuple(route_decisions),
                resume_candidates=tuple(resume_candidates),
                counts=counts_tuple,
                unresolved_blockers=open_blockers,
            )

        pause_reason = last_reason or last_why or "quota_unavailable"
        missing_timing = pause_reason in ("quota_exhausted", "quota_reserve_protected")
        return RecoveryPlan(
            action="pause",
            revision=self.revision,
            reason=pause_reason,
            route=None,
            earliest_resume_at=None,
            requires_fresh_observation=True,
            reassignment=False,
            missing_data=missing_data_seen or missing_timing,
            handoff=handoff,
            route_decisions=tuple(route_decisions),
            resume_candidates=(),
            counts=counts_tuple,
            unresolved_blockers=open_blockers,
        )

    def run_recovery(
        self,
        config,
        observations,
        clients,
        *,
        budget,
        now=None,
        quota_reserves=None,
        required_units=1,
        max_observation_age=None,
        cancel_at=None,
        disconnected=False,
        policy=None,
        reviewer_identity=None,
        resolved_ids=(),
        attempt_id=None,
    ):
        """Plan recovery and invoke a client only when a route and reviewer identity are permitted now."""
        if not isinstance(disconnected, bool):
            raise ValueError("disconnected must be a boolean")
        chosen_policy = self._policy if policy is None else _nonempty_str(policy, "policy")
        plan = self.plan_recovery(
            config,
            observations,
            now=now,
            quota_reserves=quota_reserves,
            required_units=required_units,
            max_observation_age=max_observation_age,
            budget=budget,
            policy=chosen_policy,
            reviewer_identity=reviewer_identity,
        )
        if plan.action not in ("resume", "reassign"):
            return plan, None, None

        safe_config, req, pol, inspected, effective_obs, _ = self._effective_plan_inputs(
            config,
            observations,
            now=now,
            quota_reserves=quota_reserves,
            required_units=required_units,
            max_observation_age=max_observation_age,
            budget=budget,
            policy_name=chosen_policy,
        )
        chain = (pol.primary,) + pol.alternatives
        start_index = chain.index(plan.route)
        run_config = self._build_step_config(
            safe_config, config, req, pol, inspected, start_index, chosen_policy
        )
        if attempt_id is None:
            attempt_id = "run-%d" % len(self._history)
        key = json.dumps(self.request_id()) + ":id:" + _nonempty_str(attempt_id, "attempt_id")
        if key in self._recorded_attempts:
            raise ValueError("attempt_id already recorded")
        resolved_ids = self._resolution_ids(resolved_ids)
        captured, stops = {}, {}
        guarded = {
            name: _RecordingClient(client, captured, stops) for name, client in clients.items()
        }
        result = run_selection(run_config, req, effective_obs, guarded, cancel_at=cancel_at)
        if stops:
            attempt, reason = next(iter(stops.items()))
            result.outcome = captured[attempt]
            result.reason = reason
            for entry in result.log:
                if entry["event"] == "attempted" and entry["attempt"] == attempt:
                    entry["status"] = result.outcome.status
                elif entry["event"] == "paused":
                    entry["reason"] = reason
        selected_route = result.outcome.route if result.outcome is not None else plan.route
        selected_obs = observations.get(selected_route, {})
        reset_at = selected_obs.get("reset_at") if isinstance(selected_obs, dict) else None
        obs_at = selected_obs.get("observed_at") if isinstance(selected_obs, dict) else None
        assessment = self.record_attempt(
            result,
            config=safe_config,
            policy=chosen_policy,
            plan=plan,
            observed_at=now,
            blocked_observed_at=obs_at,
            reset_at=reset_at,
            reviewer_identity=reviewer_identity,
            resolved_ids=resolved_ids,
            attempt_id=attempt_id,
            observations=observations,
            _captured_outcomes=captured,
            disconnected=disconnected,
        )
        return plan, result, assessment

    def to_dict(self):
        return {
            "version": CHECKPOINT_VERSION,
            "change": copy.deepcopy(self._change),
            "policy": self._policy,
            "author_providers": sorted(self._author_providers),
            "author_identities": sorted(self._author_identities),
            "prior_conclusions": copy.deepcopy(self._prior_conclusions),
            "seen_revisions": list(self._seen_revisions),
            "superseded_revisions": copy.deepcopy(self._superseded_revisions),
            "unresolved_findings": self.unresolved_findings,
            "resolved_findings": self.resolved_findings,
            "counts": {
                "completed_reviews": self._completed_reviews,
                "head_completed_reviews": self._head_completed_reviews,
                "interrupted_attempts": self._interrupted_attempts,
                "head_interrupted_attempts": self._head_interrupted_attempts,
                "no_verdict_attempts": self._no_verdict_attempts,
                "partial_findings_attempts": self._partial_findings_attempts,
                "stale_attempts_rejected": self._stale_attempts_rejected,
            },
            "head_verdict_state": self._head_verdict_state,
            "last_route": self._last_route,
            "last_completed_findings": copy.deepcopy(self._last_completed_findings),
            "route_blocks": copy.deepcopy(self._route_blocks),
            "operator_stop": copy.deepcopy(self._operator_stop),
            "recorded_attempts": copy.deepcopy(self._recorded_attempts),
            "budget_usage": {
                "head_seconds_used": self._head_seconds_used,
                "head_unknown_durations": self._head_unknown_durations,
                "head_tokens_used": self._head_tokens_used,
                "head_inexact_token_floors": list(self._head_inexact_token_floors),
            },
            "history": copy.deepcopy(self._history),
        }

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            raise ValueError("checkpoint must be an object")
        expected_keys = {
            "version",
            "change",
            "policy",
            "author_providers",
            "author_identities",
            "prior_conclusions",
            "seen_revisions",
            "superseded_revisions",
            "unresolved_findings",
            "resolved_findings",
            "counts",
            "head_verdict_state",
            "last_route",
            "last_completed_findings",
            "route_blocks",
            "operator_stop",
            "recorded_attempts",
            "budget_usage",
            "history",
        }
        if set(data) != expected_keys:
            raise ValueError("checkpoint has missing or unknown fields")
        if type(data["version"]) is not int or data["version"] != CHECKPOINT_VERSION:
            raise ValueError("unsupported checkpoint version")
        counts = data["counts"]
        if not isinstance(counts, dict):
            raise ValueError("counts must be an object")
        count_keys = (
            "completed_reviews",
            "head_completed_reviews",
            "interrupted_attempts",
            "head_interrupted_attempts",
            "no_verdict_attempts",
            "partial_findings_attempts",
            "stale_attempts_rejected",
        )
        if set(counts) != set(count_keys):
            raise ValueError("counts has missing or unknown fields")
        for key in count_keys:
            if not is_count(counts[key], 0):
                raise ValueError("counts.%s must be a nonnegative integer" % key)
        if counts["head_completed_reviews"] > counts["completed_reviews"]:
            raise ValueError("head_completed_reviews cannot exceed completed_reviews")
        if counts["head_interrupted_attempts"] > counts["interrupted_attempts"]:
            raise ValueError("head_interrupted_attempts cannot exceed interrupted_attempts")
        if (
            counts["no_verdict_attempts"] + counts["partial_findings_attempts"]
            != counts["interrupted_attempts"]
        ):
            raise ValueError("attempt breakdown must equal interrupted_attempts")

        if not isinstance(data["author_providers"], list) or not isinstance(data["author_identities"], list):
            raise ValueError("author_providers and author_identities must be lists")

        obj = cls(
            data["change"],
            unresolved_findings=(),
            policy=data["policy"],
            prior_conclusions=data["prior_conclusions"],
            prior_author_providers=data["author_providers"],
            author_identities=data["author_identities"],
            completed_reviews=counts["completed_reviews"],
        )
        if not isinstance(data["seen_revisions"], list) or not data["seen_revisions"]:
            raise ValueError("seen_revisions must be a nonempty list")
        if data["seen_revisions"][-1] != obj.revision:
            raise ValueError("seen_revisions must end with current revision")
        for rev in data["seen_revisions"]:
            _nonempty_str(rev, "seen_revisions item")
        if len(set(data["seen_revisions"])) != len(data["seen_revisions"]):
            raise ValueError("seen_revisions must not contain duplicates")
        obj._seen_revisions = list(data["seen_revisions"])

        if not isinstance(data["superseded_revisions"], list):
            raise ValueError("superseded_revisions must be a list")
        if len(data["superseded_revisions"]) != len(obj._seen_revisions) - 1:
            raise ValueError("superseded_revisions must match earlier seen_revisions")
        superseded_completed = 0
        superseded_interrupted = 0
        for expected_rev, sup in zip(obj._seen_revisions[:-1], data["superseded_revisions"]):
            if not isinstance(sup, dict):
                raise ValueError("superseded_revisions item must be an object")
            if sup.get("revision") != expected_rev:
                raise ValueError("superseded_revisions order does not match seen_revisions")
            if sup.get("verdict_state") not in VERDICT_STATES:
                raise ValueError("superseded_revisions item has invalid verdict_state")
            if not is_count(sup.get("completed_reviews"), 0) or not is_count(sup.get("interrupted_attempts"), 0):
                raise ValueError("superseded_revisions counts must be nonnegative integers")
            superseded_completed += sup["completed_reviews"]
            superseded_interrupted += sup["interrupted_attempts"]
        if superseded_completed + counts["head_completed_reviews"] > counts["completed_reviews"]:
            raise ValueError("completed_reviews smaller than recorded revision completions")
        if superseded_interrupted + counts["head_interrupted_attempts"] != counts["interrupted_attempts"]:
            raise ValueError("interrupted_attempts does not match revision interruption totals")
        obj._superseded_revisions = copy.deepcopy(data["superseded_revisions"])

        if not isinstance(data["unresolved_findings"], list) or not isinstance(data["resolved_findings"], list):
            raise ValueError("findings lists must be lists")
        for row in data["unresolved_findings"]:
            if not isinstance(row, dict):
                raise ValueError("unresolved finding must be an object")
            if "confirmed" in row and type(row["confirmed"]) is not bool:
                raise ValueError("finding.confirmed must be true or false")
            payload = {k: row[k] for k in ("severity", "path", "line", "claim") if k in row}
            if "id" in row:
                payload["id"] = row["id"]
            tracked = _make_tracked_finding(
                payload,
                revision=_nonempty_str(row.get("revision"), "finding.revision"),
                source=row.get("source", "prior"),
                route=row.get("route"),
                confirmed=row.get("confirmed", True),
            )
            if tracked["id"] in obj._unresolved:
                raise ValueError("duplicate unresolved finding id: " + tracked["id"])
            obj._unresolved[tracked["id"]] = tracked

        for row in data["resolved_findings"]:
            if not isinstance(row, dict):
                raise ValueError("resolved finding must be an object")
            if "confirmed" in row and type(row["confirmed"]) is not bool:
                raise ValueError("finding.confirmed must be true or false")
            payload = {k: row[k] for k in ("severity", "path", "line", "claim") if k in row}
            if "id" in row:
                payload["id"] = row["id"]
            tracked = _make_tracked_finding(
                payload,
                revision=_nonempty_str(row.get("revision"), "finding.revision"),
                source=row.get("source", "prior"),
                route=row.get("route"),
                confirmed=row.get("confirmed", True),
            )
            tracked["resolved_in_revision"] = _nonempty_str(
                row.get("resolved_in_revision"), "finding.resolved_in_revision"
            )
            tracked["resolved_by_route"] = row.get("resolved_by_route")
            tracked["resolved_by_provider"] = row.get("resolved_by_provider")
            if tracked["id"] in obj._resolved or tracked["id"] in obj._unresolved:
                raise ValueError("duplicate or conflicting finding id: " + tracked["id"])
            obj._resolved[tracked["id"]] = tracked

        if not isinstance(data["history"], list):
            raise ValueError("history must be a list")
        head_hist_completed = 0
        head_hist_interrupted = 0
        head_hist_pre_invoc = 0
        interruptions = {"no_verdict": 0, "partial_findings": 0}
        for entry in data["history"]:
            if not isinstance(entry, dict):
                raise ValueError("history entry must be an object")
            if entry.get("revision") not in obj._seen_revisions:
                raise ValueError("history entry has unknown revision")
            if entry.get("verdict_state") not in VERDICT_STATES:
                raise ValueError("history entry has invalid verdict_state")
            _nonempty_str(entry.get("reason"), "history.reason")
            if entry["verdict_state"] == "completed_review" and (
                entry.get("provider_status") != "succeeded" or entry["reason"] != "completed"
                or entry.get("pre_invocation")
            ):
                raise ValueError("completion requires a successful attempt")
            if entry["verdict_state"] in interruptions and not entry.get("pre_invocation"):
                interruptions[entry["verdict_state"]] += 1
            if entry["revision"] == obj.revision:
                if entry.get("pre_invocation") is True:
                    head_hist_pre_invoc += 1
                elif entry["verdict_state"] == "completed_review":
                    head_hist_completed += 1
                else:
                    head_hist_interrupted += 1
        for kind, total in interruptions.items():
            if total != counts[kind + "_attempts"]:
                raise ValueError("interruption type does not match history")
        obj._history = copy.deepcopy(data["history"])

        # Reconcile counts against verdict state, completion evidence and history.
        head_state = data["head_verdict_state"]
        if head_state is not None and head_state not in VERDICT_STATES:
            raise ValueError("invalid head_verdict_state")
        if counts["head_completed_reviews"] != head_hist_completed:
            raise ValueError("head_completed_reviews does not match head history")
        if counts["head_interrupted_attempts"] != head_hist_interrupted:
            raise ValueError("head_interrupted_attempts does not match head history")
        if counts["head_completed_reviews"] > 0:
            if head_state != "completed_review":
                raise ValueError("head_completed_reviews > 0 requires completed_review verdict state")
            if data["last_completed_findings"] is None:
                raise ValueError("head_completed_reviews > 0 requires last_completed_findings")
        else:
            if head_state == "completed_review":
                raise ValueError("completed_review verdict state requires head_completed_reviews > 0")
            if data["last_completed_findings"] is not None:
                raise ValueError("last_completed_findings cannot exist without a completed head review")
            if (
                head_state is not None
                and counts["head_interrupted_attempts"] == 0
                and head_hist_pre_invoc == 0
            ):
                raise ValueError("head_verdict_state set without any head attempt in history")

        obj._head_completed_reviews = counts["head_completed_reviews"]
        obj._interrupted_attempts = counts["interrupted_attempts"]
        obj._head_interrupted_attempts = counts["head_interrupted_attempts"]
        obj._no_verdict_attempts = counts["no_verdict_attempts"]
        obj._partial_findings_attempts = counts["partial_findings_attempts"]
        obj._stale_attempts_rejected = counts["stale_attempts_rejected"]
        obj._head_verdict_state = head_state

        if data["last_route"] is not None:
            _nonempty_str(data["last_route"], "last_route")
        obj._last_route = data["last_route"]
        if data["last_completed_findings"] is not None:
            if not isinstance(data["last_completed_findings"], list):
                raise ValueError("last_completed_findings must be a list or null")
            for item in data["last_completed_findings"]:
                _validate_finding_payload(item)
        obj._last_completed_findings = copy.deepcopy(data["last_completed_findings"])

        if not isinstance(data["route_blocks"], dict):
            raise ValueError("route_blocks must be an object")
        for rname, block in data["route_blocks"].items():
            _nonempty_str(rname, "route_blocks key")
            if not isinstance(block, dict):
                raise ValueError("route_blocks entry must be an object")
            _nonempty_str(block.get("status"), "route_blocks.status")
            if block.get("recorded_at") is not None and not is_count(block["recorded_at"], 0):
                raise ValueError("route_blocks.recorded_at must be a nonnegative integer")
            if block.get("blocked_observed_at") is not None and not is_count(block["blocked_observed_at"], 0):
                raise ValueError("route_blocks.blocked_observed_at must be a nonnegative integer")
            if block.get("reset_at") is not None and not is_count(block["reset_at"], 0):
                raise ValueError("route_blocks.reset_at must be a nonnegative integer")
        obj._route_blocks = copy.deepcopy(data["route_blocks"])

        if data["operator_stop"] is not None:
            if not isinstance(data["operator_stop"], dict):
                raise ValueError("operator_stop must be an object or null")
            _nonempty_str(data["operator_stop"].get("reason"), "operator_stop.reason")
        obj._operator_stop = copy.deepcopy(data["operator_stop"])

        if not isinstance(data["recorded_attempts"], dict):
            raise ValueError("recorded_attempts must be an object")
        for fp, record in data["recorded_attempts"].items():
            _nonempty_str(fp, "recorded_attempts key")
            if not isinstance(record, dict) or set(record) != {"digest", "evidence", "assessment"}:
                raise ValueError("invalid replay record")
            _nonempty_str(record["digest"], "digest")
            _nonempty_str(record["evidence"], "evidence")
            item = record["assessment"]
            if (
                not isinstance(item, dict) or set(item) != set(AttemptAssessment.__dataclass_fields__)
                or item.get("verdict_state") not in VERDICT_STATES
                or item["is_complete"] is not (item["verdict_state"] == "completed_review")
                or type(item["is_clean"]) is not bool
                or (item["is_clean"] and (not item["is_complete"] or item["findings"]))
            ):
                raise ValueError("recorded_attempts entry must be a valid assessment dict")
            for finding in item["findings"]:
                _validate_finding_payload(finding)
        obj._recorded_attempts = copy.deepcopy(data["recorded_attempts"])

        budget_usage = data["budget_usage"]
        if not isinstance(budget_usage, dict) or set(budget_usage) != {
            "head_seconds_used",
            "head_unknown_durations",
            "head_tokens_used",
            "head_inexact_token_floors",
        }:
            raise ValueError("budget_usage has missing or unknown fields")
        if not _is_nonneg_number(budget_usage["head_seconds_used"]):
            raise ValueError("budget_usage.head_seconds_used must be a nonnegative number")
        if not is_count(budget_usage["head_tokens_used"], 0):
            raise ValueError("budget_usage.head_tokens_used must be a nonnegative integer")
        floors = budget_usage["head_inexact_token_floors"]
        if not isinstance(floors, list) or not all(is_count(v, 0) for v in floors):
            raise ValueError("budget_usage.head_inexact_token_floors must be a list of nonnegative integers")
        if not is_count(budget_usage["head_unknown_durations"]):
            raise ValueError("invalid count of attempts with unknown duration")
        obj._head_unknown_durations = budget_usage["head_unknown_durations"]
        obj._head_seconds_used = float(budget_usage["head_seconds_used"])
        obj._head_tokens_used = budget_usage["head_tokens_used"]
        obj._head_inexact_token_floors = list(floors)
        return obj

    def save(self, path):
        """Atomically persist checkpoint JSON with 0600 permissions inside the caller's directory."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=".review-ckpt-", suffix=".tmp", dir=str(target.parent))
        try:
            os.chmod(tmp_name, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    @classmethod
    def load(cls, path):
        raw = Path(path).read_text(encoding="utf-8")
        return cls.from_dict(strict_json(raw))


def _demo_config():
    fixtures = Path(__file__).with_name("fixtures")
    row = strict_json((fixtures / "operator.json").read_text(encoding="utf-8"))
    row["policies"]["review"] = {
        "primary": "gemini-plan",
        "alternatives": ["claude-api", "codex-plan", "claude-plan"],
        "fallback_on": ["quota_exhausted", "quota_unavailable", "failed", "timeout"],
    }
    return parse_config(row)


def _demo_responses():
    fixtures = Path(__file__).with_name("fixtures")
    return strict_json((fixtures / "responses.json").read_text(encoding="utf-8"))


def _demo_change(revision="r2", author_provider="codex"):
    return {
        "id": "fix-auth-check",
        "issue": "170-demo",
        "author_provider": author_provider,
        "revision": revision,
        "criteria": "Reject empty tokens and preserve error details.",
        "diff": "--- a/auth.py\n+++ b/auth.py\n@@ -1,2 +1,4 @@\n+def verify(tok):\n+    return bool(tok)\n",
    }


def _demo_prior_blockers():
    return [
        {
            "id": "B-1",
            "severity": "blocker",
            "path": "auth.py",
            "line": 2,
            "claim": "Empty whitespace tokens are accepted.",
        }
    ]


def run_demo_scenarios():
    """Run all five synthetic offline recovery scenarios and return structured results."""
    config = _demo_config()
    responses = _demo_responses()
    budget = DEFAULT_PLAN_BUDGET
    summary = {}

    # 1. Quota stop before feedback (no_verdict, wait for earliest resume)
    no_alt_row = strict_json((Path(__file__).with_name("fixtures") / "operator.json").read_text(encoding="utf-8"))
    no_alt_cfg = parse_config(no_alt_row)
    s1 = ReviewRecovery(_demo_change(), _demo_prior_blockers(), completed_reviews=1)
    clients_1 = fake_clients(no_alt_cfg, {"gemini-plan": [responses["gemini_quota_exhausted"]]})
    obs_1 = {"gemini-plan": {"state": "available", "overages_off": True, "observed_at": 100}}
    _, _, assess_1 = s1.run_recovery(no_alt_cfg, obs_1, clients_1, budget=budget, now=100)
    plan_1 = s1.plan_recovery(
        no_alt_cfg,
        {"gemini-plan": {"state": "quota_exhausted", "overages_off": True, "observed_at": 105, "reset_at": 400}},
        now=105,
    )
    summary["quota_stop_before_feedback"] = {
        "verdict_state": assess_1.verdict_state,
        "plan_action": plan_1.action,
        "route": plan_1.route,
        "earliest_resume_at": plan_1.earliest_resume_at,
        "counts": s1.counts,
    }

    # 2. Partial output followed by disconnect -> preserves partial blocker, reassigns independently
    s2 = ReviewRecovery(_demo_change(), _demo_prior_blockers(), completed_reviews=1)
    partial_outcome = Outcome(
        request=s2.request_id(),
        attempt=1,
        route="gemini-plan",
        provider="gemini",
        access="subscription",
        model="gemini-example",
        status="failed",
        seconds=14,
    )
    assess_2 = s2.record_attempt(
        partial_outcome,
        config=config,
        observed_at=100,
        partial_findings=[
            {
                "id": "B-2",
                "severity": "blocker",
                "path": "auth.py",
                "line": 4,
                "claim": "Header parsing drops expiry check.",
            }
        ],
    )
    plan_2 = s2.plan_recovery(
        config,
        {
            "gemini-plan": {"state": "available", "overages_off": True, "observed_at": 95},
            "claude-api": {"state": "available", "overages_off": True, "observed_at": 105},
            "codex-plan": {"state": "available", "overages_off": True, "observed_at": 105},
            "claude-plan": {"state": "available", "overages_off": True, "observed_at": 105, "remaining": 4},
        },
        now=105,
        quota_reserves={"claude-plan": 1},
    )
    summary["partial_output_disconnect"] = {
        "verdict_state": assess_2.verdict_state,
        "plan_action": plan_2.action,
        "route": plan_2.route,
        "reassignment": plan_2.reassignment,
        "counts": s2.counts,
    }

    # 3. Exhausted authorized alternatives -> earliest permitted reset across eligible routes
    s3 = ReviewRecovery(_demo_change(), _demo_prior_blockers(), completed_reviews=1)
    plan_3 = s3.plan_recovery(
        config,
        {
            "gemini-plan": {"state": "quota_exhausted", "overages_off": True, "observed_at": 100, "reset_at": 500},
            "claude-api": {"state": "available", "overages_off": True, "observed_at": 100},
            "codex-plan": {"state": "available", "overages_off": True, "observed_at": 100},
            "claude-plan": {"state": "quota_exhausted", "overages_off": True, "observed_at": 100, "reset_at": 320},
        },
        now=100,
    )
    summary["exhausted_authorized_alternatives"] = {
        "plan_action": plan_3.action,
        "route": plan_3.route,
        "earliest_resume_at": plan_3.earliest_resume_at,
        "reassignment": plan_3.reassignment,
        "counts": s3.counts,
    }

    # 4. Changed head while unfinished -> preserves blockers and prior author identity
    s4 = ReviewRecovery(_demo_change("r2", "codex"), _demo_prior_blockers(), completed_reviews=1)
    stale_outcome = Outcome(
        request=s4.request_id(),
        attempt=1,
        route="gemini-plan",
        provider="gemini",
        access="subscription",
        model="gemini-example",
        status="succeeded",
        seconds=20,
        output={"findings": []},
    )
    s4.update_head(_demo_change("r3", "claude"))
    stale_assess = s4.record_attempt(stale_outcome, config=config, observed_at=120)
    summary["changed_head"] = {
        "revision": s4.revision,
        "author_providers": sorted(s4.author_providers),
        "stale_reason": stale_assess.reason,
        "counts": s4.counts,
    }

    # 5. Successful same-head resume after fresh observation
    s5 = ReviewRecovery(_demo_change("r2", "codex"), _demo_prior_blockers(), completed_reviews=1)
    clean_gemini = {
        "exit_code": 0,
        "seconds": 18,
        "stderr": "",
        "stdout": json.dumps(
            {
                "conversation_id": "synthetic",
                "status": "SUCCESS",
                "response": "{\"findings\": []}",
                "structured_output": {"findings": []},
                "usage": {"input_tokens": 400, "output_tokens": 40, "total_tokens": 440},
            }
        ),
    }
    clients_5 = fake_clients(no_alt_cfg, {"gemini-plan": [responses["gemini_quota_exhausted"], clean_gemini]})
    s5.run_recovery(
        no_alt_cfg,
        {"gemini-plan": {"state": "available", "overages_off": True, "observed_at": 100}},
        clients_5,
        budget=budget,
        now=100,
    )
    at_reset = s5.plan_recovery(
        no_alt_cfg,
        {"gemini-plan": {"state": "quota_exhausted", "overages_off": True, "observed_at": 105, "reset_at": 300}},
        now=300,
    )
    resume_plan, _, resume_assess = s5.run_recovery(
        no_alt_cfg,
        {"gemini-plan": {"state": "available", "overages_off": True, "observed_at": 305, "remaining": 4}},
        clients_5,
        budget=budget,
        now=305,
        quota_reserves={"gemini-plan": 1},
        resolved_ids=("B-1",),
    )
    summary["same_head_resume"] = {
        "at_reset_action": at_reset.action,
        "resume_action": resume_plan.action,
        "verdict_state": resume_assess.verdict_state,
        "is_clean": resume_assess.is_clean,
        "counts": s5.counts,
    }
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run synthetic independent review recovery scenarios offline.")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON output.")
    args = parser.parse_args(argv)
    results = run_demo_scenarios()
    if args.json:
        print(json.dumps(results, indent=2, sort_keys=True))
    else:
        for name, row in results.items():
            counts = row["counts"]
            print(
                "%s: action=%s verdict=%s completed=%d interrupted=%d open_blockers=%d"
                % (
                    name,
                    row.get("plan_action") or row.get("resume_action") or row.get("stale_reason"),
                    row.get("verdict_state", "-"),
                    counts["completed_reviews"],
                    counts["interrupted_attempts"],
                    counts["unresolved_blockers"],
                )
            )


if __name__ == "__main__":
    main()
