"""Join pre-PR worker signals, classify stuck vs healthy work and compute blocked slot-hours."""
import json
from collections import Counter, defaultdict

from metrics.scorecard import scorecard

from .inputs import PrePrError, SOURCES, load_export

INTERVENTIONS = {
    "none": "No action needed",
    "check_access_boundary": "Verify authorized read access for the denied source before acting",
    "refresh_signals": "Collect fresh observations for missing or stale sources before acting",
    "link_existing_pr": "Verify and add the closing link on the existing unlinked PR instead of restarting",
    "inspect_live_worker": "Inspect the live worker or request a checkpoint; never reclaim while lease is active",
    "reconcile_ownership": "Reconcile conflicting ownership records before dispatching or reclaiming",
    "dispatch_or_unblock_intake": "Check dispatcher capacity, approvals or filters for stalled intake",
    "reclaim_and_requeue": "Release the verified orphaned claim and requeue the issue",
}

STUCK_CLASSIFICATIONS = (
    "orphaned_claim",
    "live_stalled",
    "missing_pr_link",
    "ambiguous_ownership",
)

ALL_CLASSIFICATIONS = (
    "orphaned_claim",
    "live_stalled",
    "missing_pr_link",
    "ambiguous_ownership",
    "stalled_intake",
    "signal_unknown",
    "healthy_long_build",
    "healthy_active",
    "queued_fresh",
    "pr_opened",
    "completed",
)


def _hours(minutes):
    return None if minutes is None else round(minutes / 60.0, 2)


def _fold_prs(pr_events, now):
    """Fold PR lifecycle events strictly per (repo, pr_number) through now."""
    folded = {}
    for event in pr_events:
        if event["minute"] > now:
            continue
        key = (event["repo"], event["pr"])
        row = folded.get(key)
        if row is None:
            row = {
                "repo": event["repo"],
                "pr": event["pr"],
                "state": "open",
                "opened_at": event["minute"],
                "closed_at": None,
                "last_activity_at": event["minute"],
                "issue": event["issue"],
                "link_strength": event["link_strength"],
                "attempt": event.get("attempt"),
                "worker": event.get("worker"),
                "mentions": list(event["mentions"]),
            }
            folded[key] = row
        else:
            row["last_activity_at"] = max(row["last_activity_at"], event["minute"])
            if event["issue"] is not None:
                if row["issue"] is not None and row["issue"] != event["issue"]:
                    raise PrePrError("prs: conflicting issue link on same PR")
                row["issue"] = event["issue"]
                row["link_strength"] = event["link_strength"]
            elif event["link_strength"] != "missing":
                row["link_strength"] = event["link_strength"]
            for field in ("attempt", "worker"):
                val = event.get(field)
                if val is not None:
                    if row[field] is not None and row[field] != val:
                        raise PrePrError(f"prs: conflicting {field} on same PR")
                    row[field] = val
            for mention in event["mentions"]:
                if mention not in row["mentions"]:
                    row["mentions"].append(mention)

        if event["kind"] == "opened":
            row["state"] = "open"
            row["closed_at"] = None
        elif event["kind"] == "closed":
            row["state"] = "closed"
            row["closed_at"] = event["minute"]
        elif event["kind"] == "merged":
            row["state"] = "merged"
            row["closed_at"] = None
    return folded


