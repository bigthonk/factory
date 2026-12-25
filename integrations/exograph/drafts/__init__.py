"""Propose a reviewable handoff from one worker result. Never writes or approves."""
import json
import re
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Iterable, Optional, Union

from contracts.events.events import MAX_INT, validate

ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
REPOSITORY = re.compile(r"[A-Za-z0-9._-]{1,100}/[A-Za-z0-9._-]{1,100}")
# Relative paths only, with no empty, "." or ".." segment.
PATH = re.compile(r"(?!.*(?:^|/)\.{0,2}(?:/|$))[A-Za-z0-9._/-]{1,280}")
TEXT_LIMIT = 280
LIST_LIMIT = 16

# A first filter for text that a draft must not carry. It errs toward refusal
# and cannot prove that a sentence is safe to publish.
DISALLOWED = re.compile(r"""
    [a-z][a-z0-9+.-]*://                                 # links
    | [^\s@]+@[^\s@]+\.[a-z]                             # email addresses
    | \b\d{1,3}(?:\.\d{1,3}){3}\b                        # IPv4 addresses
    | (?:^|[^a-z0-9])(?:/home/|/users/|/root\b|~/|[a-z]:\\)      # personal paths
    | -----BEGIN
    | \b(?:gh[a-z]_|github_pat_|glpat-|xox[a-z]-|sk-)[a-z0-9]
    | \bbearer\s+\S{8}
    | (?:passw(?:or)?d|secret|token|credential|api[_-]?key|authorization)["']?\s*[:=]\s*\S
    | (?=[a-z+=]*\d)(?=[\d+=]*[a-z])[a-z0-9+=]{20}       # opaque tokens
    | ^\s*(?:user|human|assistant|system|ai)\s*:         # chat turns
    | \d{4}-\d\d-\d\d[t\s]\d\d:\d\d                      # log timestamps
    """, re.IGNORECASE | re.VERBOSE)


class Status(str, Enum):
    CANDIDATE = "candidate"
    UNSUPPORTED = "unsupported"
    NO_RECORD = "no_record"
    INVALID = "invalid"


class Basis(str, Enum):
    HUMAN_DECISION = "human_decision"
    REPORTED_OBSERVATION = "reported_observation"
    AGENT_HYPOTHESIS = "agent_hypothesis"


