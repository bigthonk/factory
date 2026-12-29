"""Compare a saved observer roster with outstanding assignments and GitHub outcomes."""
from collections import defaultdict
from datetime import datetime, timezone
import json

from dispatcher import plan
from operations.dispatch_observer import observer, roster
from .reconcile import associations, github_evidence, inventory_sources, lease_key


def check_binding(row):
    roster.label(row["issue"])
    if row["generation"] is not None:
        plan.integer(row["generation"], "owner generation")
    if row["revision"] is not None:
        roster.label(row["revision"])
    if "pull" in row:
        plan.integer(row["pull"], "pull", 1)


def assignments(project, times, saved):
    """Keep even partial positives. Only identical copies on one shard coalesce."""
    issues = defaultdict(set)
    for issue, attempts in saved.items():
        for attempt in attempts:
            issues[attempt].add(issue)
    unique = defaultdict(dict)
    for name, stamp in times.items():
        roster.label(name)
        for row in project["shards"][name]["data"] or []:
            plan.fields(row, "assignment", ("issue", "attempt_id", "generation", "revision",
                                            "state", "expires", "worker"), ("pull",))
            check_binding(row)
            lease = row.copy()
            del lease["generation"], lease["revision"]
            issue, attempt = lease_key(lease, stamp)
            issues[roster.label(attempt)].add(issue)
            witness = dict(row, shard=name)
            unique[issue][json.dumps(witness, sort_keys=True)] = witness
    owners = {issue: [rows[k] for k in sorted(rows)] for issue, rows in unique.items()}
    conflicts = {issue for keys in issues.values() if len(keys) > 1 for issue in keys}
    return owners, conflicts


