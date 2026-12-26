"""Types, vocabularies and input checks for briefing validity verification.

Objects that hold note paths, vault names, checksums or identities inherit
`Quiet` so `repr()` never exposes them in logs or tracebacks.
"""
import re
import unicodedata
from dataclasses import dataclass, field
from enum import Enum
from typing import FrozenSet, Optional, Tuple

from integrations.exograph.client.model import Quiet, quiet
from integrations.exograph.worker_read.snapshot import note_path as handoff_note_path

MAX_INT = 2**53 - 1
MAX_LINE = 2**31 - 1

# Opaque short label only: excludes `/`, `.`, `:`, `@`, whitespace and bare hex digests
# so paths, vaults, checksums and identities cannot be smuggled through `entry_id`.
ENTRY_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
HEX_DIGEST = re.compile(r"[0-9a-fA-F]{32,64}")
VAULT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}(?:/[A-Za-z0-9][A-Za-z0-9._-]{0,127})*")
IDENTITY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
TOKEN_FIELD = re.compile(r"[^\s]{1,256}")
LINE_ID_FIELD = re.compile(r"[^\s]{1,128}")
WINDOWS_DRIVE = re.compile(r"[A-Za-z]:")
BAD_UNICODE = frozenset({"Cc", "Cf", "Cs", "Co", "Zl", "Zp"})

DEFAULT_DEPENDENCY_NAMES = frozenset({
    "cites", "depends_on", "derived_from", "supported_by", "based_on",
    "evidence", "source", "references", "grounded_in",
})
DEFAULT_DEPENDENCY_KINDS = frozenset({
    "citation", "source", "evidence", "dependency",
})
DEFAULT_REPLACEMENT_NAMES = frozenset({
    "supersedes", "replaces", "retracts", "corrects", "invalidates",
    "contradicts", "revokes", "refutes",
})
DEFAULT_REPLACEMENT_KINDS = frozenset({
    "supersedes", "replaces", "retraction", "retracts", "correction",
    "corrects", "contradicts",
})
DEFAULT_INVERSE_REPLACEMENT_NAMES = frozenset({
    "superseded_by", "replaced_by", "retracted_by", "corrected_by",
    "invalidated_by", "revoked_by",
})


class Eligibility(str, Enum):
    """Outcome of checking one approved briefing entry before release."""

    ELIGIBLE = "eligible"
    INVALIDATED = "invalidated"
    INDETERMINATE = "indeterminate"
    DISABLED = "disabled"


class EvidenceState(str, Enum):
    """Completeness of scoped evidence observed during the check."""

    COMPLETE = "complete"
    PARTIAL = "partial"
    MISSING = "missing"
    SKIPPED = "skipped"


REASONS = frozenset({
    # Positive / off
    "ok",
    "disabled",
    # Confirmed negative results (INVALIDATED)
    "review_revoked",
    "review_expired",
    "out_of_scope",
    "target_changed",
    "target_superseded",
    "target_line_missing",
    "target_inaccessible",
    "support_changed",
    "support_superseded",
    "support_cyclic",
    "support_inaccessible",
    # Missing or incomplete data (INDETERMINATE)
    "missing_clock",
    "authentication_failed",
    "evidence_unavailable",
    "partial_evidence",
    "depth_limit",
    "node_limit",
    "call_limit",
    "traversal_limit",
})

REAPPROVAL_REASONS = {
    "review_revoked": "review_revoked",
    "review_expired": "review_expired",
    "out_of_scope": "scope_boundary_violated",
    "target_changed": "target_checksum_changed",
    "target_superseded": "target_superseded",
    "target_line_missing": "target_line_missing",
    "target_inaccessible": "target_access_lost",
    "support_changed": "support_changed",
    "support_superseded": "support_replaced_or_retracted",
    "support_cyclic": "support_cycle_detected",
    "support_inaccessible": "support_access_lost",
}


def _has_bad_unicode(value: str) -> bool:
    return any(unicodedata.category(ch) in BAD_UNICODE for ch in value)


def valid_entry_id(value) -> bool:
    return (type(value) is str
            and ENTRY_ID.fullmatch(value) is not None
            and HEX_DIGEST.fullmatch(value) is None)


