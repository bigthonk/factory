"""Compare predicted #466 evidence-reuse savings with observed per-read costs."""
from collections import Counter
from dataclasses import asdict, dataclass, replace
import json
import math
from tempfile import TemporaryDirectory
from typing import Optional

from examples.proposal_roundtrip.roundtrip import Scope
from experiments.proposal_intake.intake import Source
from scheduling.exploration.__main__ import ROUTE, observe
from scheduling.exploration.candidate import parse
from scheduling.exploration.portfolio_replay import replay as portfolio
from scheduling.quota.planner import natural

from . import evidence, residual


WINDOW_SECONDS = portfolio.END * 60
PATHS = ("separate", "shared", "read", "read_then_shared", "read_then_separate")
OUTCOMES = frozenset({"supported", "refuted", "disputed", "access_refused", "expired", None})
ADMIN_KINDS = frozenset({"status", "permission", "provenance", "open"})
EVIDENCE_KINDS = frozenset({"receipt", "copy", "index", "journal", "source", "read"})
REQUEST_KINDS = ADMIN_KINDS | EVIDENCE_KINDS
RECORD_FIELDS = frozenset({
    "question", "recipient", "scope", "separate", "shared", "sources",
    "outcome", "expires", "requests", "source_kind", "exercise_id", "unattempted",
})
REQUEST_FIELDS = frozenset({
    "kind", "ok", "tokens", "seconds", "token_unit", "time_unit", "repeated", "target",
})
SCOPE_FIELDS = frozenset({
    "operation", "retry_policy", "implementation_revision", "durability_boundary",
})
SOURCE_FIELDS = frozenset({"ref", "project", "revision"})


def _nonempty_str(value, field):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"invalid {field}")
    return value


def _validate_cost(value, unit, comparable_unit, field):
    _nonempty_str(unit, f"{field}_unit")
    if value is None:
        return
    if unit == comparable_unit:
        if not natural(value):
            raise ValueError(f"invalid {field}")
    else:
        if type(value) is bool or not isinstance(value, (int, float)):
            raise ValueError(f"invalid {field}")
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"invalid {field}")


@dataclass(frozen=True)
class RequestLog:
    """One retained request from an isolated reader exercise."""

    kind: str
    ok: Optional[bool]
    tokens: Optional[int] = None
    seconds: Optional[int] = None
    token_unit: str = "tokens"
    time_unit: str = "seconds"
    repeated: bool = False
    target: str = ""

    def __post_init__(self):
        _nonempty_str(self.kind, "kind")
        if self.kind not in REQUEST_KINDS:
            raise ValueError("unsupported request kind")
        if self.ok is not None and type(self.ok) is not bool:
            raise ValueError("invalid ok flag")
        if type(self.repeated) is not bool:
            raise ValueError("invalid repeated flag")
        if not isinstance(self.target, str):
            raise ValueError("invalid target")
        _validate_cost(self.tokens, self.token_unit, "tokens", "tokens")
        _validate_cost(self.seconds, self.time_unit, "seconds", "seconds")


def _failures_explicitly_retried(requests):
    """Every failed request must have a non-empty target cleared by an explicit later retry."""
    for idx, req in enumerate(requests):
        if req.ok is False:
            if not req.target.strip():
                return False
            sig = (req.kind, req.target)
            if not any(
                later.repeated is True
                and (later.kind, later.target) == sig
                and later.ok is True
                for later in requests[idx + 1:]
            ):
                return False
    return True


def _has_verified_evidence(requests):
    """True when evidence retrieval is confirmed ok and all failures were explicitly retried."""
    if not any(req.kind in EVIDENCE_KINDS and req.ok is True for req in requests):
        return False
    if any(req.ok is None for req in requests):
        return False
    return _failures_explicitly_retried(requests)


def _allows_verified_outcome(requests):
    """Allow confirmed evidence or count-only (ok=None) records; reject unretried failures."""
    if not any(req.kind in EVIDENCE_KINDS and req.ok is not False for req in requests):
        return False
    return _failures_explicitly_retried(requests)


@dataclass(frozen=True)
class ObservedRead:
    """Retained per-read observation for one question from an isolated exercise."""

    question: portfolio.Question
    outcome: Optional[str]
    expires: Optional[int]
    requests: tuple[RequestLog, ...]
    source_kind: str = "direct_receipt"
    exercise_id: str = "synthetic"
    unattempted: bool = False

    def __post_init__(self):
        if not isinstance(self.question, portfolio.Question):
            raise ValueError("expected a frozen Question")
        if self.outcome is not None and (
            not isinstance(self.outcome, str) or self.outcome not in OUTCOMES
        ):
            raise ValueError("unexpected outcome")
        if self.expires is not None and not natural(self.expires):
            raise ValueError("invalid expires deadline")
        if not isinstance(self.requests, tuple) or not all(
            isinstance(req, RequestLog) for req in self.requests
        ):
            raise ValueError("invalid requests tuple")
        _nonempty_str(self.source_kind, "source_kind")
        _nonempty_str(self.exercise_id, "exercise_id")
        if type(self.unattempted) is not bool:
            raise ValueError("invalid unattempted flag")
        if self.unattempted:
            if self.requests or self.outcome is not None or self.expires is not None:
                raise ValueError("unattempted observation cannot carry requests or outcome")
        elif self.outcome in evidence.ANSWERS and not _allows_verified_outcome(self.requests):
            raise ValueError("verified answer requires successful evidence retrieval")


@dataclass(frozen=True)
class WithheldObservation:
    """Payload-free marker for an observation rejected on binding mismatch."""

    question: portfolio.Question

    def __post_init__(self):
        if not isinstance(self.question, portfolio.Question):
            raise ValueError("expected a frozen Question")


