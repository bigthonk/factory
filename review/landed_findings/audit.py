"""Reconcile blocking review reports against an authorized offline landing export."""
import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path

from metrics.review_yield.report import label, unique_events
from review import route
from review.disposition_state import state
from review.finding_history.ledger import distinct_fields


def reference(event):
    return dict(event=event["id"], revision=event["revision"])


def optional_label(record, key):
    return label(record, key) if record.get(key) is not None else None


def landing_chain(landing, head, revisions):
    """Only a complete, attributed chain establishes the revision under audit."""
    if landing is None:
        return None, set(), ["landing"]
    source = optional_label(landing, "head")
    landed = optional_label(landing, "revision")
    changes = landing.get("subsequent")
    if changes is not None and not isinstance(changes, list):
        raise ValueError("invalid change inventory")
    gaps = []
    if not head or source != head:
        gaps.append("landing_head")
    if not landed:
        gaps.append("landing_revision")
    if changes is None:
        gaps.append("subsequent_inventory")
    if landing.get("authenticated", True) is not True:
        gaps.append("authenticated_landing")

    authors = set()
    seen = set(revisions)
    if landed != head and landed in seen:
        raise ValueError("landed an earlier revision")
    if (landed and landed != head) or "author" in landing:
        authors.add(route.identity(landing, "author"))
    seen.add(landed)
    tip = landed
    chain = []
    for change in changes or []:
        revision = label(change, "revision")
        parent = optional_label(change, "parent")
        if revision in seen:
            raise ValueError("reused revision")
        seen.add(revision)
        if not parent or parent != tip or change.get("authenticated", True) is not True:
            gaps.append("subsequent_link")
        authors.add(route.identity(change, "author"))
        chain.append(dict(parent=parent, revision=revision))
        tip = revision
    return dict(event=landing["id"], head=source, revision=landed,
                subsequent=None if changes is None else chain,
                tip=None if gaps else tip), authors, sorted(set(gaps))


def repair_gap(item, finding, tip):
    if tip in finding.reported_on:
        return "newer_revision"
    if item.get("passed") is not True or not finding.supports_fix(item):
        return "linked_passing_retest"
    return None


def disposition_gap(event, finding, tip, eligible):
    """Return the missing evidence for this attempt, without echoing free text."""
    if event.get("revision") != tip or not tip:
        return "current_revision"
    if (event.get("authenticated", True) is not True
            or route.identity(event, "adjudicator") not in eligible):
        return "independent_adjudicator"
    if event.get("report") != finding.reports[-1]:
        return "latest_report"
    if not isinstance(event.get("reason"), str) or not event["reason"].strip():
        return "reason"
    evidence = route.proof(event)
    if not evidence:
        return "evidence"
    if event["decision"] == "dismiss":
        return None
    if event["decision"] == "uphold":
        target = finding.retest["event"] if finding.retest else None
        if event.get("passed") is not False or event.get("retest_of", target) != target:
            return "observed_failure"
        if finding.retest and evidence["command"] != finding.retest["command"]:
            return "original_command"
        return None
    return repair_gap(event, finding, tip)


def reconcile(key, finding, events, attempts, tip, eligible):
    row = finding.summary()
    row["reports"] = [reference(events[report]) for report in finding.reports]
    row["retest_of"] = finding.retest["event"] if finding.retest else None
    row["dispositions"] = []
    outcomes = set()
    conflict = False
    upheld = False
    # Preserve the router's original decisions. A different tree needs fresh evidence.
    for judgment in row.pop("judgments"):
        event = events[judgment["event"]]
        action = judgment["decision"]
        gap = None
        if event["revision"] != tip:
            gap = "current_revision"
        elif event.get("disposition") in ("repair", "reject") and action != "uphold":
            gap = "clear_disposition"
        elif finding.conflict:
            conflict = True
            gap = "conflicting_evidence"
        elif action == "uphold":
            # The router accepts an explanation alone. Require observed failure here.
            upheld = True
            gap = "observed_failure"
        elif action == "fixed":
            items = event["fixed"] if event["kind"] == "review" else event["decisions"]
            gap = repair_gap(next(item for item in items if item["id"] == key), finding, tip)
        row["dispositions"].append(dict(**reference(event), decision=action, missing=gap))
        if not gap:
            outcomes.add(action)
    for event in attempts:
        gap = disposition_gap(event, finding, tip, eligible)
        row["dispositions"].append(dict(event=event["id"], revision=event.get("revision"),
                                        decision=event["decision"], missing=gap))
        if not gap:
            outcomes.add(event["decision"])

    if len(outcomes) > 1 or conflict or (upheld and outcomes - {"uphold"}):
        status = "conflict"
    elif outcomes:
        status = {"fixed": "fixed", "dismiss": "dismissed", "uphold": "outstanding"}[outcomes.pop()]
    else:
        status = "missing"
    row["status"] = status
    if status == "missing" and not row["dispositions"]:
        row["needed"] = "independent_disposition"
    return row


