"""Offline unit, integration, loopback and CLI tests for brief_validity."""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace

from integrations.exograph.brief_validity import (
    AcceptedReplacement,
    ApprovedEntry,
    Eligibility,
    EvidenceState,
    HostedClientEvidence,
    InMemoryEvidence,
    LinkPolicy,
    NoteRef,
    PinnedNote,
    Scope,
    TraversalLimits,
    capture_support,
    check_entries,
    check_entry,
    entry_from_assignment_review,
)
from integrations.exograph.brief_validity.__main__ import run_demo
from integrations.exograph.client.fixture_server import VAULT as FIXTURE_VAULT, FixtureServer, failure
from integrations.exograph.client.hosted import ClientConfig, HostedClient
from integrations.exograph.client.model import (
    AuthenticationError,
    Denied,
    Document,
    Link,
    LinkPage,
    Location,
    NotFound,
    Status,
    Superseded,
    Unavailable,
)
from workers.assignment_evidence import prepare as prepare_assignment
from workers.assignment_evidence.demo import (
    CATALOG as ASSIGN_CATALOG,
    DOCUMENT as ASSIGN_DOC,
    NOW as ASSIGN_NOW,
    QUERY as ASSIGN_QUERY,
    REVIEW as ASSIGN_REVIEW,
    assignment as make_assignment,
)

VAULT = "team/sample"
OTHER_VAULT = "team/restricted"
TEXT_CANARY = "CANARY-PRIVATE-NOTE-BODY-DO-NOT-LEAK"
ERR_CANARY = "CANARY-SECRET-SERVER-EXCEPTION-TEXT"


def make_doc(vault: str, note: str, text: str, *, superseded=(), truncated=False,
             cut=False, next_lines=None, checksum=None, lines=None) -> Document:
    digest = checksum if checksum is not None else (
        "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()
    )
    return Document(
        location=Location(note=note, vault=vault, checksum=digest, lines=lines),
        text=text,
        truncated=truncated,
        next_lines=next_lines,
        cut=cut,
        superseded=tuple(superseded),
    )


def make_link(src_vault: str, src_note: str, dst_vault: str, dst_note: str,
              name: str, *, kind: str = "relation", src_lines=None, dst_lines=None,
              src_line_id=None, dst_line_id=None, depth: int = 1) -> Link:
    return Link(
        kind=kind,
        source=Location(note=src_note, vault=src_vault, lines=src_lines, line_id=src_line_id),
        target=Location(note=dst_note, vault=dst_vault, lines=dst_lines, line_id=dst_line_id),
        depth=depth,
        name=name,
        actor="agent:synthetic",
    )


def make_status(vaults, *, identity="agent:worker-a", trust="credential") -> Status:
    return Status(
        version="0.2.0-synthetic",
        role="reader",
        chain=(identity,),
        identity_trust=trust,
        vaults=tuple(vaults),
        write_vaults=(),
        repos=0,
        repos_behind=0,
        max_lag_seconds=0,
        notes=1,
        note_lines=1,
    )


