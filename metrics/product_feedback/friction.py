"""Group explicit failure observations by stage and capability. Rank them for a person to triage."""
from collections import Counter, defaultdict

from metrics.handoff_audit import inputs
from metrics.handoff_audit.inputs import RowError, fields, key, stream
from metrics.memory import report as memory
from metrics.scorecard import scorecard

from . import sources
from .sources import CAUSES, LOOKUP_GROUP, LOOKUPS, OUTAGE, RESERVED

SCHEMA = "product-feedback/0-draft"
TIERS = ("recurring_product", "recurring_open", "recurring_other", "not_recurring")
UNLABELLED = (None, None)
FOREVER = 2**53 - 1


class Issue:
    """What the exports say about one issue. Everything counts once, however often it was retried."""

    def __init__(self, label, raw, landed, reached, last):
        self.label, self.raw = label, raw
        self.score = scorecard.score_issue(raw, landed, reached, last)
        self.attempts = {n for n, a in raw["attempts"].items() if scorecard.has_run(a)}
        self.assigned = {}  # attempt -> worker
        self.authors = set()  # from the review export
        self.reported = set()  # attempts with a failures record, even an empty one
        self.looked_up = set()  # attempts with a lookup record
        self.memory_off = set()
        self.outages = set()  # attempts that met an outage
        self.clients, self.models = {}, {}
        self.seen = {}  # failure -> attempts and rows
        self.used = set()  # groups this issue is known to have used
        self.rework = {}  # attempt -> revisions a review asked for
        self.strays = False  # some row names an attempt that the job log does not have
        self.partial = False  # some row points to a finding, failure or worker that the exports do not have
        self.unnamed = False  # something failed and no record ties it to a named failure
        self.logged_reviews, self.reviewed = Counter(), Counter()  # minutes in each export
        # Both exports may hold the same checks, so take the larger count and never add.
        self.failed_checks = sum(kind == "failed" for _, kind in raw["checks"])
        self.abandoned = None
        self.outcome = "open"

    def saw(self, failure, source, row, attempt=None):
        seen = self.seen.setdefault(failure, dict(attempts=set(), rows=defaultdict(list)))
        seen["rows"][source].append(row)
        if attempt:
            seen["attempts"].add(attempt)

    @property
    def reviews(self):
        return max(sum(self.logged_reviews.values()), sum(self.reviewed.values()))

    def workers_known(self):
        """Whether the exports name the worker on every attempt they mention."""
        return (bool(self.attempts) and not self.raw["unstarted"] and not self.strays
                and self.attempts <= self.assigned.keys())

    def complete(self):
        """Whether an absent failure means that nobody met it, not that nobody recorded it."""
        if not self.workers_known() or self.reported < self.attempts or self.unnamed or self.partial:
            return False
        if any(None in (self.raw["attempts"][a]["start"], self.raw["attempts"][a]["stop"]) for a in self.attempts):
            return False
        if self.logged_reviews - self.reviewed:  # a review whose findings are not here
            return False
        return self.attempts <= self.looked_up | self.memory_off

    def clear_of(self, failures, group):
        """The issue used the capability, kept complete records and met none of these failures."""
        return failures.isdisjoint(self.seen) and group in self.used and self.complete()

    def in_outage(self, failure):
        """Every sighting came from an attempt that also met an outage."""
        seen = self.seen[failure]
        return not seen["rows"]["reviews"] and seen["attempts"] <= self.outages


def delivery_since(events, name, minute):
    """When the first delivery not yet reopened at this minute completed, or None."""
    reopened = [i for i, (_, e) in enumerate(events)
                if e["issue"] == name and e["kind"] == "reopened" and e["minute"] <= minute]
    start = reopened[-1] if reopened else 0
    rest = [row for i, row in enumerate(events)
            if i >= start or row[1]["issue"] != name or row[1]["kind"] != "accepted"]
    return next((rest[p][1]["minute"] for n, (p, _, _) in inputs.first_acceptances(rest) if n == name), None)


def outcome(issue, name, events, delivered):
    """A reopened delivery stays accepted, as in the handoff audit, unless it was then abandoned."""
    if issue.abandoned:
        row, minute = issue.abandoned
        completed = delivery_since(events, name, minute)
        if completed is not None and completed <= minute:
            raise RowError(f"Invalid labels row {row}.")
        resumed = any(e["issue"] == name and e["kind"] == "started" and e["minute"] > minute for _, e in events)
        if completed is None and not resumed:
            return "abandoned"
    return "accepted" if delivered else "open"


