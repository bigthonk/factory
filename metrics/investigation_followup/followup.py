"""Count later choices in one authorized, frozen follow-up inventory."""
from collections import Counter, defaultdict
from dataclasses import dataclass
import re
from typing import Optional

from experiments.proposal_intake.release import Access, Approval, Result, release
from integrations.exograph import delivery_receipts as receipts
from metrics.decision_gain.evaluate import is_safe_label
from metrics.decision_gain.first_actions import FirstAction
from providers.contract import is_count
from scheduling.exploration.candidate import parse


@dataclass(frozen=True, repr=False)
class Investigation:
    approval: Approval
    result: Result
    current: Access
    writer: str
    completed_at: int
    snapshot: str  # Evidence digest independently pinned to the released reference.


@dataclass(frozen=True, repr=False)
class Task:
    """One eligible task and its preselected first attempt, even if never launched."""
    task_id: str
    attempt_id: str
    result_ref: str
    worker: str
    eligible_at: int
    deadline: int
    task_input_digest: str
    revision: str
    assignment: Optional[str]


@dataclass(frozen=True, repr=False)
class Baseline:
    task_id: str
    task_input_digest: str
    revision: str
    recorded_at: int
    choice: str


@dataclass(frozen=True, repr=False)
class Delivery:
    attempt_id: str
    result_ref: str
    access: Access
    selected: receipts.Spec
    entry: receipts.Entry
    cited_ref: Optional[str] = None


@dataclass(frozen=True, repr=False)
class Observation:
    action_id: str
    first: FirstAction
    acted_at: int
    verified_at: int


@dataclass(frozen=True, repr=False)
class Acceptance:
    action_id: str
    attempt_id: str
    result_ref: str
    revision: str
    choice: str
    by: str
    independent: bool
    reviewed_at: int
    accepted: bool


@dataclass(frozen=True, repr=False)
class Revision:
    revision_id: str
    result_ref: str
    kind: str
    by: str
    recorded_at: int


@dataclass(frozen=True, repr=False)
class Reassessment:
    revision_id: str
    result_ref: str
    action_id: str
    by: str
    independent: bool
    recorded_at: int
    verdict: str


@dataclass(frozen=True, repr=False)
class History:
    """Trusted export authorized for this entire join at readable_at."""
    project: str
    recipient: str
    repository: str
    vault: str
    readable_at: int
    snapshot_at: int
    as_of: int
    revisions: tuple[Revision, ...] = ()
    reviews: tuple[Reassessment, ...] = ()


def _digest(value):
    return type(value) is str and re.fullmatch("[a-f0-9]{64}", value) is not None


def _released(item, access, now):
    return release(item.result, approval=item.approval, current=access, now=now) == {
        "status": "released", "result_ref": item.approval.result_ref}


def _inventory(items, project, recipient, now, snapshot_at):
    results = {}
    requests, approvals, snapshots = set(), set(), set()
    for item in items:
        approval = item.approval
        if (not isinstance(approval, Approval) or approval.recipient != recipient
                or not _released(item, item.current, now)
                or approval.proposal.project != project
                or not is_count(item.completed_at) or item.completed_at > snapshot_at
                or not _digest(item.snapshot) or not is_safe_label(item.writer)):
            return None
        request = parse(approval.proposal.candidate).identity
        if (request in requests or approval.approval_id in approvals
                or approval.result_ref in results or item.snapshot in snapshots):
            return None
        results[approval.result_ref] = item
        requests.add(request)
        approvals.add(approval.approval_id)
        snapshots.add(item.snapshot)
    # A result cannot depend on itself or a result that did not yet exist.
    for item in results.values():
        for source in item.result.sources:
            if source.ref in results and results[source.ref].completed_at >= item.completed_at:
                return None
    return results, requests


def _unique(rows, key):
    """Leave ambiguous evidence missing. Never select the most favorable row."""
    index = {}
    for row in rows:
        name = key(row)
        index[name] = None if name in index else row
    return index


def _delivered(item, task, delivery, repository, vault, max_age, now):
    if not delivery or delivery.result_ref != task.result_ref:
        return False
    spec, entry = delivery.selected, delivery.entry
    if receipts.report(spec, entry, max_age=max_age)["state"] != "confirmed":
        return False
    expected = receipts.worker_entry(repository, vault, task.task_id, task.attempt_id,
                                     received_digest=entry.assignment, origin=entry.origin,
                                     now=entry.entered_at)
    return (entry == expected and spec.assignment == task.assignment
            and spec.evidence == item.snapshot and item.completed_at <= spec.cached_at
            and task.eligible_at <= spec.rendered_at and entry.entered_at <= now
            and _released(item, delivery.access, entry.entered_at))


def _independent(actor, independent, authors):
    return independent is True and is_safe_label(actor) and actor.casefold() not in authors