def valid_vault(value) -> bool:
    return (type(value) is str and 1 <= len(value) <= 256
            and VAULT.fullmatch(value) is not None
            and not _has_bad_unicode(value))


def valid_note_path(value) -> bool:
    if (type(value) is not str or not 1 <= len(value) <= 512
            or "\0" in value or "\\" in value or WINDOWS_DRIVE.match(value)
            or _has_bad_unicode(value)):
        return False
    parts = value.split("/")
    return all(part not in ("", ".", "..") and part.strip() == part for part in parts)


def valid_prefix(value) -> bool:
    if type(value) is not str:
        return False
    trimmed = value[:-1] if value.endswith("/") else value
    return valid_note_path(trimmed)


def valid_checksum(value) -> bool:
    return (type(value) is str and TOKEN_FIELD.fullmatch(value) is not None
            and not _has_bad_unicode(value))


def valid_line(value) -> bool:
    return value is None or (type(value) is int and 1 <= value <= MAX_LINE)


def valid_line_range(line, end_line) -> bool:
    if not valid_line(line) or not valid_line(end_line):
        return False
    if end_line is not None and (line is None or end_line < line):
        return False
    return True


def valid_line_id(value) -> bool:
    return value is None or (
        type(value) is str and LINE_ID_FIELD.fullmatch(value) is not None
        and not _has_bad_unicode(value))


def valid_identity(value) -> bool:
    return (type(value) is str and IDENTITY.fullmatch(value) is not None
            and not _has_bad_unicode(value))


def valid_seconds(value) -> bool:
    return type(value) is int and 0 <= value <= MAX_INT


def _valid_word_set(values) -> bool:
    return (type(values) is frozenset
            and all(type(v) is str and v == v.strip().lower() and bool(v)
                    and len(v) <= 64 and not _has_bad_unicode(v) for v in values))


@quiet
class NoteRef(Quiet):
    """Scoped reference to a note, a line/span, or a line_id inside it."""

    vault: str
    note: str
    line: Optional[int] = None
    line_id: Optional[str] = None
    end_line: Optional[int] = None

    def __post_init__(self):
        if (not valid_vault(self.vault) or not valid_note_path(self.note)
                or not valid_line_range(self.line, self.end_line)
                or not valid_line_id(self.line_id)):
            raise ValueError("invalid note reference")

    def note_key(self) -> Tuple[str, str]:
        return (self.vault, self.note)

    def span(self) -> Optional[Tuple[int, int]]:
        if self.line is None:
            return None
        return (self.line, self.end_line if self.end_line is not None else self.line)


@quiet
class PinnedNote(Quiet):
    """A note reference pinned to an observed content checksum."""

    vault: str
    note: str
    checksum: str
    line: Optional[int] = None
    line_id: Optional[str] = None
    end_line: Optional[int] = None

    def __post_init__(self):
        if (not valid_vault(self.vault) or not valid_note_path(self.note)
                or not valid_checksum(self.checksum)
                or not valid_line_range(self.line, self.end_line)
                or not valid_line_id(self.line_id)):
            raise ValueError("invalid pinned note")

    def as_ref(self) -> NoteRef:
        return NoteRef(self.vault, self.note, self.line, self.line_id, self.end_line)

    def note_key(self) -> Tuple[str, str]:
        return (self.vault, self.note)


@quiet
class SupportEdge(Quiet):
    """One reviewed dependency or replacement edge, preserving endpoint line scopes."""

    source: NoteRef
    target: NoteRef
    kind: str = "dependency"

    def __post_init__(self):
        if (not isinstance(self.source, NoteRef)
                or not isinstance(self.target, NoteRef)
                or type(self.kind) is not str
                or self.kind not in ("dependency", "replacement")):
            raise ValueError("invalid support edge")