def _build_attempts(issue, assign_events, lease_events, progress_events, check_events, now,
                    leases_health, obs_leases):
    """Reconstruct ordered attempt timelines for one issue through now."""
    queued_at = None
    completed_at = None
    attempts = {}
    attempt_order = []
    reassignments = 0
    concurrent_assign_conflict = False
    open_assignments = []

    def get_attempt(attempt_id):
        if attempt_id not in attempts:
            attempt_order.append(attempt_id)
            attempts[attempt_id] = {
                "attempt": attempt_id,
                "assigned_at": None,
                "assignment_end_at": None,
                "assignment_end_reason": None,
                "worker": None,
                "slot": None,
                "lease_worker": None,
                "lease_claimed_at": None,
                "last_heartbeat_at": None,
                "lease_expires_at": None,
                "lease_explicit_end_at": None,
                "lease_explicit_end_kind": None,
                "lease_state": "never_claimed",
                "lease_ended_at": None,
                "unassigned_lease": False,
                "worker_mismatch": False,
                "concurrent_overlap_start": None,
                "stage": "intake",
                "last_useful_work_minute": None,
                "last_useful_work_kind": None,
                "active_build_or_check": False,
                "post_expiry_work": False,
                "latest_check": None,
                "checks_seen": 0,
                "progress_seen": 0,
            }
        return attempts[attempt_id]

    for event in assign_events:
        if event["minute"] > now:
            continue
        minute, kind = event["minute"], event["kind"]
        if kind == "queued":
            if queued_at is None:
                queued_at = minute
        elif kind == "assigned":
            aid = event["attempt"]
            row = get_attempt(aid)
            if row["assigned_at"] is not None:
                raise PrePrError("assignments: duplicate assigned event for attempt")
            if open_assignments:
                concurrent_assign_conflict = True
                row["concurrent_overlap_start"] = minute
            row["assigned_at"] = minute
            row["worker"] = event["worker"]
            row["slot"] = event["slot"]
            open_assignments.append(aid)
            completed_at = None
        elif kind == "reassigned":
            aid = event["attempt"]
            row = get_attempt(aid)
            if row["assigned_at"] is not None:
                raise PrePrError("assignments: duplicate assignment for reassigned attempt")
            target = event.get("from_attempt")
            if target is not None:
                if target not in attempts:
                    raise PrePrError("assignments: reassigned from_attempt does not exist")
                prev = attempts[target]
                if prev["assignment_end_at"] is None:
                    prev["assignment_end_at"] = minute
                    prev["assignment_end_reason"] = "reassigned"
                if target in open_assignments:
                    open_assignments.remove(target)
            else:
                for prev_id in list(open_assignments):
                    prev = attempts[prev_id]
                    prev["assignment_end_at"] = minute
                    prev["assignment_end_reason"] = "reassigned"
                open_assignments.clear()
            if open_assignments:
                concurrent_assign_conflict = True
                row["concurrent_overlap_start"] = minute
            row["assigned_at"] = minute
            row["worker"] = event["worker"]
            row["slot"] = event["slot"]
            open_assignments.append(aid)
            reassignments += 1
            completed_at = None
        elif kind == "released":
            aid = event["attempt"]
            if aid not in attempts:
                raise PrePrError("assignments: released unknown attempt")
            row = attempts[aid]
            if row["assignment_end_at"] is None:
                row["assignment_end_at"] = minute
                row["assignment_end_reason"] = event.get("reason", "released")
            if aid in open_assignments:
                open_assignments.remove(aid)
        elif kind == "completed":
            completed_at = minute
            for prev_id in list(open_assignments):
                prev = attempts[prev_id]
                prev["assignment_end_at"] = minute
                prev["assignment_end_reason"] = "completed"
            open_assignments.clear()

    for event in lease_events:
        if event["minute"] > now:
            continue
        aid = event["attempt"]
        row = get_attempt(aid)
        if row["assigned_at"] is None:
            row["unassigned_lease"] = True
            row["slot"] = row["slot"] or event["worker"]
        if row["worker"] is not None and row["worker"] != event["worker"]:
            row["worker_mismatch"] = True
        if row["lease_worker"] is not None and row["lease_worker"] != event["worker"]:
            row["worker_mismatch"] = True
        row["lease_worker"] = event["worker"]
        minute, kind = event["minute"], event["kind"]
        if kind == "claimed":
            if row["lease_claimed_at"] is None:
                row["lease_claimed_at"] = minute
            row["last_heartbeat_at"] = minute
            row["lease_expires_at"] = event["expires_minute"]
            row["lease_explicit_end_at"] = None
            row["lease_explicit_end_kind"] = None
        elif kind == "heartbeat":
            if row["lease_claimed_at"] is None:
                row["lease_claimed_at"] = minute
            row["last_heartbeat_at"] = minute
            if row["lease_expires_at"] is None or event["expires_minute"] > row["lease_expires_at"]:
                row["lease_expires_at"] = event["expires_minute"]
        else:
            row["lease_explicit_end_at"] = minute
            row["lease_explicit_end_kind"] = kind

    # Compute lease state for each attempt.
    leases_fresh = leases_health["status"] == "fresh"
    for row in attempts.values():
        if row["lease_claimed_at"] is None and row["lease_explicit_end_kind"] is None:
            row["lease_state"] = "never_claimed" if leases_fresh else "unknown"
            continue
        if row["lease_explicit_end_kind"] is not None:
            row["lease_state"] = row["lease_explicit_end_kind"]
            row["lease_ended_at"] = row["lease_explicit_end_at"]
            continue
        expires = row["lease_expires_at"]
        if not leases_fresh:
            row["lease_state"] = "unknown"
        elif expires > now:
            row["lease_state"] = "active"
        elif type(obs_leases) is int and expires <= obs_leases:
            row["lease_state"] = "expired"
            row["lease_ended_at"] = expires
        else:
            row["lease_state"] = "unconfirmed_expiry"

    # Join progress events onto attempts.
    build_running = defaultdict(bool)
    for event in progress_events:
        if event["minute"] > now:
            continue
        aid = event["attempt"]
        row = get_attempt(aid)
        if row["assigned_at"] is None and row["lease_claimed_at"] is None:
            row["unassigned_lease"] = True
        row["progress_seen"] += 1
        row["stage"] = event["stage"]
        minute, kind = event["minute"], event["kind"]
        if kind == "build_started":
            build_running[aid] = True
        elif kind == "build_finished":
            build_running[aid] = False
        if kind != "status_ping":
            if row["last_useful_work_minute"] is None or minute >= row["last_useful_work_minute"]:
                row["last_useful_work_minute"] = minute
                row["last_useful_work_kind"] = kind
        if row["lease_ended_at"] is not None and minute > row["lease_ended_at"]:
            row["post_expiry_work"] = True

    # Join check events onto attempts.
    running_checks = defaultdict(dict)
    for event in check_events:
        if event["minute"] > now:
            continue
        aid = event.get("attempt")
        if aid is None:
            # Attach to the single attempt active at this minute if unambiguous.
            active_then = [
                a_id for a_id in attempt_order
                if (attempts[a_id]["assigned_at"] is not None and attempts[a_id]["assigned_at"] <= event["minute"])
                and (attempts[a_id]["assignment_end_at"] is None or event["minute"] <= attempts[a_id]["assignment_end_at"])
            ]
            if len(active_then) == 1:
                aid = active_then[0]
            elif len(attempt_order) == 1:
                aid = attempt_order[0]
            else:
                continue
        row = get_attempt(aid)
        row["checks_seen"] += 1
        minute, kind = event["minute"], event["kind"]
        if row["stage"] == "intake" and row["progress_seen"] == 0:
            row["stage"] = "testing"
        running_checks[aid][event["name"]] = kind == "started"
        row["latest_check"] = {"name": event["name"], "kind": kind, "minute": minute}
        if row["last_useful_work_minute"] is None or minute >= row["last_useful_work_minute"]:
            row["last_useful_work_minute"] = minute
            row["last_useful_work_kind"] = f"check_{kind}"
        if row["lease_ended_at"] is not None and minute > row["lease_ended_at"]:
            row["post_expiry_work"] = True

    for aid, row in attempts.items():
        row["active_build_or_check"] = build_running[aid] or any(running_checks[aid].values())
        if row["last_useful_work_minute"] is None:
            if row["lease_claimed_at"] is not None:
                row["last_useful_work_minute"] = row["lease_claimed_at"]
                row["last_useful_work_kind"] = "lease_claimed"
            elif row["assigned_at"] is not None:
                row["last_useful_work_minute"] = row["assigned_at"]
                row["last_useful_work_kind"] = "assigned"

    return {
        "issue": issue,
        "queued_at": queued_at,
        "completed_at": completed_at,
        "attempts": attempts,
        "attempt_order": attempt_order,
        "open_assignments": open_assignments,
        "reassignments": reassignments,
        "concurrent_assign_conflict": concurrent_assign_conflict,
    }


