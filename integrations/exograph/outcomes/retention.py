"""Trace one explicitly attributed artifact per handoff in a frozen issue export."""
import re

from integrations.exograph import delivery_receipts as receipts
from integrations.exograph.audit_export import check_project
from integrations.exograph.audit_export.export import anonymize
from integrations.github.outcomes import reconstruct
from metrics.handoff_audit import audit, inputs
from metrics.handoff_audit.inputs import fields, require
from metrics.memory import report as memory
from metrics.scorecard import scorecard

from . import _number, _pulls


def project_landing(github, *, repository, issue, attempt, pull, event):
    """Project a firm direct landing from a completed GitHub sync, including squashes."""
    if github is None:
        return None
    require(scorecard.is_name(repository) and repository == github.repository)
    require(scorecard.is_name(attempt) and scorecard.is_name(event))
    require(isinstance(issue, str) and re.fullmatch("[1-9][0-9]{0,9}", issue))
    _number(pull)
    report = reconstruct(github.snapshot)
    _, chain = _pulls(dict(issue=issue, pull=pull), github.snapshot, report)
    if not chain:
        return None
    first = chain[0]
    if first["outcome"] != "landed" or first["via"] != pull or not first["merge"]:
        return None
    return dict(repository=repository, issue=issue, event=event, attempt=attempt,
                change=f"pull-{pull}", revision=first["merge"])


def _spec(raw):
    if raw is None:
        return None
    fields(raw, ("scope", "evidence", "assignment", "cached_at", "rendered_at", "expires_at"))
    spec = receipts.Spec(**raw)
    require(receipts._valid_spec(spec))
    return spec


def _delivery(data, trial):
    """Compare actual receiver input, checking its scope against the trusted inventory."""
    for key in ("assignment", "snapshot"):
        require(trial.get(key) is None or receipts._is_digest(trial[key]))
    selected = _spec(trial.get("selected"))
    entry = trial.get("entry")
    if entry is not None:
        fields(entry, ("scope", "assignment", "entered_at", "origin"))
        require(receipts._is_digest(entry["scope"]) and receipts._is_digest(entry["assignment"])
                and memory.is_count(entry["entered_at"]))
        entry = receipts.Entry(**dict(entry, origin=_spec(entry["origin"])))
    result = receipts.report(selected, entry, max_age=data["max_age"])
    if result["matches"] is not True:
        # Different request bytes need not mean the finding was absent.
        return None
    expected = receipts.worker_entry(
        data["repository"], data["vault"], data["issue"], trial["attempt"],
        received_digest=entry.assignment, origin=entry.origin, now=entry.entered_at)
    if (expected == entry and trial.get("assignment") == selected.assignment
            and trial.get("snapshot") == selected.evidence):
        return True
    return None


def _references(row, names, optional=()):
    fields(row, names, optional)
    for key, value in row.items():
        if key in optional and value is None:
            continue
        if key == "independent":
            require(type(value) is bool)
        elif key == "minute":
            require(memory.is_count(value))
        else:
            require(scorecard.is_name(value))


def _independent(row, authors):
    return row["independent"] and row["by"].lower() not in authors


def _accepted(data, events, authors):
    """Resolve exactly the audit's first completion. A reopen invalidates this conclusion."""
    approval, landing = data.get("acceptance"), data.get("landing")
    if approval is not None:
        _references(approval, ("event", "attempt", "revision", "by", "independent"))
    if landing is not None:
        _references(landing, ("repository", "issue", "event", "attempt", "change", "revision"))
    completed = inputs.first_acceptances(events)
    if not completed:
        return data["as_of"], len(events), None
    _, (end, proof, changes) = completed[0]
    minute = events[end][1]["minute"]
    if (not approval or not landing or not _independent(approval, authors)
            or landing["repository"] != data["repository"] or landing["issue"] != data["issue"]
            or approval["event"] != events[proof][1]["id"]
            or approval["attempt"] != landing["attempt"]
            or approval["revision"] != landing["revision"]
            or changes != [landing["change"]] or proof != end
            or any(e["kind"] == "reopened" for _, e in events[end + 1:])):
        return minute, end, None
    for _, event in events[:end + 1]:
        if (event["id"] == landing["event"] and event["kind"] == "landed"
                and event.get("change") == landing["change"] and "into" not in event):
            return minute, end, dict(landing, minute=event["minute"])
    return minute, end, None


