"""Measure review rounds from one authorized, de-identified router export."""
import argparse
import json
import re
from collections import defaultdict
from pathlib import Path

from review import route


def label(record, key):
    value = route.text(record, key)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", value):
        raise ValueError("expected a short opaque label")
    return value


def unique_events(events):
    seen = {}
    last = 0
    for event in events:
        key = label(event, "id")
        encoded = json.dumps(event, sort_keys=True, allow_nan=False)
        if key in seen:
            if seen[key] != encoded:
                raise ValueError("conflicting event ID")
            continue
        seen[key] = encoded
        minute = event.get("minute")
        if type(minute) is not int or minute < last:
            raise ValueError("expected ordered nonnegative minutes")
        last = minute
        yield event


def canonical(event, aliases):
    """Bind renamed reports to earlier IDs before applying router rules."""
    result = dict(event)
    for key in ("findings", "fixed", "decisions"):
        if key not in event:
            continue
        if event["kind"] != ("adjudication" if key == "decisions" else "review"):
            raise ValueError("finding data on the wrong event")
        result[key] = []
        for item in route.entries(event, key):
            raw = label(item, "id")
            stable = aliases.get(raw, raw)
            if item.get("same_as") is not None:
                prior = label(item, "same_as")
                if key != "findings" or prior not in aliases:
                    raise ValueError("expected a link to an earlier report")
                if raw in aliases and aliases[prior] != stable:
                    raise ValueError("cannot reassign a finding")
                stable = aliases[prior]
            if key == "findings":
                aliases[raw] = stable
            result[key].append(dict(item, id=stable, reported_as=raw))
    return result


class Ledger:
    def __init__(self, start):
        self.aliases = {}
        self.change = route.Change(canonical(start, self.aliases), limit=5)
        self.task_type = label(start, "task_type") if start.get("task_type") is not None else None
        self.rounds = []
        self.findings = {}

    def apply(self, event):
        kind = route.text(event, "kind")
        event = canonical(event, self.aliases)
        if kind != "landed":
            label(event, "revision")
        if kind not in ("review", "adjudication"):
            self.change.apply(event)
            return

        before = {}
        for field in ("findings", "fixed"):
            for item in event.get(field, []):
                previous = self.change.findings.get(item["id"])
                if previous:
                    before[item["id"]] = previous["status"]
        rejected = len(self.change.rejected)
        self.change.apply(event)
        ref = dict(event=event["id"], round=len(self.change.reviews), revision=event["revision"])
        if kind == "review":
            minutes = event.get("minutes")
            if minutes is not None and (type(minutes) is not int or minutes < 0):
                raise ValueError("expected nonnegative reviewer minutes")
            verdict = event.get("verdict")
            if verdict not in (None, "clean", "changes-requested"):
                raise ValueError("invalid review verdict")
            current = event["revision"] == self.change.head
            author = route.identity(event, "reviewer") in self.change.authors
            observations = [self.observe(item, ref, before, current and not author)
                            for item in event.get("findings", [])]
            self.rounds.append(dict(ref, minutes=minutes, verdict=verdict,
                                    stale=not current, by_author=author,
                                    findings=observations if "findings" in event else None))

        # Retain evidence pointers for failed repair attempts as well as closures.
        for item in event.get("fixed" if kind == "review" else "decisions", []):
            key = item["id"]
            state = self.change.findings[key]
            applied = (before[key] == "open" and state["status"] == "fixed" if kind == "review"
                       else len(self.change.rejected) == rejected)
            self.findings[key]["decisions"].append(dict(
                ref, reported_as=item["reported_as"],
                decision="fixed" if kind == "review" else item["decision"],
                applied=applied, evidence=bool(item.get("evidence")), status=state["status"]))

    def observe(self, item, ref, before, eligible):
        key = item["id"]
        verdict = item.get("verdict")
        reproduced = item.get("reproducible")
        if verdict not in (None, "verified", "rejected"):
            raise ValueError("invalid finding verdict")
        if reproduced is not None and type(reproduced) is not bool:
            raise ValueError("invalid reproduction result")
        if reproduced and not item.get("evidence"):
            raise ValueError("reproduction needs evidence")

        repeat = key in self.findings
        history = self.findings.setdefault(key, dict(
            first_round=ref["round"], first_verified_round=None, decisions=[], severity=None))
        previous = history["severity"]
        history["severity"] = item["severity"]
        state = self.change.findings[key]
        candidate = eligible and route.holds(item) and state["status"] == "open"
        verified = candidate and verdict == "verified" and reproduced is True
        first_verified = verified and history["first_verified_round"] is None
        if first_verified:
            history["first_verified_round"] = ref["round"]
        recurrence = repeat and before[key] == "fixed" and state["status"] == "open"
        return dict(id=key, reported_as=item["reported_as"], severity=item["severity"],
                    previous_severity=previous, scope=item["scope"], verdict=verdict,
                    reproducible=reproduced, evidence=bool(item.get("evidence")),
                    repeat=repeat, recurrence=recurrence, candidate=candidate,
                    first_verified=first_verified, status=state["status"])