@quiet
class AcceptedReplacement(Quiet):
    """Operator acknowledgement that one superseded support ref is covered by a
    specific reviewed replacement note (which will still be checked and traversed)."""

    superseded: NoteRef
    replacement: PinnedNote

    def __post_init__(self):
        if (not isinstance(self.superseded, NoteRef)
                or not isinstance(self.replacement, PinnedNote)):
            raise ValueError("invalid accepted replacement")
        sup_span = self.superseded.span()
        rep_span = self.replacement.as_ref().span()
        if (self.superseded.note_key() == self.replacement.note_key()
                and ((sup_span is None and self.superseded.line_id is None)
                     or (rep_span is None and self.replacement.line_id is None)
                     or (sup_span is not None and rep_span is not None
                         and sup_span[0] <= rep_span[1] and rep_span[0] <= sup_span[1])
                     or (self.superseded.line_id is not None
                         and self.replacement.line_id == self.superseded.line_id))):
            raise ValueError("replacement cannot point to the same note scope")


@quiet
class ApprovedEntry(Quiet):
    """One operator-reviewed briefing entry to validate before release.

    `support_pins=None` means support notes were not pinned at review time;
    `support_pins=()` pins an explicitly empty support set. `support_edges=None`
    means dependency edges were not pinned; `support_edges=()` pins zero edges.
    """

    entry_id: str
    target: PinnedNote
    expires_at: Optional[int] = None
    revoked: bool = False
    support_pins: Optional[Tuple[PinnedNote, ...]] = None
    support_edges: Optional[Tuple[SupportEdge, ...]] = None
    accepted_replacements: Tuple[AcceptedReplacement, ...] = ()

    def __post_init__(self):
        if (not valid_entry_id(self.entry_id)
                or not isinstance(self.target, PinnedNote)
                or (self.expires_at is not None and not valid_seconds(self.expires_at))
                or type(self.revoked) is not bool
                or (self.support_pins is not None
                    and (type(self.support_pins) is not tuple
                         or any(not isinstance(pin, PinnedNote) for pin in self.support_pins)))
                or (self.support_edges is not None
                    and (type(self.support_edges) is not tuple
                         or any(not isinstance(edge, SupportEdge) for edge in self.support_edges)))
                or type(self.accepted_replacements) is not tuple
                or any(not isinstance(acc, AcceptedReplacement)
                       for acc in self.accepted_replacements)):
            raise ValueError("invalid approved entry")

        seen_pins = {}
        for pin in (self.support_pins or ()):
            key = pin.note_key()
            if key == self.target.note_key() and pin.checksum != self.target.checksum:
                raise ValueError("support pin conflicts with target checksum")
            if key in seen_pins and seen_pins[key] != pin.checksum:
                raise ValueError("conflicting support pins for the same note")
            seen_pins[key] = pin.checksum

        seen_repl = {}
        seen_rep_checksum = {}
        seen_exact = set()
        for acc in self.accepted_replacements:
            rep_key = acc.replacement.note_key()
            if rep_key in seen_pins and seen_pins[rep_key] != acc.replacement.checksum:
                raise ValueError("accepted replacement conflicts with support pin")
            if rep_key == self.target.note_key() and acc.replacement.checksum != self.target.checksum:
                raise ValueError("accepted replacement conflicts with target checksum")
            if rep_key in seen_rep_checksum and seen_rep_checksum[rep_key] != acc.replacement.checksum:
                raise ValueError("conflicting checksums for the same replacement note")
            seen_rep_checksum[rep_key] = acc.replacement.checksum
            exact = (acc.superseded, acc.replacement.as_ref())
            if exact in seen_exact:
                raise ValueError("duplicate accepted replacement")
            seen_exact.add(exact)
            key = (acc.superseded, rep_key)
            if key in seen_repl and seen_repl[key] != acc.replacement.checksum:
                raise ValueError("conflicting accepted replacement checksums")
            seen_repl[key] = acc.replacement.checksum