def _resolve_prs_for_repo(repo, repo_issues, repo_prs):
    """Associate firm and candidate missing-link PRs strictly within one repository."""
    firm_by_issue = defaultdict(list)
    closed_by_issue = defaultdict(list)
    candidates_by_issue = defaultdict(list)
    ambiguous_pr_issues = defaultdict(list)
    unmatched_prs = []

    attempt_to_issue = {}
    worker_to_pre_pr_issues = defaultdict(set)

    # First pass: identify firm active/merged PRs.
    firm_pr_numbers = set()
    for pr in sorted(repo_prs, key=lambda p: p["pr"]):
        if pr["issue"] is not None and pr["link_strength"] in ("confirmed", "stated"):
            if pr["state"] in ("open", "merged"):
                firm_by_issue[pr["issue"]].append(pr)
                firm_pr_numbers.add(pr["pr"])
            else:
                closed_by_issue[pr["issue"]].append(pr)

    # Build lookup maps for pre-PR issues in this repo.
    for issue, state in repo_issues.items():
        if state["completed_at"] is not None or firm_by_issue[issue]:
            continue
        for aid, att in state["attempts"].items():
            attempt_to_issue[aid] = issue
            for w in (att["worker"], att["lease_worker"]):
                if w:
                    worker_to_pre_pr_issues[w].add(issue)

    # Second pass: match candidate missing-link PRs (open or merged, not firmly linked).
    for pr in sorted(repo_prs, key=lambda p: p["pr"]):
        if pr["pr"] in firm_pr_numbers or pr["state"] == "closed":
            continue
        matched = []
        basis = None
        if pr["issue"] is not None and pr["link_strength"] == "uncertain":
            matched = [pr["issue"]]
            basis = "uncertain_link"
        elif pr["attempt"] and pr["attempt"] in attempt_to_issue:
            matched = [attempt_to_issue[pr["attempt"]]]
            basis = "attempt_match"
        elif pr["mentions"]:
            targets = sorted({m for m in pr["mentions"] if m in repo_issues and not firm_by_issue[m]})
            if targets:
                matched = targets
                basis = "mention_match"
        elif pr["worker"] and worker_to_pre_pr_issues.get(pr["worker"]):
            matched = sorted(worker_to_pre_pr_issues[pr["worker"]])
            basis = "worker_match"

        if len(matched) == 1:
            candidates_by_issue[matched[0]].append({"pr": pr["pr"], "state": pr["state"],
                                                    "opened_at": pr["opened_at"], "basis": basis})
        elif len(matched) > 1:
            for issue in matched:
                ambiguous_pr_issues[issue].append({"pr": pr["pr"], "state": pr["state"],
                                                   "opened_at": pr["opened_at"],
                                                   "basis": f"ambiguous_{basis}",
                                                   "candidates": matched})
        else:
            unmatched_prs.append({"pr": pr["pr"], "state": pr["state"], "opened_at": pr["opened_at"]})

    return firm_by_issue, closed_by_issue, candidates_by_issue, ambiguous_pr_issues, unmatched_prs


def _detect_slot_conflicts(issue_states, now):
    """Detect distinct issues concurrently holding the same slot at now."""
    slot_holders = defaultdict(list)
    for issue, state in sorted(issue_states.items()):
        if state["completed_at"] is not None:
            continue
        for aid in state["open_assignments"]:
            att = state["attempts"][aid]
            if att["slot"] is not None:
                slot_holders[att["slot"]].append((att["assigned_at"], issue, aid))
    conflicting_issues = defaultdict(list)
    conflicting_attempts = set()
    for slot, holders in slot_holders.items():
        distinct_issues = sorted({issue for _, issue, _ in holders})
        if len(distinct_issues) > 1:
            holders.sort()
            # Keep earliest holder; all later overlapping holders conflict on this slot.
            for idx, (assigned_at, issue, aid) in enumerate(holders):
                others = [i for i in distinct_issues if i != issue]
                conflicting_issues[issue].append({"slot": slot, "other_issues": others})
                if idx > 0:
                    conflicting_attempts.add((issue, aid, assigned_at))
    return conflicting_issues, conflicting_attempts


def _signal_intervention(health, required_sources):
    gaps = []
    has_denied = False
    for source in required_sources:
        status = health[source]["status"]
        if status != "fresh":
            gaps.append(f"{source}:{status}")
            if status == "denied":
                has_denied = True
    if not gaps:
        return None, []
    return ("check_access_boundary" if has_denied else "refresh_signals"), gaps


def _historical_blocked_intervals(state, baselines, now, repo_health):
    """Compute recovered blocked slot intervals on closed/reassigned historical attempts."""
    intervals = []  # list of (slot, start, end, attempt_id, reason)
    leases_fresh = repo_health["leases"]["status"] == "fresh"
    for aid in state["attempt_order"]:
        att = state["attempts"][aid]
        if att["assignment_end_at"] is None or att["slot"] is None:
            continue
        end = min(att["assignment_end_at"], now)
        if att["lease_ended_at"] is not None and att["lease_state"] in ("expired", "cancelled"):
            start = att["lease_ended_at"]
            if start < end:
                intervals.append((att["slot"], start, end, aid, "orphaned_before_recovery"))
        elif (leases_fresh and att["lease_state"] == "never_claimed"
              and att["assigned_at"] is not None):
            stall_at = att["assigned_at"] + baselines["intake"]["stall_minutes"]
            if stall_at < end:
                intervals.append((att["slot"], stall_at, end, aid, "stalled_intake_before_recovery"))
    return intervals


