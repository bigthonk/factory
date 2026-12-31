"""Offline synthetic demonstration of transitive briefing invalidation.

Prints minimal per-entry JSON diagnostics only — never note text or paths.
"""
import hashlib
import json
import sys

from integrations.exograph.client.model import (
    Document, Link, Location, Superseded, Unavailable,
)

from . import (
    AcceptedReplacement, ApprovedEntry, InMemoryEvidence, NoteRef, PinnedNote,
    Scope, TraversalLimits, capture_support, check_entries,
)

VAULT = "team/demo"
RESTRICTED_VAULT = "team/restricted"


def _doc(vault: str, note: str, text: str, *, superseded=(), truncated=False) -> Document:
    checksum = "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()
    return Document(
        location=Location(note=note, vault=vault, checksum=checksum),
        text=text,
        truncated=truncated,
        next_lines=(2, 10) if truncated else None,
        cut=False,
        superseded=tuple(superseded),
    )


def _edge(src_vault: str, src_note: str, dst_vault: str, dst_note: str, name: str) -> Link:
    return Link(
        kind="relation",
        source=Location(note=src_note, vault=src_vault),
        target=Location(note=dst_note, vault=dst_vault),
        depth=1,
        name=name,
        actor="agent:demo",
    )


def run_demo() -> dict:
    """Run synthetic verification scenarios and return minimal JSON diagnostics."""
    scope = Scope(vaults=frozenset({VAULT}))

    # Synthetic support graph:
    #   brief/top.md -> notes/parent.md -> notes/grandparent.md
    # Independent entry:
    #   brief/independent.md -> notes/other.md
    top = _doc(VAULT, "brief/top.md", "Reviewed summary citing parent analysis.")
    parent = _doc(VAULT, "notes/parent.md", "Parent analysis citing grandparent measurement.")
    grandparent = _doc(VAULT, "notes/grandparent.md", "Original measurement: 64 units.")
    independent = _doc(VAULT, "brief/independent.md", "Independent brief citing other note.")
    other = _doc(VAULT, "notes/other.md", "Independent measurement: stable.")
    correction = _doc(VAULT, "notes/correction.md", "Corrected measurement: 48 units.")

    base_docs = {
        (VAULT, "brief/top.md"): top,
        (VAULT, "notes/parent.md"): parent,
        (VAULT, "notes/grandparent.md"): grandparent,
        (VAULT, "brief/independent.md"): independent,
        (VAULT, "notes/other.md"): other,
    }
    base_links = {
        (VAULT, "brief/top.md"): (_edge(VAULT, "brief/top.md", VAULT, "notes/parent.md", "cites"),),
        (VAULT, "notes/parent.md"): (
            _edge(VAULT, "notes/parent.md", VAULT, "notes/grandparent.md", "cites"),
        ),
        (VAULT, "notes/grandparent.md"): (),
        (VAULT, "brief/independent.md"): (
            _edge(VAULT, "brief/independent.md", VAULT, "notes/other.md", "cites"),
        ),
        (VAULT, "notes/other.md"): (),
    }

    base_store = InMemoryEvidence(base_docs, base_links)
    cap_top = capture_support(NoteRef(VAULT, "brief/top.md"), base_store, scope)
    cap_ind = capture_support(NoteRef(VAULT, "brief/independent.md"), base_store, scope)
    assert cap_top.ok and cap_ind.ok

    entry_top = ApprovedEntry(
        entry_id="brief-top",
        target=cap_top.target,
        support_pins=cap_top.support_pins,
        support_edges=cap_top.support_edges,
    )
    entry_ind = ApprovedEntry(
        entry_id="brief-independent",
        target=cap_ind.target,
        support_pins=cap_ind.support_pins,
        support_edges=cap_ind.support_edges,
    )

    scenarios = {}

    # 1. Baseline: both entries eligible.
    scenarios["baseline"] = check_entries(
        (entry_top, entry_ind), base_store, scope
    ).summary()

    # 2. Grandparent corrected elsewhere; top note and parent note keep exact checksums.
    corrected_docs = dict(base_docs)
    corrected_docs[(VAULT, "notes/correction.md")] = correction
    corrected_docs[(VAULT, "notes/grandparent.md")] = _doc(
        VAULT,
        "notes/grandparent.md",
        grandparent.text,
        superseded=(Superseded(1, (Location(note="notes/correction.md", vault=VAULT),)),),
    )
    corrected_links = dict(base_links)
    corrected_links[(VAULT, "notes/grandparent.md")] = (
        _edge(VAULT, "notes/correction.md", VAULT, "notes/grandparent.md", "supersedes"),
    )
    corrected_links[(VAULT, "notes/correction.md")] = (
        _edge(VAULT, "notes/correction.md", VAULT, "notes/grandparent.md", "supersedes"),
    )
    corrected_store = InMemoryEvidence(corrected_docs, corrected_links)
    scenarios["grandparent_corrected_elsewhere"] = check_entries(
        (entry_top, entry_ind), corrected_store, scope
    ).summary()

    # 3. Loss of scope: grandparent lives in a vault outside worker scope; independent unaffected.
    restricted_gp = _doc(RESTRICTED_VAULT, "notes/grandparent.md", grandparent.text)
    scoped_docs = dict(base_docs)
    scoped_docs[(RESTRICTED_VAULT, "notes/grandparent.md")] = restricted_gp
    scoped_links = dict(base_links)
    scoped_links[(VAULT, "notes/parent.md")] = (
        _edge(VAULT, "notes/parent.md", RESTRICTED_VAULT, "notes/grandparent.md", "cites"),
    )
    scoped_store = InMemoryEvidence(scoped_docs, scoped_links)
    scenarios["loss_of_scope"] = check_entries(
        (entry_top, entry_ind), scoped_store, scope
    ).summary()

    # 4. Cyclic support vs partial vs missing data (explicitly distinguished).
    cycle_a = _doc(VAULT, "cycle/a.md", "Cycle node A.")
    cycle_b = _doc(VAULT, "cycle/b.md", "Cycle node B.")
    trunc_note = _doc(VAULT, "partial/top.md", "Truncated note.", truncated=True)
    mixed_store = InMemoryEvidence(
        {
            (VAULT, "cycle/a.md"): cycle_a,
            (VAULT, "cycle/b.md"): cycle_b,
            (VAULT, "partial/top.md"): trunc_note,
            (VAULT, "missing/top.md"): Unavailable("http_unavailable", "read"),
            (VAULT, "brief/independent.md"): independent,
            (VAULT, "notes/other.md"): other,
        },
        {
            (VAULT, "cycle/a.md"): (_edge(VAULT, "cycle/a.md", VAULT, "cycle/b.md", "cites"),),
            (VAULT, "cycle/b.md"): (_edge(VAULT, "cycle/b.md", VAULT, "cycle/a.md", "cites"),),
            (VAULT, "brief/independent.md"): base_links[(VAULT, "brief/independent.md")],
        },
    )
    mixed_entries = (
        ApprovedEntry("cyclic", PinnedNote(VAULT, "cycle/a.md", cycle_a.location.checksum)),
        ApprovedEntry("partial", PinnedNote(VAULT, "partial/top.md", trunc_note.location.checksum)),
        ApprovedEntry("missing", PinnedNote(VAULT, "missing/top.md", "sha256:0000")),
        entry_ind,
    )
    scenarios["mixed_failures_and_independent"] = check_entries(
        mixed_entries, mixed_store, scope, limits=TraversalLimits(max_depth=4)
    ).summary()

    # 5. Restoration after operator re-review acknowledging the correction.
    accepted = (
        AcceptedReplacement(
            superseded=NoteRef(VAULT, "notes/grandparent.md"),
            replacement=PinnedNote(
                VAULT, "notes/correction.md", correction.location.checksum
            ),
        ),
    )
    cap_restored = capture_support(
        NoteRef(VAULT, "brief/top.md"),
        corrected_store,
        scope,
        accepted_replacements=accepted,
    )
    assert cap_restored.ok
    reapproved_top = ApprovedEntry(
        entry_id="brief-top",
        target=cap_restored.target,
        support_pins=cap_restored.support_pins,
        support_edges=cap_restored.support_edges,
        accepted_replacements=accepted,
    )
    scenarios["restored_after_review"] = check_entries(
        (reapproved_top, entry_ind), corrected_store, scope
    ).summary()

    return {"scenarios": scenarios}


def main() -> int:
    print(json.dumps(run_demo(), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