def _parse_json(text):
    def reject_constant(_token):
        raise ValueError("non-finite JSON constant")

    def reject_duplicates(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError("duplicate JSON field")
            obj[key] = value
        return obj

    return json.loads(text, parse_constant=reject_constant,
                      object_pairs_hook=reject_duplicates)


def _parse_scope(raw):
    if isinstance(raw, Scope):
        return raw
    if not isinstance(raw, dict) or set(raw) != SCOPE_FIELDS:
        raise ValueError("invalid scope binding")
    return Scope(
        _nonempty_str(raw["operation"], "scope.operation"),
        _nonempty_str(raw["retry_policy"], "scope.retry_policy"),
        _nonempty_str(raw["implementation_revision"], "scope.implementation_revision"),
        _nonempty_str(raw["durability_boundary"], "scope.durability_boundary"),
    )


def _parse_sources(raw):
    if not isinstance(raw, (list, tuple)) or not raw:
        raise ValueError("invalid source pins")
    sources = []
    for src in raw:
        if isinstance(src, Source):
            sources.append(src)
        elif isinstance(src, dict) and set(src) == SOURCE_FIELDS:
            sources.append(Source(
                _nonempty_str(src["ref"], "source.ref"),
                _nonempty_str(src["project"], "source.project"),
                _nonempty_str(src["revision"], "source.revision"),
            ))
        else:
            raise ValueError("invalid source pin")
    return tuple(sources)


def import_observations(records, questions, *, grants=(), now=0):
    """Import retained per-read observations from JSON text or dict records.

    Fails closed: ``grants`` defaults to an empty authorization set (passing
    ``grants=None`` raises). Authorization is always checked using only the
    minimal question routing ID before inspecting record contents. Ambiguous
    duplicate routing IDs collapse into one payload-free WithheldObservation
    before payload parsing. Complete question bindings (recipient, scope,
    separate envelope, shared envelope, sources) are verified against the
    authorized question before parsing requests or outcomes; mismatches return
    a payload-free WithheldObservation marker without disclosing unauthorized data.
    """
    if grants is None:
        raise ValueError("grants required")
    if not natural(now):
        raise ValueError("invalid now minute")
    questions_tuple = tuple(questions)
    grants_tuple = tuple(grants)
    indexed, approvals = portfolio._index(questions_tuple, grants_tuple)

    if isinstance(records, str):
        records = _parse_json(records)
    if isinstance(records, dict):
        if "observations" not in records or not isinstance(records["observations"], list):
            raise ValueError("expected observations list")
        records = records["observations"]
    if not isinstance(records, (list, tuple)):
        raise ValueError("expected observation sequence")

    key_counts = Counter()
    for item in records:
        if isinstance(item, (ObservedRead, WithheldObservation)):
            key = _routing_key(item)
            if key in indexed:
                key_counts[key] += 1
        elif isinstance(item, dict):
            raw_key = item.get("question")
            if isinstance(raw_key, str) and raw_key.strip() and raw_key == raw_key.strip():
                if raw_key in indexed:
                    key_counts[raw_key] += 1

    imported = []
    emitted_ambiguous = set()
    for item in records:
        if isinstance(item, WithheldObservation):
            key = _routing_key(item)
            question = indexed.get(key) if key is not None else None
            if question is None:
                continue
            if not evidence._can_read(question, approvals.get(key), now * 60):
                continue
            if key_counts[key] > 1:
                if key not in emitted_ambiguous:
                    imported.append(WithheldObservation(question))
                    emitted_ambiguous.add(key)
                continue
            imported.append(WithheldObservation(question))
            continue

        if isinstance(item, ObservedRead):
            key = _routing_key(item)
            question = indexed.get(key) if key is not None else None
            if question is None:
                continue
            if not evidence._can_read(question, approvals.get(key), now * 60):
                continue
            if key_counts[key] > 1:
                if key not in emitted_ambiguous:
                    imported.append(WithheldObservation(question))
                    emitted_ambiguous.add(key)
                continue
            if item.question != question:
                imported.append(WithheldObservation(question))
                continue
            imported.append(item)
            continue

        if not isinstance(item, dict):
            raise ValueError("expected dict or ObservedRead")
        raw_key = item.get("question")
        if not isinstance(raw_key, str) or not raw_key.strip() or raw_key != raw_key.strip():
            continue
        question = indexed.get(raw_key)
        if question is None:
            continue
        # Gate on dispatcher authorization before reading any other payload fields.
        if not evidence._can_read(question, approvals.get(raw_key), now * 60):
            continue
        # Ambiguous duplicate routing IDs become one payload-free withheld marker before parsing.
        if key_counts[raw_key] > 1:
            if raw_key not in emitted_ambiguous:
                imported.append(WithheldObservation(question))
                emitted_ambiguous.add(raw_key)
            continue

        # Validate complete question bindings before inspecting requests, outcome or extras.
        for binding_field in ("recipient", "scope", "separate", "shared", "sources"):
            if binding_field not in item:
                raise ValueError("missing observation field")
        recipient = _nonempty_str(item["recipient"], "recipient")
        scope = _parse_scope(item["scope"])
        separate = _nonempty_str(item["separate"], "separate")
        shared = _nonempty_str(item["shared"], "shared")
        sources = _parse_sources(item["sources"])
        if (recipient, scope, separate, shared, sources) != (
            question.recipient, question.scope, question.separate, question.shared, question.sources
        ):
            imported.append(WithheldObservation(question))
            continue

        if set(item) - RECORD_FIELDS:
            raise ValueError("unexpected observation fields")
        for required in ("outcome", "expires", "requests"):
            if required not in item:
                raise ValueError("missing observation field")

        raw_requests = item["requests"]
        if not isinstance(raw_requests, (list, tuple)):
            raise ValueError("invalid requests sequence")
        parsed_requests = []
        for req in raw_requests:
            if isinstance(req, RequestLog):
                parsed_requests.append(req)
                continue
            if not isinstance(req, dict):
                raise ValueError("invalid request entry")
            if set(req) - REQUEST_FIELDS:
                raise ValueError("unexpected request fields")
            if "kind" not in req or "ok" not in req:
                raise ValueError("missing request field")
            parsed_requests.append(RequestLog(
                kind=req["kind"],
                ok=req["ok"],
                tokens=req.get("tokens"),
                seconds=req.get("seconds"),
                token_unit=req.get("token_unit", "tokens"),
                time_unit=req.get("time_unit", "seconds"),
                repeated=req.get("repeated", False),
                target=req.get("target", ""),
            ))

        imported.append(ObservedRead(
            question=question,
            outcome=item["outcome"],
            expires=item["expires"],
            requests=tuple(parsed_requests),
            source_kind=item.get("source_kind", "direct_receipt"),
            exercise_id=item.get("exercise_id", "synthetic"),
            unattempted=item.get("unattempted", False),
        ))
    return tuple(imported)


def from_guarded_profile(question, phase_report, *, outcome, expires,
                         source_kind="guarded_reader", exercise_id="guarded_reader"):
    """Adapt a guarded_reader --profile phase without inventing request outcomes.

    Preserves only calls actually present in ``by_purpose``. Because the
    profile counts wire calls without per-call pass/fail status or seconds,
    each call carries ``ok=None``, ``token_unit='calls'``, and ``seconds=None``.
    """
    if not isinstance(phase_report, dict) or not isinstance(phase_report.get("by_purpose"), dict):
        raise ValueError("invalid guarded_reader profile phase")
    requests = []
    for purpose, calls in phase_report["by_purpose"].items():
        if not isinstance(purpose, str) or not isinstance(calls, (list, tuple)):
            raise ValueError("invalid by_purpose entry")
        for call in calls:
            requests.append(RequestLog(
                kind=_nonempty_str(call, "call"),
                ok=None,
                tokens=1,
                seconds=None,
                token_unit="calls",
                time_unit="seconds",
                target="",
            ))
    return ObservedRead(
        question=question,
        outcome=outcome,
        expires=expires,
        requests=tuple(requests),
        source_kind=source_kind,
        exercise_id=exercise_id,
    )


def _summarize_requests(obs):
    """Aggregate request counts and comparable vs unknown costs without converting units."""
    if obs.unattempted:
        return dict(
            requests=0,
            failed_requests=0,
            repeated_requests=0,
            requests_by_kind={},
            tokens=0,
            seconds=0,
            known_seconds_lower_bound=0,
            unknown_reasons=[],
            incomparable_units={},
        )

    reqs = obs.requests
    by_kind = Counter()
    seen_targeted = set()
    seen_admin = set()
    failed = repeated = 0
    unknown_status = False
    for req in reqs:
        by_kind[req.kind] += 1
        if req.ok is None:
            unknown_status = True
        elif not req.ok:
            failed += 1
        # Identify repeated requests via explicit retry flag, matching non-empty
        # target identity, or repeated administrative check within one lookup.
        has_target = bool(req.target.strip())
        if req.repeated:
            repeated += 1
        elif has_target and (req.kind, req.target) in seen_targeted:
            repeated += 1
        elif not has_target and req.kind in ADMIN_KINDS and req.kind in seen_admin:
            repeated += 1
        if has_target:
            seen_targeted.add((req.kind, req.target))
        elif req.kind in ADMIN_KINDS:
            seen_admin.add(req.kind)

    unknown_reasons = []
    incomparable = {"tokens": [], "seconds": []}
    if not reqs:
        unknown_reasons.extend(["missing_tokens", "missing_seconds", "unknown_request_status"])
        tokens = seconds = None
        failed_out = None
    else:
        bad_token_units = sorted({req.token_unit for req in reqs if req.token_unit != "tokens"})
        if bad_token_units:
            incomparable["tokens"] = bad_token_units
            unknown_reasons.append("incomparable_token_unit")
            tokens = None
        elif any(req.tokens is None for req in reqs):
            unknown_reasons.append("missing_tokens")
            tokens = None
        else:
            tokens = sum(req.tokens for req in reqs)

        bad_time_units = sorted({req.time_unit for req in reqs if req.time_unit != "seconds"})
        if bad_time_units:
            incomparable["seconds"] = bad_time_units
            unknown_reasons.append("incomparable_time_unit")
            seconds = None
        elif any(req.seconds is None for req in reqs):
            unknown_reasons.append("missing_seconds")
            seconds = None
        else:
            seconds = sum(req.seconds for req in reqs)

        if unknown_status:
            unknown_reasons.append("unknown_request_status")
            failed_out = None
        else:
            failed_out = failed

    known_seconds_lower_bound = sum(
        req.seconds for req in reqs if req.time_unit == "seconds" and req.seconds is not None
    )

    return dict(
        requests=len(reqs),
        failed_requests=failed_out,
        repeated_requests=repeated,
        requests_by_kind=dict(by_kind),
        tokens=tokens,
        seconds=seconds,
        known_seconds_lower_bound=known_seconds_lower_bound,
        unknown_reasons=unknown_reasons,
        incomparable_units={k: v for k, v in incomparable.items() if v},
    )


def _observed_result(obs, end):
    if obs.outcome == "access_refused":
        return "access_refused"
    if obs.outcome == "expired":
        return "expired"
    if obs.outcome == "disputed":
        return "disputed"
    if obs.outcome not in evidence.ANSWERS or obs.expires is None:
        return "missing"
    if not _has_verified_evidence(obs.requests):
        return "unknown cost"
    return obs.outcome if end < obs.expires else "expired"


def _add_reasons(target, reasons):
    for reason in reasons:
        if reason not in target:
            target.append(reason)


def _routing_key(obs):
    """Extract only the minimal routing question ID without validating payload contents."""
    try:
        data = _parse_json(obs.question.separate)
        req = data.get("request") if isinstance(data, dict) else None
        key = req.get("id") if isinstance(req, dict) else None
        return key if isinstance(key, str) and key.strip() == key and key else None
    except ValueError:
        return None


def _observed_reads(questions, approvals, predicted_reads, observed_reads, arrival, allowance):
    pred_by_key = {}
    pred_present = set()
    for read in predicted_reads:
        key = parse(read.question.separate).identity
        pred_by_key[key] = read if key not in pred_present else None
        pred_present.add(key)

    for obs in observed_reads:
        if not isinstance(obs, (ObservedRead, WithheldObservation)):
            raise ValueError("expected ObservedRead")

    obs_buckets = {}
    for obs in observed_reads:
        key = _routing_key(obs)
        if key is not None:
            obs_buckets.setdefault(key, []).append(obs)

    status = dict.fromkeys(questions, "withheld")
    attempts = []
    tokens_spent = 0
    tokens_unknown = False
    clock_unknown = False
    requests_unknown = False
    failed_unknown = False
    minute = 0
    reserve = evidence.PRIORITY + evidence.REVIEW
    headroom = None if allowance is None else min(evidence.ALLOCATION, allowance - reserve)

    priority_min = None if arrival is None else arrival // 60
    priority_slot = None if arrival is None else priority_min + 1
    priority_admitted = arrival is not None and allowance is not None and allowance >= reserve
    wait = 0 if priority_admitted else None
    priority_minute_protected = 60 if priority_admitted else None
    priority_resolved = False
    unknown_reasons = []
    incomparable_units = {"tokens": set(), "seconds": set()}
    per_question_meta = {}

    for key, question in questions.items():
        if minute == priority_slot:
            minute += 1
        # Never move the established lower bound on simulation time backwards.
        start = minute * 60
        grant = approvals.get(key)

        # Preserve access boundaries before inspecting any observation or prediction.
        if not evidence._can_read(question, grant, start):
            continue

        # Simulation already stopped admitting reads; skip without inspecting observation bindings.
        if tokens_unknown or clock_unknown:
            status[key] = "unknown cost"
            continue

        if minute >= portfolio.END:
            status[key] = "pending"
            continue

        # Require a unique matching declared prediction for admission; never fabricate 0.
        if key in pred_present:
            pred = pred_by_key.get(key)
            if pred is None or pred.question != question:
                continue
        else:
            status[key] = "unknown predicted cost"
            continue

        if allowance is None:
            status[key] = "unknown allowance"
            continue
        if headroom < 0 or tokens_spent > headroom or tokens_spent + pred.tokens > headroom:
            status[key] = "insufficient headroom"
            continue

        matched = obs_buckets.get(key, ())
        # Admission already happened. Only a unique, bound observation can settle its cost.
        if (len(matched) != 1 or isinstance(matched[0], WithheldObservation)
                or matched[0].question != question):
            if matched:
                # Withhold all payload details and credit no requests to this question.
                _add_reasons(unknown_reasons, ["withheld_observation"])
            else:
                status[key] = "missing"
                _add_reasons(unknown_reasons, ["missing_observation"])
                per_question_meta[key] = dict(
                    observed_tokens=None, observed_seconds=None,
                    requests=None, failed_requests=None, repeated_requests=None,
                    requests_by_kind={}, unknown_reasons=["missing_observation"],
                    incomparable_units={},
                )
            tokens_unknown = True
            clock_unknown = True
            requests_unknown = True
            failed_unknown = True
            minute += 1
            if arrival is not None and not priority_resolved:
                if start < (priority_slot + 1) * 60:
                    wait = None
                    priority_minute_protected = None
                else:
                    priority_resolved = True
            continue

        obs = matched[0]
        if obs.unattempted:
            status[key] = "missing"
            per_question_meta[key] = dict(
                observed_tokens=0, observed_seconds=0,
                requests=0, failed_requests=0, repeated_requests=0,
                requests_by_kind={}, unknown_reasons=[], incomparable_units={},
            )
            continue

        summary = _summarize_requests(obs)
        obs_tokens = summary["tokens"]
        obs_seconds = summary["seconds"]
        if obs_tokens is None:
            tokens_unknown = True
        else:
            tokens_spent += obs_tokens
        if summary["failed_requests"] is None:
            failed_unknown = True

        end = None if obs_seconds is None else start + obs_seconds
        min_end = end if end is not None else start + summary["known_seconds_lower_bound"]
        # Completion authorization requires a known completion time verified against the grant.
        completed_authorized = end is not None and evidence._can_read(question, grant, end)

        # Suppress observation-derived string metadata unless completion authorization is verified.
        exported_kinds = dict(summary["requests_by_kind"]) if completed_authorized else {}
        exported_incomparable = (
            {k: list(v) for k, v in summary["incomparable_units"].items()}
            if completed_authorized else {}
        )
        _add_reasons(unknown_reasons, summary["unknown_reasons"])
        if completed_authorized:
            for unit_kind, units in summary["incomparable_units"].items():
                incomparable_units[unit_kind].update(units)

        per_question_meta[key] = dict(
            observed_tokens=obs_tokens,
            observed_seconds=obs_seconds,
            requests=summary["requests"],
            failed_requests=summary["failed_requests"],
            repeated_requests=summary["repeated_requests"],
            requests_by_kind=exported_kinds,
            unknown_reasons=list(summary["unknown_reasons"]),
            incomparable_units=exported_incomparable,
        )

        attempts.append(dict(
            question=key,
            minute=minute,
            start_second=start,
            end_second=end,
            min_end_second=min_end,
            tokens=obs_tokens,
            seconds=obs_seconds,
            requests=summary["requests"],
            failed_requests=summary["failed_requests"],
            repeated_requests=summary["repeated_requests"],
            requests_by_kind=exported_kinds,
            unknown_reasons=list(summary["unknown_reasons"]),
            incomparable_units=exported_incomparable,
        ))

        if obs_seconds is None:
            clock_unknown = True
            # Advance the established lower bound using any known comparable request durations.
            minute = max(minute + 1, (min_end + 59) // 60)
            if arrival is not None and not priority_resolved:
                if start < (priority_slot + 1) * 60 and min_end >= (priority_slot + 1) * 60:
                    # Provably occupies the entire priority minute; exact wait remains unknown.
                    wait = None
                    priority_minute_protected = 0
                    priority_resolved = True
                elif start < (priority_slot + 1) * 60:
                    wait = None
                    priority_minute_protected = None
                else:
                    priority_resolved = True
            # Completion authorization cannot be verified without completion time; suppress outcome.
            status[key] = "withheld"
            continue

        if arrival is not None and start <= arrival < end:
            if tokens_unknown:
                wait = None
                priority_minute_protected = 0 if end >= (priority_slot + 1) * 60 else None
            elif allowance - tokens_spent < reserve:
                wait = None
                priority_minute_protected = 0
            else:
                wait = end - arrival
                if end > priority_slot * 60:
                    priority_minute_protected = max(0, (priority_slot + 1) * 60 - end)
            priority_resolved = True
        elif arrival is not None and not priority_resolved and end <= arrival:
            if tokens_unknown:
                wait = None
                priority_minute_protected = None
                priority_resolved = True
            elif allowance - tokens_spent < reserve:
                wait = None
                priority_minute_protected = 0
                priority_resolved = True
        elif arrival is not None and not priority_resolved and start >= (priority_slot + 1) * 60:
            priority_resolved = True

        if end > WINDOW_SECONDS:
            status[key] = "withheld" if not completed_authorized else "window_exhausted"
            minute = max(minute + 1, (end + 59) // 60)
            continue

        minute = max(minute + 1, (end + 59) // 60) if obs_seconds > 0 else minute + 1
        if completed_authorized:
            status[key] = _observed_result(obs, end)

    # Different cleared views of one shared measurement may disagree. Never choose by order.
    views = {}
    for key, outcome in status.items():
        if outcome in evidence.ANSWERS or outcome == "disputed":
            measurement = parse(questions[key].shared).identity
            views.setdefault(measurement, []).append(key)
    for keys in views.values():
        if len({status[key] for key in keys}) > 1:
            for key in keys:
                status[key] = "disputed"

    total_tokens = None if tokens_unknown else tokens_spent
    total_seconds = None if clock_unknown else sum(a["seconds"] for a in attempts)
    total_requests = None if requests_unknown else sum(a["requests"] for a in attempts)
    total_failed = None if (requests_unknown or failed_unknown) else sum(
        a["failed_requests"] for a in attempts
    )
    total_repeated = None if requests_unknown else sum(a["repeated_requests"] for a in attempts)
    kind_totals = Counter()
    for a in attempts:
        kind_totals.update(a["requests_by_kind"])

    # If a later read breached reserves before priority's minute, priority cannot run.
    if arrival is not None and not priority_resolved and not clock_unknown:
        if tokens_unknown:
            if not attempts or attempts[-1]["end_second"] is None or attempts[-1]["end_second"] <= arrival:
                wait = None
                priority_minute_protected = None
        elif allowance is not None and allowance - tokens_spent < reserve:
            if not attempts or attempts[-1]["end_second"] <= arrival:
                wait = None
                priority_minute_protected = 0

    return dict(
        attempts=attempts,
        tokens=total_tokens,
        seconds=total_seconds,
        priority_wait_seconds=wait,
        priority_minute_protected_seconds=priority_minute_protected,
        requests=total_requests,
        failed_requests=total_failed,
        repeated_requests=total_repeated,
        requests_by_kind=dict(kind_totals),
        unknown_reasons=unknown_reasons,
        incomparable_units={k: sorted(v) for k, v in incomparable_units.items() if v},
        questions=status,
        covered=[k for k, v in status.items() if v in evidence.ANSWERS],
        unresolved=[k for k, v in status.items() if v not in evidence.ANSWERS],
        _per_question=per_question_meta,
    )


def _observed_residual(home, questions, approvals, read, arrival, allowance, *, shared):
    attempts = [dict(a, kind="read") for a in read["attempts"]]
    status = read["questions"].copy()
    if read["tokens"] is None or read["seconds"] is None:
        return dict(
            attempts=attempts,
            tokens=read["tokens"],
            seconds=read["seconds"],
            priority_wait_seconds=read["priority_wait_seconds"],
            priority_minute_protected_seconds=read["priority_minute_protected_seconds"],
            requests=read["requests"],
            failed_requests=read["failed_requests"],
            repeated_requests=read["repeated_requests"],
            requests_by_kind=dict(read["requests_by_kind"]),
            unknown_reasons=list(read["unknown_reasons"]),
            incomparable_units={k: list(v) for k, v in read["incomparable_units"].items()},
            questions=status,
            covered=[k for k, v in status.items() if v in evidence.ANSWERS],
            unresolved=[k for k, v in status.items() if v not in evidence.ANSWERS],
        )

    trial, budget = portfolio._scheduler(home)
    limit = trial.allocations[ROUTE]
    trial.allocations[ROUTE] = replace(
        limit,
        tokens=max(0, limit.tokens - read["tokens"]),
        seconds=max(0, limit.seconds - read["seconds"]),
    )
    balance = None if allowance is None else max(0, allowance - read["tokens"])
    if attempts:
        last = attempts[-1]
        start = max(last["minute"] + 1, (last["end_second"] + 59) // 60)
    else:
        start = 0

    priority = None if arrival is None else arrival // 60
    if start <= portfolio.END:
        groups = residual._groups(questions, approvals, status, start, shared)
    else:
        groups = {}

    wait = read["priority_wait_seconds"] if priority is not None and priority < start else None
    reserve = evidence.PRIORITY + evidence.REVIEW
    if priority is not None and priority < start:
        minute_protected = read["priority_minute_protected_seconds"]
    elif arrival is not None and balance is not None and balance >= reserve:
        minute_protected = 60
    elif arrival is not None and balance is not None:
        minute_protected = 0
    else:
        minute_protected = None

    active = None
    for now in range(start, portfolio.END + 1):
        release = priority is not None and now == priority + 1
        observe(trial, now, short=balance, weekly=balance, priority=release,
                rows=() if balance is None else None)
        if active is not None:
            step = trial.history[-1]
            members = groups[active]
            attempts.append(dict(
                kind="trial",
                questions=members,
                minute=step["minute"],
                start_second=step["minute"] * 60,
                end_second=step["minute"] * 60 + step["seconds"],
                tokens=step["tokens"],
                seconds=step["seconds"],
            ))
            for key in members:
                if portfolio._authorized(questions[key], approvals[key], now):
                    status[key] = step["outcome"]
                else:
                    status[key] = "withheld"
            if step["outcome"] != "checkpoint":
                del groups[active]
            active = None
        if release and wait is None and portfolio._priority(trial):
            wait = now * 60 - arrival
        if now == portfolio.END:
            break

        active = residual._claim(trial, budget, questions, approvals, groups, status)
        if now == priority:
            trial.demand(arrival)
            if portfolio._priority(trial):
                wait = 0

    return dict(
        attempts=attempts,
        tokens=sum(a["tokens"] for a in attempts),
        seconds=sum(a["seconds"] for a in attempts),
        priority_wait_seconds=wait,
        priority_minute_protected_seconds=minute_protected,
        requests=read["requests"],
        failed_requests=read["failed_requests"],
        repeated_requests=read["repeated_requests"],
        requests_by_kind=dict(read["requests_by_kind"]),
        unknown_reasons=list(read["unknown_reasons"]),
        incomparable_units={k: list(v) for k, v in read["incomparable_units"].items()},
        questions=status,
        covered=[k for k, v in status.items() if v in evidence.ANSWERS],
        unresolved=[k for k, v in status.items() if v not in evidence.ANSWERS],
    )


def _priority_capacity(path, allowance, arrival):
    reserve = evidence.REVIEW + evidence.PRIORITY
    tokens = path["tokens"]
    seconds = path["seconds"]
    if allowance is None or tokens is None:
        remaining = review_prot = priority_prot = shortfall = None
    else:
        remaining = allowance - tokens
        review_prot = min(evidence.REVIEW, max(0, remaining))
        priority_prot = min(evidence.PRIORITY, max(0, remaining - evidence.REVIEW))
        shortfall = max(0, reserve - remaining)

    if seconds is None:
        min_ends = [
            a["min_end_second"] for a in path["attempts"]
            if a.get("min_end_second") is not None
        ]
        max_min_end = max(min_ends) if min_ends else 0
        if max_min_end > WINDOW_SECONDS:
            overran = True
            rem_window = 0
        elif max_min_end == WINDOW_SECONDS:
            overran = None
            rem_window = 0
        else:
            overran = None
            rem_window = None
    else:
        ends = []
        for a in path["attempts"]:
            if "end_second" in a and a["end_second"] is not None:
                ends.append(a["end_second"])
            else:
                ends.append(a["minute"] * 60 + a["seconds"])
        last_end = max(ends) if ends else 0
        overran = last_end > WINDOW_SECONDS
        rem_window = max(0, WINDOW_SECONDS - last_end)

    minute_prot = path.get("priority_minute_protected_seconds")
    if minute_prot is None and arrival is not None and allowance is not None and tokens is not None:
        if remaining >= reserve and path["priority_wait_seconds"] is not None:
            minute_prot = 60
        elif remaining < reserve:
            minute_prot = 0

    return dict(
        allowance_tokens=allowance,
        priority_reserve_tokens=evidence.PRIORITY,
        review_reserve_tokens=evidence.REVIEW,
        remaining_allowance_tokens=remaining,
        priority_tokens_protected=priority_prot,
        review_tokens_protected=review_prot,
        reserve_shortfall_tokens=shortfall,
        priority_minute_protected_seconds=minute_prot,
        remaining_window_seconds=rem_window,
        overran_window=overran,
    )


def _rank_paths(paths, allowance, arrival, *, names=PATHS, conflict_paths=()):
    comparable = []
    unranked = []
    conflicts = set(conflict_paths)
    for name in names:
        path = paths[name]
        cap = _priority_capacity(path, allowance, arrival)
        reasons = list(path.get("unknown_reasons", []))
        if allowance is None and "unknown_allowance" not in reasons:
            reasons.append("unknown_allowance")
        if name in conflicts and "answer_conflict" not in reasons:
            reasons.append("answer_conflict")
        if (path["tokens"] is None or path["seconds"] is None
                or cap["reserve_shortfall_tokens"] is None or name in conflicts):
            unranked.append(dict(
                path=name,
                covered_count=len(path["covered"]),
                unknown_reasons=reasons,
            ))
            continue
        shortfall = cap["reserve_shortfall_tokens"]
        wait = path["priority_wait_seconds"]
        wait_key = (1, 0) if (arrival is not None and wait is None) else (0, wait or 0)
        key = (-len(path["covered"]), shortfall, path["tokens"], path["seconds"], wait_key)
        comparable.append((key, name, path))

    comparable.sort(key=lambda item: (item[0], PATHS.index(item[1])))
    ranked = []
    prev_key = None
    rank = 0
    for idx, (key, name, path) in enumerate(comparable, 1):
        if key != prev_key:
            rank = idx
            prev_key = key
        ranked.append(dict(
            rank=rank,
            path=name,
            covered_count=len(path["covered"]),
            tokens=path["tokens"],
            seconds=path["seconds"],
            priority_wait_seconds=path["priority_wait_seconds"],
        ))
    return ranked, unranked


def _recommended(ranked, full_coverage):
    if not full_coverage:
        return None
    full = set(full_coverage)
    eligible = [row for row in ranked if row["path"] in full]
    if not eligible:
        return None
    best_rank = eligible[0]["rank"]
    return [row["path"] for row in eligible if row["rank"] == best_rank]


def _path_summary(path, *, is_observed):
    attempts = path["attempts"]
    if any("kind" in a for a in attempts):
        read_attempts = sum(1 for a in attempts if a["kind"] == "read")
        trial_attempts = sum(1 for a in attempts if a["kind"] == "trial")
    else:
        read_attempts = len(attempts) if path.get("_is_read_only") else 0
        trial_attempts = 0 if path.get("_is_read_only") else len(attempts)
    base = dict(
        tokens=path["tokens"],
        seconds=path["seconds"],
        priority_wait_seconds=path["priority_wait_seconds"],
        covered_count=len(path["covered"]),
        unresolved_count=len(path["unresolved"]),
        unresolved=list(path["unresolved"]),
        read_attempts=read_attempts,
        trial_attempts=trial_attempts,
    )
    if is_observed:
        base.update(
            requests=path.get("requests", 0),
            failed_requests=path.get("failed_requests", 0),
            repeated_requests=path.get("repeated_requests", 0),
            requests_by_kind=dict(path.get("requests_by_kind", {})),
            unknown_reasons=list(path.get("unknown_reasons", [])),
            incomparable_units={k: list(v) for k, v in path.get("incomparable_units", {}).items()},
        )
    return base


def _delta(observed_val, predicted_val):
    if observed_val is None or predicted_val is None:
        return None
    return observed_val - predicted_val


def compare(questions, grants, predicted_reads, observed_reads, *, arrival=None, allowance=14):
    """Compare predicted #466 plans against imported per-read observations."""
    questions = tuple(questions)
    grants = tuple(grants)
    predicted_reads = tuple(predicted_reads)
    observed_reads = tuple(observed_reads)

    # Preserve the original #466 plan completely intact.
    predicted = residual.compare(questions, grants, predicted_reads,
                                 arrival=arrival, allowance=allowance)
    indexed, approvals = portfolio._index(questions, grants)

    obs_read = _observed_reads(indexed, approvals, predicted_reads, observed_reads,
                               arrival, allowance)
    per_question_meta = obs_read.pop("_per_question")

    obs_paths = {}
    for name in ("separate", "shared"):
        base = predicted["paths"][name]
        obs_paths[name] = dict(
            base,
            attempts=[dict(a, kind="trial", start_second=a["minute"] * 60,
                           end_second=a["minute"] * 60 + a["seconds"])
                      for a in base["attempts"]],
            requests=0,
            failed_requests=0,
            repeated_requests=0,
            requests_by_kind={},
            unknown_reasons=[],
            incomparable_units={},
        )
    obs_paths["read"] = obs_read
    for name in ("shared", "separate"):
        with TemporaryDirectory() as home:
            obs_paths["read_then_" + name] = _observed_residual(
                home, indexed, approvals, obs_read, arrival, allowance, shared=name == "shared",
            )

    if obs_read["tokens"] is None or allowance is None:
        remaining_after_reads = None
    else:
        free = allowance - evidence.REVIEW - evidence.PRIORITY - obs_read["tokens"]
        remaining_after_reads = max(0, min(evidence.ALLOCATION - obs_read["tokens"], free))

    obs_full_coverage = [
        name for name in PATHS
        if indexed and not obs_paths[name]["unresolved"]
    ]
    observed = dict(
        simulated=True,
        realized_savings=None,
        paths=obs_paths,
        exploration_tokens_after_reads=remaining_after_reads,
        full_coverage=obs_full_coverage,
    )

    per_path = {}
    for name in PATHS:
        pred_path = dict(predicted["paths"][name], _is_read_only=(name == "read"))
        obs_path = dict(obs_paths[name], _is_read_only=(name == "read"))
        pred_sum = _path_summary(pred_path, is_observed=False)
        obs_sum = _path_summary(obs_path, is_observed=True)
        per_path[name] = dict(
            predicted=pred_sum,
            observed=obs_sum,
            delta=dict(
                tokens=_delta(obs_sum["tokens"], pred_sum["tokens"]),
                seconds=_delta(obs_sum["seconds"], pred_sum["seconds"]),
                priority_wait_seconds=_delta(
                    obs_sum["priority_wait_seconds"], pred_sum["priority_wait_seconds"]
                ),
                covered_count=obs_sum["covered_count"] - pred_sum["covered_count"],
            ),
            priority_capacity=_priority_capacity(obs_path, allowance, arrival),
        )

    pred_read_attempts = {a["question"]: a for a in predicted["paths"]["read"]["attempts"]}
    obs_read_attempts = {a["question"]: a for a in obs_read["attempts"]}
    per_question = {}
    for key in indexed:
        pred_a = pred_read_attempts.get(key)
        obs_a = obs_read_attempts.get(key)
        meta = per_question_meta.get(key)
        obs_tok = meta["observed_tokens"] if meta is not None else (obs_a["tokens"] if obs_a else None)
        obs_sec = meta["observed_seconds"] if meta is not None else (obs_a["seconds"] if obs_a else None)
        per_question[key] = dict(
            predicted_status=predicted["paths"]["read"]["questions"][key],
            observed_status=obs_read["questions"][key],
            predicted_tokens=pred_a["tokens"] if pred_a else None,
            observed_tokens=obs_tok,
            predicted_seconds=pred_a["seconds"] if pred_a else None,
            observed_seconds=obs_sec,
            requests=meta["requests"] if meta is not None else 0,
            failed_requests=meta["failed_requests"] if meta is not None else 0,
            repeated_requests=meta["repeated_requests"] if meta is not None else 0,
            requests_by_kind=dict(meta["requests_by_kind"]) if meta is not None else {},
            unknown_reasons=list(meta["unknown_reasons"]) if meta is not None else [],
            incomparable_units={k: list(v) for k, v in meta["incomparable_units"].items()} if meta is not None else {},
        )

    answer_eq_per_path = {}
    conflict_paths = set()
    for name in PATHS:
        obs_q = obs_paths[name]["questions"]
        pred_q = predicted["paths"][name]["questions"]
        conflicts_pred = [
            key for key in indexed
            if obs_q[key] in evidence.ANSWERS and pred_q[key] in evidence.ANSWERS
            and obs_q[key] != pred_q[key]
        ]
        conflicts_trials = [
            key for key in indexed
            if obs_q[key] in evidence.ANSWERS and any(
                obs_paths[trial]["questions"][key] in evidence.ANSWERS
                and obs_paths[trial]["questions"][key] != obs_q[key]
                for trial in ("shared", "separate")
            )
        ]
        if conflicts_pred or conflicts_trials:
            conflict_paths.add(name)
        answer_eq_per_path[name] = dict(
            matches_predicted_questions=obs_q == pred_q,
            conflicts_vs_predicted=conflicts_pred,
            conflicts_vs_trials=conflicts_trials,
        )
    answer_equivalence = dict(
        per_path=answer_eq_per_path,
        has_conflicts=bool(conflict_paths),
    )

    pred_ranked, pred_unranked = _rank_paths(predicted["paths"], allowance, arrival)
    obs_ranked, obs_unranked = _rank_paths(obs_paths, allowance, arrival,
                                           conflict_paths=conflict_paths)
    pred_rank_map = {row["path"]: row["rank"] for row in pred_ranked}
    obs_rank_map = {row["path"]: row["rank"] for row in obs_ranked}
    pred_rec = None if pred_unranked else _recommended(pred_ranked, predicted["full_coverage"])

    comparable_names = [
        name for name in PATHS if name in pred_rank_map and name in obs_rank_map
    ]
    sub_pred, _ = _rank_paths(predicted["paths"], allowance, arrival, names=comparable_names)
    sub_obs, _ = _rank_paths(obs_paths, allowance, arrival, names=comparable_names,
                             conflict_paths=conflict_paths)
    sub_pred_map = {row["path"]: row["rank"] for row in sub_pred}
    sub_obs_map = {row["path"]: row["rank"] for row in sub_obs}
    comparable_subset = dict(
        paths=comparable_names,
        predicted=sub_pred,
        observed=sub_obs,
        shifts={
            name: dict(
                predicted_rank=sub_pred_map[name],
                observed_rank=sub_obs_map[name],
                shift=sub_obs_map[name] - sub_pred_map[name],
            )
            for name in comparable_names
        },
    )

    if pred_unranked or obs_unranked:
        ranking_status = "unknown"
        obs_rec = None
        ranking_changed = None
        recommended_changed = None
        rank_shifts = {
            name: dict(predicted_rank=pred_rank_map.get(name), observed_rank=None, shift=None)
            for name in PATHS
        }
    else:
        ranking_status = "complete"
        obs_rec = _recommended(obs_ranked, obs_full_coverage)
        ranking_changed = pred_rank_map != obs_rank_map
        recommended_changed = pred_rec != obs_rec
        rank_shifts = {
            name: dict(
                predicted_rank=pred_rank_map[name],
                observed_rank=obs_rank_map[name],
                shift=obs_rank_map[name] - pred_rank_map[name],
            )
            for name in PATHS
        }

    return dict(
        simulated=True,
        realized_savings=None,
        predicted=predicted,
        observed=observed,
        comparison=dict(
            per_path=per_path,
            per_question=per_question,
            answer_equivalence=answer_equivalence,
            ranking=dict(
                predicted=pred_ranked,
                observed=obs_ranked,
                unranked_observed=obs_unranked,
                comparable_subset=comparable_subset,
                status=ranking_status,
                predicted_recommended=pred_rec,
                observed_recommended=obs_rec,
                ranking_changed=ranking_changed,
                recommended_changed=recommended_changed,
                rank_shifts=rank_shifts,
            ),
            unresolved={name: list(obs_paths[name]["unresolved"]) for name in PATHS},
        ),
    )


def synthetic_exercises():
    """Return synthetic retained JSON exports with complete question bindings."""
    from scheduling.exploration.portfolio_replay.__main__ import PORTFOLIO

    by_key = {parse(q.separate).identity: q for q in PORTFOLIO}

    def record(question, recipient, source_kind, outcome, expires, requests):
        q = by_key[question]
        return dict(
            question=question,
            recipient=recipient,
            scope=asdict(q.scope),
            separate=q.separate,
            shared=q.shared,
            sources=[asdict(src) for src in q.sources],
            source_kind=source_kind,
            outcome=outcome,
            expires=expires,
            requests=requests,
        )

    direct = [
        record("edit", "editor", "direct_receipt", "refuted", 360, [
            dict(kind="status", ok=True, tokens=0, seconds=5),
            dict(kind="receipt", ok=True, tokens=1, seconds=5),
        ]),
        record("review", "reviewer", "direct_receipt", "refuted", 360, [
            dict(kind="status", ok=True, tokens=0, seconds=5),
            dict(kind="receipt", ok=True, tokens=0, seconds=5),
        ]),
        record("audit", "auditor", "direct_receipt", "refuted", 360, [
            dict(kind="status", ok=True, tokens=0, seconds=5),
            dict(kind="receipt", ok=True, tokens=1, seconds=5),
        ]),
    ]
    copy_extra = [
        record("edit", "editor", "direct_receipt", "refuted", 360, [
            dict(kind="status", ok=True, tokens=0, seconds=5),
            dict(kind="receipt", ok=True, tokens=1, seconds=10),
        ]),
        record("review", "reviewer", "copy_extra_reads", "refuted", 360, [
            dict(kind="status", ok=True, tokens=1, seconds=10),
            dict(kind="permission", ok=True, tokens=1, seconds=10),
            dict(kind="copy", ok=False, tokens=1, seconds=20, target="copy-a"),
            dict(kind="copy", ok=True, tokens=1, seconds=20, repeated=True, target="copy-a"),
            dict(kind="provenance", ok=True, tokens=1, seconds=15, target="source-a"),
            dict(kind="status", ok=True, tokens=0, seconds=10),
        ]),
        record("audit", "auditor", "copy_extra_reads", "refuted", 360, [
            dict(kind="status", ok=True, tokens=1, seconds=10),
            dict(kind="permission", ok=True, tokens=1, seconds=10),
            dict(kind="provenance", ok=True, tokens=1, seconds=15, target="source-a"),
            dict(kind="copy", ok=True, tokens=2, seconds=20, target="copy-b"),
            dict(kind="status", ok=True, tokens=0, seconds=10),
        ]),
    ]
    refusal = [
        record("edit", "editor", "direct_receipt", "refuted", 360, [
            dict(kind="status", ok=True, tokens=0, seconds=5),
            dict(kind="receipt", ok=True, tokens=1, seconds=10),
        ]),
        record("review", "reviewer", "direct_receipt", "refuted", 360, [
            dict(kind="status", ok=True, tokens=0, seconds=5),
            dict(kind="receipt", ok=True, tokens=0, seconds=10),
        ]),
        record("audit", "auditor", "access_refused", "access_refused", None, [
            dict(kind="status", ok=True, tokens=1, seconds=10),
            dict(kind="permission", ok=False, tokens=1, seconds=10, target="vault-audit"),
            dict(kind="permission", ok=False, tokens=1, seconds=10, repeated=True,
                 target="vault-audit"),
        ]),
    ]
    expired = [
        record("edit", "editor", "expired_result", "refuted", 20, [
            dict(kind="status", ok=True, tokens=0, seconds=10),
            dict(kind="provenance", ok=True, tokens=1, seconds=10),
            dict(kind="receipt", ok=True, tokens=0, seconds=5),
        ]),
        record("review", "reviewer", "expired_result", "refuted", 80, [
            dict(kind="status", ok=True, tokens=0, seconds=10),
            dict(kind="provenance", ok=True, tokens=1, seconds=10),
            dict(kind="receipt", ok=True, tokens=0, seconds=5),
        ]),
        record("audit", "auditor", "expired_result", "expired", None, [
            dict(kind="status", ok=True, tokens=1, seconds=10),
            dict(kind="receipt", ok=True, tokens=0, seconds=10),
        ]),
    ]
    unknown_units = [
        record("edit", "editor", "incomparable_units", "refuted", 360, [
            dict(kind="status", ok=True, tokens=1, seconds=None, token_unit="calls"),
            dict(kind="receipt", ok=True, tokens=1, seconds=None, token_unit="calls"),
        ]),
        record("review", "reviewer", "incomparable_units", "refuted", 360, [
            dict(kind="status", ok=True, tokens=1, seconds=None, token_unit="calls"),
            dict(kind="receipt", ok=True, tokens=1, seconds=None, token_unit="calls"),
        ]),
        record("audit", "auditor", "incomparable_units", "refuted", 360, [
            dict(kind="status", ok=True, tokens=1, seconds=None, token_unit="calls"),
            dict(kind="receipt", ok=True, tokens=1, seconds=None, token_unit="calls"),
        ]),
    ]
    return {
        "direct_receipt": json.dumps(dict(observations=direct)),
        "copy_extra_reads": json.dumps(dict(observations=copy_extra)),
        "access_refusal": json.dumps(dict(observations=refusal)),
        "expired_result": json.dumps(dict(observations=expired)),
        "unknown_units": json.dumps(dict(observations=unknown_units)),
    }


def replay():
    from scheduling.exploration.portfolio_replay.__main__ import GRANTS, PORTFOLIO

    predicted = tuple(
        evidence.Read(g.question, cost, 10, "refuted", 360)
        for g, cost in zip(GRANTS, (1, 0, 1))
    )
    exercises = synthetic_exercises()
    return {
        name: compare(
            PORTFOLIO, GRANTS, predicted,
            import_observations(payload, PORTFOLIO, grants=GRANTS),
            arrival=75, allowance=14,
        )
        for name, payload in exercises.items()
    }


if __name__ == "__main__":
    print(json.dumps(replay(), indent=2))
