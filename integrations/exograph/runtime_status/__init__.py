"""Passive, read-only status of Exograph lookups at the worker boundary."""
import re
from dataclasses import dataclass
from typing import Optional

from integrations.exograph.client.model import Document, Status
from integrations.exograph.preflight import Brief, Status as Lookup
from integrations.exograph.worker_read.snapshot import note_path
from providers.contract import Request, strict_json

_OFF = object()


@dataclass(frozen=True, repr=False)
class Target:
    """Private inventory. Change attempt on every new worker session."""

    worker: str
    endpoint: str
    attempt: str
    repository: str
    vault: str
    identity: str
    expected_release: str
    local_executable: Optional[str] = None
    enabled: bool = True


@dataclass(frozen=True, repr=False)
class _Receipt:
    worker: str
    endpoint: str
    attempt: str
    at: int
    version: Optional[str]
    identity: Optional[str]
    scope: Optional[tuple]
    lookup: Optional[Lookup]
    delivered: bool
    checksum: Optional[str]
    records: tuple[int, ...]


def _name(value):
    return type(value) is str and bool(value.strip())


def _release(value):
    # Allow decimal components only. Never print arbitrary server strings.
    part = r"(?:0|[1-9][0-9]{0,5})"
    if type(value) is str and re.fullmatch(fr"v?{part}\.{part}\.{part}", value):
        return value.lstrip("v")
    return None


def _seconds(value):
    return type(value) is int and 0 <= value <= 2**53 - 1


def _lookup(brief, status, document):
    if not isinstance(brief, Brief) or type(brief.status) is not Lookup:
        return None
    if brief.status not in (Lookup.OK, Lookup.NO_HITS):
        return brief.status
    if not status or not document or brief.warnings:
        return None
    loc = document.location
    if (loc.vault not in status.vaults or loc.repo is not None or not _name(loc.checksum)
            or document.cut or document.truncated or document.next_lines is not None
            or (loc.lines is not None and loc.lines[0] != 1)):
        return None
    if brief.status is Lookup.NO_HITS and brief.text == "":
        return Lookup.NO_HITS
    if brief.status is Lookup.OK and _name(brief.text):
        return Lookup.OK
    return None


def _records(text):
    """Keep only current preflight locators from the delivered JSON lines."""
    records = []
    for line in text.splitlines():
        try:
            row = strict_json(line)
        except ValueError:
            return ()
        if (type(row) is not dict or row.get("revision") != "current"
                or row.get("untrusted") is not True or type(row.get("source")) is not str):
            return ()
        match = re.fullmatch(r"handoff:([1-9][0-9]{0,15})", row["source"])
        if not match or not _seconds(int(match[1])):
            return ()
        records.append(int(match[1]))
    return tuple(records)


def capture(worker: str, endpoint: str, attempt: str, at: int, *,
            status: Optional[Status] = None, document: Optional[Document] = None,
            brief: Optional[Brief] = None, received: Optional[Request] = None):
    """Reduce one trusted launcher's same-session observations, including failures.

    Supply the actual request observed at worker ingress only on confirmed
    delivery. Nothing here invokes a client, reads a setting or edits the request.
    """
    status = status if isinstance(status, Status) else None
    document = document if isinstance(document, Document) else None
    version = _release(status.version) if status else None
    identity = scope = None
    if (status and status.identity_trust == "credential" and len(status.chain) == 1
            and _name(status.chain[0])):
        identity = status.chain[0]
    if document:
        loc = document.location
        if _name(loc.vault) and _name(loc.note):
            scope = (endpoint, loc.vault, loc.note)
    lookup = _lookup(brief, status, document)
    delivered = (lookup is Lookup.OK and isinstance(received, Request)
                 and received.id == attempt and ("memory_brief", brief.text) in received.untrusted)
    return _Receipt(worker, endpoint, attempt, at, version, identity, scope, lookup, delivered,
                    document.location.checksum if delivered else None,
                    _records(brief.text) if delivered else ())


def _state(target, expected, scope, latest, age, max_age):
    if target.enabled is False or (latest and latest.lookup is Lookup.DISABLED):
        return "disabled"
    if (target.enabled is not True or not expected or not scope or not latest
            or not latest.version or not _name(target.identity) or age is None):
        return "unknown"
    if ((latest.scope and scope != latest.scope)
            or (latest.identity and target.identity != latest.identity)):
        return "incompatible"
    actual = tuple(map(int, latest.version.split(".")))
    wanted = tuple(map(int, expected.split(".")))
    if actual[0] != wanted[0] or actual > wanted:
        return "incompatible"
    if actual < wanted or age > max_age or latest.lookup is Lookup.STALE:
        return "stale"
    if latest.identity != target.identity or not latest.scope or not latest.delivered:
        return "reachable_unverified"
    return "current"


def report(targets, receipts, *, now: int, max_age: int, inventories=_OFF):
    """Build the shareable projection. All times are whole Unix seconds or durations."""
    if not _seconds(now) or not _seconds(max_age):
        raise ValueError("expected nonnegative seconds")
    workers, endpoints, scopes = {}, {}, {}

    def alias(names, key):
        if key is not None:
            return names.setdefault(key, len(names) + 1)
        return None

    history = {}
    for item in receipts:
        key = (item.worker, item.endpoint, item.attempt)
        if all(map(_name, key)):
            history.setdefault(key, []).append(item)

    rows, evidence = [], []
    if inventories is not _OFF:
        from .evidence import assess
        inventories = tuple(inventories) if inventories is not None else ()
    for target in targets:
        key = (target.worker, target.endpoint, target.attempt)
        events = history.get(key, []) if all(map(_name, key)) and target.enabled is True else []
        expected = _release(target.expected_release)
        scope = None
        if _name(target.endpoint) and _name(target.vault) and _name(target.repository):
            try:
                scope = (target.endpoint, target.vault, note_path(target.repository))
            except ValueError:
                pass

        # Do not fall back to an older success when the newest attempt failed
        # or when the order of observations cannot be established.
        latest = last_success = age = None
        if events and all(_seconds(e.at) and e.at <= now for e in events):
            newest = max(e.at for e in events)
            candidates = [e for e in events if e.at == newest]
            if len(candidates) == 1:
                latest = candidates[0]
                age = now - newest
            last_success = max((e.at for e in events if scope and e.scope == scope
                                and _name(target.identity) and e.identity == target.identity
                                and e.lookup in (Lookup.OK, Lookup.NO_HITS)), default=None)

        rows.append(dict(
            worker=alias(workers, target.worker if _name(target.worker) else None),
            endpoint=alias(endpoints, target.endpoint if _name(target.endpoint) else None),
            expected_release=expected,
            local_executable=_release(target.local_executable),
            server_version=latest.version if latest else None,
            expected_scope_id=alias(scopes, scope),
            scope_id=alias(scopes, latest.scope) if latest else None,
            last_successful_lookup=last_success,
            receipt_age_seconds=age,
            lookup=latest.lookup.value if latest and latest.lookup else None,
            delivered=bool(latest and latest.delivered),
            state=_state(target, expected, scope, latest, age, max_age),
        ))
        if inventories is not _OFF:
            evidence.append(assess(target, latest, rows[-1], inventories, now, max_age))

    result = dict(all_current=bool(rows) and all(row["state"] == "current" for row in rows),
                  workers=rows)
    if inventories is not _OFF:
        result["evidence"] = evidence
        result["all_current"] &= all(item["state"] == "current" for item in evidence)
    return result
