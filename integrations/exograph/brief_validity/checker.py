"""Bounded support and replacement verification for reviewed briefing entries."""
from dataclasses import dataclass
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


def _covers_node(approved: _Node, observed: _Node) -> bool:
    """Return True iff `approved` scope fully covers `observed` scope."""
    if approved.note_key() != observed.note_key():
        return False
    if approved.span is None and approved.line_id is None:
        return True
    if approved.span is not None:
        if observed.span is None:
            return False
        if not (approved.span[0] <= observed.span[0]
                and observed.span[1] <= approved.span[1]):
            return False
    if approved.line_id is not None:
        if observed.line_id != approved.line_id:
            return False
    return True


def _location_on_note(loc: Location, node: _Node,
                      line_count: int) -> Tuple[bool, bool]:
    """Return `(same_note, malformed)` for `loc` against `node`'s `(vault, note)`."""
    if not _valid_location(loc):
        return False, True
    if loc.note != node.note:
        return False, False
    if _has_repo_fields(loc):
        return False, True
    if loc.vault is None:
        # Missing vault on an edge naming the current note cannot prove scope isolation.
        return False, True
    if loc.vault != node.vault:
        return False, False
    if loc.lines is not None and loc.lines[1] > line_count:
        return False, True
    if loc.line_id is not None and not valid_line_id(loc.line_id):
        return False, True
    return True, False


def _location_to_node(loc: Location) -> Tuple[Optional[_Node], Optional[str]]:
    """Convert a validated note `Location` to `_Node`, or return `(None, reason)`.

    Rejects mixed note + repository locations as `partial_evidence`.
    """
    if not _valid_location(loc):
        return None, "partial_evidence"
    has_repo = _has_repo_fields(loc)
    if loc.note is None:
        return None, "non_note"
    if has_repo:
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


