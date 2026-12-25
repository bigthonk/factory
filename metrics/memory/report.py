"""Report whether recorded evidence was reused between workers, from synthetic events. No external actions."""
import argparse
import json
import sys
from collections import Counter
from pathlib import Path

from metrics.scorecard import scorecard
from metrics.scorecard.scorecard import is_name, median, show, table

FIXTURES = Path(__file__).with_name("fixtures")
SCHEMA = "memory-report/0-draft"
STAGES = ("available", "retrieved", "read", "cited", "verified")
ARMS = ("on", "off")
COHORT = {
    "task": ("fix", "feature", "refactor", "test", "docs", "other"),
    "size": ("small", "medium", "large"),
    "risk": ("low", "medium", "high"),
}
# Statuses the preflight reports, and whether each may, must or cannot carry evidence.
LOOKUPS = {"ok": "must", "stale": "must", "degraded": "may", "no_hits": "cannot",
           "timeout": "cannot", "denied": "cannot", "unavailable": "cannot"}
DEGRADED = ("degraded", "timeout", "denied", "unavailable")
# Fields each kind needs besides id, issue, minute, kind and attempt.
FIELDS = {
    "assigned": ("worker", "memory", "model") + tuple(COHORT),
    "wrote": ("record", "evidence"),
    "available": ("evidence",),
    "lookup": ("status", "evidence", "ms", "tokens"),
    "read": ("evidence",),
    "cited": ("evidence",),
    "verified": ("evidence", "by"),
    "failures": ("failures",),
    "usage": ("tokens",),
}
MEMORY_ONLY = ("available", "lookup", "read", "cited", "verified")


class InputError(ValueError):
    """A problem described by line and field. It never repeats a value from the input."""


def unique_fields(pairs):
    row = dict(pairs)
    if len(row) != len(pairs):
        raise InputError("repeated field")
    return row


def load(path, label):
    """Return (line number, record) pairs."""
    rows = []
    try:
        with open(path, encoding="utf-8") as stream:
            for number, line in enumerate(stream, 1):
                if line.strip():
                    try:
                        rows.append((number, json.loads(line, object_pairs_hook=unique_fields)))
                    except (ValueError, RecursionError):
                        raise InputError("%s line %d: not one JSON object with distinct fields"
                                         % (label, number)) from None
    except OSError:
        raise InputError(label + ": cannot read the file") from None
    except UnicodeDecodeError:
        raise InputError(label + ": not UTF-8") from None
    return rows


def is_count(value):
    return type(value) is int and 0 <= value < 2**53


def validate(event):
    if not isinstance(event, dict):
        raise InputError("expected a JSON object")
    kind = event.get("kind")
    if not isinstance(kind, str) or kind not in FIELDS:
        raise InputError("unexpected kind")
    if set(event) != {"id", "issue", "minute", "kind", "attempt"}.union(FIELDS[kind]):
        raise InputError("unexpected or missing fields for " + kind)
    for field in ("id", "issue", "attempt", "worker", "model", "record", "by"):
        if field in event and not is_name(event[field]):
            raise InputError("expected a plain string " + field)
    if not is_count(event["minute"]):
        raise InputError("expected a nonnegative integer minute")
    if kind == "wrote":
        if not is_name(event["evidence"]):
            raise InputError("expected a plain string evidence")
    else:
        for field in ("evidence", "failures"):
            if field in event and not (isinstance(event[field], list) and all(map(is_name, event[field]))):
                raise InputError("expected a list of plain strings in " + field)
    if kind == "assigned":
        for field, allowed in dict(COHORT, memory=ARMS).items():
            if event[field] not in allowed:
                raise InputError("unexpected " + field)
    if kind == "usage" and not is_count(event["tokens"]):
        raise InputError("expected a nonnegative integer tokens")
    if kind == "lookup":
        for field in ("ms", "tokens"):
            if event[field] is not None and not is_count(event[field]):
                raise InputError("expected a nonnegative integer or null " + field)
        if not isinstance(event["status"], str) or event["status"] not in LOOKUPS:
            raise InputError("unexpected status")
        rule = LOOKUPS[event["status"]]
        if rule == "must" and not event["evidence"] or rule == "cannot" and event["evidence"]:
            raise InputError("status contradicts the evidence list")


