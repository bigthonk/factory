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
    EvidenceState, LinkPolicy, NoteRef, PinnedNote, REAPPROVAL_REASONS, Scope,
    SupportCapture, TraversalLimits, valid_checksum, valid_note_path,
    valid_seconds, valid_vault,
)

Span = Optional[Tuple[int, int]]


@dataclass(frozen=True)
class _Node:
    vault: str
    note: str
    span: Span = None
    line_id: Optional[str] = None

    def note_key(self) -> Tuple[str, str]:
        return (self.vault, self.note)


@dataclass(frozen=True)
class _Outcome:
    status: Eligibility
    evidence: EvidenceState
    reason: str
    failure_depth: Optional[int]


def _span_from_ref(ref: NoteRef) -> Span:
    return (ref.line, ref.line) if ref.line is not None else None


def _node_from_ref(ref: NoteRef) -> _Node:
    return _Node(ref.vault, ref.note, _span_from_ref(ref), ref.line_id)


def _valid_span(lines) -> bool:
    return (lines is None
            or (type(lines) is tuple and len(lines) == 2
                and type(lines[0]) is int and type(lines[1]) is int
                and 1 <= lines[0] <= lines[1] <= 2**31 - 1))


def _spans_overlap(a: Span, b: Span) -> bool:
    if a is None or b is None:
        return True
    return a[0] <= b[1] and b[0] <= a[1]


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


def _location_matches_node(loc: Location, node: _Node) -> Tuple[bool, bool]:
    """Return `(matches, malformed)` for `loc` against `node`."""
    if not isinstance(loc, Location):
        return False, True
    if loc.note != node.note:
        return False, False
    if loc.vault is None:
        # Missing vault on an edge naming the current note cannot prove scope isolation.
        return False, True
    if loc.vault != node.vault:
        return False, False
    if not _valid_span(loc.lines):
        return False, True
    other = _Node(loc.vault, loc.note, loc.lines, loc.line_id)
    return _nodes_overlap(node, other), False


def _location_to_node(loc: Location) -> Tuple[Optional[_Node], Optional[str]]:
    """Convert a `Location` to `_Node`, or return `(None, reason)`."""
    if not isinstance(loc, Location):
        return None, "partial_evidence"
    if not _valid_span(loc.lines):
        return None, "partial_evidence"
    if loc.note is None:
        return None, "non_note"
    if not valid_vault(loc.vault) or not valid_note_path(loc.note):
        return None, "partial_evidence"
    return _Node(loc.vault, loc.note, loc.lines, loc.line_id), None


def _classify_link(link: Link, policy: LinkPolicy) -> str:
    kind = link.kind.strip().lower() if type(link.kind) is str else ""
    name = (link.name.strip().lower()
            if type(link.name) is str and link.name.strip() else None)
    if name in policy.replacement_names or (name is None and kind in policy.replacement_kinds):
        return "replacement"
    if name in policy.inverse_replacement_names:
        return "inverse_replacement"
    if name in policy.dependency_names or (name is None and kind in policy.dependency_kinds):
        return "dependency"
    return "other"


def _sort_key_location(loc: Location) -> Tuple:
    return (
        loc.vault or "",
        loc.note or "",
        loc.repo or "",
        loc.path or "",
        loc.lines[0] if loc.lines else 0,
        loc.lines[1] if loc.lines else 0,
        loc.line_id or "",
    )


