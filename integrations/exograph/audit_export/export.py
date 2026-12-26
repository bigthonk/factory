"""Assemble a single-project snapshot for the existing handoff audit."""
import re
from pathlib import Path

from metrics.handoff_audit import audit, inputs
from metrics.handoff_audit.inputs import require
from metrics.memory import report as memory
from metrics.scorecard import scorecard

from . import check_project, opaque

FIXTURE = Path(__file__).resolve().parents[1] / "reconciliation" / "fixtures" / "report"
# After schema validation these are enums and a decimal amount. Every other
# string, including names in lists and action checks, is a join identifier.
LITERALS = {"kind", "memory", "task", "size", "risk", "status", "basis", "usd"}


class SourceError(ValueError):
    """A diagnostic containing only fixed source names and line numbers."""


def anonymize(project, value):
    if isinstance(value, dict):
        return {k: v if k in LITERALS else anonymize(project, v) for k, v in value.items()}
    if isinstance(value, list):
        return [anonymize(project, item) for item in value]
    return opaque(project, value) if isinstance(value, str) else value


def rows(path, label, project, fixture=False):
    if path is None:
        return []
    try:
        records = memory.load(path, label)
    except memory.InputError:
        raise SourceError(f"Missing, unreadable or malformed {label} source.") from None
    result = []
    for number, row in records:
        if not isinstance(row, dict) or (not fixture and row.pop("project", None) != project):
            raise SourceError(f"Missing or mismatched project in {label} line {number}.")
        result.append(row)
    return result


def snapshot(records, label, validate, project, cutoff):
    # stream validates even late rows, deduplicates IDs and keeps ties stable.
    ordered = inputs.stream({label: records}, label, validate, cutoff)
    return [anonymize(project, records[n - 1]) for n, _ in ordered]


def deliveries(records, cutoff, events):
    """Receipts already contain opaque names. Keep the first capture of a retry."""
    indexed = [(i, {k: v for k, v in row.items() if k != "captured"})
               for i, row in enumerate(events)]
    completion = {issue: position for issue, (position, _, _) in inputs.first_acceptances(indexed)}
    starts = {inputs.key(row): i for i, row in indexed
              if row["kind"] == "started" and "attempt" in row}
    stops = {inputs.key(row): row["minute"] for _, row in indexed
             if row["kind"] == "stopped" and "attempt" in row}
    result = {}
    for row in records:
        inputs.fields(row, ("issue", "attempt", "writer", "evidence", "minute",
                            "captured", "delivered"))
        for field in ("issue", "attempt", "writer", "evidence"):
            require(isinstance(row[field], str) and re.fullmatch("[0-9a-f]{64}", row[field]))
        require(type(row["delivered"]) is bool and memory.is_count(row["minute"])
                and memory.is_count(row["captured"]) and row["captured"] >= row["minute"])
        if row["captured"] > cutoff:
            continue
        attempt = inputs.key(row)
        start = starts.get(attempt)
        minute = row["minute"]
        require(minute <= stops.get(attempt, minute))
        if start is not None:
            require(events[start]["minute"] <= minute)
            # A repair can start in the same minute as the first acceptance.
            # Only clip attempts already underway when that acceptance completed.
            end = completion.get(row["issue"])
            if end is not None and start <= end and minute > events[end]["minute"]:
                continue
        key = row["issue"], row["attempt"], row["evidence"]
        previous = result.get(key)
        if previous:
            require(previous["writer"] == row["writer"]
                    and previous["delivered"] == row["delivered"])
            if (previous["captured"], previous["minute"]) <= (row["captured"], row["minute"]):
                continue
        result[key] = row
    return result


def join(observations, receipts):
    """Fold the boundary observation into the one final assessment per handoff."""
    assessments = {}
    for row in observations:
        require("delivered" not in row)
        key = row["issue"], row["attempt"], row.get("evidence")
        require(key not in assessments)
        if "actions" in row:
            require(len({a["id"] for a in row["actions"]}) == len(row["actions"]))
        assessments[key] = row
    for i, (key, receipt) in enumerate(receipts.items(), 1):
        if key not in assessments:
            assessments[key] = dict(receipt, kind="handoff", id=f"receipt-{i}")
            continue
        row = assessments[key]
        require(row["writer"] == receipt["writer"])
        row["delivered"] = receipt["delivered"]
        row["captured"] = max(row.get("captured", row["minute"]), receipt["captured"])
        row["minute"] = max(row["minute"], receipt["minute"])
    return list(assessments.values())


def assemble(*, project, start, end, as_of, job=None, memory_log=None,
             observations=None, receipts=None, fixture=False):
    check_project(project)
    require(all(map(memory.is_count, (start, end, as_of))) and start < end <= as_of)
    if fixture:
        require(project == "p0" and job is None and memory_log is None)
        job, memory_log = FIXTURE / "job.jsonl", FIXTURE / "memory.jsonl"
    else:
        require(project != "p0")
    events = snapshot(rows(job, "job", project, fixture), "events", scorecard.validate, project, as_of)
    if not events:
        raise SourceError("Missing job history through cutoff.")
    mem = snapshot(rows(memory_log, "memory", project, fixture), "memory", memory.validate,
                   project, as_of)
    facts = snapshot(rows(observations, "observations", project), "audit", inputs.validate,
                     project, as_of)
    delivered = deliveries(rows(receipts, "receipts", project), as_of, events)
    bundle = dict(events=events, memory=mem, audit=join(facts, delivered))
    report = audit.build(bundle, start, end, as_of)
    sources = dict(job=len(events), memory=len(mem), observations=len(facts), receipts=len(delivered))
    return {project: bundle}, dict(sources=sources, missing_sources=[k for k, v in sources.items() if not v],
                                   window=report["window"], audit=audit.aggregate(report))