@quiet
class Scope(Quiet):
    """Caller-owned access boundary enforced before every note read."""

    vaults: FrozenSet[str]
    note_prefixes: Optional[Tuple[str, ...]] = None
    identity: Optional[str] = None
    repositories: Optional[FrozenSet[str]] = None

    def __post_init__(self):
        if (type(self.vaults) is not frozenset
                or any(not valid_vault(v) for v in self.vaults)):
            raise ValueError("vaults must be a frozenset of valid vault names")
        if self.note_prefixes is not None:
            if (type(self.note_prefixes) is not tuple
                    or not self.note_prefixes
                    or any(not valid_prefix(p) for p in self.note_prefixes)):
                raise ValueError("note_prefixes must be a nonempty tuple of relative prefixes")
        if self.identity is not None and not valid_identity(self.identity):
            raise ValueError("invalid scope identity")
        if self.repositories is not None:
            if (type(self.repositories) is not frozenset
                    or any(not valid_vault(r) for r in self.repositories)):
                raise ValueError("repositories must be a frozenset of repository slugs")

    def allows_note(self, vault: str, note: str,
                    authorized_vaults: Optional[FrozenSet[str]] = None) -> bool:
        allowed = self.vaults if authorized_vaults is None else authorized_vaults
        if vault not in allowed or not valid_note_path(note):
            return False
        if self.note_prefixes is None:
            return True
        for prefix in self.note_prefixes:
            clean = prefix[:-1] if prefix.endswith("/") else prefix
            if note == clean or note.startswith(clean + "/"):
                return True
        return False


@dataclass(frozen=True)
class TraversalLimits:
    """Per-entry bounds for dependency and replacement traversal."""

    max_depth: int = 8
    max_nodes: int = 64
    max_calls: int = 128
    max_link_pages: int = 8
    page_limit: int = 50
    max_note_chars: int = 262_144
    max_edge_visits: int = 512

    def __post_init__(self):
        checks = (
            (self.max_depth, 0, 64),
            (self.max_nodes, 1, 1024),
            (self.max_calls, 1, 4096),
            (self.max_link_pages, 1, 100),
            (self.page_limit, 1, 500),
            (self.max_note_chars, 1, 16 * 1024 * 1024),
            (self.max_edge_visits, 1, 16_384),
        )
        for value, low, high in checks:
            if type(value) is not int or not (low <= value <= high):
                raise ValueError("invalid traversal limit")


@dataclass(frozen=True)
class LinkPolicy:
    """Explicit classification of Exograph link kinds and relation names."""

    dependency_names: FrozenSet[str] = DEFAULT_DEPENDENCY_NAMES
    dependency_kinds: FrozenSet[str] = DEFAULT_DEPENDENCY_KINDS
    replacement_names: FrozenSet[str] = DEFAULT_REPLACEMENT_NAMES
    replacement_kinds: FrozenSet[str] = DEFAULT_REPLACEMENT_KINDS
    inverse_replacement_names: FrozenSet[str] = DEFAULT_INVERSE_REPLACEMENT_NAMES

    def __post_init__(self):
        sets = (
            self.dependency_names, self.dependency_kinds,
            self.replacement_names, self.replacement_kinds,
            self.inverse_replacement_names,
        )
        if not all(_valid_word_set(item) for item in sets):
            raise ValueError("link policy sets must be frozensets of lowercase words")
        if (self.dependency_names & self.replacement_names
                or self.dependency_names & self.inverse_replacement_names
                or self.replacement_names & self.inverse_replacement_names
                or self.dependency_kinds & self.replacement_kinds):
            raise ValueError("link policy categories must be disjoint")