def _classify_issue(repo, state, firm_prs, closed_prs, candidate_prs, ambiguous_prs,
                    slot_conflicts, slot_conflict_attempts, repo_health, baselines, now):
    """Classify one issue cleanly and compute its blocked slot intervals."""
    issue = state["issue"]
    attempts = state["attempts"]
    order = state["attempt_order"]
    open_ids = state["open_assignments"]
    active_lease_ids = [aid for aid in order if attempts[aid]["lease_state"] == "active"]
    unassigned_active_leases = [
        aid for aid in active_lease_ids if attempts[aid]["unassigned_lease"]
    ]
    unassigned_expired_leases = [
        aid for aid in order
        if attempts[aid]["unassigned_lease"]
        and attempts[aid]["lease_state"] in ("expired", "cancelled")
    ]
    worker_mismatches = [aid for aid in order if attempts[aid]["worker_mismatch"]]

    # Select primary attempt for display (latest open assignment, else latest active lease, else latest).
    primary_id = (
        open_ids[-1] if open_ids
        else active_lease_ids[-1] if active_lease_ids
        else order[-1] if order
        else None
    )
    primary = attempts[primary_id] if primary_id else None

    stage = primary["stage"] if primary else "intake"
    stage_baseline = baselines[stage]
    progress_fresh = repo_health["progress"]["status"] == "fresh"
    checks_fresh = repo_health["checks"]["status"] == "fresh"
    leases_fresh = repo_health["leases"]["status"] == "fresh"
    assignments_fresh = repo_health["assignments"]["status"] == "fresh"

    if primary is not None:
        last_work_min = primary["last_useful_work_minute"]
        last_work_kind = primary["last_useful_work_kind"]
    else:
        last_work_min = state["queued_at"]
        last_work_kind = "queued" if state["queued_at"] is not None else None

    # Update useful work with firm or candidate PR activity when observed.
    pr_events_for_work = []
    for p in firm_prs:
        pr_events_for_work.append((p["last_activity_at"], "pr_activity"))
    for c in candidate_prs:
        pr_events_for_work.append((c["opened_at"], "pr_opened_unlinked"))
    if pr_events_for_work:
        pr_min, pr_kind = max(pr_events_for_work, key=lambda item: item[0])
        if last_work_min is None or pr_min >= last_work_min:
            last_work_min = pr_min
            last_work_kind = pr_kind

    # Age since useful work is exact only when progress & checks signals are fresh.
    if last_work_min is not None and progress_fresh and checks_fresh and last_work_min <= now:
        age_useful = now - last_work_min
        age_status = "observed"
    elif last_work_min is not None and last_work_min <= now:
        age_useful = None
        age_status = "unverified_signal"
    else:
        age_useful = None
        age_status = "missing"

    if age_useful is None:
        baseline_status = "unknown"
    elif age_useful <= stage_baseline["warn_minutes"]:
        baseline_status = "within_baseline"
    elif age_useful <= stage_baseline["stall_minutes"]:
        baseline_status = "long_within_baseline"
    else:
        baseline_status = "exceeded_baseline"

    # Compute recovered blocked slot intervals from prior closed attempts (e.g. before reassignment).
    recovered_intervals = _historical_blocked_intervals(state, baselines, now, repo_health)
    active_intervals = []
    blocked_time_unknown = False
    reasons = []
    signal_gaps = [
        f"{src}:{repo_health[src]['status']}"
        for src in SOURCES if repo_health[src]["status"] != "fresh"
    ]

    # 1. Terminal completed
    if state["completed_at"] is not None:
        classification = "completed"
        intervention = "none"
        baseline_status = "not_applicable"
        age_useful = None
        age_status = "not_applicable"
        reasons.append("issue completed")

    # 2. Already reached PR stage (firm open or merged PR)
    elif firm_prs:
        classification = "pr_opened"
        intervention = "none"
        baseline_status = "not_applicable"
        age_useful = None
        age_status = "not_applicable"
        reasons.append(f"linked PR #{firm_prs[0]['pr']} ({firm_prs[0]['state']})")

    # 3. Ambiguous ownership (never auto-reclaim!)
    elif (
        len(open_ids) > 1
        or len(active_lease_ids) > 1
        or bool(worker_mismatches)
        or (bool(unassigned_active_leases) and assignments_fresh)
        or (open_ids and active_lease_ids and not set(active_lease_ids).issubset(set(open_ids)))
        or bool(slot_conflicts)
        or bool(ambiguous_prs)
    ):
        classification = "ambiguous_ownership"
        intervention = "reconcile_ownership"
        if len(open_ids) > 1:
            reasons.append(f"multiple concurrent open assignments: {', '.join(open_ids)}")
            if not assignments_fresh:
                blocked_time_unknown = True
            else:
                # Duplicate concurrent assignment slots beyond the earliest open owner.
                for dup_id in open_ids[1:]:
                    dup = attempts[dup_id]
                    start = dup["concurrent_overlap_start"] or dup["assigned_at"]
                    if dup["slot"] and start is not None and start < now:
                        active_intervals.append((dup["slot"], start, now, dup_id, "duplicate_assignment"))
        if len(active_lease_ids) > 1:
            reasons.append(f"multiple active leases: {', '.join(active_lease_ids)}")
            if not leases_fresh:
                blocked_time_unknown = True
            else:
                for dup_id in active_lease_ids[1:]:
                    dup = attempts[dup_id]
                    start = dup["lease_claimed_at"]
                    if dup["slot"] and start is not None and start < now:
                        active_intervals.append((dup["slot"], start, now, dup_id, "duplicate_lease"))
        if open_ids and active_lease_ids and not set(active_lease_ids).issubset(set(open_ids)):
            reasons.append("active lease holder disagrees with open assignment")
            if not (assignments_fresh and leases_fresh):
                blocked_time_unknown = True
            else:
                for extra_id in active_lease_ids:
                    if extra_id not in open_ids:
                        extra = attempts[extra_id]
                        if extra["slot"] and extra["lease_claimed_at"] is not None and extra["lease_claimed_at"] < now:
                            active_intervals.append((extra["slot"], extra["lease_claimed_at"], now, extra_id, "conflicting_lease"))
        if unassigned_active_leases and assignments_fresh:
            reasons.append("active lease has no matching dispatcher assignment")
        if worker_mismatches:
            reasons.append("assignment worker disagrees with lease worker")
        if slot_conflicts:
            reasons.append("slot concurrently claimed by another issue")
            if not assignments_fresh:
                blocked_time_unknown = True
            else:
                for c_issue, c_aid, c_start in slot_conflict_attempts:
                    if c_issue == issue:
                        att = attempts[c_aid]
                        if att["slot"] and c_start is not None and c_start < now:
                            active_intervals.append((att["slot"], c_start, now, c_aid, "shared_slot_conflict"))
        if ambiguous_prs:
            reasons.append("unlinked PR ambiguously matches multiple pre-PR issues")

    # 4. Missing PR link (candidate unlinked/uncertain PR in the same repo)
    elif candidate_prs:
        classification = "missing_pr_link"
        intervention = "link_existing_pr"
        pr_list = ", ".join(f"#{c['pr']} ({c['basis']})" for c in candidate_prs)
        reasons.append(f"candidate unlinked PR in {repo}: {pr_list}")
        # If an assignment remained open after the worker stopped/expired, count blocked slot time
        # only when assignment, lease and PR signals are fresh (never project across stale gaps).
        if primary is not None and primary_id in open_ids and primary["slot"]:
            if not (assignments_fresh and leases_fresh and repo_health["prs"]["status"] == "fresh"):
                blocked_time_unknown = True
            elif primary["lease_state"] in ("expired", "cancelled", "released") and primary["lease_ended_at"] is not None:
                if primary["lease_ended_at"] < now:
                    active_intervals.append((primary["slot"], primary["lease_ended_at"], now,
                                             primary_id, "unreleased_after_unlinked_pr"))
            elif primary["lease_state"] == "unknown":
                blocked_time_unknown = True

    # 5. Live worker with verified active lease (NEVER reclaim!)
    elif primary is not None and primary["lease_state"] == "active":
        req_sources = ("assignments", "progress", "checks") if primary["unassigned_lease"] else ("progress", "checks")
        action, gaps = _signal_intervention(repo_health, req_sources)
        if action:
            classification = "signal_unknown"
            intervention = action
            blocked_time_unknown = True
            reasons.append(f"live lease but unverified signals ({', '.join(gaps)})")
        elif age_useful is not None and age_useful > stage_baseline["stall_minutes"]:
            pr_action, pr_gaps = _signal_intervention(repo_health, ("prs",))
            if pr_action:
                classification = "signal_unknown"
                intervention = pr_action
                blocked_time_unknown = True
                reasons.append(f"live lease past baseline but PR signal unverified ({', '.join(pr_gaps)})")
            else:
                classification = "live_stalled"
                intervention = "inspect_live_worker"
                reasons.append(
                    f"live lease exceeded {stage} stall baseline ({age_useful}m > {stage_baseline['stall_minutes']}m)"
                )
                stall_start = last_work_min + stage_baseline["stall_minutes"]
                if primary["slot"] and stall_start < now:
                    active_intervals.append((primary["slot"], stall_start, now, primary_id, "live_stalled"))
        elif (
            age_useful is not None
            and (age_useful > stage_baseline["warn_minutes"]
                 or (primary["active_build_or_check"] and stage in ("building", "testing")))
        ):
            classification = "healthy_long_build"
            intervention = "none"
            reasons.append(
                f"live heartbeat during {stage} within stall baseline ({age_useful}m <= {stage_baseline['stall_minutes']}m)"
            )
        else:
            classification = "healthy_active"
            intervention = "none"
            reasons.append(f"active worker with live lease in {stage}")

    # 6. Unassigned queued issue (no open assignment and no active/orphaned lease)
    elif not open_ids and not unassigned_expired_leases:
        action, gaps = _signal_intervention(repo_health, ("assignments", "leases", "prs"))
        if action:
            classification = "signal_unknown"
            intervention = action
            if not (assignments_fresh and leases_fresh):
                blocked_time_unknown = True
            reasons.append(f"cannot verify queue intake ({', '.join(gaps)})")
        elif state["queued_at"] is None:
            classification = "signal_unknown"
            intervention = "refresh_signals"
            reasons.append("issue has no open assignment, lease or queued timestamp")
        else:
            intake_age = now - state["queued_at"]
            if intake_age > baselines["intake"]["stall_minutes"]:
                classification = "stalled_intake"
                intervention = "dispatch_or_unblock_intake"
                reasons.append(
                    f"queued {intake_age}m without assignment (> {baselines['intake']['stall_minutes']}m intake baseline)"
                )
            else:
                classification = "queued_fresh"
                intervention = "none"
                reasons.append(f"queued {intake_age}m within intake baseline")

    # 7. Open assignment never claimed a lease
    elif primary is not None and primary["lease_state"] == "never_claimed":
        action, gaps = _signal_intervention(repo_health, ("assignments", "leases", "progress", "prs"))
        if action:
            classification = "signal_unknown"
            intervention = action
            blocked_time_unknown = True
            reasons.append(f"assigned but lease/signal freshness unverified ({', '.join(gaps)})")
        else:
            wait_age = now - primary["assigned_at"]
            if wait_age > baselines["intake"]["stall_minutes"]:
                classification = "stalled_intake"
                intervention = "dispatch_or_unblock_intake"
                reasons.append(
                    f"assigned {wait_age}m ago without lease claim (> {baselines['intake']['stall_minutes']}m intake baseline)"
                )
                stall_start = primary["assigned_at"] + baselines["intake"]["stall_minutes"]
                if primary["slot"] and stall_start < now:
                    active_intervals.append((primary["slot"], stall_start, now, primary_id, "assigned_never_started"))
            else:
                classification = "healthy_active"
                intervention = "none"
                reasons.append(f"recently assigned ({wait_age}m) awaiting initial lease claim")

    # 8. Lease expiry fell in observation lag (unconfirmed expiry) or unknown lease state
    elif primary is not None and primary["lease_state"] in ("unconfirmed_expiry", "unknown"):
        action, gaps = _signal_intervention(repo_health, ("assignments", "leases", "progress", "checks", "prs"))
        classification = "signal_unknown"
        intervention = action or "refresh_signals"
        blocked_time_unknown = True
        if primary["lease_state"] == "unconfirmed_expiry":
            reasons.append("lease deadline fell between last lease observation and now; refresh before reclaiming")
        else:
            reasons.append(f"lease liveness unknown ({', '.join(gaps)})")

    # 9. Expired / lost / cancelled lease with open claim (candidate orphaned claim)
    else:
        action, gaps = _signal_intervention(repo_health, SOURCES)
        if action:
            classification = "signal_unknown"
            intervention = action
            blocked_time_unknown = True
            reasons.append(f"lease inactive but reclaim requires fresh signals ({', '.join(gaps)})")
        elif primary is not None and primary["post_expiry_work"]:
            classification = "live_stalled"
            intervention = "inspect_live_worker"
            blocked_time_unknown = True
            reasons.append("progress or check observed after lease expiry; inspect before reclaiming")
        else:
            classification = "orphaned_claim"
            intervention = "reclaim_and_requeue"
            ended = primary["lease_ended_at"] if primary else None
            reasons.append(
                f"lease {primary['lease_state']} at minute {ended} with no PR and no replacement"
                if primary else "orphaned claim"
            )
            if primary and primary["slot"] and ended is not None and ended < now:
                active_intervals.append((primary["slot"], ended, now, primary_id, "orphaned_claim"))

    # Union per-slot intervals for this issue so overlapping records never double-count.
    def sum_slot_minutes(intervals):
        by_slot = defaultdict(list)
        for slot, start, end, _, _ in intervals:
            if end > start:
                by_slot[slot].append((start, end))
        return sum(scorecard.covered_minutes(spans) for spans in by_slot.values())

    recovered_min = sum_slot_minutes(recovered_intervals)
    active_min = None if blocked_time_unknown else sum_slot_minutes(active_intervals)
    total_min = None if blocked_time_unknown else active_min + recovered_min

    lease_summary = None
    if primary is not None:
        hb = primary["last_heartbeat_at"]
        hb_age = now - hb if (hb is not None and leases_fresh and hb <= now) else None
        lease_summary = {
            "state": primary["lease_state"],
            "worker": primary["lease_worker"] or primary["worker"],
            "last_heartbeat_minute": hb,
            "heartbeat_age_minutes": hb_age,
            "expires_minute": primary["lease_expires_at"],
            "ended_minute": primary["lease_ended_at"],
        }

    record = {
        "issue": issue,
        "repo": repo,
        "classification": classification,
        "intervention": intervention,
        "intervention_guidance": INTERVENTIONS[intervention],
        "safe_to_reclaim": intervention == "reclaim_and_requeue",
        "stage": stage,
        "baseline": dict(stage_baseline),
        "baseline_status": baseline_status,
        "last_useful_work_minute": last_work_min,
        "last_useful_work_kind": last_work_kind,
        "age_since_useful_work_minutes": age_useful,
        "age_status": age_status,
        "current_attempt": primary_id,
        "open_attempts": list(open_ids),
        "slot": primary["slot"] if primary else None,
        "worker": (primary["worker"] or primary["lease_worker"]) if primary else None,
        "lease": lease_summary,
        "active_build_or_check": primary["active_build_or_check"] if primary else False,
        "latest_check": primary["latest_check"] if primary else None,
        "attempts_seen": len(order),
        "reassignments": state["reassignments"],
        "linked_prs": [{"pr": p["pr"], "state": p["state"], "link_strength": p["link_strength"]}
                       for p in firm_prs],
        "closed_prs": [{"pr": p["pr"], "closed_at": p["closed_at"]} for p in closed_prs],
        "candidate_prs": candidate_prs,
        "ambiguous_prs": ambiguous_prs,
        "blocked_slot_minutes": total_min,
        "blocked_slot_hours": _hours(total_min),
        "active_blocked_slot_minutes": active_min,
        "active_blocked_slot_hours": _hours(active_min),
        "recovered_blocked_slot_minutes": recovered_min,
        "recovered_blocked_slot_hours": _hours(recovered_min),
        "signal_gaps": signal_gaps,
        "reasons": reasons,
    }
    return record, active_intervals, recovered_intervals, blocked_time_unknown


