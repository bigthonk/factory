"""Bounded support and replacement verification for reviewed briefing entries."""
from dataclasses import dataclass
from itertools import chain
from typing import Dict, FrozenSet, Iterable, List, Optional, Set, Tuple

from integrations.exograph.client.model import (
    AuthenticationError, ClientError, Denied, Document, Link, LinkPage, Location,
    NotFound, Status, Superseded,
)

from .evidence import EvidenceSource
from .models import (
    AcceptedReplacement, ApprovedEntry, CheckReport, Eligibility, EntryResult,
    EvidenceState, LinkPolicy, MAX_LINE, NoteRef, PinnedNote, REAPPROVAL_REASONS,
    Scope, SupportCapture, SupportEdge, TraversalLimits, valid_checksum,
    valid_line_id, valid_note_path, valid_seconds, valid_vault,
    _validate_replacement_checksums,
)

Span = Optional[Tuple[int, int]]
_LOC_TEXT_FIELDS = ("note", "vault", "checksum", "line_id", "repo", "path", "commit", "symbol")
_REPO_FIELDS = ("repo", "path", "commit", "symbol")
_ABORT_REASONS = frozenset({"call_limit", "node_limit", "traversal_limit"})


@dataclass(frozen=True)
class _Node:
    vault: str
    note: str
    span: Span = None
    line_id: Optional[str] = None

    def note_key(self) -> Tuple[str, str]:
        return (self.vault, self.note)

    def to_ref(self) -> NoteRef:
        line = self.span[0] if self.span is not None else None
        end_line = (
            self.span[1]
            if self.span is not None and self.span[1] != self.span[0]
            else None
        )
        return NoteRef(self.vault, self.note, line=line, line_id=self.line_id, end_line=end_line)


@dataclass(frozen=True)
class _Outcome:
    status: Eligibility
    evidence: EvidenceState
    reason: str
    failure_depth: Optional[int]


@dataclass(frozen=True)
class _Memo:
    height: int
    used_accepted: FrozenSet[int]
    edges: FrozenSet[SupportEdge]
    visited_scopes: FrozenSet[_Node]
    outgoing_replacements: FrozenSet[Tuple[Location, Location]]


def _node_from_ref(ref: NoteRef) -> _Node:
    return _Node(ref.vault, ref.note, ref.span(), ref.line_id)


def _valid_span(lines) -> bool:
    return (lines is None
            or (type(lines) is tuple and len(lines) == 2
                and type(lines[0]) is int and type(lines[1]) is int
                and 1 <= lines[0] <= lines[1] <= MAX_LINE))


def _has_repo_fields(loc: Location) -> bool:
    return any(getattr(loc, name, None) is not None for name in _REPO_FIELDS)


def _valid_location(loc) -> bool:
    if not isinstance(loc, Location):
        return False
    for name in _LOC_TEXT_FIELDS:
        value = getattr(loc, name, None)
        if value is not None and type(value) is not str:
            return False
    return _valid_span(loc.lines)


def _valid_link_endpoint(loc: Location) -> bool:
    """Validate endpoint syntax (note vs repo, vault/path/checksum syntax, no mixed fields)."""
    if not _valid_location(loc):
        return False
    has_repo = _has_repo_fields(loc)
    if loc.note is not None:
        if has_repo:
            return False
        if loc.checksum is not None and not valid_checksum(loc.checksum):
            return False
        return (valid_vault(loc.vault) and valid_note_path(loc.note)
                and valid_line_id(loc.line_id))
    # Non-note endpoint must be a clean repository location.
    return (loc.repo is not None and valid_vault(loc.repo)
            and loc.vault is None and loc.checksum is None and loc.line_id is None)


def _spans_overlap(a: Span, b: Span) -> bool:
    if a is None or b is None:
        return True
    return a[0] <= b[1] and b[0] <= a[1]