class Outcome(str, Enum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    BLOCKED = "blocked"


class _Invalid(Exception):
    """Carries a reason built from known field names, never from worker text."""


def _text(value, name):
    if type(value) is not str or not value.strip() or len(value) > TEXT_LIMIT:
        raise _Invalid(f"malformed:{name}")
    # Line breaks, control characters and invisible characters are unprintable.
    if not value.isprintable() or DISALLOWED.search(value):
        raise _Invalid(f"disallowed_text:{name}")
    return value


def _path(value, name):
    if not PATH.fullmatch(_text(value, name)):
        raise _Invalid(f"malformed:{name}")
    return value


def _require(pattern, *values):
    if any(type(v) is not str or not pattern.fullmatch(v) for v in values):
        raise ValueError("invalid identifier")


@dataclass(frozen=True)
class Attempt:
    """Identity supplied by the caller. A worker result cannot set it."""
    repository: str
    issue: str
    run: str
    attempt: str
    revision: str
    actor: str
    model: Optional[str] = None

    def __post_init__(self):
        _require(REPOSITORY, self.repository)
        _require(ID, self.issue, self.run, self.attempt, self.revision, self.actor)
        if self.model is not None:
            _require(ID, self.model)


@dataclass(frozen=True)
class Decision:
    """A choice the caller attests that a person made."""
    id: str
    issue: str
    revision: str
    actor: str
    chosen: str
    rejected: tuple[str, ...] = ()

    def __post_init__(self):
        _require(ID, self.id, self.issue, self.revision, self.actor)
        if type(self.rejected) is not tuple or any(
                type(text) is not str for text in (self.chosen, *self.rejected)):
            raise ValueError("expected a text choice and a tuple of rejected texts")


@dataclass(frozen=True)
class Reproduction:
    """A failure the caller observed in some or all of its runs."""
    id: str
    issue: str
    revision: str
    runs: int
    failures: int

    def __post_init__(self):
        _require(ID, self.id, self.issue, self.revision)
        if (type(self.runs) is not int or type(self.failures) is not int
                or not 1 <= self.failures <= self.runs <= MAX_INT):
            raise ValueError("expected 1 <= failures <= runs")


@dataclass(frozen=True)
class Anchor:
    """A line the caller found in one revision."""
    issue: str
    revision: str
    path: str
    line: int

    def __post_init__(self):
        _require(ID, self.issue, self.revision)
        _require(PATH, self.path)
        if type(self.line) is not int or not 1 <= self.line <= 2**31 - 1:
            raise ValueError("invalid line")


Record = Union[Decision, Reproduction, Anchor]


@dataclass(frozen=True)
class Support:
    """A resolved locator. The revision is where the evidence was recorded."""
    locator: str
    kind: str
    revision: Optional[str]
    actor: Optional[str] = None
    runs: Optional[int] = None
    failures: Optional[int] = None


@dataclass(frozen=True)
class Scope:
    paths: tuple[str, ...]
    condition: str


@dataclass(frozen=True)
class Approach:
    approach: str
    reason: str
    basis: Basis
    scope: Scope
    evidence: tuple[Support, ...]


@dataclass(frozen=True)
class Sidecar:
    version: int
    repository: str
    issue: str
    run: str
    attempt: str
    revision: str
    actor: str
    model: Optional[str]
    outcome: Outcome
    basis: Basis
    finding: str
    rationale: str
    evidence: tuple[Support, ...]
    failed: tuple[Approach, ...]
    rejected: tuple[Approach, ...]
    uncertainty: str
    next_action: str


@dataclass(frozen=True)
class Draft:
    status: Status
    reasons: tuple[str, ...] = ()
    sidecar: Optional[Sidecar] = None
    approval: str = field(default="required", init=False)
    permissions: tuple = field(default=(), init=False)

    def to_json(self):
        """Return deterministic ASCII JSON. Absent optional fields are omitted."""
        data = asdict(self, dict_factory=lambda items: {
            key: value for key, value in items if value is not None})
        return json.dumps(data, indent=2) + "\n"


ROUTINE = ("started", "passed", "landed", "ci_output")
# An event says that a check or review happened, not what it found.
OBSERVED = ("reproduction", "anchor")
EXCLUDED = ("ci_output", "chat", "log")
CLAIM = ("basis", "finding", "rationale", "uncertainty", "next_action")
LISTS = ("evidence", "failed", "rejected")


def _catalog(attempt, events, records):
    """Map each locator for this issue to its support and any human decision."""
    if type(attempt) is not Attempt:
        raise ValueError("expected an Attempt")
    history = validate(events)
    if not any(e["issue"] == attempt.issue and e["attempt"] == attempt.attempt
               for e in history):
        raise ValueError("attempt has no event for this issue")
    if any(e.get("revision") == attempt.revision and e["attempt"] != attempt.attempt
           for e in history):
        raise ValueError("revision belongs to another attempt")

    found = {}
    for event in history:
        if event["issue"] == attempt.issue:
            locator = f"event:{event['id']}"
            found[locator] = (Support(locator, event["kind"], event.get("revision")), None)
    for record in records:
        if type(record) is Decision:
            support = Support(f"decision:{record.id}", "decision", record.revision,
                              actor=record.actor)
        elif type(record) is Reproduction:
            support = Support(f"reproduction:{record.id}", "reproduction", record.revision,
                              runs=record.runs, failures=record.failures)
        elif type(record) is Anchor:
            support = Support(f"anchor:{record.path}:{record.line}@{record.revision}",
                              "anchor", record.revision)
        else:
            raise ValueError("unknown evidence record")
        if record.issue != attempt.issue:
            continue
        if support.locator in found:
            raise ValueError("duplicate evidence locator")
        # An actor cannot stand in for the person who decides on its own work.
        decided = type(record) is Decision and record.actor != attempt.actor
        found[support.locator] = (support, record if decided else None)
    return found


def _items(value, name):
    if value is None:
        return []
    if type(value) is not list or len(value) > LIST_LIMIT:
        raise _Invalid(f"malformed:{name}")
    return value


def _choice(kind, value, name):
    try:
        return kind(value)
    except ValueError:
        raise _Invalid(f"malformed:{name}") from None


def _cite(value, name, catalog, reasons):
    """Resolve one claim's locators and note every one that was left out."""
    kinds, support, decisions = [], {}, []
    for index, locator in enumerate(_items(value, f"{name}.evidence")):
        where = f"{name}.evidence[{index}]"
        if type(locator) is not str:
            raise _Invalid(f"malformed:{where}")
        kind, colon, _ = locator.partition(":")
        if colon and kind in EXCLUDED:
            reasons.append(f"excluded:{where}")
        elif locator in catalog:
            support[locator], decision = catalog[locator]
            kind = support[locator].kind
            if decision:
                decisions.append(decision)
        else:
            kind = "unresolved"
            reasons.append(f"unresolved:{where}")
        kinds.append(kind)
    return kinds, tuple(support.values()), decisions


def _basis(claimed, name, support, decided, reasons):
    """Lower a claim to a hypothesis when its evidence cannot carry it."""
    if claimed is Basis.HUMAN_DECISION:
        if decided:
            return claimed
        reasons.append(f"unverified_decision:{name}")
    if not any(item.kind in OBSERVED for item in support):
        reasons.append(f"unsupported:{name}")
    elif claimed is Basis.REPORTED_OBSERVATION:
        return claimed
    return Basis.AGENT_HYPOTHESIS


def _approaches(value, name, catalog, reasons):
    result = []
    for index, item in enumerate(_items(value, name)):
        where = f"{name}[{index}]"
        if type(item) is not dict or item.keys() != {
                "approach", "reason", "basis", "scope", "evidence"}:
            raise _Invalid(f"malformed:{where}")
        scope = item["scope"]
        if type(scope) is not dict or scope.keys() != {"paths", "condition"}:
            raise _Invalid(f"malformed:{where}.scope")
        paths = tuple(_path(path, f"{where}.scope.paths")
                      for path in _items(scope["paths"], f"{where}.scope.paths"))
        if not paths:
            raise _Invalid(f"malformed:{where}.scope.paths")
        approach = _text(item["approach"], f"{where}.approach")
        reason = _text(item["reason"], f"{where}.reason")
        condition = _text(scope["condition"], f"{where}.scope.condition")
        claimed = _choice(Basis, item["basis"], f"{where}.basis")
        _, support, decisions = _cite(item["evidence"], where, catalog, reasons)
        # A person can reject an alternative. A failure is always an observation.
        decided = name == "rejected" and any(approach in d.rejected for d in decisions)
        basis = _basis(claimed, where, support, decided, reasons)
        result.append(Approach(approach, reason, basis, Scope(paths, condition), support))
    return tuple(result)


def _draft(result, attempt, catalog):
    if type(result) is not dict or result.keys() - {"outcome", *CLAIM, *LISTS}:
        raise _Invalid("malformed:result")
    outcome = _choice(Outcome, result.get("outcome"), "outcome")
    reasons = []
    kinds, support, decisions = _cite(result.get("evidence"), "finding", catalog, reasons)
    failed = _approaches(result.get("failed"), "failed", catalog, reasons)
    rejected = _approaches(result.get("rejected"), "rejected", catalog, reasons)

    if (outcome is Outcome.SUCCEEDED and not failed and not rejected
            and all(result.get(key) is None for key in CLAIM)):
        return Draft(Status.NO_RECORD, ("no_finding",))
    text = {key: _text(result.get(key), key) for key in CLAIM[1:]}
    claimed = _choice(Basis, result.get("basis"), "basis")
    if (outcome is Outcome.SUCCEEDED and not failed and not rejected
            and claimed is Basis.REPORTED_OBSERVATION and kinds
            and all(kind in ROUTINE for kind in kinds)):
        return Draft(Status.NO_RECORD, ("routine_evidence",))

    # Observations about this revision need evidence from this revision.
    current = [item for item in support if item.revision == attempt.revision]
    decided = any(text["finding"] == d.chosen for d in decisions)
    basis = _basis(claimed, "finding", current, decided, reasons)
    sidecar = Sidecar(1, **asdict(attempt), outcome=outcome, basis=basis,
                      evidence=support, failed=failed, rejected=rejected, **text)
    status = Status.UNSUPPORTED if "unsupported:finding" in reasons else Status.CANDIDATE
    return Draft(status, tuple(reasons), sidecar)


def draft(result: dict, attempt: Attempt, events: Iterable[bytes],
          records: Iterable[Record] = ()) -> Draft:
    """Convert an untrusted decoded result. Raise ValueError only for caller inputs."""
    catalog = _catalog(attempt, events, records)
    try:
        return _draft(result, attempt, catalog)
    except _Invalid as error:
        return Draft(Status.INVALID, (str(error),))