def _queue_status(records, repo_health):
    assignments_bad = repo_health["assignments"]["status"] != "fresh"
    counts = Counter(r["classification"] for r in records)
    if assignments_bad or counts["signal_unknown"] > 0:
        return "signal_degraded"
    if any(counts[c] > 0 for c in STUCK_CLASSIFICATIONS):
        return "workers_stuck_pre_pr"
    if counts["stalled_intake"] > 0:
        return "stalled_intake"
    if counts["healthy_active"] + counts["healthy_long_build"] + counts["queued_fresh"] > 0:
        return "healthy_active"
    return "idle_queue"


def _aggregate_slots(active_intervals, recovered_intervals):
    """Union intervals per slot so overlapping claims on a slot are never double-counted."""
    active_by_slot = defaultdict(list)
    recovered_by_slot = defaultdict(list)
    all_by_slot = defaultdict(list)
    raw_total = 0
    for slot, start, end, _, _ in active_intervals:
        if end > start:
            active_by_slot[slot].append((start, end))
            all_by_slot[slot].append((start, end))
            raw_total += end - start
    for slot, start, end, _, _ in recovered_intervals:
        if end > start:
            recovered_by_slot[slot].append((start, end))
            all_by_slot[slot].append((start, end))
            raw_total += end - start

    per_slot = {}
    total_min = active_min = recovered_min = 0
    for slot in sorted(all_by_slot):
        s_total = scorecard.covered_minutes(all_by_slot[slot])
        s_active = scorecard.covered_minutes(active_by_slot[slot])
        s_recovered = scorecard.covered_minutes(recovered_by_slot[slot])
        total_min += s_total
        active_min += s_active
        recovered_min += s_recovered
        per_slot[slot] = {
            "blocked_slot_minutes": s_total,
            "blocked_slot_hours": _hours(s_total),
            "active_blocked_slot_minutes": s_active,
            "active_blocked_slot_hours": _hours(s_active),
            "recovered_blocked_slot_minutes": s_recovered,
            "recovered_blocked_slot_hours": _hours(s_recovered),
        }
    return {
        "blocked_slot_minutes": total_min,
        "blocked_slot_hours": _hours(total_min),
        "active_blocked_slot_minutes": active_min,
        "active_blocked_slot_hours": _hours(active_min),
        "recovered_blocked_slot_minutes": recovered_min,
        "recovered_blocked_slot_hours": _hours(recovered_min),
        "overlap_deducted_minutes": max(0, raw_total - total_min),
        "by_slot": per_slot,
    }