class Sidecar:
    """Memory observations by (issue, attempt)."""

    def __init__(self):
        self.attempts = {}
        self.records = {}  # record -> evidence
        self.writers = {}  # evidence -> workers who have written it so far
        self.failed = {}  # failure -> attempts that have hit it so far
        self.cohorts = {}  # issue -> task, size and risk
        self.evidence = {}  # evidence -> opaque label, by first mention
        self.models = {}  # model -> opaque label, by first mention
        self.last = 0
        self.count = 0

    def label(self, names, name, prefix):
        return names.setdefault(name, "%s-%d" % (prefix, len(names) + 1))

    def add(self, event, ran):
        """Apply one validated event. ran holds the attempts that ran in the event log."""
        kind, key = event["kind"], (event["issue"], event["attempt"])
        if event["minute"] < self.last:
            raise InputError("expected ordered minutes")
        self.last = event["minute"]
        self.count += 1
        if kind == "assigned":
            if key in self.attempts:
                raise InputError("attempt already assigned")
            cohort = tuple(event[field] for field in COHORT)
            if self.cohorts.setdefault(event["issue"], cohort) != cohort:
                raise InputError("task, size and risk must match across an issue")
            self.attempts[key] = dict(
                worker=event["worker"], memory=event["memory"],
                model=self.label(self.models, event["model"], "model"),
                stages=dict.fromkeys(STAGES), relation={}, lookups=[], dependent_checks=0,
                failures=None, repeats=0, tokens=None)
            return
        if key not in self.attempts:
            raise InputError("attempt has no earlier assigned event")
        if key not in ran:
            raise InputError("attempt never ran in the event log")
        attempt = self.attempts[key]
        if kind in MEMORY_ONLY and attempt["memory"] == "off":
            raise InputError(kind + " on an attempt with memory off")

        if kind == "wrote":
            name = event["evidence"]
            if self.records.setdefault(event["record"], name) != name:
                raise InputError("record already holds other evidence")
            self.label(self.evidence, name, "evidence")
            self.writers.setdefault(name, set()).add(attempt["worker"])
        elif kind == "usage":
            if attempt["tokens"] is not None:
                raise InputError("attempt already has usage")
            attempt["tokens"] = event["tokens"]
        elif kind == "failures":
            seen = attempt["failures"] = attempt["failures"] or set()
            for name in set(event["failures"]) - seen:
                seen.add(name)
                others = self.failed.setdefault(name, set())
                attempt["repeats"] += bool(others)
                others.add(key)
        else:
            if kind == "lookup":
                attempt["lookups"].append(event)
            if kind == "verified" and self.is_dependent(event, attempt):
                attempt["dependent_checks"] += 1
                return
            stage = "retrieved" if kind == "lookup" else kind
            reached = attempt["stages"][stage] = attempt["stages"][stage] or set()
            for name in event["evidence"]:
                self.label(self.evidence, name, "evidence")
                reached.add(name)
                # Fixed at first contact, so writing it down again later changes nothing.
                writers = self.writers.get(name, ())
                attempt["relation"].setdefault(
                    name, "own" if attempt["worker"] in writers else "other" if writers else "unknown")

    def is_dependent(self, event, attempt):
        """The worker, or someone who wrote the evidence, cannot confirm its use."""
        return event["by"] == attempt["worker"] or any(
            event["by"] in self.writers.get(name, ()) for name in event["evidence"])


def collect(rows, ran):
    sidecar, seen = Sidecar(), {}
    for number, event in rows:
        try:
            validate(event)
            if event["id"] in seen:
                if event != seen[event["id"]]:
                    raise InputError("conflicting event ID")
                continue
            seen[event["id"]] = event
            sidecar.add(event, ran)
        except InputError as error:
            raise InputError("memory line %d: %s" % (number, error)) from None
    return sidecar


def coverage(statuses):
    counts = {s: statuses.count(s) for s in ("observed", "open", "missing")}
    return dict(applicable=sum(counts.values()), **counts)


def amounts(rows):
    """Summarize (status, value) pairs. Only observed values count."""
    values = [value for status, value in rows if status == "observed"]
    return dict(coverage([status for status, _ in rows]),
                total=sum(values) if values else None, median=median(values))


def known(values):
    present = [v for v in values if v is not None]
    return dict(recorded=len(present), missing=len(values) - len(present),
                total=sum(present) if present else None, median=median(present))


