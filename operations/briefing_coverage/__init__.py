"""Passive, full-history briefing coverage for authorized launcher snapshots."""
import hashlib
import json
import re
from dataclasses import dataclass

from integrations.exograph import delivery_receipts, runtime_status


def _require(condition):
    if not condition:
        raise ValueError("invalid coverage snapshot")


def _seconds(value):
    return type(value) is int and 0 <= value < 2**53


def _project(value):
    _require(type(value) is str and re.fullmatch(r"p[0-9]{1,9}", value))


@dataclass(frozen=True, repr=False)
class Scope:
    """Private launcher binding. Use a distinct alias for each access boundary."""

    project: str
    repository: str
    vault: str

    def __post_init__(self):
        _project(self.project)
        _require(all(type(v) is str and v.strip() for v in (self.repository, self.vault)))

    def poll(self, target, receipt):
        """Project one actual refresh, independent of any worker receipt."""
        _require((target.repository, target.vault) == (self.repository, self.vault))
        at = receipt.at
        row = runtime_status.report([target], [receipt], now=at, max_age=0)["workers"][0]
        result = row["lookup"] if row["last_successful_lookup"] == at else "unknown"
        return dict(project=self.project, at=at, result=result)

    def _boundary(self, issue, attempt, at):
        _require(_seconds(at) and all(type(v) is str and v.strip() for v in (issue, attempt)))
        fields = [self.project, self.repository, self.vault, issue, attempt]
        key = hashlib.sha256(json.dumps(fields).encode("ascii")).hexdigest()
        return dict(project=self.project, key=key, at=at)

    def start(self, issue, attempt, at, *, eligible):
        """Independent inventory, including disabled and undecidable starts."""
        _require(eligible is None or type(eligible) is bool)
        return dict(self._boundary(issue, attempt, at), eligible=eligible)

    def delivery(self, issue, attempt, at, *, selected, received_digest, origin, max_age):
        """Project #162 at trusted ingress before dropping its private metadata."""
        boundary = self._boundary(issue, attempt, at)
        entry = delivery_receipts.worker_entry(
            self.repository, self.vault, issue, attempt, received_digest=received_digest,
            origin=origin, now=at)
        result = delivery_receipts.report(selected, entry, max_age=max_age)
        return dict(boundary, state=result["state"])

    def omitted(self, issue, attempt, at):
        """Only for independently verified delivery without a brief."""
        return dict(self._boundary(issue, attempt, at), state="omitted")


def _fields(row, names):
    _require(type(row) is dict and row.keys() == set(names.split()))


def _index(rows, project, now, field):
    result = {}
    for row in rows or ():
        _fields(row, "project key at " + field)
        key = row["key"]
        _require(row["project"] == project and _seconds(row["at"]) and row["at"] <= now)
        _require(type(key) is str and re.fullmatch("[0-9a-f]{64}", key))
        value = row[field]
        if field == "eligible":
            _require(value is None or type(value) is bool)
        else:
            _require(value in ("confirmed", "stale", "changed", "missing", "omitted"))
        _require(key not in result or result[key] == row)
        result[key] = row
    return result


def _gap_seconds(gaps, now):
    """Union of inclusive outage intervals, including overlapping restart exports."""
    if gaps is None:
        return None
    for pair in gaps:
        _require(type(pair) is list and len(pair) == 2 and all(map(_seconds, pair)))
        _require(pair[0] <= pair[1] <= now)
    total, end = 0, -1
    for first, last in sorted(gaps):
        total += max(0, last - max(end, first - 1))
        end = max(end, last)
    return total


def _summary(project, feeds, now):
    _project(project)
    _fields(feeds, "polls starts deliveries gaps")
    _require(all(rows is None or type(rows) is list for rows in feeds.values()))
    gaps = _gap_seconds(feeds["gaps"], now)
    starts = _index(feeds["starts"], project, now, "eligible")
    deliveries = _index(feeds["deliveries"], project, now, "state")
    for key in starts.keys() & deliveries.keys():
        _require(starts[key]["at"] == deliveries[key]["at"])

    polls = feeds["polls"] or []
    for row in polls:
        _fields(row, "project at result")
        _require(row["project"] == project and _seconds(row["at"]) and row["at"] <= now)
        _require(row["result"] in ("ok", "no_hits", "unknown"))

    def latest(rows, field, values):
        return max((row["at"] for row in rows if row[field] in values), default=None)

    eligible = [row for row in starts.values() if row["eligible"] is True]
    unknown = sum(row["eligible"] is None for row in starts.values())
    unmatched = len(deliveries.keys() - starts.keys())
    if feeds["starts"] is None:
        eligibility = "unknown"
    elif gaps != 0 or unknown or unmatched:
        eligibility = "partial"
    else:
        eligibility = "known" if eligible else "idle"

    # A gap can hide starts. It cannot erase a witnessed start or prove a miss.
    counts = dict(confirmed=0, stale=0, changed=0, omitted=0, missing=0)
    misses = []
    for start in eligible:
        receipt = deliveries.get(start["key"])
        state = receipt["state"] if receipt else "missing"
        counts[state] += 1
        if state in ("stale", "changed", "omitted"):
            misses.append(start["at"])

    last_miss = max(misses, default=None)
    prior_poll = during_gap = None
    if last_miss is not None:
        prior_poll = latest((p for p in polls if p["at"] < last_miss),
                            "result", ("ok", "no_hits"))
        if gaps is not None:
            during_gap = any(first <= last_miss <= last for first, last in feeds["gaps"])

    return dict(
        last_successful_poll=latest(polls, "result", ("ok", "no_hits")),
        last_empty_poll=latest(polls, "result", ("no_hits",)),
        last_delivery=latest(deliveries.values(), "state", ("confirmed", "stale")),
        last_fresh_delivery=latest(deliveries.values(), "state", ("confirmed",)),
        last_eligible_miss=last_miss, poll_before_last_miss=prior_poll,
        last_miss_in_gap=during_gap,
        missing_feeds=sorted(name for name, rows in feeds.items() if rows is None),
        gap_seconds=gaps, eligibility=eligibility, unmatched_receipts=unmatched,
        starts=None if feeds["starts"] is None else dict(
            eligible=len(eligible), ineligible=len(starts) - len(eligible) - unknown,
            unknown=unknown, observed=len(eligible) - counts["missing"],
            misses=len(misses), outcomes=counts),
    )


def report(snapshot):
    """Recompute one snapshot per scope. No persistent counters or inferred starts."""
    _fields(snapshot, "now projects")
    now, projects = snapshot["now"], snapshot["projects"]
    _require(_seconds(now) and type(projects) is dict and projects)
    return {name: _summary(name, feeds, now) for name, feeds in projects.items()}
