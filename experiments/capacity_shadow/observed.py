"""Compare predicted #466 evidence-reuse savings with observed per-read costs."""
from collections import Counter
from dataclasses import dataclass, replace
import json
import math
from tempfile import TemporaryDirectory
from typing import Optional

from experiments.proposal_intake.intake import Source
from scheduling.exploration.__main__ import ROUTE, observe
from scheduling.exploration.candidate import parse
from scheduling.exploration.portfolio_replay import replay as portfolio
from scheduling.quota.planner import natural

from . import evidence, residual


WINDOW_SECONDS = portfolio.END * 60
PATHS = ("separate", "shared", "read", "read_then_shared", "read_then_separate")
OUTCOMES = frozenset({"supported", "refuted", "disputed", "access_refused", "expired", None})
RECORD_FIELDS = frozenset({
    "question", "recipient", "outcome", "expires", "requests",
    "source_kind", "exercise_id", "sources",
})
REQUEST_FIELDS = frozenset({
    "kind", "ok", "tokens", "seconds", "token_unit", "time_unit", "repeated", "target",
})


def _nonempty_str(value, field):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"expected non-empty trimmed string for {field}")
    return value


def _validate_cost(value, unit, comparable_unit, field):
    _nonempty_str(unit, f"{field}_unit")
    if value is None:
        return
    if unit == comparable_unit:
        if not natural(value):
            raise ValueError(f"expected whole nonnegative {comparable_unit} or None for {field}")
    else:
        if type(value) is bool or not isinstance(value, (int, float)):
            raise ValueError(f"expected numeric cost or None for {field}")
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"expected finite nonnegative cost for {field}")


@dataclass(frozen=True)
class RequestLog:
    """One retained request from an isolated reader exercise."""

    kind: str
    ok: bool
    tokens: Optional[int] = None
    seconds: Optional[int] = None
    token_unit: str = "tokens"
    time_unit: str = "seconds"
    repeated: bool = False
    target: str = ""

    def __post_init__(self):
        _nonempty_str(self.kind, "kind")
        if type(self.ok) is not bool:
            raise ValueError("expected bool for ok")
        if type(self.repeated) is not bool:
            raise ValueError("expected bool for repeated")
        if not isinstance(self.target, str):
            raise ValueError("expected string for target")
        _validate_cost(self.tokens, self.token_unit, "tokens", "tokens")
        _validate_cost(self.seconds, self.time_unit, "seconds", "seconds")


@dataclass(frozen=True)
class ObservedRead:
    """Retained per-read observation for one question from an isolated exercise."""

    question: portfolio.Question
    outcome: Optional[str]
    expires: Optional[int]
    requests: tuple[RequestLog, ...]
    source_kind: str = "direct_receipt"
    exercise_id: str = "synthetic"

    def __post_init__(self):
        if not isinstance(self.question, portfolio.Question):
            raise ValueError("expected a frozen Question")
        if self.outcome not in OUTCOMES:
            raise ValueError(f"unexpected outcome: {self.outcome!r}")
        if self.expires is not None and not natural(self.expires):
            raise ValueError("expected an exclusive deadline in seconds or None")
        if not isinstance(self.requests, tuple) or not all(
            isinstance(req, RequestLog) for req in self.requests
        ):
            raise ValueError("expected a tuple of RequestLog entries")
        _nonempty_str(self.source_kind, "source_kind")
        _nonempty_str(self.exercise_id, "exercise_id")
        if self.outcome in evidence.ANSWERS and not any(req.ok for req in self.requests):
            raise ValueError("verified answer requires at least one successful request")


def _parse_json(text):
    def reject(token):
        raise ValueError(f"non-finite JSON constant: {token}")

    return json.loads(text, parse_constant=reject)


