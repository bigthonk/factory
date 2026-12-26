"""Read-only review by another provider, blind to earlier conclusions, with quota-interruption recovery."""
import argparse
import copy
from dataclasses import asdict, dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any, Dict, Optional, Tuple

try:
    from contract import (
        OPERATOR_CAUSES,
        PROVIDERS,
        STATUSES,
        Budget,
        Outcome,
        Request,
        is_count,
        strict_json,
        valid_output,
    )
    from clients import client_type, fake_clients
    from config import Config, Policy, parse_config
    from selection import OBSERVED, Result, eligible_routes, run as run_selection
except ImportError:
    _PROVIDERS_DIR = str(Path(__file__).resolve().parent)
    if _PROVIDERS_DIR not in sys.path:
        sys.path.insert(0, _PROVIDERS_DIR)
    from contract import (
        OPERATOR_CAUSES,
        PROVIDERS,
        STATUSES,
        Budget,
        Outcome,
        Request,
        is_count,
        strict_json,
        valid_output,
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
    "observation_missing": "quota_unavailable",
    "status_missing": "quota_unavailable",
    "observation_stale": "quota_unavailable",
    "observation_in_future": "quota_unavailable",
    "observation_timestamp_missing": "quota_unavailable",
    "auth_required": "auth_required",
    "timeout": "timeout",
    "malformed": "malformed",
    "failed": "failed",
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


def _validate_change(change):
    if not isinstance(change, dict):
        raise ValueError("change must be an object")
    required = ("id", "issue", "author_provider", "revision", "criteria", "diff")
    missing = [key for key in required if key not in change]
    if missing:
        raise ValueError("change missing fields: %s" % sorted(missing))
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


def _make_tracked_finding(raw, *, revision, source, route=None, confirmed=True):
    item = _validate_finding_payload(raw)
    if source not in FINDING_SOURCES:
        raise ValueError("invalid finding source")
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
        "confirmed": bool(confirmed),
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
    if not captured and outcome is not None and valid_output("findings", outcome.output):
        for row in outcome.output["findings"]:
            captured.append(_validate_finding_payload(row))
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

    Never treats timeout, quota stop, disconnect, missing status, paid access,
    model mismatch or non-independent authorship as a completed or clean review.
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
    captured_partial = _extract_partial_findings(outcome, partial_findings)

    if outcome is None:
        state = "partial_findings" if captured_partial else "no_verdict"
        return AttemptAssessment(
            verdict_state=state,
            provider_status=None,
            reason="missing_outcome",
            is_complete=False,
            is_clean=False,
            missing_data=True,
            operator_stop=False,
            findings=captured_partial,
        )

    if not isinstance(outcome, Outcome):
        raise ValueError("outcome must be an Outcome or None")

    base = dict(
        route=outcome.route,
        provider=outcome.provider,
        model=outcome.model,
        request_id=outcome.request,
    )
    status = outcome.status
    if status is None:
        state = "partial_findings" if captured_partial else "no_verdict"
        return AttemptAssessment(
            verdict_state=state,
            provider_status=None,
            reason="missing_status",
            is_complete=False,
            is_clean=False,
            missing_data=True,
            operator_stop=False,
            findings=captured_partial,
            **base,
        )

    if expected_request_id is not None and outcome.request != expected_request_id:
        return AttemptAssessment(
            verdict_state="no_verdict",
            provider_status=status,
            reason="stale_revision",
            is_complete=False,
            is_clean=False,
            missing_data=False,
            operator_stop=False,
            findings=(),
            **base,
        )

    # Policy, billing, model and independence guards always outrank success.
    # Output from unauthorized, paid, mismatched or non-independent runs is never
    # ingested as review findings; pre-existing unresolved findings stay preserved.
    if outcome.access != "subscription":
        return AttemptAssessment(
            verdict_state="no_verdict",
            provider_status=status,
            reason="paid_calls_not_permitted",
            is_complete=False,
            is_clean=False,
            missing_data=False,
            operator_stop=True,
            findings=(),
            **base,
        )
    if outcome.cost_cents is not None and (
        not is_count(outcome.cost_cents, 0) or outcome.cost_cents > 0
    ):
        return AttemptAssessment(
            verdict_state="no_verdict",
            provider_status=status,
            reason="unexpected_billing",
            is_complete=False,
            is_clean=False,
            missing_data=False,
            operator_stop=True,
            findings=(),
            **base,
        )
    if outcome.reported_model is not None and outcome.reported_model != outcome.model:
        return AttemptAssessment(
            verdict_state="no_verdict",
            provider_status=status,
            reason="model_mismatch",
            is_complete=False,
            is_clean=False,
            missing_data=False,
            operator_stop=True,
            findings=(),
            **base,
        )
    if expected_route is not None and outcome.route != expected_route:
        return AttemptAssessment(
            verdict_state="no_verdict",
            provider_status=status,
            reason="route_mismatch",
            is_complete=False,
            is_clean=False,
            missing_data=False,
            operator_stop=True,
            findings=(),
            **base,
        )
    if route_config is not None:
        if outcome.model != route_config.model:
            return AttemptAssessment(
                verdict_state="no_verdict",
                provider_status=status,
                reason="model_mismatch",
                is_complete=False,
                is_clean=False,
                missing_data=False,
                operator_stop=True,
                findings=(),
                **base,
            )
        if outcome.provider != route_config.provider or outcome.access != route_config.access:
            return AttemptAssessment(
                verdict_state="no_verdict",
                provider_status=status,
                reason="route_mismatch",
                is_complete=False,
                is_clean=False,
                missing_data=False,
                operator_stop=True,
                findings=(),
                **base,
            )
    if outcome.provider in excluded_providers:
        return AttemptAssessment(
            verdict_state="no_verdict",
            provider_status=status,
            reason="provider_excluded",
            is_complete=False,
            is_clean=False,
            missing_data=False,
            operator_stop=True,
            findings=(),
            **base,
        )
    if normalized_reviewer is not None and normalized_reviewer in excluded_identities:
        return AttemptAssessment(
            verdict_state="no_verdict",
            provider_status=status,
            reason="author_identity_excluded",
            is_complete=False,
            is_clean=False,
            missing_data=False,
            operator_stop=True,
            findings=(),
            **base,
        )

    if status in OPERATOR_CAUSES or status == "cancelled":
        state = "partial_findings" if captured_partial else "no_verdict"
        return AttemptAssessment(
            verdict_state=state,
            provider_status=status,
            reason=status,
            is_complete=False,
            is_clean=False,
            missing_data=False,
            operator_stop=True,
            findings=captured_partial,
            **base,
        )

    if status != "succeeded":
        state = "partial_findings" if captured_partial else "no_verdict"
        return AttemptAssessment(
            verdict_state=state,
            provider_status=status,
            reason=status,
            is_complete=False,
            is_clean=False,
            missing_data=(status == "quota_unavailable"),
            operator_stop=False,
            findings=captured_partial,
            **base,
        )

    # status == "succeeded"
    if disconnected:
        state = "partial_findings" if captured_partial else "no_verdict"
        return AttemptAssessment(
            verdict_state=state,
            provider_status=status,
            reason="disconnected",
            is_complete=False,
            is_clean=False,
            missing_data=False,
            operator_stop=False,
            findings=captured_partial,
            **base,
        )

    if not valid_output("findings", outcome.output):
        state = "partial_findings" if captured_partial else "no_verdict"
        return AttemptAssessment(
            verdict_state=state,
            provider_status=status,
            reason="malformed",
            is_complete=False,
            is_clean=False,
            missing_data=False,
            operator_stop=False,
            findings=captured_partial,
            **base,
        )

    complete_findings = tuple(
        _validate_finding_payload(row) for row in outcome.output["findings"]
    )
    return AttemptAssessment(
        verdict_state="completed_review",
        provider_status=status,
        reason="completed",
        is_complete=True,
        is_clean=(len(complete_findings) == 0),
        missing_data=False,
        operator_stop=False,
        findings=complete_findings,
        **base,
    )


def _inspect_observation(route, observations, *, now, max_observation_age, reserve, required_units, route_block):
    """Evaluate one route's observable capacity, freshness, overage proof and reserve.

    Distinguishes missing/stale data from confirmed negative capacity results.
    """
    if not isinstance(observations, dict):
        raise ValueError("observations must be a mapping")
    raw = observations.get(route.name)
    if raw is None:
        return {
            "effective_state": "quota_unavailable",
            "effective_overages_off": False,
            "status": "quota_unavailable",
            "detail": "observation_missing",
            "missing_data": True,
            "reset_at": None,
            "blocked_static": None,
            "fallback_cause": "quota_unavailable",
        }
    if not isinstance(raw, dict):
        raise ValueError("observation for %s must be an object" % route.name)

    state = raw.get("state")
    if state is None:
        return {
            "effective_state": "quota_unavailable",
            "effective_overages_off": False,
            "status": "quota_unavailable",
            "detail": "status_missing",
            "missing_data": True,
            "reset_at": None,
            "blocked_static": None,
            "fallback_cause": "quota_unavailable",
        }
    if state not in OBSERVED:
        raise ValueError("unknown observation for " + route.name)

    observed_at = raw.get("observed_at")
    if observed_at is not None and not is_count(observed_at, 0):
        raise ValueError("observed_at for %s must be a nonnegative integer" % route.name)

    reset_at = raw.get("reset_at")
    if reset_at is not None and not is_count(reset_at, 0):
        raise ValueError("reset_at for %s must be a nonnegative integer" % route.name)

    remaining = raw.get("remaining")
    if remaining is not None and not is_count(remaining, 0):
        raise ValueError("remaining for %s must be a nonnegative integer" % route.name)

    obs_reserve = raw.get("reserve", 0)
    if obs_reserve is None:
        obs_reserve = 0
    if not is_count(obs_reserve, 0):
        raise ValueError("reserve for %s must be a nonnegative integer" % route.name)
    effective_reserve = max(reserve, obs_reserve)

    refreshed = raw.get("refreshed", False)
    if type(refreshed) is not bool:
        raise ValueError("refreshed for %s must be true or false" % route.name)

    overages_raw = raw.get("overages_off")
    overages_off = overages_raw is True

    if state == "unexpected_billing" or (
        route_block and route_block.get("status") == "unexpected_billing"
    ):
        return {
            "effective_state": "unexpected_billing",
            "effective_overages_off": False,
            "status": "unexpected_billing",
            "detail": "unexpected_billing",
            "missing_data": False,
            "reset_at": None,
            "blocked_static": "unexpected_billing",
            "fallback_cause": None,
        }

    if now is not None and observed_at is not None and observed_at > now:
        return {
            "effective_state": "quota_unavailable",
            "effective_overages_off": overages_off,
            "status": "quota_unavailable",
            "detail": "observation_in_future",
            "missing_data": True,
            "reset_at": None,
            "blocked_static": None,
            "fallback_cause": "quota_unavailable",
        }

    if max_observation_age is not None and now is not None:
        if observed_at is None:
            return {
                "effective_state": "quota_unavailable",
                "effective_overages_off": overages_off,
                "status": "quota_unavailable",
                "detail": "observation_timestamp_missing",
                "missing_data": True,
                "reset_at": None,
                "blocked_static": None,
                "fallback_cause": "quota_unavailable",
            }
        if now - observed_at > max_observation_age:
            return {
                "effective_state": "quota_unavailable",
                "effective_overages_off": overages_off,
                "status": "quota_unavailable",
                "detail": "observation_stale",
                "missing_data": True,
                "reset_at": None,
                "blocked_static": None,
                "fallback_cause": "quota_unavailable",
            }

    # Prevent restarting a route that already failed/exhausted without a fresh observation.
    if state == "available" and route_block is not None:
        block_at = route_block.get("recorded_at")
        is_fresh = False
        if block_at is not None:
            is_fresh = observed_at is not None and observed_at > block_at
        else:
            is_fresh = refreshed or (observed_at is not None)
        if not is_fresh:
            block_status = route_block.get("status", "quota_exhausted")
            eff = block_status if block_status in OBSERVED else "quota_unavailable"
            fallback_cause = _RESERVE_FALLBACK_MAP.get(block_status, "failed")
            return {
                "effective_state": eff,
                "effective_overages_off": overages_off,
                "status": block_status,
                "detail": "stale_post_failure_observation",
                "missing_data": (block_status == "quota_unavailable"),
                "reset_at": reset_at if reset_at is not None else route_block.get("reset_at"),
                "blocked_static": None,
                "fallback_cause": fallback_cause,
            }

    if state == "available":
        if route.access == "subscription" and not overages_off:
            detail = (
                "overages_enabled"
                if overages_raw is False
                else "overages_status_unknown"
            )
            return {
                "effective_state": "available",
                "effective_overages_off": False,
                "status": "overages_not_ruled_out",
                "detail": detail,
                "missing_data": (overages_raw is not False),
                "reset_at": None,
                "blocked_static": "overages_not_ruled_out",
                "fallback_cause": None,
            }
        if effective_reserve > 0 and remaining is None:
            return {
                "effective_state": "quota_unavailable",
                "effective_overages_off": overages_off,
                "status": "quota_balance_unknown",
                "detail": "quota_balance_unknown",
                "missing_data": True,
                "reset_at": reset_at,
                "blocked_static": None,
                "fallback_cause": "quota_unavailable",
            }
        if remaining is not None:
            if remaining < required_units:
                return {
                    "effective_state": "quota_exhausted",
                    "effective_overages_off": overages_off,
                    "status": "quota_exhausted",
                    "detail": "remaining_below_required",
                    "missing_data": False,
                    "reset_at": reset_at,
                    "blocked_static": None,
                    "fallback_cause": "quota_exhausted",
                }
            if remaining - required_units < effective_reserve:
                return {
                    "effective_state": "quota_exhausted",
                    "effective_overages_off": overages_off,
                    "status": "quota_reserve_protected",
                    "detail": "quota_reserve_protected",
                    "missing_data": False,
                    "reset_at": reset_at,
                    "blocked_static": None,
                    "fallback_cause": "quota_exhausted",
                }
        return {
            "effective_state": "available",
            "effective_overages_off": True,
            "status": "available",
            "detail": "available",
            "missing_data": False,
            "reset_at": reset_at,
            "blocked_static": None,
            "fallback_cause": None,
        }

    # auth_required, quota_exhausted, quota_unavailable
    if route.access == "subscription" and overages_raw is False:
        return {
            "effective_state": state,
            "effective_overages_off": False,
            "status": "overages_not_ruled_out",
            "detail": "overages_enabled",
            "missing_data": False,
            "reset_at": None,
            "blocked_static": "overages_not_ruled_out",
            "fallback_cause": None,
        }
    missing_overages = route.access == "subscription" and not overages_off
    return {
        "effective_state": state,
        "effective_overages_off": overages_off,
        "status": state,
        "detail": state,
        "missing_data": (state == "quota_unavailable") or missing_overages,
        "reset_at": reset_at if state == "quota_exhausted" else None,
        "blocked_static": None,
        "fallback_cause": _RESERVE_FALLBACK_MAP.get(state, state),
    }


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
        self._change = _validate_change(change)
        _nonempty_str(policy, "policy")
        self._policy = policy
        if not is_count(completed_reviews, 0):
            raise ValueError("completed_reviews must be a nonnegative integer")

        extra_providers = frozenset(prior_author_providers)
        if not extra_providers <= set(PROVIDERS):
            raise ValueError("unknown prior author provider")
        self._author_providers = frozenset({self._change["author_provider"]}) | extra_providers

        identities = {_normalize_identity(item, "author_identity") for item in author_identities}
        if self._change.get("author_identity"):
            identities.add(_normalize_identity(self._change["author_identity"], "change.author_identity"))
        self._author_identities = frozenset(identities)

        self._prior_conclusions = copy.deepcopy(prior_conclusions) if prior_conclusions is not None else None
        if self._prior_conclusions is not None:
            _check_blind_quotes(self._change, self._prior_conclusions)

        self._seen_revisions = [self._change["revision"]]
        self._superseded_revisions = []
        self._unresolved = {}
        self._resolved = {}
        for row in unresolved_findings:
            tracked = _make_tracked_finding(
                row,
                revision=self._change["revision"],
                source="prior",
                route=None,
                confirmed=True,
            )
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
        return "review-%s-%s" % (self._change["id"], self._change["revision"])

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

    def _merge_finding(self, tracked):
        key = tracked["id"]
        if key not in self._unresolved:
            # Also match by (path, line, claim) so a completed review confirms an identical partial finding.
            for existing_id, existing in self._unresolved.items():
                if (
                    existing["path"] == tracked["path"]
                    and existing["line"] == tracked["line"]
                    and existing["claim"] == tracked["claim"]
                ):
                    key = existing_id
                    break
        if key not in self._unresolved:
            self._unresolved[key] = tracked
            return
        existing = self._unresolved[key]
        # Never downgrade severity or confirmation status.
        if SEVERITY_RANK[tracked["severity"]] < SEVERITY_RANK[existing["severity"]]:
            existing["severity"] = tracked["severity"]
        if tracked["confirmed"] and not existing["confirmed"]:
            existing["confirmed"] = True
            existing["source"] = tracked["source"]
            if tracked["route"] is not None:
                existing["route"] = tracked["route"]

    def _record_route_block(self, route_name, status, recorded_at, reset_at=None):
        if not route_name:
            return
        existing = self._route_blocks.get(route_name)
        if existing and existing.get("status") == "unexpected_billing":
            return
        self._route_blocks[route_name] = {
            "status": status,
            "recorded_at": recorded_at,
            "revision": self.revision,
            "reset_at": reset_at,
        }

    def _record_intermediate_attempts(self, result, observed_at):
        """Account for earlier failed attempts inside a multi-attempt selection.Result."""
        attempted = [entry for entry in result.log if entry.get("event") == "attempted"]
        if len(attempted) <= 1:
            return
        for entry in attempted[:-1]:
            route_name = entry.get("route")
            status = entry.get("status", "failed")
            self._interrupted_attempts += 1
            self._head_interrupted_attempts += 1
            self._no_verdict_attempts += 1
            self._last_route = route_name
            self._record_route_block(route_name, status, observed_at)
            self._history.append(
                {
                    "revision": self.revision,
                    "route": route_name,
                    "verdict_state": "no_verdict",
                    "provider_status": status,
                    "reason": status,
                    "observed_at": observed_at,
                    "findings_added": 0,
                }
            )

    def record_attempt(
        self,
        result_or_outcome,
        *,
        config=None,
        policy=None,
        observed_at=None,
        reset_at=None,
        partial_findings=None,
        disconnected=False,
        reviewer_identity=None,
        resolved_ids=(),
    ):
        """Record an observed provider outcome or selection.Result and preserve all blockers."""
        if observed_at is not None and not is_count(observed_at, 0):
            raise ValueError("observed_at must be a nonnegative integer")
        if reset_at is not None and not is_count(reset_at, 0):
            raise ValueError("reset_at must be a nonnegative integer")
        chosen_policy = self._policy if policy is None else _nonempty_str(policy, "policy")

        outcome = None
        selection_result = None
        if isinstance(result_or_outcome, Result):
            selection_result = result_or_outcome
            outcome = selection_result.outcome
        elif isinstance(result_or_outcome, Outcome) or result_or_outcome is None:
            outcome = result_or_outcome
        else:
            raise ValueError("expected a selection.Result, contract.Outcome, or None")

        if selection_result is not None and selection_result.request != self.request_id():
            self._stale_attempts_rejected += 1
            return AttemptAssessment(
                verdict_state="no_verdict",
                provider_status=outcome.status if outcome is not None else selection_result.reason,
                reason="stale_revision",
                is_complete=False,
                is_clean=False,
                missing_data=False,
                operator_stop=False,
                findings=(),
                route=selection_result.route,
                provider=outcome.provider if outcome is not None else None,
                model=outcome.model if outcome is not None else None,
                request_id=selection_result.request,
            )

        if outcome is not None and outcome.request != self.request_id():
            self._stale_attempts_rejected += 1
            return AttemptAssessment(
                verdict_state="no_verdict",
                provider_status=outcome.status,
                reason="stale_revision",
                is_complete=False,
                is_clean=False,
                missing_data=False,
                operator_stop=False,
                findings=(),
                route=outcome.route,
                provider=outcome.provider,
                model=outcome.model,
                request_id=outcome.request,
            )

        if self._operator_stop is not None:
            raise PermissionError(
                "operator stop (%s) must be cleared before recording new attempts"
                % self._operator_stop["reason"]
            )

        if selection_result is not None:
            self._record_intermediate_attempts(selection_result, observed_at)

        # Pre-invocation pause from selection.run (no client was called).
        if selection_result is not None and outcome is None:
            reason = selection_result.reason or "missing_outcome"
            captured_partial = _extract_partial_findings(None, partial_findings)
            verdict_state = "partial_findings" if captured_partial else "no_verdict"
            assessment = AttemptAssessment(
                verdict_state=verdict_state,
                provider_status=reason if reason in STATUSES else None,
                reason=reason,
                is_complete=False,
                is_clean=False,
                missing_data=(reason in ("quota_unavailable", "missing_outcome")),
                operator_stop=(reason in OPERATOR_CAUSES or selection_result.state == "cancelled"),
                findings=captured_partial,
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
            return assessment

        route_cfg = None
        allowed_policy_routes = None
        if config is not None:
            if not isinstance(config, Config):
                raise ValueError("config must be a Config")
            if chosen_policy not in config.policies:
                raise ValueError("unknown policy")
            pol = config.policies[chosen_policy]
            allowed_policy_routes = {pol.primary, *pol.alternatives}
            if outcome is not None and outcome.route in config.routes:
                route_cfg = config.routes[outcome.route]

        assessment = classify_attempt(
            outcome,
            expected_request_id=self.request_id(),
            route_config=route_cfg,
            author_providers=self._author_providers,
            author_identities=self._author_identities,
            reviewer_identity=reviewer_identity,
            partial_findings=partial_findings,
            disconnected=disconnected,
        )

        # Reject routes not present in the trusted operator config or not authorized by this review policy.
        if (
            config is not None
            and outcome is not None
            and (
                outcome.route not in config.routes
                or (allowed_policy_routes is not None and outcome.route not in allowed_policy_routes)
            )
        ):
            assessment = AttemptAssessment(
                verdict_state="no_verdict",
                provider_status=outcome.status,
                reason="unapproved_route",
                is_complete=False,
                is_clean=False,
                missing_data=False,
                operator_stop=True,
                findings=(),
                route=outcome.route,
                provider=outcome.provider,
                model=outcome.model,
                request_id=outcome.request,
            )

        self._last_route = assessment.route or self._last_route

        if assessment.verdict_state == "completed_review":
            # Validate resolved_ids before mutating state.
            resolved_list = list(resolved_ids)
            unknown_resolved = [fid for fid in resolved_list if fid not in self._unresolved]
            if unknown_resolved:
                raise ValueError("unknown unresolved finding id(s): %s" % sorted(unknown_resolved))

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

            # Never report is_clean=True while prior or new unresolved findings remain open.
            if assessment.is_clean and len(self._unresolved) > 0:
                assessment = replace(assessment, is_clean=False)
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
                block_status = (
                    "unexpected_billing"
                    if assessment.reason == "unexpected_billing"
                    else (assessment.provider_status or assessment.reason)
                )
                self._record_route_block(
                    assessment.route,
                    block_status,
                    observed_at,
                    reset_at=reset_at,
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
        return assessment

    def clear_operator_stop(self, route=None):
        """Explicit operator clearance after investigating a stop or billing flag."""
        self._operator_stop = None
        if route is not None and route in self._route_blocks:
            del self._route_blocks[route]

    def update_head(self, new_change, *, author_identity=None):
        """Move review target to a new head revision while preserving all blockers and author history."""
        validated = _validate_change(new_change)
        if validated["id"] != self._change["id"] or validated["issue"] != self._change["issue"]:
            raise ValueError("new head must belong to the same change and issue")
        if validated["revision"] in self._seen_revisions:
            raise ValueError("new head revision must be unseen")
        if self._prior_conclusions is not None:
            _check_blind_quotes(validated, self._prior_conclusions)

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
        identities = set(self._author_identities)
        if validated.get("author_identity"):
            identities.add(_normalize_identity(validated["author_identity"], "change.author_identity"))
        if author_identity is not None:
            identities.add(_normalize_identity(author_identity, "author_identity"))
        self._author_identities = frozenset(identities)

        self._head_completed_reviews = 0
        self._head_interrupted_attempts = 0
        self._head_verdict_state = None
        self._last_completed_findings = None
        # Operator stops (billing, model mismatch, approval, policy violations) require explicit operator clearance.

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
        reserves = {}
        if quota_reserves is not None:
            if not isinstance(quota_reserves, dict):
                raise ValueError("quota_reserves must be a mapping")
            for key, amount in quota_reserves.items():
                _nonempty_str(key, "quota_reserves key")
                if not is_count(amount, 0):
                    raise ValueError("quota reserve for %s must be a nonnegative integer" % key)
                reserves[key] = amount

        plan_budget = DEFAULT_PLAN_BUDGET if budget is None else budget
        req = self.request(plan_budget, policy=policy_name)
        safe_config = replace(config, allow_metered_api=False)
        policy = config.policies[policy_name]

        inspected = {}
        effective_obs = {}
        for name in (policy.primary,) + policy.alternatives:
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
        return safe_config, req, policy, inspected, effective_obs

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
    ):
        """Produce the earliest permitted resume or an eligible independent reassignment."""
        chosen_policy = self._policy if policy is None else _nonempty_str(policy, "policy")
        safe_config, req, pol, inspected, effective_obs = self._effective_plan_inputs(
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
                        handoff=eligible_routes(safe_config, req, effective_obs),
                        route_decisions=tuple(route_decisions),
                        counts=counts_tuple,
                        unresolved_blockers=open_blockers,
                    )
                continue

            if info["effective_state"] == "available":
                is_alternative = index > 0
                if is_alternative:
                    step_policy = Policy(
                        primary=name,
                        alternatives=chain[index + 1 :],
                        fallback_on=pol.fallback_on,
                    )
                    step_config = replace(
                        safe_config,
                        policies=dict(safe_config.policies, **{chosen_policy: step_policy}),
                    )
                else:
                    step_config = safe_config
                handoff = eligible_routes(step_config, req, effective_obs)
                if not handoff["eligible"] or handoff["eligible"][0]["route"] != name:
                    # Honor any budget or selection refusal surfaced by selection.py.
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
                    "detail": info["detail"],
                    "missing_data": info["missing_data"],
                    "reset_at": info["reset_at"],
                }
            )
            if info["reset_at"] is not None:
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

        handoff = eligible_routes(safe_config, req, effective_obs)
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

        # No route available now and no known reset time among permitted routes.
        pause_reason = last_reason or last_why or "quota_unavailable"
        # Missing reset time on a quota_exhausted route is missing timing data.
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
        policy=None,
        reviewer_identity=None,
        resolved_ids=(),
    ):
        """Plan recovery and invoke a client only when a route is explicitly permitted now."""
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
        )
        if plan.action not in ("resume", "reassign"):
            return plan, None, None

        safe_config, req, pol, _, effective_obs = self._effective_plan_inputs(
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
        if start_index > 0:
            step_policy = Policy(
                primary=plan.route,
                alternatives=chain[start_index + 1 :],
                fallback_on=pol.fallback_on,
            )
            run_config = replace(
                safe_config,
                policies=dict(safe_config.policies, **{chosen_policy: step_policy}),
            )
        else:
            run_config = safe_config
        result = run_selection(run_config, req, effective_obs, clients, cancel_at=cancel_at)
        selected_obs = observations.get(result.outcome.route if result.outcome else plan.route, {})
        reset_at = selected_obs.get("reset_at") if isinstance(selected_obs, dict) else None
        assessment = self.record_attempt(
            result,
            config=safe_config,
            policy=chosen_policy,
            observed_at=now,
            reset_at=reset_at,
            reviewer_identity=reviewer_identity,
            resolved_ids=resolved_ids,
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

        obj._head_completed_reviews = counts["head_completed_reviews"]
        obj._interrupted_attempts = counts["interrupted_attempts"]
        obj._head_interrupted_attempts = counts["head_interrupted_attempts"]
        obj._no_verdict_attempts = counts["no_verdict_attempts"]
        obj._partial_findings_attempts = counts["partial_findings_attempts"]
        obj._stale_attempts_rejected = counts["stale_attempts_rejected"]

        head_state = data["head_verdict_state"]
        if head_state is not None and head_state not in VERDICT_STATES:
            raise ValueError("invalid head_verdict_state")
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
            if block.get("reset_at") is not None and not is_count(block["reset_at"], 0):
                raise ValueError("route_blocks.reset_at must be a nonnegative integer")
        obj._route_blocks = copy.deepcopy(data["route_blocks"])
        if data["operator_stop"] is not None:
            if not isinstance(data["operator_stop"], dict):
                raise ValueError("operator_stop must be an object or null")
            _nonempty_str(data["operator_stop"].get("reason"), "operator_stop.reason")
        obj._operator_stop = copy.deepcopy(data["operator_stop"])
        if not isinstance(data["history"], list):
            raise ValueError("history must be a list")
        obj._history = copy.deepcopy(data["history"])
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
    # At reset boundary without fresh observation -> must refresh, not start
    at_reset = s5.plan_recovery(
        no_alt_cfg,
        {"gemini-plan": {"state": "quota_exhausted", "overages_off": True, "observed_at": 105, "reset_at": 300}},
        now=300,
    )
    # Fresh observation after reset -> resumes same head and confirms B-1 fixed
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