@dataclass(frozen=True)
class EntryResult:
    """Minimal per-entry eligibility verdict. Contains no note text or paths."""

    entry_id: str
    eligible: bool
    status: Eligibility
    evidence: EvidenceState
    reason: str
    reapproval_required: bool
    reapproval_reason: Optional[str]
    checked_nodes: int
    max_depth_reached: int
    failure_depth: Optional[int]
    calls_used: int
    permissions: Tuple = field(default=(), init=False)

    def __post_init__(self):
        if (not valid_entry_id(self.entry_id)
                or type(self.eligible) is not bool
                or type(self.status) is not Eligibility
                or type(self.evidence) is not EvidenceState
                or self.reason not in REASONS
                or type(self.reapproval_required) is not bool
                or (self.reapproval_reason is not None
                    and self.reapproval_reason not in REAPPROVAL_REASONS.values())
                or any(type(v) is not int or v < 0
                       for v in (self.checked_nodes, self.max_depth_reached, self.calls_used))
                or (self.failure_depth is not None
                    and (type(self.failure_depth) is not int or self.failure_depth < 0))):
            raise ValueError("invalid entry result")
        if self.eligible != (self.status is Eligibility.ELIGIBLE):
            raise ValueError("eligible must match status == ELIGIBLE")
        if self.reapproval_required != (self.status is Eligibility.INVALIDATED):
            raise ValueError("reapproval_required must match status == INVALIDATED")
        if self.reapproval_required and self.reapproval_reason is None:
            raise ValueError("invalidated entry must include a reapproval_reason")
        if not self.reapproval_required and self.reapproval_reason is not None:
            raise ValueError("non-invalidated entry cannot include a reapproval_reason")

    def diagnostic(self) -> dict:
        """Minimal JSON-safe diagnostic record without note text or paths."""
        return {
            "entry_id": self.entry_id,
            "eligible": self.eligible,
            "status": self.status.value,
            "evidence": self.evidence.value,
            "reason": self.reason,
            "reapproval_required": self.reapproval_required,
            "reapproval_reason": self.reapproval_reason,
            "checked_nodes": self.checked_nodes,
            "max_depth_reached": self.max_depth_reached,
            "failure_depth": self.failure_depth,
            "calls_used": self.calls_used,
        }


@dataclass(frozen=True)
class CheckReport:
    """Per-entry validity report for a batch of approved briefing entries."""

    enabled: bool
    results: Tuple[EntryResult, ...]

    @property
    def eligible_ids(self) -> Tuple[str, ...]:
        return tuple(r.entry_id for r in self.results if r.eligible)

    @property
    def withheld_ids(self) -> Tuple[str, ...]:
        return tuple(r.entry_id for r in self.results if not r.eligible)

    def by_id(self, entry_id: str) -> EntryResult:
        for item in self.results:
            if item.entry_id == entry_id:
                return item
        raise KeyError(entry_id)

    def summary(self) -> dict:
        """Minimal JSON-safe summary without note text or paths."""
        return {
            "enabled": self.enabled,
            "total": len(self.results),
            "eligible": sum(r.status is Eligibility.ELIGIBLE for r in self.results),
            "invalidated": sum(r.status is Eligibility.INVALIDATED for r in self.results),
            "indeterminate": sum(r.status is Eligibility.INDETERMINATE for r in self.results),
            "disabled": sum(r.status is Eligibility.DISABLED for r in self.results),
            "entries": [r.diagnostic() for r in self.results],
        }


@quiet
class SupportCapture(Quiet):
    """Read-only snapshot of a note's current scoped support for operator review."""

    ok: bool
    status: Eligibility
    evidence: EvidenceState
    reason: str
    target: Optional[PinnedNote] = None
    support_pins: Tuple[PinnedNote, ...] = ()
    support_edges: Tuple[SupportEdge, ...] = ()
    checked_nodes: int = 0
    max_depth_reached: int = 0
    failure_depth: Optional[int] = None
    calls_used: int = 0


def entry_from_assignment_review(
    entry_id: str,
    review,
    *,
    note_line: Optional[int] = None,
    line_id: Optional[str] = None,
    support_pins: Optional[Tuple[PinnedNote, ...]] = None,
    support_edges: Optional[Tuple[SupportEdge, ...]] = None,
    accepted_replacements: Tuple[AcceptedReplacement, ...] = (),
) -> ApprovedEntry:
    """Adapt a `workers.assignment_evidence.Review` into an `ApprovedEntry`.

    `review.line` names the repository anchor line, not the Exograph note line,
    so the briefing target defaults to the whole handoff note unless `note_line`
    is supplied explicitly.
    """
    required = ("repository", "vault", "checksum", "expires_at", "revoked")
    if any(not hasattr(review, name) for name in required):
        raise ValueError("expected an assignment_evidence Review")
    note = handoff_note_path(review.repository)
    target = PinnedNote(
        vault=review.vault,
        note=note,
        checksum=review.checksum,
        line=note_line,
        line_id=line_id,
    )
    return ApprovedEntry(
        entry_id=entry_id,
        target=target,
        expires_at=review.expires_at,
        revoked=review.revoked,
        support_pins=support_pins,
        support_edges=support_edges,
        accepted_replacements=accepted_replacements,
    )
