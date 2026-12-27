"""Project one authorized retained finding into a dependency frontier."""
from collections import defaultdict

from examples.retained_finding import follow
from examples.retained_finding.history import validate
from metrics.handoff_audit.inputs import fields, require
from scheduling.dependency_frontier.evidence import reconcile
from scheduling.idle.snapshot import identifier


RESULT = {
    "retained": "passed",
    "restoration": "passed",
    "reversal": "reverted",
    "replacement": "superseded",
    "reverted_at_landing": "failed",
    "unknown": None,
}


def _bind(mapping, plan, repository):
    fields(plan, ("writer", "revisions", "rules"), ("replacement",))
    validate(plan["revisions"])
    fields(mapping, ("issue", "condition", "original", "writer", "evidence",
                     "artifact", "expected"))
    issue = identifier(mapping["issue"], issue=True)
    condition = identifier(mapping["condition"])
    original = mapping["original"]
    require(original == plan["revisions"][0] and mapping["writer"] == plan["writer"])
    require(isinstance(plan["rules"], dict) and original in plan["rules"])
    rule = plan["rules"][original]
    require(issue == repository + "#" + rule["issue"])
    require(all(mapping[key] == rule[key] for key in ("evidence", "artifact", "expected")))
    return issue, condition


def _history(revisions, finding, observations, condition):
    # The frontier has validated distinct observations. Require the same
    # first-parent ordering and never let a manual result fill a Git gap.
    extra = {row["revision"]: row["results"] for row in observations}
    require(list(extra) == [rev for rev in revisions if rev in extra])
    require(all(condition not in results for results in extra.values()))
    window = finding["report"]["window"]
    if window is None:
        states = [finding["current"]] + ["unknown"] * (len(revisions) - 1)
    else:
        states = ["retained"] + [row["state"] for row in window["history"]]
    require(len(states) == len(revisions))
    return [dict(revision=rev, results={**extra.get(rev, {}), condition: RESULT[state]})
            for rev, state in zip(revisions, states)]


def _reviews(report, prerequisite, outcomes):
    # Walk only unresolved, visible edges. A verified intermediate landing
    # ends a branch, and a cycle must not cause repeated requests.
    if report["issues"] is None or outcomes is None:
        return None
    children = defaultdict(list)
    for issue, row in report["issues"].items():
        for parent in row["waiting_on"]:
            children[parent].append(issue)
    seen = {prerequisite}
    pending = [prerequisite]
    reviews = []
    while pending:
        for child in children[pending.pop()]:
            if child not in seen:
                seen.add(child)
                pending.append(child)
                if outcomes.get(child) == "in_progress":
                    reviews.append(child)
    return sorted(reviews)


def evaluate(root, plan, snapshots, mapping, snapshot, evidence, *, project, repository, vault):
    """Return a private frontier and advisory reviews without changing claims."""
    # Validate the scheduling scope and inputs before consulting the object store.
    report = reconcile(snapshot, evidence, [repository])
    issue, condition = _bind(mapping, plan, repository)
    revisions = plan["revisions"]
    requirement = (evidence["requirements"] or {}).get(issue)
    if requirement is not None:
        require(condition in requirement["mandatory"])
        require(requirement["revision"] == revisions[-1])

    finding = follow(root, plan, snapshots, project=project, repository=repository, vault=vault)
    observations = (evidence["history"] or {}).get(issue)
    if observations is not None:
        history = evidence["history"].copy()
        history[issue] = _history(revisions, finding, observations, condition)
        report = reconcile(snapshot, dict(evidence, history=history), [repository])

    return dict(finding=finding["current"], frontier=report,
                review_claims=_reviews(report, issue, snapshot["outcomes"]))
