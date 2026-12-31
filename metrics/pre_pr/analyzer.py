"""Join pre-PR worker signals, classify stuck vs healthy work and compute blocked slot-hours."""
import json
from collections import Counter, defaultdict

from metrics.scorecard import scorecard

from .inputs import PrePrError, SOURCES, load_export

INTERVENTIONS = {
    "none": "No action needed",
    "check_access_boundary": "Verify authorized read access for the denied source before acting",
    "refresh_signals": "Collect fresh observations for missing, stale or lagging sources before acting",
    "link_existing_pr": "Verify and add the closing link on the existing unlinked PR instead of restarting",
    "inspect_live_worker": "Inspect the live worker or request a checkpoint; never reclaim while lease or work is active",
    "reconcile_ownership": "Reconcile conflicting ownership or lease records before dispatching or reclaiming",
    "dispatch_or_unblock_intake": "Check dispatcher capacity, approvals or filters for stalled intake",
    "reclaim_and_requeue": "Revalidate lease state atomically against the lease store, then release the orphaned claim and requeue",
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
    unidentified = defaultdict(list)
    for event in pr_events:
        if event["minute"] > now:
            continue
        time_known = event.get("time_known", True)
        if event["kind"] == "unidentified_link":
            unidentified[event["repo"]].append({
                "repo": event["repo"],
                "issue": event["issue"],
                "opened_at": event["minute"] if time_known else None,
                "last_activity_at": event["minute"] if time_known else None,
            })
            continue
        key = (event["repo"], event["pr"])
        row = folded.get(key)
        if row is None:
            row = {
                "repo": event["repo"],
                "pr": event["pr"],
                "state": "open",
                "opened_at": event["minute"] if (time_known and event["kind"] != "closed") else None,
                "closed_at": None,
                "merged_at": event["minute"] if (time_known and event["kind"] == "merged") else None,
                "last_activity_at": event["minute"] if time_known else None,
                "issue": event["issue"],
                "link_strength": event["link_strength"],
                "attempt": event.get("attempt"),
                "worker": event.get("worker"),
                "mentions": list(event["mentions"]),
            }
            folded[key] = row
        else:
            if time_known:
                if row["last_activity_at"] is None or event["minute"] > row["last_activity_at"]:
                    row["last_activity_at"] = event["minute"]
                if row["opened_at"] is None and event["kind"] != "closed":
                    row["opened_at"] = event["minute"]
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
            row["closed_at"] = event["minute"] if time_known else None
        elif event["kind"] == "merged":
            row["state"] = "merged"
            row["closed_at"] = None
            row["merged_at"] = event["minute"] if time_known else None
    return folded, unidentified


def _after_lease_end(att, minute):
    # An undated cancellation or completion supplies no exact end for accounting.
    # Work beyond the last deadline is still evidence against releasing the slot.
    end = att["lease_ended_at"] if att["lease_end_time_known"] else att["lease_expires_at"]
    return end is not None and minute >= end


def _build_attempts(issue, assign_events, lease_events, progress_events, check_events, now,
                    leases_health, obs_leases):
    """Reconstruct ordered attempt timelines for one issue through now."""
    queued_at = None
    reopened_at = None
    completed_at = None
    attempts = {}
    attempt_order = []
    reassignments = 0
    open_assignments = []
    ambiguous_checks = []
    ambiguous_running_checks = defaultdict(int)
    ambiguous_post_expiry_check = False

    def get_attempt(attempt_id):
        if attempt_id not in attempts:
            attempt_order.append(attempt_id)
            attempts[attempt_id] = {
                "attempt": attempt_id,
                "assigned_at": None,
                "assignment_end_at": None,
                "assignment_end_reason": None,
                "missing_start": False,
                "worker": None,
                "slot": None,
                "lease_worker": None,
                "lease_claimed_at": None,
                "last_heartbeat_at": None,
                "lease_expires_at": None,
                "lease_explicit_end_at": None,
                "lease_explicit_end_kind": None,
                "lease_end_time_known": True,
                "lease_conflict": False,
                "lease_state": "never_claimed",
                "lease_ended_at": None,
                "unassigned_lease": False,
                "unassigned_activity": False,
                "unleased_activity": False,
                "worker_mismatch": False,
                "concurrent_overlap_start": None,
                "stage": "intake",
                "last_useful_work_minute": None,
                "last_useful_work_kind": None,
                "work_timeline": [],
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
            if queued_at is None or not open_assignments:
                queued_at = minute
        elif kind == "reopened":
            reopened_at = minute
            completed_at = None
            queued_at = minute
        elif kind == "assigned":
            aid = event["attempt"]
            row = get_attempt(aid)
            if row["assigned_at"] is not None:
                raise PrePrError("assignments: duplicate assigned event for attempt")
            if open_assignments:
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
                row = get_attempt(aid)
                row["missing_start"] = True
            else:
                row = attempts[aid]
            if row["assignment_end_at"] is None:
                row["assignment_end_at"] = minute
                row["assignment_end_reason"] = event.get("reason", "released")
            if aid in open_assignments:
                open_assignments.remove(aid)
                if not open_assignments:
                    queued_at = minute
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
        minute, kind = event["minute"], event["kind"]
        time_known = event.get("time_known", True)
        if row["assigned_at"] is None and not row["missing_start"]:
            row["unassigned_lease"] = True
            row["slot"] = row["slot"] or event["worker"]
        elif row["assigned_at"] is not None and time_known and minute < row["assigned_at"]:
            row["lease_conflict"] = True
        if row["worker"] is not None and row["worker"] != event["worker"]:
            row["worker_mismatch"] = True
        if row["lease_worker"] is not None and row["lease_worker"] != event["worker"]:
            row["worker_mismatch"] = True
        row["lease_worker"] = event["worker"]
        if kind == "claimed":
            if row["lease_explicit_end_kind"] is not None:
                row["lease_conflict"] = True
                if row["lease_explicit_end_at"] is not None and minute >= row["lease_explicit_end_at"]:
                    row["post_expiry_work"] = True
            if row["lease_claimed_at"] is None and time_known:
                row["lease_claimed_at"] = minute
            row["last_heartbeat_at"] = minute
            if row["lease_expires_at"] is None or event["expires_minute"] > row["lease_expires_at"]:
                row["lease_expires_at"] = event["expires_minute"]
        elif kind == "heartbeat":
            if row["lease_explicit_end_kind"] is not None:
                row["lease_conflict"] = True
                if row["lease_explicit_end_at"] is not None and minute >= row["lease_explicit_end_at"]:
                    row["post_expiry_work"] = True
            row["last_heartbeat_at"] = minute
            if row["lease_expires_at"] is None or event["expires_minute"] > row["lease_expires_at"]:
                row["lease_expires_at"] = event["expires_minute"]
        else:
            if row["lease_explicit_end_kind"] is not None:
                row["lease_conflict"] = True
            elif (kind == "expired"
                  and row["lease_expires_at"] is not None
                  and ((time_known and minute < row["lease_expires_at"])
                       or (not time_known and row["lease_expires_at"] > min(minute, now)))):
                # Premature or unknown-time expiry contradicting a still-live deadline (B1, B4).
                row["lease_conflict"] = True
            else:
                row["lease_explicit_end_kind"] = kind
                row["lease_explicit_end_at"] = minute if time_known else None
                row["lease_end_time_known"] = time_known

    # Compute lease state for each attempt.
    leases_fresh = leases_health["status"] == "fresh"
    for row in attempts.values():
        if row["lease_conflict"]:
            row["lease_state"] = "conflicting"
            row["lease_ended_at"] = row["lease_explicit_end_at"]
            continue
        if (row["lease_claimed_at"] is None
                and row["last_heartbeat_at"] is None
                and row["lease_explicit_end_kind"] is None):
            row["lease_state"] = "never_claimed" if leases_fresh else "unknown"
            continue
        if row["lease_explicit_end_kind"] is not None:
            row["lease_state"] = row["lease_explicit_end_kind"]
            row["lease_ended_at"] = row["lease_explicit_end_at"]
            if (row["assigned_at"] is not None and row["lease_ended_at"] is not None
                    and row["lease_ended_at"] < row["assigned_at"]):
                row["lease_conflict"] = True
                row["lease_state"] = "conflicting"
            continue
        expires = row["lease_expires_at"]
        if not leases_fresh:
            row["lease_state"] = "unknown"
        elif expires > now:
            row["lease_state"] = "active"
        elif type(obs_leases) is int and expires <= obs_leases:
            if row["assigned_at"] is not None and expires < row["assigned_at"]:
                row["lease_conflict"] = True
                row["lease_state"] = "conflicting"
            else:
                row["lease_state"] = "expired"
                row["lease_ended_at"] = expires
        else:
            row["lease_state"] = "unconfirmed_expiry"

    # Seed work timelines with initial assignment / explicit claim timestamps.
    for row in attempts.values():
        if row["assigned_at"] is not None:
            row["work_timeline"].append((row["assigned_at"], "intake", "assigned"))
        if row["lease_claimed_at"] is not None:
            row["work_timeline"].append((row["lease_claimed_at"], "intake", "lease_claimed"))

    # Join progress events onto attempts; status_ping must NOT alter stage baseline (S8).
    build_open_count = defaultdict(int)
    progress_stages = defaultdict(list)
    for event in progress_events:
        if event["minute"] > now:
            continue
        aid = event["attempt"]
        row = get_attempt(aid)
        if row["assigned_at"] is None and not row["missing_start"]:
            row["unassigned_activity"] = True
        if leases_fresh and row["lease_state"] == "never_claimed":
            row["unleased_activity"] = True
        row["progress_seen"] += 1
        minute, kind = event["minute"], event["kind"]
        if kind == "build_started":
            build_open_count[aid] += 1
        elif kind == "build_finished":
            if build_open_count[aid] > 0:
                build_open_count[aid] -= 1
        if kind != "status_ping":
            row["stage"] = event["stage"]
            progress_stages[aid].append((minute, event["stage"]))
            row["work_timeline"].append((minute, event["stage"], kind))
            if row["last_useful_work_minute"] is None or minute >= row["last_useful_work_minute"]:
                row["last_useful_work_minute"] = minute
                row["last_useful_work_kind"] = kind
        # A final checkpoint can share the minute of a coordinated release.
        # This exception applies only to intake, never to an expired lease.
        at_release = (
            not open_assignments and row["lease_state"] == "released"
            and minute == row["lease_ended_at"] == row["assignment_end_at"]
        )
        if _after_lease_end(row, minute) and not at_release:
            row["post_expiry_work"] = True

    # Join check events onto attempts, tracking per-(name, revision) open execution counts.
    running_checks = defaultdict(lambda: defaultdict(int))
    for event in check_events:
        if event["minute"] > now:
            continue
        minute, kind = event["minute"], event["kind"]
        time_known = event.get("time_known", True)
        check_key = (event["name"], event.get("revision"))
        aid = event.get("attempt")
        if aid is None:
            active_then = [
                a_id for a_id in attempt_order
                if (attempts[a_id]["assigned_at"] is not None
                    and attempts[a_id]["assigned_at"] <= minute)
                and (attempts[a_id]["assignment_end_at"] is None
                     or minute <= attempts[a_id]["assignment_end_at"])
            ]
            if len(active_then) == 1:
                aid = active_then[0]
            elif len(attempt_order) == 1:
                aid = attempt_order[0]
            else:
                ambiguous_checks.append({
                    "name": event["name"], "kind": kind,
                    "revision": event.get("revision"),
                    "minute": minute if time_known else None,
                })
                if kind == "started":
                    ambiguous_running_checks[check_key] += 1
                elif ambiguous_running_checks.get(check_key, 0) > 0:
                    ambiguous_running_checks[check_key] -= 1
                if (not time_known) or any(
                    _after_lease_end(a, minute)
                    for a in attempts.values()
                ):
                    ambiguous_post_expiry_check = True
                continue
        row = get_attempt(aid)
        if row["assigned_at"] is None and not row["missing_start"]:
            row["unassigned_activity"] = True
        if leases_fresh and row["lease_state"] == "never_claimed":
            row["unleased_activity"] = True
        row["checks_seen"] += 1
        if row["stage"] == "intake" and not progress_stages[aid]:
            row["stage"] = "testing"
        if kind == "started":
            running_checks[aid][check_key] += 1
        elif running_checks[aid].get(check_key, 0) > 0:
            running_checks[aid][check_key] -= 1
        row["latest_check"] = {
            "name": event["name"], "kind": kind, "revision": event.get("revision"),
            "minute": minute if time_known else None, "time_known": time_known,
        }
        if time_known:
            stage_at_check = "testing"
            for p_min, p_stage in progress_stages[aid]:
                if p_min <= minute:
                    stage_at_check = p_stage
            row["work_timeline"].append((minute, stage_at_check, f"check_{kind}"))
            if row["last_useful_work_minute"] is None or minute >= row["last_useful_work_minute"]:
                row["last_useful_work_minute"] = minute
                row["last_useful_work_kind"] = f"check_{kind}"
            if _after_lease_end(row, minute):
                row["post_expiry_work"] = True

    for aid, row in attempts.items():
        row["active_build_or_check"] = (
            build_open_count[aid] > 0 or any(c > 0 for c in running_checks[aid].values())
        )
        row["work_timeline"].sort(key=lambda item: item[0])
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
        "reopened_at": reopened_at,
        "completed_at": completed_at,
        "undated_merge": False,
        "attempts": attempts,
        "attempt_order": attempt_order,
        "open_assignments": open_assignments,
        "reassignments": reassignments,
        "ambiguous_checks": ambiguous_checks,
        "ambiguous_running_checks": any(c > 0 for c in ambiguous_running_checks.values()),
        "ambiguous_post_expiry_check": ambiguous_post_expiry_check,
    }


def _pr_satisfies_issue(pr, issue_state):
    """Return True if a firm PR satisfies the current issue across reopen and new-assignment boundaries."""
    if pr["state"] == "closed":
        return False
    if pr["state"] == "open":
        return True
    reopened_at = issue_state["reopened_at"]
    merged_at = pr["merged_at"]
    if reopened_at is not None:
        if merged_at is None or merged_at <= reopened_at:
            return False
    # Evaluate subsequent assignment boundary even when reopened_at was also present (S3).
    if any(
        att["assigned_at"] is not None and (merged_at is None or att["assigned_at"] > merged_at)
        for att in issue_state["attempts"].values()
    ):
        return False
    return True


def _resolve_prs_for_repo(repo, repo_issues, repo_prs, repo_unidentified):
    """Associate firm and candidate missing-link PRs strictly within one repository."""
    firm_by_issue = defaultdict(list)
    closed_by_issue = defaultdict(list)
    candidates_by_issue = defaultdict(list)
    ambiguous_pr_issues = defaultdict(list)
    unmatched_prs = []

    all_attempt_to_issue = {}
    for issue, state in repo_issues.items():
        for aid in state["attempts"]:
            all_attempt_to_issue[aid] = issue

    # First pass: identify firm PRs, rejecting any PR whose `attempt` belongs to a different issue (B2).
    for pr in sorted(repo_prs, key=lambda p: p["pr"]):
        if pr["issue"] is not None and pr["link_strength"] in ("confirmed", "stated"):
            if pr["state"] == "closed":
                closed_by_issue[pr["issue"]].append(pr)
                continue
            attempt_owner = all_attempt_to_issue.get(pr["attempt"]) if pr["attempt"] else None
            if attempt_owner is not None and attempt_owner != pr["issue"]:
                targets = sorted({pr["issue"], attempt_owner})
                for target in targets:
                    ambiguous_pr_issues[target].append({
                        "pr": pr["pr"], "state": pr["state"],
                        "opened_at": pr["opened_at"],
                        "last_activity_at": pr["last_activity_at"],
                        "basis": "conflicting_firm_link_and_attempt",
                        "candidates": targets,
                    })
                continue
            target_state = repo_issues.get(pr["issue"])
            if target_state is not None and _pr_satisfies_issue(pr, target_state):
                firm_by_issue[pr["issue"]].append(pr)
            elif target_state is not None and pr["merged_at"] is None:
                target_state["undated_merge"] = True

    def is_eligible(issue):
        return (
            issue in repo_issues
            and repo_issues[issue]["completed_at"] is None
            and not firm_by_issue[issue]
        )

    for row in repo_unidentified:
        issue = row["issue"]
        if is_eligible(issue):
            candidates_by_issue[issue].append({
                "pr": None, "state": "unknown",
                "opened_at": row["opened_at"],
                "last_activity_at": row["last_activity_at"],
                "basis": "unidentified_github_link",
            })

    attempt_to_issue = {}
    worker_to_pre_pr_issues = defaultdict(set)
    for issue, state in repo_issues.items():
        if not is_eligible(issue):
            continue
        for aid, att in state["attempts"].items():
            attempt_to_issue[aid] = issue
            for w in (att["worker"], att["lease_worker"]):
                if w:
                    worker_to_pre_pr_issues[w].add(issue)

    # Second pass: match candidate missing-link PRs, including mentions on firm PRs.
    for pr in sorted(repo_prs, key=lambda p: p["pr"]):
        if pr["state"] == "closed":
            continue
        # Even historical or conflicting firm links have a known target. Only
        # their other mentions can supply additional missing-link candidates.
        is_firm = pr["link_strength"] in ("confirmed", "stated")
        explicit_hits = {}
        if not is_firm and pr["issue"] is not None and pr["link_strength"] == "uncertain":
            if is_eligible(pr["issue"]):
                explicit_hits.setdefault(pr["issue"], set()).add("uncertain_link")
        if not is_firm and pr["attempt"] and pr["attempt"] in attempt_to_issue:
            explicit_hits.setdefault(attempt_to_issue[pr["attempt"]], set()).add("attempt_match")
        for m in pr["mentions"]:
            if is_eligible(m) and not (is_firm and m == pr["issue"]):
                explicit_hits.setdefault(m, set()).add("mention_match")

        if explicit_hits:
            matched = sorted(explicit_hits)
            basis = "+".join(sorted(set().union(*explicit_hits.values())))
        elif not is_firm and pr["worker"] and worker_to_pre_pr_issues.get(pr["worker"]):
            matched = sorted(worker_to_pre_pr_issues[pr["worker"]])
            basis = "worker_match"
        else:
            matched = []
            basis = None

        if len(matched) == 1:
            candidates_by_issue[matched[0]].append({
                "pr": pr["pr"], "state": pr["state"],
                "opened_at": pr["opened_at"],
                "last_activity_at": pr["last_activity_at"],
                "basis": basis,
            })
        elif len(matched) > 1:
            for issue in matched:
                ambiguous_pr_issues[issue].append({
                    "pr": pr["pr"], "state": pr["state"],
                    "opened_at": pr["opened_at"],
                    "last_activity_at": pr["last_activity_at"],
                    "basis": f"ambiguous_{basis}",
                    "candidates": matched,
                })
        elif not is_firm:
            unmatched_prs.append({
                "pr": pr["pr"], "state": pr["state"], "opened_at": pr["opened_at"],
            })

    return firm_by_issue, closed_by_issue, candidates_by_issue, ambiguous_pr_issues, unmatched_prs


def _mark_closed_pr_work(repo_issues, repo_prs):
    """A closed PR is no longer linkable, but can still reveal work after expiry."""
    by_attempt = {}
    by_worker = defaultdict(list)
    for state in repo_issues.values():
        for aid, att in state["attempts"].items():
            by_attempt[aid] = att
            for worker in {att["worker"], att["lease_worker"]} - {None}:
                by_worker[worker].append(att)

    for pr in repo_prs:
        minute = pr["last_activity_at"]
        if pr["state"] != "closed" or minute is None:
            continue
        targets = {}
        if pr["attempt"] in by_attempt:
            targets[pr["attempt"]] = by_attempt[pr["attempt"]]
        for issue in [pr["issue"], *pr["mentions"]]:
            if issue in repo_issues:
                attempts = repo_issues[issue]["attempts"]
                if pr["attempt"] not in attempts:
                    targets.update(attempts)
        if not targets:
            targets = {a["attempt"]: a for a in by_worker.get(pr["worker"], ())}
        for att in targets.values():
            if att["lease_state"] == "expired" and _after_lease_end(att, minute):
                att["post_expiry_work"] = True


def _detect_slot_conflicts(all_issue_states, now):
    """Detect active AND resolved cross-issue shared-slot conflicts across all authorized repos.

    Active slot occupancy includes open assignments, active/unconfirmed/conflicting leases,
    AND unfinished builds/checks or post-expiry work even after assignment release (B3).
    Historical occupancy retains live-lease duration beyond assignment release (S7).
    """
    slot_spans = defaultdict(list)
    for issue, state in sorted(all_issue_states.items()):
        open_set = set(state["open_assignments"])
        for aid in state["attempt_order"]:
            att = state["attempts"][aid]
            if att["slot"] is None:
                continue
            start = (
                att["assigned_at"] if att["assigned_at"] is not None
                else att["lease_claimed_at"] if att["lease_claimed_at"] is not None
                else att["last_heartbeat_at"]
            )
            if start is None:
                continue
            is_open = aid in open_set and state["completed_at"] is None
            has_live_lease = (
                att["lease_state"] in ("active", "unconfirmed_expiry", "conflicting")
                or (att["lease_state"] == "unknown" and att["lease_expires_at"] is not None
                    and att["lease_expires_at"] > now)
            )
            has_live_work = (
                att["active_build_or_check"] or att["post_expiry_work"] or state["ambiguous_running_checks"]
            )
            is_active = is_open or has_live_lease or has_live_work
            if is_active:
                end = now
            else:
                end_candidates = []
                if att["assignment_end_at"] is not None:
                    end_candidates.append(att["assignment_end_at"])
                if att["lease_ended_at"] is not None and att["lease_end_time_known"]:
                    end_candidates.append(att["lease_ended_at"])
                elif att["last_heartbeat_at"] is not None:
                    end_candidates.append(att["last_heartbeat_at"])
                if not end_candidates:
                    continue
                end = min(now, max(end_candidates))
            slot_spans[att["slot"]].append((start, end, is_active, issue, aid))

    conflicting_issues = defaultdict(list)
    conflicting_attempts = set()
    resolved_slot_overlaps = defaultdict(list)

    for slot, spans in slot_spans.items():
        spans.sort(key=lambda item: (item[0], item[3], item[4]))
        active_spans = [s for s in spans if s[2]]
        active_distinct = sorted({s[3] for s in active_spans})
        if len(active_distinct) > 1:
            for idx, (start, _end, _act, issue, aid) in enumerate(active_spans):
                others = [i for i in active_distinct if i != issue]
                conflicting_issues[issue].append({"slot": slot, "other_issues": others})
                if idx > 0:
                    conflicting_attempts.add((issue, aid, start))

        for i in range(len(spans)):
            s1, e1, act1, issue1, _aid1 = spans[i]
            repo1 = issue1.split("#", 1)[0]
            for j in range(i + 1, len(spans)):
                s2, e2, act2, issue2, aid2 = spans[j]
                if issue1 == issue2:
                    continue
                if act1 and act2:
                    continue
                ov_start = max(s1, s2)
                ov_end = min(e1, e2)
                if ov_start < ov_end:
                    resolved_slot_overlaps[issue2].append((repo1, slot, ov_start, ov_end, aid2))

    return conflicting_issues, conflicting_attempts, resolved_slot_overlaps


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


def _reconstruct_stall_intervals(att, baselines, end_minute, *, include_tail, only_tail=False):
    """Reconstruct live-stall intervals along an attempt's useful-work timeline."""
    if att["slot"] is None or att["assigned_at"] is None or not att["work_timeline"]:
        return []
    had_lease = att["lease_claimed_at"] is not None or att["last_heartbeat_at"] is not None
    if not had_lease:
        return []
    if att["lease_explicit_end_kind"] is not None and not att["lease_end_time_known"]:
        return []
    lease_cap = end_minute
    if att["lease_ended_at"] is not None:
        lease_cap = min(lease_cap, att["lease_ended_at"])
    if lease_cap <= att["assigned_at"]:
        return []
    events = [ev for ev in att["work_timeline"] if ev[0] <= lease_cap]
    if not events:
        return []
    intervals = []
    last_idx = len(events) - 1
    for idx, (t_start, stage, _) in enumerate(events):
        is_tail = idx == last_idx
        if only_tail and not is_tail:
            continue
        if is_tail:
            if not include_tail:
                continue
            seg_end = lease_cap
        else:
            seg_end = events[idx + 1][0]
        stall_at = max(att["assigned_at"], t_start + baselines[stage]["stall_minutes"])
        if stall_at < seg_end:
            intervals.append((att["slot"], stall_at, seg_end, att["attempt"],
                              "live_stalled" if is_tail else "recovered_live_stall"))
    return intervals


def _historical_blocked_intervals(state, firm_prs, resolved_cross_overlaps, selected_repos,
                                  baselines, now, repo_health):
    """Compute recovered blocked slot intervals capped at the first satisfying PR boundary (S5)."""
    intervals = []
    leases_fresh = repo_health["leases"]["status"] == "fresh"
    progress_fresh = repo_health["progress"]["status"] == "fresh"
    checks_fresh = repo_health["checks"]["status"] == "fresh"

    # Earliest known opening minute of a satisfying firm PR caps ALL pre-PR stall reconstruction (S5).
    firm_pr_cap = None
    if firm_prs:
        known_opens = [p["opened_at"] for p in firm_prs if p["opened_at"] is not None]
        if known_opens:
            firm_pr_cap = min(now, min(known_opens))

    # 1. Resolved same-issue concurrent-assignment overlaps regardless of which attempt closed.
    assigned_spans = []
    for aid in state["attempt_order"]:
        att = state["attempts"][aid]
        if att["assigned_at"] is not None:
            is_open = att["assignment_end_at"] is None and state["completed_at"] is None
            end = now if is_open else min(att["assignment_end_at"] if att["assignment_end_at"] is not None else now, now)
            assigned_spans.append((att["assigned_at"], end, is_open, aid, att))
    assigned_spans.sort(key=lambda item: (item[0], item[3]))
    for i in range(len(assigned_spans)):
        s1, e1, open1, _aid1, _att1 = assigned_spans[i]
        for j in range(i + 1, len(assigned_spans)):
            s2, e2, open2, aid2, att2 = assigned_spans[j]
            if open1 and open2:
                continue
            if att2["slot"] is None:
                continue
            ov_start = max(s1, s2)
            ov_end = min(e1, e2)
            if ov_start < ov_end:
                intervals.append((att2["slot"], ov_start, ov_end, aid2, "resolved_duplicate_assignment"))

    # 2. Resolved cross-issue shared-slot overlaps within selected_repos.
    for other_repo, slot, ov_start, ov_end, aid in resolved_cross_overlaps:
        if other_repo in selected_repos and ov_start < ov_end:
            intervals.append((slot, ov_start, ov_end, aid, "resolved_shared_slot_conflict"))

    for aid in state["attempt_order"]:
        att = state["attempts"][aid]
        if att["slot"] is None or att["assigned_at"] is None:
            continue
        is_closed = att["assignment_end_at"] is not None
        if is_closed:
            end = min(att["assignment_end_at"], now)
            # Reassignment transfers the assignment immediately, but the old
            # slot stays occupied until its lease actually ends.
            if (att["assignment_end_reason"] == "reassigned"
                    and att["lease_ended_at"] is not None and att["lease_end_time_known"]):
                lease_start = att["lease_claimed_at"]
                if lease_start is None:
                    lease_start = att["last_heartbeat_at"]
                if lease_start is not None:
                    for start, stop, _, other_id, _ in assigned_spans:
                        if other_id == aid:
                            continue
                        overlap_start = max(end, start, lease_start)
                        overlap_end = min(stop, att["lease_ended_at"])
                        if overlap_start < overlap_end:
                            intervals.append((att["slot"], overlap_start, overlap_end, aid,
                                              "resolved_conflicting_lease"))
            if firm_pr_cap is not None:
                end = min(end, firm_pr_cap)
            if end <= att["assigned_at"]:
                continue
            if (att["lease_ended_at"] is not None
                    and att["lease_state"] in ("expired", "cancelled")
                    and att["lease_end_time_known"]):
                start = max(att["assigned_at"], att["lease_ended_at"])
                if start < end:
                    intervals.append((att["slot"], start, end, aid, "orphaned_before_recovery"))
            elif (leases_fresh and att["lease_state"] == "never_claimed"
                  and not att["unleased_activity"]):
                stall_at = att["assigned_at"] + baselines["intake"]["stall_minutes"]
                if stall_at < end:
                    intervals.append((att["slot"], stall_at, end, aid, "stalled_intake_before_recovery"))
            if progress_fresh and checks_fresh:
                intervals.extend(_reconstruct_stall_intervals(
                    att, baselines, end, include_tail=True
                ))
        else:
            if progress_fresh and checks_fresh:
                cap = firm_pr_cap if firm_pr_cap is not None else now
                if cap > att["assigned_at"]:
                    intervals.extend(_reconstruct_stall_intervals(
                        att, baselines, cap, include_tail=False
                    ))
                    if firm_pr_cap is not None:
                        intervals.extend(_reconstruct_stall_intervals(
                            att, baselines, firm_pr_cap, include_tail=True, only_tail=True
                        ))
                        if (att["lease_ended_at"] is not None
                                and att["lease_state"] in ("expired", "cancelled")
                                and att["lease_end_time_known"]):
                            start = max(att["assigned_at"], att["lease_ended_at"])
                            if start < firm_pr_cap:
                                intervals.append((att["slot"], start, firm_pr_cap, aid, "orphaned_before_pr"))
    return intervals


def _partition_slot_minutes(active_intervals, recovered_intervals, *, recovered_unknown=False):
    """Partition per-slot blocked minutes without ever overlapping active and recovered time."""
    active_by_slot = defaultdict(list)
    all_by_slot = defaultdict(list)
    raw_total = 0
    for slot, start, end, _, _ in active_intervals:
        if end > start:
            active_by_slot[slot].append((start, end))
            all_by_slot[slot].append((start, end))
            raw_total += end - start
    for slot, start, end, _, _ in recovered_intervals:
        if end > start:
            all_by_slot[slot].append((start, end))
            raw_total += end - start

    per_slot = {}
    total_min = active_min = recovered_min = 0
    for slot in sorted(all_by_slot):
        s_total = scorecard.covered_minutes(all_by_slot[slot])
        s_active = scorecard.covered_minutes(active_by_slot[slot])
        s_recovered = s_total - s_active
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
    if recovered_unknown:
        recovered_min = None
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


def _classify_issue(repo, state, firm_prs, closed_prs, candidate_prs, ambiguous_prs,
                    slot_conflicts, slot_conflict_attempts, resolved_cross_overlaps,
                    selected_repos, repo_health, repo_obs_minutes, baselines, now):
    """Classify one issue cleanly and compute non-overlapping blocked slot intervals."""
    issue = state["issue"]
    attempts = state["attempts"]
    order = state["attempt_order"]
    open_ids = state["open_assignments"]
    active_lease_ids = [aid for aid in order if attempts[aid]["lease_state"] == "active"]
    conflicting_lease_ids = [aid for aid in order if attempts[aid]["lease_conflict"]]
    unconfirmed_expiry_ids = [aid for aid in order if attempts[aid]["lease_state"] == "unconfirmed_expiry"]
    unknown_lease_ids = [aid for aid in order if attempts[aid]["lease_state"] == "unknown"]
    unknown_end_time_ids = [aid for aid in order if not attempts[aid]["lease_end_time_known"]]
    post_expiry_work_ids = [aid for aid in order if attempts[aid]["post_expiry_work"]]
    all_active_build_ids = [aid for aid in order if attempts[aid]["active_build_or_check"]]
    unassigned_lease_ids = [aid for aid in order if attempts[aid]["unassigned_lease"]]
    unassigned_activity_ids = [aid for aid in order if attempts[aid]["unassigned_activity"]]
    unleased_activity_ids = [aid for aid in order if attempts[aid]["unleased_activity"]]
    missing_start_ids = [aid for aid in order if attempts[aid]["missing_start"]]
    worker_mismatches = [aid for aid in order if attempts[aid]["worker_mismatch"]]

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

    pr_events_for_work = []
    for p in firm_prs:
        if p["last_activity_at"] is not None:
            pr_events_for_work.append((p["last_activity_at"], "pr_activity"))
    for c in candidate_prs:
        act = c.get("last_activity_at")
        if act is not None:
            kind_label = (
                "pr_updated_unlinked"
                if c.get("opened_at") is not None and act > c["opened_at"]
                else "pr_opened_unlinked"
            )
            pr_events_for_work.append((act, kind_label))
    if pr_events_for_work:
        pr_min, pr_kind = max(pr_events_for_work, key=lambda item: item[0])
        if last_work_min is None or pr_min >= last_work_min:
            last_work_min = pr_min
            last_work_kind = pr_kind

    if last_work_min is not None and progress_fresh and checks_fresh and last_work_min <= now:
        age_useful = now - last_work_min
        age_status = "observed"
    elif last_work_min is not None and last_work_min <= now:
        age_useful = None
        age_status = "unverified_signal"
    else:
        age_useful = None
        age_status = "missing"

    baseline_age = age_useful

    # Without PR history even a reconstructed stall may have occurred after
    # the PR opened. Exclude it from lower bounds as well as exact totals.
    recovered_unknown = repo_health["prs"]["status"] in ("missing", "denied") or state["undated_merge"]
    recovered_intervals = [] if recovered_unknown else _historical_blocked_intervals(
        state, firm_prs, resolved_cross_overlaps, selected_repos, baselines, now, repo_health
    )
    active_intervals = []
    blocked_time_unknown = recovered_unknown
    reasons = []
    signal_gaps = [
        f"{src}:{repo_health[src]['status']}"
        for src in SOURCES if repo_health[src]["status"] != "fresh"
    ]
    denied_sources = [src for src in SOURCES if repo_health[src]["status"] == "denied"]

    cross_scope_slot_conflict = any(
        any(other.split("#", 1)[0] not in selected_repos for other in conflict["other_issues"])
        for conflict in slot_conflicts
    )
    in_scope_slot_conflict = any(
        any(other.split("#", 1)[0] in selected_repos for other in conflict["other_issues"])
        for conflict in slot_conflicts
    )

    has_ownership_conflict = (
        len(open_ids) > 1
        or len(active_lease_ids) > 1
        or bool(conflicting_lease_ids)
        or bool(worker_mismatches)
        or (bool(unassigned_lease_ids) and assignments_fresh)
        or (bool(unassigned_activity_ids) and assignments_fresh)
        or (bool(unleased_activity_ids) and leases_fresh)
        or (open_ids and active_lease_ids and not set(active_lease_ids).issubset(set(open_ids)))
        or bool(slot_conflicts)
        or bool(ambiguous_prs)
    )

    # 1. Terminal completed
    if state["completed_at"] is not None:
        classification = "completed"
        intervention = "none"
        age_useful = None
        age_status = "not_applicable"
        reasons.append("issue completed")

    # 2. Already reached PR stage (firm open or post-reopen merged PR)
    elif firm_prs:
        classification = "pr_opened"
        intervention = "none"
        age_useful = None
        age_status = "not_applicable"
        reasons.append(f"linked PR #{firm_prs[0]['pr']} ({firm_prs[0]['state']})")

    # 2b. Consistent access-denied boundary across ALL five sources for every pre-PR issue
    elif denied_sources:
        classification = "signal_unknown"
        intervention = "check_access_boundary"
        blocked_time_unknown = True
        reasons.append(
            f"access denied for required pre-PR sources ({', '.join(f'{s}:denied' for s in denied_sources)})"
        )

    elif state["undated_merge"]:
        classification = "signal_unknown"
        intervention = "refresh_signals"
        blocked_time_unknown = True
        reasons.append("merge time unknown relative to current work, refresh PR timestamps")

    # 3. Ambiguous ownership (never auto-reclaim; bound conflict intervals to actual conflict start: S6!)
    elif has_ownership_conflict:
        sig_action, sig_gaps = _signal_intervention(repo_health, ("assignments", "leases", "prs"))
        if sig_action:
            classification = "signal_unknown"
            intervention = sig_action
            blocked_time_unknown = True
            reasons.append(f"ownership conflict observed under unverified signals ({', '.join(sig_gaps)})")
        else:
            classification = "ambiguous_ownership"
            intervention = "reconcile_ownership"
            if len(open_ids) > 1:
                reasons.append(f"multiple concurrent open assignments: {', '.join(open_ids)}")
                for dup_id in open_ids[1:]:
                    dup = attempts[dup_id]
                    start = dup["concurrent_overlap_start"] or dup["assigned_at"]
                    if dup["slot"] and start is not None and start < now:
                        active_intervals.append((dup["slot"], start, now, dup_id, "duplicate_assignment"))

            open_set = set(open_ids)
            extra_active_leases = [aid for aid in active_lease_ids if aid not in open_set]
            open_active_leases = [aid for aid in active_lease_ids if aid in open_set]

            if len(active_lease_ids) > 1:
                reasons.append(f"multiple active leases: {', '.join(active_lease_ids)}")
                # Only charge duplicate unassigned active leases (open duplicates are charged above,
                # and stale non-open active leases are charged from conflict start below: S6).
                if not open_ids:
                    for dup_id in active_lease_ids[1:]:
                        dup = attempts[dup_id]
                        start = dup["lease_claimed_at"] if dup["lease_claimed_at"] is not None else dup["last_heartbeat_at"]
                        if dup["slot"] and start is not None and start < now:
                            active_intervals.append((dup["slot"], start, now, dup_id, "duplicate_lease"))

            if open_ids and extra_active_leases:
                reasons.append("active lease holder disagrees with open assignment")
                earliest_open_assign = min(
                    (attempts[oid]["assigned_at"] for oid in open_ids if attempts[oid]["assigned_at"] is not None),
                    default=0,
                )
                for extra_id in extra_active_leases:
                    extra = attempts[extra_id]
                    extra_start = (
                        extra["lease_claimed_at"] if extra["lease_claimed_at"] is not None
                        else extra["last_heartbeat_at"]
                    )
                    # Conflict begins only when extra_id lost ownership or the new assignment began (S6).
                    conflict_start = max(
                        extra_start if extra_start is not None else 0,
                        extra["assignment_end_at"] if extra["assignment_end_at"] is not None else earliest_open_assign,
                    )
                    if extra["slot"] and conflict_start < now:
                        active_intervals.append((extra["slot"], conflict_start, now, extra_id, "conflicting_lease"))
            elif len(open_active_leases) > 1 and len(open_ids) <= 1:
                for dup_id in open_active_leases[1:]:
                    dup = attempts[dup_id]
                    start = dup["lease_claimed_at"] if dup["lease_claimed_at"] is not None else dup["last_heartbeat_at"]
                    if dup["slot"] and start is not None and start < now:
                        active_intervals.append((dup["slot"], start, now, dup_id, "duplicate_lease"))

            if conflicting_lease_ids:
                reasons.append(
                    f"contradictory lease timeline observed on {', '.join(conflicting_lease_ids)}"
                )
                blocked_time_unknown = True
            if unassigned_lease_ids and assignments_fresh:
                reasons.append("lease record exists with no matching dispatcher assignment")
            if unassigned_activity_ids and assignments_fresh:
                reasons.append("progress or check observed with no matching dispatcher assignment")
            if unleased_activity_ids and leases_fresh:
                reasons.append("worker progress or check observed without an active lease")
                blocked_time_unknown = True
            if worker_mismatches:
                reasons.append("assignment worker disagrees with lease worker")
            if slot_conflicts:
                if cross_scope_slot_conflict and not in_scope_slot_conflict:
                    reasons.append("slot concurrently claimed outside selected repository scope")
                    blocked_time_unknown = True
                else:
                    reasons.append("slot concurrently claimed by another issue")
                    for c_issue, c_aid, c_start in slot_conflict_attempts:
                        if c_issue == issue:
                            att = attempts[c_aid]
                            if att["slot"] and c_start is not None and c_start < now:
                                active_intervals.append((att["slot"], c_start, now, c_aid, "shared_slot_conflict"))
                    if cross_scope_slot_conflict:
                        blocked_time_unknown = True
            if ambiguous_prs:
                reasons.append("PR evidence conflicts or ambiguously matches multiple issues")

    # 4. Missing PR link (candidate unlinked/uncertain PR or unidentified GitHub link in same repo)
    elif candidate_prs:
        sig_action, sig_gaps = _signal_intervention(repo_health, ("assignments", "leases", "prs"))
        pr_list = ", ".join(
            f"#{c['pr']} ({c['basis']})" if c["pr"] is not None else f"({c['basis']})"
            for c in candidate_prs
        )
        if sig_action:
            classification = "signal_unknown"
            intervention = sig_action
            blocked_time_unknown = True
            reasons.append(f"candidate unlinked PR {pr_list} observed under unverified signals ({', '.join(sig_gaps)})")
        else:
            classification = "missing_pr_link"
            intervention = "link_existing_pr"
            reasons.append(f"candidate unlinked PR in {repo}: {pr_list}")
            if primary is not None and primary_id in open_ids and primary["slot"] and primary["assigned_at"] is not None:
                if (primary["lease_state"] in ("expired", "cancelled", "released")
                        and primary["lease_ended_at"] is not None
                        and primary["lease_end_time_known"]):
                    start = max(primary["assigned_at"], primary["lease_ended_at"])
                    if start < now:
                        active_intervals.append((primary["slot"], start, now,
                                                 primary_id, "unreleased_after_unlinked_pr"))
                elif primary["lease_state"] in ("unknown", "unconfirmed_expiry") or not primary["lease_end_time_known"]:
                    blocked_time_unknown = True

    # 5. Live worker with verified active lease (NEVER reclaim!)
    elif primary is not None and primary["lease_state"] == "active":
        action, gaps = _signal_intervention(repo_health, ("assignments", "progress", "checks", "prs"))
        if action:
            classification = "signal_unknown"
            intervention = action
            blocked_time_unknown = True
            reasons.append(f"live lease in {stage} but required signals unverified ({', '.join(gaps)})")
        elif age_useful is not None and age_useful > stage_baseline["stall_minutes"]:
            classification = "live_stalled"
            intervention = "inspect_live_worker"
            reasons.append(
                f"live lease exceeded {stage} stall baseline ({age_useful}m > {stage_baseline['stall_minutes']}m)"
            )
            stall_start = last_work_min + stage_baseline["stall_minutes"]
            if primary["assigned_at"] is not None:
                stall_start = max(primary["assigned_at"], stall_start)
            if primary["slot"] and stall_start < now:
                active_intervals.append((primary["slot"], stall_start, now, primary_id, "live_stalled"))
        elif any(aid != primary_id for aid in all_active_build_ids) or state["ambiguous_running_checks"]:
            classification = "live_stalled"
            intervention = "inspect_live_worker"
            blocked_time_unknown = True
            reasons.append("unfinished build or check may still be running on a predecessor attempt")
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

    # 6. No open dispatcher assignment (require progress/checks if prior attempts ran: S1, and check missing_start unconditionally: S4)
    elif not open_ids:
        req_sources = SOURCES if order else ("assignments", "leases", "prs")
        action, gaps = _signal_intervention(repo_health, req_sources)
        if action:
            classification = "signal_unknown"
            intervention = action
            if not (assignments_fresh and leases_fresh) or bool(order):
                blocked_time_unknown = True
            reasons.append(f"cannot verify queue intake ({', '.join(gaps)})")
        elif all_active_build_ids or state["ambiguous_running_checks"] or post_expiry_work_ids or state["ambiguous_post_expiry_check"]:
            classification = "live_stalled"
            intervention = "inspect_live_worker"
            blocked_time_unknown = True
            reasons.append(
                "unfinished build/check or post-expiry work remains active after assignment release; inspect before re-dispatching"
            )
        elif unconfirmed_expiry_ids or unknown_lease_ids or unknown_end_time_ids:
            classification = "signal_unknown"
            intervention = "refresh_signals"
            blocked_time_unknown = True
            reasons.append("previous attempt lease liveness unconfirmed; refresh before re-dispatching")
        elif missing_start_ids:
            classification = "signal_unknown"
            intervention = "refresh_signals"
            blocked_time_unknown = True
            reasons.append(
                f"attempt released without a recorded assignment/start event ({', '.join(missing_start_ids)})"
            )
        elif state["queued_at"] is None:
            classification = "signal_unknown"
            intervention = "refresh_signals"
            reasons.append("issue has no open assignment, lease or queued timestamp")
        else:
            stage = "intake"
            stage_baseline = baselines[stage]
            intake_age = now - state["queued_at"]
            baseline_age = intake_age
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

    # 7. Open assignment never claimed a lease (check predecessor builds/work first: S2!)
    elif primary is not None and primary["lease_state"] == "never_claimed":
        action, gaps = _signal_intervention(repo_health, SOURCES)
        if action:
            classification = "signal_unknown"
            intervention = action
            blocked_time_unknown = True
            reasons.append(f"assigned but lease/signal freshness unverified ({', '.join(gaps)})")
        elif all_active_build_ids or state["ambiguous_running_checks"] or post_expiry_work_ids or state["ambiguous_post_expiry_check"]:
            classification = "live_stalled"
            intervention = "inspect_live_worker"
            blocked_time_unknown = True
            reasons.append(
                "unfinished build/check or post-expiry work remains active on a predecessor attempt; inspect before re-dispatching"
            )
        elif unconfirmed_expiry_ids or unknown_lease_ids or unknown_end_time_ids:
            classification = "signal_unknown"
            intervention = "refresh_signals"
            blocked_time_unknown = True
            reasons.append("predecessor attempt lease liveness unconfirmed; refresh before acting")
        elif primary["assigned_at"] is None:
            classification = "ambiguous_ownership"
            intervention = "reconcile_ownership"
            blocked_time_unknown = True
            reasons.append("attempt missing assignment timestamp")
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

    # 8. Unconfirmed expiry or unknown lease state on ANY attempt
    elif unconfirmed_expiry_ids or unknown_lease_ids:
        action, gaps = _signal_intervention(repo_health, SOURCES)
        classification = "signal_unknown"
        intervention = action or "refresh_signals"
        blocked_time_unknown = True
        if unconfirmed_expiry_ids:
            reasons.append(
                f"lease deadline fell between last lease observation and now ({', '.join(unconfirmed_expiry_ids)}); refresh before reclaiming"
            )
        else:
            reasons.append(f"lease liveness unknown ({', '.join(gaps)})")

    # 9. Open assignment with terminal non-active lease (strict reclaim safety across ALL attempts!)
    else:
        action, gaps = _signal_intervention(repo_health, SOURCES)
        ended = primary["lease_ended_at"] if primary else None
        all_end_times = [a["lease_ended_at"] for a in attempts.values() if a["lease_ended_at"] is not None]
        expiry_horizon = max(all_end_times) if all_end_times else ended
        lagging_expiry = (
            [src for src in SOURCES
             if type(repo_obs_minutes[src]) is int and expiry_horizon is not None
             and repo_obs_minutes[src] < expiry_horizon]
            if not action else []
        )
        lagging_now = (
            [src for src in SOURCES
             if type(repo_obs_minutes[src]) is int and repo_obs_minutes[src] < now]
            if not action else []
        )
        if action:
            classification = "signal_unknown"
            intervention = action
            blocked_time_unknown = True
            reasons.append(f"lease inactive but reclaim requires fresh signals ({', '.join(gaps)})")
        elif post_expiry_work_ids or state["ambiguous_post_expiry_check"]:
            classification = "live_stalled"
            intervention = "inspect_live_worker"
            blocked_time_unknown = True
            reasons.append(
                "progress, check or PR activity observed at or after lease expiry, inspect before reclaiming"
            )
        elif all_active_build_ids or state["ambiguous_running_checks"]:
            classification = "live_stalled"
            intervention = "inspect_live_worker"
            blocked_time_unknown = True
            reasons.append(
                "unfinished build or check is still active on issue; confirm work stopped before reclaiming"
            )
        elif unknown_end_time_ids:
            classification = "signal_unknown"
            intervention = "refresh_signals"
            blocked_time_unknown = True
            reasons.append(
                f"lease end time unknown on {', '.join(unknown_end_time_ids)}, refresh before reclaiming"
            )
        elif primary is None or primary["lease_state"] != "expired" or ended is None:
            classification = "ambiguous_ownership"
            intervention = "reconcile_ownership"
            blocked_time_unknown = True
            state_label = primary["lease_state"] if primary else "unknown"
            reasons.append(
                f"dispatcher assignment open while lease state is {state_label}; reconcile before reclaiming"
            )
        elif lagging_expiry:
            classification = "signal_unknown"
            intervention = "refresh_signals"
            blocked_time_unknown = True
            reasons.append(
                f"sources ({', '.join(lagging_expiry)}) observed before latest lease expiry at minute {expiry_horizon}; refresh before reclaiming"
            )
        elif lagging_now:
            classification = "signal_unknown"
            intervention = "refresh_signals"
            blocked_time_unknown = True
            reasons.append(
                f"sources ({', '.join(lagging_now)}) lag current minute {now}; refresh to current minute and revalidate lease before reclaiming"
            )
        else:
            classification = "orphaned_claim"
            intervention = "reclaim_and_requeue"
            reasons.append(
                f"lease expired at minute {ended} with no PR and no replacement; revalidate live lease before acting"
            )
            if progress_fresh and checks_fresh:
                active_intervals.extend(_reconstruct_stall_intervals(
                    primary, baselines, ended, include_tail=True, only_tail=True
                ))
            if primary["slot"] and primary["assigned_at"] is not None:
                start = max(primary["assigned_at"], ended)
                if start < now:
                    active_intervals.append((primary["slot"], start, now, primary_id, "orphaned_claim"))

    if age_status == "not_applicable":
        baseline_status = "not_applicable"
    elif baseline_age is None:
        baseline_status = "unknown"
    elif baseline_age <= stage_baseline["warn_minutes"]:
        baseline_status = "within_baseline"
    elif baseline_age <= stage_baseline["stall_minutes"]:
        baseline_status = "long_within_baseline"
    else:
        baseline_status = "exceeded_baseline"

    slot_totals = _partition_slot_minutes(active_intervals, recovered_intervals,
                                         recovered_unknown=recovered_unknown)
    recovered_min = slot_totals["recovered_blocked_slot_minutes"]
    active_min = None if blocked_time_unknown else slot_totals["active_blocked_slot_minutes"]
    total_min = None if blocked_time_unknown else slot_totals["blocked_slot_minutes"]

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
        "active_build_or_check": bool(all_active_build_ids or state["ambiguous_running_checks"]),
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
    any_source_bad = any(repo_health[src]["status"] != "fresh" for src in SOURCES)
    counts = Counter(r["classification"] for r in records)
    if any_source_bad or counts["signal_unknown"] > 0:
        return "signal_degraded"
    if any(counts[c] > 0 for c in STUCK_CLASSIFICATIONS):
        return "workers_stuck_pre_pr"
    if counts["stalled_intake"] > 0:
        return "stalled_intake"
    if counts["healthy_active"] + counts["healthy_long_build"] + counts["queued_fresh"] > 0:
        return "healthy_active"
    return "idle_queue"


def analyze(data, *, now_override=None, repo_filter=None):
    """Analyze one local v1 pre-PR export and return a structured report."""
    loaded = load_export(data, now_override=now_override)
    all_repos = loaded["repos"]
    if repo_filter is not None:
        if repo_filter not in all_repos:
            raise PrePrError("repo filter is not in authorized repositories")
        selected_repos = [repo_filter]
    else:
        selected_repos = list(all_repos)
    selected_set = set(selected_repos)

    now = loaded["now_minute"]
    baselines = loaded["baselines"]
    streams = loaded["streams"]
    health = loaded["signal_health"]
    obs_minutes = loaded["observed_minutes"]

    by_issue = {src: defaultdict(list) for src in ("assignments", "leases", "progress", "checks")}
    issues_by_repo = {repo: set() for repo in all_repos}
    for src in ("assignments", "leases", "progress", "checks"):
        for event in streams[src]:
            by_issue[src][event["issue"]].append(event)
            issues_by_repo[event["repo"]].add(event["issue"])

    prs_by_repo = defaultdict(list)
    folded_prs, unidentified_by_repo = _fold_prs(streams["prs"], now)
    for pr in folded_prs.values():
        prs_by_repo[pr["repo"]].append(pr)
        if pr["issue"] is not None:
            issues_by_repo[pr["repo"]].add(pr["issue"])
    for repo, rows in unidentified_by_repo.items():
        for row in rows:
            issues_by_repo[repo].add(row["issue"])

    all_issue_states = {}
    states_by_repo = {repo: {} for repo in all_repos}
    for repo in all_repos:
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
        _mark_closed_pr_work(states_by_repo[repo], prs_by_repo[repo])

    slot_conflicts, slot_conflict_attempts, resolved_slot_overlaps = _detect_slot_conflicts(
        all_issue_states, now
    )

    issue_reports = {}
    repo_reports = {}
    fleet_active_intervals = []
    fleet_recovered_intervals = []
    fleet_unknown_slots = 0
    fleet_lower_bound = False
    fleet_recovered_unknown = False

    for repo in selected_repos:
        firm_map, closed_map, cand_map, amb_map, unmatched = _resolve_prs_for_repo(
            repo, states_by_repo[repo], prs_by_repo[repo], unidentified_by_repo[repo]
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
                resolved_slot_overlaps[issue],
                selected_set,
                health[repo],
                obs_minutes[repo],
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
        repo_recovered_unknown = health[repo]["prs"]["status"] in ("missing", "denied") or any(
            row["recovered_blocked_slot_minutes"] is None for row in repo_records
        )
        fleet_recovered_unknown |= repo_recovered_unknown
        slot_summary = _partition_slot_minutes(repo_active, repo_recovered,
                                               recovered_unknown=repo_recovered_unknown)
        repo_coverage_gap = any(
            health[repo][src]["status"] != "fresh" for src in ("assignments", "leases")
        )
        repo_lower_bound = repo_unknown_slots > 0 or repo_coverage_gap or repo_recovered_unknown
        fleet_lower_bound = fleet_lower_bound or repo_lower_bound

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
            "blocked_hours_is_lower_bound": repo_lower_bound,
            "active_blocked_hours_is_lower_bound": repo_lower_bound,
            "unmatched_prs": unmatched,
        }

    fleet_counts = Counter(r["classification"] for r in issue_reports.values())
    fleet_slots = _partition_slot_minutes(fleet_active_intervals, fleet_recovered_intervals,
                                          recovered_unknown=fleet_recovered_unknown)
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
    dedup_selected = {
        src: sum(loaded["deduplicated_by_repo"][repo][src] for repo in selected_repos)
        for src in SOURCES
    }

    return {
        "version": 1,
        "dry_run": True,
        "now_minute": now,
        "max_source_age": loaded["max_source_age"],
        "lease_ttl": loaded["lease_ttl"],
        "repos": selected_repos,
        "baselines": baselines,
        "deduplicated_events": dedup_selected,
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
            "blocked_hours_is_lower_bound": fleet_lower_bound,
            "active_blocked_hours_is_lower_bound": fleet_lower_bound,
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
        rec = row["recovered_blocked_slot_hours"]
        return f"unknown ({rec:.2f}h rec)" if rec else "unknown"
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
        f"(active: {_fmt_hours(summary['active_blocked_slot_hours'], summary['active_blocked_hours_is_lower_bound'])}, "
        f"recovered: {_fmt_hours(summary['recovered_blocked_slot_hours'])}"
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
    repo_signal_actions = []
    for repo, row in report["repositories"].items():
        gaps = [
            f"{src}:{info['status']}"
            for src, info in row["signal_health"].items()
            if info["status"] != "fresh"
        ]
        if gaps:
            has_denied = any(info["status"] == "denied" for info in row["signal_health"].values())
            code = "check_access_boundary" if has_denied else "refresh_signals"
            repo_signal_actions.append((repo, code, gaps))

    lines += ["## Recommended interventions", ""]
    if actionable or repo_signal_actions:
        lines += scorecard.table(
            ["Target", "Intervention", "Safe to reclaim", "Guidance", "Reason"],
            [
                [
                    f"`{row['issue']}`",
                    f"`{row['intervention']}`",
                    "yes" if row["safe_to_reclaim"] else "no",
                    row["intervention_guidance"],
                    "; ".join(row["reasons"]),
                ]
                for row in actionable
            ] + [
                [
                    f"`{repo}`",
                    f"`{code}`",
                    "no",
                    INTERVENTIONS[code],
                    f"repository signals degraded ({', '.join(gaps)})",
                ]
                for repo, code, gaps in repo_signal_actions
            ],
        )
    else:
        lines += ["No intervention needed.", ""]

    return "\n".join(lines)
