"""Report independent finding dispositions for one pinned review export."""
import argparse
import json
from pathlib import Path

from metrics.review_yield.report import canonical, label, unique_events
from review import route
from review.disposition_state.held import handoff
from review.finding_history.ledger import distinct_fields


class AccessDenied(ValueError):
    """Export marked as unavailable to this audience."""


def check_access(value):
    """Refuse the entire input if any record marks access denied or unknown."""
    if isinstance(value, dict):
        if value.get("authorized", True) is not True:
            raise AccessDenied("access unavailable")
        for child in value.values():
            check_access(child)
    elif isinstance(value, list):
        for child in value:
            check_access(child)


def history(events, issue):
    aliases = {}
    selected = []
    for event in unique_events(events):
        check_access(event)
        if label(event, "issue") != issue:
            continue
        kind = route.choice(event, "kind", ("started", "revised", "review", "adjudication",
                                           "verification", "passed", "failed", "landed"))
        if kind != "landed":
            label(event, "revision")
        if kind == "verification":
            # A regression can reopen a hold. Repair results belong to the held router.
            if "fixed" in event:
                raise ValueError("unexpected verification fix")
            event = dict(event, kind="review")
            event = dict(canonical(event, aliases), kind=kind)
        else:
            event = canonical(event, aliases)
        selected.append(event)
    return selected


class Finding:
    def __init__(self, severity):
        self.severity = severity
        self.reports = []
        self.reported_on = set()
        self.retest = None
        self.judgments = []
        self.superseded = []
        self.conflict = False

    def report(self, event, item, independent, position):
        if item["severity"] == "blocker" and self.severity != "blocker":
            self.severity = "blocker"
            self.retest = None
        if any(j["decision"] != "uphold" for j in self.judgments):
            self.conflict = True
        self.reports.append(event["id"])
        self.reported_on.add(event["revision"])
        proof = route.proof(item)
        # A weaker repeat cannot replace the independent reproduction.
        if (independent and proof and item.get("reproducible", True) is True
                and self.severity == item["severity"]):
            if not self.retest or (position >= self.retest["position"]
                                   and self.retest["command"] == proof["command"]):
                self.retest = dict(proof, event=event["id"], position=position)

    def supports_fix(self, item):
        evidence = route.proof(item)
        if not evidence:
            return False
        if "retest_of" not in item and "passed" not in item:
            return True  # Original router format.
        target = self.retest
        return (target is not None and item.get("passed") is True
                and item.get("retest_of") == target["event"]
                and target["command"] == evidence["command"]
                and target["observed"] != evidence["observed"])

    def decide(self, event, decision):
        # Dismissal and a verified fix agree on whether the hold remains.
        if any((j["decision"] == "uphold") != (decision == "uphold") for j in self.judgments):
            self.conflict = True
        self.judgments.append({"event": event["id"], "decision": decision})

    def summary(self):
        status = "unresolved"
        if self.conflict:
            status = "ambiguous"
        elif self.judgments and self.judgments[0]["decision"] != "uphold":
            status = "cleared"
        return dict(status=status, severity=self.severity, reports=self.reports,
                    judgments=self.judgments, superseded=self.superseded)


