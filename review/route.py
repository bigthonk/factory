"""Recommend the next step for reviewed changes in a synthetic stream. No external actions."""
import argparse
import json
from pathlib import Path

SAMPLE = Path(__file__).with_name("events.jsonl")
SEVERITIES = ("nit", "should-fix", "blocker")
REASONS = {
    "adjudicate": "review limit reached; an independent decision is required for this revision",
    "review": "no independent review of this revision yet",
    "fix": "findings are unresolved or checks failed",
    "check": "no passing check for this revision",
    "operator decision": "nothing unresolved; only the operator's own policy can approve",
    "none": "landing observed",
}


def text(record, key):
    value = record.get(key) if isinstance(record, dict) else None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"expected nonempty text in {key!r}")
    return value


def choice(record, key, allowed):
    value = text(record, key)
    if value not in allowed:
        raise ValueError(f"{key!r} must be one of {', '.join(allowed)}")
    return value


def identity(record, key):
    return text(record, key).strip().casefold()


def proof(record, required=False):
    """What was run and what happened. The router records this and never runs it."""
    evidence = record.get("evidence")
    if evidence is None and not required:
        return None
    return {"command": text(evidence, "command"), "observed": text(evidence, "observed")}


def entries(event, key):
    items = event.get(key, [])
    if not isinstance(items, list):
        raise ValueError(f"expected a list in {key!r}")
    ids = [text(item, "id") for item in items]
    if len(set(ids)) != len(ids):
        raise ValueError(f"repeated finding ID in {key!r}")
    return items


