"""Join #162 delivery receipts to queue snapshots without losing held work."""
import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
from typing import Optional

from dispatcher import plan
from integrations.exograph import delivery_receipts
from integrations.exograph.delivery_receipts import Entry, Spec
from integrations.queue_export import export as queue_export
from scheduling.refill import report as refill_report

CLASSIFICATIONS = (
    "awaiting_entry",
    "confirmed_entry",
    "replaced_attempt",
    "failed_launch",
    "insufficient_evidence",
)
RECEIPT_SOURCES = ("specs", "launches", "entries", "releases")
LAUNCH_STATUSES = ("started", "failed")


@dataclass(frozen=True, repr=False)
class SpecRecord:
    """Private association between a queue attempt and its #162 spec receipt."""

    repository: str
    vault: str
    issue: str
    attempt: str
    spec: Optional[Spec]
    reads: tuple[str, ...] = ()
    writes: tuple[str, ...] = ()
    replaces: Optional[str] = None


@dataclass(frozen=True)
class LaunchRecord:
    """Observed launcher outcome for one assignment attempt."""

    repository: str
    issue: str
    attempt: str
    status: str
    launch_id: Optional[str] = None


@dataclass(frozen=True, repr=False)
class EntryRecord:
    """Private association between a worker launch and its #162 ingress receipt."""

    repository: str
    vault: str
    issue: str
    attempt: str
    launch_id: Optional[str]
    entry: Optional[Entry]


@dataclass(frozen=True)
class ReleaseRecord:
    """Authoritative release of a specific attempt's hold."""

    repository: str
    issue: str
    attempt: str
    authority: str
    released_at: int


def source(observed, data, *, complete=True):
    """Wrap one observation feed with its oldest minute and coverage flag."""
    return dict(observed=observed, complete=complete, data=data)


def _name(value, where):
    return plan.names([value], where)[0]


def _optional_name(value, where):
    return None if value is None else _name(value, where)


def _validate_paths(paths, where):
    if not isinstance(paths, (list, tuple)):
        raise ValueError(f"{where}: expected a list or tuple of paths")
    values = list(paths)
    plan.scope(values, where)
    return sorted(set(values))


def _expected_scope(repository, vault, issue, attempt):
    if type(vault) is not str or not vault.strip():
        return None
    probe = delivery_receipts.worker_entry(
        repository, vault, issue, attempt,
        received_digest="0" * 64, origin=None, now=0,
    )
    return None if probe is None else probe.scope


def _valid_spec_for(spec, repository, vault, issue, attempt):
    if not isinstance(spec, Spec) or type(vault) is not str or not vault.strip():
        return False
    probe = delivery_receipts.worker_entry(
        repository, vault, issue, attempt,
        received_digest=spec.assignment, origin=spec, now=spec.rendered_at,
    )
    return delivery_receipts.report(spec, probe, max_age=0)["matches"] is True


def _valid_entry_for(entry, repository, vault, issue, attempt):
    if not isinstance(entry, Entry):
        return False
    scope = _expected_scope(repository, vault, issue, attempt)
    return scope is not None and entry.scope == scope


def _entry_origin_valid(entry, repository, vault, issue, attempt):
    """Return True if an entry's origin spec is valid and rendered at or before entry."""
    if not isinstance(entry, Entry) or not isinstance(entry.origin, Spec):
        return False
    if type(entry.entered_at) is not int or not (0 <= entry.entered_at < 2**53):
        return False
    return (
        _valid_spec_for(entry.origin, repository, vault, issue, attempt)
        and entry.origin.rendered_at <= entry.entered_at
        and entry.origin.assignment == entry.assignment
    )


def _read_receipt_sources(project_receipts, repo, now):
    if not isinstance(project_receipts, dict):
        raise ValueError("expected per-repository receipt sources")
    plan.fields(project_receipts, "receipts", (), RECEIPT_SOURCES)
    data, observed, problems = {}, {}, defaultdict(set)
    for name in RECEIPT_SOURCES:
        feed = project_receipts.get(name)
        observed[name] = None
        if feed is None:
            problems[name].add("missing")
            continue
        plan.fields(feed, name, ("observed", "complete", "data"))
        observed[name] = feed["observed"]
        age_problem = refill_report.problem(refill_report.age(now, observed[name]))
        if type(feed["complete"]) is not bool:
            raise ValueError(f"{name}: expected boolean coverage")
        if feed["data"] is not None:
            if not isinstance(feed["data"], list):
                raise ValueError(f"{name}: expected record list")
            data[name] = feed["data"]
        else:
            problems[name].add("missing")
        if not feed["complete"]:
            problems[name].add("partial")
        if age_problem:
            problems[name].add(age_problem)

    specs = _validate_specs(data.get("specs", []), repo)
    launches = _validate_launches(data.get("launches", []), repo)
    entries = _validate_entries(data.get("entries", []), repo)
    releases = _validate_releases(data.get("releases", []), repo, now, problems)
    return dict(specs=specs, launches=launches, entries=entries, releases=releases), observed, problems


def _validate_specs(rows, repo):
    validated = []
    for row in rows:
        if not isinstance(row, SpecRecord):
            raise ValueError("specs: expected SpecRecord")
        if _name(row.repository, "spec repository") != repo:
            raise ValueError("specs: repository does not match project key")
        _name(row.vault, "spec vault")
        _name(row.issue, "spec issue")
        _name(row.attempt, "spec attempt")
        if row.spec is not None and not isinstance(row.spec, Spec):
            raise ValueError("specs: expected delivery_receipts.Spec or None")
        reads = _validate_paths(row.reads, "spec reads")
        writes = _validate_paths(row.writes, "spec writes")
        replaces = _optional_name(row.replaces, "spec replaces")
        if replaces == row.attempt:
            raise ValueError("specs: attempt cannot replace itself")
        validated.append((row, reads, writes, replaces))
    return validated


