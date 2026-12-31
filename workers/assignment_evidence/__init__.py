"""Bind a clean preflight anchor to an independently reviewed assignment."""
import json
import re
from dataclasses import asdict, dataclass, replace
from typing import Optional

from integrations.exograph.client.model import Document, ProtocolError
from integrations.exograph.preflight import Brief, Claim, Query, Status
from integrations.exograph.worker_read.snapshot import Snapshot, WORD, validate_catalog
from providers.contract import Request, strict_json


MAX_ADDED_BYTES = 2048
MAX_NOTE_CHARS = 65536


def serialize(request: Request) -> bytes:
    """The complete assignment consumed on the fixture receiver's stdin."""
    return json.dumps(asdict(request), default=sorted).encode("ascii")


@dataclass(frozen=True, repr=False)
class Review:
    """Trusted, current approval of one observation for use as data only."""

    repository: str
    vault: str
    revision: str
    checksum: str
    record_id: int
    path: str
    line: int
    claim: Claim
    expires_at: int
    revoked: bool = False


@dataclass(frozen=True, repr=False)
class Prepared:
    """Private lookup result and the only request to launch."""

    brief: Brief
    request: Request


def _matches(review, query, vault, document, now, brief):
    if (not isinstance(review, Review) or review.revoked is not False
            or type(now) is not int or type(review.expires_at) is not int
            or not 0 <= now < review.expires_at < 2**53
            or review.repository != query.repository or review.vault != vault
            or type(vault) is not str or not vault.strip() or review.revision != query.revision
            or not re.fullmatch(WORD, query.revision)
            or review.checksum != document.location.checksum
            or not isinstance(review.checksum, str) or not review.checksum.strip()
            or type(review.record_id) is not int or type(review.line) is not int
            or review.path not in query.paths or not isinstance(review.claim, Claim)
            or review.claim.kind != "anchor"):
        return False

    # Snapshot and preflight generate canonical JSON lines. Require exactly one
    # current observation with the reviewed locator and the reviewed content.
    expected = dict(untrusted=True, source=f"handoff:{review.record_id}",
                    revision="current", kind="anchor", topic=review.claim.topic,
                    value=review.claim.value, anchor=f"{review.path}:{review.line}")
    try:
        return strict_json(brief.text) == expected
    except ValueError:
        return False  # Multiple records cannot be covered by one review.


def prepare(request: Request, query: Query, *, vault: str, document: Optional[Document],
            catalog: dict[str, Claim], review: Optional[Review], now: int,
            enabled: bool = True) -> Prepared:
    """Call with a fresh authorized snapshot and current review at launch.

    Preserve lookup status even when the review gate rejects a successful hit.
    The input request must be the original assignment, before adding memory.
    """
    if enabled is not True:
        return Prepared(Brief(Status.DISABLED), request)
    if (query.issue != request.issue or not isinstance(document, Document)
            or any(k in ("memory_brief", "memory_review") for k, _ in request.untrusted)
            or type(document.text) is not str or len(document.text) > MAX_NOTE_CHARS):
        return Prepared(Brief(Status.UNAVAILABLE), request)
    try:
        validate_catalog(catalog)
        brief = Snapshot(document, query, vault, catalog).brief(query, catalog)
    except (ProtocolError, ValueError, TypeError, AttributeError, IndexError):
        return Prepared(Brief(Status.UNAVAILABLE), request)
    if (brief.status is not Status.OK or brief.warnings
            or not _matches(review, query, vault, document, now, brief)):
        return Prepared(brief, request)

    scope = dict(repository=query.repository, revision=query.revision,
                 expires_at=review.expires_at)
    additions = (("memory_brief", brief.text), ("memory_review", json.dumps(scope)))
    # Request.prompt quotes each value again. Include separators and escaping.
    if len(json.dumps(dict(additions))) > MAX_ADDED_BYTES:
        return Prepared(brief, request)
    return Prepared(brief, replace(request, untrusted=request.untrusted + additions))