class Issue:
    """One issue, joining its scorecard row, its attempts that ran and their sidecar records."""

    def __init__(self, name, label, raw, row, sidecar):
        self.label, self.row = label, row
        ran = {n: a for n, a in raw["attempts"].items() if scorecard.has_run(a)}
        self.attempts = [(a, sidecar.attempts.get((name, n))) for n, a in ran.items()]
        self.known = [m for _, m in self.attempts if m]
        self.on = [m for m in self.known if m["memory"] == "on"]
        spans = [(a["start"] is not None, a["stop"] is not None) for a, _ in self.attempts]
        self.running = (True, False) in spans
        # With neither end recorded, nothing says whether the attempt has finished.
        self.lost_span = (False, False) in spans
        self.complete = not raw["unstarted"] and len(self.known) == len(self.attempts)
        self.accepted = row["accepted_minute"] is not None
        arms = {m["memory"] for m in self.known}
        models = {m["model"] for m in self.known}
        self.arm = self.cohort = None
        if not self.complete:
            self.excluded = "arm_not_recorded"
        elif not self.attempts:
            self.excluded = "not_started"
        elif len(arms) > 1:
            self.excluded = "mixed_arms"
        elif len(models) > 1:
            self.excluded = "mixed_models"
        else:
            self.excluded = None
            self.arm, self.cohort = arms.pop(), sidecar.cohorts[name] + (models.pop(),)

    def observed(self, stage):
        """An attempt with no assignment may have had memory, so it leaves every stage missing."""
        return self.complete and all(m["stages"][stage] is not None for m in self.on)

    def reached(self, stage):
        """Evidence that reached a stage in any attempt, once each, with its closest relation."""
        found = {}
        for m in self.on:
            for name in m["stages"][stage] or ():
                found.setdefault(name, set()).add(m["relation"][name])
        return {name: next(r for r in ("other", "unknown", "own") if r in relations)
                for name, relations in found.items()}

    def shared(self, stage):
        return {name for name, relation in self.reached(stage).items() if relation == "other"}

    def total(self, values):
        """Add one value per attempt. A running or unrecorded attempt leaves no total."""
        if self.running:
            return "open", None
        return ("missing", None) if self.lost_span or None in values else ("observed", sum(values))


def is_degraded(attempt):
    return any(look["status"] in DEGRADED for look in attempt["lookups"])


def funnel(issues):
    stages, previous = {}, None
    for stage in STAGES:
        seen = [i for i in issues if i.observed(stage)]
        relations = Counter(r for i in seen for r in i.reached(stage).values())
        stages[stage] = row = dict(
            issues=len(issues), observed=len(seen), missing=len(issues) - len(seen),
            pairs=sum(relations.values()), from_other_worker=relations["other"],
            own=relations["own"], unknown_author=relations["unknown"])
        if previous:
            both = [(i.shared(previous), i.shared(stage)) for i in seen if i.observed(previous)]
            row["from_previous"] = dict(
                issues=len(both), previous=sum(len(old) for old, _ in both),
                kept=sum(len(old & new) for old, new in both),
                skipped=sum(len(new - old) for old, new in both))
        previous = stage
    return stages


def missed_handoffs(issues, labels):
    needed = ("available", "retrieved", "read")
    seen = [i for i in issues if all(map(i.observed, needed))]
    rows = []
    for issue in seen:
        available, retrieved, read = map(issue.shared, needed)
        for name in sorted(available - read, key=list(labels).index):
            reason = "not_read" if name in retrieved else "not_retrieved"
            if reason == "not_retrieved" and any(map(is_degraded, issue.on)):
                reason = "not_retrieved_degraded"
            rows.append(dict(issue=issue.label, evidence=labels[name], reason=reason, open=issue.running))
    return dict(issues=len(issues), observed=len(seen), missing=len(issues) - len(seen),
                available=sum(len(i.shared("available")) for i in seen), missed=len(rows),
                open=sum(r["open"] for r in rows), handoffs=rows)


def verified_reuse(issues):
    seen = [i for i in issues if i.observed("verified")]
    pairs = [(i, name) for i in seen for name in i.shared("verified")]
    return dict(issues=len(issues), observed=len(seen), missing=len(issues) - len(seen),
                pairs=len(pairs), in_accepted_issues=sum(i.accepted for i, _ in pairs),
                distinct_evidence=len({name for _, name in pairs}),
                dependent_checks=sum(m["dependent_checks"] for i in issues for m in i.on))