def settle(rows, issue, names, known_names):
    """Keep only the assessments supporting an uncontested cause in cause_labels."""
    workers = names.forms(issue.authors.union(issue.assigned.values()))
    supported, reasons = {}, set()
    for number, row in rows:
        outside = names.outside(row["by"], workers)
        if outside is False:
            reasons.add("self_assessed")
        elif not issue.workers_known():
            reasons.add("worker_unknown")
        elif outside is None:
            reasons.add("name_unverified")
        else:
            evidence = [names.outside(v, known_names) for v in row["evidence"]]
            if any(evidence):
                supported[number] = row
            else:
                reasons.add("name_unverified" if None in evidence else "symptoms_only")
    causes = {r["cause"] for r in supported.values()}
    if len(causes) == 1:
        cause, reason = causes.pop(), None
    else:
        priority = ("name_unverified", "symptoms_only", "worker_unknown", "self_assessed")
        cause = "unknown"
        reason = "contested" if causes else next((r for r in priority if r in reasons), "not_assessed")
        supported.clear()
    return dict(cause=cause, reason=reason, basis=sorted({r["basis"] for r in supported.values()}),
                rows=dict(cause_labels=list(supported), set_aside_labels=[n for n, _ in rows if n not in supported]))


def split(issues, failures, group):
    """Every closed issue falls in exactly one of these."""
    counts = dict(affected=0, clear=0, incomplete=0, use_unknown=0)
    for issue in issues:
        if not failures.isdisjoint(issue.seen):
            counts["affected"] += 1
        elif group not in issue.used:
            counts["use_unknown"] += 1
        else:
            counts["clear" if issue.clear_of(failures, group) else "incomplete"] += 1
    return counts


def rework(issues):
    """Whole-issue totals. Nothing ties them to a single failure."""
    retries = [i.score["retries"] for i in issues]
    return dict(
        retries=memory.known([r["count"] for r in retries]),
        requested_revisions=memory.known([i.rework.get(a) for i in issues for a in i.attempts]),
        failed_checks=sum(i.failed_checks for i in issues),
        reviews=sum(i.reviews for i in issues),
        reopened=sum(i.raw["reopened"] > 0 for i in issues))


def describe(failure, label, issues, group, causes):
    """One failure across the closed issues that recorded it."""
    affected = [i for i in issues if failure in i.seen]
    settled = {i: causes(i, failure) for i in affected}
    product = [i for i in affected if settled[i]["cause"] == "product"]
    during = [i for i in affected if i.in_outage(failure)]
    # Only the outage itself stays in the third tier when it recurs, regardless of cause.
    unexplained = [i for i in affected if settled[i]["cause"] == "unknown"]
    if failure != OUTAGE and len(product) > 1:
        tier, strength = 0, len(product)
    elif failure != OUTAGE and len(product + unexplained) > 1:
        tier, strength = 1, len(product + unexplained)
    else:
        tier, strength = (2 if len(affected) > 1 else 3), len(affected)
    attempts = [(i, a) for i in affected for a in sorted(i.seen[failure]["attempts"])]
    clients = [i.clients.get(a) for i, a in attempts]
    models = [i.models.get(a) for i, a in attempts]
    tally = {c: sum(s["cause"] == c for s in settled.values()) for c in (*CAUSES, "unknown")}
    return (tier, -strength, -len(affected), label), dict(
        failure=label, evidence=TIERS[tier],
        issues=split(issues, {failure}, group),
        counterexamples=[i.label for i in issues if i.clear_of({failure}, group)],
        causes=tally, during_outage=len(during), attempts=len(attempts),
        clients=dict(distinct=len(set(clients) - {None}), missing_attempts=clients.count(None)),
        models=dict(distinct=len(set(models) - {None}), missing_attempts=models.count(None)),
        rework=rework(affected),
        references=[dict(
            issue=i.label, outcome=i.outcome, cause=settled[i]["cause"], reason=settled[i]["reason"],
            basis=settled[i]["basis"],
            rows={s: sorted(set(r)) for s, r in {**i.seen[failure]["rows"], **settled[i]["rows"]}.items() if r})
            for i in affected])


