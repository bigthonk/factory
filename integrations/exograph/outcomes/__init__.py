"""Propose a linked handoff from recorded evidence. No I/O or approval authority."""
import hashlib
import json
import re
from dataclasses import dataclass

from contracts.events.events import MAX_INT, validate
from integrations.github.outcomes import reconstruct


@dataclass(frozen=True)
class GitHub:
    """A complete read, with an immutable citation assigned by the caller."""

    repository: str
    source: str
    snapshot: dict


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", value):
        raise ValueError("expected a short public reference")
    return value


def _number(value):
    if type(value) is not int or not 1 <= value <= MAX_INT:
        raise ValueError("expected a positive record or pull number")
    return value


def _choice(value, options):
    if value not in options:
        raise ValueError("unexpected evidence label")
    return value


def _link(prior):
    required = {"issue", "run", "attempt", "revision", "author", "finding",
                "repository", "record", "pull", "position"}
    if not isinstance(prior, dict) or not required.issubset(prior):
        raise ValueError("incomplete earlier reference")
    link = {k: _id(prior[k]) for k in ("issue", "run", "attempt", "revision", "author", "finding")}
    repository = prior["repository"]
    if not isinstance(repository, str) or not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", repository):
        raise ValueError("invalid repository")
    if not re.fullmatch(r"[1-9][0-9]{0,9}", link["issue"]):
        raise ValueError("invalid issue")
    return dict(link, repository=repository, record=_number(prior["record"]),
                pull=_number(prior["pull"]),
                position=_choice(prior["position"], ("reported", "accepted", "rejected")))


def _pulls(link, snapshot, report):
    """Follow only explicit replacements with a firm tie to this issue."""
    number = int(link["issue"])
    issue = report["issues"].get(number)
    if not issue:
        return "unknown", []
    ties = {row["pull"]: row["strength"] for row in issue["associations"]}
    reopened = max((e["at"] for e in snapshot["issues/events"]["items"].values()
                    if e["issue"] == number and e["event"] == "reopened"), default="")
    chain = []
    pull = link["pull"]
    while pull in ties:
        row = report["pulls"][pull]
        checks, landing = row["checks"], row["landing"]
        merged = snapshot["pulls"]["items"][str(pull)]["merge_commit"]
        item = dict(pull=pull, association=ties[pull], revision=_id(checks["revision"]),
                    checks=checks["verdict"],
                    state=_choice(row["state"], ("open", "closed", "merged")),
                    landing=landing["state"], via=landing["via"], landed_at=landing["at"],
                    merge=_id(merged) if merged else None)
        chain.append(item)
        if ties[pull] == "uncertain":
            item["outcome"] = "unknown"
            break
        if landing["state"] == "landed":
            # A reopen is a reason to withhold a current conclusion, never proof of a revert.
            after = landing["at"] or landing["not_before"]
            item["outcome"] = "landed" if after > reopened else "unknown"
        elif row["state"] == "merged":
            item["outcome"] = "merged_elsewhere" if landing["state"] == "not_on_default" else "unknown"
        else:
            item["outcome"] = row["state"]
        replacement = row["replaced_by"]
        if not replacement:
            break
        pull = _number(replacement["pull"])
        item["replacement"] = dict(pull=pull, strength=replacement["strength"])
        if replacement["strength"] != "stated" or ties.get(pull) not in ("stated", "confirmed"):
            break
        item["outcome"] = "replaced"
    return issue["status"], chain


def _reversals(link, report, pulls, reverts):
    """A cited full revert must name the target merge and a later landed head."""
    by_id = {}
    required = {"repository", "source", "pull", "revision", "merge", "by_pull", "by_revision"}
    for row in reverts:
        if not isinstance(row, dict) or not required.issubset(row):
            raise ValueError("incomplete reversal")
        source = _id(row["source"])
        if row["repository"] != link["repository"]:
            raise ValueError("foreign reversal")
        evidence = dict(source=source, pull=_number(row["pull"]), revision=_id(row["revision"]),
                        merge=_id(row["merge"]), by_pull=_number(row["by_pull"]),
                        by_revision=_id(row["by_revision"]))
        if by_id.setdefault(source, evidence) != evidence:
            raise ValueError("conflicting reversal source")
    if not by_id:
        return
    landings = report["pulls"]
    targets = {item["pull"]: item for item in pulls}
    for _, evidence in sorted(by_id.items()):
        item = targets.get(evidence["pull"])
        other = landings.get(evidence["by_pull"])
        if (not item or item["association"] == "uncertain"
                or (item["revision"], item["merge"]) != (evidence["revision"], evidence["merge"])
                or not other or other["checks"]["revision"] != evidence["by_revision"]):
            raise ValueError("unmatched reversal")
        before = landings[item["pull"]]["landing"]["at"]
        after = other["landing"]["at"]
        if not before or not after or after <= before:
            raise ValueError("expected two ordered default branch landings")
        item.setdefault("reverts", []).append(evidence)
        item["outcome"] = "reverted"


