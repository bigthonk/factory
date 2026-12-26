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


def rank(rating):
    """Any in-scope rating outranks every out-of-scope one."""
    return rating["scope"] == "in", SEVERITIES.index(rating["severity"])


def holds(rating):
    return rating["scope"] == "in" and rating["severity"] != "nit"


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
        rows = [f for f in self.findings.values() if f["status"] == "open" and holds(f)]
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
        if status == "fixed":
            finding["fixed_on"] = self.head

    @staticmethod
    def reopen(finding):
        finding.update(status="open", closed=None, upheld=None, reproduced=False)

    def report(self, item, revision):
        """Merge one reported finding and return how it differs from what was known."""
        rating = {"severity": choice(item, "severity", SEVERITIES),
                  "scope": choice(item, "scope", ("in", "out"))}
        report = dict(rating, claim=text(item, "claim"), evidence=proof(item))
        if report["evidence"]:
            report["evidence"]["revision"] = revision
        reproduced = rating == {"severity": "blocker", "scope": "in"} and bool(report["evidence"])
        known = self.findings.get(item["id"])
        if known is None:
            known = self.findings[item["id"]] = {
                "id": item["id"], **rating, "status": "open", "reports": [],
                "first_seen": revision, "last_seen": revision, "repeats": 0,
                "reproduced": False, "upheld": None, "closed": None, "fixed_on": None}
            changed = True
        elif not self.informs(known, report, revision):
            changed = False
        elif known["status"] == "open":
            raised = rank(rating) > rank(known)
            if raised:
                known.update(rating, upheld=None)
            changed = (raised or (reproduced and not known["reproduced"])
                       or (bool(report["evidence"]) and not any(r["evidence"] for r in known["reports"])))
        else:
            changed = holds(rating)
            if changed:
                self.reopen(known)
                known.update(rating)
        if not changed:
            known["repeats"] += 1
        if report not in known["reports"]:
            known["reports"].append(report)
        known["last_seen"] = max(revision, known["last_seen"], key=self.revisions.index)
        if not changed:
            return "duplicates" if known["status"] == "open" else "already_closed"
        # Sort the report by its own rating, not by how the finding was rated before.
        if reproduced:
            known["reproduced"] = True
            return "newly_reproduced_blockers"
        return "out_of_scope" if rating["scope"] == "out" else "other_new"

    def informs(self, known, report, revision):
        """Whether a report adds anything. One that does not can never change a finding's state."""
        if rank(report) > max(map(rank, known["reports"])):
            return True
        if not report["evidence"]:
            return False
        position = self.revisions.index
        if known["fixed_on"] and position(revision) < position(known["fixed_on"]):
            return False
        return not any(earlier["evidence"] == report["evidence"] and rank(earlier) >= rank(report)
                       for earlier in known["reports"])

    def adjudicate(self, event):
        adjudicator, revision = identity(event, "adjudicator"), self.known_revision(event)
        decisions = []
        if "decisions" not in event:
            raise ValueError("expected a list in 'decisions'")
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
                if finding["status"] == "fixed":  # not fixed after all; fresh evidence counts as new
                    self.reopen(finding)
                    finding["fixed_on"] = None
                elif finding["status"] == "dismissed":  # the evidence given before stands again
                    finding.update(status="open", closed=None)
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


def paths(item):
    """Compare literal repository paths. Never resolve or open a reported path."""
    names = item.get("paths")
    if not isinstance(names, list) or not names:
        raise ValueError("missing nonempty paths list")
    for name in names:
        if (not isinstance(name, str) or not name.strip() or "\\" in name or ":" in name
                or not name.isprintable()
                or any(part in ("", ".", "..") for part in name.split("/"))):
            raise ValueError("expected repository-relative paths")
    if len(set(names)) != len(names):
        raise ValueError("duplicate path")
    return sorted(names)