def audit_issue(issue, records, eligible):
    split = next((i for i, event in enumerate(records) if event["kind"] == "landed"), len(records))
    history = state.history(records[:split + 1], issue)
    landing = history[-1] if split < len(records) else None
    revisions = [e["revision"] for e in history if e["kind"] in ("started", "revised")]
    head = revisions[-1] if revisions else None
    chain, authors, gaps = landing_chain(landing, head, revisions)
    # Later authors cannot decide the case, but keep their original review evidence.
    allowed = {route.identity({"name": name}, "name") for name in eligible} - authors
    assessment = state.Assessment(history, head, allowed)
    events = {}
    for event in history:
        events[event["id"]] = event
        assessment.apply(event)

    final = assessment.reviews[-1] if assessment.reviews else None
    if not final or final["id"] not in assessment.current_reviews:
        gaps.append("independent_final_head_review")
    if assessment.gaps:
        gaps.append("incomplete_events")
    if assessment.objections and chain and chain["tip"] == head:
        gaps.append("held_objection")
    attempts = defaultdict(list)
    for event in records[split + 1:]:
        route.choice(event, "kind", ("disposition",))
        route.choice(event, "decision", ("fixed", "dismiss", "uphold"))
        optional_label(event, "revision")
        key = label(event, "finding")
        if key not in assessment.findings:
            raise ValueError("unknown canonical finding")
        attempts[key].append(event)

    tip = chain["tip"] if chain else None
    rows = {key: reconcile(key, finding, events, attempts[key], tip, assessment.adjudicators)
            for key, finding in assessment.findings.items()}
    unresolved = [key for key, row in rows.items() if row["status"] not in ("fixed", "dismissed")]
    status = "reconciled" if rows else "no_blockers"
    if unresolved or gaps:
        status = "unresolved" if unresolved else "missing"
    final_blockers = None
    if final and "findings" in final:
        final_blockers = [item["id"] for item in final["findings"]
                          if item["scope"] == "in" and item["severity"] == "blocker"]
    return dict(status=status, head=head, final_review=reference(final) if final else None,
                final_blockers=final_blockers,
                landing=chain, missing=gaps, incomplete_events=assessment.gaps,
                ignored=assessment.ignored, objections=assessment.objections,
                findings=rows, unresolved=unresolved)


def audit(events, eligible=()):
    """One PR per issue, one access boundary per export."""
    groups = defaultdict(list)
    for event in unique_events(events):
        state.check_access(event)
        route.text(event, "kind")
        groups[label(event, "issue")].append(event)
    if not groups:
        raise ValueError("empty export")
    issues = {key: audit_issue(key, records, eligible) for key, records in groups.items()}
    counts = Counter(row["status"] for case in issues.values() for row in case["findings"].values())
    totals = {key: counts[key] for key in ("fixed", "dismissed", "outstanding", "missing", "conflict")}
    verified = sum(len(case["findings"]) for case in issues.values() if case["status"] == "reconciled")
    totals.update(findings=sum(counts.values()), verified=verified)
    return dict(issues=issues, totals=totals)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", type=Path)
    parser.add_argument("--eligible", action="append", default=[], help="trusted decision maker (repeatable)")
    args = parser.parse_args()
    try:
        with args.export.open(encoding="utf-8") as stream:
            report = audit((json.loads(line, object_pairs_hook=distinct_fields)
                            for line in stream if line.strip()), args.eligible)
    except state.AccessDenied:
        parser.error("export access unavailable")
    except (OSError, ValueError, RecursionError):
        parser.error("unreadable or invalid landing export")
    print(json.dumps(report, indent=2))
