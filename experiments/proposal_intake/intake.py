"""Check one optional proposal against a trusted executor snapshot, offline."""
from dataclasses import dataclass
import json
from typing import FrozenSet, Optional, Tuple

from providers.contract import is_count, strict_json
from scheduling.exploration.candidate import Candidate, MIN_TOKENS, parse


@dataclass(frozen=True)
class Policy:
    exploration: bool
    granted_projects: FrozenSet[str]
    approved_tests: FrozenSet[str]
    max_minutes: int


@dataclass(frozen=True)
class Source:
    ref: str
    project: str
    revision: str


@dataclass(frozen=True)
class Premise:
    """A trusted copy from proposal time. Never derive this from the offer at intake."""
    proposal: str
    sources: Tuple[Source, ...]


@dataclass(frozen=True)
class Decision:
    status: str
    candidate: Optional[Candidate] = None


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _enabled(policy):
    return (isinstance(policy, Policy) and policy.exploration is True
            and is_count(policy.max_minutes, 1)
            and all(isinstance(group, frozenset) and all(map(_text, group))
                    for group in (policy.granted_projects, policy.approved_tests)))


def _read(text):
    item = strict_json(text)
    if not isinstance(item, dict) or set(item) != {
            "request", "novelty_reason", "estimated_resources", "stop_condition"}:
        raise ValueError
    estimate = item["estimated_resources"]
    if (not isinstance(estimate, dict) or set(estimate) != {"minutes"}
            or not is_count(estimate["minutes"], 1) or not _text(item["stop_condition"])):
        raise ValueError

    request = item["request"]
    if not isinstance(request, dict):
        raise ValueError
    evidence = request["evidence_refs"]
    decisions = request["decision_refs"]
    if (not isinstance(evidence, list) or len(evidence) < 2
            or not isinstance(request["hypotheses"], list) or len(request["hypotheses"]) < 2
            or not isinstance(decisions, list) or not _text(request["test_id"])):
        raise ValueError
    refs = evidence + decisions
    if not all(map(_text, refs)) or len(set(refs)) != len(refs):
        raise ValueError
    return item, set(refs)


def _index(sources):
    if not isinstance(sources, tuple):
        return None
    index = {}
    for source in sources:
        if (not isinstance(source, Source)
                or not all(map(_text, (source.ref, source.project, source.revision)))
                or source.ref in index):
            return None
        index[source.ref] = source
    return index


def check(text, *, policy=None, premise=None, current=None):
    """Return a local candidate or a withholding reason without echoing inputs."""
    if not _enabled(policy):
        return Decision("denied")
    if not isinstance(text, str):
        return Decision("invalid")
    try:
        item, refs = _read(text)
    except (KeyError, ValueError):
        return Decision("invalid")
    minutes = item["estimated_resources"]["minutes"]
    request = item["request"]
    if request["test_id"] not in policy.approved_tests or minutes > policy.max_minutes:
        return Decision("denied")

    if not isinstance(premise, Premise) or not isinstance(premise.proposal, str):
        return Decision("incomplete")
    try:
        original = strict_json(premise.proposal)
        # Preserve JSON types (True == 1 in Python), ignoring object key order.
        changed = json.dumps(item, sort_keys=True) != json.dumps(original, sort_keys=True)
    except (ValueError, RecursionError):
        return Decision("incomplete")
    if changed:
        return Decision("changed")

    expected = _index(premise.sources)
    if not expected or expected.keys() != refs:
        return Decision("incomplete")
    if any(row.project not in policy.granted_projects for row in expected.values()):
        return Decision("denied")
    available = _index(current)
    if not available or not refs <= available.keys():
        return Decision("incomplete")
    if any(available[ref].project not in policy.granted_projects for ref in refs):
        return Decision("denied")
    if any(available[ref] != expected[ref] for ref in refs):
        return Decision("changed")
    if len({expected[ref].project for ref in request["evidence_refs"]}) < 2:
        return Decision("invalid")

    # The producer supplies prose and minutes. Only local numbers become limits.
    # One registered retry step needs one lookup and at most one insertion.
    if request.get("max_attempts") != 1:
        return Decision("invalid")
    item["estimated_resources"] = {"seconds": 60, "tokens": MIN_TOKENS}
    item["stop_condition"] = {"seconds": minutes * 60, "tokens": MIN_TOKENS}
    try:
        candidate = parse(json.dumps(item))
    except ValueError:
        return Decision("invalid")
    return Decision("candidate", candidate)
