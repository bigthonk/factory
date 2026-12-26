"""Project local, per-repository observations onto the refill planner's input."""
from collections import defaultdict

from dispatcher import plan
from scheduling.refill import report


SOURCES = ("queue", "dispatcher", "assignments", "prs")


def observations(project, now):
    plan.fields(project, "project", ("target",), SOURCES)
    data, observed, problems = {}, {}, defaultdict(set)
    for name in SOURCES:
        source = project.get(name)
        observed[name] = None
        if source is None:
            problems[name].add("missing")
            continue
        plan.fields(source, name, ("observed", "complete", "data"))
        observed[name] = source["observed"]
        problem = report.problem(report.age(now, observed[name]))
        if type(source["complete"]) is not bool:
            raise ValueError("expected boolean coverage")
        # Validate and retain supplied observations even with incomplete coverage.
        if source["data"] is not None:
            data[name] = source["data"]
        else:
            problems[name].add("missing")
        if not source["complete"]:
            problems[name].add("partial")
        if problem:
            problems[name].add(problem)
    return data, observed, problems


def dispatcher_claims(snapshot, problems):
    if snapshot is None:
        return []
    if not isinstance(snapshot, dict):
        raise ValueError("expected dispatcher snapshot")
    # As in refill, validate the available collections without planning with gaps.
    missing = {k: [] for k in ("tasks", "claims", "completed")
               if k in snapshot and snapshot[k] is None}
    plan.load({**snapshot, **missing})
    if missing:
        problems["dispatcher"].add("missing_collections")
    return snapshot["claims"] or []


def reconcile(data, now, problems):
    """Keep each witness in the audit, but reserve the union once per issue."""
    snapshot = data.get("dispatcher")
    rows = {"dispatcher": dispatcher_claims(snapshot, problems),
            "assignments": data.get("assignments", []), "prs": data.get("prs", [])}

    evidence, expired = {}, []
    assigned, open_prs = set(), set()
    for source, records in rows.items():
        if not isinstance(records, list):
            raise ValueError("expected claim list")
        for record in records:
            if source != "dispatcher":
                extra = ("expires",) if source == "assignments" else ()
                plan.fields(record, source, ("id", "issue", "reads", "writes", *extra))
                plan.names([record["id"], record["issue"]], source)
                for key in ("reads", "writes"):
                    plan.scope(record[key], key)
            if source == "assignments" and plan.integer(record["expires"], "expires") <= now:
                expired.append(record)
                continue
            issue = record["issue"]
            if not record["reads"] and not record["writes"]:
                problems[source].add("missing_scope")
            if source == "prs":
                open_prs.add(issue)
            else:
                assigned.add(issue)
            evidence.setdefault(issue, []).append(dict(record, source=source))

    if snapshot is not None and set(evidence).intersection(snapshot["completed"] or []):
        problems["dispatcher"].add("claimed_and_completed")

    claims = []
    for issue, witnesses in sorted(evidence.items()):
        claim = {"issue": issue}
        for key in ("reads", "writes"):
            claim[key] = sorted({path for row in witnesses for path in row[key]})
        claims.append(claim)
    return claims, evidence, expired, sorted(assigned - open_prs)


def export(bundle, now):
    plan.integer(now, "minute")
    plan.fields(bundle, "bundle", ("projects",))
    if not isinstance(bundle["projects"], dict):
        raise ValueError("expected projects")
    projects, audit = {}, {}
    for repo, project in bundle["projects"].items():
        data, observed, problems = observations(project, now)
        claims, evidence, expired, without_pr = reconcile(data, now, problems)
        queue = data.get("queue")
        if queue is not None and not isinstance(queue, dict):
            raise ValueError("expected queue map")
        # Validate dispositions before withholding an unusable queue from preview.
        report.inventory(queue, None, {})
        holds = {i: state for i, state in (queue or {}).items() if state in report.HOLDS}
        # A minimum alone could hide a future timestamp behind a current one.
        times = [observed[key] for key in ("dispatcher", "assignments", "prs")]
        oldest = min(times) if None not in times else None
        snapshot = None
        if problems.keys() <= {"queue"}:
            snapshot = dict(data["dispatcher"], claims=claims)
        projects[repo] = dict(target=project["target"], dispatcher=snapshot,
                              queue=None if "queue" in problems else queue,
                              observed=dict(queue=observed["queue"], dispatcher=oldest))
        audit[repo] = dict(observed=observed, claims=evidence,
                           problems={key: sorted(reasons) for key, reasons in problems.items()},
                           expired=None if "assignments" in problems else expired,
                           holds=None if "queue" in problems else holds,
                           assigned_without_open_pr=without_pr)

    result = dict(projects=projects)
    # Validate the exact public envelope and surface any planner-only contradictions.
    for repo, row in report.preview(result, now)["projects"].items():
        audit[repo]["unknown"] = row["unknown"]
        if row["unknown"]:
            audit[repo]["assigned_without_open_pr"] = None
    return result, dict(minute=now, projects=audit)