class HeldChange(Change):
    """A single decision at the limit, followed by at most one repair."""

    def __init__(self, event, limit):
        super().__init__(event, limit)
        self.problems = []
        self.extra_events = []
        self.final_review = self.decision = self.repair = self.verification = None
        self.plan = {}

    def apply(self, event):
        kind = event["kind"]
        if self.landed:
            raise ValueError("event after landing")
        if kind == "adjudication":
            if self.decision:
                self.problems.append("more than one disposition")
                self.extra_events.append(event)
                return
            self.decision = event
            try:
                self.disposition(event)
            except ValueError as error:
                self.problems.append(str(error))
            return
        if kind == "verification":
            # Retain reported regressions even if the verification cannot clear anything.
            if self.verification or not self.repair:
                self.problems.append("expected one verification after the repair")
            if self.verification:
                self.extra_events.append(event)
            else:
                self.verification = event
            revision = self.known_revision(event)
            for item in entries(event, "findings"):
                self.report(item, revision)
                if holds(item):
                    self.problems.append(f"blocking report during verification: {item['id']}")
            return
        if kind == "revised" and len(self.reviews) >= self.limit:
            if self.repair or not self.plan:
                self.problems.append("revision outside the single permitted repair")
            if self.repair:
                self.extra_events.append(event)
            else:
                self.repair = event
        super().apply(event)

    def review(self, event):
        if len(self.reviews) >= self.limit:
            self.problems.append("additional review beyond the limit")
        elif len(self.reviews) == self.limit - 1:
            self.final_review = event
            if event.get("revision") != self.head or identity(event, "reviewer") in self.authors:
                self.problems.append("last review must be independent and on the held head")
            if event.get("verdict") != "complete" or "findings" not in event:
                self.problems.append("missing or incomplete final verdict or findings list")
                # Partial reports may add findings, but cannot clear earlier ones.
                event = dict(event, fixed=[])
        super().review(event)

    def disposition(self, event):
        if not self.final_review or event.get("review") != self.final_review["id"]:
            raise ValueError("disposition must identify the final review")
        if self.problems:
            return
        outcome = choice(event, "disposition", ("repair", "clear", "reject"))
        decisions = entries(event, "decisions")
        pending = {f["id"] for f in self.unresolved()}
        if "decisions" not in event or {d["id"] for d in decisions} != pending:
            raise ValueError("expected a decision for exactly every open blocking finding")
        plan = {}
        for item in decisions:
            proof(item, required=True)
            if item.get("decision") == "uphold" and outcome == "repair":
                plan[item["id"]] = {"paths": paths(item), "command": text(item, "command")}
        if outcome == "repair" and not plan:
            raise ValueError("repair requires an upheld finding")
        if outcome == "clear" and any(d.get("decision") == "uphold" for d in decisions):
            raise ValueError("cannot clear an upheld finding")
        self.adjudicate(event)
        if not self.adjudications:
            self.problems.append(self.rejected[-1]["reason"])
        elif outcome == "reject":
            self.problems.append("independent disposition rejects the change")
        else:
            self.plan = plan

    def check_repair(self):
        repair = self.repair
        if (not self.plan or repair.get("base") != self.adjudicated
                or repair.get("decision") != self.decision["id"]):
            raise ValueError("repair does not match the adjudicated base and decision")
        if identity(repair, "author") == self.adjudications[0]["by"]:
            raise ValueError("adjudicator authored the repair")
        changed = {item["id"]: paths(item) for item in entries(repair, "changes")}
        if changed != {key: spec["paths"] for key, spec in self.plan.items()}:
            raise ValueError("changed findings or paths differ from the repair plan")

    def check_verification(self):
        event = self.verification
        if event["revision"] != self.head or event.get("repair") != self.repair["id"]:
            self.problems.append("verification must identify the repair and current head")
        try:
            if identity(event, "verifier") in self.authors:
                self.problems.append("an author cannot verify the repair")
        except ValueError as error:
            self.problems.append(str(error))
        if event.get("scope_only") is not True:
            self.problems.append("expected confirmation of scope")
        if "findings" not in event:
            self.problems.append("expected an explicit findings list")
        results = {item["id"]: item for item in entries(event, "results")}
        if results.keys() != self.plan.keys():
            self.problems.append("expected a result for exactly every planned finding")
        # A bad command or missing proof must not mask a reported failure.
        for key, item in results.items():
            try:
                if choice(item, "result", ("passed", "failed")) == "failed":
                    self.problems.append(f"verification failed for {key}")
            except ValueError as error:
                self.problems.append(f"{key}: {error}")
            try:
                command = proof(item, required=True)["command"]
                if key in self.plan and command != self.plan[key]["command"]:
                    self.problems.append(f"wrong verification command for {key}")
            except ValueError as error:
                self.problems.append(f"{key}: {error}")

    def summary(self):
        if self.landed:
            self.problems.append("landing already observed")
        if not self.final_review:
            self.problems.append("missing final review")
        if self.repair:
            try:
                self.check_repair()
            except ValueError as error:
                self.problems.append(str(error))
        if self.repair and self.plan and self.verification:
            try:
                self.check_verification()
            except ValueError as error:
                self.problems.append(str(error))
        check = self.checks.get(self.head, "missing")
        if check == "failed" and self.decision and (self.repair or not self.plan):
            self.problems.append("current head failed checks")
        if self.problems:
            action = "escalate"
        elif not self.decision:
            action = "adjudicate"
        elif self.plan and not self.repair:
            action = "repair"
        elif self.repair and not self.verification:
            action = "verify"
        elif check == "missing":
            action = "check"
        else:
            action = "operator decision"
            if self.verification:
                for item in self.verification["results"]:
                    self.close(self.finding(item), "fixed", identity(self.verification, "verifier"),
                               evidence=proof(item, required=True))
        row = super().summary()
        row.update(recommendation=action, reason=", ".join(self.problems) or HELD_REASONS[action],
                   escalation_owner="operator", review_rounds_remaining=0,
                   required_verification={"checks": "passed on current head", "repair": self.plan,
                                          "independent_scope_and_regression_check": bool(self.plan)},
                   disposition=self.decision, repair=self.repair, verification=self.verification,
                   extra_events=self.extra_events)
        return row