class TrackingEvidence(InMemoryEvidence):
    """Records every `(op, vault, note)` call so tests can prove access boundaries."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.calls = []

    def read_note(self, vault: str, note: str) -> Document:
        self.calls.append(("read", vault, note))
        return super().read_note(vault, note)

    def read_links(self, vault: str, note: str, *, limit: int,
                   cursor=None) -> LinkPage:
        self.calls.append(("links", vault, note))
        return super().read_links(vault, note, limit=limit, cursor=cursor)


class CoreInvalidationTests(unittest.TestCase):
    def setUp(self):
        self.scope = Scope(vaults=frozenset({VAULT}))
        self.top = make_doc(VAULT, "briefs/top.md", f"Top summary. {TEXT_CANARY}")
        self.parent = make_doc(VAULT, "notes/parent.md", f"Parent analysis. {TEXT_CANARY}")
        self.grandparent = make_doc(VAULT, "notes/grandparent.md", f"Measurement 64. {TEXT_CANARY}")
        self.ind = make_doc(VAULT, "briefs/ind.md", "Independent summary.")
        self.other = make_doc(VAULT, "notes/other.md", "Independent source.")
        self.correction = make_doc(VAULT, "notes/correction.md", "Corrected measurement 48.")

        self.docs = {
            (VAULT, "briefs/top.md"): self.top,
            (VAULT, "notes/parent.md"): self.parent,
            (VAULT, "notes/grandparent.md"): self.grandparent,
            (VAULT, "briefs/ind.md"): self.ind,
            (VAULT, "notes/other.md"): self.other,
        }
        self.links = {
            (VAULT, "briefs/top.md"): (
                make_link(VAULT, "briefs/top.md", VAULT, "notes/parent.md", "cites"),
            ),
            (VAULT, "notes/parent.md"): (
                make_link(VAULT, "notes/parent.md", VAULT, "notes/grandparent.md", "depends_on"),
            ),
            (VAULT, "notes/grandparent.md"): (),
            (VAULT, "briefs/ind.md"): (
                make_link(VAULT, "briefs/ind.md", VAULT, "notes/other.md", "cites"),
            ),
            (VAULT, "notes/other.md"): (),
        }
        self.store = TrackingEvidence(self.docs, self.links)
        cap_top = capture_support(NoteRef(VAULT, "briefs/top.md"), self.store, self.scope)
        cap_ind = capture_support(NoteRef(VAULT, "briefs/ind.md"), self.store, self.scope)
        self.assertTrue(cap_top.ok)
        self.assertTrue(cap_ind.ok)
        self.entry_top_pinned = ApprovedEntry(
            "brief-top", cap_top.target, support_pins=cap_top.support_pins,
        )
        self.entry_top_unpinned = ApprovedEntry("brief-top-unpinned", cap_top.target)
        self.entry_ind = ApprovedEntry(
            "brief-ind", cap_ind.target, support_pins=cap_ind.support_pins,
        )

    def test_baseline_eligible(self):
        report = check_entries((self.entry_top_pinned, self.entry_ind), self.store, self.scope)
        self.assertEqual(report.eligible_ids, ("brief-top", "brief-ind"))
        self.assertEqual(report.withheld_ids, ())
        top_res = report.by_id("brief-top")
        self.assertTrue(top_res.eligible)
        self.assertIs(top_res.status, Eligibility.ELIGIBLE)
        self.assertIs(top_res.evidence, EvidenceState.COMPLETE)
        self.assertEqual(top_res.reason, "ok")
        self.assertFalse(top_res.reapproval_required)
        self.assertIsNone(top_res.reapproval_reason)
        self.assertEqual(top_res.checked_nodes, 3)
        self.assertEqual(top_res.max_depth_reached, 2)
        self.assertIsNone(top_res.failure_depth)
        self.assertEqual(top_res.permissions, ())

    def test_grandparent_corrected_elsewhere_withholds_unchanged_top_note(self):
        # Top note, parent note, AND grandparent file checksum all stay identical;
        # a separate note retracts/corrects the grandparent via an incoming link.
        docs = dict(self.docs)
        docs[(VAULT, "notes/correction.md")] = self.correction
        for relation in ("supersedes", "replaces", "retracts", "corrects", "contradicts"):
            with self.subTest(relation=relation):
                links = dict(self.links)
                links[(VAULT, "notes/grandparent.md")] = (
                    make_link(VAULT, "notes/correction.md", VAULT, "notes/grandparent.md", relation),
                )
                store = InMemoryEvidence(docs, links)
                report = check_entries(
                    (self.entry_top_pinned, self.entry_top_unpinned, self.entry_ind),
                    store, self.scope,
                )
                self.assertEqual(report.eligible_ids, ("brief-ind",))
                for eid in ("brief-top", "brief-top-unpinned"):
                    res = report.by_id(eid)
                    self.assertFalse(res.eligible)
                    self.assertIs(res.status, Eligibility.INVALIDATED)
                    self.assertIs(res.evidence, EvidenceState.COMPLETE)
                    self.assertEqual(res.reason, "support_superseded")
                    self.assertTrue(res.reapproval_required)
                    self.assertEqual(res.reapproval_reason, "support_replaced_or_retracted")
                    self.assertEqual(res.failure_depth, 2)

    def test_grandparent_superseded_in_document_metadata_and_inverse_link(self):
        # Via Document.superseded (even with no incoming replacement link).
        docs = dict(self.docs)
        docs[(VAULT, "notes/correction.md")] = self.correction
        docs[(VAULT, "notes/grandparent.md")] = replace(
            self.grandparent,
            superseded=(Superseded(1, (Location(note="notes/correction.md", vault=VAULT),)),),
        )
        res = check_entry(self.entry_top_unpinned, InMemoryEvidence(docs, self.links), self.scope)
        self.assertIs(res.status, Eligibility.INVALIDATED)
        self.assertEqual(res.reason, "support_superseded")
        self.assertEqual(res.failure_depth, 2)

        # Via outgoing inverse link (grandparent --superseded_by--> correction).
        links = dict(self.links)
        links[(VAULT, "notes/grandparent.md")] = (
            make_link(VAULT, "notes/grandparent.md", VAULT, "notes/correction.md", "superseded_by"),
        )
        res_inv = check_entry(
            self.entry_top_unpinned, InMemoryEvidence(self.docs, links), self.scope
        )
        self.assertIs(res_inv.status, Eligibility.INVALIDATED)
        self.assertEqual(res_inv.reason, "support_superseded")
        self.assertEqual(res_inv.failure_depth, 2)

    def test_grandparent_in_place_edit_detected_with_support_pins(self):
        docs = dict(self.docs)
        docs[(VAULT, "notes/grandparent.md")] = make_doc(
            VAULT, "notes/grandparent.md", "Edited measurement: 32.",
        )
        store = InMemoryEvidence(docs, self.links)
        res = check_entry(self.entry_top_pinned, store, self.scope)
        self.assertIs(res.status, Eligibility.INVALIDATED)
        self.assertEqual(res.reason, "support_changed")
        self.assertEqual(res.reapproval_reason, "support_changed")
        self.assertEqual(res.failure_depth, 2)

    def test_support_graph_addition_and_removal_detected_with_pins(self):
        # New unpinned dependency added to parent.
        extra = make_doc(VAULT, "notes/extra.md", "Extra note.")
        docs = dict(self.docs)
        docs[(VAULT, "notes/extra.md")] = extra
        links = dict(self.links)
        links[(VAULT, "notes/parent.md")] = (
            make_link(VAULT, "notes/parent.md", VAULT, "notes/grandparent.md", "depends_on"),
            make_link(VAULT, "notes/parent.md", VAULT, "notes/extra.md", "cites"),
        )
        res_add = check_entry(self.entry_top_pinned, InMemoryEvidence(docs, links), self.scope)
        self.assertIs(res_add.status, Eligibility.INVALIDATED)
        self.assertEqual(res_add.reason, "support_changed")

        # Pinned grandparent link silently removed while parent checksum kept same.
        links_drop = dict(self.links)
        links_drop[(VAULT, "notes/parent.md")] = ()
        res_drop = check_entry(
            self.entry_top_pinned, InMemoryEvidence(self.docs, links_drop), self.scope
        )
        self.assertIs(res_drop.status, Eligibility.INVALIDATED)
        self.assertEqual(res_drop.reason, "support_changed")

    def test_independent_evidence_and_non_dependency_relations_stay_eligible(self):
        # An unrelated note and a loose `relates_to` note are retracted; top stays eligible.
        loose = make_doc(
            VAULT, "notes/loose.md", "Loose note.",
            superseded=(Superseded(1, ()),),
        )
        docs = dict(self.docs)
        docs[(VAULT, "notes/loose.md")] = loose
        links = dict(self.links)
        links[(VAULT, "briefs/top.md")] = self.links[(VAULT, "briefs/top.md")] + (
            make_link(VAULT, "briefs/top.md", VAULT, "notes/loose.md", "relates_to"),
        )
        res = check_entry(self.entry_top_pinned, InMemoryEvidence(docs, links), self.scope)
        self.assertTrue(res.eligible)

    def test_target_changed_superseded_missing_line_expired_revoked(self):
        # Target checksum changed.
        docs = dict(self.docs)
        docs[(VAULT, "briefs/top.md")] = make_doc(VAULT, "briefs/top.md", "Modified top.")
        res = check_entry(self.entry_top_pinned, InMemoryEvidence(docs, self.links), self.scope)
        self.assertEqual((res.status, res.reason, res.failure_depth),
                         (Eligibility.INVALIDATED, "target_changed", 0))

        # Target superseded directly (cannot be bypassed by accepted_replacements).
        docs_sup = dict(self.docs)
        docs_sup[(VAULT, "notes/correction.md")] = self.correction
        docs_sup[(VAULT, "briefs/top.md")] = replace(
            self.top,
            superseded=(Superseded(1, (Location(note="notes/correction.md", vault=VAULT),)),),
        )
        entry_attempt = ApprovedEntry(
            "brief-top-attempt",
            self.entry_top_pinned.target,
            accepted_replacements=(
                AcceptedReplacement(
                    NoteRef(VAULT, "briefs/top.md"),
                    PinnedNote(VAULT, "notes/correction.md", self.correction.location.checksum),
                ),
            ),
        )
        res_sup = check_entry(entry_attempt, InMemoryEvidence(docs_sup, self.links), self.scope)
        self.assertEqual((res_sup.status, res_sup.reason, res_sup.failure_depth),
                         (Eligibility.INVALIDATED, "target_superseded", 0))

        # Target line missing.
        entry_line = ApprovedEntry(
            "brief-line",
            PinnedNote(VAULT, "briefs/top.md", self.top.location.checksum, line=5),
        )
        res_line = check_entry(entry_line, self.store, self.scope)
        self.assertEqual((res_line.status, res_line.reason, res_line.failure_depth),
                         (Eligibility.INVALIDATED, "target_line_missing", 0))

        # Expiry (exclusive boundary) and missing clock.
        entry_exp = ApprovedEntry(
            "brief-exp", self.entry_top_pinned.target, expires_at=100,
        )
        self.assertTrue(check_entry(entry_exp, self.store, self.scope, now=99).eligible)
        res_exp = check_entry(entry_exp, self.store, self.scope, now=100)
        self.assertEqual((res_exp.status, res_exp.reason, res_exp.reapproval_reason),
                         (Eligibility.INVALIDATED, "review_expired", "review_expired"))
        res_no_clock = check_entry(entry_exp, self.store, self.scope, now=None)
        self.assertEqual((res_no_clock.status, res_no_clock.evidence, res_no_clock.reason),
                         (Eligibility.INDETERMINATE, EvidenceState.MISSING, "missing_clock"))
        self.assertFalse(res_no_clock.reapproval_required)

        # Revoked.
        entry_rev = ApprovedEntry("brief-rev", self.entry_top_pinned.target, revoked=True)
        res_rev = check_entry(entry_rev, self.store, self.scope, now=50)
        self.assertEqual((res_rev.status, res_rev.reason), (Eligibility.INVALIDATED, "review_revoked"))

    def test_line_scoped_entries_isolate_unrelated_superseded_line(self):
        multi = make_doc(
            VAULT,
            "briefs/multi.md",
            "# Header\nLine two is current.\nLine three is retracted.",
            superseded=(Superseded(3, (Location(note="notes/correction.md", vault=VAULT),)),),
        )
        store = InMemoryEvidence({(VAULT, "briefs/multi.md"): multi})
        e_line2 = ApprovedEntry("line-2", PinnedNote(VAULT, "briefs/multi.md", multi.location.checksum, line=2))
        e_line3 = ApprovedEntry("line-3", PinnedNote(VAULT, "briefs/multi.md", multi.location.checksum, line=3))
        e_whole = ApprovedEntry("whole", PinnedNote(VAULT, "briefs/multi.md", multi.location.checksum))
        report = check_entries((e_line2, e_line3, e_whole), store, self.scope)
        self.assertEqual(report.eligible_ids, ("line-2",))
        self.assertEqual(report.by_id("line-3").reason, "target_superseded")
        self.assertEqual(report.by_id("whole").reason, "target_superseded")

    def test_restoration_after_review_updated_chain_and_accepted_replacement(self):
        # Set up grandparent corrected by notes/correction.md.
        docs = dict(self.docs)
        docs[(VAULT, "notes/correction.md")] = self.correction
        docs[(VAULT, "notes/grandparent.md")] = replace(
            self.grandparent,
            superseded=(Superseded(1, (Location(note="notes/correction.md", vault=VAULT),)),),
        )
        links = dict(self.links)
        links[(VAULT, "notes/grandparent.md")] = (
            make_link(VAULT, "notes/correction.md", VAULT, "notes/grandparent.md", "supersedes"),
        )
        # Note: correction has an outgoing supersedes link back to grandparent;
        # this must NOT be mistaken for a dependency cycle.
        links[(VAULT, "notes/correction.md")] = (
            make_link(VAULT, "notes/correction.md", VAULT, "notes/grandparent.md", "supersedes"),
        )
        corrected_store = InMemoryEvidence(docs, links)

        # Still withheld under original approval.
        self.assertEqual(
            check_entry(self.entry_top_pinned, corrected_store, self.scope).reason,
            "support_superseded",
        )

        # Path A: Re-approve unchanged top note acknowledging correction@checksum.
        reapproved = ApprovedEntry(
            "brief-top",
            self.entry_top_pinned.target,
            support_pins=self.entry_top_pinned.support_pins,
            accepted_replacements=(
                AcceptedReplacement(
                    superseded=NoteRef(VAULT, "notes/grandparent.md"),
                    replacement=PinnedNote(
                        VAULT, "notes/correction.md", self.correction.location.checksum,
                    ),
                ),
            ),
        )
        restored = check_entry(reapproved, corrected_store, self.scope)
        self.assertTrue(restored.eligible)
        self.assertEqual(restored.checked_nodes, 4)
        self.assertEqual(restored.max_depth_reached, 3)

        # If the accepted replacement itself is later edited -> withheld again!
        docs_edited = dict(docs)
        docs_edited[(VAULT, "notes/correction.md")] = make_doc(
            VAULT, "notes/correction.md", "Correction edited again.",
        )
        res_edit = check_entry(reapproved, InMemoryEvidence(docs_edited, links), self.scope)
        self.assertEqual((res_edit.status, res_edit.reason, res_edit.failure_depth),
                         (Eligibility.INVALIDATED, "support_changed", 3))

        # If a newer note supersedes the accepted replacement -> withheld again!
        corr2 = make_doc(VAULT, "notes/correction-2.md", "Second correction.")
        docs_sup2 = dict(docs)
        docs_sup2[(VAULT, "notes/correction-2.md")] = corr2
        links_sup2 = dict(links)
        links_sup2[(VAULT, "notes/correction.md")] = links[(VAULT, "notes/correction.md")] + (
            make_link(VAULT, "notes/correction-2.md", VAULT, "notes/correction.md", "supersedes"),
        )
        res_sup2 = check_entry(reapproved, InMemoryEvidence(docs_sup2, links_sup2), self.scope)
        self.assertEqual((res_sup2.status, res_sup2.reason, res_sup2.failure_depth),
                         (Eligibility.INVALIDATED, "support_superseded", 3))

        # If a second unreviewed replacement also targets grandparent -> withheld!
        links_two = dict(links)
        links_two[(VAULT, "notes/grandparent.md")] = links[(VAULT, "notes/grandparent.md")] + (
            make_link(VAULT, "notes/correction-2.md", VAULT, "notes/grandparent.md", "corrects"),
        )
        res_two = check_entry(reapproved, InMemoryEvidence(docs_sup2, links_two), self.scope)
        self.assertEqual((res_two.status, res_two.reason),
                         (Eligibility.INVALIDATED, "support_superseded"))

        # Bare retraction (empty `by=()`) cannot be bypassed by AcceptedReplacement.
        docs_bare = dict(self.docs)
        docs_bare[(VAULT, "notes/grandparent.md")] = replace(
            self.grandparent, superseded=(Superseded(1, ()),),
        )
        res_bare = check_entry(reapproved, InMemoryEvidence(docs_bare, self.links), self.scope)
        self.assertEqual((res_bare.status, res_bare.reason),
                         (Eligibility.INVALIDATED, "support_superseded"))

        # Path B: Parent updated to cite correction directly + fresh review.
        parent_v2 = make_doc(VAULT, "notes/parent.md", "Parent updated for correction.")
        docs_v2 = dict(self.docs)
        docs_v2[(VAULT, "notes/parent.md")] = parent_v2
        docs_v2[(VAULT, "notes/correction.md")] = self.correction
        links_v2 = dict(self.links)
        links_v2[(VAULT, "notes/parent.md")] = (
            make_link(VAULT, "notes/parent.md", VAULT, "notes/correction.md", "cites"),
        )
        links_v2[(VAULT, "notes/correction.md")] = ()
        store_v2 = InMemoryEvidence(docs_v2, links_v2)
        cap_v2 = capture_support(NoteRef(VAULT, "briefs/top.md"), store_v2, self.scope)
        self.assertTrue(cap_v2.ok)
        entry_v2 = ApprovedEntry("brief-top", cap_v2.target, support_pins=cap_v2.support_pins)
        self.assertTrue(check_entry(entry_v2, store_v2, self.scope).eligible)

    def test_line_level_accepted_replacement_still_checks_other_live_lines(self):
        # Grandparent has two lines: line 1 superseded by correction (accepted),
        # line 2 cites `notes/live.md` which is later retracted!
        gp = make_doc(
            VAULT, "notes/grandparent.md", "Line 1 old.\nLine 2 cites live.",
            superseded=(Superseded(1, (Location(note="notes/correction.md", vault=VAULT),)),),
        )
        live_retracted = make_doc(
            VAULT, "notes/live.md", "Live note now retracted.",
            superseded=(Superseded(1, ()),),
        )
        docs = {
            (VAULT, "briefs/top.md"): self.top,
            (VAULT, "notes/parent.md"): self.parent,
            (VAULT, "notes/grandparent.md"): gp,
            (VAULT, "notes/correction.md"): self.correction,
            (VAULT, "notes/live.md"): live_retracted,
        }
        links = {
            (VAULT, "briefs/top.md"): (
                make_link(VAULT, "briefs/top.md", VAULT, "notes/parent.md", "cites"),
            ),
            (VAULT, "notes/parent.md"): (
                make_link(VAULT, "notes/parent.md", VAULT, "notes/grandparent.md", "cites"),
            ),
            (VAULT, "notes/grandparent.md"): (
                make_link(VAULT, "notes/grandparent.md", VAULT, "notes/live.md", "cites",
                          src_lines=(2, 2)),
            ),
            (VAULT, "notes/correction.md"): (),
            (VAULT, "notes/live.md"): (),
        }
        reapproved = ApprovedEntry(
            "brief-top",
            self.entry_top_unpinned.target,
            accepted_replacements=(
                AcceptedReplacement(
                    superseded=NoteRef(VAULT, "notes/grandparent.md"),
                    replacement=PinnedNote(
                        VAULT, "notes/correction.md", self.correction.location.checksum,
                    ),
                ),
            ),
        )
        res = check_entry(reapproved, InMemoryEvidence(docs, links), self.scope)
        self.assertEqual((res.status, res.reason, res.failure_depth),
                         (Eligibility.INVALIDATED, "support_superseded", 3))


class GraphScopeAndPartialTests(unittest.TestCase):
    def setUp(self):
        self.scope = Scope(vaults=frozenset({VAULT}))

    def test_cycles_rejected_and_diamond_dag_allowed(self):
        a = make_doc(VAULT, "g/a.md", "Node A.")
        b = make_doc(VAULT, "g/b.md", "Node B.")
        c = make_doc(VAULT, "g/c.md", "Node C.")
        d = make_doc(VAULT, "g/d.md", "Node D.")

        # Diamond DAG: A -> B -> D and A -> C -> D.
        diamond_store = TrackingEvidence(
            {(VAULT, f"g/{n}.md"): doc for n, doc in (("a", a), ("b", b), ("c", c), ("d", d))},
            {
                (VAULT, "g/a.md"): (
                    make_link(VAULT, "g/a.md", VAULT, "g/b.md", "cites"),
                    make_link(VAULT, "g/a.md", VAULT, "g/c.md", "cites"),
                ),
                (VAULT, "g/b.md"): (make_link(VAULT, "g/b.md", VAULT, "g/d.md", "cites"),),
                (VAULT, "g/c.md"): (make_link(VAULT, "g/c.md", VAULT, "g/d.md", "cites"),),
                (VAULT, "g/d.md"): (),
            },
        )
        entry_a = ApprovedEntry("diamond", PinnedNote(VAULT, "g/a.md", a.location.checksum))
        res_diamond = check_entry(entry_a, diamond_store, self.scope)
        self.assertTrue(res_diamond.eligible)
        self.assertEqual(res_diamond.checked_nodes, 4)
        # D was only read once despite two paths.
        self.assertEqual(diamond_store.calls.count(("read", VAULT, "g/d.md")), 1)

        # Direct self-cycle: A -> A.
        self_store = InMemoryEvidence(
            {(VAULT, "g/a.md"): a},
            {(VAULT, "g/a.md"): (make_link(VAULT, "g/a.md", VAULT, "g/a.md", "cites"),)},
        )
        res_self = check_entry(entry_a, self_store, self.scope)
        self.assertEqual((res_self.status, res_self.reason),
                         (Eligibility.INVALIDATED, "support_cyclic"))

        # Cycle at depth boundary (A -> B -> C -> A with max_depth=2): must report
        # support_cyclic rather than depth_limit!
        cycle_store = InMemoryEvidence(
            {(VAULT, "g/a.md"): a, (VAULT, "g/b.md"): b, (VAULT, "g/c.md"): c},
            {
                (VAULT, "g/a.md"): (make_link(VAULT, "g/a.md", VAULT, "g/b.md", "cites"),),
                (VAULT, "g/b.md"): (make_link(VAULT, "g/b.md", VAULT, "g/c.md", "cites"),),
                (VAULT, "g/c.md"): (make_link(VAULT, "g/c.md", VAULT, "g/a.md", "cites"),),
            },
        )
        res_cycle = check_entry(
            entry_a, cycle_store, self.scope, limits=TraversalLimits(max_depth=2),
        )
        self.assertEqual((res_cycle.status, res_cycle.reason, res_cycle.reapproval_reason),
                         (Eligibility.INVALIDATED, "support_cyclic", "support_cycle_detected"))

        # Cycle through an AcceptedReplacement (B superseded by C, C cites A).
        docs_rc = {
            (VAULT, "g/a.md"): a,
            (VAULT, "g/b.md"): replace(
                b, superseded=(Superseded(1, (Location(note="g/c.md", vault=VAULT),)),),
            ),
            (VAULT, "g/c.md"): c,
        }
        links_rc = {
            (VAULT, "g/a.md"): (make_link(VAULT, "g/a.md", VAULT, "g/b.md", "cites"),),
            (VAULT, "g/b.md"): (),
            (VAULT, "g/c.md"): (make_link(VAULT, "g/c.md", VAULT, "g/a.md", "cites"),),
        }
        entry_rc = ApprovedEntry(
            "rep-cycle",
            PinnedNote(VAULT, "g/a.md", a.location.checksum),
            accepted_replacements=(
                AcceptedReplacement(
                    NoteRef(VAULT, "g/b.md"), PinnedNote(VAULT, "g/c.md", c.location.checksum),
                ),
            ),
        )
        res_rc = check_entry(entry_rc, InMemoryEvidence(docs_rc, links_rc), self.scope)
        self.assertEqual((res_rc.status, res_rc.reason),
                         (Eligibility.INVALIDATED, "support_cyclic"))

    def test_depth_limit_is_order_independent_on_shared_dag_nodes(self):
        # A -> D -> E (depth 2) AND A -> B -> D -> E (depth 3).
        # Regardless of whether the shorter or longer path is explored first,
        # max_depth=2 must consistently report depth_limit.
        for short_name, long_name in (("a_short", "z_long"), ("z_short", "a_long")):
            with self.subTest(short_name=short_name, long_name=long_name):
                top = make_doc(VAULT, "d/top.md", "Top")
                short_n = make_doc(VAULT, f"d/{short_name}.md", "Shared")
                long_n = make_doc(VAULT, f"d/{long_name}.md", "Mid")
                leaf = make_doc(VAULT, "d/leaf.md", "Leaf")
                store = InMemoryEvidence(
                    {
                        (VAULT, "d/top.md"): top,
                        (VAULT, f"d/{short_name}.md"): short_n,
                        (VAULT, f"d/{long_name}.md"): long_n,
                        (VAULT, "d/leaf.md"): leaf,
                    },
                    {
                        (VAULT, "d/top.md"): (
                            make_link(VAULT, "d/top.md", VAULT, f"d/{short_name}.md", "cites"),
                            make_link(VAULT, "d/top.md", VAULT, f"d/{long_name}.md", "cites"),
                        ),
                        (VAULT, f"d/{long_name}.md"): (
                            make_link(VAULT, f"d/{long_name}.md", VAULT, f"d/{short_name}.md", "cites"),
                        ),
                        (VAULT, f"d/{short_name}.md"): (
                            make_link(VAULT, f"d/{short_name}.md", VAULT, "d/leaf.md", "cites"),
                        ),
                        (VAULT, "d/leaf.md"): (),
                    },
                )
                entry = ApprovedEntry("dag", PinnedNote(VAULT, "d/top.md", top.location.checksum))
                res = check_entry(entry, store, self.scope, limits=TraversalLimits(max_depth=2))
                self.assertEqual((res.status, res.evidence, res.reason),
                                 (Eligibility.INDETERMINATE, EvidenceState.PARTIAL, "depth_limit"))

    def test_capture_support_fails_closed_on_superseded_or_cyclic_and_repo_links(self):
        a = make_doc(VAULT, "c/a.md", "A")
        b = make_doc(VAULT, "c/b.md", "B", superseded=(Superseded(1, ()),))
        store = InMemoryEvidence(
            {(VAULT, "c/a.md"): a, (VAULT, "c/b.md"): b},
            {(VAULT, "c/a.md"): (make_link(VAULT, "c/a.md", VAULT, "c/b.md", "cites"),)},
        )
        cap = capture_support(NoteRef(VAULT, "c/a.md"), store, self.scope)
        self.assertFalse(cap.ok)
        self.assertIsNone(cap.target)
        self.assertEqual(cap.support_pins, ())
        self.assertEqual(cap.reason, "support_superseded")

        # Non-note repository dependency respects Scope.repositories and fails closed.
        repo_link = Link(
            kind="relation",
            source=Location(note="c/a.md", vault=VAULT),
            target=Location(repo="sample/other", path="src/app.py", commit="r1"),
            depth=1,
            name="cites",
            actor="agent:synthetic",
        )
        repo_store = InMemoryEvidence({(VAULT, "c/a.md"): a}, {(VAULT, "c/a.md"): (repo_link,)})
        entry = ApprovedEntry("repo-dep", PinnedNote(VAULT, "c/a.md", a.location.checksum))
        res_out = check_entry(
            entry, repo_store, Scope(vaults=frozenset({VAULT}), repositories=frozenset({"sample/allowed"})),
        )
        self.assertEqual((res_out.status, res_out.reason),
                         (Eligibility.INVALIDATED, "out_of_scope"))
        res_in = check_entry(
            entry, repo_store, Scope(vaults=frozenset({VAULT}), repositories=frozenset({"sample/other"})),
        )
        self.assertEqual((res_in.status, res_in.evidence, res_in.reason),
                         (Eligibility.INDETERMINATE, EvidenceState.PARTIAL, "partial_evidence"))

    def test_partial_bounds_and_missing_data_are_distinguished_from_negative_results(self):
        a = make_doc(VAULT, "p/a.md", "A")
        b = make_doc(VAULT, "p/b.md", "B")
        c = make_doc(VAULT, "p/c.md", "C")
        d = make_doc(VAULT, "p/d.md", "D")
        entry_a = ApprovedEntry("e-a", PinnedNote(VAULT, "p/a.md", a.location.checksum))

        # Truncated or cut support document -> INDETERMINATE / PARTIAL.
        for bad_b in (
            make_doc(VAULT, "p/b.md", "B", truncated=True),
            make_doc(VAULT, "p/b.md", "B", cut=True),
            make_doc(VAULT, "p/b.md", "B", next_lines=(2, 5)),
            make_doc(VAULT, "p/b.md", "B", checksum=""),
        ):
            store = InMemoryEvidence(
                {(VAULT, "p/a.md"): a, (VAULT, "p/b.md"): bad_b},
                {(VAULT, "p/a.md"): (make_link(VAULT, "p/a.md", VAULT, "p/b.md", "cites"),)},
            )
            res = check_entry(entry_a, store, self.scope)
            self.assertFalse(res.eligible)
            self.assertIs(res.status, Eligibility.INDETERMINATE)
            self.assertIs(res.evidence, EvidenceState.PARTIAL)
            self.assertEqual(res.reason, "partial_evidence")
            self.assertFalse(res.reapproval_required)
            self.assertIsNone(res.reapproval_reason)

        # Cut link page, missing cursor, cursor loop, and exceeding max_link_pages.
        l_ab = make_link(VAULT, "p/a.md", VAULT, "p/b.md", "cites")
        for pages in (
            (LinkPage(links=(l_ab,), more=False, cursor=None, cut=True),),
            (LinkPage(links=(l_ab,), more=True, cursor=None, cut=False),),
            (
                LinkPage(links=(l_ab,), more=True, cursor="same", cut=False),
                LinkPage(links=(), more=True, cursor="same", cut=False),
            ),
            (
                LinkPage(links=(l_ab,), more=True, cursor="p1", cut=False),
                LinkPage(links=(), more=True, cursor="p2", cut=False),
            ),
        ):
            store = InMemoryEvidence({(VAULT, "p/a.md"): a, (VAULT, "p/b.md"): b},
                                     {(VAULT, "p/a.md"): pages})
            res = check_entry(entry_a, store, self.scope,
                              limits=TraversalLimits(max_link_pages=2))
            self.assertEqual((res.status, res.evidence, res.reason),
                             (Eligibility.INDETERMINATE, EvidenceState.PARTIAL, "partial_evidence"))

        # Multi-page links within max_link_pages succeed.
        good_pages = (
            LinkPage(links=(), more=True, cursor="p1", cut=False),
            LinkPage(links=(l_ab,), more=False, cursor=None, cut=False),
        )
        ok_store = InMemoryEvidence({(VAULT, "p/a.md"): a, (VAULT, "p/b.md"): b},
                                    {(VAULT, "p/a.md"): good_pages})
        self.assertTrue(check_entry(entry_a, ok_store, self.scope).eligible)

        # Depth, node and call limits.
        chain_store = InMemoryEvidence(
            {(VAULT, f"p/{n}.md"): doc for n, doc in (("a", a), ("b", b), ("c", c), ("d", d))},
            {
                (VAULT, "p/a.md"): (make_link(VAULT, "p/a.md", VAULT, "p/b.md", "cites"),),
                (VAULT, "p/b.md"): (make_link(VAULT, "p/b.md", VAULT, "p/c.md", "cites"),),
                (VAULT, "p/c.md"): (make_link(VAULT, "p/c.md", VAULT, "p/d.md", "cites"),),
                (VAULT, "p/d.md"): (),
            },
        )
        res_depth = check_entry(entry_a, chain_store, self.scope,
                                limits=TraversalLimits(max_depth=2))
        self.assertEqual((res_depth.status, res_depth.evidence, res_depth.reason),
                         (Eligibility.INDETERMINATE, EvidenceState.PARTIAL, "depth_limit"))

        res_nodes = check_entry(entry_a, chain_store, self.scope,
                                limits=TraversalLimits(max_nodes=2))
        self.assertEqual((res_nodes.status, res_nodes.evidence, res_nodes.reason),
                         (Eligibility.INDETERMINATE, EvidenceState.PARTIAL, "node_limit"))

        res_calls = check_entry(entry_a, chain_store, self.scope,
                                limits=TraversalLimits(max_calls=3))
        self.assertEqual((res_calls.status, res_calls.evidence, res_calls.reason),
                         (Eligibility.INDETERMINATE, EvidenceState.PARTIAL, "call_limit"))

        # Unavailable service -> INDETERMINATE / MISSING (never leaks raw exception).
        unavail_store = InMemoryEvidence(
            {(VAULT, "p/a.md"): a, (VAULT, "p/b.md"): RuntimeError(ERR_CANARY)},
            {(VAULT, "p/a.md"): (make_link(VAULT, "p/a.md", VAULT, "p/b.md", "cites"),)},
        )
        res_unavail = check_entry(entry_a, unavail_store, self.scope)
        self.assertEqual((res_unavail.status, res_unavail.evidence, res_unavail.reason),
                         (Eligibility.INDETERMINATE, EvidenceState.MISSING, "evidence_unavailable"))
        self.assertNotIn(ERR_CANARY, json.dumps(res_unavail.diagnostic()))

        # Confirmed negative result beats partial sibling.
        bad_c = replace(c, superseded=(Superseded(1, ()),))
        mixed_sib = InMemoryEvidence(
            {
                (VAULT, "p/a.md"): a,
                (VAULT, "p/b.md"): make_doc(VAULT, "p/b.md", "B", truncated=True),
                (VAULT, "p/c.md"): bad_c,
            },
            {
                (VAULT, "p/a.md"): (
                    make_link(VAULT, "p/a.md", VAULT, "p/b.md", "cites"),
                    make_link(VAULT, "p/a.md", VAULT, "p/c.md", "cites"),
                ),
            },
        )
        res_sib = check_entry(entry_a, mixed_sib, self.scope)
        self.assertEqual((res_sib.status, res_sib.reason),
                         (Eligibility.INVALIDATED, "support_superseded"))

    def test_access_boundaries_and_loss_of_scope(self):
        top = make_doc(VAULT, "team/eng/top.md", f"Top {TEXT_CANARY}")
        secret_gp = make_doc(OTHER_VAULT, "secret/gp.md", f"Secret {TEXT_CANARY}")
        ind = make_doc(VAULT, "team/eng/ind.md", "Independent")

        # Cross-vault dependency outside Scope.vaults is NEVER fetched.
        store = TrackingEvidence(
            {
                (VAULT, "team/eng/top.md"): top,
                (OTHER_VAULT, "secret/gp.md"): secret_gp,
                (VAULT, "team/eng/ind.md"): ind,
            },
            {
                (VAULT, "team/eng/top.md"): (
                    make_link(VAULT, "team/eng/top.md", OTHER_VAULT, "secret/gp.md", "cites"),
                ),
                (VAULT, "team/eng/ind.md"): (),
            },
        )
        e_top = ApprovedEntry("e-top", PinnedNote(VAULT, "team/eng/top.md", top.location.checksum))
        e_ind = ApprovedEntry("e-ind", PinnedNote(VAULT, "team/eng/ind.md", ind.location.checksum))

        report = check_entries((e_top, e_ind), store, self.scope)
        self.assertEqual(report.eligible_ids, ("e-ind",))
        self.assertEqual(report.by_id("e-top").reason, "out_of_scope")
        self.assertEqual(report.by_id("e-top").reapproval_reason, "scope_boundary_violated")
        self.assertNotIn(("read", OTHER_VAULT, "secret/gp.md"), store.calls)
        self.assertNotIn(("links", OTHER_VAULT, "secret/gp.md"), store.calls)

        # Scope restored when OTHER_VAULT is authorized.
        wide_scope = Scope(vaults=frozenset({VAULT, OTHER_VAULT}))
        self.assertEqual(
            check_entries((e_top, e_ind), store, wide_scope).eligible_ids,
            ("e-top", "e-ind"),
        )

        # Prefix boundary: "team/eng" must NOT match "team/engineering/leak.md".
        sibling_prefix = make_doc(VAULT, "team/engineering/leak.md", "Out of prefix")
        prefix_store = TrackingEvidence(
            {
                (VAULT, "team/eng/top.md"): top,
                (VAULT, "team/engineering/leak.md"): sibling_prefix,
            },
            {
                (VAULT, "team/eng/top.md"): (
                    make_link(VAULT, "team/eng/top.md", VAULT, "team/engineering/leak.md", "cites"),
                ),
            },
        )
        prefixed_scope = Scope(vaults=frozenset({VAULT}), note_prefixes=("team/eng",))
        res_prefix = check_entry(e_top, prefix_store, prefixed_scope)
        self.assertEqual(res_prefix.reason, "out_of_scope")
        self.assertNotIn(("read", VAULT, "team/engineering/leak.md"), prefix_store.calls)

        # Server Status removes OTHER_VAULT -> out_of_scope without reading OTHER_VAULT.
        narrow_status = make_status([VAULT], identity="agent:worker-a")
        status_store = TrackingEvidence(
            {
                (VAULT, "team/eng/top.md"): top,
                (OTHER_VAULT, "secret/gp.md"): secret_gp,
                (VAULT, "team/eng/ind.md"): ind,
            },
            {
                (VAULT, "team/eng/top.md"): (
                    make_link(VAULT, "team/eng/top.md", OTHER_VAULT, "secret/gp.md", "cites"),
                ),
                (VAULT, "team/eng/ind.md"): (),
            },
            status=narrow_status,
        )
        id_scope = Scope(vaults=frozenset({VAULT, OTHER_VAULT}), identity="agent:worker-a")
        rep_status = check_entries((e_top, e_ind), status_store, id_scope)
        self.assertEqual(rep_status.eligible_ids, ("e-ind",))
        self.assertEqual(rep_status.by_id("e-top").reason, "out_of_scope")
        self.assertNotIn(("read", OTHER_VAULT, "secret/gp.md"), status_store.calls)

        # Identity mismatch or missing status when identity is required -> INDETERMINATE.
        wrong_id_store = TrackingEvidence(
            {(VAULT, "team/eng/ind.md"): ind}, {}, status=make_status([VAULT], identity="agent:other"),
        )
        res_auth = check_entry(e_ind, wrong_id_store, id_scope)
        self.assertEqual((res_auth.status, res_auth.evidence, res_auth.reason),
                         (Eligibility.INDETERMINATE, EvidenceState.MISSING, "authentication_failed"))
        self.assertEqual(wrong_id_store.calls, [])

        no_status_store = TrackingEvidence({(VAULT, "team/eng/ind.md"): ind}, {}, status=None)
        res_no_st = check_entry(e_ind, no_status_store, id_scope)
        self.assertEqual((res_no_st.status, res_no_st.reason),
                         (Eligibility.INDETERMINATE, "authentication_failed"))

        # Denied / NotFound on support note -> support_inaccessible.
        for err in (Denied("refused", "read"), NotFound("not_found", "read")):
            err_store = InMemoryEvidence(
                {(VAULT, "team/eng/top.md"): top, (VAULT, "team/eng/gp.md"): err},
                {(VAULT, "team/eng/top.md"): (
                    make_link(VAULT, "team/eng/top.md", VAULT, "team/eng/gp.md", "cites"),
                )},
            )
            res_err = check_entry(e_top, err_store, self.scope)
            self.assertEqual((res_err.status, res_err.reason, res_err.failure_depth),
                             (Eligibility.INVALIDATED, "support_inaccessible", 1))

        # Link with missing vault fails closed as partial_evidence.
        missing_vault_link = Link(
            kind="relation",
            source=Location(note="team/eng/top.md", vault=VAULT),
            target=Location(note="team/eng/gp.md", vault=None),
            depth=1,
            name="cites",
            actor="agent:synthetic",
        )
        mv_store = InMemoryEvidence(
            {(VAULT, "team/eng/top.md"): top},
            {(VAULT, "team/eng/top.md"): (missing_vault_link,)},
        )
        res_mv = check_entry(e_top, mv_store, self.scope)
        self.assertEqual((res_mv.status, res_mv.evidence, res_mv.reason),
                         (Eligibility.INDETERMINATE, EvidenceState.PARTIAL, "partial_evidence"))

        # Disabled skips all I/O.
        dis_store = TrackingEvidence({(VAULT, "team/eng/ind.md"): ind}, {})
        rep_dis = check_entries((e_ind,), dis_store, self.scope, enabled=False)
        self.assertFalse(rep_dis.enabled)
        self.assertEqual(rep_dis.eligible_ids, ())
        self.assertEqual(rep_dis.by_id("e-ind").status, Eligibility.DISABLED)
        self.assertEqual(rep_dis.by_id("e-ind").evidence, EvidenceState.SKIPPED)
        self.assertEqual(dis_store.calls, [])

    def test_zero_note_text_or_path_leakage_in_diagnostics_and_repr(self):
        top = make_doc(VAULT, "private/top-secret.md", TEXT_CANARY)
        gp = make_doc(VAULT, "private/gp-secret.md", TEXT_CANARY, superseded=(Superseded(1, ()),))
        store = InMemoryEvidence(
            {(VAULT, "private/top-secret.md"): top, (VAULT, "private/gp-secret.md"): gp},
            {(VAULT, "private/top-secret.md"): (
                make_link(VAULT, "private/top-secret.md", VAULT, "private/gp-secret.md", "cites"),
            )},
        )
        entry = ApprovedEntry(
            "brief-1", PinnedNote(VAULT, "private/top-secret.md", top.location.checksum),
        )
        report = check_entries((entry,), store, self.scope)
        dumped = json.dumps(report.summary())
        for sensitive in (TEXT_CANARY, VAULT, "private/top-secret.md", "private/gp-secret.md",
                          top.location.checksum):
            self.assertNotIn(sensitive, dumped)
            self.assertNotIn(sensitive, repr(entry))
            self.assertNotIn(sensitive, repr(self.scope))


class WorkflowAndLoopbackTests(unittest.TestCase):
    def test_gates_workers_assignment_evidence_when_grandparent_is_corrected(self):
        # Demonstrates the exact missing behavior in workers.assignment_evidence:
        # `prepare()` only checks the top handoff note checksum, so when the top
        # note is unchanged and its grandparent is corrected elsewhere, `prepare()`
        # alone still releases the evidence; gating with `brief_validity` withholds it.
        task = make_assignment("trial-1", 9, "abstain")
        top_note = ASSIGN_DOC.location.note
        top_vault = ASSIGN_DOC.location.vault
        parent = make_doc(top_vault, "notes/pool-analysis.md", "Pool analysis.")
        gp = make_doc(top_vault, "notes/calibration.md", "Calibration: 64 units.")
        correction = make_doc(top_vault, "notes/calibration-v2.md", "Calibration: 48 units.")

        base_docs = {
            (top_vault, top_note): ASSIGN_DOC,
            (top_vault, "notes/pool-analysis.md"): parent,
            (top_vault, "notes/calibration.md"): gp,
        }
        base_links = {
            (top_vault, top_note): (
                make_link(top_vault, top_note, top_vault, "notes/pool-analysis.md", "cites"),
            ),
            (top_vault, "notes/pool-analysis.md"): (
                make_link(top_vault, "notes/pool-analysis.md",
                          top_vault, "notes/calibration.md", "cites"),
            ),
            (top_vault, "notes/calibration.md"): (),
        }
        scope = Scope(vaults=frozenset({top_vault}))
        entry = entry_from_assignment_review("handoff:7", ASSIGN_REVIEW)

        # 1. Baseline: valid -> release through assignment_evidence.prepare().
        base_check = check_entry(entry, InMemoryEvidence(base_docs, base_links), scope, now=ASSIGN_NOW)
        self.assertTrue(base_check.eligible)
        released = prepare_assignment(
            task, ASSIGN_QUERY, vault=top_vault, document=ASSIGN_DOC,
            catalog=ASSIGN_CATALOG, review=ASSIGN_REVIEW, now=ASSIGN_NOW,
        )
        self.assertIn("memory_brief", dict(released.request.untrusted))

        # 2. Grandparent corrected elsewhere; top handoff note is completely unchanged!
        retracted_docs = dict(base_docs)
        retracted_docs[(top_vault, "notes/calibration-v2.md")] = correction
        retracted_links = dict(base_links)
        retracted_links[(top_vault, "notes/calibration.md")] = (
            make_link(top_vault, "notes/calibration-v2.md",
                      top_vault, "notes/calibration.md", "corrects"),
        )
        # Without brief_validity, prepare() alone still releases the unchanged top note:
        unguarded = prepare_assignment(
            task, ASSIGN_QUERY, vault=top_vault, document=ASSIGN_DOC,
            catalog=ASSIGN_CATALOG, review=ASSIGN_REVIEW, now=ASSIGN_NOW,
        )
        self.assertIn("memory_brief", dict(unguarded.request.untrusted))

        # With brief_validity gating, the entry is withheld!
        gated = check_entry(
            entry, InMemoryEvidence(retracted_docs, retracted_links), scope, now=ASSIGN_NOW,
        )
        self.assertFalse(gated.eligible)
        self.assertEqual(gated.reason, "support_superseded")
        self.assertEqual(gated.reapproval_reason, "support_replaced_or_retracted")
        self.assertEqual(gated.failure_depth, 2)

        # 3. Restored after operator re-review acknowledging calibration-v2.
        reapproved = entry_from_assignment_review(
            "handoff:7",
            ASSIGN_REVIEW,
            accepted_replacements=(
                AcceptedReplacement(
                    superseded=NoteRef(top_vault, "notes/calibration.md"),
                    replacement=PinnedNote(
                        top_vault, "notes/calibration-v2.md", correction.location.checksum,
                    ),
                ),
            ),
        )
        restored = check_entry(
            reapproved, InMemoryEvidence(retracted_docs, retracted_links), scope, now=ASSIGN_NOW,
        )
        self.assertTrue(restored.eligible)

    def test_loopback_hosted_client_end_to_end(self):
        # Exercises real HostedClient + HostedClientEvidence over loopback MCP HTTP.
        state = {"corrected": False, "vaults": [FIXTURE_VAULT]}

        def loc(server, note, vault=FIXTURE_VAULT):
            return server.memory.location(note) if vault == FIXTURE_VAULT else {
                "note": note, "vault": vault, "checksum": "sha256:other",
            }

        with FixtureServer(streamed=False) as server:
            server.memory.notes = {
                "briefs/top.md": ["# Top", "Summary line."],
                "notes/parent.md": ["# Parent", "Parent line."],
                "notes/gp.md": ["# Grandparent", "Measurement 64."],
                "notes/corr.md": ["# Correction", "Measurement 48."],
                "briefs/ind.md": ["# Independent", "Independent line."],
            }

            orig_status = server.memory.tool_status
            orig_read = server.memory.tool_read

            def tool_status(worker, given):
                body = orig_status(worker, given)
                body["server"]["vaults"] = list(state["vaults"])
                return body

            def tool_read(worker, given):
                if given.get("vault") not in state["vaults"]:
                    return failure("refused")
                body = orig_read(worker, given)
                if "error" in body:
                    return body
                if state["corrected"] and given.get("note") == "notes/gp.md":
                    body["superseded"] = [{"line": 2, "by": [loc(server, "notes/corr.md")]}]
                return body

            def tool_links(worker, given):
                if given.get("vault") not in state["vaults"]:
                    return failure("refused")
                note = given.get("note")
                edges = []
                if note == "briefs/top.md":
                    edges.append({
                        "kind": "relation", "name": "cites", "depth": 1,
                        "from": loc(server, "briefs/top.md"),
                        "to": loc(server, "notes/parent.md"),
                    })
                elif note == "notes/parent.md":
                    edges.append({
                        "kind": "relation", "name": "depends_on", "depth": 1,
                        "from": loc(server, "notes/parent.md"),
                        "to": loc(server, "notes/gp.md"),
                    })
                elif note == "notes/gp.md" and state["corrected"]:
                    edges.append({
                        "kind": "relation", "name": "supersedes", "depth": 1,
                        "from": loc(server, "notes/corr.md"),
                        "to": loc(server, "notes/gp.md"),
                    })
                return {"edges": edges, "more": False}

            server.memory.tool_status = tool_status
            server.memory.tool_read = tool_read
            server.memory.tool_links = tool_links

            config = ClientConfig(
                enabled=True, endpoint=server.url, allow_loopback_http=True, timeout=5,
            )
            scope = Scope(vaults=frozenset({FIXTURE_VAULT}), identity="agent:smoke-reader")
            with HostedClient(config, lambda: server.tokens["worker-b"]) as client:
                evidence = HostedClientEvidence(client)
                cap_top = capture_support(NoteRef(FIXTURE_VAULT, "briefs/top.md"), evidence, scope)
                cap_ind = capture_support(NoteRef(FIXTURE_VAULT, "briefs/ind.md"), evidence, scope)
                self.assertTrue(cap_top.ok and cap_ind.ok)
                e_top = ApprovedEntry("top", cap_top.target, support_pins=cap_top.support_pins)
                e_ind = ApprovedEntry("ind", cap_ind.target, support_pins=cap_ind.support_pins)

                # 1. Baseline over loopback MCP.
                rep1 = check_entries((e_top, e_ind), evidence, scope)
                self.assertEqual(rep1.eligible_ids, ("top", "ind"))

                # 2. Grandparent corrected elsewhere; top note untouched.
                state["corrected"] = True
                rep2 = check_entries((e_top, e_ind), evidence, scope)
                self.assertEqual(rep2.eligible_ids, ("ind",))
                self.assertEqual(rep2.by_id("top").reason, "support_superseded")
                self.assertEqual(rep2.by_id("top").failure_depth, 2)

                # 3. Restored after review acknowledging notes/corr.md.
                corr_checksum = server.memory.location("notes/corr.md")["checksum"]
                e_top_reapproved = ApprovedEntry(
                    "top",
                    cap_top.target,
                    support_pins=cap_top.support_pins,
                    accepted_replacements=(
                        AcceptedReplacement(
                            NoteRef(FIXTURE_VAULT, "notes/gp.md"),
                            PinnedNote(FIXTURE_VAULT, "notes/corr.md", corr_checksum),
                        ),
                    ),
                )
                rep3 = check_entries((e_top_reapproved, e_ind), evidence, scope)
                self.assertEqual(rep3.eligible_ids, ("top", "ind"))

                # 4. Loss of scope via server status.
                state["vaults"] = []
                rep4 = check_entries((e_top_reapproved, e_ind), evidence, scope)
                self.assertEqual(rep4.eligible_ids, ())
                self.assertEqual(rep4.by_id("top").reason, "out_of_scope")

    def test_cli_runs_in_isolated_home_and_emits_no_note_text(self):
        with tempfile.TemporaryDirectory() as home:
            proc = subprocess.run(
                [sys.executable, "-m", "integrations.exograph.brief_validity"],
                env={"HOME": home},
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(os.listdir(home), [])
            self.assertNotIn(home, proc.stdout)
        self.assertEqual(proc.stderr, "")
        payload = json.loads(proc.stdout)
        self.assertEqual(payload, run_demo())
        for forbidden in ("brief/top.md", "notes/grandparent.md", "team/demo",
                          "Original measurement", "Corrected measurement", "sha256:"):
            self.assertNotIn(forbidden, proc.stdout)
        scenarios = payload["scenarios"]
        self.assertEqual(scenarios["baseline"]["eligible"], 2)
        gp = {e["entry_id"]: e for e in scenarios["grandparent_corrected_elsewhere"]["entries"]}
        self.assertEqual(gp["brief-top"]["status"], "invalidated")
        self.assertEqual(gp["brief-top"]["reason"], "support_superseded")
        self.assertEqual(gp["brief-top"]["failure_depth"], 2)
        self.assertTrue(gp["brief-independent"]["eligible"])
        los = {e["entry_id"]: e for e in scenarios["loss_of_scope"]["entries"]}
        self.assertEqual(los["brief-top"]["reason"], "out_of_scope")
        self.assertTrue(los["brief-independent"]["eligible"])
        mix = {e["entry_id"]: e for e in scenarios["mixed_failures_and_independent"]["entries"]}
        self.assertEqual(mix["cyclic"]["status"], "invalidated")
        self.assertEqual(mix["partial"]["status"], "indeterminate")
        self.assertEqual(mix["partial"]["evidence"], "partial")
        self.assertEqual(mix["missing"]["status"], "indeterminate")
        self.assertEqual(mix["missing"]["evidence"], "missing")
        self.assertTrue(mix["brief-independent"]["eligible"])
        self.assertEqual(scenarios["restored_after_review"]["eligible"], 2)


class ValidationTests(unittest.TestCase):
    def test_invalid_models_and_arguments_raise_value_error(self):
        for bad_vault in ("", " ", "../evil", "team/a..b/..", "team//a", "/leading", "a\nb"):
            with self.subTest(vault=bad_vault), self.assertRaises(ValueError):
                NoteRef(bad_vault, "a.md")
        for bad_note in ("", " ", "/abs.md", "../escape.md", "a/../b.md", "a\\b.md",
                         "C:drive.md", "a\x00b.md", "a\nb.md"):
            with self.subTest(note=bad_note), self.assertRaises(ValueError):
                NoteRef(VAULT, bad_note)
        for bad_line in (0, -1, True, "1"):
            with self.subTest(line=bad_line), self.assertRaises(ValueError):
                NoteRef(VAULT, "a.md", line=bad_line)
        with self.assertRaises(ValueError):
            PinnedNote(VAULT, "a.md", "bad checksum with space")
        with self.assertRaises(ValueError):
            AcceptedReplacement(NoteRef(VAULT, "a.md"), PinnedNote(VAULT, "a.md", "sha256:1"))
        with self.assertRaises(ValueError):
            ApprovedEntry("bad id with spaces", PinnedNote(VAULT, "a.md", "sha256:1"))
        with self.assertRaises(ValueError):
            ApprovedEntry("ok", PinnedNote(VAULT, "a.md", "sha256:1"), revoked="no")
        with self.assertRaises(ValueError):
            ApprovedEntry("ok", PinnedNote(VAULT, "a.md", "sha256:1"), expires_at=True)
        with self.assertRaises(ValueError):
            ApprovedEntry(
                "ok",
                PinnedNote(VAULT, "a.md", "sha256:1"),
                support_pins=(
                    PinnedNote(VAULT, "b.md", "sha256:2"),
                    PinnedNote(VAULT, "b.md", "sha256:3"),
                ),
            )
        with self.assertRaises(ValueError):
            ApprovedEntry(
                "ok",
                PinnedNote(VAULT, "a.md", "sha256:1"),
                support_pins=(PinnedNote(VAULT, "b.md", "sha256:2"),),
                accepted_replacements=(
                    AcceptedReplacement(
                        NoteRef(VAULT, "c.md"),
                        PinnedNote(VAULT, "b.md", "sha256:3"),
                    ),
                ),
            )
        with self.assertRaises(ValueError):
            Scope(vaults=[VAULT])  # Must be frozenset.
        with self.assertRaises(ValueError):
            Scope(vaults=frozenset({VAULT}), note_prefixes=())
        with self.assertRaises(ValueError):
            TraversalLimits(max_depth=-1)
        with self.assertRaises(ValueError):
            TraversalLimits(max_nodes=0)
        with self.assertRaises(ValueError):
            LinkPolicy(dependency_names=frozenset({"supersedes"}))

        e = ApprovedEntry("dup", PinnedNote(VAULT, "a.md", "sha256:1"))
        scope = Scope(vaults=frozenset({VAULT}))
        store = InMemoryEvidence({})
        with self.assertRaises(ValueError):
            check_entries((e, e), store, scope)
        with self.assertRaises(ValueError):
            check_entries("not-entries", store, scope)
        with self.assertRaises(ValueError):
            check_entries((e,), store, scope, now=True)
        with self.assertRaises(ValueError):
            check_entries((e,), store, scope, enabled="yes")


if __name__ == "__main__":
    unittest.main()