def read_worker_export(project, as_of, names):
    """Validate the bundle the way the audit does and return its issues, rows and gaps."""
    fields(project, ("events",), ("memory", "audit"))
    events = stream(project, "events", scorecard.validate, as_of)
    logged = stream(project, "memory", names.check_memory, as_of)
    audit = stream(project, "audit", inputs.validate, as_of)
    raw, _, landed, reached, last, _ = scorecard.collect([e for _, e in events])
    issues = {n: Issue(f"issue-{i}", row, landed, reached, last)
              for i, (n, row) in enumerate(raw.items(), 1)}
    ran = {(n, a) for n, issue in issues.items() for a in issue.attempts}

    assigned = {key(e) for _, e in logged if e["kind"] == "assigned"}
    for _, e in events:
        if e["kind"] == "review":
            issues[e["issue"]].logged_reviews[e["minute"]] += 1
    for _, e in logged + audit:
        if e["issue"] in issues and key(e) not in ran:
            issues[e["issue"]].strays = True
    joined = ran & assigned
    sidecar = memory.Sidecar()
    for number, e in logged:
        if key(e) in joined:
            try:
                sidecar.add(e, ran)
            except memory.InputError:
                raise RowError(f"Invalid memory row {number}.") from None
    for (name, attempt), row in sidecar.attempts.items():
        issues[name].assigned[attempt] = row["worker"]
        issues[name].models[attempt] = row["model"]
        if row["memory"] == "off":
            issues[name].memory_off.add(attempt)
    # A missing job or assignment leaves a gap, but the issue still met any explicit failure.
    for number, e in logged:
        if e["issue"] not in issues:
            continue
        issue, attempt = issues[e["issue"]], e["attempt"]
        if e["kind"] == "failures":
            issue.reported.add(attempt)
            for failure in dict.fromkeys(e["failures"]):
                issue.saw(failure, "memory", number, attempt)
        elif e["kind"] == "lookup" and (key(e) in ran or e["status"] in LOOKUPS):
            issue.looked_up.add(attempt)
            issue.used.add(LOOKUP_GROUP)
            if e["status"] in LOOKUPS:
                issue.saw(LOOKUPS[e["status"]], "memory", number, attempt)
                if LOOKUPS[e["status"]] == OUTAGE:
                    issue.outages.add(attempt)
    for (name, attempt), (number, e) in sources.outcomes(audit).items():
        if name not in issues:
            continue
        issue = issues[name]
        if e.get("connected") is False:
            issue.saw(OUTAGE, "audit", number, attempt)
            issue.outages.add(attempt)
        if (name, attempt) not in ran:
            continue
        issue.rework[attempt] = e.get("review_rework")
        issue.unnamed |= e.get("failed") is True and not any(
            attempt in s["attempts"] for f, s in issue.seen.items() if f not in RESERVED)
    gaps = dict(memory_rows_without_an_attempt=sum(key(e) not in ran for _, e in logged),
                audit_rows_without_an_attempt=sum(key(e) not in ran for _, e in audit))
    delivered = {n for n, _ in inputs.first_acceptances(events)}
    counts = dict(events=len(events), memory=len(logged), audit=len(audit))
    exported = sources.names_in([e for _, e in events + logged + audit])
    return issues, ran, events, delivered, exported, counts, gaps