def _actions(trial, start, end, completion, landing, authors, cutoff):
    check = trial.get("check")
    if check is not None:
        _references(check, ("attempt", "evidence", "artifact", "revision", "by",
                            "independent", "minute"), ("observed",))
        require(check["minute"] <= cutoff)
    if trial.get("actions") is None:
        return None, None
    actions = trial["actions"]
    require(isinstance(actions, list) and len(actions) <= 1)
    if not actions:
        return [], None
    edit = actions[0]
    _references(edit, ("id", "minute", "change", "evidence", "expected"))
    require(edit["evidence"] == trial["evidence"] and start <= edit["minute"] <= end)
    action = {k: edit[k] for k in ("id", "minute", "change")}
    retained = None
    if (landing and check and _independent(check, authors) and check.get("observed") is not None
            and check["attempt"] == landing["attempt"] == trial["attempt"]
            and check["evidence"] == trial["evidence"] and check["artifact"] == edit["id"]
            and check["revision"] == landing["revision"] and edit["change"] == landing["change"]
            and edit["minute"] <= landing["minute"] and check["minute"] >= completion):
        retained = edit["expected"] == check["observed"]
        action["check"] = dict(minute=check["minute"], by=check["by"], retained=retained)
    return [action], retained


def assess(data, project):
    """Return fixed stage results in inventory order and a private handoff audit bundle."""
    fields(data, ("project", "repository", "vault", "issue", "max_age", "as_of",
                  "events", "memory", "trials"), ("acceptance", "landing"))
    check_project(project)
    require(project == data["project"])
    require(all(scorecard.is_name(data[k]) for k in ("repository", "vault", "issue")))
    cutoff = data["as_of"]
    require(memory.is_count(cutoff) and memory.is_count(cutoff + 1)
            and memory.is_count(data["max_age"]))
    events = inputs.stream(data, "events", scorecard.validate, cutoff)
    mem = inputs.stream(data, "memory", memory.validate, cutoff)
    for label, records in (("events", events), ("memory", mem)):
        require(len(records) == len(data[label]))
        require(all(e["issue"] == data["issue"] for _, e in records))
    require(all(e["kind"] in ("assigned", "read", "cited") for _, e in mem))
    spans = scorecard.collect([e for _, e in events])[0][data["issue"]]["attempts"]
    workers = {}
    for _, row in mem:
        if row["kind"] == "assigned":
            require(row["attempt"] not in workers)
            workers[row["attempt"]] = row["worker"]
    authors = {w.lower() for w in workers.values()}
    trials = data["trials"]
    require(isinstance(trials, list) and trials)
    seen = set()
    for trial in trials:
        fields(trial, ("attempt", "writer", "evidence"),
               ("selected", "entry", "assignment", "snapshot", "actions", "check"))
        require(all(scorecard.is_name(trial[k]) for k in ("attempt", "writer", "evidence")))
        attempt = trial["attempt"]
        require(attempt not in seen and attempt in spans and attempt in workers)
        seen.add(attempt)
        authors.add(trial["writer"].lower())

    completion, position, landing = _accepted(data, events, authors)
    # An attempt can start after completion even in the same minute.
    require(seen <= {e.get("attempt") for _, e in events[:position] if e["kind"] == "started"})
    observations, results = [], []
    for number, trial in enumerate(trials, 1):
        attempt = trial["attempt"]
        span = spans[attempt]
        start = span["start"]
        end = completion if span["stop"] is None else min(span["stop"], completion)
        require(start is not None and start <= end)
        require(workers[attempt].lower() != trial["writer"].lower())
        rows = [(n, e) for n, e in mem if e["attempt"] == attempt]
        require(any(e["kind"] == "assigned" and e["memory"] == "on" for _, e in rows))
        during = [(n, e) for n, e in rows if start <= e["minute"] <= end]
        cited = audit.contains(during, "cited", trial["evidence"])
        delivered = _delivery(data, trial)
        actions, retained = _actions(trial, start, end, completion, landing, authors, cutoff)
        fact = dict(id=f"trial-{number}", kind="handoff", minute=cutoff, issue=data["issue"],
                    attempt=attempt, writer=trial["writer"], evidence=trial["evidence"])
        if delivered is not None:
            fact["delivered"] = delivered
        if actions is not None:
            fact["actions"] = actions
        observations.append(fact)
        results.append(dict(trial=number, delivered=delivered, cited=cited,
                            applied=None if actions is None else bool(actions),
                            retained=retained, reverted=None if retained is None else not retained))

    bundle = dict(events=data["events"], memory=data["memory"], audit=observations)
    # "memory" is also a literal on assignment rows. Anonymize each row separately.
    private = {name: [anonymize(project, row) for row in rows] for name, rows in bundle.items()}
    audit.build(private, 0, cutoff + 1, cutoff + 1)
    return results, {project: private}