def import_observations(records, questions):
    """Import retained per-read observations from JSON text or dict records."""
    indexed, _ = portfolio._index(tuple(questions), ())
    if isinstance(records, str):
        records = _parse_json(records)
    if isinstance(records, dict):
        if "observations" not in records or not isinstance(records["observations"], list):
            raise ValueError("expected an 'observations' list in payload")
        records = records["observations"]
    if not isinstance(records, (list, tuple)):
        raise ValueError("expected a sequence of observation records")

    imported = []
    for item in records:
        if isinstance(item, ObservedRead):
            imported.append(item)
            continue
        if not isinstance(item, dict):
            raise ValueError("expected dict or ObservedRead")
        unknown = set(item) - RECORD_FIELDS
        if unknown:
            raise ValueError(f"unexpected observation fields: {sorted(unknown)}")
        for required in ("question", "recipient", "outcome", "expires", "requests"):
            if required not in item:
                raise ValueError(f"missing observation field: {required}")
        key = _nonempty_str(item["question"], "question")
        recipient = _nonempty_str(item["recipient"], "recipient")
        raw_requests = item["requests"]
        if not isinstance(raw_requests, (list, tuple)):
            raise ValueError("expected requests sequence")
        parsed_requests = []
        for req in raw_requests:
            if isinstance(req, RequestLog):
                parsed_requests.append(req)
                continue
            if not isinstance(req, dict):
                raise ValueError("expected dict or RequestLog")
            bad = set(req) - REQUEST_FIELDS
            if bad:
                raise ValueError(f"unexpected request fields: {sorted(bad)}")
            if "kind" not in req or "ok" not in req:
                raise ValueError("request requires kind and ok")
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

        question = indexed.get(key)
        if question is None:
            continue
        bound = question
        if recipient != question.recipient:
            bound = replace(bound, recipient=recipient)
        if "sources" in item:
            raw_sources = item["sources"]
            if not isinstance(raw_sources, (list, tuple)):
                raise ValueError("expected sources sequence")
            sources = []
            for src in raw_sources:
                if isinstance(src, Source):
                    sources.append(src)
                elif isinstance(src, dict) and set(src) == {"ref", "project", "revision"}:
                    sources.append(Source(src["ref"], src["project"], src["revision"]))
                else:
                    raise ValueError("invalid source pin")
            bound = replace(bound, sources=tuple(sources))

        imported.append(ObservedRead(
            question=bound,
            outcome=item["outcome"],
            expires=item["expires"],
            requests=tuple(parsed_requests),
            source_kind=item.get("source_kind", "direct_receipt"),
            exercise_id=item.get("exercise_id", "synthetic"),
        ))
    return tuple(imported)