HELD_REASONS = {
    "adjudicate": "missing independent disposition",
    "repair": "one repair limited to the upheld findings and paths",
    "verify": "missing independent scope, regression and targeted check results",
    "check": REASONS["check"],
    "operator decision": REASONS["operator decision"],
}


def route(events, limit=5, *, held_head=None):
    if type(limit) is not int or limit < 1:
        raise ValueError("limit must be a positive integer")
    if held_head is not None:
        text({"head": held_head}, "head")
        if limit != 5:
            raise ValueError("held mode requires the five-round limit")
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
                if held_head is not None and changes:
                    raise ValueError("held mode expects one issue")
                changes[issue] = (Change if held_head is None else HeldChange)(event, limit)
            elif issue not in changes:
                raise ValueError("issue has not started")
            else:
                changes[issue].apply(event)
        except ValueError as error:
            raise ValueError(f"event {key!r}: {error}") from None
    if held_head is not None:
        if not changes:
            raise ValueError("missing held issue")
        change, = changes.values()
        if change.head != held_head:
            change.problems.append("requested head differs from the latest revision")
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
    parser.add_argument("--held", metavar="HEAD", help="trace one held change at its current revision")
    args = parser.parse_args()
    if args.held is not None and args.brief:
        parser.error("--held requires JSON output")
    try:
        result = route(load(args.events), args.limit, held_head=args.held)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    if args.brief:
        for name, row in result["issues"].items():
            held = ", ".join(f"{f['id']} ({f['severity']})" for f in row["unresolved"]) or "none"
            print(f"{name}: {row['recommendation']}; round {row['review_rounds']}; unresolved: {held}")
    else:
        print(json.dumps(result, indent=2))
