"""Errors, inputs and typed results of the hosted client.

Nothing here prints what a server or a worker sent. An error is made of the fixed words
below, and a result shows its type but never its contents.
"""
from dataclasses import dataclass
from typing import Optional, Tuple

REASONS = {
    # Nothing was sent.
    "disabled": "the hosted client is off; set enabled=True to use it",
    "bad_setting": "a setting is missing, has the wrong type or is out of bounds",
    "bad_endpoint": "the endpoint must be a plain HTTPS URL without user, query or fragment",
    "plain_http": "HTTP is only for a loopback IP address, with allow_loopback_http=True",
    "bad_ca_file": "the CA file cannot be loaded",
    "no_secret": "the secret source gave no usable bearer token",
    "not_open": "the client has no open session",
    "already_open": "the client already has an open session",
    "bad_argument": "an argument is missing, has the wrong type or is out of bounds",
    "request_too_large": "the request is larger than the limit",
    "call_in_progress": "this client is already making a call",
    # The network.
    "cancelled": "the call was cancelled",
    "timeout": "no complete answer came in time",
    "name_not_resolved": "the host name does not resolve",
    "connection_failed": "no connection could be made",
    "connection_lost": "the connection ended before the answer did",
    "tls_certificate": "the certificate is not valid for this host and these authorities",
    "tls": "the TLS connection failed",
    "transport_error": "the transport failed",
    # The HTTP answer.
    "credential_refused": "the credential is unknown, expired or revoked",
    "too_many_refusals": "the credential was refused too many times",
    "forbidden": "the service refused this request",
    "redirect": "the endpoint redirects, and credentials are not sent on",
    "no_mcp_endpoint": "the service has no MCP endpoint at this path",
    "http_rejected": "the service does not accept this kind of MCP request",
    "rate_limited": "the service has too many requests or sessions",
    "http_unavailable": "the service, or a proxy in front of it, cannot serve this now",
    "session_lost": "the session is over; open a new client",
    # The MCP answer.
    "protocol_version": "the service and this client share no protocol version",
    "not_exograph": "the service does not present itself as Exograph with tools",
    "unknown_method": "the service does not have this method",
    "rpc_rejected": "the service rejected the request as invalid",
    "rpc_error": "the service answered with a protocol error",
    "response_too_large": "the answer is larger than the limit",
    "bad_answer": "the answer is not what the contract describes",
    # The tool's answer, by the codes of the service.
    "invalid_argument": "the tool refused an argument",
    "invalid_line": "the tool refused a line",
    "ambiguous": "several records match; name the vault or repository",
    "not_found": "no such record is visible to this worker",
    "not_indexed": "the index cannot answer for this yet",
    "cursor_expired": "the index moved since this cursor was issued",
    "stale_checksum": "the note changed since it was read",
    "refused": "this worker may not do that",
    "session_queue_full": "the session has too many calls waiting",
    "internal": "the service failed",
    "tool_error": "the tool failed in a way this client does not know",
}


class ClientError(Exception):
    """`kind` names the class of failure and `reason` is one of `REASONS`."""

    kind = "error"

    def __init__(self, reason, operation=None, http_status=None, retry_after=None, settled=False):
        self.reason = reason if reason in REASONS else "transport_error"
        self.operation = operation
        self.http_status = http_status
        self.retry_after = retry_after  # Seconds the service asked for, if it did.
        self._settled = settled  # Whether the service surely did not act on the request.
        super().__init__("%s: %s" % (self.kind, REASONS[self.reason]))

    def diagnostic(self):
        """Fields that are safe to log."""
        fields = dict(kind=self.kind, reason=self.reason, operation=self.operation,
                      http_status=self.http_status, retry_after=self.retry_after)
        return {name: value for name, value in fields.items() if value is not None}


class Disabled(ClientError):
    kind = "disabled"


class ConfigurationError(ClientError):
    kind = "configuration"


class InvalidRequest(ClientError):
    kind = "invalid_request"


class NotFound(ClientError):
    kind = "not_found"


class AuthenticationError(ClientError):
    kind = "authentication"


class Denied(ClientError):
    kind = "denied"


class Conflict(ClientError):
    kind = "conflict"


class Busy(ClientError):
    kind = "busy"


class Unavailable(ClientError):
    kind = "unavailable"


class Unsupported(ClientError):
    kind = "unsupported"


class ProtocolError(ClientError):
    """The service answered with something its contract does not allow."""
    kind = "protocol"


class Cancelled(ClientError):
    kind = "cancelled"


class UncertainWrite(ClientError):
    """The write may or may not have landed. Read the note before deciding what to do."""
    kind = "uncertain_write"


class Quiet:
    """Keeps contents out of `repr`, so logging a value does not log what it holds."""

    def __repr__(self):
        return "<%s, contents not shown>" % type(self).__name__


def quiet(cls):
    return dataclass(frozen=True, repr=False)(cls)


# Inputs -------------------------------------------------------------------------------

@quiet
class Source(Quiet):
    title: str
    at: Optional[str] = None


@quiet
class Observation(Quiet):
    category: str
    text: str
    provenance: str  # stated, inferred or hunch
    sources: Tuple[Source, ...] = ()
    unsourced: Optional[str] = None
    date: Optional[str] = None
    effective_from: Optional[str] = None
    effective_to: Optional[str] = None


@quiet
class Relation(Quiet):
    type: str
    target: str


# Results ------------------------------------------------------------------------------

@quiet
class Location(Quiet):
    """A place in a note, in a repository's file, or a commit. Unused fields are None."""
    note: Optional[str] = None
    vault: Optional[str] = None
    checksum: Optional[str] = None
    line_id: Optional[str] = None
    repo: Optional[str] = None
    path: Optional[str] = None
    commit: Optional[str] = None
    symbol: Optional[str] = None
    lines: Optional[Tuple[int, int]] = None


