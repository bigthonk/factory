"""Private, opt-in receipts for the assignment_evidence handoff."""
import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from typing import Optional

from integrations.exograph.client.model import Document
from integrations.exograph.preflight import Claim, Query
from providers.contract import Request
from workers.assignment_evidence import Prepared, Review, prepare


@dataclass(frozen=True, repr=False)
class Spec:
    scope: str
    evidence: str
    assignment: str
    cached_at: int
    rendered_at: int = field(compare=False)  # Re-rendering alone changes no evidence.
    expires_at: int


@dataclass(frozen=True, repr=False)
class Entry:
    scope: str
    assignment: str
    entered_at: int
    origin: Optional[Spec]


def _seconds(value):
    return type(value) is int and 0 <= value < 2**53


def _digest(value):
    # Same complete wire representation as workers.assignment_evidence.demo.launch.
    wire = json.dumps(value, default=sorted).encode("ascii")
    return hashlib.sha256(wire).hexdigest()


def _is_digest(value):
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value) is not None


def _valid_spec(spec):
    return (isinstance(spec, Spec)
            and all(map(_is_digest, (spec.scope, spec.evidence, spec.assignment)))
            and all(map(_seconds, (spec.cached_at, spec.rendered_at, spec.expires_at)))
            and spec.cached_at <= spec.rendered_at < spec.expires_at)


def _scope(repository, vault, issue, attempt):
    fields = (repository, vault, issue, attempt)
    if all(type(field) is str and field.strip() for field in fields):
        return _digest(fields)
    return None


def create_spec(request: Request, query: Query, *, vault: str, document: Optional[Document],
                catalog: dict[str, Claim], review: Optional[Review], cached_at: Optional[int],
                now: int, enabled: bool = True) -> tuple[Prepared, Optional[Spec]]:
    """Render through the existing gate. Keep the private receipt beside the spec."""
    prepared = prepare(request, query, vault=vault, document=document, catalog=catalog,
                       review=review, now=now, enabled=enabled)
    # Even an OK lookup can leave the original request untouched.
    if (prepared.request is request or review is None
            or not _seconds(cached_at) or cached_at > now):
        return prepared, None
    scope = _scope(query.repository, vault, request.issue, request.id)
    if scope is None:
        return prepared, None
    evidence = _digest((review.revision, review.checksum))
    return prepared, Spec(scope, evidence, _digest(asdict(prepared.request)),
                          cached_at, now, review.expires_at)


def worker_entry(repository: str, vault: str, issue: str, attempt: str, *,
                 received_digest: Optional[str], origin: Optional[Spec],
                 now: int) -> Optional[Entry]:
    """Capture the receiver's digest and the metadata paired with its actual input."""
    scope = _scope(repository, vault, issue, attempt)
    if scope is None or not _seconds(now) or not _is_digest(received_digest):
        return None
    return Entry(scope, received_digest, now, origin)


def report(selected: Optional[Spec], entry: Optional[Entry], *, max_age: int) -> dict:
    """Compare one attempt at ingress, without inferring use or approval."""
    missing = dict(state="missing", matches=None, cache_age_seconds=None)
    changed = dict(state="changed", matches=False, cache_age_seconds=None)
    if (not _seconds(max_age) or not _valid_spec(selected) or not isinstance(entry, Entry)
            or not _seconds(entry.entered_at) or not _is_digest(entry.assignment)
            or not _is_digest(entry.scope)
            or selected.scope != entry.scope or entry.entered_at < selected.rendered_at):
        return missing
    if entry.assignment != selected.assignment:
        return changed

    # Identical request bytes can come from different snapshot checksums.
    origin = entry.origin
    if (not _valid_spec(origin) or origin.rendered_at > entry.entered_at
            or origin.assignment != entry.assignment):
        return missing
    if origin != selected:
        return changed
    age = entry.entered_at - selected.cached_at
    stale = age >= max_age or entry.entered_at >= selected.expires_at
    return dict(state="stale" if stale else "confirmed", matches=True,
                cache_age_seconds=age)