def summarize(rows):
    findings = [item for row in rows for item in row["findings"] or []]
    timed = [row["minutes"] for row in rows if row["minutes"] is not None]
    minutes = sum(timed)
    new = [f for f in findings if not f["repeat"] and f["candidate"]]
    late = [f for row in rows if row["round"] >= 3 for f in row["findings"] or []
            if f["candidate"] and not f["repeat"] and f["severity"] == "blocker"]
    verified = sum(f["first_verified"] for f in new)
    unknown = sum(f["verdict"] != "rejected" and f["reproducible"] is not False
                  and not f["first_verified"] for f in new)
    missing_lists = sum(row["findings"] is None for row in rows)
    complete = len(timed) == len(rows) and not missing_lists and not unknown
    return dict(
        reviews=len(rows), timed_reviews=len(timed), known_minutes=minutes,
        missing_review_verdicts=sum(row["verdict"] is None for row in rows),
        missing_finding_lists=missing_lists,
        missing_finding_verdicts=sum(f["verdict"] is None for f in findings),
        new_unconfirmed=unknown, new_verified=verified,
        verified_per_minute=verified / minutes if complete and minutes else None,
        verified_on_repeat=sum(f["repeat"] and f["first_verified"] for f in findings),
        repeats=sum(f["repeat"] for f in findings),
        repeated_nits=sum(f["repeat"] and f["severity"] == "nit" for f in findings),
        recurrences=sum(f["recurrence"] for f in findings),
        late_blockers_reported=len(late), late_blockers=sum(f["first_verified"] for f in late))


def report(events):
    issues = {}
    for event in unique_events(events):
        issue = label(event, "issue")
        if event.get("kind") == "started" and issue not in issues:
            label(event, "revision")
            issues[issue] = Ledger(event)
        elif issue in issues:
            issues[issue].apply(event)
        else:
            raise ValueError("missing issue start")

    groups = defaultdict(list)
    result = {}
    for issue, ledger in issues.items():
        groups[ledger.task_type].append(ledger)
        result[issue] = dict(task_type=ledger.task_type, rounds=ledger.rounds,
                             findings=ledger.findings)
    summaries = []
    for task_type, ledgers in groups.items():
        rows = [row for ledger in ledgers for row in ledger.rounds]
        rounds = defaultdict(list)
        for row in rows:
            rounds[row["round"]].append(row)
        summaries.append(dict(task_type=task_type, issues=len(ledgers), total=summarize(rows),
                              rounds=[dict(round=n, **summarize(group))
                                      for n, group in sorted(rounds.items())]))
    return dict(by_task_type=summaries, issues=result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", nargs="?", default=Path(__file__).with_name("events.jsonl"))
    try:
        result = report(route.load(parser.parse_args().export))
    except (OSError, ValueError):
        parser.error("cannot read review export or invalid event data")
    print(json.dumps(result, indent=2))
