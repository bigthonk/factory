"""Bounded, independent stage summaries for one frozen project history."""
from collections import Counter, defaultdict

from integrations.exograph.audit_export.export import rows
from metrics.handoff_audit.inputs import fields, key, require
from metrics.memory.report import is_count
from providers.contract import FALLBACK_CAUSES, STATUSES

from . import (audit_results, boundary, breaches, check_settings, classify,
               inventory, validate_boundary)


def launch(*, preflight, **observation):
    """Export a launch even when the assignment never completes."""
    row = boundary(**observation)
    check_launch(row, preflight)
    return dict(row, preflight=preflight)


def check_launch(row, preflight):
    require(preflight in ("reached", "not_reached", "unknown"))
    if preflight == "not_reached":
        require(row["runtime"] is None and not row["cached"] and row["failure"] is None)


def read_launches(path, project, attempts):
    launches = {}
    for row in rows(path, "launches", project):
        row["project"] = project
        preflight = row.pop("preflight", None)
        validate_boundary(row)
        check_launch(row, preflight)
        attempt = key(row)
        previous = attempts.setdefault(attempt, row)
        require(row == {k: v for k, v in previous.items() if k != "passed"})
        require(launches.setdefault(attempt, preflight) == preflight)
    return launches


def read_providers(path, project, attempts):
    outcomes = {}
    for row in rows(path, "providers", project):
        fields(row, ("issue", "attempt", "client", "at", "status"))
        require(isinstance(row["issue"], str) and isinstance(row["attempt"], str))
        attempt = key(row)
        require(attempt in attempts and row["client"] == attempts[attempt]["client"])
        require(is_count(row["at"]) and row["at"] >= attempts[attempt]["at"])
        require(row["status"] in STATUSES)
        require(outcomes.setdefault(attempt, row) == row)
    return outcomes


def reader_health(counts, minimum, failure_pct, missing_pct):
    missing = counts["absent_telemetry"]
    observed = sum(counts.values()) - missing - counts["opted_out"] - counts["not_reached"]
    failed = observed - counts["fresh"] - counts["no_relevant_match"]
    warning = breaches(failed, observed, missing, minimum, failure_pct, missing_pct)
    return failed, missing, warning


def health(stage, counts, green, minimum, failure_pct, missing_pct):
    if stage == "reader":
        # Extra evidence can reveal an outage, but cannot mask a breach
        # on passing jobs or substitute for their verified recovery.
        failed, unknown, warning = reader_health(counts, minimum, failure_pct, missing_pct)
        warning = warning or reader_health(green, minimum, failure_pct, missing_pct)[2]
        healthy = green["fresh"] >= minimum and not failed and not unknown
    else:
        if stage == "launch":
            failed, good = counts["not_reached"], counts["reached"]
        else:
            failed = sum(counts[s] for s in FALLBACK_CAUSES)
            good = counts["succeeded"]
        unknown = counts["unknown"]
        observed = failed + good
        warning = observed >= minimum and 100 * failed >= failure_pct * observed
        healthy = good >= minimum and good == sum(counts.values()) - counts["opted_out"]
    return failed, unknown, warning, healthy


def summarize(stage, hours, passed, minimum, failure_pct, missing_pct):
    """Track each client's alerts, then report project-wide transitions by hour."""
    totals = Counter()
    active = {}
    warnings = failures = unknowns = 0
    first_failure = first_unknown = first_warning = first_recovery = None
    for hour, clients in sorted(hours.items()):
        was_open = bool(active)
        for client, counts in clients.items():
            totals.update(counts)
            failed, unknown, warning, healthy = health(
                stage, counts, passed.get((hour, client), Counter()), minimum, failure_pct, missing_pct)
            failures += failed
            unknowns += unknown
            if failed and first_failure is None:
                first_failure = hour
            if unknown and first_unknown is None:
                first_unknown = hour
            if warning and client not in active:
                active[client] = hour
                warnings += 1
                if first_warning is None:
                    first_warning = hour
            if healthy:
                active.pop(client, None)
        if was_open and not active and first_recovery is None:
            first_recovery = hour
    return dict(outcomes=dict(totals), failures=failures, unknowns=unknowns,
                first_failure_hour=first_failure, first_unknown_hour=first_unknown,
                warnings=warnings, first_warning_hour=first_warning,
                first_recovery_hour=first_recovery, open_clients=len(active),
                open_since_hour=min(active.values(), default=None))


def summary(*, project, jobs, receipts=None, launches=None, providers=None,
            minimum=3, failure_pct=50, missing_pct=50):
    """Join by attempt, never by proximity. Do not expose individual observations."""
    check_settings(project, minimum, failure_pct, missing_pct)
    attempts = inventory(jobs, project)
    completed = len(attempts)
    starts = read_launches(launches, project, attempts)
    outcomes = read_providers(providers, project, attempts)
    audit = audit_results(receipts, project, attempts)
    stages = {name: defaultdict(lambda: defaultdict(Counter))
              for name in ("launch", "reader", "provider")}
    passed = defaultdict(Counter)
    on_failure = Counter()
    after_fresh = 0
    delivery = Counter()
    for attempt, row in attempts.items():
        client, hour = row["client"], row["at"] // 3600
        start = starts.get(attempt, "unknown")
        result = audit.get(attempt, "missing")
        read = classify(row, result)
        if start == "not_reached":
            require(attempt not in audit)
            if read != "opted_out":
                read = "not_reached"
        if read == "opted_out":
            start = "opted_out"
        elif read != "not_reached":
            delivery[result] += 1
        stages["launch"][hour][client][start] += 1
        stages["reader"][hour][client][read] += 1
        if row.get("passed"):
            passed[hour, client][read] += 1
        provider = outcomes.get(attempt)
        status = "unknown"
        if provider:
            status = provider["status"]
            hour = provider["at"] // 3600
            if status in FALLBACK_CAUSES:
                on_failure[read] += 1
                if read == "fresh" and provider["at"] > row["at"]:
                    after_fresh += 1
        stages["provider"][hour][client][status] += 1

    green = Counter()
    for counts in passed.values():
        green.update(counts)
    return dict(project=project, minimum=minimum, failure_pct=failure_pct, missing_pct=missing_pct,
                sources=dict(launches=launches is not None, providers=providers is not None,
                             receipts=receipts is not None),
                completed=completed, without_job=len(attempts) - completed, audit=dict(delivery),
                reader_on_passed=dict(green), reader_on_provider_failure=dict(on_failure),
                provider_failures_after_fresh=after_fresh,
                stages={name: summarize(name, hours, passed, minimum, failure_pct, missing_pct)
                        for name, hours in stages.items()})