def _matches_accepted(
    acc: AcceptedReplacement,
    superseded_node: _Node,
    replacement_node: _Node,
) -> bool:
    return (
        _covers_node(_node_from_ref(acc.superseded), superseded_node)
        and _covers_node(_node_from_ref(acc.replacement.as_ref()), replacement_node)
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
        self._docs: Dict[Tuple[str, str], Document] = {}
        self._links: Dict[Tuple[str, str], Tuple[Link, ...]] = {}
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
        if (doc.cut or doc.truncated or doc.next_lines is not None
                or len(doc.text) > self._limits.max_note_chars
                or (loc.lines is not None and loc.lines[0] != 1)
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
        line_count = len(doc.text.split("\n"))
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

            if not isinstance(page, LinkPage) or type(page.links) is not tuple:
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
            collected.extend(page.links)
            if not page.more:
                result = tuple(collected)
                self._links[key] = result
                return result, None
            if (type(page.cursor) is not str or not page.cursor
                    or page.cursor in seen_cursors):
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
        """Authoritatively verify `line_id`; fail closed if unverifiable."""
        if doc.location.line_id == line_id:
            if doc.location.lines is not None and doc.location.lines[0] == doc.location.lines[1]:
                line_num = doc.location.lines[0]
                if not (1 <= line_num <= line_count):
                    return None, self._record_indeterminate(
                        EvidenceState.MISSING, "evidence_unavailable", depth)
                return line_num, None
            return None, None

        cache_key = (vault, note, line_id)
        if cache_key in self._resolved_line_ids:
            line_num = self._resolved_line_ids[cache_key]
            if line_num is None:
                return None, self._record_indeterminate(
                    EvidenceState.PARTIAL, "partial_evidence", depth)
            return line_num, None

        resolver = getattr(self._evidence, "resolve_line_id", None)
        if not callable(resolver):
            self._resolved_line_ids[cache_key] = None
            return None, self._record_indeterminate(
                EvidenceState.PARTIAL, "partial_evidence", depth)

        if self.calls_used >= self._limits.max_calls:
            return None, self._record_indeterminate(EvidenceState.PARTIAL, "call_limit", depth)
        self.calls_used += 1
        try:
            line_num = resolver(vault, note, line_id)
        except NotFound:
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
            return None, self._record_indeterminate(
                EvidenceState.PARTIAL, "partial_evidence", depth)
        if type(line_num) is not int or not (1 <= line_num <= line_count):
            return None, self._record_indeterminate(
                EvidenceState.MISSING, "evidence_unavailable", depth)

        self._resolved_line_ids[cache_key] = line_num
        return line_num, None

    def _reconcile_endpoint(
        self,
        loc: Location,
        doc: Document,
        line_count: int,
        depth: int,
    ) -> Tuple[Optional[_Node], Optional[_Outcome]]:
        """Build `_Node` for an endpoint on `doc`, resolving & reconciling `line_id`."""
        span = loc.lines
        if loc.line_id is not None:
            resolved, err = self._resolve_line_id(
                loc.vault, loc.note, loc.line_id, doc, line_count, depth)
            if err is not None:
                return None, err
            if resolved is not None:
                if span is not None and not (span[0] <= resolved <= span[1]):
                    # Contradictory numeric span and authoritative line_id.
                    return None, self._record_indeterminate(
                        EvidenceState.PARTIAL, "partial_evidence", depth)
                if span is None:
                    span = (resolved, resolved)
        return _Node(loc.vault, loc.note, span=span, line_id=loc.line_id), None

    def _verify_scoped_pins(
        self,
        pins: List[PinnedNote],
        doc: Document,
        line_count: int,
        depth: int,
    ) -> Optional[_Outcome]:
        """Verify numeric lines and line IDs of every scoped support pin on `doc`."""
        for pin in pins:
            pin_span = pin.as_ref().span()
            if pin_span is not None:
                if doc.text == "" or pin_span[1] > line_count:
                    return self._fail_invalidated("support_changed", depth)
            if pin.line_id is not None:
                resolved, err = self._resolve_line_id(
                    pin.vault, pin.note, pin.line_id, doc, line_count, depth)
                if err is not None:
                    return err
                if (resolved is not None and pin_span is not None
                        and not (pin_span[0] <= resolved <= pin_span[1])):
                    return self._fail_invalidated("support_changed", depth)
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
        Set[str],
        bool,
        Optional[_Outcome],
    ]:
        """Return (dependencies, replacements, merged_sup_spans, sup_line_ids, whole_sup, error)."""
        dependencies: List[Tuple[_Node, Location]] = []
        replacements: List[Tuple[_Node, Location]] = []
        sup_spans: List[Tuple[int, int]] = []
        sup_line_ids: Set[str] = set()
        whole_superseded = False

        # 1. Check Document.superseded entries affecting `cur`.
        for item in doc.superseded:
            item_span = (item.line, item.line)
            if cur.span is None or _spans_overlap(cur.span, item_span):
                sup_spans.append(item_span)
                if not item.by:
                    reason = "target_superseded" if depth == 0 else "support_superseded"
                    return [], [], [], set(), False, self._fail_invalidated(reason, depth)
                sup_node = _Node(cur.vault, cur.note, span=item_span, line_id=None)
                for rep_loc in item.by:
                    replacements.append((sup_node, rep_loc))

        # 2. Check incident depth-1 links.
        for link in links:
            role = _classify_link(link, self._policy)
            if role == "conflict":
                return [], [], [], set(), False, self._record_indeterminate(
                    EvidenceState.PARTIAL, "partial_evidence", depth)
            if role == "replacement":
                same_note, malformed = _location_on_note(link.target, cur, line_count)
                if malformed:
                    return [], [], [], set(), False, self._record_indeterminate(
                        EvidenceState.PARTIAL, "partial_evidence", depth)
                if same_note:
                    sup_node, err = self._reconcile_endpoint(link.target, doc, line_count, depth)
                    if err is not None or sup_node is None:
                        return [], [], [], set(), False, err
                    if _nodes_overlap(cur, sup_node):
                        if sup_node.span is not None:
                            sup_spans.append(sup_node.span)
                        if sup_node.line_id is not None:
                            sup_line_ids.add(sup_node.line_id)
                        if sup_node.span is None and sup_node.line_id is None:
                            whole_superseded = True
                        replacements.append((sup_node, link.source))
            elif role == "inverse_replacement":
                same_note, malformed = _location_on_note(link.source, cur, line_count)
                if malformed:
                    return [], [], [], set(), False, self._record_indeterminate(
                        EvidenceState.PARTIAL, "partial_evidence", depth)
                if same_note:
                    sup_node, err = self._reconcile_endpoint(link.source, doc, line_count, depth)
                    if err is not None or sup_node is None:
                        return [], [], [], set(), False, err
                    if _nodes_overlap(cur, sup_node):
                        if sup_node.span is not None:
                            sup_spans.append(sup_node.span)
                        if sup_node.line_id is not None:
                            sup_line_ids.add(sup_node.line_id)
                        if sup_node.span is None and sup_node.line_id is None:
                            whole_superseded = True
                        replacements.append((sup_node, link.target))
            elif role == "dependency":
                same_note, malformed = _location_on_note(link.source, cur, line_count)
                if malformed:
                    return [], [], [], set(), False, self._record_indeterminate(
                        EvidenceState.PARTIAL, "partial_evidence", depth)
                if same_note:
                    src_node, err = self._reconcile_endpoint(link.source, doc, line_count, depth)
                    if err is not None or src_node is None:
                        return [], [], [], set(), False, err
                    if _nodes_overlap(cur, src_node):
                        dependencies.append((src_node, link.target))

        dependencies.sort(key=lambda pair: (_sort_key_node(pair[0]), _sort_key_location(pair[1])))
        replacements.sort(key=lambda pair: (_sort_key_node(pair[0]), _sort_key_location(pair[1])))
        return (
            dependencies,
            replacements,
            _merge_intervals(sup_spans),
            sup_line_ids,
            whole_superseded,
            None,
        )

    def _check_cycle_candidate(
        self,
        candidate: _Node,
        active_path: List[_Node],
        depth: int,
    ) -> Tuple[bool, Optional[_Outcome]]:
        """Normalize candidate `line_id` against same-note ancestor before cycle check."""
        same_note_ancestors = [anc for anc in active_path if anc.note_key() == candidate.note_key()]
        if not same_note_ancestors:
            return False, None

        check_node = candidate
        if candidate.line_id is not None and candidate.span is None:
            doc = self._docs.get(candidate.note_key())
            if doc is not None:
                line_count = len(doc.text.split("\n"))
                resolved, err = self._resolve_line_id(
                    candidate.vault, candidate.note, candidate.line_id, doc, line_count, depth)
                if err is not None:
                    return False, err
                if resolved is not None:
                    check_node = _Node(
                        candidate.vault, candidate.note,
                        span=(resolved, resolved), line_id=candidate.line_id,
                    )

        return any(_nodes_overlap(check_node, anc) for anc in same_note_ancestors), None

    def _visit(
        self,
        cur: _Node,
        depth: int,
        active_path: List[_Node],
        *,
        expected_checksum: Optional[str] = None,
        is_accepted_replacement: bool = False,
    ) -> Tuple[Optional[_Outcome], int, Set[int], Set[SupportEdge]]:
        # Access boundary check BEFORE any evidence call.
        if not self._scope.allows_note(cur.vault, cur.note, self._authorized_vaults):
            return self._fail_invalidated("out_of_scope", depth), 0, set(), set()

        cache_key = (cur, is_accepted_replacement, expected_checksum)
        if cache_key in self._memo:
            memo = self._memo[cache_key]
            if depth + memo.height > self._limits.max_depth:
                return (
                    self._record_indeterminate(
                        EvidenceState.PARTIAL, "depth_limit", self._limits.max_depth + 1),
                    memo.height,
                    set(),
                    set(),
                )
            if depth + memo.height > self.max_depth_reached:
                self.max_depth_reached = depth + memo.height
            self.used_accepted.update(memo.used_accepted)
            self.observed_edges.update(memo.edges)
            return None, memo.height, set(memo.used_accepted), set(memo.edges)

        key = cur.note_key()
        if key not in self.checked_notes:
            if len(self.checked_notes) >= self._limits.max_nodes:
                return (
                    self._record_indeterminate(EvidenceState.PARTIAL, "node_limit", depth),
                    0, set(), set(),
                )
            self.checked_notes.add(key)
        if depth > self.max_depth_reached:
            self.max_depth_reached = depth

        doc, error = self._read_note_cached(cur.vault, cur.note, depth)
        if error is not None:
            return error, 0, set(), set()

        line_count = len(doc.text.split("\n"))
        effective = cur

        # Verify line_id existence authoritatively when pinned.
        if cur.line_id is not None:
            resolved_line, err_lid = self._resolve_line_id(
                cur.vault, cur.note, cur.line_id, doc, line_count, depth)
            if err_lid is not None:
                return err_lid, 0, set(), set()
            if resolved_line is not None:
                if cur.span is not None and not (cur.span[0] <= resolved_line <= cur.span[1]):
                    reason = "target_line_missing" if depth == 0 else "support_changed"
                    return self._fail_invalidated(reason, depth), 0, set(), set()
                if cur.span is None:
                    effective = _Node(
                        cur.vault, cur.note, (resolved_line, resolved_line), cur.line_id)

        # Verify numeric line existence when pinned.
        if effective.span is not None:
            if doc.text == "" or effective.span[1] > line_count:
                reason = "target_line_missing" if depth == 0 else "support_changed"
                return self._fail_invalidated(reason, depth), 0, set(), set()

        # Verify checksum and scoped support pins.
        actual_checksum = doc.location.checksum
        if expected_checksum is not None and actual_checksum != expected_checksum:
            reason = "target_changed" if depth == 0 else "support_changed"
            return self._fail_invalidated(reason, depth), 0, set(), set()
        if not self._capture_mode and self._pins is not None:
            pins_for_note = self._pins.get(key)
            if depth >= 1 and not is_accepted_replacement:
                if key == self._target_key and self._entry is not None:
                    if actual_checksum != self._entry.target.checksum:
                        return self._fail_invalidated("support_changed", depth), 0, set(), set()
                elif not pins_for_note or pins_for_note[0].checksum != actual_checksum:
                    return self._fail_invalidated("support_changed", depth), 0, set(), set()
            if pins_for_note and key not in self._verified_pin_notes:
                if pins_for_note[0].checksum != actual_checksum:
                    reason = "target_changed" if depth == 0 else "support_changed"
                    return self._fail_invalidated(reason, depth), 0, set(), set()
                pin_err = self._verify_scoped_pins(pins_for_note, doc, line_count, depth)
                if pin_err is not None:
                    return pin_err, 0, set(), set()
                self._verified_pin_notes.add(key)

        links, error = self._read_links_cached(cur.vault, cur.note, depth)
        if error is not None:
            return error, 0, set(), set()

        (dependencies, replacements, merged_sup_spans,
         sup_line_ids, whole_superseded, error) = self._extract_edges(
            effective, doc, links, line_count, depth)
        if error is not None:
            return error, 0, set(), set()

        had_indeterminate = False
        max_child_height = 0
        local_used_accepted: Set[int] = set()
        local_edges: Set[SupportEdge] = set()
        active_path.append(effective)
        try:
            # 1. Check replacements/retractions on `effective`.
            if replacements:
                if depth == 0:
                    return self._fail_invalidated("target_superseded", depth), 0, set(), set()
                if self._capture_mode and not self._accepted:
                    return self._fail_invalidated("support_superseded", depth), 0, set(), set()

                seen_rep_keys: Set[Tuple[_Node, str]] = set()
                accepted_targets: List[Tuple[_Node, str]] = []
                for sup_node, rep_loc in replacements:
                    rep_node, bad = _location_to_node(rep_loc)
                    if bad is not None or rep_node is None:
                        return self._fail_invalidated("support_superseded", depth), 0, set(), set()
                    matched_idx = None
                    matched_acc = None
                    for idx, acc in enumerate(self._accepted):
                        if _matches_accepted(acc, sup_node, rep_node):
                            matched_idx = idx
                            matched_acc = acc
                            break
                    if matched_acc is None or matched_idx is None:
                        return self._fail_invalidated("support_superseded", depth), 0, set(), set()
                    local_used_accepted.add(matched_idx)
                    self.used_accepted.add(matched_idx)
                    rep_edge = SupportEdge(
                        sup_node.to_ref(), rep_node.to_ref(), kind="replacement",
                    )
                    local_edges.add(rep_edge)
                    self.observed_edges.add(rep_edge)
                    pair_key = (rep_node, matched_acc.replacement.checksum)
                    if pair_key not in seen_rep_keys:
                        seen_rep_keys.add(pair_key)
                        accepted_targets.append(pair_key)

                # Validate every accepted replacement itself (scope, checksum,
                # acyclicity, and its own replacements/dependencies).
                for rep_node, rep_checksum in accepted_targets:
                    step_err = self._consume_edge_visit(depth + 1)
                    if step_err is not None:
                        return step_err, 0, set(), set()
                    is_cycle, cyc_err = self._check_cycle_candidate(
                        rep_node, active_path, depth + 1)
                    if cyc_err is not None:
                        if cyc_err.status is Eligibility.INVALIDATED:
                            return cyc_err, 0, set(), set()
                        had_indeterminate = True
                        if cyc_err.reason in _ABORT_REASONS:
                            return cyc_err, 0, set(), set()
                        continue
                    if is_cycle:
                        return self._fail_invalidated("support_cyclic", depth + 1), 0, set(), set()
                    if depth + 1 > self._limits.max_depth:
                        had_indeterminate = True
                        self._record_indeterminate(
                            EvidenceState.PARTIAL, "depth_limit", depth + 1)
                        continue
                    outcome, child_h, child_used, child_edges = self._visit(
                        rep_node, depth + 1, active_path,
                        expected_checksum=rep_checksum,
                        is_accepted_replacement=True,
                    )
                    local_used_accepted.update(child_used)
                    local_edges.update(child_edges)
                    if child_h + 1 > max_child_height:
                        max_child_height = child_h + 1
                    if outcome is not None:
                        if outcome.status is Eligibility.INVALIDATED:
                            return outcome, 0, set(), set()
                        had_indeterminate = True
                        if outcome.reason in _ABORT_REASONS:
                            return outcome, 0, set(), set()

            # 2. Traverse outgoing dependencies that remain live.
            if not whole_superseded:
                seen_deps: Set[Tuple[_Node, _Node]] = set()
                for src_node, dep_loc in dependencies:
                    # Skip dependencies belonging exclusively to a line span or
                    # line_id that was superseded and covered by an accepted replacement.
                    if src_node.span is not None and _interval_covered(src_node.span, merged_sup_spans):
                        continue
                    if src_node.line_id is not None and src_node.line_id in sup_line_ids:
                        continue

                    dep_node, bad = _location_to_node(dep_loc)
                    if bad == "non_note":
                        if (dep_loc.repo is not None
                                and self._scope.repositories is not None
                                and dep_loc.repo not in self._scope.repositories):
                            return self._fail_invalidated("out_of_scope", depth + 1), 0, set(), set()
                        had_indeterminate = True
                        self._record_indeterminate(
                            EvidenceState.PARTIAL, "partial_evidence", depth + 1)
                        continue
                    if bad is not None or dep_node is None:
                        had_indeterminate = True
                        self._record_indeterminate(
                            EvidenceState.PARTIAL, "partial_evidence", depth + 1)
                        continue

                    edge_pair = (src_node, dep_node)
                    if edge_pair in seen_deps:
                        continue
                    seen_deps.add(edge_pair)

                    step_err = self._consume_edge_visit(depth + 1)
                    if step_err is not None:
                        return step_err, 0, set(), set()

                    edge_obj = SupportEdge(
                        src_node.to_ref(), dep_node.to_ref(), kind="dependency",
                    )
                    local_edges.add(edge_obj)
                    self.observed_edges.add(edge_obj)

                    # Detect cycles BEFORE checking depth_limit so a cycle at the
                    # depth boundary is still reported as support_cyclic.
                    is_cycle, cyc_err = self._check_cycle_candidate(
                        dep_node, active_path, depth + 1)
                    if cyc_err is not None:
                        if cyc_err.status is Eligibility.INVALIDATED:
                            return cyc_err, 0, set(), set()
                        had_indeterminate = True
                        if cyc_err.reason in _ABORT_REASONS:
                            return cyc_err, 0, set(), set()
                        continue
                    if is_cycle:
                        return self._fail_invalidated("support_cyclic", depth + 1), 0, set(), set()
                    if depth + 1 > self._limits.max_depth:
                        had_indeterminate = True
                        self._record_indeterminate(
                            EvidenceState.PARTIAL, "depth_limit", depth + 1)
                        continue

                    outcome, child_h, child_used, child_edges = self._visit(
                        dep_node, depth + 1, active_path)
                    local_used_accepted.update(child_used)
                    local_edges.update(child_edges)
                    if child_h + 1 > max_child_height:
                        max_child_height = child_h + 1
                    if outcome is not None:
                        if outcome.status is Eligibility.INVALIDATED:
                            return outcome, 0, set(), set()
                        had_indeterminate = True
                        if outcome.reason in _ABORT_REASONS:
                            return outcome, 0, set(), set()
        finally:
            active_path.pop()

        if not had_indeterminate:
            self._memo[cache_key] = _Memo(
                height=max_child_height,
                used_accepted=frozenset(local_used_accepted),
                edges=frozenset(local_edges),
            )
        return None, max_child_height, local_used_accepted, local_edges

    def run_entry(self, entry: ApprovedEntry, now: Optional[int]) -> EntryResult:
        pre = _local_precheck(entry, now)
        if pre is not None:
            return pre

        target_node = _node_from_ref(entry.target.as_ref())
        outcome, _, _, _ = self._visit(
            target_node, 0, [], expected_checksum=entry.target.checksum)
        if outcome is not None:
            return self._result(entry.entry_id, outcome)
        if self._indeterminate is not None:
            return self._result(entry.entry_id, self._indeterminate)

        # Every operator-accepted replacement must still be observed and verified.
        if len(self.used_accepted) != len(self._accepted):
            return self._result(entry.entry_id, self._fail_invalidated("support_changed", 1))

        # If support_pins were recorded at review time (including empty `()`),
        # ensure none disappeared silently.
        if self._pins is not None:
            expected_keys = set(self._pins) - {entry.target.note_key()}
            if not expected_keys <= self.checked_notes:
                return self._result(entry.entry_id, self._fail_invalidated("support_changed", 1))

        # If support_edges were recorded at review time (including empty `()`),
        # verify exact live dependency and replacement edges and line scopes match.
        if self._expected_edges is not None:
            if self.observed_edges != self._expected_edges:
                return self._result(entry.entry_id, self._fail_invalidated("support_changed", 1))

        return self._result(
            entry.entry_id,
            _Outcome(Eligibility.ELIGIBLE, EvidenceState.COMPLETE, "ok", None),
        )

    def run_capture(self, target: NoteRef) -> SupportCapture:
        target_node = _node_from_ref(target)
        outcome, _, _, _ = self._visit(target_node, 0, [])
        final = outcome or self._indeterminate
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
        pinned_target = PinnedNote(
            vault=target.vault,
            note=target.note,
            checksum=self.observed_checksums[target_key],
            line=target.line,
            line_id=target.line_id,
            end_line=target.end_line,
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