def from_guarded_profile(question, phase_report, *, outcome, expires,
                         source_kind="guarded_reader", exercise_id="guarded_reader"):
    """Adapt a guarded_reader --profile phase into an ObservedRead with explicit call units."""
    if not isinstance(phase_report, dict) or not isinstance(phase_report.get("by_purpose"), dict):
        raise ValueError("expected a guarded_reader profile phase with by_purpose")
    requests = []
    expected_steps = {
        "screen": ("status", "index", "status"),
        "evidence": ("status", "journal", "source"),
        "release": ("status", "index", "status"),
    }
    by_purpose = phase_report["by_purpose"]
    purposes = list(by_purpose.items())
    for idx, (purpose, calls) in enumerate(purposes):
        if not isinstance(purpose, str) or not isinstance(calls, (list, tuple)):
            raise ValueError("invalid by_purpose entry")
        is_last = idx == len(purposes) - 1
        if not calls:
            requests.append(RequestLog(
                kind="open", ok=False, tokens=1, seconds=None,
                token_unit="calls", time_unit="seconds", target=purpose,
            ))
            continue
        complete = tuple(calls) == expected_steps.get(purpose)
        for pos, call in enumerate(calls):
            failed = is_last and pos == len(calls) - 1 and outcome not in evidence.ANSWERS and (
                not complete or purpose in expected_steps
            )
            requests.append(RequestLog(
                kind=_nonempty_str(call, "call"),
                ok=not failed,
                tokens=1,
                seconds=None,
                token_unit="calls",
                time_unit="seconds",
                target=call,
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
    reqs = obs.requests
    by_kind = Counter()
    seen = set()
    failed = repeated = 0
    for req in reqs:
        by_kind[req.kind] += 1
        if not req.ok:
            failed += 1
        signature = (req.kind, req.target)
        if req.repeated or signature in seen:
            repeated += 1
        seen.add(signature)

    unknown_reasons = []
    incomparable = {"tokens": [], "seconds": []}
    if not reqs:
        unknown_reasons.extend(["missing_tokens", "missing_seconds"])
        tokens = seconds = None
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

    return dict(
        requests=len(reqs),
        failed_requests=failed,
        repeated_requests=repeated,
        requests_by_kind=dict(by_kind),
        tokens=tokens,
        seconds=seconds,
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
    return obs.outcome if end < obs.expires else "expired"


def _observed_reads(questions, approvals, predicted_reads, observed_reads, arrival, allowance):
    pred_by_key = {}
    for read in predicted_reads:
        key = parse(read.question.separate).identity
        pred_by_key[key] = read if key not in pred_by_key else None

    obs_by_key = {}
    obs_present = set()
    for obs in observed_reads:
        if not isinstance(obs, ObservedRead):
            raise ValueError("expected ObservedRead")
        key = parse(obs.question.separate).identity
        obs_by_key[key] = obs if key not in obs_present else None
        obs_present.add(key)

    status = dict.fromkeys(questions, "withheld")
    attempts = []
    tokens_spent = 0
    tokens_unknown = False
    clock_unknown = False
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
        if not clock_unknown and priority_slot is not None and minute == priority_slot:
            minute += 1
        start = 0 if clock_unknown else minute * 60
        grant = approvals.get(key)

        # Preserve access boundaries before inspecting any observation record.
        if not evidence._can_read(question, grant, start):
            continue

        if key not in obs_present:
            status[key] = "missing"
            continue

        obs = obs_by_key.get(key)
        if obs is None or obs.question != question:
            # Ambiguous duplicate or mismatched recipient/source pin stays withheld.
            continue

        if tokens_unknown or clock_unknown:
            status[key] = "unknown cost"
            continue
        if minute >= portfolio.END:
            status[key] = "pending"
            continue
        if allowance is None:
            status[key] = "unknown allowance"
            continue

        pred = pred_by_key.get(key)
        admission_cost = pred.tokens if (pred is not None and pred.question == question) else 0
        if headroom < 0 or tokens_spent > headroom or tokens_spent + admission_cost > headroom:
            status[key] = "insufficient headroom"
            continue

        summary = _summarize_requests(obs)
        per_question_meta[key] = summary
        obs_tokens = summary["tokens"]
        obs_seconds = summary["seconds"]
        for reason in summary["unknown_reasons"]:
            if reason not in unknown_reasons:
                unknown_reasons.append(reason)
        for unit_kind, units in summary["incomparable_units"].items():
            incomparable_units[unit_kind].update(units)

        if obs_tokens is None:
            tokens_unknown = True
        else:
            tokens_spent += obs_tokens

        end = None if obs_seconds is None else start + obs_seconds
        attempts.append(dict(
            question=key,
            minute=minute,
            start_second=start,
            end_second=end,
            tokens=obs_tokens,
            seconds=obs_seconds,
            requests=summary["requests"],
            failed_requests=summary["failed_requests"],
            repeated_requests=summary["repeated_requests"],
            requests_by_kind=summary["requests_by_kind"],
            unknown_reasons=summary["unknown_reasons"],
            incomparable_units=summary["incomparable_units"],
        ))

        if obs_seconds is None:
            clock_unknown = True
            if arrival is not None and not priority_resolved:
                if start < (priority_slot + 1) * 60:
                    wait = None
                    priority_minute_protected = None
                else:
                    priority_resolved = True
            if obs.outcome in ("access_refused", "expired", "disputed"):
                status[key] = obs.outcome
            elif obs.outcome is None:
                status[key] = "missing"
            else:
                # Unknown completion time cannot verify cutoff, expiry or grant at finish.
                status[key] = "unknown cost"
            continue

        if arrival is not None and start <= arrival < end:
            if tokens_unknown:
                wait = None
                priority_minute_protected = None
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
            status[key] = "window_exhausted"
            minute = max(minute + 1, (end + 59) // 60)
            continue

        minute = max(minute + 1, (end + 59) // 60) if obs_seconds > 0 else minute + 1
        if evidence._can_read(question, grant, end):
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
    total_requests = sum(a["requests"] for a in attempts)
    total_failed = sum(a["failed_requests"] for a in attempts)
    total_repeated = sum(a["repeated_requests"] for a in attempts)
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
        rem_window = overran = None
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


def _rank_paths(paths, allowance, arrival):
    comparable = []
    unranked = []
    for name in PATHS:
        path = paths[name]
        if path["tokens"] is None or path["seconds"] is None:
            unranked.append(dict(
                path=name,
                covered_count=len(path["covered"]),
                unknown_reasons=list(path.get("unknown_reasons", [])),
            ))
            continue
        cap = _priority_capacity(path, allowance, arrival)
        shortfall = cap["reserve_shortfall_tokens"] or 0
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
        per_question[key] = dict(
            predicted_status=predicted["paths"]["read"]["questions"][key],
            observed_status=obs_read["questions"][key],
            predicted_tokens=pred_a["tokens"] if pred_a else None,
            observed_tokens=obs_a["tokens"] if obs_a else None,
            predicted_seconds=pred_a["seconds"] if pred_a else None,
            observed_seconds=obs_a["seconds"] if obs_a else None,
            requests=meta["requests"] if meta else 0,
            failed_requests=meta["failed_requests"] if meta else 0,
            repeated_requests=meta["repeated_requests"] if meta else 0,
            requests_by_kind=dict(meta["requests_by_kind"]) if meta else {},
            unknown_reasons=list(meta["unknown_reasons"]) if meta else [],
            incomparable_units={k: list(v) for k, v in meta["incomparable_units"].items()} if meta else {},
        )

    pred_ranked, _ = _rank_paths(predicted["paths"], allowance, arrival)
    obs_ranked, obs_unranked = _rank_paths(obs_paths, allowance, arrival)
    pred_rank_map = {row["path"]: row["rank"] for row in pred_ranked}
    obs_rank_map = {row["path"]: row["rank"] for row in obs_ranked}
    pred_rec = _recommended(pred_ranked, predicted["full_coverage"])
    if obs_unranked:
        ranking_status = "unknown"
        obs_rec = None
        ranking_changed = None
        recommended_changed = None
    else:
        ranking_status = "complete"
        obs_rec = _recommended(obs_ranked, obs_full_coverage)
        ranking_changed = pred_rank_map != obs_rank_map
        recommended_changed = pred_rec != obs_rec

    rank_shifts = {
        name: dict(
            predicted_rank=pred_rank_map[name],
            observed_rank=obs_rank_map.get(name),
            shift=(obs_rank_map[name] - pred_rank_map[name]) if name in obs_rank_map else None,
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
            ranking=dict(
                predicted=pred_ranked,
                observed=obs_ranked,
                unranked_observed=obs_unranked,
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
    """Return synthetic retained JSON exports for the verification scenarios."""
    direct = [
        dict(question="edit", recipient="editor", source_kind="direct_receipt",
             outcome="refuted", expires=360, requests=[
                 dict(kind="status", ok=True, tokens=0, seconds=5),
                 dict(kind="receipt", ok=True, tokens=1, seconds=5),
             ]),
        dict(question="review", recipient="reviewer", source_kind="direct_receipt",
             outcome="refuted", expires=360, requests=[
                 dict(kind="status", ok=True, tokens=0, seconds=5),
                 dict(kind="receipt", ok=True, tokens=0, seconds=5),
             ]),
        dict(question="audit", recipient="auditor", source_kind="direct_receipt",
             outcome="refuted", expires=360, requests=[
                 dict(kind="status", ok=True, tokens=0, seconds=5),
                 dict(kind="receipt", ok=True, tokens=1, seconds=5),
             ]),
    ]
    copy_extra = [
        dict(question="edit", recipient="editor", source_kind="direct_receipt",
             outcome="refuted", expires=360, requests=[
                 dict(kind="status", ok=True, tokens=0, seconds=5),
                 dict(kind="receipt", ok=True, tokens=1, seconds=10),
             ]),
        dict(question="review", recipient="reviewer", source_kind="copy_extra_reads",
             outcome="refuted", expires=360, requests=[
                 dict(kind="status", ok=True, tokens=1, seconds=10),
                 dict(kind="permission", ok=True, tokens=1, seconds=10),
                 dict(kind="copy", ok=False, tokens=1, seconds=20, target="copy-a"),
                 dict(kind="copy", ok=True, tokens=1, seconds=20, repeated=True, target="copy-a"),
                 dict(kind="provenance", ok=True, tokens=1, seconds=15, target="source-a"),
                 dict(kind="status", ok=True, tokens=0, seconds=10),
             ]),
        dict(question="audit", recipient="auditor", source_kind="copy_extra_reads",
             outcome="refuted", expires=360, requests=[
                 dict(kind="status", ok=True, tokens=1, seconds=10),
                 dict(kind="permission", ok=True, tokens=1, seconds=10),
                 dict(kind="provenance", ok=True, tokens=1, seconds=15, target="source-a"),
                 dict(kind="copy", ok=True, tokens=2, seconds=20, target="copy-b"),
                 dict(kind="status", ok=True, tokens=0, seconds=10),
             ]),
    ]
    refusal = [
        dict(question="edit", recipient="editor", source_kind="direct_receipt",
             outcome="refuted", expires=360, requests=[
                 dict(kind="status", ok=True, tokens=0, seconds=5),
                 dict(kind="receipt", ok=True, tokens=1, seconds=10),
             ]),
        dict(question="review", recipient="reviewer", source_kind="direct_receipt",
             outcome="refuted", expires=360, requests=[
                 dict(kind="status", ok=True, tokens=0, seconds=5),
                 dict(kind="receipt", ok=True, tokens=0, seconds=10),
             ]),
        dict(question="audit", recipient="auditor", source_kind="access_refused",
             outcome="access_refused", expires=None, requests=[
                 dict(kind="status", ok=True, tokens=1, seconds=10),
                 dict(kind="permission", ok=False, tokens=1, seconds=10, target="vault-audit"),
                 dict(kind="permission", ok=False, tokens=1, seconds=10, repeated=True,
                      target="vault-audit"),
             ]),
    ]
    expired = [
        dict(question="edit", recipient="editor", source_kind="expired_result",
             outcome="refuted", expires=20, requests=[
                 dict(kind="status", ok=True, tokens=0, seconds=10),
                 dict(kind="provenance", ok=True, tokens=1, seconds=10),
                 dict(kind="receipt", ok=True, tokens=0, seconds=5),
             ]),
        dict(question="review", recipient="reviewer", source_kind="expired_result",
             outcome="refuted", expires=80, requests=[
                 dict(kind="status", ok=True, tokens=0, seconds=10),
                 dict(kind="provenance", ok=True, tokens=1, seconds=10),
                 dict(kind="receipt", ok=True, tokens=0, seconds=5),
             ]),
        dict(question="audit", recipient="auditor", source_kind="expired_result",
             outcome="expired", expires=None, requests=[
                 dict(kind="status", ok=True, tokens=1, seconds=10),
                 dict(kind="receipt", ok=True, tokens=0, seconds=10),
             ]),
    ]
    unknown_units = [
        dict(question="edit", recipient="editor", source_kind="incomparable_units",
             outcome="refuted", expires=360, requests=[
                 dict(kind="status", ok=True, tokens=1, seconds=None, token_unit="calls"),
                 dict(kind="receipt", ok=True, tokens=1, seconds=None, token_unit="calls"),
             ]),
        dict(question="review", recipient="reviewer", source_kind="incomparable_units",
             outcome="refuted", expires=360, requests=[
                 dict(kind="status", ok=True, tokens=1, seconds=None, token_unit="calls"),
                 dict(kind="receipt", ok=True, tokens=1, seconds=None, token_unit="calls"),
             ]),
        dict(question="audit", recipient="auditor", source_kind="incomparable_units",
             outcome="refuted", expires=360, requests=[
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
            import_observations(payload, PORTFOLIO),
            arrival=75, allowance=14,
        )
        for name, payload in exercises.items()
    }


if __name__ == "__main__":
    print(json.dumps(replay(), indent=2))
