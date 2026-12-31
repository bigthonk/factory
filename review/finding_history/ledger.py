"""Trace review evidence and print the router's outstanding repair list."""
import argparse
import json
from pathlib import Path

from metrics.review_yield.report import canonical, label, unique_events
from review import route

SAMPLE = Path(__file__).with_name("events.jsonl")


def flag(record, key):
    value = record.get(key)
    if value is not None and type(value) is not bool:
        raise ValueError("expected a boolean or null")
    return value


class Ledger:
    """One issue. The router owns ratings, independence, round limits and status."""

    def __init__(self, start):
        self.aliases = {}
        self.change = route.Change(canonical(start, self.aliases), limit=5)
        self.rounds = []
        self.history = {}
        self.targets = {}

    def apply(self, event):
        event = canonical(event, self.aliases)
        kind = event["kind"]
        if kind in ("review", "adjudication"):
            return self.assess(event)
        self.change.apply(event)
        if kind == "revised":
            seen = set()
            for item in route.entries(event, "claimed"):
                raw = label(item, "id")
                key = self.aliases.get(raw)
                if key is None or key in seen:
                    raise ValueError("unknown or duplicate repair claim")
                seen.add(key)
                self.history[key].append(dict(
                    kind="claimed", event=event["id"], revision=event["revision"],
                    reported_as=raw))
        return event

    def assess(self, event):
        ref = dict(event=event["id"], revision=event["revision"])
        review = event["kind"] == "review"
        findings = route.entries(event, "findings")
        before = {item["id"]: self.change.findings.get(item["id"], {}).get("status")
                  for item in findings}
        if review:
            verdict = event.get("verdict")
            if verdict not in (None, "clean", "changes-requested"):
                raise ValueError("invalid verdict")
            ref["round"] = len(self.rounds) + 1
            complete = "findings" in event and verdict is not None
            independent = route.identity(event, "reviewer") not in self.change.authors
            self.rounds.append(dict(ref, independent=independent, verdict=verdict, complete=complete,
                                    findings=len(findings) if "findings" in event else None))
            # The router treats any new evidence as a potential recurrence.
            # A negative reproduction of a known defect is audit data only.
            reports = []
            for item in findings:
                if before[item["id"]] and flag(item, "reproducible") is False:
                    route.choice(item, "severity", route.SEVERITIES)
                    route.choice(item, "scope", ("in", "out"))
                    route.text(item, "claim")
                else:
                    reports.append(item)
            if "findings" in event:
                event["findings"] = reports
            field = "fixed"
        else:
            if "decisions" not in event:
                raise ValueError("missing decisions")
            complete = True
            involved = self.change.authors | self.change.reviewers
            independent = route.identity(event, "adjudicator") not in involved
            field = "decisions"

        # Filter unsupported fixes before the router can act on them. Keep all
        # attempts in the audit trail, including those the router later rejects.
        forwarded = []
        attempts = {}
        closed = set()
        for item in route.entries(event, field):
            key = item["id"]
            if key in before:
                raise ValueError("reported and fixed in one round")
            state = self.change.finding(item)
            if state["status"] != "open":
                closed.add(key)
            if not review:
                route.text(item, "reason")
            if review or route.text(item, "decision") == "fixed":
                attempt = self.retest(item, ref, state, complete, independent)
                attempts[key] = attempt
                self.history[key].append(attempt)
                if not attempt["supported"]:
                    continue
            forwarded.append(item)

        rejected = len(self.change.rejected)
        event[field] = forwarded
        self.change.apply(event)
        for key, attempt in attempts.items():
            attempt["closed"] = attempt["supported"] and self.change.findings[key]["status"] == "fixed"
        if not review:
            applied = len(self.change.rejected) == rejected
            for item in forwarded:
                if item["decision"] != "fixed":
                    key = item["id"]
                    self.history[key].append(dict(
                        ref, kind=item["decision"], applied=applied,
                        reopened=applied and item["decision"] == "uphold" and key in closed,
                        reported_as=item["reported_as"]))
        for item in findings:
            self.report(item, ref, before[item["id"]], independent)
        return event

    def report(self, item, ref, previous, independent):
        key = item["id"]
        state = self.change.findings[key]
        proof = route.proof(item)
        reproduced = flag(item, "reproducible")
        if reproduced and not proof:
            raise ValueError("reproduction needs evidence")
        reopened = previous in ("fixed", "dismissed") and state["status"] == "open"
        self.history.setdefault(key, []).append(dict(
            ref, kind="report", reported_as=item["reported_as"], independent=independent, scope=item["scope"],
            severity=item["severity"], reproducible=reproduced, evidence=bool(proof),
            reopened=reopened, status=state["status"]))

        # Pin the first independently confirmed command at this rating.
        # Only a newer confirmation of that command can refresh the link.
        rank = route.rank(item)
        if state["status"] != "open" or rank != route.rank(state):
            return
        target = self.targets.get(key)
        position = self.change.revisions.index(ref["revision"])
        confirmed = proof if independent and reproduced else None
        if target and not reopened and rank == target["rank"]:
            if not confirmed or position < target["position"]:
                return
            if target["proof"] and confirmed["command"] != target["proof"]["command"]:
                return
        self.targets[key] = dict(event=ref["event"], position=position, rank=rank, proof=confirmed)

    def retest(self, item, ref, state, complete, independent):
        source = item.get("retest_of")
        if source is not None:
            label(item, "retest_of")
        passed = flag(item, "passed")
        evidence = route.proof(item)
        target = self.targets[item["id"]]
        original = target["proof"]
        linked = bool(original and source == target["event"] and evidence
                      and evidence["command"] == original["command"])
        if passed is False and state["status"] != "open":
            raise ValueError("report a regression as a finding")
        supported = bool(complete and state["status"] == "open" and linked and passed
                         and evidence["observed"] != original["observed"]
                         and state["last_seen"] != ref["revision"]
                         and ref["revision"] == self.change.head and independent)
        return dict(ref, kind="retest", reported_as=item["reported_as"], independent=independent,
                    retest_of=source, passed=passed, evidence=bool(evidence),
                    linked=linked, supported=supported)

    def summary(self, brief):
        unresolved = [dict(id=f["id"], severity=f["severity"], report=self.targets[f["id"]]["event"])
                      for f in self.change.unresolved()]
        last = self.rounds[-1] if self.rounds else None
        current = last and last["revision"] == self.change.head
        result = dict(revision=self.change.head, unresolved=unresolved,
                      last_review_complete=last["complete"] if current else None)
        if not brief:
            result.update(rounds=self.rounds, findings={
                key: dict(status=self.change.findings[key]["status"], history=history)
                for key, history in self.history.items()})
        return result