def failures(attempts):
    """Count each failure once per attempt. attempts holds sidecar records, or None where one is lost."""
    seen = [m for m in attempts if m and m["failures"] is not None]
    return dict(attempts=len(attempts), observed=len(seen), missing=len(attempts) - len(seen),
                failures=sum(len(m["failures"]) for m in seen), repeated=sum(m["repeats"] for m in seen))


def degraded(attempts):
    seen = [m for m in attempts if m["lookups"]]
    return dict(attempts=len(attempts), observed=len(seen), missing=len(attempts) - len(seen),
                degraded=sum(map(is_degraded, seen)))


def arm_summary(issues):
    """Describe one side of a cohort. Retries add work to an issue and never add an issue."""
    rows = [i.row for i in issues]
    checks, retries = [r["first_check"] for r in rows], [r["retries"] for r in rows]
    active = [(r["active_time"]["status"], r["active_time"]["minutes"]) for r in rows]
    repeats = [i.total([None if m["failures"] is None else m["repeats"] for m in i.known]) for i in issues]
    starts = [a["start"] for i in issues for a, _ in i.attempts if a["start"] is not None]
    return dict(
        issues=len(issues), attempts=sum(len(i.attempts) for i in issues),
        accepted=sum(i.accepted for i in issues), running=sum(i.running for i in issues),
        first_check=dict(coverage([c["status"] for c in checks]),
                         passed=sum(c["result"] == "passed" for c in checks)),
        retries=dict(coverage([r["status"] for r in retries]),
                     count=sum(r["count"] or 0 for r in retries)),
        reopened=sum(r["reopened"] > 0 for r in rows),
        repeat_failures=dict(coverage([s for s, _ in repeats]),
                             issues=sum(bool(count) for _, count in repeats)),
        active_minutes=amounts(active),
        tokens=amounts([i.total([m["tokens"] for m in i.known]) for i in issues]),
        actual_usd_micros=amounts([i.total([a["costs"].get("actual") for a, _ in i.attempts])
                                   for i in issues]),
        degraded=degraded([m for i in issues for m in i.on]),
        workers=len(workers_in(issues)),
        first_start=min(starts, default=None), last_start=max(starts, default=None))


def workers_in(issues):
    return {m["worker"] for i in issues for m in i.known}


def compare(issues):
    groups = {}
    for issue in issues:
        if not issue.excluded:
            groups.setdefault(issue.cohort, {arm: [] for arm in ARMS})[issue.arm].append(issue)
    cohorts = []
    for cohort, arms in sorted(groups.items()):
        if not all(arms.values()):
            for issue in arms["on"] + arms["off"]:
                issue.excluded = "no_counterpart"
            continue
        cohorts.append(dict(
            zip(tuple(COHORT) + ("model",), cohort),
            workers_in_both=len(workers_in(arms["on"]) & workers_in(arms["off"])),
            **{arm: arm_summary(arms[arm]) for arm in ARMS}))
    reasons = ("not_started", "arm_not_recorded", "mixed_arms", "mixed_models", "no_counterpart")
    excluded = {reason: [i.label for i in issues if i.excluded == reason] for reason in reasons}
    return dict(issues=len(issues), compared=sum(not i.excluded for i in issues),
                excluded=excluded, cohorts=cohorts)


def build(events, memory, as_of=None):
    """Join (line, record) pairs from the event log and the sidecar into one report."""
    log = [event for _, event in events]
    try:
        raw, _, _, _, last, _ = scorecard.collect(log)
    except (ValueError, TypeError):
        raise InputError("event log: rejected by the scorecard, which gives the reason") from None
    ran = {(name, a) for name, row in raw.items() for a, v in row["attempts"].items() if scorecard.has_run(v)}
    sidecar = collect(memory, ran)
    last = max(last, sidecar.last)
    if as_of is None:
        as_of = last
    if type(as_of) is not int or as_of < last:
        raise InputError("as-of must be an integer minute at or after the last event")
    card = scorecard.build(log, as_of)
    # raw keeps the order of first mention, so labels say nothing about the names.
    issues = [Issue(name, "issue-%d" % n, row, card["issues"][name], sidecar)
              for n, (name, row) in enumerate(raw.items(), 1)]
    with_memory = [i for i in issues if i.on]
    attempts = [m for i in issues for _, m in i.attempts]
    on = [m for m in attempts if m and m["memory"] == "on"]
    looks = [look for m in on for look in m["lookups"]]
    return dict(
        schema=SCHEMA, as_of_minute=as_of,
        coverage=dict(
            issues=len(issues), attempts=len(attempts),
            memory={arm: sum(bool(m) and m["memory"] == arm for m in attempts) for arm in ARMS},
            not_recorded=attempts.count(None), assigned_not_run=len(set(sidecar.attempts) - ran),
            running_with_memory=sum(i.running for i in with_memory)),
        stages=funnel(with_memory),
        reuse=verified_reuse(with_memory),
        missed=missed_handoffs(with_memory, sidecar.evidence),
        lookups=dict(count=len(looks), statuses={s: sum(k["status"] == s for k in looks) for s in LOOKUPS},
                     attempts=degraded(on),
                     ms=known([k["ms"] for k in looks]), tokens=known([k["tokens"] for k in looks])),
        failures=dict({arm: failures([m for m in attempts if m and m["memory"] == arm]) for arm in ARMS},
                      not_recorded=failures([m for m in attempts if m is None])),
        writes=dict(records=len(sidecar.records), distinct_evidence=len(sidecar.writers)),
        comparison=compare(issues))


