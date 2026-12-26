"""Local, attempt-weighted memory incidents among successful jobs."""
import re
from collections import Counter, defaultdict

from integrations.exograph.audit_export import check_project, opaque
from integrations.exograph.audit_export.export import deliveries, rows
from integrations.exograph.preflight import Status
from metrics.handoff_audit.inputs import fields, key, require
from metrics.memory.report import is_count

RUNTIME = (
    "worker", "endpoint", "expected_release", "local_executable", "server_version",
    "expected_scope_id", "scope_id", "last_successful_lookup", "receipt_age_seconds",
    "lookup", "delivered", "state",
)
STATES = ("disabled", "unknown", "incompatible", "stale", "reachable_unverified", "current")
FAILURES = {
    "credentials": "credential_failure", "denied": "access_denied",
    "timeout": "transport_failure", "unavailable": "transport_failure",
    "other_failure": "other_failure",
}


def boundary(*, project, client, issue, attempt, at, enabled, runtime, cached, failure=None):
    """Bind a runtime_status worker row to one launcher boundary."""
    check_project(project)
    row = dict(project=project, client=client, issue=opaque(project, issue),
               attempt=opaque(project, attempt), at=at, enabled=enabled,
               runtime=runtime, cached=cached, failure=failure)
    validate_boundary(row)
    return row


def job(*, passed, **observation):
    """Bind a runtime_status worker row to an independently inventoried job."""
    require(type(passed) is bool)
    return dict(boundary(**observation), passed=passed)


def validate_boundary(row):
    fields(row, ("project", "client", "issue", "attempt", "at", "enabled",
                 "runtime", "cached", "failure"))
    check_project(row["project"])
    require(isinstance(row["client"], str) and re.fullmatch(r"c[0-9]{1,9}", row["client"]))
    for name in ("issue", "attempt"):
        require(isinstance(row[name], str) and re.fullmatch(r"[0-9a-f]{64}", row[name]))
    require(is_count(row["at"]))
    for name in ("enabled", "cached"):
        require(type(row[name]) is bool)
    require(row["failure"] is None or (isinstance(row["failure"], str) and row["failure"] in FAILURES))
    r = row["runtime"]
    if r is None:
        return
    fields(r, RUNTIME)
    require(r["state"] in STATES and type(r["delivered"]) is bool)
    require(r["lookup"] is None or r["lookup"] in tuple(s.value for s in Status))
    for name in ("worker", "endpoint", "expected_scope_id", "scope_id"):
        require(r[name] is None or (is_count(r[name]) and r[name] > 0))
    for name in ("last_successful_lookup", "receipt_age_seconds"):
        require(r[name] is None or (is_count(r[name]) and r[name] <= row["at"]))
    for name in ("expected_release", "server_version", "local_executable"):
        value = r[name]
        require(value is None or (isinstance(value, str) and
                re.fullmatch(r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2}", value)))


def classify(row, delivery):
    r = row["runtime"]
    if not row["enabled"] or (r and (r["state"] == "disabled" or r["lookup"] == "disabled")):
        return "opted_out"
    if row["cached"]:
        return "stale_cache"
    if row["failure"]:
        return FAILURES[row["failure"]]
    if not r:
        return "absent_telemetry"
    lookup = r["lookup"]
    if lookup in FAILURES:
        return FAILURES[lookup]
    if r["state"] == "incompatible":
        return "incompatible"
    if r["state"] == "stale":
        return "stale_runtime"
    if lookup in ("stale", "degraded"):
        return "partial_lookup"
    # Only a latest, authenticated lookup in the expected scope can prove
    # an observed empty result or support a recovery.
    age = r["receipt_age_seconds"]
    if (r["state"] == "unknown" or age is None or not r["expected_scope_id"]
            or r["expected_scope_id"] != r["scope_id"] or not r["server_version"]
            or r["server_version"] != r["expected_release"]
            or r["last_successful_lookup"] != row["at"] - age):
        return "absent_telemetry"
    if lookup == "no_hits" and not r["delivered"] and delivery in ("missing", "negative"):
        return "no_relevant_match"
    if lookup == "ok":
        if delivery in ("negative", "partial"):
            return "delivery_failure"
        if r["state"] == "current" and r["delivered"] and delivery == "positive":
            return "fresh"
    return "absent_telemetry"


def validate(row):
    require(isinstance(row, dict) and type(row.get("passed")) is bool)
    validate_boundary({k: v for k, v in row.items() if k != "passed"})


def inventory(path, project):
    require(path is not None)
    jobs = {}
    for row in rows(path, "jobs", project):
        row["project"] = project
        validate(row)
        require(jobs.setdefault(key(row), row) == row)
    return jobs


def audit_results(path, project, jobs):
    # Use the exporter's validation and per-item retry/conflict semantics.
    records = rows(path, "receipts", project)
    receipts = deliveries(records, 2**53 - 1, [])
    for receipt in records:
        attempt = key(receipt)
        require(attempt in jobs and jobs[attempt]["at"] // 60 == receipt["minute"])
    items = defaultdict(set)
    for receipt in receipts.values():
        items[key(receipt)].add(receipt["delivered"])
    return {attempt: "partial" if len(values) > 1 else "positive" if True in values else "negative"
            for attempt, values in items.items()}


def check_settings(project, minimum, failure_pct, missing_pct):
    check_project(project)
    require(is_count(minimum) and minimum > 0)
    for limit in (failure_pct, missing_pct):
        require(is_count(limit) and 1 <= limit <= 100)


def breaches(failures, observed, missing, minimum, failure_pct, missing_pct):
    causes = []
    eligible = observed + missing
    if observed >= minimum and 100 * failures >= failure_pct * observed:
        causes.append("failures")
    if eligible >= minimum and 100 * missing >= missing_pct * eligible:
        causes.append("missing")
    return causes


def report(*, project, jobs, receipts=None, minimum=3, failure_pct=50, missing_pct=50):
    """Replay one complete, frozen project history. No state or notifications."""
    check_settings(project, minimum, failure_pct, missing_pct)
    attempts = inventory(jobs, project)
    audit = audit_results(receipts, project, attempts)
    buckets = defaultdict(list)
    for attempt, row in attempts.items():
        buckets[row["at"] // 3600, row["client"]].append((row, audit.get(attempt, "missing")))

    active = {}
    timeline = []
    for (hour, client), batch in sorted(buckets.items()):
        counts, delivery = Counter(), Counter()
        for row, result in batch:
            if not row["passed"]:
                continue
            outcome = classify(row, result)
            counts[outcome] += 1
            if outcome != "opted_out":
                delivery[result] += 1

        eligible = sum(delivery.values())
        missing = counts["absent_telemetry"]
        observed = eligible - missing
        failures = observed - counts["fresh"] - counts["no_relevant_match"]
        causes = breaches(failures, observed, missing, minimum, failure_pct, missing_pct)
        event = None
        if causes and client not in active:
            active[client] = hour
            event = "warning"
        since = active.get(client)
        if since is not None and counts["fresh"] >= minimum and not failures and not missing:
            event = "recovery"
            del active[client]
        timeline.append(dict(hour=hour, client=client, jobs=len(batch), passed=sum(counts.values()),
                             eligible=eligible, observed=observed, failures=failures,
                             outcomes=dict(counts), audit=dict(delivery), breaches=causes,
                             event=event, incident_start=since))
    return dict(project=project, minimum=minimum, failure_pct=failure_pct,
                missing_pct=missing_pct, timeline=timeline, open_since=active)
