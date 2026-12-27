"""Resolve a reviewed retry against original, scoped Exograph statements."""
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
import json
import re
from typing import FrozenSet, Sequence, Tuple

from providers.contract import is_count, strict_json


@dataclass(frozen=True)
class Profile:
    """Private review binding, including exact references in offer alias order."""
    approval_id: str
    attempt_id: str
    result_ref: str
    audience: FrozenSet[str]
    vault: str
    projects: FrozenSet[str]
    destination: str
    findings: Tuple[str, ...]
    request_ref: str
    day: str


@dataclass(frozen=True)
class Grant:
    """Independent authority's current approval for this entire register profile."""
    profile: Profile
    readable: FrozenSet[str]
    observed_at: int
    expires_at: int


@dataclass(frozen=True)
class Line:
    ref: str
    quote: str  # Exact physical Markdown entry including "- ", without its LF.


@dataclass(frozen=True)
class Register:
    request: dict
    request_ref: str
    closures: Sequence[dict]
    closed_seq: int
    vault: str
    destination: str
    day: str


def reference(vault, project, quote):
    digest = sha256(quote[2:].encode("utf-8")).hexdigest()[:12]
    return f"{vault}/exploration/{project}.md#^{digest}"


def statement(category, payload, day):
    return f"- [{category}] {json.dumps(payload)} #stated ({day})"


def _require(valid):
    if not valid:
        raise ValueError("unverified register")


def _date(day):
    parsed = date.fromisoformat(day)
    _require(parsed.isoformat() == day and parsed <= date.today())
    return parsed


def _authorized(profile, grant, handoff, current, now):
    approval = handoff.approval
    _require(isinstance(profile, Profile) and isinstance(grant, Grant)
             and grant.profile == profile
             and all(map(is_count, (grant.observed_at, now, grant.expires_at)))
             and grant.observed_at == now < grant.expires_at
             and profile.approval_id == approval.approval_id
             and profile.attempt_id == handoff.attempt_id
             and profile.result_ref == approval.result_ref
             and current.policy == approval.policy
             and current.readable == approval.premise.sources)
    _require(isinstance(profile.audience, frozenset)
             and all(isinstance(name, str) and name.strip() for name in profile.audience)
             and current.recipient in profile.audience)
    _require(re.fullmatch(r"org|(?:person|agent|team)/[a-z0-9][a-z0-9-]*", profile.vault)
             and isinstance(profile.projects, frozenset)
             and 1 <= len(profile.projects) <= 8
             and all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", p)
                     and p.lower() != "history" for p in profile.projects)
             and profile.destination in profile.projects
             and isinstance(profile.findings, tuple))


def _entries(profile, records, readable):
    """Join each original quote to its full location before interpreting its body."""
    _require(isinstance(records, tuple) and isinstance(readable, frozenset))
    day = _date(profile.day)
    paths = {f"{profile.vault}/exploration/{p}.md": p for p in profile.projects | {"history"}}
    seen, marked = set(), set()
    for line in records:
        _require(isinstance(line, Line) and line.ref in readable and line.ref not in seen)
        project = paths[line.ref.partition("#^")[0]]
        match = re.fullmatch(r"- \[([a-z]+)\] ([^\r\n]+) #stated \(([0-9-]+)\)", line.quote)
        _require(match and line.quote.splitlines() == [line.quote]
                 and _date(match[3]) <= day
                 and reference(profile.vault, project, line.quote) == line.ref)
        seen.add(line.ref)
        kind, body = match[1], match[2]
        if project not in marked:
            if project == "history":
                _require(kind == "scope" and sorted(body.split()) == sorted(profile.projects))
            else:
                _require(kind == "project" and body == project)
            marked.add(project)
        else:
            yield project, line.ref, kind, body
    _require(marked == set(paths.values()) and seen == readable)


def resolve(profile, grant, records, reader, handoff, current, now, request):
    """Check the same complete snapshot as the reader. Never synthesize a citation."""
    _authorized(profile, grant, handoff, current, now)
    _require(reader["coverage"] == "complete" and isinstance(reader["prior"], list))
    findings, requests, receipts, closures = {}, {}, {}, {}
    last = -1
    for project, ref, kind, body in _entries(profile, records, grant.readable):
        if project == "history":
            item = strict_json(body)
            if kind == "request":
                _require(item["id"] not in requests)
                requests[item["id"]] = (ref, item)
            else:
                _require(kind == "closed" and is_count(item["closed_seq"]))
                key = item["result"]["request_id"]
                _require(key in requests and key not in closures)
                closures[key] = (ref, item)
                last = max(last, item["closed_seq"])
        elif kind == "finding":
            seq, trigger, symptom = body.split()
            _require(re.fullmatch("[0-9]+", seq))
            last = max(last, int(seq))
            if trigger == request["test_id"]:
                _require(symptom == "duplicate_save")
                findings[ref] = project
        elif kind == "receipt":
            receipts[ref] = strict_json(body)
        else:
            _require(kind == "context" and body.strip())

    # The reviewed alias mapping must cover the exact retry premise. Closing
    # over an uncited later failure could suppress a legitimate new proposal.
    size = len(request["evidence_refs"])
    _require(len(profile.findings) == len(set(findings.values())) == size
             and set(profile.findings) == findings.keys())
    request["evidence_refs"] = list(profile.findings)
    ref, scheduled = requests[request["id"]]
    _require(ref == profile.request_ref and request["id"] not in closures
             and json.dumps(request, sort_keys=True) == json.dumps(scheduled, sort_keys=True))

    _check_history(reader, requests, closures, receipts)
    return Register(scheduled, ref, [item for _, item in closures.values()], last + 1,
                    profile.vault, profile.destination, profile.day)


def _check_history(reader, requests, closures, receipts):
    """The all-topic reader verifies older results, links and manual context evidence."""
    prior = {row["request_id"]: row for row in reader["prior"]}
    _require(len(prior) == len(reader["prior"]) and prior.keys() == requests.keys())
    for key, (location, row) in requests.items():
        summary = prior[key]
        _require(summary["test_id"] == row["test_id"]
                 and summary["evidence_refs"] == sorted(row["evidence_refs"]))
        if key not in closures:
            _require(summary["outcome"] == "pending")
            continue
        closed_ref, closed = closures[key]
        result = closed["result"]
        _require(is_count(summary["closed_seq"])
                 and summary["attempt_id"] == result["attempt_id"]
                 and summary["closed_seq"] == closed["closed_seq"]
                 and summary["limitations"] == result["limitations"]
                 and summary["outcome"] == result["outcome"])
        if "receipt_ref" in closed:
            receipt = receipts.pop(closed["receipt_ref"])
            _require(summary["result_refs"] == [closed["receipt_ref"]]
                     and receipt["request_ref"] == location
                     and receipt["attempt"]["id"] == result["attempt_id"]
                     and result["result_refs"] == [receipt["attempt"]["ref"]]
                     and summary["recovery"] == dict(
                         request_ref=location, closed_ref=closed_ref,
                         result_ref=receipt["attempt"]["ref"], counts=receipt["attempt"]["counts"]))
        else:
            _require("recovery" not in summary and summary["result_refs"] == sorted(result["result_refs"]))
    _require(not receipts)