def _merge_intervals(spans: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    if not spans:
        return []
    ordered = sorted(spans)
    merged: List[Tuple[int, int]] = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end + 1:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def _interval_covered(span: Tuple[int, int], merged: List[Tuple[int, int]]) -> bool:
    for start, end in merged:
        if start <= span[0] and span[1] <= end:
            return True
    return False


def _nodes_overlap(a: _Node, b: _Node) -> bool:
    if a.note_key() != b.note_key():
        return False
    if a.span is None and a.line_id is None:
        return True
    if b.span is None and b.line_id is None:
        return True
    if a.span is not None and b.span is not None:
        return _spans_overlap(a.span, b.span)
    if a.line_id is not None and b.line_id is not None:
        return a.line_id == b.line_id
    # One side pins only line numbers and the other only line_id: cannot prove disjoint.
    return True


def _covers_normalized(approved: _Node, observed: _Node) -> bool:
    """Return True iff normalized `approved` scope fully covers normalized `observed`.

    Both nodes are assumed to have reconciled numeric `span` whenever `line_id`
    is present, so equivalent numeric and line-ID scopes match in both directions
    while a 1-line approval can never cover a broader multi-line span.
    """
    if approved.note_key() != observed.note_key():
        return False
    if approved.span is None and approved.line_id is None:
        return True
    if approved.span is None or observed.span is None:
        return False
    if not (approved.span[0] <= observed.span[0]
            and observed.span[1] <= approved.span[1]):
        return False
    if (approved.line_id is not None and observed.line_id is not None
            and approved.line_id != observed.line_id):
        return False
    return True


def _location_on_note(loc: Location, node: _Node,
                      line_count: int) -> Tuple[bool, bool]:
    """Return `(same_note, malformed)` for a validated `loc` against `node`."""
    if not _valid_link_endpoint(loc):
        return False, True
    if loc.note != node.note or loc.vault != node.vault:
        return False, False
    if loc.lines is not None and loc.lines[1] > line_count:
        return False, True
    return True, False


def _location_to_node(loc: Location) -> Tuple[Optional[_Node], Optional[str]]:
    """Convert a validated note `Location` to `_Node`, or return `(None, reason)`.

    Rejects mixed note + repository locations and invalid vaults/paths/checksums
    as `partial_evidence`.
    """
    if not _valid_location(loc):
        return None, "partial_evidence"
    has_repo = _has_repo_fields(loc)
    if loc.note is None:
        return (None, "non_note") if _valid_link_endpoint(loc) else (None, "partial_evidence")
    if has_repo:
        return None, "partial_evidence"
    if loc.checksum is not None and not valid_checksum(loc.checksum):
        return None, "partial_evidence"
    if (not valid_vault(loc.vault) or not valid_note_path(loc.note)
            or not valid_line_id(loc.line_id)):
        return None, "partial_evidence"
    return _Node(loc.vault, loc.note, loc.lines, loc.line_id), None


def _classify_link(link: Link, policy: LinkPolicy) -> str:
    """Classify a link using both `kind` and `name`; fail closed on any conflict."""
    kind = link.kind.strip().lower() if type(link.kind) is str else ""
    name = (link.name.strip().lower()
            if type(link.name) is str and link.name.strip() else None)

    kind_role = None
    if kind in policy.replacement_kinds:
        kind_role = "replacement"
    elif kind in policy.dependency_kinds:
        kind_role = "dependency"

    name_role = None
    if name in policy.replacement_names:
        name_role = "replacement"
    elif name in policy.inverse_replacement_names:
        name_role = "inverse_replacement"
    elif name in policy.dependency_names:
        name_role = "dependency"

    if kind_role is not None and name_role is not None:
        return name_role if kind_role == name_role else "conflict"
    if name_role is not None:
        return name_role
    if kind_role is not None:
        return kind_role
    return "other"


def _sort_key_location(loc: Location) -> Tuple:
    lines = loc.lines if _valid_span(loc.lines) else None
    return (
        loc.vault if type(loc.vault) is str else "",
        loc.note if type(loc.note) is str else "",
        loc.repo if type(loc.repo) is str else "",
        loc.path if type(loc.path) is str else "",
        lines[0] if lines else 0,
        lines[1] if lines else 0,
        loc.line_id if type(loc.line_id) is str else "",
        loc.checksum if type(loc.checksum) is str else "",
    )


def _sort_key_node(node: _Node) -> Tuple:
    return (
        node.vault,
        node.note,
        node.span[0] if node.span else 0,
        node.span[1] if node.span else 0,
        node.line_id or "",
    )


def _sort_key_ref(ref: NoteRef) -> Tuple:
    span = ref.span()
    return (
        ref.vault,
        ref.note,
        span[0] if span else 0,
        span[1] if span else 0,
        ref.line_id or "",
    )


def _resolve_status(
    evidence: EvidenceSource,
    scope: Scope,
) -> Tuple[Optional[FrozenSet[str]], Optional[str]]:
    """Verify session status if provided and compute effective authorized vaults."""
    try:
        status = evidence.read_status()
    except (AuthenticationError, Denied, PermissionError):
        return None, "authentication_failed"
    except Exception:
        return None, "evidence_unavailable"

    if status is None:
        if scope.identity is not None:
            return None, "authentication_failed"
        return scope.vaults, None

    if not isinstance(status, Status):
        return None, "evidence_unavailable"
    if scope.identity is not None:
        if status.identity_trust != "credential" or status.chain != (scope.identity,):
            return None, "authentication_failed"
    if type(status.vaults) is not tuple or any(not valid_vault(v) for v in status.vaults):
        return None, "evidence_unavailable"
    return scope.vaults & frozenset(status.vaults), None


def _local_precheck(entry: ApprovedEntry, now: Optional[int]) -> Optional[EntryResult]:
    """Evaluate local review revocation and expiry before any remote status/I/O."""
    if entry.revoked:
        return EntryResult(
            entry_id=entry.entry_id,
            eligible=False,
            status=Eligibility.INVALIDATED,
            evidence=EvidenceState.COMPLETE,
            reason="review_revoked",
            reapproval_required=True,
            reapproval_reason=REAPPROVAL_REASONS["review_revoked"],
            checked_nodes=0,
            max_depth_reached=0,
            failure_depth=0,
            calls_used=0,
        )
    if entry.expires_at is not None:
        if now is None:
            return EntryResult(
                entry_id=entry.entry_id,
                eligible=False,
                status=Eligibility.INDETERMINATE,
                evidence=EvidenceState.MISSING,
                reason="missing_clock",
                reapproval_required=False,
                reapproval_reason=None,
                checked_nodes=0,
                max_depth_reached=0,
                failure_depth=0,
                calls_used=0,
            )
        if now >= entry.expires_at:
            return EntryResult(
                entry_id=entry.entry_id,
                eligible=False,
                status=Eligibility.INVALIDATED,
                evidence=EvidenceState.COMPLETE,
                reason="review_expired",
                reapproval_required=True,
                reapproval_reason=REAPPROVAL_REASONS["review_expired"],
                checked_nodes=0,
                max_depth_reached=0,
                failure_depth=0,
                calls_used=0,
            )
    return None


class _EntryEvaluator:
    """Isolated bounded traversal for a single briefing entry."""

    def __init__(
        self,
        evidence: EvidenceSource,
        scope: Scope,
        authorized_vaults: FrozenSet[str],
        limits: TraversalLimits,
        link_policy: LinkPolicy,
        *,
        entry: Optional[ApprovedEntry] = None,
        capture_mode: bool = False,
        capture_accepted: Tuple[AcceptedReplacement, ...] = (),
    ):
        self._evidence = evidence
        self._scope = scope
        self._authorized_vaults = authorized_vaults
        self._limits = limits
        self._policy = link_policy
        self._entry = entry
        self._target_key = entry.target.note_key() if entry is not None else None
        self._capture_mode = capture_mode

        if entry is not None and entry.support_pins is not None:
            pins_map: Dict[Tuple[str, str], List[PinnedNote]] = {}
            for pin in entry.support_pins:
                pins_map.setdefault(pin.note_key(), []).append(pin)
            self._pins: Optional[Dict[Tuple[str, str], List[PinnedNote]]] = pins_map
        else:
            self._pins = None

        self._expected_edges: Optional[FrozenSet[SupportEdge]] = (
            frozenset(entry.support_edges)
            if entry is not None and entry.support_edges is not None
            else None
        )
        self._accepted: Tuple[AcceptedReplacement, ...] = (
            entry.accepted_replacements if entry is not None else capture_accepted
        )

        self.calls_used = 0
        self.records_processed = 0
        self.edge_visits = 0
        self.max_depth_reached = 0
        self.checked_notes: Set[Tuple[str, str]] = set()
        self.observed_checksums: Dict[Tuple[str, str], str] = {}
        self.observed_edges: Set[SupportEdge] = set()
        self.used_accepted: Set[int] = set()
        self.visited_scopes: Set[_Node] = set()
        self.outgoing_replacements: Set[Tuple[Location, Location]] = set()
        self._docs: Dict[Tuple[str, str], Document] = {}
        self._links: Dict[Tuple[str, str], Tuple[Link, ...]] = {}
        self._incoming: Dict[Tuple[Location, Location], Tuple[Link, Optional[int]]] = {}
        self._outgoing: Set[Tuple[Location, Location]] = set()
        self._recovered: Dict[Tuple[str, str], List[Link]] = {}
        self._resolved_line_ids: Dict[Tuple[str, str, str], Optional[int]] = {}
        self._verified_pin_notes: Set[Tuple[str, str]] = set()
        self._memo: Dict[Tuple[_Node, bool, Optional[str]], _Memo] = {}
        self._indeterminate: Optional[_Outcome] = None

    def _record_indeterminate(self, evidence: EvidenceState, reason: str,
                              depth: int) -> _Outcome:
        outcome = _Outcome(Eligibility.INDETERMINATE, evidence, reason, depth)
        if self._indeterminate is None:
            self._indeterminate = outcome
        return outcome

    def _fail_invalidated(self, reason: str, depth: int) -> _Outcome:
        return _Outcome(Eligibility.INVALIDATED, EvidenceState.COMPLETE, reason, depth)

    def _consume_raw_records(self, count: int, depth: int) -> Optional[_Outcome]:
        if count < 0 or self.records_processed + count > self._limits.max_edge_visits:
            return self._record_indeterminate(EvidenceState.PARTIAL, "traversal_limit", depth)
        self.records_processed += count
        return None

    def _consume_edge_visit(self, depth: int) -> Optional[_Outcome]:
        if self.edge_visits >= self._limits.max_edge_visits:
            return self._record_indeterminate(EvidenceState.PARTIAL, "traversal_limit", depth)
        self.edge_visits += 1
        return None

    def _read_note_cached(self, vault: str, note: str,
                          depth: int) -> Tuple[Optional[Document], Optional[_Outcome]]:
        key = (vault, note)
        if key in self._docs:
            return self._docs[key], None
        # Reserve the node budget BEFORE any document read so prefetched reads
        # during normalization cannot exceed `max_nodes`.
        if key not in self.checked_notes:
            if len(self.checked_notes) >= self._limits.max_nodes:
                return None, self._record_indeterminate(
                    EvidenceState.PARTIAL, "node_limit", depth)
            self.checked_notes.add(key)
        if self.calls_used >= self._limits.max_calls:
            return None, self._record_indeterminate(EvidenceState.PARTIAL, "call_limit", depth)
        self.calls_used += 1
        try:
            doc = self._evidence.read_note(vault, note)
        except (Denied, NotFound, PermissionError):
            reason = "target_inaccessible" if depth == 0 else "support_inaccessible"
            return None, self._fail_invalidated(reason, depth)
        except AuthenticationError:
            return None, self._record_indeterminate(
                EvidenceState.MISSING, "authentication_failed", depth)
        except (ClientError, Exception):
            return None, self._record_indeterminate(
                EvidenceState.MISSING, "evidence_unavailable", depth)

        if not isinstance(doc, Document) or not _valid_location(doc.location):
            return None, self._record_indeterminate(
                EvidenceState.MISSING, "evidence_unavailable", depth)
        loc = doc.location
        if loc.vault != vault or loc.note != note or _has_repo_fields(loc):
            return None, self._record_indeterminate(
                EvidenceState.MISSING, "evidence_unavailable", depth)
        if type(doc.text) is not str:
            return None, self._record_indeterminate(
                EvidenceState.MISSING, "evidence_unavailable", depth)
        # Completeness flags must be actual booleans, never truthy/falsy stand-ins.
        if type(doc.cut) is not bool or type(doc.truncated) is not bool:
            return None, self._record_indeterminate(
                EvidenceState.MISSING, "evidence_unavailable", depth)
        line_count = len(doc.text.split("\n"))
        if (doc.cut or doc.truncated or doc.next_lines is not None
                or len(doc.text) > self._limits.max_note_chars
                or (loc.lines is not None
                    and (doc.text == "" or loc.lines[0] != 1 or loc.lines[1] != line_count))
                or not valid_checksum(loc.checksum)):
            return None, self._record_indeterminate(
                EvidenceState.PARTIAL, "partial_evidence", depth)
        if type(doc.superseded) is not tuple:
            return None, self._record_indeterminate(
                EvidenceState.MISSING, "evidence_unavailable", depth)
        # Bound raw supersession records BEFORE iterating potentially huge tuples.
        raw_err = self._consume_raw_records(len(doc.superseded), depth)
        if raw_err is not None:
            return None, raw_err
        for item in doc.superseded:
            if (not isinstance(item, Superseded)
                    or type(item.line) is not int
                    or not (1 <= item.line <= line_count)
                    or type(item.by) is not tuple):
                return None, self._record_indeterminate(
                    EvidenceState.MISSING, "evidence_unavailable", depth)
            if item.by:
                raw_err = self._consume_raw_records(len(item.by), depth)
                if raw_err is not None:
                    return None, raw_err
            if any(not _valid_location(rep) for rep in item.by):
                return None, self._record_indeterminate(
                    EvidenceState.MISSING, "evidence_unavailable", depth)

        self._docs[key] = doc
        self.observed_checksums[key] = loc.checksum
        return doc, None

    def _read_links_cached(self, vault: str, note: str,
                           depth: int) -> Tuple[Optional[Tuple[Link, ...]], Optional[_Outcome]]:
        key = (vault, note)
        if key in self._links:
            return self._links[key], None
        collected: List[Link] = []
        cursor: Optional[str] = None
        seen_cursors: Set[str] = set()
        for _ in range(self._limits.max_link_pages):
            if self.calls_used >= self._limits.max_calls:
                return None, self._record_indeterminate(
                    EvidenceState.PARTIAL, "call_limit", depth)
            self.calls_used += 1
            try:
                page = self._evidence.read_links(
                    vault, note, limit=self._limits.page_limit, cursor=cursor)
            except (Denied, NotFound, PermissionError):
                reason = "target_inaccessible" if depth == 0 else "support_inaccessible"
                return None, self._fail_invalidated(reason, depth)
            except AuthenticationError:
                return None, self._record_indeterminate(
                    EvidenceState.MISSING, "authentication_failed", depth)
            except (ClientError, Exception):
                return None, self._record_indeterminate(
                    EvidenceState.MISSING, "evidence_unavailable", depth)

            if (not isinstance(page, LinkPage)
                    or type(page.links) is not tuple
                    or type(page.cut) is not bool
                    or type(page.more) is not bool
                    or (page.cursor is not None and type(page.cursor) is not str)):
                return None, self._record_indeterminate(
                    EvidenceState.MISSING, "evidence_unavailable", depth)
            if page.cut or len(page.links) > self._limits.page_limit:
                return None, self._record_indeterminate(
                    EvidenceState.PARTIAL, "partial_evidence", depth)
            raw_err = self._consume_raw_records(len(page.links), depth)
            if raw_err is not None:
                return None, raw_err
            for link in page.links:
                if (not isinstance(link, Link)
                        or type(link.kind) is not str
                        or (link.name is not None and type(link.name) is not str)
                        or not _valid_location(link.source)
                        or not _valid_location(link.target)
                        or type(link.depth) is not int):
                    return None, self._record_indeterminate(
                        EvidenceState.MISSING, "evidence_unavailable", depth)
                if link.depth != 1:
                    return None, self._record_indeterminate(
                        EvidenceState.PARTIAL, "partial_evidence", depth)
                # Validate endpoint syntax (vault/path/checksum/mixed fields) and incidence.
                if not _valid_link_endpoint(link.source) or not _valid_link_endpoint(link.target):
                    return None, self._record_indeterminate(
                        EvidenceState.PARTIAL, "partial_evidence", depth)
                src_here = (link.source.vault, link.source.note) == (vault, note)
                dst_here = (link.target.vault, link.target.note) == (vault, note)
                if not (src_here or dst_here):
                    return None, self._record_indeterminate(
                        EvidenceState.PARTIAL, "partial_evidence", depth)
            collected.extend(page.links)
            if not page.more:
                if page.cursor is not None:
                    return None, self._record_indeterminate(
                        EvidenceState.PARTIAL, "partial_evidence", depth)
                result = tuple(collected)
                self._links[key] = result
                return result, None
            if not page.cursor or page.cursor in seen_cursors:
                return None, self._record_indeterminate(
                    EvidenceState.PARTIAL, "partial_evidence", depth)
            seen_cursors.add(page.cursor)
            cursor = page.cursor

        return None, self._record_indeterminate(
            EvidenceState.PARTIAL, "partial_evidence", depth)

    def _resolve_line_id(
        self,
        vault: str,
        note: str,
        line_id: str,
        doc: Document,
        line_count: int,
        depth: int,
    ) -> Tuple[Optional[int], Optional[_Outcome]]:
        """Authoritatively resolve `line_id` to a numeric line; fail closed if impossible.

        Always consults `resolve_line_id` when available and reconciles it with
        `doc.location`. Falls back to `doc.location` only for a genuine single-line
        document whose `location.lines == (1, 1)` matches `line_id` when no
        resolver is available.
        """
        doc_single_match = (
            doc.location.line_id == line_id
            and doc.location.lines == (1, 1)
            and line_count == 1
            and doc.text != ""
        )

        cache_key = (vault, note, line_id)
        if cache_key in self._resolved_line_ids:
            line_num = self._resolved_line_ids[cache_key]
            if line_num is None:
                if doc_single_match:
                    return 1, None
                return None, self._record_indeterminate(
                    EvidenceState.PARTIAL, "partial_evidence", depth)
            return line_num, None

        resolver = getattr(self._evidence, "resolve_line_id", None)
        if not callable(resolver):
            self._resolved_line_ids[cache_key] = None
            if doc_single_match:
                return 1, None
            return None, self._record_indeterminate(
                EvidenceState.PARTIAL, "partial_evidence", depth)

        if self.calls_used >= self._limits.max_calls:
            return None, self._record_indeterminate(EvidenceState.PARTIAL, "call_limit", depth)
        self.calls_used += 1
        try:
            line_num = resolver(vault, note, line_id)
        except NotFound:
            if doc.location.line_id == line_id:
                return None, self._record_indeterminate(
                    EvidenceState.PARTIAL, "partial_evidence", depth)
            reason = "target_line_missing" if depth == 0 else "support_changed"
            return None, self._fail_invalidated(reason, depth)
        except (Denied, PermissionError):
            reason = "target_inaccessible" if depth == 0 else "support_inaccessible"
            return None, self._fail_invalidated(reason, depth)
        except AuthenticationError:
            return None, self._record_indeterminate(
                EvidenceState.MISSING, "authentication_failed", depth)
        except (ClientError, Exception):
            return None, self._record_indeterminate(
                EvidenceState.MISSING, "evidence_unavailable", depth)

        if line_num is None:
            self._resolved_line_ids[cache_key] = None
            if doc_single_match:
                return 1, None
            return None, self._record_indeterminate(
                EvidenceState.PARTIAL, "partial_evidence", depth)
        if type(line_num) is not int or not (1 <= line_num <= line_count):
            return None, self._record_indeterminate(
                EvidenceState.MISSING, "evidence_unavailable", depth)
        if (doc.location.line_id == line_id and doc.location.lines is not None
                and doc.location.lines != (line_num, line_num)):
            return None, self._record_indeterminate(
                EvidenceState.PARTIAL, "partial_evidence", depth)

        self._resolved_line_ids[cache_key] = line_num
        return line_num, None

    def _normalize_on_doc(
        self,
        node: _Node,
        doc: Document,
        line_count: int,
        depth: int,
        *,
        mismatch_is_partial: bool,
    ) -> Tuple[Optional[_Node], Optional[_Outcome]]:
        """Reconcile numeric span and `line_id` on an already-read `doc`."""
        span = node.span
        if node.line_id is not None:
            resolved, err = self._resolve_line_id(
                node.vault, node.note, node.line_id, doc, line_count, depth)
            if err is not None:
                return None, err
            assert resolved is not None
            if span is not None and not (span[0] <= resolved <= span[1]):
                if mismatch_is_partial:
                    return None, self._record_indeterminate(
                        EvidenceState.PARTIAL, "partial_evidence", depth)
                reason = "target_line_missing" if depth == 0 else "support_changed"
                return None, self._fail_invalidated(reason, depth)
            if span is None:
                span = (resolved, resolved)
        if span is not None:
            if doc.text == "" or span[1] > line_count:
                if mismatch_is_partial:
                    return None, self._record_indeterminate(
                        EvidenceState.PARTIAL, "partial_evidence", depth)
                reason = "target_line_missing" if depth == 0 else "support_changed"
                return None, self._fail_invalidated(reason, depth)
        return _Node(node.vault, node.note, span=span, line_id=node.line_id), None

    def _normalize_remote_node(
        self,
        node: _Node,
        depth: int,
        *,
        mismatch_is_partial: bool,
        expected_loc_checksum: Optional[str] = None,
    ) -> Tuple[Optional[_Node], Optional[_Outcome]]:
        """Enforce scope/bounds, read `node`'s doc when needed, check endpoint
        checksum, and reconcile numeric spans and `line_id`."""
        if not self._scope.allows_note(node.vault, node.note, self._authorized_vaults):
            return None, self._fail_invalidated("out_of_scope", depth)
        if node.line_id is None and node.span is None and expected_loc_checksum is None:
            return node, None
        doc, err = self._read_note_cached(node.vault, node.note, depth)
        if err is not None or doc is None:
            return None, err
        if expected_loc_checksum is not None and doc.location.checksum != expected_loc_checksum:
            return None, self._record_indeterminate(
                EvidenceState.PARTIAL, "partial_evidence", depth)
        return self._normalize_on_doc(
            node, doc, len(doc.text.split("\n")), depth,
            mismatch_is_partial=mismatch_is_partial,
        )

    def _validate_replacement_locations(
        self,
        locations: Iterable[Location],
        depth: int,
    ) -> Optional[_Outcome]:
        """Validate replacement location syntax consistently before supersession verdicts."""
        for rep_loc in locations:
            _, bad = _location_to_node(rep_loc)
            if bad == "non_note":
                if (rep_loc.repo is not None
                        and self._scope.repositories is not None
                        and rep_loc.repo not in self._scope.repositories):
                    return self._fail_invalidated("out_of_scope", depth)
                return self._record_indeterminate(
                    EvidenceState.PARTIAL, "partial_evidence", depth)
            if bad is not None:
                return self._record_indeterminate(
                    EvidenceState.PARTIAL, "partial_evidence", depth)
        return None

    def _check_doc_superseded_early(
        self,
        effective: _Node,
        doc: Document,
        depth: int,
    ) -> Optional[_Outcome]:
        """Detect definitive document-level invalidations before fetching links."""
        for item in doc.superseded:
            item_span = (item.line, item.line)
            if effective.span is None or _spans_overlap(effective.span, item_span):
                if not item.by:
                    reason = "target_superseded" if depth == 0 else "support_superseded"
                    return self._fail_invalidated(reason, depth)
                bad_err = self._validate_replacement_locations(item.by, depth)
                if bad_err is not None:
                    return bad_err
                if depth == 0:
                    return self._fail_invalidated("target_superseded", depth)
                if not self._accepted:
                    return self._fail_invalidated("support_superseded", depth)
        return None

    def _extract_edges(
        self,
        cur: _Node,
        doc: Document,
        links: Tuple[Link, ...],
        line_count: int,
        depth: int,
    ) -> Tuple[
        List[Tuple[_Node, Location]],
        List[Tuple[_Node, Location]],
        List[Tuple[int, int]],
        bool,
        Set[Tuple[Location, Location]],
        Optional[_Outcome],
    ]:
        """Return (dependencies, replacements, merged_sup_spans, whole_sup, outgoing_reps, error)."""
        dependencies: List[Tuple[_Node, Location]] = []
        replacements: List[Tuple[_Node, Location]] = []
        sup_spans: List[Tuple[int, int]] = []
        whole_superseded = False
        outgoing_reps: Set[Tuple[Location, Location]] = set()
        actual_checksum = doc.location.checksum

        # 1. Check Document.superseded entries affecting `cur`.
        for item in doc.superseded:
            item_span = (item.line, item.line)
            if cur.span is None or _spans_overlap(cur.span, item_span):
                sup_spans.append(item_span)
                if not item.by:
                    reason = "target_superseded" if depth == 0 else "support_superseded"
                    return [], [], [], False, set(), self._fail_invalidated(reason, depth)
                sup_node = _Node(cur.vault, cur.note, span=item_span, line_id=None)
                for rep_loc in item.by:
                    replacements.append((sup_node, rep_loc))

        # 2. Check incident depth-1 links.
        for link in chain(links, self._recovered.get(cur.note_key(), ())):
            role = _classify_link(link, self._policy)
            if role == "conflict":
                return [], [], [], False, set(), self._record_indeterminate(
                    EvidenceState.PARTIAL, "partial_evidence", depth)
            if role == "replacement":
                same_note, malformed = _location_on_note(link.target, cur, line_count)
                if malformed:
                    return [], [], [], False, set(), self._record_indeterminate(
                        EvidenceState.PARTIAL, "partial_evidence", depth)
                if same_note:
                    if link.target.checksum is not None and link.target.checksum != actual_checksum:
                        return [], [], [], False, set(), self._record_indeterminate(
                            EvidenceState.PARTIAL, "partial_evidence", depth)
                    raw_sup = _Node(
                        link.target.vault, link.target.note,
                        span=link.target.lines, line_id=link.target.line_id,
                    )
                    sup_node, err = self._normalize_on_doc(
                        raw_sup, doc, line_count, depth, mismatch_is_partial=True)
                    if err is not None or sup_node is None:
                        return [], [], [], False, set(), err
                    if _nodes_overlap(cur, sup_node):
                        if sup_node.span is not None:
                            sup_spans.append(sup_node.span)
                        else:
                            whole_superseded = True
                        replacements.append((sup_node, link.source))
                else:
                    # Outgoing replacement edge disclosed on the replacer's page:
                    # record `(replacer_loc, superseded_loc)` so asymmetric graphs
                    # cannot hide a correction affecting another traversed note.
                    if link.source.checksum is not None and link.source.checksum != actual_checksum:
                        return [], [], [], False, set(), self._record_indeterminate(
                            EvidenceState.PARTIAL, "partial_evidence", depth)
                    outgoing_reps.add((link.source, link.target))
            elif role == "inverse_replacement":
                same_note, malformed = _location_on_note(link.source, cur, line_count)
                if malformed:
                    return [], [], [], False, set(), self._record_indeterminate(
                        EvidenceState.PARTIAL, "partial_evidence", depth)
                if same_note:
                    if link.source.checksum is not None and link.source.checksum != actual_checksum:
                        return [], [], [], False, set(), self._record_indeterminate(
                            EvidenceState.PARTIAL, "partial_evidence", depth)
                    raw_sup = _Node(
                        link.source.vault, link.source.note,
                        span=link.source.lines, line_id=link.source.line_id,
                    )
                    sup_node, err = self._normalize_on_doc(
                        raw_sup, doc, line_count, depth, mismatch_is_partial=True)
                    if err is not None or sup_node is None:
                        return [], [], [], False, set(), err
                    if _nodes_overlap(cur, sup_node):
                        if sup_node.span is not None:
                            sup_spans.append(sup_node.span)
                        else:
                            whole_superseded = True
                        replacements.append((sup_node, link.target))
                else:
                    if link.target.checksum is not None and link.target.checksum != actual_checksum:
                        return [], [], [], False, set(), self._record_indeterminate(
                            EvidenceState.PARTIAL, "partial_evidence", depth)
                    outgoing_reps.add((link.target, link.source))
            elif role == "dependency":
                outgoing = (link.source.vault, link.source.note) == cur.note_key()
                local = link.source if outgoing else link.target
                if local.checksum is not None and local.checksum != actual_checksum:
                    return [], [], [], False, set(), self._record_indeterminate(
                        EvidenceState.PARTIAL, "partial_evidence", depth)
                endpoint, err = self._normalize_on_doc(
                    _Node(local.vault, local.note, local.lines, local.line_id),
                    doc, line_count, depth, mismatch_is_partial=True)
                if err is not None or endpoint is None:
                    return [], [], [], False, set(), err
                pair = (link.source, link.target)
                overlaps = _nodes_overlap(cur, endpoint)
                if outgoing:
                    self._outgoing.add(pair)
                    if overlaps:
                        dependencies.append((endpoint, link.target))
                elif overlaps:
                    self._incoming[pair] = (link, depth + 1)
                else:
                    # A visited source may cite another line of this note.
                    # A disjoint line alone does not introduce a new source.
                    self._incoming.setdefault(pair, (link, None))

        dependencies.sort(key=lambda pair: (_sort_key_node(pair[0]), _sort_key_location(pair[1])))
        replacements.sort(key=lambda pair: (_sort_key_node(pair[0]), _sort_key_location(pair[1])))
        return (
            dependencies,
            replacements,
            _merge_intervals(sup_spans),
            whole_superseded,
            outgoing_reps,
            None,
        )

    def _match_accepted_replacement(
        self,
        sup_node: _Node,
        rep_node: _Node,
        rep_loc_checksum: Optional[str],
        doc: Document,
        line_count: int,
        depth: int,
    ) -> Tuple[List[int], Optional[_Node], Optional[str], Optional[_Outcome]]:
        """Match `(sup_node, rep_node)` against ALL covering `AcceptedReplacement`s
        in an order-independent manner."""
        candidates = [
            (idx, acc) for idx, acc in enumerate(self._accepted)
            if acc.superseded.note_key() == sup_node.note_key()
            and acc.replacement.note_key() == rep_node.note_key()
        ]
        if not candidates:
            return [], None, None, self._fail_invalidated("support_superseded", depth)

        if depth + 1 > self._limits.max_depth:
            return (
                [], None, None,
                self._record_indeterminate(EvidenceState.PARTIAL, "depth_limit", depth + 1),
            )

        # Normalize `rep_node` within authorized scope and reconcile endpoint checksum.
        norm_rep, err = self._normalize_remote_node(
            rep_node, depth + 1,
            mismatch_is_partial=True,
            expected_loc_checksum=rep_loc_checksum,
        )
        if err is not None or norm_rep is None:
            return [], None, None, err

        matched_indices: List[int] = []
        matched_checksum: Optional[str] = None
        for idx, acc in candidates:
            norm_acc_sup, sup_err = self._normalize_on_doc(
                _node_from_ref(acc.superseded), doc, line_count, depth,
                mismatch_is_partial=False,
            )
            if sup_err is not None or norm_acc_sup is None:
                return [], None, None, sup_err
            if not _covers_normalized(norm_acc_sup, sup_node):
                continue

            # Validate the approved replacement's entire numeric/line_id scope on its doc.
            norm_acc_rep, rep_err = self._normalize_remote_node(
                _node_from_ref(acc.replacement.as_ref()), depth + 1,
                mismatch_is_partial=False,
            )
            if rep_err is not None or norm_acc_rep is None:
                return [], None, None, rep_err
            if _covers_normalized(norm_acc_rep, norm_rep):
                matched_indices.append(idx)
                matched_checksum = acc.replacement.checksum

        if matched_indices and matched_checksum is not None:
            return matched_indices, norm_rep, matched_checksum, None
        return [], None, None, self._fail_invalidated("support_superseded", depth)

    def _visit(
        self,
        cur: _Node,
        depth: int,
        active_path: List[_Node],
        *,
        expected_checksum: Optional[str] = None,
        is_accepted_replacement: bool = False,
    ) -> Tuple[
        Optional[_Outcome],
        int,
        Set[int],
        Set[SupportEdge],
        Set[_Node],
        Set[Tuple[Location, Location]],
    ]:
        # Access boundary check BEFORE any evidence call.
        if not self._scope.allows_note(cur.vault, cur.note, self._authorized_vaults):
            return self._fail_invalidated("out_of_scope", depth), 0, set(), set(), set(), set()

        cache_key = (cur, is_accepted_replacement, expected_checksum)
        if cache_key in self._memo:
            memo = self._memo[cache_key]
            # Order-independent scope-aware cycle check against the current active path.
            if active_path:
                active_keys = {anc.note_key() for anc in active_path}
                for desc in memo.visited_scopes:
                    if desc.note_key() in active_keys:
                        if any(_nodes_overlap(desc, anc) for anc in active_path):
                            return (
                                self._fail_invalidated("support_cyclic", depth),
                                0, set(), set(), set(), set(),
                            )
            if depth + memo.height > self._limits.max_depth:
                return (
                    self._record_indeterminate(
                        EvidenceState.PARTIAL, "depth_limit", self._limits.max_depth + 1),
                    memo.height,
                    set(), set(), set(), set(),
                )
            if depth + memo.height > self.max_depth_reached:
                self.max_depth_reached = depth + memo.height
            self.used_accepted.update(memo.used_accepted)
            self.observed_edges.update(memo.edges)
            self.visited_scopes.update(memo.visited_scopes)
            self.outgoing_replacements.update(memo.outgoing_replacements)
            return (
                None, memo.height,
                set(memo.used_accepted), set(memo.edges),
                set(memo.visited_scopes), set(memo.outgoing_replacements),
            )

        if depth > self.max_depth_reached:
            self.max_depth_reached = depth

        doc, error = self._read_note_cached(cur.vault, cur.note, depth)
        if error is not None or doc is None:
            return error, 0, set(), set(), set(), set()

        key = cur.note_key()
        line_count = len(doc.text.split("\n"))
        effective, norm_err = self._normalize_on_doc(
            cur, doc, line_count, depth,
            mismatch_is_partial=(depth > 0 and not is_accepted_replacement),
        )
        if norm_err is not None or effective is None:
            return norm_err, 0, set(), set(), set(), set()

        # Verify checksum pins.
        actual_checksum = doc.location.checksum
        if expected_checksum is not None and actual_checksum != expected_checksum:
            reason = "target_changed" if depth == 0 else "support_changed"
            return self._fail_invalidated(reason, depth), 0, set(), set(), set(), set()
        if not self._capture_mode and self._pins is not None:
            pins_for_note = self._pins.get(key)
            if depth >= 1 and not is_accepted_replacement:
                if key == self._target_key and self._entry is not None:
                    if actual_checksum != self._entry.target.checksum:
                        return (
                            self._fail_invalidated("support_changed", depth),
                            0, set(), set(), set(), set(),
                        )
                elif not pins_for_note or pins_for_note[0].checksum != actual_checksum:
                    return (
                        self._fail_invalidated("support_changed", depth),
                        0, set(), set(), set(), set(),
                    )
            if pins_for_note and key not in self._verified_pin_notes:
                if pins_for_note[0].checksum != actual_checksum:
                    reason = "target_changed" if depth == 0 else "support_changed"
                    return self._fail_invalidated(reason, depth), 0, set(), set(), set(), set()
                self._verified_pin_notes.add(key)

        # Evaluate definitive document-level invalidations BEFORE fetching links
        # so a link outage cannot mask an already confirmed bare retraction.
        early_err = self._check_doc_superseded_early(effective, doc, depth)
        if early_err is not None:
            return early_err, 0, set(), set(), set(), set()

        links, error = self._read_links_cached(cur.vault, cur.note, depth)
        if error is not None or links is None:
            return error, 0, set(), set(), set(), set()

        (dependencies, replacements, merged_sup_spans,
         whole_superseded, local_outgoing_reps, error) = self._extract_edges(
            effective, doc, links, line_count, depth)
        if error is not None:
            return error, 0, set(), set(), set(), set()

        had_indeterminate = False
        max_child_height = 0
        local_used_accepted: Set[int] = set()
        local_edges: Set[SupportEdge] = set()
        local_scopes: Set[_Node] = {effective}
        self.visited_scopes.add(effective)
        self.outgoing_replacements.update(local_outgoing_reps)
        active_path.append(effective)
        try:
            # 1. Check replacements/retractions on `effective`.
            if replacements:
                # Validate replacement location syntax consistently BEFORE any
                # target_superseded or capture-mode supersession verdict.
                bad_err = self._validate_replacement_locations(
                    (rep_loc for _, rep_loc in replacements), depth)
                if bad_err is not None:
                    if bad_err.status is Eligibility.INVALIDATED:
                        return bad_err, 0, set(), set(), set(), set()
                    had_indeterminate = True
                    return bad_err, 0, set(), set(), set(), set()

                if depth == 0:
                    return (
                        self._fail_invalidated("target_superseded", depth),
                        0, set(), set(), set(), set(),
                    )
                if self._capture_mode and not self._accepted:
                    return (
                        self._fail_invalidated("support_superseded", depth),
                        0, set(), set(), set(), set(),
                    )

                seen_rep_keys: Set[Tuple[_Node, str]] = set()
                accepted_targets: List[Tuple[_Node, str]] = []
                for sup_node, rep_loc in replacements:
                    rep_node, _ = _location_to_node(rep_loc)
                    assert rep_node is not None

                    matched_indices, norm_rep, rep_checksum, match_err = (
                        self._match_accepted_replacement(
                            sup_node, rep_node, rep_loc.checksum, doc, line_count, depth)
                    )
                    if match_err is not None or not matched_indices or norm_rep is None or rep_checksum is None:
                        if match_err is not None and match_err.status is Eligibility.INVALIDATED:
                            return match_err, 0, set(), set(), set(), set()
                        had_indeterminate = True
                        if match_err is not None and match_err.reason in _ABORT_REASONS:
                            return match_err, 0, set(), set(), set(), set()
                        continue

                    local_used_accepted.update(matched_indices)
                    self.used_accepted.update(matched_indices)
                    rep_edge = SupportEdge(
                        sup_node.to_ref(), norm_rep.to_ref(), kind="replacement",
                    )
                    local_edges.add(rep_edge)
                    self.observed_edges.add(rep_edge)
                    pair_key = (norm_rep, rep_checksum)
                    if pair_key not in seen_rep_keys:
                        seen_rep_keys.add(pair_key)
                        accepted_targets.append(pair_key)

                # Validate every accepted replacement itself (scope, checksum,
                # acyclicity, and its own replacements/dependencies).
                for rep_node, rep_checksum in accepted_targets:
                    step_err = self._consume_edge_visit(depth + 1)
                    if step_err is not None:
                        return step_err, 0, set(), set(), set(), set()
                    if any(_nodes_overlap(rep_node, anc) for anc in active_path):
                        return (
                            self._fail_invalidated("support_cyclic", depth + 1),
                            0, set(), set(), set(), set(),
                        )
                    if depth + 1 > self._limits.max_depth:
                        had_indeterminate = True
                        self._record_indeterminate(
                            EvidenceState.PARTIAL, "depth_limit", depth + 1)
                        continue
                    outcome, child_h, child_used, child_edges, child_scopes, child_out = self._visit(
                        rep_node, depth + 1, active_path,
                        expected_checksum=rep_checksum,
                        is_accepted_replacement=True,
                    )
                    local_used_accepted.update(child_used)
                    local_edges.update(child_edges)
                    local_scopes.update(child_scopes)
                    local_outgoing_reps.update(child_out)
                    if child_h + 1 > max_child_height:
                        max_child_height = child_h + 1
                    if outcome is not None:
                        if outcome.status is Eligibility.INVALIDATED:
                            return outcome, 0, set(), set(), set(), set()
                        had_indeterminate = True
                        if outcome.reason in _ABORT_REASONS:
                            return outcome, 0, set(), set(), set(), set()

            # 2. Traverse outgoing dependencies that remain live.
            if not whole_superseded:
                seen_deps: Set[Tuple[_Node, _Node]] = set()
                for src_node, dep_loc in dependencies:
                    # Skip ONLY when the full reconciled dependency span is covered
                    # by superseded intervals (never skip partially covered spans).
                    if src_node.span is not None and _interval_covered(src_node.span, merged_sup_spans):
                        continue

                    dep_node, bad = _location_to_node(dep_loc)
                    if bad == "non_note":
                        if (dep_loc.repo is not None
                                and self._scope.repositories is not None
                                and dep_loc.repo not in self._scope.repositories):
                            return (
                                self._fail_invalidated("out_of_scope", depth + 1),
                                0, set(), set(), set(), set(),
                            )
                        had_indeterminate = True
                        self._record_indeterminate(
                            EvidenceState.PARTIAL, "partial_evidence", depth + 1)
                        continue
                    if bad is not None or dep_node is None:
                        had_indeterminate = True
                        self._record_indeterminate(
                            EvidenceState.PARTIAL, "partial_evidence", depth + 1)
                        continue

                    # 2a. Normalize same-note destination BEFORE cycle check so
                    # provably independent lines are not flagged cyclic, and
                    # reconcile any supplied endpoint checksum.
                    same_ancestors = [anc for anc in active_path if anc.note_key() == dep_node.note_key()]
                    norm_dep = dep_node
                    if same_ancestors:
                        anc_doc = self._docs.get(dep_node.note_key())
                        if anc_doc is not None:
                            if dep_loc.checksum is not None and anc_doc.location.checksum != dep_loc.checksum:
                                had_indeterminate = True
                                self._record_indeterminate(
                                    EvidenceState.PARTIAL, "partial_evidence", depth + 1)
                                continue
                            if dep_node.line_id is not None or dep_node.span is not None:
                                norm_dep, norm_err = self._normalize_on_doc(
                                    dep_node, anc_doc, len(anc_doc.text.split("\n")),
                                    depth + 1, mismatch_is_partial=True,
                                )
                                if norm_err is not None or norm_dep is None:
                                    if norm_err is not None and norm_err.status is Eligibility.INVALIDATED:
                                        return norm_err, 0, set(), set(), set(), set()
                                    had_indeterminate = True
                                    if norm_err is not None and norm_err.reason in _ABORT_REASONS:
                                        return norm_err, 0, set(), set(), set(), set()
                                    continue

                    if any(_nodes_overlap(norm_dep, anc) for anc in same_ancestors):
                        return (
                            self._fail_invalidated("support_cyclic", depth + 1),
                            0, set(), set(), set(), set(),
                        )

                    if depth + 1 > self._limits.max_depth:
                        had_indeterminate = True
                        self._record_indeterminate(
                            EvidenceState.PARTIAL, "depth_limit", depth + 1)
                        continue

                    # 2b. Normalize remote destination line_id and reconcile any
                    # supplied endpoint checksum (respecting scope & bounds).
                    if not same_ancestors and (norm_dep.line_id is not None or dep_loc.checksum is not None):
                        norm_dep, norm_err = self._normalize_remote_node(
                            norm_dep, depth + 1,
                            mismatch_is_partial=True,
                            expected_loc_checksum=dep_loc.checksum,
                        )
                        if norm_err is not None or norm_dep is None:
                            if norm_err is not None and norm_err.status is Eligibility.INVALIDATED:
                                return norm_err, 0, set(), set(), set(), set()
                            had_indeterminate = True
                            if norm_err is not None and norm_err.reason in _ABORT_REASONS:
                                return norm_err, 0, set(), set(), set(), set()
                            continue

                    edge_pair = (src_node, norm_dep)
                    if edge_pair in seen_deps:
                        continue
                    seen_deps.add(edge_pair)

                    step_err = self._consume_edge_visit(depth + 1)
                    if step_err is not None:
                        return step_err, 0, set(), set(), set(), set()

                    edge_obj = SupportEdge(
                        src_node.to_ref(), norm_dep.to_ref(), kind="dependency",
                    )
                    local_edges.add(edge_obj)
                    self.observed_edges.add(edge_obj)

                    outcome, child_h, child_used, child_edges, child_scopes, child_out = self._visit(
                        norm_dep, depth + 1, active_path)
                    local_used_accepted.update(child_used)
                    local_edges.update(child_edges)
                    local_scopes.update(child_scopes)
                    local_outgoing_reps.update(child_out)
                    if child_h + 1 > max_child_height:
                        max_child_height = child_h + 1
                    if outcome is not None:
                        if outcome.status is Eligibility.INVALIDATED:
                            return outcome, 0, set(), set(), set(), set()
                        had_indeterminate = True
                        if outcome.reason in _ABORT_REASONS:
                            return outcome, 0, set(), set(), set(), set()
        finally:
            active_path.pop()

        if not had_indeterminate:
            self._memo[cache_key] = _Memo(
                height=max_child_height,
                used_accepted=frozenset(local_used_accepted),
                edges=frozenset(local_edges),
                visited_scopes=frozenset(local_scopes),
                outgoing_replacements=frozenset(local_outgoing_reps),
            )
        return (
            None, max_child_height,
            local_used_accepted, local_edges, local_scopes, local_outgoing_reps,
        )

    def _traverse(self, target: _Node, checksum: Optional[str] = None) -> Optional[_Outcome]:
        """Reconcile destination-only citations in their original direction.

        A source can already be memoized by the time its destination discloses
        the edge. Replay affected traversal from the roots using cached evidence
        and the same budgets, so depth, cycles and superseded lines still apply.
        """
        roots = {target: 0}
        pending = roots.copy()
        while pending:
            for node, depth in pending.items():
                if depth:
                    if depth > self._limits.max_depth:
                        return self._record_indeterminate(EvidenceState.PARTIAL, "depth_limit", depth)
                    error = self._consume_edge_visit(depth)
                    if error is not None:
                        return error
                outcome, *_ = self._visit(node, depth, [], expected_checksum=checksum if not depth else None)
                if outcome is not None or self._indeterminate is not None:
                    return outcome or self._indeterminate

            pending = {}
            replay = False
            for pair, (link, depth) in self._incoming.items():
                if pair in self._outgoing:
                    continue  # Ordinary mirror or already recovered.
                key = (link.source.vault, link.source.note)
                if key in self._links:
                    self._recovered.setdefault(key, []).append(link)
                    replay = True
                    continue
                if depth is None:
                    continue
                # A previously unread incident source also needs its own
                # access, retraction, pin and transitive dependency checks.
                source, bad = _location_to_node(link.source)
                if bad is not None or source is None:
                    if (link.source.repo is not None and self._scope.repositories is not None
                            and link.source.repo not in self._scope.repositories):
                        return self._fail_invalidated("out_of_scope", depth)
                    return self._record_indeterminate(EvidenceState.PARTIAL, "partial_evidence", depth)
                self._recovered.setdefault(key, []).append(link)
                pending[source] = depth
            roots.update(pending)
            if replay:
                self._memo.clear()
                pending = roots.copy()
        return None

    def _check_asymmetric_replacements(self, target_key: Tuple[str, str]) -> Optional[_Outcome]:
        """Ensure replacement links disclosed on a replacer's page cannot be
        silently ignored when the superseded note's own page omitted them."""
        if not self.outgoing_replacements:
            return None
        scopes_by_key: Dict[Tuple[str, str], List[_Node]] = {}
        for visited in self.visited_scopes:
            scopes_by_key.setdefault(visited.note_key(), []).append(visited)
        verified_rep_pairs = {
            (edge.source.note_key(), edge.target.note_key(), edge.source, edge.target)
            for edge in self.observed_edges
            if edge.kind == "replacement"
        }

        for rep_loc, sup_loc in sorted(
            self.outgoing_replacements,
            key=lambda pair: (_sort_key_location(pair[0]), _sort_key_location(pair[1])),
        ):
            sup_node, bad = _location_to_node(sup_loc)
            if bad is not None or sup_node is None:
                continue
            sup_key = sup_node.note_key()
            if sup_key not in scopes_by_key:
                continue
            sup_doc = self._docs.get(sup_key)
            if sup_doc is None:
                continue
            if sup_loc.checksum is not None and sup_doc.location.checksum != sup_loc.checksum:
                return self._record_indeterminate(
                    EvidenceState.PARTIAL, "partial_evidence", 1)
            norm_sup, err = self._normalize_on_doc(
                sup_node, sup_doc, len(sup_doc.text.split("\n")), 1,
                mismatch_is_partial=True,
            )
            if err is not None or norm_sup is None:
                return err
            if not any(_nodes_overlap(v, norm_sup) for v in scopes_by_key[sup_key]):
                continue

            rep_node, rep_bad = _location_to_node(rep_loc)
            if rep_bad is not None or rep_node is None:
                return self._record_indeterminate(
                    EvidenceState.PARTIAL, "partial_evidence", 1)
            norm_rep, rep_err = self._normalize_remote_node(
                rep_node, 1, mismatch_is_partial=True, expected_loc_checksum=rep_loc.checksum,
            )
            if rep_err is not None or norm_rep is None:
                return rep_err

            # If the superseded note's own page already reported and verified this
            # exact replacement relationship, there is no asymmetry.
            already_verified = any(
                src_k == sup_key and dst_k == norm_rep.note_key()
                and _covers_normalized(_node_from_ref(src_r), norm_sup)
                and _covers_normalized(_node_from_ref(dst_r), norm_rep)
                for src_k, dst_k, src_r, dst_r in verified_rep_pairs
            )
            if already_verified:
                continue

            # Asymmetric graph: replacer's page asserts a correction targeting a
            # traversed scope that the superseded note's own page omitted.
            if sup_key == target_key:
                return self._fail_invalidated("target_superseded", 0)
            has_covering_approval = any(
                acc.superseded.note_key() == sup_key
                and acc.replacement.note_key() == norm_rep.note_key()
                for acc in self._accepted
            )
            if has_covering_approval:
                return self._record_indeterminate(
                    EvidenceState.PARTIAL, "partial_evidence", 1)
            return self._fail_invalidated("support_superseded", 1)
        return None

    def _verify_all_pins_covered(self, entry: ApprovedEntry) -> Optional[_Outcome]:
        """Verify every support pin (including scoped line/line_id pins) was covered
        by an actually traversed and validated scope."""
        assert self._pins is not None
        scopes_by_key: Dict[Tuple[str, str], List[_Node]] = {}
        for visited in self.visited_scopes:
            scopes_by_key.setdefault(visited.note_key(), []).append(visited)

        for key, pins in self._pins.items():
            if key not in self.checked_notes:
                return self._fail_invalidated("support_changed", 1)
            doc = self._docs.get(key)
            if doc is None:
                return self._fail_invalidated("support_changed", 1)
            line_count = len(doc.text.split("\n"))
            visited_list = scopes_by_key.get(key, [])
            for pin in pins:
                if pin.line is None and pin.line_id is None:
                    continue
                norm_pin, err = self._normalize_on_doc(
                    _node_from_ref(pin.as_ref()), doc, line_count, 1,
                    mismatch_is_partial=False,
                )
                if err is not None or norm_pin is None:
                    return err
                if not any(_covers_normalized(v, norm_pin) for v in visited_list):
                    return self._fail_invalidated("support_changed", 1)
        return None

    def run_entry(self, entry: ApprovedEntry, now: Optional[int]) -> EntryResult:
        pre = _local_precheck(entry, now)
        if pre is not None:
            return pre

        target_node = _node_from_ref(entry.target.as_ref())
        outcome = self._traverse(target_node, entry.target.checksum)
        if outcome is not None:
            return self._result(entry.entry_id, outcome)

        # Reconcile any outgoing replacement edges disclosed on other visited pages.
        asym_err = self._check_asymmetric_replacements(entry.target.note_key())
        if asym_err is not None:
            return self._result(entry.entry_id, asym_err)

        # Every operator-accepted replacement must still be observed and verified.
        if len(self.used_accepted) != len(self._accepted):
            return self._result(entry.entry_id, self._fail_invalidated("support_changed", 1))

        # If support_pins were recorded at review time (including empty `()`),
        # ensure every pinned note and scoped pin remains covered by current traversal.
        if self._pins is not None:
            pin_err = self._verify_all_pins_covered(entry)
            if pin_err is not None:
                return self._result(entry.entry_id, pin_err)

        # If support_edges were recorded at review time (including empty `()`),
        # verify exact live dependency and replacement edges and resolved scopes match.
        if self._expected_edges is not None:
            if self.observed_edges != self._expected_edges:
                return self._result(entry.entry_id, self._fail_invalidated("support_changed", 1))

        return self._result(
            entry.entry_id,
            _Outcome(Eligibility.ELIGIBLE, EvidenceState.COMPLETE, "ok", None),
        )

    def run_capture(self, target: NoteRef) -> SupportCapture:
        target_node = _node_from_ref(target)
        final = self._traverse(target_node)
        if final is None:
            final = self._check_asymmetric_replacements(target.note_key())
        if final is None and len(self.used_accepted) != len(self._accepted):
            final = self._fail_invalidated("support_changed", 1)
        if final is not None:
            return SupportCapture(
                ok=False,
                status=final.status,
                evidence=final.evidence,
                reason=final.reason,
                checked_nodes=len(self.checked_notes),
                max_depth_reached=self.max_depth_reached,
                failure_depth=final.failure_depth,
                calls_used=self.calls_used,
            )

        target_key = target.note_key()
        doc = self._docs[target_key]
        norm_target, norm_err = self._normalize_on_doc(
            target_node, doc, len(doc.text.split("\n")), 0, mismatch_is_partial=False)
        if norm_err is not None or norm_target is None:
            return SupportCapture(
                ok=False,
                status=norm_err.status if norm_err else Eligibility.INDETERMINATE,
                evidence=norm_err.evidence if norm_err else EvidenceState.PARTIAL,
                reason=norm_err.reason if norm_err else "partial_evidence",
                checked_nodes=len(self.checked_notes),
                max_depth_reached=self.max_depth_reached,
                failure_depth=norm_err.failure_depth if norm_err else 0,
                calls_used=self.calls_used,
            )

        target_ref = norm_target.to_ref()
        pinned_target = PinnedNote(
            vault=target_ref.vault,
            note=target_ref.note,
            checksum=self.observed_checksums[target_key],
            line=target_ref.line,
            line_id=target_ref.line_id,
            end_line=target_ref.end_line,
        )
        pins = tuple(
            PinnedNote(vault=vault, note=note, checksum=checksum)
            for (vault, note), checksum in sorted(self.observed_checksums.items())
            if (vault, note) != target_key
        )
        edges = tuple(
            sorted(
                self.observed_edges,
                key=lambda edge: (edge.kind, _sort_key_ref(edge.source), _sort_key_ref(edge.target)),
            )
        )
        return SupportCapture(
            ok=True,
            status=Eligibility.ELIGIBLE,
            evidence=EvidenceState.COMPLETE,
            reason="ok",
            target=pinned_target,
            support_pins=pins,
            support_edges=edges,
            checked_nodes=len(self.checked_notes),
            max_depth_reached=self.max_depth_reached,
            failure_depth=None,
            calls_used=self.calls_used,
        )

    def _result(self, entry_id: str, outcome: _Outcome) -> EntryResult:
        reapproval_required = outcome.status is Eligibility.INVALIDATED
        reapproval_reason = (
            REAPPROVAL_REASONS[outcome.reason] if reapproval_required else None
        )
        return EntryResult(
            entry_id=entry_id,
            eligible=outcome.status is Eligibility.ELIGIBLE,
            status=outcome.status,
            evidence=outcome.evidence,
            reason=outcome.reason,
            reapproval_required=reapproval_required,
            reapproval_reason=reapproval_reason,
            checked_nodes=len(self.checked_notes),
            max_depth_reached=self.max_depth_reached,
            failure_depth=outcome.failure_depth,
            calls_used=self.calls_used,
        )


def _validate_common(scope, limits, link_policy, now, enabled):
    if not isinstance(scope, Scope):
        raise ValueError("scope must be a Scope")
    if not isinstance(limits, TraversalLimits):
        raise ValueError("limits must be a TraversalLimits")
    if not isinstance(link_policy, LinkPolicy):
        raise ValueError("link_policy must be a LinkPolicy")
    if now is not None and not valid_seconds(now):
        raise ValueError("now must be None or nonnegative whole Unix seconds")
    if type(enabled) is not bool:
        raise ValueError("enabled must be a bool")


def check_entries(
    entries: Iterable[ApprovedEntry],
    evidence: EvidenceSource,
    scope: Scope,
    *,
    now: Optional[int] = None,
    limits: TraversalLimits = TraversalLimits(),
    link_policy: LinkPolicy = LinkPolicy(),
    enabled: bool = True,
) -> CheckReport:
    """Validate approved briefing entries against current scoped evidence.

    Local revocation and expiry checks run before shared session status so an
    evidence outage never masks independently known invalidation. Each entry is
    evaluated independently so stale, cyclic, partial, malformed or inaccessible
    support on one entry never blocks unrelated entries.
    """
    _validate_common(scope, limits, link_policy, now, enabled)
    if isinstance(entries, (str, bytes, dict)):
        raise ValueError("entries must be an iterable of ApprovedEntry")
    items = tuple(entries)
    seen_ids: Set[str] = set()
    for item in items:
        if not isinstance(item, ApprovedEntry):
            raise ValueError("every entry must be an ApprovedEntry")
        if item.entry_id in seen_ids:
            raise ValueError("duplicate entry_id")
        seen_ids.add(item.entry_id)

    if not enabled:
        return CheckReport(
            enabled=False,
            results=tuple(
                EntryResult(
                    entry_id=item.entry_id,
                    eligible=False,
                    status=Eligibility.DISABLED,
                    evidence=EvidenceState.SKIPPED,
                    reason="disabled",
                    reapproval_required=False,
                    reapproval_reason=None,
                    checked_nodes=0,
                    max_depth_reached=0,
                    failure_depth=None,
                    calls_used=0,
                )
                for item in items
            ),
        )

    if not items:
        return CheckReport(enabled=True, results=())

    # Evaluate local revocation / expiry / missing-clock checks first so
    # an outage on `read_status()` cannot mask independently known invalidations.
    outcomes: List[Optional[EntryResult]] = [_local_precheck(item, now) for item in items]
    pending_indices = [idx for idx, res in enumerate(outcomes) if res is None]
    if not pending_indices:
        return CheckReport(enabled=True, results=tuple(res for res in outcomes if res is not None))

    authorized_vaults, status_error = _resolve_status(evidence, scope)
    if status_error is not None or authorized_vaults is None:
        for idx in pending_indices:
            item = items[idx]
            outcomes[idx] = EntryResult(
                entry_id=item.entry_id,
                eligible=False,
                status=Eligibility.INDETERMINATE,
                evidence=EvidenceState.MISSING,
                reason=status_error or "evidence_unavailable",
                reapproval_required=False,
                reapproval_reason=None,
                checked_nodes=0,
                max_depth_reached=0,
                failure_depth=None,
                calls_used=0,
            )
        return CheckReport(enabled=True, results=tuple(res for res in outcomes if res is not None))

    for idx in pending_indices:
        item = items[idx]
        evaluator = _EntryEvaluator(
            evidence, scope, authorized_vaults, limits, link_policy, entry=item)
        try:
            outcomes[idx] = evaluator.run_entry(item, now)
        except Exception:
            outcomes[idx] = EntryResult(
                entry_id=item.entry_id,
                eligible=False,
                status=Eligibility.INDETERMINATE,
                evidence=EvidenceState.MISSING,
                reason="evidence_unavailable",
                reapproval_required=False,
                reapproval_reason=None,
                checked_nodes=len(evaluator.checked_notes),
                max_depth_reached=evaluator.max_depth_reached,
                failure_depth=None,
                calls_used=evaluator.calls_used,
            )
    return CheckReport(enabled=True, results=tuple(res for res in outcomes if res is not None))


def check_entry(
    entry: ApprovedEntry,
    evidence: EvidenceSource,
    scope: Scope,
    *,
    now: Optional[int] = None,
    limits: TraversalLimits = TraversalLimits(),
    link_policy: LinkPolicy = LinkPolicy(),
    enabled: bool = True,
) -> EntryResult:
    """Validate one approved briefing entry against current scoped evidence."""
    report = check_entries(
        (entry,), evidence, scope,
        now=now, limits=limits, link_policy=link_policy, enabled=enabled,
    )
    return report.results[0]


def capture_support(
    target: NoteRef,
    evidence: EvidenceSource,
    scope: Scope,
    *,
    limits: TraversalLimits = TraversalLimits(),
    link_policy: LinkPolicy = LinkPolicy(),
    accepted_replacements: Tuple[AcceptedReplacement, ...] = (),
) -> SupportCapture:
    """Inspect a note's current scoped support so an operator can review and pin it.

    Read-only. Never approves or releases an entry by itself.
    """
    if not isinstance(target, NoteRef):
        raise ValueError("target must be a NoteRef")
    if (type(accepted_replacements) is not tuple
            or any(not isinstance(acc, AcceptedReplacement)
                   for acc in accepted_replacements)):
        raise ValueError("accepted_replacements must be a tuple of AcceptedReplacement")
    _validate_replacement_checksums(accepted_replacements)
    _validate_common(scope, limits, link_policy, None, True)
    authorized_vaults, status_error = _resolve_status(evidence, scope)
    if status_error is not None or authorized_vaults is None:
        return SupportCapture(
            ok=False,
            status=Eligibility.INDETERMINATE,
            evidence=EvidenceState.MISSING,
            reason=status_error or "evidence_unavailable",
        )
    evaluator = _EntryEvaluator(
        evidence, scope, authorized_vaults, limits, link_policy,
        capture_mode=True, capture_accepted=accepted_replacements,
    )
    return evaluator.run_capture(target)