def validated(events):
    """Yield the running ledger and the exact event accepted by its tracker."""
    issues = {}
    for event in unique_events(events):
        issue = label(event, "issue")
        kind = route.text(event, "kind")
        if "claimed" in event and kind != "revised":
            raise ValueError("repair claims belong on a new revision")
        if kind != "landed":
            label(event, "revision")
        if kind == "started" and issue not in issues:
            issues[issue] = Ledger(event)
        elif issue in issues:
            event = issues[issue].apply(event)
        else:
            raise ValueError("missing issue start")
        yield issues[issue], event
    if not issues:
        raise ValueError("empty export")


def ledger(events, brief=False):
    issues = {event["issue"]: state for state, event in validated(events)}
    return {"issues": {issue: value.summary(brief) for issue, value in issues.items()}}


def distinct_fields(pairs):
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("duplicate JSON field")
    return record


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", nargs="?", default=SAMPLE)
    parser.add_argument("--brief", action="store_true", help="only the next repair list")
    args = parser.parse_args()
    try:
        with Path(args.export).open(encoding="utf-8") as stream:
            events = (json.loads(line, object_pairs_hook=distinct_fields) for line in stream if line.strip())
            result = ledger(events, args.brief)
    except (OSError, ValueError):
        parser.error("cannot read export or invalid review history")
    print(json.dumps(result, indent=2))