def build(project, labels=(), reviews=(), digest=None, as_of=FOREVER, review_limit=5):
    """Join the exports. digest is the project label if audit_export replaced the names."""
    names = sources.Names(digest)
    name, failure_name = names.bundle, names.failure
    issues, ran, events, delivered, exported, counts, gaps = read_worker_export(project, as_of, names)
    findings, review_rows = sources.read_reviews(reviews, as_of, review_limit)
    notes = stream({"labels": list(labels)}, "labels", sources.check_label, as_of)
    by_kind = defaultdict(list)
    for number, row in notes:
        by_kind[row["kind"]].append((number, row))

    def once(kind, parts, value):
        """One label per subject. A second one that disagrees needs a person to settle it."""
        result = {}
        for number, row in by_kind[kind]:
            subject = tuple(row[p] for p in parts)
            if result.setdefault(subject, (number, value(row)))[1] != value(row):
                raise RowError(f"Invalid labels row {number}.")
        return result

    groups = {failure_name(f): v for (f,), (_, v) in
              once("failure", ("failure",), lambda r: (r["stage"], r["capability"])).items()}
    groups.update(dict.fromkeys(RESERVED, LOOKUP_GROUP))
    unmatched = 0

    named = once("finding", ("issue", "finding"), lambda r: r["failure"])
    gaps.update(reviewed_issues_without_events=0, unlabelled_findings=0)
    for source, review in findings.items():
        issue = issues.get(name(source))
        if issue is None:
            gaps["reviewed_issues_without_events"] += 1
            continue
        issue.reviewed, issue.authors = review["reviews"], review["authors"]
        issue.failed_checks = max(issue.failed_checks, review["failed"])
        issue.partial |= not all(names.overlap([a], issue.assigned.values()) for a in issue.authors)
        for finding, row in review["findings"].items():
            label = named.get((source, finding))
            if not row["counts"]:
                continue
            if label is None:
                gaps["unlabelled_findings"] += 1
                issue.unnamed = True
            else:
                for number in row["rows"]:
                    issue.saw(failure_name(label[1]), "reviews", number)
                issue.saw(failure_name(label[1]), "labels", label[0])

    def miss(source, flag):
        """A label about something the exports lack. Its issue cannot be clear."""
        nonlocal unmatched
        unmatched += 1
        if name(source) in issues:
            setattr(issues[name(source)], flag, True)

    for source, finding in named:
        if finding not in findings.get(source, {"findings": ()})["findings"]:
            miss(source, "partial")

    for (issue, attempt), (_, client) in once("client", ("issue", "attempt"), lambda r: r["client"]).items():
        if (name(issue), name(attempt)) in ran:
            issues[name(issue)].clients[name(attempt)] = client
        else:
            miss(issue, "strays")
    for _, row in by_kind["used"]:
        if (name(row["issue"]), name(row["attempt"])) in ran:
            issues[name(row["issue"])].used.add((row["stage"], row["capability"]))
        else:
            miss(row["issue"], "strays")
    for number, row in by_kind["abandoned"]:
        if name(row["issue"]) in issues:
            issues[name(row["issue"])].abandoned = number, row["minute"]
        else:
            miss(row["issue"], "partial")
    assessments = defaultdict(list)
    for number, row in by_kind["cause"]:
        target = issues.get(name(row["issue"]))
        if target and failure_name(row["failure"]) in target.seen:
            assessments[target, failure_name(row["failure"])].append((number, row))
        else:
            miss(row["issue"], "partial")
    gaps["labels_without_a_match"] = unmatched

    for source, issue in issues.items():
        issue.outcome = outcome(issue, source, events, source in delivered)
        # None of these say which failure was behind them, so a named one cannot account for them.
        issue.unnamed |= bool(issue.failed_checks or issue.raw["reopened"] or any(issue.rework.values()))
        for failure in issue.seen:
            # Two failures without a label share no capability, so neither is a denominator for the other.
            if failure in groups:
                issue.used.add(groups[failure])

    # Whatever the inputs already name shows that something went wrong. It cannot show why.
    known_names = names.forms(
        exported | sources.names_in([review_rows, [dict(r, evidence=[]) for _, r in notes]]))

    def causes(issue, failure):
        return settle(assessments[issue, failure], issue, names, known_names)

    closed = [i for i in issues.values() if i.outcome != "open"]
    ranked, labelled = defaultdict(list), {}
    for issue in issues.values():
        for failure in issue.seen:
            labelled.setdefault(failure, len(labelled) + 1)
    for failure, number in labelled.items():
        if any(failure in i.seen for i in closed):
            group = groups.get(failure, UNLABELLED)
            ranked[group].append((number, failure))
    result = []
    for group, members in ranked.items():
        rows = sorted((describe(f, n, closed, group, causes) for n, f in members), key=lambda r: r[0])
        inside = {f for _, f in members}
        affected = split(closed, inside, group)
        for _, row in rows:
            row["failure"] = f"failure-{row['failure']}"
        # The strongest single failure ranks the group. Different failures never add up to a pattern.
        order = (*rows[0][0][:3], -affected["affected"], group[0] or "", group[1] or "")
        result.append((order, dict(
            stage=group[0], capability=group[1], evidence=rows[0][1]["evidence"], issues=affected,
            open_issues=sum(any(groups.get(f, UNLABELLED) == group for f in i.seen)
                            for i in issues.values() if i.outcome == "open"),
            failures=[row for _, row in rows])))
    result.sort(key=lambda r: r[0])
    counts.update(reviews=len(review_rows), labels=len(notes))
    gaps["failures_without_a_group"] = sum(f not in groups for f in labelled)
    return dict(
        schema=SCHEMA, as_of=None if as_of == FOREVER else as_of,
        issues={k: sum(i.outcome == k for i in issues.values()) for k in ("accepted", "abandoned", "open")},
        closed=dict(
            total=len(closed), with_a_named_failure=sum(bool(i.seen) for i in closed),
            recorded_without_failure=sum(not i.seen and i.complete() for i in closed),
            incomplete_without_failure=sum(not i.seen and not i.complete() for i in closed),
            unnamed_failure=sum(i.unnamed for i in closed)),
        open_with_a_named_failure=sum(bool(i.seen) for i in issues.values() if i.outcome == "open"),
        sources=counts, missing_sources=[k for k, v in counts.items() if not v], gaps=gaps,
        ranking=[dict(rank=n, **row) for n, (_, row) in enumerate(result, 1)])