class Change:
    """Everything observed about one issue, across revisions and workers."""

    def __init__(self, event, limit):
        self.limit = limit
        self.revisions = [text(event, "revision")]
        self.authors, self.reviewers = {identity(event, "author")}, set()
        self.checks, self.findings = {}, {}
        self.reviews, self.adjudications, self.rejected = [], [], []
        self.reviewed = set()  # revisions an independent reviewer has seen
        self.adjudicated = None  # last revision with an accepted decision
        self.landed = False

    @property
    def head(self):
        return self.revisions[-1]

    def known_revision(self, event):
        revision = text(event, "revision")
        if revision not in self.revisions:
            raise ValueError("unknown revision")
        return revision

    def reject(self, event, reason):
        self.rejected.append({"event": event["id"], "reason": reason})

    def unresolved(self):
        rows = [f for f in self.findings.values()
                if f["status"] == "open" and f["scope"] == "in" and f["severity"] != "nit"]
        return sorted(rows, key=lambda f: -SEVERITIES.index(f["severity"]))

    def undecided(self):
        return [f for f in self.unresolved() if f["upheld"] != self.head]

    def apply(self, event):
        kind = event["kind"]
        if self.landed:
            raise ValueError("event after landing")
        if kind == "revised":
            revision = text(event, "revision")
            if revision in self.revisions:
                raise ValueError("revision must be new")
            self.authors.add(identity(event, "author"))
            self.revisions.append(revision)
        elif kind in ("passed", "failed"):
            self.checks[self.known_revision(event)] = kind
        elif kind == "review":
            self.review(event)
        elif kind == "adjudication":
            self.adjudicate(event)
        elif kind == "landed":
            self.landed = True
        else:
            raise ValueError(f"unexpected event kind {kind!r}")

    def review(self, event):
        reviewer, revision = identity(event, "reviewer"), self.known_revision(event)
        findings, fixed = entries(event, "findings"), entries(event, "fixed")
        if {f["id"] for f in findings} & {f["id"] for f in fixed}:
            raise ValueError("finding is both reported and fixed")
        self.reviewers.add(reviewer)
        summary = {"event": event["id"], "revision": revision, "newly_reproduced_blockers": [],
                   "other_new": [], "duplicates": [], "already_closed": [],
                   "out_of_scope": []}
        self.reviews.append(summary)
        for item in findings:
            summary[self.report(item, revision)].append(item["id"])

        # Anyone may report a problem. Clearing one needs an independent look at the head.
        problem = None
        if reviewer in self.authors:
            problem = "an author cannot clear findings"
        elif revision != self.head:
            problem = "review is for an older revision"
        else:
            self.reviewed.add(revision)
            if len(self.reviews) > self.limit:
                problem = "past the limit only an adjudicator can clear findings"
        for item in fixed:
            evidence = proof(item, required=True)
            finding = self.finding(item)
            if problem:
                self.reject(event, f"{item['id']}: {problem}")
            elif finding["status"] == "open" and finding["last_seen"] == self.head:
                self.reject(event, f"{item['id']}: clearing it needs a newer revision or an adjudicator")
            elif finding["status"] == "open":
                self.close(finding, "fixed", reviewer, evidence=evidence)

    def finding(self, item):
        if item["id"] not in self.findings:
            raise ValueError(f"unknown finding {item['id']!r}")
        return self.findings[item["id"]]

    def close(self, finding, status, by, **detail):
        finding["status"] = status
        finding["closed"] = dict(by=by, revision=self.head, **detail)
        finding["weighed"] = len(finding["evidence"])  # evidence known when it was closed

    @staticmethod
    def reopen(finding):
        finding.update(status="open", closed=None, upheld=None, reproduced=False)

    def report(self, item, revision):
        """Merge one reported finding and return how it differs from what was known."""
        severity = choice(item, "severity", SEVERITIES)
        scope = choice(item, "scope", ("in", "out"))
        claim, evidence = text(item, "claim"), proof(item)
        if evidence:
            evidence = dict(revision=revision, **evidence)
        known = self.findings.get(item["id"])
        if known is None:
            known = self.findings[item["id"]] = {
                "id": item["id"], "severity": severity, "scope": scope, "status": "open",
                "claims": [claim], "evidence": [evidence] if evidence else [],
                "first_seen": revision, "last_seen": revision, "repeats": 0,
                "reproduced": False, "upheld": None, "closed": None, "weighed": 0}
            changed = True
        else:
            if known["status"] == "open":
                changed = self.repeat(known, severity, scope, evidence)
            else:
                changed = self.reopens(known, severity, scope, evidence, revision)
                if changed:
                    self.reopen(known)
                    known.update(severity=severity, scope=scope)
            if not changed:
                known["repeats"] += 1
            if claim not in known["claims"]:
                known["claims"].append(claim)
            if evidence and evidence not in known["evidence"]:
                known["evidence"].append(evidence)
            known["last_seen"] = max(revision, known["last_seen"], key=self.revisions.index)
        # Judge the report by what it says, not by how the finding was rated before.
        if (severity, scope) == ("blocker", "in") and evidence:
            known["reproduced"] = known["reproduced"] or known["status"] == "open"
            if changed:
                return "newly_reproduced_blockers"
        if not changed:
            return "duplicates" if known["status"] == "open" else "already_closed"
        return "out_of_scope" if known["scope"] == "out" else "other_new"

    @staticmethod
    def repeat(known, severity, scope, evidence):
        """Merge a repeat of an open finding, which can raise it but never lower it."""
        raised = (SEVERITIES.index(severity) > SEVERITIES.index(known["severity"])
                  or (known["scope"], scope) == ("out", "in"))
        if raised:
            known["severity"] = max(severity, known["severity"], key=SEVERITIES.index)
            known["scope"] = "in" if "in" in (scope, known["scope"]) else "out"
            known["upheld"] = None
        reproduced = bool(evidence) and (severity, scope) == ("blocker", "in") and not known["reproduced"]
        return raised or reproduced or (bool(evidence) and not known["evidence"])

    def reopens(self, known, severity, scope, evidence, revision):
        """Only a report that would itself hold up the change can reopen a closed finding."""
        if severity == "nit" or scope == "out":
            return False
        if SEVERITIES.index(severity) > SEVERITIES.index(known["severity"]) or known["scope"] == "out":
            return True
        if not evidence:
            return False
        if known["status"] == "fixed":
            position = self.revisions.index
            return position(revision) >= position(known["closed"]["revision"])
        return evidence not in known["evidence"][:known["weighed"]]

    def adjudicate(self, event):
        adjudicator, revision = identity(event, "adjudicator"), self.known_revision(event)
        decisions = []
        for item in entries(event, "decisions"):
            decision = choice(item, "decision", ("uphold", "dismiss", "fixed"))
            decisions.append((self.finding(item), decision, text(item, "reason"),
                              proof(item, required=decision == "fixed")))
        if adjudicator in self.authors | self.reviewers:
            return self.reject(event, "adjudicator already authored or reviewed this change")
        if len(self.reviews) < self.limit:
            return self.reject(event, "review limit not reached")
        if revision != self.head:
            return self.reject(event, "decision is for an older revision")
        for finding, decision, reason, evidence in decisions:
            if decision == "uphold":
                if finding["status"] != "open":
                    self.reopen(finding)
                finding["upheld"] = revision
            else:
                status = "fixed" if decision == "fixed" else "dismissed"
                self.close(finding, status, adjudicator, reason=reason, evidence=evidence)
        self.adjudicated = revision
        self.adjudications.append({
            "event": event["id"], "by": adjudicator, "revision": revision,
            "decisions": [{"id": f["id"], "decision": d, "reason": r, "evidence": e}
                          for f, d, r, e in decisions]})

    def recommend(self):
        check = self.checks.get(self.head)
        at_limit = len(self.reviews) >= self.limit
        if self.landed:
            return "none"
        if at_limit and (self.adjudicated != self.head or self.undecided()):
            return "adjudicate"
        if check == "failed":
            return "fix"
        if not at_limit and self.head not in self.reviewed:
            return "review"
        if self.unresolved():
            return "fix"
        return "operator decision" if check == "passed" else "check"

    def summary(self):
        recommendation, unresolved = self.recommend(), self.unresolved()
        rest = [f for f in self.findings.values() if f not in unresolved]
        opened = [f for f in rest if f["status"] == "open"]
        return {
            "recommendation": recommendation, "reason": REASONS[recommendation],
            "revision": self.head, "checks": self.checks.get(self.head, "missing"),
            "review_rounds": len(self.reviews), "unresolved": unresolved,
            "nits": [f for f in opened if f["scope"] == "in"],
            "out_of_scope": [f for f in opened if f["scope"] == "out"],
            "closed": [f for f in rest if f["status"] != "open"],
            "reviews": self.reviews, "adjudications": self.adjudications, "rejected": self.rejected}


