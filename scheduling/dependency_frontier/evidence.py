"""Check mandatory results before crediting a landed dispatcher completion."""

from dispatcher import plan as dispatch
from scheduling.idle.snapshot import identifier

from .frontier import _load, _report


def _scoped(rows, allowed):
    if rows is None:
        return {}
    if not isinstance(rows, dict):
        raise ValueError("expected an issue map")
    for issue in rows:
        if identifier(issue, issue=True).partition("#")[0] not in allowed:
            raise ValueError("issue outside authorized repositories")
    return rows


def _observations(history):
    # The caller supplies chronological observations. Never combine passes
    # from different revisions, even when a replacement omits a condition.
    if not isinstance(history, list):
        raise ValueError("expected a revision list")
    seen = set()
    latest = None
    previous = {}
    current = {}
    for row in history:
        dispatch.fields(row, "observation", ("revision", "results"))
        revision = identifier(row["revision"])
        if revision in seen:
            raise ValueError("duplicate revision")
        seen.add(revision)
        if not isinstance(row["results"], dict):
            raise ValueError("expected a result map")
        for name, result in row["results"].items():
            identifier(name)
            if result not in ("passed", "failed", "reverted", "superseded", None):
                raise ValueError("invalid condition result")
        for name, result in current.items():
            if result is not None:
                previous[name] = dict(revision=latest, result=result)
        latest, current = revision, row["results"]
    return latest, current, previous


def _check(requirement, history):
    target = None
    mandatory = []
    gaps = []
    if requirement is None:
        gaps.append("requirements_missing")
    else:
        dispatch.fields(requirement, "requirement", ("revision", "mandatory"))
        target = identifier(requirement["revision"])
        mandatory = dispatch.names(requirement["mandatory"], "mandatory")
        if not mandatory or len(mandatory) != len(requirement["mandatory"]):
            raise ValueError("expected distinct mandatory conditions")
        for name in mandatory:
            identifier(name)

    if history is None:
        gaps.append("history_missing")
        history = []
    latest, current, previous = _observations(history)
    if latest and target and latest != target:
        gaps.append("revision_mismatch")
    conditions = {}
    for name in mandatory:
        result = current.get(name)
        if result is None:
            gaps.append("result_missing")
        conditions[name] = dict(result=result, previous=previous.get(name))
    verified = not gaps and all(row["result"] == "passed" for row in conditions.values())
    return dict(revision=target, latest_revision=latest, conditions=conditions,
                unknowns=sorted(set(gaps)), verified=verified)


def reconcile(snapshot, evidence, repositories):
    """Filter completions through authorized acceptance evidence and run the frontier."""
    allowed, held, completed, outcomes, tasks = _load(snapshot, repositories)
    dispatch.fields(evidence, "evidence", ("requirements", "history"))
    requirements = _scoped(evidence["requirements"], allowed)
    history = _scoped(evidence["history"], allowed)
    landed = {issue for issue, status in outcomes.items() if status == "landed"}
    checks = {}
    for issue in sorted(landed | requirements.keys() | history.keys()):
        check = _check(requirements.get(issue), history.get(issue))
        # Preserve conflicting completions on open or reopened issues. Removing
        # them would let the frontier schedule work despite the conflict.
        if issue in landed and completed is not None and not check["verified"]:
            completed.discard(issue)
        check["completed"] = None if completed is None else (
            issue in completed and issue in landed)
        checks[issue] = check

    report = _report(snapshot, allowed, held, completed, outcomes, tasks)
    report["acceptance"] = checks
    missing = [key for key, value in evidence.items() if value is None]
    report["missing_sources"] = sorted(report["missing_sources"] + missing)
    report["unknown"] |= bool(missing) or any(check["unknowns"] for check in checks.values())
    return report