def analyze(data, *, now_override=None, repo_filter=None):
    """Analyze one local v1 pre-PR export and return a structured report."""
    loaded = load_export(data, now_override=now_override)
    repos = loaded["repos"]
    if repo_filter is not None:
        if repo_filter not in repos:
            raise PrePrError("repo filter is not in authorized repositories")
        selected_repos = [repo_filter]
    else:
        selected_repos = list(repos)

    now = loaded["now_minute"]
    baselines = loaded["baselines"]
    streams = loaded["streams"]
    health = loaded["signal_health"]
    obs_minutes = loaded["observed_minutes"]

    # Partition events by repo and issue, respecting selected_repos boundary.
    selected_set = set(selected_repos)
    by_issue = {src: defaultdict(list) for src in ("assignments", "leases", "progress", "checks")}
    issues_by_repo = {repo: set() for repo in selected_repos}
    for src in ("assignments", "leases", "progress", "checks"):
        for event in streams[src]:
            if event["repo"] not in selected_set:
                continue
            by_issue[src][event["issue"]].append(event)
            issues_by_repo[event["repo"]].add(event["issue"])

    prs_by_repo = defaultdict(list)
    folded_prs = _fold_prs(streams["prs"], now)
    for pr in folded_prs.values():
        if pr["repo"] not in selected_set:
            continue
        prs_by_repo[pr["repo"]].append(pr)
        if pr["issue"] is not None:
            issues_by_repo[pr["repo"]].add(pr["issue"])

    # Build per-issue attempt timelines across selected repos.
    all_issue_states = {}
    states_by_repo = {repo: {} for repo in selected_repos}
    for repo in selected_repos:
        for issue in sorted(issues_by_repo[repo]):
            state = _build_attempts(
                issue,
                by_issue["assignments"][issue],
                by_issue["leases"][issue],
                by_issue["progress"][issue],
                by_issue["checks"][issue],
                now,
                health[repo]["leases"],
                obs_minutes[repo]["leases"],
            )
            all_issue_states[issue] = state
            states_by_repo[repo][issue] = state

    slot_conflicts, slot_conflict_attempts = _detect_slot_conflicts(all_issue_states, now)

    issue_reports = {}
    repo_reports = {}
    fleet_active_intervals = []
    fleet_recovered_intervals = []
    fleet_unknown_slots = 0

    for repo in selected_repos:
        firm_map, closed_map, cand_map, amb_map, unmatched = _resolve_prs_for_repo(
            repo, states_by_repo[repo], prs_by_repo[repo]
        )
        repo_records = []
        repo_active = []
        repo_recovered = []
        repo_unknown_slots = 0

        for issue in sorted(states_by_repo[repo]):
            record, act_iv, rec_iv, unknown_slot = _classify_issue(
                repo,
                states_by_repo[repo][issue],
                firm_map[issue],
                closed_map[issue],
                cand_map[issue],
                amb_map[issue],
                slot_conflicts[issue],
                slot_conflict_attempts,
                health[repo],
                baselines,
                now,
            )
            issue_reports[issue] = record
            repo_records.append(record)
            repo_active.extend(act_iv)
            repo_recovered.extend(rec_iv)
            if unknown_slot:
                repo_unknown_slots += 1

        fleet_active_intervals.extend(repo_active)
        fleet_recovered_intervals.extend(repo_recovered)
        fleet_unknown_slots += repo_unknown_slots

        counts = Counter(r["classification"] for r in repo_records)
        slot_summary = _aggregate_slots(repo_active, repo_recovered)
        repo_reports[repo] = {
            "repo": repo,
            "queue_status": _queue_status(repo_records, health[repo]),
            "issues_total": len(repo_records),
            "counts": {k: counts[k] for k in ALL_CLASSIFICATIONS},
            "signal_health": health[repo],
            "blocked_slot_minutes": slot_summary["blocked_slot_minutes"],
            "blocked_slot_hours": slot_summary["blocked_slot_hours"],
            "active_blocked_slot_minutes": slot_summary["active_blocked_slot_minutes"],
            "active_blocked_slot_hours": slot_summary["active_blocked_slot_hours"],
            "recovered_blocked_slot_minutes": slot_summary["recovered_blocked_slot_minutes"],
            "recovered_blocked_slot_hours": slot_summary["recovered_blocked_slot_hours"],
            "overlap_deducted_minutes": slot_summary["overlap_deducted_minutes"],
            "unknown_blocked_issues": repo_unknown_slots,
            "blocked_hours_is_lower_bound": repo_unknown_slots > 0,
            "unmatched_prs": unmatched,
        }

    fleet_counts = Counter(r["classification"] for r in issue_reports.values())
    fleet_slots = _aggregate_slots(fleet_active_intervals, fleet_recovered_intervals)
    repo_statuses = [r["queue_status"] for r in repo_reports.values()]
    if "signal_degraded" in repo_statuses:
        fleet_queue_status = "signal_degraded"
    elif "workers_stuck_pre_pr" in repo_statuses:
        fleet_queue_status = "workers_stuck_pre_pr"
    elif "stalled_intake" in repo_statuses:
        fleet_queue_status = "stalled_intake"
    elif "healthy_active" in repo_statuses:
        fleet_queue_status = "healthy_active"
    else:
        fleet_queue_status = "idle_queue"

    interventions = Counter(
        r["intervention"] for r in issue_reports.values() if r["intervention"] != "none"
    )

    return {
        "version": 1,
        "dry_run": True,
        "now_minute": now,
        "max_source_age": loaded["max_source_age"],
        "lease_ttl": loaded["lease_ttl"],
        "repos": selected_repos,
        "baselines": baselines,
        "deduplicated_events": loaded["deduplicated_events"],
        "summary": {
            "queue_status": fleet_queue_status,
            "issues_total": len(issue_reports),
            "stuck_pre_pr_issues": sum(fleet_counts[c] for c in STUCK_CLASSIFICATIONS),
            "stalled_intake_issues": fleet_counts["stalled_intake"],
            "healthy_pre_pr_issues": (
                fleet_counts["healthy_active"]
                + fleet_counts["healthy_long_build"]
                + fleet_counts["queued_fresh"]
            ),
            "counts": {k: fleet_counts[k] for k in ALL_CLASSIFICATIONS},
            "interventions": dict(sorted(interventions.items())),
            "blocked_slot_minutes": fleet_slots["blocked_slot_minutes"],
            "blocked_slot_hours": fleet_slots["blocked_slot_hours"],
            "active_blocked_slot_minutes": fleet_slots["active_blocked_slot_minutes"],
            "active_blocked_slot_hours": fleet_slots["active_blocked_slot_hours"],
            "recovered_blocked_slot_minutes": fleet_slots["recovered_blocked_slot_minutes"],
            "recovered_blocked_slot_hours": fleet_slots["recovered_blocked_slot_hours"],
            "overlap_deducted_minutes": fleet_slots["overlap_deducted_minutes"],
            "unknown_blocked_issues": fleet_unknown_slots,
            "blocked_hours_is_lower_bound": fleet_unknown_slots > 0,
            "by_slot": fleet_slots["by_slot"],
        },
        "repositories": repo_reports,
        "issues": issue_reports,
    }