def _matches_accepted(
    acc: AcceptedReplacement,
    cur: _Node,
    replacement_node: _Node,
) -> bool:
    sup_node = _node_from_ref(acc.superseded)
    rep_node = _node_from_ref(acc.replacement.as_ref())
    if not _nodes_overlap(sup_node, cur):
        return False
    if rep_node.note_key() != replacement_node.note_key():
        return False
    if rep_node.span is not None and replacement_node.span is not None:
        if not _spans_overlap(rep_node.span, replacement_node.span):
            return False
    if rep_node.line_id is not None and replacement_node.line_id is not None:
        if rep_node.line_id != replacement_node.line_id:
            return False
    return True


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
    if any(not valid_vault(v) for v in status.vaults):
        return None, "evidence_unavailable"
    return scope.vaults & frozenset(status.vaults), None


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
    ):
        self._evidence = evidence
        self._scope = scope
        self._authorized_vaults = authorized_vaults
        self._limits = limits
        self._policy = link_policy
        self._entry = entry
        self._capture_mode = capture_mode

        self._pins: Dict[Tuple[str, str], str] = (
            {p.note_key(): p.checksum for p in entry.support_pins}
            if entry is not None else {}
        )
        self._accepted: Tuple[AcceptedReplacement, ...] = (
            entry.accepted_replacements if entry is not None else ()
        )

        self.calls_used = 0
        self.max_depth_reached = 0
        self.checked_notes: Set[Tuple[str, str]] = set()
        self.observed_checksums: Dict[Tuple[str, str], str] = {}
        self._docs: Dict[Tuple[str, str], Document] = {}
        self._links: Dict[Tuple[str, str], Tuple[Link, ...]] = {}
        self._completed_height: Dict[Tuple[_Node, bool], int] = {}
        self._indeterminate: Optional[_Outcome] = None

    def _record_indeterminate(self, evidence: EvidenceState, reason: str,
                              depth: int) -> _Outcome:
        outcome = _Outcome(Eligibility.INDETERMINATE, evidence, reason, depth)
        if self._indeterminate is None:
            self._indeterminate = outcome
        return outcome

    def _fail_invalidated(self, reason: str, depth: int) -> _Outcome:
        return _Outcome(Eligibility.INVALIDATED, EvidenceState.COMPLETE, reason, depth)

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

        if not isinstance(doc, Document) or not isinstance(doc.location, Location):
            return None, self._record_indeterminate(
                EvidenceState.MISSING, "evidence_unavailable", depth)
        loc = doc.location
        if loc.vault != vault or loc.note != note or loc.repo is not None:
            return None, self._record_indeterminate(
                EvidenceState.MISSING, "evidence_unavailable", depth)
        if type(doc.text) is not str:
            return None, self._record_indeterminate(
                EvidenceState.MISSING, "evidence_unavailable", depth)
        if (doc.cut or doc.truncated or doc.next_lines is not None
                or len(doc.text) > self._limits.max_note_chars
                or (loc.lines is not None and (not _valid_span(loc.lines) or loc.lines[0] != 1))
                or not valid_checksum(loc.checksum)):
            return None, self._record_indeterminate(
                EvidenceState.PARTIAL, "partial_evidence", depth)
        if type(doc.superseded) is not tuple:
            return None, self._record_indeterminate(
                EvidenceState.MISSING, "evidence_unavailable", depth)
        line_count = len(doc.text.split("\n"))
        for item in doc.superseded:
            if (not isinstance(item, Superseded)
                    or type(item.line) is not int
                    or not (1 <= item.line <= line_count)
                    or type(item.by) is not tuple
                    or any(not isinstance(rep, Location) for rep in item.by)):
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
            if page.cut:
                return None, self._record_indeterminate(
                    EvidenceState.PARTIAL, "partial_evidence", depth)
            for link in page.links:
                if (not isinstance(link, Link)
                        or not isinstance(link.source, Location)
                        or not isinstance(link.target, Location)
                        or type(link.depth) is not int or link.depth < 1):
                    return None, self._record_indeterminate(
                        EvidenceState.MISSING, "evidence_unavailable", depth)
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

    def _extract_edges(
        self,
        cur: _Node,
        doc: Document,
        links: Tuple[Link, ...],
        depth: int,
    ) -> Tuple[List[Tuple[Span, Location]], List[Location], Set[int], bool, Optional[_Outcome]]:
        """Return (dependencies, replacements, superseded_lines, whole_superseded, error)."""
        dependencies: List[Tuple[Span, Location]] = []
        replacements: List[Location] = []
        superseded_lines: Set[int] = set()
        whole_superseded = False

        # 1. Check Document.superseded entries affecting `cur`.
        for item in doc.superseded:
            item_span = (item.line, item.line)
            if cur.span is None or _spans_overlap(cur.span, item_span):
                superseded_lines.add(item.line)
                if not item.by:
                    # Bare retraction with no replacement target.
                    if depth == 0:
                        return [], [], set(), False, self._fail_invalidated(
                            "target_superseded", depth)
                    return [], [], set(), False, self._fail_invalidated(
                        "support_superseded", depth)
                replacements.extend(item.by)

        # 2. Check incident links (depth 1).
        for link in links:
            if link.depth != 1:
                continue
            role = _classify_link(link, self._policy)
            if role == "replacement":
                matched, malformed = _location_matches_node(link.target, cur)
                if malformed:
                    return [], [], set(), False, self._record_indeterminate(
                        EvidenceState.PARTIAL, "partial_evidence", depth)
                if matched:
                    if link.target.lines is None:
                        whole_superseded = True
                    else:
                        for num in range(link.target.lines[0], link.target.lines[1] + 1):
                            superseded_lines.add(num)
                    replacements.append(link.source)
            elif role == "inverse_replacement":
                matched, malformed = _location_matches_node(link.source, cur)
                if malformed:
                    return [], [], set(), False, self._record_indeterminate(
                        EvidenceState.PARTIAL, "partial_evidence", depth)
                if matched:
                    if link.source.lines is None:
                        whole_superseded = True
                    else:
                        for num in range(link.source.lines[0], link.source.lines[1] + 1):
                            superseded_lines.add(num)
                    replacements.append(link.target)
            elif role == "dependency":
                matched, malformed = _location_matches_node(link.source, cur)
                if malformed:
                    return [], [], set(), False, self._record_indeterminate(
                        EvidenceState.PARTIAL, "partial_evidence", depth)
                if matched:
                    dependencies.append((link.source.lines, link.target))

        dependencies.sort(key=lambda pair: (
            pair[0][0] if pair[0] else 0,
            pair[0][1] if pair[0] else 0,
            _sort_key_location(pair[1]),
        ))
        replacements.sort(key=_sort_key_location)
        return dependencies, replacements, superseded_lines, whole_superseded, None

    def _visit(
        self,
        cur: _Node,
        depth: int,
        active_path: List[_Node],
        *,
        expected_checksum: Optional[str] = None,
        is_accepted_replacement: bool = False,
    ) -> Tuple[Optional[_Outcome], int]:
        # Access boundary check BEFORE any evidence call.
        if not self._scope.allows_note(cur.vault, cur.note, self._authorized_vaults):
            return self._fail_invalidated("out_of_scope", depth), 0

        cache_key = (cur, is_accepted_replacement)
        if cache_key in self._completed_height and expected_checksum is None:
            height = self._completed_height[cache_key]
            if depth + height > self._limits.max_depth:
                return (
                    self._record_indeterminate(
                        EvidenceState.PARTIAL, "depth_limit", self._limits.max_depth + 1),
                    height,
                )
            if depth + height > self.max_depth_reached:
                self.max_depth_reached = depth + height
            return None, height

        key = cur.note_key()
        if key not in self.checked_notes:
            if len(self.checked_notes) >= self._limits.max_nodes:
                return (
                    self._record_indeterminate(EvidenceState.PARTIAL, "node_limit", depth),
                    0,
                )
            self.checked_notes.add(key)
        if depth > self.max_depth_reached:
            self.max_depth_reached = depth

        doc, error = self._read_note_cached(cur.vault, cur.note, depth)
        if error is not None:
            return error, 0

        # Verify line existence if this reference pins a line span.
        if cur.span is not None:
            line_count = len(doc.text.split("\n"))
            if doc.text == "" or cur.span[1] > line_count:
                reason = "target_line_missing" if depth == 0 else "support_changed"
                return self._fail_invalidated(reason, depth), 0

        # Verify checksum pins.
        actual_checksum = doc.location.checksum
        if expected_checksum is not None and actual_checksum != expected_checksum:
            reason = "target_changed" if depth == 0 else "support_changed"
            return self._fail_invalidated(reason, depth), 0
        if (not self._capture_mode and depth >= 1 and self._pins
                and not is_accepted_replacement):
            pinned = self._pins.get(key)
            if pinned is None or pinned != actual_checksum:
                return self._fail_invalidated("support_changed", depth), 0

        links, error = self._read_links_cached(cur.vault, cur.note, depth)
        if error is not None:
            return error, 0

        dependencies, replacements, superseded_lines, whole_superseded, error = (
            self._extract_edges(cur, doc, links, depth))
        if error is not None:
            return error, 0

        had_indeterminate = False
        max_child_height = 0
        active_path.append(cur)
        try:
            # 1. Check replacements/retractions on `cur`.
            if replacements:
                if depth == 0:
                    return self._fail_invalidated("target_superseded", depth), 0
                if self._capture_mode:
                    return self._fail_invalidated("support_superseded", depth), 0

                seen_rep_nodes: Set[_Node] = set()
                accepted_targets: List[Tuple[_Node, str]] = []
                for loc in replacements:
                    rep_node, bad = _location_to_node(loc)
                    if bad is not None or rep_node is None:
                        return self._fail_invalidated("support_superseded", depth), 0
                    matched_acc = next(
                        (acc for acc in self._accepted
                         if _matches_accepted(acc, cur, rep_node)),
                        None,
                    )
                    if matched_acc is None:
                        return self._fail_invalidated("support_superseded", depth), 0
                    if rep_node not in seen_rep_nodes:
                        seen_rep_nodes.add(rep_node)
                        accepted_targets.append((rep_node, matched_acc.replacement.checksum))

                # Validate every accepted replacement itself (scope, checksum,
                # acyclicity, and its own replacements/dependencies).
                for rep_node, rep_checksum in accepted_targets:
                    if any(_nodes_overlap(rep_node, ancestor) for ancestor in active_path):
                        return self._fail_invalidated("support_cyclic", depth + 1), 0
                    if depth + 1 > self._limits.max_depth:
                        had_indeterminate = True
                        self._record_indeterminate(
                            EvidenceState.PARTIAL, "depth_limit", depth + 1)
                        continue
                    outcome, child_h = self._visit(
                        rep_node, depth + 1, active_path,
                        expected_checksum=rep_checksum,
                        is_accepted_replacement=True,
                    )
                    if child_h + 1 > max_child_height:
                        max_child_height = child_h + 1
                    if outcome is not None:
                        if outcome.status is Eligibility.INVALIDATED:
                            return outcome, 0
                        had_indeterminate = True
                        if outcome.reason in ("call_limit", "node_limit"):
                            return outcome, 0

            # 2. Traverse outgoing dependencies that remain live.
            if not whole_superseded:
                seen_deps: Set[_Node] = set()
                for src_span, dep_loc in dependencies:
                    # Skip dependencies belonging exclusively to a superseded line
                    # that was already replaced and verified above.
                    if (src_span is not None and superseded_lines
                            and all(n in superseded_lines
                                    for n in range(src_span[0], src_span[1] + 1))):
                        continue

                    dep_node, bad = _location_to_node(dep_loc)
                    if bad == "non_note":
                        if (dep_loc.repo is not None
                                and self._scope.repositories is not None
                                and dep_loc.repo not in self._scope.repositories):
                            return self._fail_invalidated("out_of_scope", depth + 1), 0
                        had_indeterminate = True
                        self._record_indeterminate(
                            EvidenceState.PARTIAL, "partial_evidence", depth + 1)
                        continue
                    if bad is not None or dep_node is None:
                        had_indeterminate = True
                        self._record_indeterminate(
                            EvidenceState.PARTIAL, "partial_evidence", depth + 1)
                        continue
                    if dep_node in seen_deps:
                        continue
                    seen_deps.add(dep_node)

                    # Detect cycles BEFORE checking depth_limit so a cycle at the
                    # depth boundary is still reported as cyclic_support.
                    if any(_nodes_overlap(dep_node, ancestor) for ancestor in active_path):
                        return self._fail_invalidated("support_cyclic", depth + 1), 0
                    if depth + 1 > self._limits.max_depth:
                        had_indeterminate = True
                        self._record_indeterminate(
                            EvidenceState.PARTIAL, "depth_limit", depth + 1)
                        continue

                    outcome, child_h = self._visit(dep_node, depth + 1, active_path)
                    if child_h + 1 > max_child_height:
                        max_child_height = child_h + 1
                    if outcome is not None:
                        if outcome.status is Eligibility.INVALIDATED:
                            return outcome, 0
                        had_indeterminate = True
                        if outcome.reason in ("call_limit", "node_limit"):
                            return outcome, 0
        finally:
            active_path.pop()

        if not had_indeterminate:
            self._completed_height[cache_key] = max_child_height
        return None, max_child_height

    def run_entry(self, entry: ApprovedEntry, now: Optional[int]) -> EntryResult:
        if entry.revoked:
            return self._result(entry.entry_id, self._fail_invalidated("review_revoked", 0))
        if entry.expires_at is not None:
            if now is None:
                return self._result(
                    entry.entry_id,
                    _Outcome(Eligibility.INDETERMINATE, EvidenceState.MISSING, "missing_clock", 0),
                )
            if now >= entry.expires_at:
                return self._result(entry.entry_id, self._fail_invalidated("review_expired", 0))

        target_node = _node_from_ref(entry.target.as_ref())
        outcome, _ = self._visit(
            target_node, 0, [], expected_checksum=entry.target.checksum)
        if outcome is not None:
            return self._result(entry.entry_id, outcome)
        if self._indeterminate is not None:
            return self._result(entry.entry_id, self._indeterminate)

        # If support_pins were recorded at review time, ensure none disappeared silently.
        if self._pins:
            expected_keys = set(self._pins) - {entry.target.note_key()}
            if not expected_keys <= self.checked_notes:
                return self._result(entry.entry_id, self._fail_invalidated("support_changed", 1))

        return self._result(
            entry.entry_id,
            _Outcome(Eligibility.ELIGIBLE, EvidenceState.COMPLETE, "ok", None),
        )

    def run_capture(self, target: NoteRef) -> SupportCapture:
        target_node = _node_from_ref(target)
        outcome, _ = self._visit(target_node, 0, [])
        final = outcome or self._indeterminate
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
        )
        pins = tuple(
            PinnedNote(vault=vault, note=note, checksum=checksum)
            for (vault, note), checksum in sorted(self.observed_checksums.items())
            if (vault, note) != target_key
        )
        return SupportCapture(
            ok=True,
            status=Eligibility.ELIGIBLE,
            evidence=EvidenceState.COMPLETE,
            reason="ok",
            target=pinned_target,
            support_pins=pins,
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

    Each entry is evaluated independently so stale, cyclic, partial or
    inaccessible support on one entry never blocks unrelated entries.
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

    authorized_vaults, status_error = _resolve_status(evidence, scope)
    if status_error is not None or authorized_vaults is None:
        return CheckReport(
            enabled=True,
            results=tuple(
                EntryResult(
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
                for item in items
            ),
        )

    results = []
    for item in items:
        evaluator = _EntryEvaluator(
            evidence, scope, authorized_vaults, limits, link_policy, entry=item)
        results.append(evaluator.run_entry(item, now))
    return CheckReport(enabled=True, results=tuple(results))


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
) -> SupportCapture:
    """Inspect a note's current scoped support so an operator can review and pin it.

    Read-only. Never approves or releases an entry by itself.
    """
    if not isinstance(target, NoteRef):
        raise ValueError("target must be a NoteRef")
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
        evidence, scope, authorized_vaults, limits, link_policy, capture_mode=True)
    return evaluator.run_capture(target)