def in_gap(at, watermark, observed):
    """Use whole Unix minutes like the saved observer. Same-minute order is unknown."""
    if not isinstance(at, str):
        return False
    try:
        date = datetime.strptime(at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    return watermark < date.timestamp() // 60 <= observed


def delivery(issue, pulls, old, watermark, observed):
    """Require the adapter's current first landing to name the bound PR head."""
    if issue.get("status") == "reopened":
        return "reopened", None
    if (issue.get("github_state") != "closed" or issue.get("status") != "landed"
            or type(issue.get("reopens")) is not int or issue["reopens"] < 0):
        return "no_verified_landing", None
    at = issue.get("landed_at")
    if not in_gap(at, watermark, observed):
        return "uncertain_landing_time", None
    if issue.get("associations") is None:
        return "missing_associations", None
    if not isinstance(issue["associations"], list):
        raise ValueError("expected associations")
    matches = set()
    for tie in issue["associations"]:
        number = plan.integer(tie["pull"], "pull", 1)
        if tie["strength"] != "confirmed" or ("pull" in old and number != old["pull"]):
            continue
        pull = pulls.get(str(number))
        if not isinstance(pull, dict):
            return "missing_pull", None
        if pull.get("state") != "merged":
            continue
        landing, checks = pull.get("landing"), pull.get("checks")
        if not isinstance(landing, dict) or not isinstance(checks, dict):
            return "missing_pr_evidence", None
        if (landing.get("state") == "landed" and landing.get("at") == at
                and checks.get("revision") == old["revision"]):
            matches.add(number)
    if len(matches) != 1:
        return "unverified_landed_revision", None
    return None, dict(pull=matches.pop(), at=at)


def waiting(reason):
    return dict(status="waiting_for_proof", reason=reason)


def ownership(attempt, old, owner, issue, now):
    if owner["generation"] is None or owner["revision"] is None:
        return waiting("unknown_owner_binding")
    live = owner["state"] == "active" and owner["expires"] > now
    if owner["generation"] > old["generation"]:
        if live and owner["worker"] != "exited":
            return dict(status="superseded", reason="newer_lease")
        return waiting("unresolved_replacement")
    if (owner["generation"] != old["generation"] or owner["attempt_id"] != attempt
            or owner["revision"] != old["revision"]
            or ("pull" in old and "pull" in owner and old["pull"] != owner["pull"])):
        return dict(status="conflicting_ownership", reason="different_binding")
    if not live or owner["worker"] != "running":
        return waiting("unverified_live_owner")
    reasons = set()
    associations(issue, reasons)
    if (reasons or type(issue.get("reopens")) is not int or issue["reopens"]
            or issue.get("landed_at") is not None
            or "pull" in old or "pull" in owner):
        return waiting("issue_or_pr_requires_review")
    return dict(status="continuing", reason="same_live_assignment")


def compare_project(saved, binding, revisions, project, previous, generation, now, gaps):
    plan.fields(project, "current project", (), ("shards", "github"))
    expected, attempts = binding.get("expected", []), binding.get("attempts", {})
    watermark = max(saved["queue"] or 0, saved["dispatcher"] or 0,
                    previous["observed"] if previous else 0)
    times = inventory_sources(dict(project, expected=expected), previous, generation,
                              watermark, now, gaps)
    owners, conflicts = assignments(project, times, attempts)
    inventory_complete = not gaps
    github = project.get("github")
    observed, issues = github_evidence(github, times, now, gaps)
    data = (github or {}).get("data") or {}
    pulls = data.get("pulls")
    if pulls is None:
        gaps.add("github:missing_pulls")
    elif not isinstance(pulls, dict):
        raise ValueError("expected pull map")
    if not isinstance(revisions, dict):
        raise ValueError("expected saved bindings")
    by_attempt = {a: i for i, ids in attempts.items() for a in ids}
    for attempt, old in revisions.items():
        plan.fields(old, "saved binding", ("issue", "generation", "revision"), ("pull",))
        check_binding(old)
        if by_attempt.get(attempt) != old["issue"]:
            raise ValueError("unpaired saved binding")

    rows = []
    for attempt, issue in sorted(by_attempt.items()):
        old = revisions.get(attempt)
        current, outcome = owners.get(issue, []), issues.get(issue)
        if issue in conflicts or len(current) > 1:
            decision = dict(status="conflicting_ownership", reason="competing_assignments")
        elif gaps:
            decision = waiting("coverage_gap")
        elif not old or old["generation"] is None or old["revision"] is None:
            decision = waiting("missing_binding")
        elif not isinstance(outcome, dict):
            decision = waiting("missing_issue")
        elif current:
            decision = ownership(attempt, old, current[0], outcome, now)
        else:
            reason, landing = delivery(outcome, pulls, old, watermark, observed)
            decision = waiting(reason) if reason else dict(
                status="independently_completed", landing=landing)
        rows.append(dict(issue=issue, attempt_id=attempt, saved=old, **decision))
    return dict(attempts=rows, assignments=owners, inventory_complete=inventory_complete,
                unbound_claims=sorted(set(saved["claims"]) - set(attempts)),
                gaps=sorted(gaps), shards=times, github_observed=observed)


def compare_gap(snapshot, bindings, current, now):
    plan.integer(now, "minute")
    claims, status, last = roster.unpack(snapshot)
    roster.check_claim_ids(claims)
    plan.fields(bindings, "saved revisions", ("previous", "projects"))
    plan.fields(current, "current inventory", ("generation", "projects"))
    generation = plan.integer(current["generation"], "generation")
    for source in (bindings, current):
        projects = source["projects"]
        if not isinstance(projects, dict) or projects.keys() - claims["projects"].keys():
            raise ValueError("unexpected project")
    previous = last["previous"] if last else None
    if bindings["previous"] is not None:
        observer.stamp(bindings["previous"])
    gaps = set()
    if status not in ("complete", "confirmed_empty"):
        gaps.add("incomplete_roster")
    if not previous or bindings["previous"] != previous:
        gaps.add("unpaired_revisions")
    if previous and generation < previous["generation"]:
        gaps.add("old_generation")
    results = {}
    for repo, saved in sorted(claims["projects"].items()):
        binding = last["projects"].get(repo, {}) if last else {}
        results[repo] = compare_project(
            saved, binding, bindings["projects"].get(repo, {}),
            current["projects"].get(repo, {}), previous, generation, now, gaps.copy())
    return dict(minute=now, generation=generation, previous=previous, roster_status=status,
                projects=results, keep_all_holds=True, automatic_restarts=0)