def route(events, limit=5):
    if type(limit) is not int or limit < 1:
        raise ValueError("limit must be a positive integer")
    changes, seen, last = {}, {}, 0
    for event in events:
        key, issue, kind = text(event, "id"), text(event, "issue"), text(event, "kind")
        if key in seen:
            if event != seen[key]:
                raise ValueError(f"conflicting event ID {key!r}")
            continue
        seen[key] = event
        try:
            minute = event.get("minute")
            if type(minute) is not int or minute < last:
                raise ValueError("expected ordered, nonnegative minutes")
            last = minute
            if kind == "started":
                if issue in changes:
                    raise ValueError("issue already started")
                changes[issue] = Change(event, limit)
            elif issue not in changes:
                raise ValueError("issue has not started")
            else:
                changes[issue].apply(event)
        except ValueError as error:
            raise ValueError(f"event {key!r}: {error}") from None
    return {"mode": "recommendation only", "limit": limit,
            "issues": {issue: change.summary() for issue, change in changes.items()}}


def load(path):
    with Path(path).open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line.strip()]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("events", nargs="?", default=SAMPLE, help="JSON Lines file (default: the sample)")
    parser.add_argument("--limit", type=int, default=5, help="review rounds before adjudication")
    parser.add_argument("--brief", action="store_true", help="one line per issue")
    args = parser.parse_args()
    try:
        result = route(load(args.events), args.limit)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    if args.brief:
        for name, row in result["issues"].items():
            held = ", ".join(f"{f['id']} ({f['severity']})" for f in row["unresolved"]) or "none"
            print(f"{name}: {row['recommendation']}; round {row['review_rounds']}; unresolved: {held}")
    else:
        print(json.dumps(result, indent=2))
