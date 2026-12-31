"""Review old observer holds against a single, authorized restart inventory."""
from collections import defaultdict

from dispatcher import plan
from operations.dispatch_observer import observer
from scheduling.refill import report as refill


def coverage(source, now, gaps, name):
    if type(source["complete"]) is not bool:
        raise ValueError("expected explicit coverage")
    if not source["complete"]:
        gaps.add(f"{name}:partial")
    if source["data"] is None:
        gaps.add(f"{name}:missing_data")
    problem = refill.problem(refill.age(now, source["observed"]))
    if problem:
        gaps.add(f"{name}:{problem}")


def lease_key(row, stamp):
    plan.fields(row, "lease", ("issue", "attempt_id", "state", "expires", "worker"),
                ("pull",))
    issue, attempt = row["issue"], row["attempt_id"]
    plan.names([issue, attempt], "lease IDs")
    plan.integer(row["expires"], "expiry")
    if row["state"] not in ("active", "completed", "cancelled", "expired"):
        raise ValueError("unknown lease state")
    if row["state"] == "expired" and row["expires"] > stamp["observed"]:
        raise ValueError("premature expiry")
    if row["worker"] not in ("running", "exited", None):
        raise ValueError("unknown worker evidence")
    if "pull" in row:
        plan.integer(row["pull"], "published pull", 1)
    return issue, attempt


def inventory_sources(project, previous, generation, watermark, now, gaps):
    """Check the same shard fence for restart and observation-gap comparisons."""
    expected = plan.names(project.get("expected", []), "expected shards")
    if not expected:
        gaps.add("missing_roster")
    shards = project.get("shards", {})
    if not isinstance(shards, dict):
        raise ValueError("expected shard map")
    times = {}
    for name in sorted(set(expected).union(shards)):
        plan.names([name], "shard")
        if name not in expected:
            gaps.add(f"{name}:unexpected")
        shard = shards.get(name)
        if shard is None:
            gaps.add(f"{name}:missing")
            continue
        plan.fields(shard, "shard", ("producer", "generation", "observed", "complete", "data"))
        stamp = observer.stamp(shard)
        times[name] = stamp
        if (not previous or stamp["producer"] != previous["producer"]
                or stamp["generation"] != generation or stamp["observed"] <= watermark):
            gaps.add(f"{name}:wrong_epoch")
        coverage(shard, now, gaps, name)
        rows = shard["data"]
        if rows is None:
            continue
        if not isinstance(rows, list):
            raise ValueError("expected attempt list")
    return times


def inventories(project, previous, generation, watermark, now, gaps):
    """Index positive evidence even from partial shards. Never infer the roster."""
    times = inventory_sources(project, previous, generation, watermark, now, gaps)
    leases = defaultdict(dict)
    for name, stamp in times.items():
        for row in project["shards"][name]["data"] or []:
            issue, attempt = lease_key(row, stamp)
            # A repeated row in one import cannot create a second decision.
            key = (name, attempt)
            if leases[issue].setdefault(key, row) != row:
                raise ValueError("conflicting lease evidence")
    return times, leases


def github_evidence(source, times, now, gaps):
    if source is None:
        gaps.add("github:missing")
        return None, {}
    plan.fields(source, "github", ("observed", "complete", "data"))
    coverage(source, now, gaps, "github")
    data, observed = source["data"], source["observed"]
    # A negative export from the same minute can predate the last exit.
    if observed is not None and any(observed <= s["observed"] for s in times.values()):
        gaps.add("github:before_or_at_inventory")
    if data is None:
        return observed, {}
    if not isinstance(data, dict) or not isinstance(data.get("issues"), dict):
        raise ValueError("expected GitHub outcomes")
    return observed, data["issues"]