def _validate_launches(rows, repo):
    validated = []
    for row in rows:
        if not isinstance(row, LaunchRecord):
            raise ValueError("launches: expected LaunchRecord")
        if _name(row.repository, "launch repository") != repo:
            raise ValueError("launches: repository does not match project key")
        _name(row.issue, "launch issue")
        _name(row.attempt, "launch attempt")
        if row.status not in LAUNCH_STATUSES:
            raise ValueError("launches: unknown launch status")
        _optional_name(row.launch_id, "launch_id")
        validated.append(row)
    return validated


def _validate_entries(rows, repo):
    validated = []
    for row in rows:
        if not isinstance(row, EntryRecord):
            raise ValueError("entries: expected EntryRecord")
        if _name(row.repository, "entry repository") != repo:
            raise ValueError("entries: repository does not match project key")
        _name(row.vault, "entry vault")
        _name(row.issue, "entry issue")
        _name(row.attempt, "entry attempt")
        _optional_name(row.launch_id, "entry launch_id")
        if row.entry is not None and not isinstance(row.entry, Entry):
            raise ValueError("entries: expected delivery_receipts.Entry or None")
        validated.append(row)
    return validated


def _validate_releases(rows, repo, now, problems):
    validated = []
    for row in rows:
        if not isinstance(row, ReleaseRecord):
            raise ValueError("releases: expected ReleaseRecord")
        if _name(row.repository, "release repository") != repo:
            raise ValueError("releases: repository does not match project key")
        _name(row.issue, "release issue")
        _name(row.attempt, "release attempt")
        _name(row.authority, "release authority")
        released_at = plan.integer(row.released_at, "released_at")
        if released_at > now:
            problems["releases"].add("future")
        else:
            validated.append(row)
    return validated


def _group_unique(items, key_fn, equal_fn, choose_fn=None):
    """Group items by key, deduplicating equivalent redeliveries deterministically."""
    by_key, ambiguous = {}, set()
    for item in items:
        key = key_fn(item)
        if key in ambiguous:
            continue
        if key not in by_key:
            by_key[key] = item
        elif not equal_fn(by_key[key], item):
            ambiguous.add(key)
        elif choose_fn is not None:
            by_key[key] = choose_fn(by_key[key], item)
    return by_key, ambiguous


def _choose_earliest_spec(a, b):
    """Pick the earliest rendered_at among equivalent #162 specs (order-independent)."""
    spec_a, spec_b = a[0].spec, b[0].spec
    if isinstance(spec_a, Spec) and isinstance(spec_b, Spec):
        ra = spec_a.rendered_at if type(spec_a.rendered_at) is int else 2**53
        rb = spec_b.rendered_at if type(spec_b.rendered_at) is int else 2**53
        return a if ra <= rb else b
    return a


def _choose_earliest_entry(a, b):
    """Pick the earliest origin.rendered_at among equivalent #162 entries (order-independent)."""
    ea, eb = a.entry, b.entry
    if isinstance(ea, Entry) and isinstance(eb, Entry):
        oa, ob = ea.origin, eb.origin
        if isinstance(oa, Spec) and isinstance(ob, Spec):
            ra = oa.rendered_at if type(oa.rendered_at) is int else 2**53
            rb = ob.rendered_at if type(ob.rendered_at) is int else 2**53
            return a if ra <= rb else b
    return a


def _explicit_replacements(specs_by_key, spec_ambiguous, valid_specs):
    """Validate all explicit replacement cycles, but trust only valid spec replacements."""
    by_issue = defaultdict(dict)
    for (issue, attempt), (_row, _reads, _writes, replaces) in specs_by_key.items():
        if (issue, attempt) in spec_ambiguous or replaces is None:
            continue
        by_issue[issue][attempt] = replaces

    for issue, edges in by_issue.items():
        for start in edges:
            seen, current = {start}, edges[start]
            while current in edges:
                if current in seen:
                    raise ValueError(f"specs: cyclic replacement for {issue!r}")
                seen.add(current)
                current = edges[current]

    trusted = defaultdict(set)
    for (issue, attempt), (_row, _reads, _writes, replaces) in specs_by_key.items():
        if (issue, attempt) in valid_specs and replaces is not None:
            trusted[(issue, replaces)].add(attempt)
    return trusted


def _creates_replacement_cycle(replaced_map, issue, attempt, candidate):
    """Return True if mapping (issue, attempt) -> candidate closes a cycle."""
    current = candidate
    seen = {attempt}
    while current is not None:
        if current in seen:
            return True
        seen.add(current)
        current = replaced_map.get((issue, current))
    return False


def _can_trust_absence(feed_name, observed, problems, *, after_feed=None, min_minute=None):
    if problems.get(feed_name):
        return False
    feed_min = observed.get(feed_name)
    if feed_min is None:
        return False
    if after_feed is not None:
        anchor_min = observed.get(after_feed)
        if anchor_min is None or feed_min < anchor_min:
            return False
    if min_minute is not None and feed_min < min_minute:
        return False
    return True