class Assessment:
    def __init__(self, events, head, eligible):
        # Check roles over the whole PR, including earlier authors and later reviewers.
        authors = {route.identity(e, "author") for e in events if e["kind"] in ("started", "revised")}
        reviewers = {route.identity(e, "reviewer") for e in events if e["kind"] == "review"}
        reviewers.update(route.identity(e, "verifier") for e in events if e["kind"] == "verification")
        self.independent = {route.identity({"name": name}, "name") for name in eligible} - authors
        self.adjudicators = self.independent - reviewers
        self.authors = authors
        self.head = head
        self.latest = next((e["revision"] for e in reversed(events)
                            if e["kind"] in ("started", "revised")), None)
        self.revisions = []
        self.reviews = []
        self.findings = {}
        self.reported = set()
        self.current_reviews = []
        self.adjudications = []
        self.objections = []
        self.ignored = []
        self.gaps = []
        self.landed = False

    def apply(self, event):
        kind = event["kind"]
        if self.landed or (kind == "started") != (not self.revisions):
            raise ValueError("invalid history")
        if kind == "landed":
            self.landed = True
            return
        revision = event["revision"]
        if kind in ("started", "revised"):
            if event.get("authenticated", True) is not True:
                raise ValueError("unattributed revision")
            if revision in self.revisions:
                raise ValueError("reused revision")
            self.revisions.append(revision)
            return
        if revision not in self.revisions:
            raise ValueError("unknown revision")
        current = revision == self.revisions[-1] == self.latest == self.head
        if kind in ("review", "verification"):
            self.review(event, current)
        elif kind == "adjudication":
            self.adjudicate(event, current)

    def review(self, event, current):
        verification = event["kind"] == "verification"
        reviewer = route.identity(event, "verifier" if verification else "reviewer")
        independent = event.get("authenticated", True) is True and reviewer not in self.authors
        reports = route.entries(event, "findings")
        for item in reports:
            route.choice(item, "scope", ("in", "out"))
            severity = route.choice(item, "severity", route.SEVERITIES)
            self.reported.add(item["id"])
            if route.holds(item):
                finding = self.findings.setdefault(item["id"], Finding(severity))
                finding.report(event, item, independent, self.revisions.index(event["revision"]))
        if "findings" not in event:
            self.gaps.append(event["id"])
        if verification:
            return

        self.reviews.append(event)
        verdict = event.get("verdict", "complete")
        complete = ("findings" in event and verdict in ("clean", "changes-requested", "complete")
                    and (verdict != "changes-requested" or bool(reports)))
        if not complete and "findings" in event:
            self.gaps.append(event["id"])
        if current and complete and independent:
            self.current_reviews.append(event["id"])
        for item in route.entries(event, "fixed"):
            finding = self.findings.get(item["id"])
            if not finding:
                if item["id"] not in self.reported:
                    self.gaps.append(event["id"])
                continue
            if not current:
                finding.superseded.append(event["id"])
            elif (independent and complete and reviewer in self.independent and len(self.reviews) <= 5
                  and self.head not in finding.reported_on and finding.supports_fix(item)):
                finding.decide(event, "fixed")
            else:
                self.ignored.append(event["id"])

    def adjudicate(self, event, current):
        decisions = route.entries(event, "decisions")
        actor = route.identity(event, "adjudicator")
        if not current:
            for item in decisions:
                if item["id"] in self.findings:
                    self.findings[item["id"]].superseded.append(event["id"])
            return
        if (actor not in self.adjudicators or len(self.reviews) < 5
                or event.get("authenticated", True) is not True):
            self.ignored.append(event["id"])
            return
        if "decisions" not in event:
            self.gaps.append(event["id"])
            return
        held = "review" in event or "disposition" in event
        if held:
            last = self.reviews[4]
            if (event.get("review") != last["id"] or last["id"] not in self.current_reviews
                    or last.get("verdict") != "complete"
                    or event.get("disposition") not in ("clear", "repair", "reject")):
                self.gaps.append(event["id"])
                return
            if event["disposition"] != "clear":
                self.objections.append(event["id"])
            pending = {key for key, row in self.findings.items() if not row.judgments}
            if not pending.issubset({item["id"] for item in decisions}):
                self.gaps.append(event["id"])
        self.adjudications.append(event["id"])
        for item in decisions:
            decision = route.choice(item, "decision", ("uphold", "dismiss", "fixed"))
            route.text(item, "reason")
            finding = self.findings.get(item["id"])
            if not finding or ((held or decision == "fixed") and not route.proof(item)):
                self.gaps.append(event["id"])
            elif decision == "fixed" and not finding.supports_fix(item):
                self.gaps.append(event["id"])
            else:
                finding.decide(event, decision)

    def summary(self):
        rows = {key: finding.summary() for key, finding in self.findings.items()}
        states = {row["status"] for row in rows.values()}
        missing = []
        if self.latest != self.head:
            missing.append("current_revision")
        if not self.current_reviews and not self.adjudications:
            missing.append("current_review")
        if self.gaps:
            missing.append("incomplete_events")
        if "ambiguous" in states or self.objections:
            status = "ambiguous"
        elif "unresolved" in states or (len(self.reviews) >= 5 and not self.adjudications):
            status = "unresolved"
        elif missing:
            status = "missing"
        else:
            status = "cleared" if rows else "no_blockers"
        needs_decision = None if status == "missing" else status in ("unresolved", "ambiguous")
        return dict(head=self.head, status=status, rounds=len(self.reviews),
                    current_reviews=self.current_reviews, adjudications=self.adjudications,
                    requires_adjudication=needs_decision,
                    findings=rows, missing=missing, incomplete_events=sorted(set(self.gaps)),
                    ignored=sorted(set(self.ignored)), objections=self.objections)


def assess(events, *, issue, head, eligible=(), route_held=False, humans=(), policy=None):
    """Inspect one authorized history. Only held routes consume trusted policy."""
    if policy is not None:
        check_access(policy)
        if not route_held:
            raise ValueError("policy requires held routing")
    label({"issue": issue}, "issue")
    label({"head": head}, "head")
    events = history(events, issue)
    assessment = Assessment(events, head, eligible)
    for event in events:
        assessment.apply(event)
    if route_held:
        return handoff(events, issue, assessment, humans, policy)
    return assessment.summary()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", type=Path, help="authorized router JSON Lines file")
    parser.add_argument("--issue", required=True)
    parser.add_argument("--head", required=True, help="exact current revision from a trusted source")
    parser.add_argument("--eligible", action="append", default=[], help="trusted independent actor (repeatable)")
    parser.add_argument("--route", action="store_true", help="request a held recommendation")
    parser.add_argument("--human", action="append", default=[],
                        help="independently confirmed human adjudicator (repeatable, with --route)")
    parser.add_argument("--policy", type=Path, action="append",
                        help="one trusted held-case policy JSON file (with --route)")
    args = parser.parse_args()
    if args.human and not args.route:
        parser.error("--human requires --route")
    if args.policy and (not args.route or len(args.policy) != 1):
        parser.error("supply one --policy with --route")
    try:
        policy = None
        if args.policy:
            with args.policy[0].open(encoding="utf-8") as stream:
                policy = json.load(stream, object_pairs_hook=distinct_fields)
            if not isinstance(policy, dict):
                parser.error("expected a policy object")
        with args.export.open(encoding="utf-8") as stream:
            events = (json.loads(line, object_pairs_hook=distinct_fields) for line in stream if line.strip())
            result = assess(events, issue=args.issue, head=args.head, eligible=args.eligible,
                            route_held=args.route, humans=args.human, policy=policy)
    except AccessDenied:
        parser.error("export or policy access unavailable")
    except OSError:
        parser.error("cannot read export or policy")
    except (ValueError, RecursionError):
        parser.error("invalid review history, identifiers or policy")
    print(json.dumps(result, indent=2))
    if args.route and result["status"] != "routed":
        raise SystemExit(1)