def associations(outcome, reasons):
    """Only a known open issue with explicitly empty links can clear this gate."""
    if outcome is None:
        reasons.add("missing_issue")
        return None
    if not isinstance(outcome, dict):
        raise ValueError("expected issue outcome")
    for field in ("attempts", "unidentified_links"):
        if type(outcome.get(field)) is not int or outcome[field] != 0:
            reasons.add("no_clear_open_issue")
    if (outcome.get("github_state") != "open" or outcome.get("status") != "open"
            or outcome.get("unidentified_commits") != []):
        reasons.add("no_clear_open_issue")
    ties = outcome.get("associations")
    if ties is None:
        reasons.add("missing_associations")
        return None
    if not isinstance(ties, list):
        raise ValueError("expected association list")
    pulls = sorted({plan.integer(tie["pull"], "pull", 1) for tie in ties})
    if pulls:
        reasons.add("associated_pr")
    return pulls


def review(attempts, rows, outcome, covered, now):
    reasons = set()
    if not covered:
        reasons.add("coverage_gap")
    pulls = associations(outcome, reasons)
    return assess(attempts, rows, pulls, reasons, now)


def assess(attempts, rows, pulls, reasons, now):
    """Apply the same ownership checks to inventories and saved witnesses."""
    if not attempts:
        reasons.add("missing_attempt_binding")
    seen = {attempt for _, attempt in rows}
    if seen - set(attempts):
        reasons.add("other_attempt")
    if set(attempts) - seen:
        reasons.add("missing_lease")
    if len(rows) != len(seen):
        reasons.add("multiple_shard_owners")

    witnesses = []
    for (name, attempt), row in sorted(rows.items()):
        witness = dict(row, shard=name)
        if "pull" in row:
            reasons.add("published_pr")
            witness["associated"] = None if pulls is None else row["pull"] in pulls
        witnesses.append(witness)

    proposal = "hold"
    if not reasons:
        if all(row["worker"] == "exited" and row["state"] != "active" for row in witnesses):
            proposal = "release_review"
        elif (len(witnesses) == 1 and witnesses[0]["worker"] == "running"
              and witnesses[0]["state"] == "active" and witnesses[0]["expires"] > now):
            proposal = "resume"
        else:
            reasons.add("unresolved_ownership")
    return dict(attempts=attempts, leases=witnesses, pulls=pulls,
                proposal=proposal, reasons=sorted(reasons))


def reconcile(snapshot, evidence, now):
    observer.validate_state(snapshot)
    plan.integer(now, "minute")
    plan.fields(evidence, "restart", ("previous", "generation", "projects"))
    generation = plan.integer(evidence["generation"], "generation")
    previous = snapshot["heartbeat"]
    if evidence["previous"] is not None:
        observer.stamp(evidence["previous"])
    projects = evidence["projects"]
    if not isinstance(projects, dict) or set(projects) - set(snapshot["projects"]):
        raise ValueError("unexpected project")
    results = {}
    for repo, saved in sorted(snapshot["projects"].items()):
        project = projects.get(repo, {})
        plan.fields(project, "project", (), ("expected", "shards", "attempts", "github"))
        gaps = set()
        if not previous or previous != evidence["previous"] or generation <= previous["generation"]:
            gaps.add("unverified_restart")
        watermark = max(saved["queue"] or 0, saved["dispatcher"] or 0,
                        previous["observed"] if previous else 0)
        times, leases = inventories(project, previous, generation, watermark, now, gaps)
        observed, issues = github_evidence(project.get("github"), times, now, gaps)
        bindings = project.get("attempts", {})
        if not isinstance(bindings, dict):
            raise ValueError("expected attempt bindings")
        claims = {}
        for issue in sorted(set(saved["claims"])):
            attempts = plan.names(bindings.get(issue, []), "old attempts")
            claims[issue] = review(attempts, leases[issue], issues.get(issue), not gaps, now)
        results[repo] = dict(watermark=watermark, shards=times, github_observed=observed,
                             gaps=sorted(gaps), claims=claims)
    return dict(minute=now, previous=previous, generation=generation, projects=results)