def _observation_gap(task, delivery, event, authors, ids, targets, now):
    if event is None:
        return "missing_action"
    first = event.first
    if (not is_safe_label(event.action_id) or ids[event.action_id] != 1
            or first.pair_id != task.task_id or first.revision != task.revision
            or first.task_input_digest != task.task_input_digest
            or not is_count(first.ordinal) or first.ordinal != 1
            or not _independent(first.observer_id, first.independent, authors)
            or not is_safe_label(first.observed)):
        return "unverified_action"
    if (not is_count(event.acted_at) or not is_count(event.verified_at)
            or not event.acted_at <= event.verified_at <= now):
        return "unverified_order"
    if event.acted_at <= delivery.entry.entered_at:
        return "action_before_or_at_delivery"
    if event.verified_at > task.deadline:
        return "late_observation"
    if first.checked_before_dispatch is not True:
        return "unverified_check_order"
    if first.observed == "abstain":
        if first.no_batch is not True or first.target_receipt is not None:
            return "unverified_abstention"
    elif (first.no_batch is not False or not _digest(first.target_receipt)
          or targets[first.target_receipt] != 1):
        return "unverified_receipt"
    return None


def _reviewed(task, event, review, authors, now):
    return (review is not None and review.attempt_id == task.attempt_id
            and review.result_ref == task.result_ref and review.revision == task.revision
            and review.choice == event.first.observed and type(review.accepted) is bool
            and _independent(review.by, review.independent, authors)
            and is_count(review.reviewed_at) and event.verified_at <= review.reviewed_at <= now)


def _fraction(n, d):
    return {"count": n, "denominator": d, "rate": n / d if d else None}


def _history_report(history, results, accepted, authors):
    """Index by released result, then decide separately for each accepted action."""
    revisions, latest = {}, {}
    ticks = set()
    for row in history.revisions:
        if (not isinstance(row, Revision) or not is_count(row.recorded_at)
                or type(row.result_ref) is not str or row.result_ref not in results):
            return None
        if row.recorded_at > history.as_of:
            continue
        if (not is_safe_label(row.revision_id) or not is_safe_label(row.by)
                or row.kind not in ("replication", "withdrawal", "correction", "report_copy")
                or row.recorded_at <= results[row.result_ref].completed_at):
            return None
        if row.revision_id in revisions:
            if revisions[row.revision_id] != row:
                return None
            continue
        revisions[row.revision_id] = row
        if row.kind == "report_copy":
            continue
        # A result has one revision in force. Never break ties by input order.
        key = (row.result_ref, row.recorded_at)
        if key in ticks:
            return None
        ticks.add(key)
        previous = latest.get(row.result_ref)
        if previous is None or previous.recorded_at < row.recorded_at:
            latest[row.result_ref] = row

    decisions = defaultdict(set)
    for review in history.reviews:
        if (not isinstance(review, Reassessment) or type(review.result_ref) is not str
                or review.result_ref not in results):
            return None
        revision = latest.get(review.result_ref)
        original = accepted.get(review.action_id) if is_safe_label(review.action_id) else None
        if (not revision or not original or original.result_ref != review.result_ref
                or revision.revision_id != review.revision_id
                or revision.recorded_at <= original.reviewed_at
                or not is_count(review.recorded_at)
                or not revision.recorded_at < review.recorded_at <= history.as_of
                or review.verdict not in ("supported", "reversed")
                or not _independent(review.by, review.independent,
                                    authors | {revision.by.casefold(), original.by.casefold()})):
            continue
        decisions[review.action_id].add(review.verdict)

    counts = Counter()
    for action_id, original in accepted.items():
        revision = latest.get(original.result_ref)
        if not revision or revision.recorded_at <= original.reviewed_at:
            counts["missing_followup"] += 1
        elif len(decisions[action_id]) != 1:
            counts["reopened"] += 1
        else:
            counts[next(iter(decisions[action_id]))] += 1

    resolved = counts["supported"] + counts["reversed"]
    return {
        "status": "measured" if resolved else "missing_data",
        "snapshot_at": history.snapshot_at,
        "as_of": history.as_of,
        "still_supported": counts["supported"],
        "reopened": counts["reopened"],
        "reversed": counts["reversed"],
        "missing_followup": counts["missing_followup"],
        "review_coverage": _fraction(resolved, len(accepted)),
        "reversal_rate": _fraction(counts["reversed"], resolved),
    }