def _reconcile_repo(repo, project, project_receipts, now, max_age, colliding_launches):
    q_data, q_observed, q_problems = queue_export.observations(project, now)
    base_claims, evidence, expired, _base_without_pr = queue_export.reconcile(
        q_data, now, q_problems,
    )
    queue = q_data.get("queue")
    if queue is not None and not isinstance(queue, dict):
        raise ValueError("expected queue map")
    refill_report.inventory(queue, None, {})
    holds = {i: state for i, state in (queue or {}).items() if state in refill_report.HOLDS}

    r_data, r_observed, r_problems = _read_receipt_sources(project_receipts, repo, now)
    observed = {**q_observed, **r_observed}
    problems = {}
    for bucket in (q_problems, r_problems):
        for key, reasons in bucket.items():
            if reasons:
                problems.setdefault(key, set()).update(reasons)

    # Index queue-snapshot records by (issue, attempt) and issue.
    active_assignments = defaultdict(list)
    expired_assignments = defaultdict(list)
    open_pr_issues = set()
    dispatcher_claim_issues = set()
    for issue, witnesses in evidence.items():
        for witness in witnesses:
            if witness["source"] == "assignments":
                active_assignments[(issue, witness["id"])].append(witness)
            elif witness["source"] == "prs":
                open_pr_issues.add(issue)
            elif witness["source"] == "dispatcher":
                dispatcher_claim_issues.add(issue)
    for row in expired:
        expired_assignments[(row["issue"], row["id"])].append(row)

    tasks_by_issue = {}
    snapshot = q_data.get("dispatcher")
    if snapshot is not None and snapshot.get("tasks"):
        for task in snapshot["tasks"]:
            tasks_by_issue[task["issue"]] = task

    specs_future = "future" in problems.get("specs", ())
    launches_future = "future" in problems.get("launches", ())
    entries_future = "future" in problems.get("entries", ())

    # Group receipt records by (issue, attempt), rejecting conflicting duplicates.
    # For equivalent #162 specs (which ignore rendered_at in equality), pick the earliest rendered_at.
    def _spec_equal(a, b):
        if not (a[0] == b[0] and a[1] == b[1] and a[2] == b[2] and a[3] == b[3]):
            return False
        va = _valid_spec_for(a[0].spec, repo, a[0].vault, a[0].issue, a[0].attempt)
        vb = _valid_spec_for(b[0].spec, repo, b[0].vault, b[0].issue, b[0].attempt)
        return va == vb

    specs_by_key, spec_ambiguous = _group_unique(
        r_data["specs"],
        key_fn=lambda item: (item[0].issue, item[0].attempt),
        equal_fn=_spec_equal,
        choose_fn=_choose_earliest_spec,
    )
    spec_scopes_by_key = defaultdict(lambda: (set(), set()))
    for row, reads, writes, _replaces in r_data["specs"]:
        key = (row.issue, row.attempt)
        spec_scopes_by_key[key][0].update(reads)
        spec_scopes_by_key[key][1].update(writes)
    launches_by_key, launch_ambiguous = _group_unique(
        r_data["launches"],
        key_fn=lambda row: (row.issue, row.attempt),
        equal_fn=lambda a, b: a == b,
    )

    # For equivalent #162 entries (whose origin Spec ignores rendered_at in equality),
    # reject conflicting origin validity as ambiguous and otherwise pick earliest origin.rendered_at.
    def _entry_equal(a, b):
        if a != b:
            return False
        if a.entry is None and b.entry is None:
            return True
        va = _entry_origin_valid(a.entry, repo, a.vault, a.issue, a.attempt)
        vb = _entry_origin_valid(b.entry, repo, b.vault, b.issue, b.attempt)
        return va == vb

    entries_by_key, entry_ambiguous = _group_unique(
        r_data["entries"],
        key_fn=lambda row: (row.issue, row.attempt),
        equal_fn=_entry_equal,
        choose_fn=_choose_earliest_entry,
    )
    releases_by_key = {}
    if not problems.get("releases"):
        for row in r_data["releases"]:
            key = (row.issue, row.attempt)
            prev = releases_by_key.get(key)
            if prev is None or row.released_at >= prev.released_at:
                releases_by_key[key] = row

    # Build valid spec map (excluding future and ambiguous specs).
    valid_specs = {}
    if not specs_future:
        for key, (row, _reads, _writes, _replaces) in specs_by_key.items():
            if key not in spec_ambiguous and _valid_spec_for(
                row.spec, repo, row.vault, row.issue, row.attempt,
            ):
                valid_specs[key] = row.spec

    # Validate explicit replacement cycles on all supplied specs, but trust edges only from valid specs.
    trusted_explicit_replacements = _explicit_replacements(
        specs_by_key, spec_ambiguous, valid_specs,
    )

    # Collect all known attempts and compute expiry cutoffs for EVERY expired assignment.
    # Include all explicitly referenced predecessor keys so a predecessor mentioned only via
    # `replaces` still undergoes handoff and hold checks. An expired assignment with no receipt
    # records can only be omitted when specs, launches, and entries all verify absence at or
    # after max(assignments.observed, lease expires).
    attempt_keys = (
        set(active_assignments)
        | set(specs_by_key)
        | set(launches_by_key)
        | set(entries_by_key)
        | set(trusted_explicit_replacements)
    )
    expired_cutoffs = {}
    omitted_expired = False
    assign_obs = observed.get("assignments")
    for key, rows in expired_assignments.items():
        if assign_obs is not None and not problems.get("assignments"):
            expired_cutoffs[key] = max(assign_obs, *(r["expires"] for r in rows))
        if key in attempt_keys:
            continue
        cutoff = expired_cutoffs.get(key)
        verified_empty = (
            cutoff is not None
            and not problems.get("assignments")
            and all(
                _can_trust_absence(feed, observed, problems, after_feed="assignments", min_minute=cutoff)
                for feed in ("specs", "launches", "entries")
            )
        )
        if verified_empty:
            omitted_expired = True
        else:
            attempt_keys.add(key)

    attempts_by_issue = defaultdict(list)
    for issue, attempt in sorted(attempt_keys):
        attempts_by_issue[issue].append(attempt)

    # Determine replacements per (issue, attempt):
    # 1. Authoritative explicit `replaces` edges from valid specs.
    # 2. Implicit succession ONLY when an expired lease in a valid assignments snapshot is
    #    superseded by a currently active lease, and the assignments snapshot is at least as
    #    recent as every receipt feed mentioning the expired attempt.
    replaced_map = {}
    explicit_replaced_keys = set()
    for issue, attempt_list in attempts_by_issue.items():
        for attempt in attempt_list:
            key = (issue, attempt)
            explicit = sorted(trusted_explicit_replacements.get(key, ()))
            if explicit:
                replaced_map[key] = explicit[-1]
                explicit_replaced_keys.add(key)

    if not problems.get("assignments") and assign_obs is not None:
        for issue, attempt_list in attempts_by_issue.items():
            for attempt in attempt_list:
                key = (issue, attempt)
                if key in replaced_map or key in active_assignments or key not in expired_assignments:
                    continue
                attempt_feed_obs = []
                if key in specs_by_key and not specs_future:
                    attempt_feed_obs.append(observed.get("specs"))
                if key in launches_by_key and not launches_future:
                    attempt_feed_obs.append(observed.get("launches"))
                if key in entries_by_key and not entries_future:
                    attempt_feed_obs.append(observed.get("entries"))
                if any(obs is None or assign_obs < obs for obs in attempt_feed_obs):
                    continue
                candidates = [
                    other for other in attempt_list
                    if other != attempt
                    and (issue, other) in active_assignments
                    and not _creates_replacement_cycle(replaced_map, issue, attempt, other)
                ]
                if candidates:
                    replaced_map[key] = candidates[-1]

    # Index all non-future launch IDs per attempt so collision checks are order-independent
    # even when launch or entry records are ambiguous.
    all_launch_ids_by_key = defaultdict(set)
    if not launches_future:
        for row in r_data["launches"]:
            if row.launch_id is not None:
                all_launch_ids_by_key[(row.issue, row.attempt)].add(row.launch_id)
    if not entries_future:
        for row in r_data["entries"]:
            if row.launch_id is not None:
                all_launch_ids_by_key[(row.issue, row.attempt)].add(row.launch_id)

    prs_future = "future" in problems.get("prs", ())
    prs_absence_verified = not problems.get("prs")

    def _has_open_pr(issue):
        if not prs_future and issue in open_pr_issues:
            return True
        return False if prs_absence_verified else None

    # Classify each attempt and decide whether it preserves a hold.
    attempt_rows = []
    preserved_witnesses = defaultdict(list)
    issue_attempts = defaultdict(list)
    used_feeds_for_hold_removal = set()
    if omitted_expired:
        used_feeds_for_hold_removal.update(("launches", "entries"))

    for issue, attempt in sorted(attempt_keys):
        key = (issue, attempt)
        # Never expose the first retained representative of a future or ambiguous group.
        spec_item = None if (specs_future or key in spec_ambiguous) else specs_by_key.get(key)
        spec_row = None if spec_item is None else spec_item[0]
        launch_row = None if (launches_future or key in launch_ambiguous) else launches_by_key.get(key)
        entry_row = None if (entries_future or key in entry_ambiguous) else entries_by_key.get(key)
        released = key in releases_by_key
        replaced_by = replaced_map.get(key)

        missing_records = []
        reasons = []
        receipt_summary = None

        has_valid_spec = key in valid_specs
        if specs_future:
            reasons.append("future_specs")
        elif key in spec_ambiguous:
            reasons.append("ambiguous_spec")
        elif spec_item is not None and spec_row.spec is not None and not has_valid_spec:
            reasons.append("invalid_spec_receipt")

        has_valid_entry = (
            entry_row is not None
            and _valid_entry_for(entry_row.entry, repo, entry_row.vault, issue, attempt)
        )
        if entries_future:
            reasons.append("future_entries")
        elif key in entry_ambiguous:
            reasons.append("ambiguous_entry")
        elif entry_row is not None and entry_row.entry is not None and not has_valid_entry:
            reasons.append("invalid_entry_receipt")

        launch_id = None
        if launches_future:
            reasons.append("future_launches")
        elif key in launch_ambiguous:
            reasons.append("ambiguous_launch")
        elif launch_row is not None:
            launch_id = launch_row.launch_id
        elif entry_row is not None and entry_row.launch_id is not None:
            launch_id = entry_row.launch_id

        launch_collision = any(
            lid in colliding_launches for lid in all_launch_ids_by_key.get(key, ())
        )
        if launch_collision:
            reasons.append("launch_identity_collision")

        if has_valid_spec and has_valid_entry:
            receipt_summary = delivery_receipts.report(
                valid_specs[key], entry_row.entry, max_age=max_age,
            )

        # Preserve the spec anchor whenever a spec record exists OR the attempt was
        # discovered via an explicit replacement edge in specs, so unanchored negative
        # assertions are rejected.
        spec_anchor = "specs" if (key in specs_by_key or key in explicit_replaced_keys) else None
        expired_untrusted = key in expired_assignments and bool(problems.get("assignments"))
        cutoff = expired_cutoffs.get(key)
        specs_covers_cutoff = (
            not expired_untrusted
            and _can_trust_absence("specs", observed, problems, min_minute=cutoff)
        )
        launches_covers_window = (
            not expired_untrusted
            and _can_trust_absence(
                "launches", observed, problems, after_feed=spec_anchor, min_minute=cutoff,
            )
        )
        entries_verified_absent_after_spec = (
            not expired_untrusted
            and _can_trust_absence(
                "entries", observed, problems, after_feed=spec_anchor, min_minute=cutoff,
            )
        )
        entries_verified_absent_after_launch = (
            entries_verified_absent_after_spec
            and _can_trust_absence(
                "entries", observed, problems, after_feed="launches", min_minute=cutoff,
            )
        )

        # Collect missing-record diagnostics independently of classification and input order.
        if specs_future or (
            key not in spec_ambiguous and (spec_item is None or spec_row.spec is None)
        ):
            missing_records.append("spec")
        if launches_future:
            missing_records.append("launch")
        elif key not in launch_ambiguous:
            if launch_row is None:
                if (entry_row is not None and entry_row.entry is not None) or not launches_covers_window:
                    missing_records.append("launch")
            elif launch_row.status == "failed" and not launches_covers_window:
                missing_records.append("launch")
        if (
            (launch_row is not None and launch_row.status == "started" and launch_row.launch_id is None)
            or (
                entry_row is not None
                and entry_row.entry is not None
                and entry_row.launch_id is None
            )
        ):
            missing_records.append("launch_identity")
        if entries_future:
            missing_records.append("worker_entry")
        elif key not in entry_ambiguous:
            if entry_row is not None and entry_row.entry is None:
                missing_records.append("worker_entry")
            elif entry_row is None:
                has_launch_record = key in launches_by_key and not launches_future
                entry_absence_ok = (
                    entries_verified_absent_after_launch
                    if has_launch_record
                    else entries_verified_absent_after_spec
                )
                if not entry_absence_ok:
                    missing_records.append("worker_entry")

        # Classification decision tree.
        if replaced_by is not None:
            classification = "replaced_attempt"
            reasons.append("superseded_by_retry")
        elif (
            key in spec_ambiguous
            or key in launch_ambiguous
            or key in entry_ambiguous
            or launch_collision
        ):
            classification = "insufficient_evidence"
        elif launch_row is not None and launch_row.status == "failed":
            reasons.append("failed_start")
            if entry_row is not None:
                classification = "insufficient_evidence"
                if entry_row.entry is not None:
                    reasons.append("conflicting_launch_and_entry")
            elif launches_covers_window and entries_verified_absent_after_launch:
                classification = "failed_launch"
            else:
                classification = "insufficient_evidence"
        elif launch_row is not None and launch_row.status == "started":
            if launch_row.launch_id is None:
                classification = "insufficient_evidence"
            elif entry_row is not None and entry_row.entry is not None:
                if entry_row.launch_id is None:
                    classification = "insufficient_evidence"
                elif entry_row.launch_id != launch_row.launch_id:
                    classification = "insufficient_evidence"
                    reasons.append("launch_identity_mismatch")
                elif not has_valid_spec or not has_valid_entry:
                    classification = "insufficient_evidence"
                elif receipt_summary["state"] == "confirmed":
                    classification = "confirmed_entry"
                else:
                    classification = "insufficient_evidence"
                    reasons.append(f"receipt_{receipt_summary['state']}")
            elif entry_row is not None and entry_row.entry is None:
                classification = "insufficient_evidence"
            elif not has_valid_spec:
                classification = "insufficient_evidence"
            elif entries_verified_absent_after_launch:
                classification = "awaiting_entry"
            else:
                classification = "insufficient_evidence"
        else:
            # No launch record observed for this attempt.
            if entry_row is not None and entry_row.entry is not None:
                classification = "insufficient_evidence"
            elif (
                has_valid_spec
                and entry_row is None
                and launches_covers_window
                and entries_verified_absent_after_spec
            ):
                classification = "failed_launch"
                reasons.append("no_launch_observed")
            else:
                classification = "insufficient_evidence"
                if launches_covers_window and not has_valid_spec:
                    reasons.append("no_launch_observed")

        # Hold preservation: preserve until authoritative release.
        # A replaced attempt may hand off its hold ONLY with authoritative succession
        # (explicit valid replacement or a currently active replacing lease) AND complete,
        # fresh, unambiguous, non-colliding evidence covering any spec and expiry cutoff
        # and verifying no launch/entry occurred.
        authoritative_succession = (
            key in explicit_replaced_keys
            or (replaced_by is not None and (issue, replaced_by) in active_assignments)
        )
        safe_replaced_handoff = (
            classification == "replaced_attempt"
            and authoritative_succession
            and specs_covers_cutoff
            and launches_covers_window
            and not problems.get("entries")
            and not expired_untrusted
            and key not in spec_ambiguous
            and key not in launch_ambiguous
            and key not in entry_ambiguous
            and not launch_collision
            and entry_row is None
            and (
                (
                    launch_row is not None
                    and launch_row.status == "failed"
                    and entries_verified_absent_after_launch
                )
                or (
                    launch_row is None
                    and entries_verified_absent_after_spec
                )
            )
        )
        would_hold_without_release = not safe_replaced_handoff
        needs_receipt_hold = not released and would_hold_without_release
        active_in_queue = key in active_assignments
        if safe_replaced_handoff and not active_in_queue:
            used_feeds_for_hold_removal.update(("launches", "entries"))
        if released and would_hold_without_release and not active_in_queue:
            used_feeds_for_hold_removal.add("releases")
        hold_preserved = active_in_queue or needs_receipt_hold

        if hold_preserved:
            spec_reads, spec_writes = spec_scopes_by_key.get(key, (set(), set()))
            spec_reads, spec_writes = set(spec_reads), set(spec_writes)
            if not active_in_queue:
                reads, writes = set(spec_reads), set(spec_writes)
                for row in expired_assignments.get(key, ()):
                    reads.update(row["reads"])
                    writes.update(row["writes"])
                if not reads and not writes and issue in tasks_by_issue:
                    reads.update(tasks_by_issue[issue]["reads"])
                    writes.update(tasks_by_issue[issue]["writes"])
                # Unrelated claims (such as an open PR) cannot establish this attempt's scope.
                if not reads and not writes:
                    problems.setdefault("specs", set()).add("missing_scope")
                preserved_witnesses[issue].append(dict(
                    id=attempt, issue=issue, reads=sorted(reads), writes=sorted(writes),
                    source="receipt_hold", classification=classification,
                ))
            elif spec_reads or spec_writes:
                preserved_witnesses[issue].append(dict(
                    id=attempt, issue=issue, reads=sorted(spec_reads), writes=sorted(spec_writes),
                    source="receipt_hold", classification=classification,
                ))

        attempt_record = dict(
            issue=issue,
            attempt=attempt,
            classification=classification,
            launch_id=launch_id,
            has_open_pr=_has_open_pr(issue),
            replaced_by=replaced_by,
            released=released,
            hold_preserved=hold_preserved,
            missing_records=sorted(set(missing_records)),
            reasons=sorted(set(reasons)),
            receipt=receipt_summary,
        )
        attempt_rows.append(attempt_record)
        issue_attempts[issue].append(attempt_record)

    # Fold preserved holds into claims (each issue reserved once with union of scopes).
    merged_evidence = {issue: list(rows) for issue, rows in evidence.items()}
    for issue, witnesses in preserved_witnesses.items():
        merged_evidence.setdefault(issue, []).extend(witnesses)

    if snapshot is not None and set(merged_evidence).intersection(snapshot["completed"] or []):
        problems.setdefault("dispatcher", set()).add("claimed_and_completed")

    merged_claims = []
    for issue, witnesses in sorted(merged_evidence.items()):
        claim = {"issue": issue}
        for field in ("reads", "writes"):
            claim[field] = sorted({path for row in witnesses for path in row[field]})
        merged_claims.append(claim)

    # Build issue-level reconciliation (every held or attempted issue counted ONCE).
    queue_known = not problems.get("queue") and queue is not None
    reconciled_issues = sorted(
        set(issue_attempts) | dispatcher_claim_issues | open_pr_issues
    )
    issues_audit = {}
    for issue in reconciled_issues:
        rows = issue_attempts.get(issue, [])
        replaced = [r["attempt"] for r in rows if r["classification"] == "replaced_attempt"]
        active_rows = [r for r in rows if r["classification"] != "replaced_attempt"]
        held_active = [r for r in active_rows if r["hold_preserved"]]
        held_replaced = [
            r for r in rows
            if r["classification"] == "replaced_attempt" and r["hold_preserved"]
        ]
        # Prefer attempts that still preserve a hold before falling back to released retries.
        chosen_rows = held_active or held_replaced or active_rows or rows

        if not chosen_rows:
            issue_class = "insufficient_evidence"
            current_attempt = None
            issue_missing = ["attempt", "spec", "launch", "worker_entry"]
        elif len(chosen_rows) == 1:
            issue_class = chosen_rows[0]["classification"]
            current_attempt = chosen_rows[0]["attempt"]
            issue_missing = list(chosen_rows[0]["missing_records"])
        else:
            classes = {r["classification"] for r in chosen_rows}
            issue_class = next(iter(classes)) if len(classes) == 1 else "insufficient_evidence"
            current_attempt = None
            issue_missing = sorted({m for r in chosen_rows for m in r["missing_records"]})

        hold_sources = sorted({w["source"] for w in merged_evidence.get(issue, ())})
        issues_audit[issue] = dict(
            classification=issue_class,
            current_attempt=current_attempt,
            attempts=[r["attempt"] for r in rows],
            held_attempts=[r["attempt"] for r in rows if r["hold_preserved"]],
            replaced_attempts=replaced,
            in_queue=(issue in queue) if queue_known else None,
            held=issue in merged_evidence,
            hold_sources=hold_sources,
            has_open_pr=_has_open_pr(issue),
            missing_records=issue_missing,
        )

    # Assigned without open PR now includes preserved receipt holds too.
    held_without_pr = sorted(
        issue for issue, witnesses in merged_evidence.items()
        if issue not in open_pr_issues
        and any(w["source"] != "prs" for w in witnesses)
    )

    # Build scheduling.refill project input.
    # Inventory depends on queue, dispatcher, assignments, prs, specs, and any auxiliary
    # feed (releases, launches, entries) relied upon to omit or hand off a hold.
    inventory_blocking = {"dispatcher", "assignments", "prs", "specs"}
    has_inventory_problem = any(problems.get(key) for key in inventory_blocking)
    time_keys = ["dispatcher", "assignments", "prs", "specs", *sorted(used_feeds_for_hold_removal)]
    times = [observed[key] for key in time_keys]
    oldest = min(times) if None not in times else None
    refill_snapshot = None
    if not has_inventory_problem and snapshot is not None:
        refill_snapshot = dict(snapshot, claims=merged_claims)
    refill_project = dict(
        target=project["target"],
        dispatcher=refill_snapshot,
        queue=None if problems.get("queue") else queue,
        observed=dict(queue=observed["queue"], dispatcher=oldest),
    )

    attempt_counts = Counter(r["classification"] for r in attempt_rows)
    issue_counts = Counter(row["classification"] for row in issues_audit.values())
    held_rows = [row for row in issues_audit.values() if row["held"]]
    counts = dict(
        issues=dict(
            total=len(issues_audit),
            held=len(held_rows),
            held_in_queue=(sum(1 for row in held_rows if row["in_queue"]) if queue_known else None),
            held_external=(
                sum(1 for row in held_rows if not row["in_queue"]) if queue_known else None
            ),
            **{name: issue_counts[name] for name in CLASSIFICATIONS},
        ),
        attempts=dict(
            total=len(attempt_rows),
            **{name: attempt_counts[name] for name in CLASSIFICATIONS},
        ),
    )

    repo_audit = dict(
        observed=observed,
        problems={key: sorted(reasons) for key, reasons in sorted(problems.items()) if reasons},
        claims=merged_evidence,
        expired=None if problems.get("assignments") else expired,
        holds=None if problems.get("queue") else holds,
        assigned_without_open_pr=held_without_pr,
        attempts=attempt_rows,
        issues=issues_audit,
        counts=counts,
    )
    return refill_project, repo_audit