def _observations(link, events, pulls):
    """Keep evidence on its own attempt and revision, including superseded heads."""
    starts = {e["attempt"]: e for e in events if e["kind"] == "started"}
    if link["attempt"] not in starts:
        raise ValueError("missing original attempt")
    mapping = {}
    for attempt, start in starts.items():
        raw = start.get("x_pull")
        if raw is not None:
            if not re.fullmatch(r"[1-9][0-9]{0,9}", raw):
                raise ValueError("invalid pull reference")
            mapping[attempt] = int(raw)
    if mapping.setdefault(link["attempt"], link["pull"]) != link["pull"]:
        raise ValueError("original pull mismatch")

    relevant = {link["pull"]} | {p["pull"] for p in pulls}
    observations = []
    decisions = set()
    for event in events:
        attempt = event["attempt"]
        pull = mapping.get(attempt)
        if event["kind"] == "started" or pull not in relevant:
            continue
        revision = _id(event["revision"])
        original = attempt == link["attempt"] and revision == link["revision"]
        item = dict(event=_id(event["id"]), kind=event["kind"], attempt=_id(attempt),
                    start=_id(starts[attempt]["id"]), pull=pull, revision=revision)
        if "x_author" in starts[attempt]:
            item["author"] = _id(starts[attempt]["x_author"])
        if event["kind"] == "review" and "x_reviewer" in event:
            actor = _id(event["x_reviewer"])
            independent = (event.get("x_independent") == "true" and "author" in item
                           and actor.lower() not in (link["author"].lower(), item["author"].lower()))
            item.update(reviewer=actor, independent=independent)
            if "x_finding" in event:
                finding = _id(event["x_finding"])
                position = _choice(event.get("x_decision", "reported"),
                                   ("reported", "accepted", "rejected"))
                item.update(finding=finding, position=position)
                if original and independent and finding == link["finding"] and position != "reported":
                    decisions.add(position)
        observations.append(item)

    decision = "unresolved"
    if len(decisions) == 1:
        decision = next(iter(decisions))
    elif decisions:
        decision = "disputed"
    return observations, decision


def reconcile(prior, lines, github, *, reverts=()):
    """Read one run of binary v1 lines and propose one unapproved correction.

    Pass None on GitHub downtime. See README for the local evidence contract.
    """
    link = _link(prior)
    run = validate(lines)
    if any(e.get("revision") == link["revision"] and e["attempt"] != link["attempt"]
           for e in run):
        raise ValueError("original revision belongs to another attempt")
    events = [e for e in run if e["issue"] == link["issue"]]
    status, pulls, source = "unavailable", [], None
    if github is not None:
        if github.repository != link["repository"]:
            raise ValueError("foreign snapshot")
        source = _id(github.source)
        report = reconstruct(github.snapshot)
        status, pulls = _pulls(link, github.snapshot, report)
        _reversals(link, report, pulls, reverts)
    observations, decision = _observations(link, events, pulls)
    outcome = "unknown"
    if pulls and pulls[0]["association"] != "uncertain":
        first = pulls[0]
        outcome = first["outcome"] if first["revision"] == link["revision"] else "superseded"
    candidate = dict(version=1, kind="outcome", proposed_by="factory", linked=link,
                     outcome=outcome, finding_decision=decision, observations=observations,
                     github=dict(source=source, issue_status=status, pulls=pulls),
                     approval="required", permissions=[])
    content = json.dumps(candidate, sort_keys=True, separators=(",", ":")).encode()
    candidate["id"] = "outcome:" + hashlib.sha256(content).hexdigest()
    return candidate