def assess(*, project, recipient, repository, vault, now, max_age, investigations,
           tasks, baselines=(), deliveries=(), observations=(), acceptances=(), history=None):
    """Return aggregate counts only. Authority failures withhold the inventory."""
    if (not all(type(s) is str and s.strip() for s in (project, recipient, repository, vault))
            or not is_safe_label(recipient) or not is_count(now) or not is_count(max_age, 1)):
        return {"status": "withheld"}
    snapshot_at = now
    if history is not None:
        if (not isinstance(history, History)
                or not isinstance(history.revisions, tuple) or not isinstance(history.reviews, tuple)
                or (history.project, history.recipient, history.repository, history.vault)
                != (project, recipient, repository, vault)
                or not is_count(history.readable_at) or history.readable_at != now
                or not is_count(history.snapshot_at) or not is_count(history.as_of)
                or not history.snapshot_at <= history.as_of <= now):
            return {"status": "withheld"}
        snapshot_at = history.snapshot_at
    inventory = _inventory(investigations, project, recipient, now, snapshot_at)
    if inventory is None:
        return {"status": "withheld"}
    results, requests = inventory
    authors = {recipient.casefold()} | {i.writer.casefold() for i in results.values()}
    groups = defaultdict(list)
    attempts = defaultdict(set)
    for task in tasks:
        if (not all(map(is_safe_label, (task.task_id, task.attempt_id, task.revision)))
                or task.worker != recipient or task.result_ref not in results
                or type(task.task_input_digest) is not str
                or not re.fullmatch("sha256:[a-f0-9]{64}", task.task_input_digest)
                or not is_count(task.eligible_at) or not is_count(task.deadline)
                or task.deadline <= task.eligible_at):
            return {"status": "withheld"}
        groups[task.task_id].append(task)
        attempts[task.attempt_id].add(task.task_id)

    plans = _unique(baselines, lambda b: b.task_id)
    entries = defaultdict(list)
    for delivery in deliveries:
        entries[delivery.attempt_id].append(delivery)
    observations = list(observations)
    actions = _unique(observations, lambda o: o.first.attempt_id)
    ids = Counter(o.action_id for o in observations)
    targets = Counter(o.first.target_receipt for o in observations if _digest(o.first.target_receipt))
    reviews = _unique(acceptances, lambda r: r.action_id)

    followed, compared, changed = set(), set(), set()
    counts, gaps, excluded = Counter(), Counter(), Counter()
    accepted = {}
    for task_id, rows in groups.items():
        task = rows[0]
        ref = task.result_ref
        item = results[ref]
        if any(row != task for row in rows) or len(attempts[task.attempt_id]) != 1:
            excluded["ambiguous_task"] += 1
            continue
        if (task_id in requests or task_id in results or item.writer.casefold() == recipient.casefold()
                or any(s.ref == task_id for s in item.result.sources)):
            excluded["circular"] += 1
            continue
        if not item.completed_at < task.eligible_at <= snapshot_at:
            excluded["not_later"] += 1
            continue
        followed.add(ref)
        counts["eligible"] += 1
        handoffs = entries[task.attempt_id]
        if not handoffs or not all(
                _delivered(item, task, d, repository, vault, max_age, snapshot_at) and d == handoffs[0]
                for d in handoffs):
            gaps["unconfirmed_delivery"] += 1
            continue
        delivery = handoffs[0]
        counts["delivered"] += 1
        action = actions.get(task.attempt_id)
        gap = _observation_gap(task, delivery, action, authors, ids, targets, snapshot_at)
        if gap:
            gaps[gap] += 1
            continue
        counts["observed"] += 1
        review = reviews.get(action.action_id)
        if not _reviewed(task, action, review, authors, snapshot_at):
            gaps["unverified_acceptance"] += 1
            continue
        counts["reviewed"] += 1
        if not review.accepted:
            counts["rejected"] += 1
            continue
        counts["accepted"] += 1
        accepted[review.action_id] = review
        if action.first.observed == "abstain":
            counts["warranted_abstention"] += 1
            continue
        plan = plans.get(task_id)
        if (not plan or not is_count(plan.recorded_at) or plan.recorded_at >= item.completed_at
                or plan.task_input_digest != task.task_input_digest or plan.revision != task.revision
                or not is_safe_label(plan.choice)):
            gaps["missing_pre_result_decision"] += 1
            continue
        compared.add(ref)
        if action.first.observed != plan.choice:
            counts["confirmed_change"] += 1
            changed.add(ref)
        else:
            counts["unchanged"] += 1
            if delivery.cited_ref == ref:
                counts["cited_unchanged"] += 1

    comparable = counts["confirmed_change"] + counts["unchanged"]
    report = {
        "status": "measured" if comparable else "missing_data",
        "results_with_eligible_tasks": _fraction(len(followed), len(results)),
        "results_with_change": _fraction(len(changed), len(compared)),
        "duplicate_task_rows": sum(len(rows) - 1 for rows in groups.values()),
        "excluded_tasks": dict(excluded),
        "delivered": _fraction(counts["delivered"], counts["eligible"]),
        "observed": _fraction(counts["observed"], counts["delivered"]),
        "reviewed": _fraction(counts["reviewed"], counts["observed"]),
        "accepted": _fraction(counts["accepted"], counts["reviewed"]),
        "comparable": _fraction(comparable, counts["accepted"]),
        "confirmed_change": _fraction(counts["confirmed_change"], comparable),
        "unchanged": counts["unchanged"],
        "cited_unchanged": counts["cited_unchanged"],
        "warranted_abstention": counts["warranted_abstention"],
        "rejected": counts["rejected"],
        "missing_evidence": _fraction(sum(gaps.values()), counts["eligible"]),
        "gaps": dict(gaps),
    }
    if history is not None:
        report["history"] = _history_report(history, results, accepted, authors)
        if report["history"] is None:
            return {"status": "withheld"}
    return report