def _find_launch_collisions(receipts, now):
    """Detect launch_ids claimed by more than one (repository, issue, attempt), ignoring future feeds."""
    owners = defaultdict(set)
    for repo, project_receipts in receipts.items():
        if not isinstance(project_receipts, dict):
            continue
        for feed_name in ("launches", "entries"):
            feed = project_receipts.get(feed_name)
            if not isinstance(feed, dict) or not isinstance(feed.get("data"), list):
                continue
            obs = feed.get("observed")
            if type(obs) is int and obs > now:
                continue
            for row in feed["data"]:
                if isinstance(row, (LaunchRecord, EntryRecord)) and row.launch_id is not None:
                    owners[row.launch_id].add((repo, row.issue, row.attempt))
    return {lid for lid, keys in owners.items() if len(keys) > 1}


def reconcile(bundle, receipts, now, *, max_age=20):
    """Reconcile #162 assignment receipts with queue snapshots and report refill readiness."""
    plan.integer(now, "minute")
    if type(max_age) is not int or not (0 <= max_age < 2**53):
        raise ValueError("max_age: expected whole seconds in [0, 2^53)")
    plan.fields(bundle, "bundle", ("projects",))
    if not isinstance(bundle["projects"], dict) or not bundle["projects"]:
        raise ValueError("expected projects")
    if not isinstance(receipts, dict):
        raise ValueError("expected receipts map")
    extra_repos = sorted(set(receipts) - set(bundle["projects"]))
    if extra_repos:
        raise ValueError(f"receipts for unknown repositories: {extra_repos}")

    colliding_launches = _find_launch_collisions(receipts, now)
    projects, audit_projects = {}, {}
    for repo, project in sorted(bundle["projects"].items()):
        project_receipts = receipts.get(repo, {})
        refill_project, repo_audit = _reconcile_repo(
            repo, project, project_receipts, now, max_age, colliding_launches,
        )
        projects[repo] = refill_project
        audit_projects[repo] = repo_audit

    refill_input = dict(projects=projects)
    planned = refill_report.preview(refill_input, now)
    for repo, row in planned["projects"].items():
        audit_projects[repo]["unknown"] = row["unknown"]
        if row["unknown"]:
            audit_projects[repo]["assigned_without_open_pr"] = None
    audit = dict(minute=now, max_age_seconds=max_age, projects=audit_projects)
    return refill_input, planned, audit


