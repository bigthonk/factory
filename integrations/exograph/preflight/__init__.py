"""Bounded, read-only project memory for a fresh worker."""
import json
from dataclasses import dataclass, field
from enum import Enum
from queue import Empty, Queue
from threading import Thread
from time import monotonic
from typing import Mapping, NamedTuple, Protocol


@dataclass(frozen=True)
class Query:
    repository: str
    issue: str
    revision: str
    paths: tuple[str, ...]

    def __post_init__(self):
        if type(self.paths) is not tuple:
            raise ValueError("paths must be a tuple")
        if any(type(v) is not str or len(v) > 512 or not v.strip()
               for v in (self.repository, self.issue, self.revision, *self.paths)):
            raise ValueError("expected nonblank query fields up to 512 characters")


class Source(Protocol):
    def search(self, query: Query, *, limit: int, timeout: float) -> list[dict]:
        """Return candidate metadata, including immutable repository-local IDs."""
        ...

    def read(self, repository: str, record_id: int, *, timeout: float) -> dict:
        """Return metadata again, plus a claim key and optional line number."""
        ...


class Claim(NamedTuple):
    """Caller-owned vocabulary. Never populate from a search response."""
    kind: str
    topic: str
    value: str


@dataclass(frozen=True)
class Limits:
    tokens: int = 1536
    calls: int = 12
    milliseconds: int = 1000

    def __post_init__(self):
        for limit in (self.tokens, self.calls, self.milliseconds):
            if type(limit) is not int or limit < 0:
                raise ValueError("limits must be nonnegative integers")
        if self.milliseconds > 3_600_000:
            raise ValueError("preflight timeout exceeds one hour")


class Status(str, Enum):
    OK = "ok"
    DISABLED = "disabled"
    NO_HITS = "no_hits"
    STALE = "stale"
    DEGRADED = "degraded"
    TIMEOUT = "timeout"
    DENIED = "denied"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class Brief:
    status: Status
    text: str = ""
    warnings: tuple[str, ...] = ()
    approval: str = field(default="required", init=False)
    permissions: tuple = field(default=(), init=False)


class _Hit(NamedTuple):
    record_id: int
    issue: str
    revision: str
    path: str


def _hit(record, query):
    if type(record) is not dict:
        raise ValueError
    if record.get("visible") is not True or record.get("repository") != query.repository:
        return None
    key = record["id"]
    if type(key) is not int or not 1 <= key <= 2**53 - 1:
        raise ValueError
    hit = _Hit(key, record["issue"], record["revision"], record["path"])
    if any(type(v) is not str or len(v) > 512 or not v.strip() for v in hit[1:]):
        raise ValueError
    if hit.issue == query.issue or hit.path in query.paths:
        return hit
    return None


def _render(rows, warnings, tokens):
    # Detect disagreement before clipping so a lone surviving side stays flagged.
    decisions = {}
    for row in rows:
        if row["revision"] == "current" and row["kind"] == "decision":
            decisions.setdefault(row["topic"], set()).add(row["value"])

    lines = []
    for row in rows:
        if (row["revision"] == "current" and row["kind"] == "decision"
                and len(decisions[row["topic"]]) > 1):
            row["conflict"] = "unresolved"
        line = json.dumps(row, separators=(",", ":")) + "\n"
        # ensure_ascii makes each character one byte. Charge a token per byte.
        if len(line) > tokens:
            warnings.add("token_limit")
            break
        lines.append(line)
        tokens -= len(line)

    status = Status.DEGRADED if warnings else Status.OK
    if not rows and not warnings:
        status = Status.NO_HITS
    elif lines and rows[0]["revision"] == "drift":
        status = Status.STALE
    return Brief(status, "".join(lines), tuple(sorted(warnings)))


_SEARCH_WINDOW = 64


def _lookup(query, source, catalog, limits, deadline):
    def remaining():
        seconds = deadline - monotonic()
        if seconds <= 0:
            raise TimeoutError
        return seconds

    # One extra hit detects truncation, even if the adapter honors its limit.
    hits = source.search(query, limit=_SEARCH_WINDOW + 1, timeout=remaining())
    if type(hits) is not list:
        raise ValueError
    warnings = set()
    if len(hits) > _SEARCH_WINDOW:
        warnings.add("search_limit")
    candidates = {}
    for record in hits[:_SEARCH_WINDOW]:
        hit = _hit(record, query)
        if hit is None:
            continue
        if hit.record_id in candidates and candidates[hit.record_id] != hit:
            raise ValueError
        candidates[hit.record_id] = hit

    def priority(hit):
        return (hit.revision != query.revision, hit.issue != query.issue,
                hit.path not in query.paths, hit.record_id)

    rows = []
    for index, hit in enumerate(sorted(candidates.values(), key=priority), 1):
        if index >= limits.calls:  # The search cost one call.
            warnings.add("call_limit")
            break
        record = source.read(query.repository, hit.record_id, timeout=remaining())
        if _hit(record, query) != hit:
            raise PermissionError
        locator = f"handoff:{hit.record_id}"
        key = record.get("claim")
        claim = catalog.get(key) if type(key) is str and len(key) <= 128 else None
        if not claim:
            warnings.add(f"unknown_claim:{locator}")
            continue
        row = dict(untrusted=True, source=locator,
                   revision="current" if hit.revision == query.revision else "drift",
                   kind=claim.kind, topic=claim.topic, value=claim.value)
        if claim.kind == "anchor":
            if hit.path not in query.paths:
                warnings.add(f"off_path_anchor:{locator}")
                continue
            line = record["line"]
            if type(line) is not int or not 1 <= line <= 2**31 - 1:
                raise ValueError
            row["anchor"] = f"{hit.path}:{line}"
        rows.append(row)
    return _render(rows, warnings, limits.tokens)


def retrieve(query: Query, source: Source, catalog: Mapping[str, Claim], *,
             limits: Limits = Limits(), enabled: bool = True) -> Brief:
    """Return untrusted JSON lines. Only Brief.text goes into the worker context."""
    if not enabled:
        return Brief(Status.DISABLED)
    if not limits.milliseconds:
        return Brief(Status.TIMEOUT)
    if not limits.calls or not limits.tokens:
        reason = "call_limit" if not limits.calls else "token_limit"
        return Brief(Status.DEGRADED, warnings=(reason,))
    deadline = monotonic() + limits.milliseconds / 1000
    results = Queue(maxsize=1)

    def run():
        try:
            brief = _lookup(query, source, catalog, limits, deadline)
        except PermissionError:
            brief = Brief(Status.DENIED)
        except TimeoutError:
            brief = Brief(Status.TIMEOUT)
        except BaseException:
            # Contain even cancellation inside this dedicated thread. Otherwise
            # the thread exception hook can print private adapter errors.
            brief = Brief(Status.UNAVAILABLE)
        results.put(brief)

    # Bound the caller's wait even if an adapter ignores its timeout.
    try:
        Thread(target=run, daemon=True).start()
    except RuntimeError:
        return Brief(Status.UNAVAILABLE)
    try:
        result = results.get(timeout=max(0, deadline - monotonic()))
    except Empty:
        return Brief(Status.TIMEOUT)
    return result if monotonic() < deadline else Brief(Status.TIMEOUT)