@quiet
class Status(Quiet):
    version: str
    role: str
    chain: Tuple[str, ...]  # Who the service says this worker is, first identity first.
    identity_trust: Optional[str]
    vaults: Tuple[str, ...]
    write_vaults: Tuple[str, ...]
    repos: int
    repos_behind: int
    max_lag_seconds: int
    notes: int
    note_lines: int


@quiet
class Hit(Quiet):
    location: Location
    scope: str
    score: float
    actor: Optional[str]
    text: Tuple[str, ...]  # Only with detailed=True.
    superseded_by: Tuple[Location, ...]


@quiet
class SearchPage(Quiet):
    hits: Tuple[Hit, ...]
    more: bool
    cursor: Optional[str]
    partial_match: bool  # No line held every word, so these hold only some of them.
    incomplete: Tuple[str, ...]  # Which of cut, partial, skipped and unindexed the service reported.


@quiet
class Superseded(Quiet):
    line: int
    by: Tuple[Location, ...]


@quiet
class Document(Quiet):
    location: Location
    text: str
    truncated: bool
    next_lines: Optional[Tuple[int, int]]
    cut: bool
    superseded: Tuple[Superseded, ...]


@quiet
class Link(Quiet):
    kind: str
    source: Location
    target: Location
    depth: int
    name: Optional[str]
    actor: Optional[str]


@quiet
class LinkPage(Quiet):
    links: Tuple[Link, ...]
    more: bool
    cursor: Optional[str]
    cut: bool


@quiet
class WrittenLine(Quiet):
    line: int
    line_id: str


@quiet
class AppendReceipt(Quiet):
    note: str
    vault: Optional[str]
    checksum: str
    write_id: str
    lines: Tuple[WrittenLine, ...]
    unresolved: int  # How many written lines point at a line that does not exist.


# Reading an answer ----------------------------------------------------------------------

class Malformed(ValueError):
    """An answer lacks a field or has the wrong type. The message never holds a value."""


MISSING = object()


def field(record, name, kind, default=MISSING):
    if not isinstance(record, dict):
        raise Malformed("expected an object")
    value = record.get(name, default)
    if value is MISSING:
        raise Malformed("a field is missing")
    if value is default:
        return value
    kinds = kind if isinstance(kind, tuple) else (kind,)
    if not isinstance(value, kinds) or (isinstance(value, bool) and bool not in kinds):
        raise Malformed("a field has the wrong type")
    return value


def items(record, name, parse, required=False):
    return tuple(parse(item) for item in field(record, name, list, *(() if required else ([],))))


def word(value):
    if not isinstance(value, str):
        raise Malformed("expected a string")
    return value


def span(record, name):
    pair = field(record, name, list, None)
    if pair is None:
        return None
    if len(pair) != 2 or any(type(line) is not int for line in pair):
        raise Malformed("expected a first and a last line")
    return tuple(pair)


def location(record):
    text = {name: field(record, name, str, None)
            for name in ("note", "vault", "checksum", "line_id", "repo", "path", "commit", "symbol")}
    if text["note"] is None and text["repo"] is None:
        raise Malformed("a location names a note or a repository")
    return Location(lines=span(record, "lines"), **text)


def actor(record):
    by = field(record, "by", dict, None)
    return None if by is None else field(by, "actor", str)


def status(body):
    server, totals, vault = (field(body, name, dict) for name in ("server", "totals", "vault"))
    return Status(
        version=field(server, "version", str), role=field(server, "role", str),
        chain=items(server, "chain", word, required=True),
        identity_trust=field(server, "identity_trust", str, None),
        vaults=items(server, "vaults", word), write_vaults=items(server, "write_vaults", word),
        repos=field(totals, "repos", int), repos_behind=field(totals, "behind", int),
        max_lag_seconds=field(totals, "max_lag_seconds", int),
        notes=field(vault, "notes", int), note_lines=field(vault, "lines", int))


def hit(record):
    return Hit(location=location(field(record, "loc", dict)), scope=field(record, "scope", str),
               score=field(record, "score", (int, float)), actor=actor(record),
               text=items(record, "text", word),
               superseded_by=items(record, "superseded_by", location))


def search_page(body):
    return SearchPage(
        hits=items(body, "hits", hit, required=True), more=field(body, "more", bool),
        cursor=field(body, "cursor", str, None),
        partial_match=field(body, "match", str, None) == "partial",
        incomplete=tuple(name for name in ("cut", "partial", "skipped", "unindexed") if body.get(name)))


def document(body):
    return Document(
        location=location(field(body, "loc", dict)), text=field(body, "text", str),
        truncated=field(body, "truncated", bool), next_lines=span(body, "next"),
        cut=field(body, "cut", bool, False),
        superseded=items(body, "superseded", lambda line: Superseded(
            field(line, "line", int), items(line, "by", location))))


def link(record):
    return Link(kind=field(record, "kind", str), source=location(field(record, "from", dict)),
                target=location(field(record, "to", dict)), depth=field(record, "depth", int),
                name=field(record, "name", str, None), actor=actor(record))


def link_page(body):
    return LinkPage(links=items(body, "edges", link, required=True), more=field(body, "more", bool),
                    cursor=field(body, "cursor", str, None), cut=field(body, "cut", bool, False))


def append_receipt(body):
    return AppendReceipt(
        note=field(body, "note", str), vault=field(body, "vault", str, None),
        checksum=field(body, "checksum", str), write_id=field(body, "write_id", str),
        lines=items(body, "written", lambda line: WrittenLine(
            field(line, "line", int), field(line, "line_id", str)), required=True),
        unresolved=len(field(body, "unresolved", list, [])))