def to_json(report):
    return json.dumps(report, indent=2, sort_keys=True) + "\n"


def _fmt_issue_age(row):
    if row["age_status"] == "not_applicable":
        return "-"
    if row["age_since_useful_work_minutes"] is None:
        return "unknown"
    return f"{row['age_since_useful_work_minutes']}m"


def _fmt_issue_blocked(row):
    if row["blocked_slot_hours"] is None:
        return "unknown"
    active = row["active_blocked_slot_hours"]
    recovered = row["recovered_blocked_slot_hours"]
    if recovered and not active:
        return f"0.00h ({recovered:.2f}h rec)"
    if recovered:
        return f"{active:.2f}h (+{recovered:.2f}h rec)"
    return f"{active:.2f}h"


def _fmt_hours(hours, lower_bound=False):
    if hours is None:
        return "unknown"
    prefix = ">=" if lower_bound else ""
    return f"{prefix}{hours:.2f}h"


def to_markdown(report):
    summary = report["summary"]
    lines = [
        "# Pre-PR worker health",
        "",
        f"As of minute {report['now_minute']}. Queue status: `{summary['queue_status']}`. "
        f"Dry-run analysis only; no tasks reclaimed or modified.",
        "",
        f"Issues tracked: {summary['issues_total']} "
        f"(stuck pre-PR: {summary['stuck_pre_pr_issues']}, "
        f"stalled intake: {summary['stalled_intake_issues']}, "
        f"healthy pre-PR: {summary['healthy_pre_pr_issues']}, "
        f"PR opened: {summary['counts']['pr_opened']}, "
        f"signal unknown: {summary['counts']['signal_unknown']}).",
        f"Blocked slot-hours: {_fmt_hours(summary['blocked_slot_hours'], summary['blocked_hours_is_lower_bound'])} "
        f"(active: {summary['active_blocked_slot_hours']:.2f}h, "
        f"recovered: {summary['recovered_blocked_slot_hours']:.2f}h"
        + (f", unknown issues: {summary['unknown_blocked_issues']}" if summary["unknown_blocked_issues"] else "")
        + ").",
        "",
        "## Repositories",
        "",
    ]
    lines += scorecard.table(
        ["Repository", "Queue status", "Issues", "Stuck", "Stalled intake",
         "Blocked slot-hours", "Signal gaps"],
        [
            [
                f"`{repo}`",
                f"`{row['queue_status']}`",
                row["issues_total"],
                sum(row["counts"][c] for c in STUCK_CLASSIFICATIONS),
                row["counts"]["stalled_intake"],
                _fmt_hours(row["blocked_slot_hours"], row["blocked_hours_is_lower_bound"]),
                ", ".join(
                    f"{src}:{info['status']}"
                    for src, info in row["signal_health"].items()
                    if info["status"] != "fresh"
                ) or "none",
            ]
            for repo, row in report["repositories"].items()
        ],
    )
    lines += ["## Issues", ""]
    if report["issues"]:
        lines += scorecard.table(
            ["Issue", "Classification", "Stage", "Age since work", "Baseline (warn/stall)",
             "Lease", "Blocked slot-h", "Smallest safe intervention"],
            [
                [
                    f"`{issue}`",
                    f"`{row['classification']}`",
                    row["stage"],
                    _fmt_issue_age(row),
                    f"{row['baseline']['warn_minutes']}m / {row['baseline']['stall_minutes']}m",
                    row["lease"]["state"] if row["lease"] else "none",
                    _fmt_issue_blocked(row),
                    f"`{row['intervention']}`",
                ]
                for issue, row in report["issues"].items()
            ],
        )
    else:
        lines += ["None.", ""]

    actionable = [
        row for row in report["issues"].values() if row["intervention"] != "none"
    ]
    lines += ["## Recommended interventions", ""]
    if actionable:
        lines += scorecard.table(
            ["Issue", "Intervention", "Safe to reclaim", "Reason"],
            [
                [
                    f"`{row['issue']}`",
                    f"`{row['intervention']}`",
                    "yes" if row["safe_to_reclaim"] else "no",
                    "; ".join(row["reasons"]),
                ]
                for row in actionable
            ],
        )
    else:
        lines += ["No intervention needed.", ""]

    return "\n".join(lines)