def to_json(report):
    return json.dumps(report, indent=2, sort_keys=True) + "\n"


def ratio(part, whole):
    return "%d of %d" % (part, whole)


def gaps(row):
    notes = ["%d %s" % (row[key], key) for key in ("open", "missing") if row.get(key)]
    return " (" + ", ".join(notes) + ")" if notes else ""


def usd(micros):
    """Show whole micros with 6 places. A median between two of them needs a seventh."""
    if micros % 1:
        return "%d.%07d" % divmod(int(micros * 10), 10**7)
    return "%d.%06d" % divmod(int(micros), 10**6)


def show_count(row, key, form="%d of %d"):
    if not row["applicable"]:
        return "not applicable"
    return (form % (row[key], row["observed"]) if row["observed"] else "- over 0") + gaps(row)


def show_median(row, form=str):
    if not row["applicable"]:
        return "not applicable"
    value = "-" if row["median"] is None else form(row["median"])
    return "%s over %d%s" % (value, row["observed"], gaps(row))


def stage_rows(stages):
    for stage, row in stages.items():
        step = row.get("from_previous")
        yield [stage.capitalize(), ratio(row["observed"], row["issues"]), row["pairs"],
               row["from_other_worker"], row["own"], row["unknown_author"],
               ratio(step["kept"], step["previous"]) if step else "-",
               step["issues"] if step else "-", step["skipped"] if step else "-"]


def arm_cells(arm):
    attempts = arm["degraded"]
    return [
        arm["issues"], arm["attempts"], ratio(arm["accepted"], arm["issues"]), arm["running"],
        show_count(arm["first_check"], "passed"), show_count(arm["retries"], "count", "%d over %d"),
        arm["reopened"], show_count(arm["repeat_failures"], "issues"),
        show_median(arm["active_minutes"]), show_median(arm["tokens"]),
        show_median(arm["actual_usd_micros"], usd),
        ratio(attempts["degraded"], attempts["observed"]) + gaps(attempts)
        if attempts["attempts"] else "not applicable",
        arm["workers"],
        "-" if arm["first_start"] is None else "%d to %d" % (arm["first_start"], arm["last_start"]),
    ]


REASONS = dict(not_read="retrieved, not read", not_retrieved="not retrieved",
               not_retrieved_degraded="not retrieved, lookup degraded")
ARM_ROWS = ("Issues", "Attempts", "Accepted issues", "Issues still running", "First check passed",
            "Retries", "Reopened issues", "Issues with a repeat failure", "Median active minutes",
            "Median tokens", "Median actual USD", "Degraded attempts", "Workers", "Start minutes")