def demo_scenario():
    """Build a synthetic offline scenario covering all five classifications across two repos."""
    from dataclasses import asdict
    import hashlib
    from integrations.exograph.worker_read.snapshot import note_path
    from integrations.queue_export.example import inputs
    from workers.assignment_evidence import demo as evidence_demo

    def wire_digest(request):
        wire = json.dumps(asdict(request), default=sorted).encode("ascii")
        return hashlib.sha256(wire).hexdigest()

    def make_spec(repo, issue, attempt, *, now_sec=100, cached_at=95):
        location = replace(evidence_demo.DOCUMENT.location, note=note_path(repo))
        req = replace(evidence_demo.assignment(attempt, 9, "abstain"), issue=issue)
        prepared, spec = delivery_receipts.create_spec(
            req,
            replace(evidence_demo.QUERY, repository=repo, issue=issue),
            vault="demo",
            document=replace(evidence_demo.DOCUMENT, location=location),
            catalog=evidence_demo.CATALOG,
            review=replace(evidence_demo.REVIEW, repository=repo),
            cached_at=cached_at,
            now=now_sec,
            enabled=True,
        )
        return prepared.request, spec

    def make_entry(repo, issue, attempt, req, origin, *, now_sec=105):
        return delivery_receipts.worker_entry(
            repo, "demo", issue, attempt,
            received_digest=wire_digest(req), origin=origin, now=now_sec,
        )

    apple_repo, berry_repo = "demo/apple", "demo/berry"
    apple = inputs()
    berry = inputs()

    # demo/apple:
    # - work-00: confirmed_entry before first PR (active lease, no PR yet)
    # - work-01: awaiting_entry (spec + started launch, complete entries negative)
    # - work-02: failed_launch (spec + explicit failed start, hold preserved)
    # - work-03: insufficient_evidence (spec + started launch, worker receipt unavailable)
    # - work-04: attempt-4a replaced_attempt (stale spec after retry) + attempt-4b confirmed_entry
    # - work-05: failed_launch with expired lease + authoritative release -> READY in refill
    # - work-06: failed_launch (spec created, launcher never started child, lease expired, NO release) -> HELD
    apple["assignments"]["data"] = [
        dict(id="attempt-0", issue="work-00", reads=[], writes=["parts/0"], expires=65),
        dict(id="attempt-1", issue="work-01", reads=[], writes=["parts/1"], expires=65),
        dict(id="attempt-2", issue="work-02", reads=[], writes=["parts/2"], expires=65),
        dict(id="attempt-3", issue="work-03", reads=[], writes=["parts/3"], expires=65),
        dict(id="attempt-4a", issue="work-04", reads=[], writes=["parts/4"], expires=59),
        dict(id="attempt-4b", issue="work-04", reads=[], writes=["parts/4"], expires=65),
        dict(id="attempt-5", issue="work-05", reads=[], writes=["parts/5"], expires=60),
        dict(id="attempt-6", issue="work-06", reads=[], writes=["parts/6"], expires=60),
    ]
    apple["prs"]["data"] = []

    req0, spec0 = make_spec(apple_repo, "work-00", "attempt-0")
    _, spec1 = make_spec(apple_repo, "work-01", "attempt-1")
    _, spec2 = make_spec(apple_repo, "work-02", "attempt-2")
    _, spec3 = make_spec(apple_repo, "work-03", "attempt-3")
    _, spec4a = make_spec(apple_repo, "work-04", "attempt-4a", now_sec=100)
    req4b, spec4b = make_spec(apple_repo, "work-04", "attempt-4b", now_sec=104)
    _, spec5 = make_spec(apple_repo, "work-05", "attempt-5")
    _, spec6 = make_spec(apple_repo, "work-06", "attempt-6")

    apple_receipts = dict(
        specs=source(60, [
            SpecRecord(apple_repo, "demo", "work-00", "attempt-0", spec0),
            SpecRecord(apple_repo, "demo", "work-01", "attempt-1", spec1),
            SpecRecord(apple_repo, "demo", "work-02", "attempt-2", spec2),
            SpecRecord(apple_repo, "demo", "work-03", "attempt-3", spec3),
            SpecRecord(apple_repo, "demo", "work-04", "attempt-4a", spec4a),
            SpecRecord(apple_repo, "demo", "work-04", "attempt-4b", spec4b, replaces="attempt-4a"),
            SpecRecord(apple_repo, "demo", "work-05", "attempt-5", spec5),
            SpecRecord(apple_repo, "demo", "work-06", "attempt-6", spec6),
        ]),
        launches=source(60, [
            LaunchRecord(apple_repo, "work-00", "attempt-0", "started", "launch-a0"),
            LaunchRecord(apple_repo, "work-01", "attempt-1", "started", "launch-a1"),
            LaunchRecord(apple_repo, "work-02", "attempt-2", "failed", None),
            LaunchRecord(apple_repo, "work-03", "attempt-3", "started", "launch-a3"),
            LaunchRecord(apple_repo, "work-04", "attempt-4b", "started", "launch-a4b"),
            LaunchRecord(apple_repo, "work-05", "attempt-5", "failed", None),
        ]),
        entries=source(60, [
            EntryRecord(apple_repo, "demo", "work-00", "attempt-0", "launch-a0",
                        make_entry(apple_repo, "work-00", "attempt-0", req0, spec0)),
            EntryRecord(apple_repo, "demo", "work-03", "attempt-3", "launch-a3", None),
            EntryRecord(apple_repo, "demo", "work-04", "attempt-4b", "launch-a4b",
                        make_entry(apple_repo, "work-04", "attempt-4b", req4b, spec4b, now_sec=106)),
        ]),
        releases=source(60, [
            ReleaseRecord(apple_repo, "work-05", "attempt-5", "dispatcher", 60),
        ]),
    )

    # demo/berry uses the same issue ID (work-00) and attempt ID (attempt-0), with a failed launch.
    berry["assignments"]["data"] = [
        dict(id="attempt-0", issue="work-00", reads=[], writes=["parts/0"], expires=65),
    ]
    _, berry_spec0 = make_spec(berry_repo, "work-00", "attempt-0")
    berry_receipts = dict(
        specs=source(60, [SpecRecord(berry_repo, "demo", "work-00", "attempt-0", berry_spec0)]),
        launches=source(60, [LaunchRecord(berry_repo, "work-00", "attempt-0", "failed", None)]),
        entries=source(60, []),
        releases=source(60, []),
    )

    bundle = dict(projects={apple_repo: apple, berry_repo: berry})
    receipts = {apple_repo: apple_receipts, berry_repo: berry_receipts}
    return bundle, receipts, 60


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audit", required=True, type=Path, help="new private JSON audit file")
    parser.add_argument("--max-age", type=int, default=20, help="receipt freshness limit in seconds")
    args = parser.parse_args(argv)
    try:
        bundle, receipts, minute = demo_scenario()
        refill_input, _planned, audit = reconcile(bundle, receipts, minute, max_age=args.max_age)
        fd = os.open(args.audit, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            print(json.dumps(audit, sort_keys=True, indent=2), file=out)
    except (ValueError, RecursionError):
        parser.error("invalid reconciliation input or max-age")
    except OSError:
        parser.error("cannot create new audit file")
    print(json.dumps(refill_input, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
