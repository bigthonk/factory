"""Bound stale ownership among distinct saved claims, without changing any hold."""
from collections import defaultdict
import json
import re

from dispatcher import plan
from operations.dispatch_observer import observer
from scheduling.refill import report as refill
from .reconcile import assess, lease_key


def chain(reports):
    """Order by the explicit restart fence. Only identical imports can repeat."""
    generations = {}
    for report in reports:
        plan.fields(report, "report", ("minute", "previous", "generation", "projects"))
        plan.fields(report["previous"], "previous", ("producer", "generation", "observed"))
        previous = observer.stamp(report["previous"])
        generation = plan.integer(report["generation"], "generation")
        minute = plan.integer(report["minute"], "minute")
        if generation <= previous["generation"] or minute < previous["observed"]:
            raise ValueError("invalid restart")
        if not isinstance(report["projects"], dict):
            raise ValueError("expected projects")
        existing = generations.setdefault(generation, report)
        if existing is not report and json.dumps(existing, sort_keys=True) != json.dumps(
                report, sort_keys=True):
            raise ValueError("conflicting reports")
    ordered = [generations[key] for key in sorted(generations)]
    if len(ordered) < 2:
        raise ValueError("expected successive restarts")
    for old, new in zip(ordered, ordered[1:]):
        previous = new["previous"]
        if (previous["producer"] != old["previous"]["producer"]
                or previous["generation"] != old["generation"]
                or previous["observed"] < old["minute"]):
            raise ValueError("disconnected restart history")
    return ordered


def project_gaps(project, report):
    """Keep upstream gaps and check the source stamps at the report's own minute."""
    plan.fields(project, "project", ("watermark", "shards", "github_observed", "gaps", "claims"))
    if not isinstance(project["shards"], dict) or not isinstance(project["claims"], dict):
        raise ValueError("expected shards and claims")
    gaps = set(plan.names(project["gaps"], "gaps"))
    watermark = plan.integer(project["watermark"], "watermark")
    previous, minute = report["previous"], report["minute"]
    github = project["github_observed"]
    if refill.problem(refill.age(minute, github)):
        gaps.add("invalid_github_time")
    if not project["shards"]:
        gaps.add("no_inventory")
    current_shards = set()
    for name, source in project["shards"].items():
        plan.names([name], "shard")
        stamp = observer.stamp(source)
        if (stamp["producer"] != previous["producer"]
                or stamp["generation"] != report["generation"]
                or stamp["observed"] <= max(watermark, previous["observed"])
                or refill.problem(refill.age(minute, stamp["observed"]))):
            gaps.add("invalid_inventory_stamp")
        else:
            current_shards.add(name)
        if github is not None and github <= stamp["observed"]:
            gaps.add("github:before_or_at_inventory")
    return sorted(gaps), current_shards


def check_claim(issue, claim, shards, minute):
    """Recheck the lease evidence. GitHub coverage still relies on the saved report."""
    plan.fields(claim, "claim", ("attempts", "leases", "pulls", "proposal", "reasons"))
    attempts = plan.names(claim["attempts"], "attempts")
    reasons = set(plan.names(claim["reasons"], "reasons"))
    pulls = claim["pulls"]
    if pulls is None:
        if "missing_issue" not in reasons:
            reasons.add("missing_associations")
    else:
        if not isinstance(pulls, list):
            raise ValueError("expected pull list")
        for pull in pulls:
            plan.integer(pull, "pull", 1)
        if pulls:
            reasons.add("associated_pr")
    if not isinstance(claim["leases"], list):
        raise ValueError("expected leases")
    rows = {}
    for witness in claim["leases"]:
        if not isinstance(witness, dict):
            raise ValueError("expected lease")
        row = witness.copy()
        shard = row.pop("shard")
        row.pop("associated", None)
        key, attempt = lease_key(row, shards[shard])
        if key != issue or (shard, attempt) in rows:
            raise ValueError("misattributed or duplicate lease")
        rows[shard, attempt] = row
    checked = assess(attempts, rows, pulls, reasons, minute)
    if checked["proposal"] != claim["proposal"]:
        raise ValueError("inconsistent proposal")
    return checked