def to_markdown(report):
    cover, reuse, missed, looks = (report[k] for k in ("coverage", "reuse", "missed", "lookups"))
    comparison, writes = report["comparison"], report["writes"]
    lines = [
        "# Memory reuse report", "",
        "Observed through minute %d. %d issues, %d attempts. Memory was on for %d, off for %d and not "
        "recorded for %d. Another %d were assigned and never ran. Definitions are in the README."
        % (report["as_of_minute"], cover["issues"], cover["attempts"], cover["memory"]["on"],
           cover["memory"]["off"], cover["not_recorded"], cover["assigned_not_run"]), "",
        "## Verified reuse between workers", "",
        "Verified uses: %d. Distinct evidence: %d. Uses in accepted issues: %d. Observed in %s issues "
        "with memory on. Checks set aside because the checker was not independent: %d."
        % (reuse["pairs"], reuse["distinct_evidence"], reuse["in_accepted_issues"],
           ratio(reuse["observed"], reuse["issues"]), reuse["dependent_checks"]), "",
        "## Stages", "",
        "Each piece of evidence counts once per issue. The last three columns follow evidence from another "
        "worker, over issues where both stages were observed. "
        "Issues still running, whose later stages can change: %d." % cover["running_with_memory"], "",
    ]
    lines += table(["Stage", "Issues observed", "Evidence", "Other worker", "Own", "Unknown author",
                    "Kept from previous", "Issues with both", "Skipped previous"],
                   list(stage_rows(report["stages"])))
    lines += [
        "## Missed handoffs", "",
        "Evidence from another worker that was available and never read: %s, %d of them in issues still "
        "running. Observed in %s issues."
        % (ratio(missed["missed"], missed["available"]), missed["open"],
           ratio(missed["observed"], missed["issues"])), "",
    ]
    if missed["handoffs"]:
        lines += table(["Issue", "Evidence", "Reason", "Still running"], [
            [r["issue"], r["evidence"], REASONS[r["reason"]], "yes" if r["open"] else "no"]
            for r in missed["handoffs"]])
    lines += [
        "## Lookups", "",
        "Degraded attempts: %s with a recorded lookup. No lookup recorded: %d."
        % (ratio(looks["attempts"]["degraded"], looks["attempts"]["observed"]), looks["attempts"]["missing"]),
        "", "Lookups: %d. " % looks["count"]
        + ", ".join("%s %d" % (s.replace("_", " "), n) for s, n in looks["statuses"].items()) + ".", "",
    ]
    lines += table(["Measure", "Total", "Median", "Lookups recorded", "Lookups missing"], [
        [label, show(looks[key]["total"]), show(looks[key]["median"]), looks[key]["recorded"], looks[key]["missing"]]
        for label, key in (("Milliseconds", "ms"), ("Tokens returned", "tokens"))])
    lines += ["## Repeat failures", "",
              "A failure repeats when another attempt recorded it earlier. Each counts once per attempt.", ""]
    lines += table(["Memory", "Attempts observed", "Failures", "Repeats"], [
        [arm.replace("_", " "), ratio(r["observed"], r["attempts"]), r["failures"], r["repeated"]]
        for arm, r in report["failures"].items()])
    lines += [
        "## Writes", "",
        "%d records hold %d distinct pieces of evidence. This is volume. It is not a measure of value and "
        "does not rate workers." % (writes["records"], writes["distinct_evidence"]), "",
        "## Memory on and off", "",
        "Compared: %s issues. Issues left out:" % ratio(comparison["compared"], comparison["issues"]), "",
    ]
    lines += table(["Reason", "Issues", "Which"], [
        [reason.replace("_", " ").capitalize(), len(names), ", ".join(names) or "-"]
        for reason, names in comparison["excluded"].items()])
    for cohort in comparison["cohorts"]:
        lines += ["### " + " / ".join(cohort[k] for k in tuple(COHORT) + ("model",)), ""]
        lines += table(["Measure", "Memory on", "Memory off"],
                       list(zip(ARM_ROWS, arm_cells(cohort["on"]), arm_cells(cohort["off"]))))
        lines += ["Workers on both sides: %d." % cohort["workers_in_both"], ""]
    lines += [
        "These differences are descriptive. Assignment was not checked for randomness. Start order, "
        "worker skill, unfinished work, evidence that existed only for some issues and what a worker "
        "remembers from earlier issues can each explain a gap.", "",
    ]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--events", default=FIXTURES / "events.jsonl", help="scorecard event log")
    parser.add_argument("--memory", default=FIXTURES / "memory.jsonl", help="memory sidecar")
    parser.add_argument("--format", choices=("json", "markdown"), default="markdown")
    parser.add_argument("--as-of", type=int, help="last observed minute (default: the last event)")
    args = parser.parse_args()
    try:
        report = build(load(args.events, "event log"), load(args.memory, "memory"), args.as_of)
    except InputError as error:
        print("error: %s" % error, file=sys.stderr)
        return 2
    print({"json": to_json, "markdown": to_markdown}[args.format](report), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