def summarize(history, latest, gaps, current_shards, conflict):
    """A later suggestion cannot silently forget a prior attempt or publication."""
    attempts, pulls, exited = set(), set(), set()
    reasons = set()
    for claim in history.values():
        attempts.update(claim["attempts"])
        if not claim["attempts"]:
            reasons.add("unknown_binding")
        pulls.update(claim["pulls"] or [])
        # An exit contradicts a running observation in the same or a later
        # generation, regardless of which shard sorts first.
        exited.update(row["attempt_id"] for row in claim["leases"] if row["worker"] == "exited")
        for lease in claim["leases"]:
            attempt = lease["attempt_id"]
            attempts.add(attempt)
            if "pull" in lease:
                pulls.add(lease["pull"])
            if lease["worker"] == "running" and attempt in exited:
                reasons.add("conflicting_worker")
    if pulls:
        reasons.add("pr_evidence")
    if conflict:
        reasons.add("quota_conflict")
    if gaps:
        reasons.add("coverage_gap")
    current = history.get(latest)
    if current is None:
        reasons.add("missing_latest_claim")
    else:
        reasons.update(current["reasons"])
        if attempts - set(current["attempts"]):
            reasons.add("unaccounted_attempt")
    proposal = "hold" if reasons else current["proposal"]
    running = current and any(row["worker"] == "running" and row["shard"] in current_shards
                              for row in current["leases"])
    if pulls or running:
        attribution = "excluded"
    elif proposal == "release_review":
        attribution = "confirmed"
    else:
        attribution = "possible"
    return dict(generations=list(history), attempts=sorted(attempts), known_pulls=sorted(pulls),
                latest_pulls=current["pulls"] if current else None,
                proposal=proposal, reasons=sorted(reasons), stale=attribution)


def compare_project(repo, reports, quota):
    histories = defaultdict(dict)
    gaps = {}
    for report in reports:
        generation = report["generation"]
        current_shards = set()
        if repo not in report["projects"]:
            gaps[generation] = ["missing_project"]
            continue
        project = report["projects"][repo]
        gaps[generation], current_shards = project_gaps(project, report)
        for issue, claim in project["claims"].items():
            plan.names([issue], "issue")
            histories[issue][generation] = check_claim(
                issue, claim, project["shards"], report["minute"])

    latest = reports[-1]["generation"]
    unclaimed = set(plan.names(quota, "quota issues")) if quota is not None else set()
    conflicts = unclaimed.intersection(histories)
    claims = {issue: summarize(history, latest, gaps[latest], current_shards, issue in conflicts)
              for issue, history in histories.items()}
    lower = sum(row["stale"] == "confirmed" for row in claims.values())
    upper = sum(row["stale"] != "excluded" for row in claims.values())
    return dict(gaps=gaps, claims=claims, unique_issues=len(claims),
                observations=sum(map(len, histories.values())),
                stale=dict(lower=lower, upper=upper),
                quota_unclaimed=sorted(unclaimed - conflicts) if quota is not None else None,
                quota_conflicts=sorted(conflicts))


def compare(reports, quota=None):
    reports = chain(reports)
    latest = reports[-1]
    producer = latest["previous"]["producer"]
    repos = {repo for report in reports for repo in report["projects"]}
    if any(not re.fullmatch(r"[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*", repo)
           for repo in repos):
        raise ValueError("invalid project")
    projects = {}
    if quota is not None:
        plan.fields(quota, "quota", ("producer", "generation", "minute", "projects"))
        projects = quota["projects"]
        if (quota["producer"] != producer
                or plan.integer(quota["generation"], "generation") != latest["generation"]
                or plan.integer(quota["minute"], "minute") != latest["minute"]
                or not isinstance(projects, dict) or set(projects) - set(latest["projects"])):
            raise ValueError("unpaired quota inventory")
    return dict(producer=producer, minute=latest["minute"],
                generations=[reports[0]["previous"]["generation"]]
                + [report["generation"] for report in reports],
                projects={repo: compare_project(repo, reports, projects.get(repo))
                          for repo in sorted(repos)})
