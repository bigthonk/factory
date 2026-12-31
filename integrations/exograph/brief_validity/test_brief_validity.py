"""Offline unit, integration, loopback and CLI tests for brief_validity."""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Sequence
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
    SupportEdge,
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
             cut=False, next_lines=None, checksum=None, lines=None, line_id=None) -> Document:
    digest = checksum if checksum is not None else (
        "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()
    )
    return Document(
        location=Location(note=note, vault=vault, checksum=digest, lines=lines, line_id=line_id),
        text=text,
        truncated=truncated,
        next_lines=next_lines,
        cut=cut,
        superseded=tuple(superseded),
    )


def make_link(src_vault: str, src_note: str, dst_vault: str, dst_note: str,
              name=None, *, kind: str = "relation", src_lines=None, dst_lines=None,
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
            "brief-top",
            cap_top.target,
            support_pins=cap_top.support_pins,
            support_edges=cap_top.support_edges,
        )
        self.entry_top_unpinned = ApprovedEntry("brief-top-unpinned", cap_top.target)
        self.entry_ind = ApprovedEntry(
            "brief-ind",
            cap_ind.target,
            support_pins=cap_ind.support_pins,
            support_edges=cap_ind.support_edges,
        )

    def test_destination_only_dependencies_recover_directed_edges(self):
        top, a, b = "briefs/top.md", "notes/parent.md", "notes/other.md"
        ab = make_link(VAULT, a, VAULT, b, "depends_on")
        links = {
            (VAULT, top): tuple(make_link(VAULT, top, VAULT, n, "cites") for n in (a, b)),
            (VAULT, b): (ab,),  # A was already visited when B disclosed this edge.
        }
        target = self.entry_top_unpinned.target.as_ref()
        store = TrackingEvidence(self.docs, links)
        snapshot = capture_support(target, store, self.scope)
        self.assertTrue(snapshot.ok)
        self.assertIn(SupportEdge(NoteRef(VAULT, a), NoteRef(VAULT, b)), snapshot.support_edges)
        self.assertEqual(snapshot.max_depth_reached, 2)
        self.assertEqual(len(store.calls), 6)
        pinned = ApprovedEntry("incident", snapshot.target, support_pins=snapshot.support_pins,
                               support_edges=snapshot.support_edges)
        # Both incident pages can report one directed citation without forming a cycle.
        links[(VAULT, a)] = (ab,)
        self.assertTrue(check_entry(pinned, InMemoryEvidence(self.docs, links), self.scope).eligible)

    def test_cycle_disclosed_only_on_destination_pages(self):
        top, a, b = "briefs/top.md", "notes/parent.md", "notes/other.md"
        links = {
            (VAULT, top): tuple(make_link(VAULT, top, VAULT, n, "cites") for n in (a, b)),
            (VAULT, a): (make_link(VAULT, b, VAULT, a, "cites"),),
            (VAULT, b): (make_link(VAULT, a, VAULT, b, "depends_on"),),
        }
        target = self.entry_top_unpinned.target.as_ref()
        cyclic = InMemoryEvidence(self.docs, links)
        result = check_entry(self.entry_top_unpinned, cyclic, self.scope)
        self.assertEqual((result.status, result.reason), (Eligibility.INVALIDATED, "support_cyclic"))
        self.assertEqual(capture_support(target, cyclic, self.scope).reason, "support_cyclic")

    def test_destination_only_citation_can_reach_another_line_of_a_visited_note(self):
        top, a, b = "briefs/top.md", "notes/parent.md", "notes/other.md"
        docs = dict(self.docs)
        docs[(VAULT, b)] = make_doc(VAULT, b, "Live.\nRetracted.", superseded=(Superseded(2, ()),))
        links = {
            (VAULT, top): (
                make_link(VAULT, top, VAULT, a, "cites"),
                make_link(VAULT, top, VAULT, b, "cites", dst_lines=(1, 1)),
            ),
            (VAULT, b): (make_link(VAULT, a, VAULT, b, "depends_on", dst_lines=(2, 2)),),
        }
        result = check_entry(self.entry_top_unpinned, InMemoryEvidence(docs, links), self.scope)
        self.assertEqual((result.status, result.reason), (Eligibility.INVALIDATED, "support_superseded"))

    def test_incoming_only_support_is_checked_within_scope(self):
        top, source = "briefs/top.md", "notes/other.md"
        links = {(VAULT, top): (make_link(VAULT, source, VAULT, top, "cites"),)}
        docs = dict(self.docs)
        docs[(VAULT, source)] = replace(self.other, superseded=(Superseded(1, ()),))
        store = TrackingEvidence(docs, links)
        entry = self.entry_top_unpinned
        scoped = replace(self.scope, note_prefixes=("briefs",))
        with self.subTest("scope"):
            self.assertEqual(check_entry(entry, store, scoped).reason, "out_of_scope")
            self.assertNotIn(("read", VAULT, source), store.calls)
        with self.subTest("depth"):
            result = check_entry(entry, store, self.scope, limits=TraversalLimits(max_depth=0))
            self.assertEqual(result.reason, "depth_limit")
            self.assertNotIn(("read", VAULT, source), store.calls)
        with self.subTest("retraction"):
            self.assertEqual(check_entry(entry, store, self.scope).reason, "support_superseded")
        with self.subTest("pin"):
            capture = capture_support(entry.target.as_ref(), InMemoryEvidence(self.docs, links), self.scope)
            self.assertTrue(capture.ok)
            edge = SupportEdge(NoteRef(VAULT, source), entry.target.as_ref())
            self.assertEqual(capture.support_edges, (edge,))
            pin = PinnedNote(VAULT, source, self.other.location.checksum)
            self.assertEqual(capture.support_pins, (pin,))
            pinned = replace(entry, support_edges=capture.support_edges, support_pins=capture.support_pins)
            self.assertEqual(check_entry(pinned, store, self.scope).reason, "support_superseded")

    def test_asymmetric_replacement_span_cannot_hide_behind_whole_note(self):
        g, c = "notes/grandparent.md", "notes/correction.md"
        docs = dict(self.docs)
        docs[(VAULT, c)] = self.correction
        links = dict(self.links)
        links[(VAULT, g)] = (make_link(VAULT, c, VAULT, g, "supersedes"),)
        accepted = AcceptedReplacement(NoteRef(VAULT, g),
                                       PinnedNote(VAULT, c, self.correction.location.checksum))
        entry = replace(self.entry_top_unpinned, accepted_replacements=(accepted,))
        for line in (1, 99):
            with self.subTest(line=line):
                links[(VAULT, c)] = (make_link(VAULT, c, VAULT, g, "supersedes",
                                               src_lines=(line, line)),)
                result = check_entry(entry, InMemoryEvidence(docs, links), self.scope)
                if line == 1:
                    self.assertTrue(result.eligible)
                else:
                    self.assertEqual((result.status, result.reason, result.reapproval_required),
                                     (Eligibility.INDETERMINATE, "partial_evidence", False))

    def test_capture_rejects_conflicting_replacement_checksums_in_either_order(self):
        g, c = "notes/grandparent.md", "notes/correction.md"
        docs = dict(self.docs)
        docs[(VAULT, c)] = self.correction
        links = dict(self.links)
        links[(VAULT, g)] = (make_link(VAULT, c, VAULT, g, "supersedes"),)
        good = AcceptedReplacement(NoteRef(VAULT, g),
                                   PinnedNote(VAULT, c, self.correction.location.checksum))
        bad = AcceptedReplacement(NoteRef(VAULT, g), PinnedNote(VAULT, c, "sha256:wrong"))
        scoped_bad = replace(bad, superseded=NoteRef(VAULT, g, line=1))
        for index, approvals in enumerate(((bad, good), (good, bad), (good, scoped_bad))):
            with self.subTest(order=index):
                store = TrackingEvidence(docs, links)
                with self.assertRaisesRegex(ValueError, "conflicting checksums"):
                    capture_support(self.entry_top_unpinned.target.as_ref(), store, self.scope,
                                    accepted_replacements=approvals)
                self.assertEqual(store.calls, [])

    def test_out_of_bounds_numeric_back_edges_are_partial_before_cycle_detection(self):
        top, parent = "briefs/top.md", "notes/parent.md"
        entry = ApprovedEntry("numeric", replace(self.entry_top_unpinned.target, line=1))
        for source in (top, parent):
            with self.subTest(source=source):
                links = dict(self.links)
                links[(VAULT, source)] = (make_link(VAULT, source, VAULT, top, "cites",
                                                    src_lines=(1, 1), dst_lines=(1, 99)),)
                result = check_entry(entry, InMemoryEvidence(self.docs, links), self.scope)
                self.assertEqual((result.status, result.evidence, result.reason, result.reapproval_required),
                                 (Eligibility.INDETERMINATE, EvidenceState.PARTIAL, "partial_evidence", False))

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

    def test_recognized_kinds_honored_with_custom_names_and_conflicts_fail_closed(self):
        # Blocker 5 regression: kind="correction" with unfamiliar name must still invalidate;
        # kind="citation" with unfamiliar name must still traverse; conflicting kind/name fails closed.
        docs = dict(self.docs)
        docs[(VAULT, "notes/correction.md")] = self.correction

        links_kind_rep = dict(self.links)
        links_kind_rep[(VAULT, "notes/grandparent.md")] = (
            make_link(VAULT, "notes/correction.md", VAULT, "notes/grandparent.md",
                      name="measurement_update", kind="correction"),
        )
        res_rep = check_entry(
            self.entry_top_unpinned, InMemoryEvidence(docs, links_kind_rep), self.scope,
        )
        self.assertEqual((res_rep.status, res_rep.reason, res_rep.failure_depth),
                         (Eligibility.INVALIDATED, "support_superseded", 2))

        # kind="citation" with custom name must traverse into retracted target.
        bad_leaf = make_doc(VAULT, "notes/bad-leaf.md", "Bad.", superseded=(Superseded(1, ()),))
        docs_cit = dict(self.docs)
        docs_cit[(VAULT, "notes/bad-leaf.md")] = bad_leaf
        links_cit = dict(self.links)
        links_cit[(VAULT, "notes/grandparent.md")] = (
            make_link(VAULT, "notes/grandparent.md", VAULT, "notes/bad-leaf.md",
                      name="primary_source", kind="citation"),
        )
        res_cit = check_entry(
            self.entry_top_unpinned, InMemoryEvidence(docs_cit, links_cit), self.scope,
        )
        self.assertEqual((res_cit.status, res_cit.reason, res_cit.failure_depth),
                         (Eligibility.INVALIDATED, "support_superseded", 3))

        # Conflicting kind="citation" + name="supersedes" fails closed as partial_evidence.
        links_conflict = dict(self.links)
        links_conflict[(VAULT, "notes/grandparent.md")] = (
            make_link(VAULT, "notes/correction.md", VAULT, "notes/grandparent.md",
                      name="supersedes", kind="citation"),
        )
        res_conf = check_entry(
            self.entry_top_unpinned, InMemoryEvidence(docs, links_conflict), self.scope,
        )
        self.assertEqual((res_conf.status, res_conf.evidence, res_conf.reason),
                         (Eligibility.INDETERMINATE, EvidenceState.PARTIAL, "partial_evidence"))

        # B2 regression: contradictory directional replacement (kind="supersedes" +
        # name="superseded_by") fails closed in BOTH endpoint orientations.
        for src, dst in (("notes/correction.md", "notes/grandparent.md"),
                         ("notes/grandparent.md", "notes/correction.md")):
            with self.subTest(src=src, dst=dst):
                links_dir = dict(self.links)
                links_dir[(VAULT, "notes/grandparent.md")] = (
                    make_link(VAULT, src, VAULT, dst, name="superseded_by", kind="supersedes"),
                )
                res_dir = check_entry(
                    self.entry_top_unpinned, InMemoryEvidence(docs, links_dir), self.scope,
                )
                self.assertEqual((res_dir.status, res_dir.evidence, res_dir.reason),
                                 (Eligibility.INDETERMINATE, EvidenceState.PARTIAL, "partial_evidence"))

    def test_grandparent_superseded_in_document_metadata_and_inverse_link(self):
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

    def test_support_graph_addition_removal_empty_pin_and_line_shift(self):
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

        # Finding 6a: explicitly pinned empty support graph detects first added dependency.
        leaf = make_doc(VAULT, "briefs/leaf.md", "Standalone note.")
        leaf_store = InMemoryEvidence({(VAULT, "briefs/leaf.md"): leaf})
        cap_leaf = capture_support(NoteRef(VAULT, "briefs/leaf.md"), leaf_store, self.scope)
        self.assertTrue(cap_leaf.ok)
        self.assertEqual(cap_leaf.support_pins, ())
        self.assertEqual(cap_leaf.support_edges, ())
        entry_leaf = ApprovedEntry(
            "brief-leaf",
            cap_leaf.target,
            support_pins=cap_leaf.support_pins,
            support_edges=cap_leaf.support_edges,
        )
        self.assertTrue(check_entry(entry_leaf, leaf_store, self.scope).eligible)
        leaf_with_dep = InMemoryEvidence(
            {(VAULT, "briefs/leaf.md"): leaf, (VAULT, "notes/extra.md"): extra},
            {(VAULT, "briefs/leaf.md"): (
                make_link(VAULT, "briefs/leaf.md", VAULT, "notes/extra.md", "cites"),
            )},
        )
        res_leaf = check_entry(entry_leaf, leaf_with_dep, self.scope)
        self.assertEqual((res_leaf.status, res_leaf.reason),
                         (Eligibility.INVALIDATED, "support_changed"))

        # Finding 6b: citation moves from grandparent line 1 to line 2 (while line 1 is retracted,
        # all checksums unchanged) -> detected via captured support_edges!
        gp_two = make_doc(VAULT, "notes/gp2.md", "Line 1 original.\nLine 2 alternate.")
        docs_shift = {
            (VAULT, "briefs/top.md"): self.top,
            (VAULT, "notes/parent.md"): self.parent,
            (VAULT, "notes/gp2.md"): gp_two,
        }
        links_l1 = {
            (VAULT, "briefs/top.md"): (
                make_link(VAULT, "briefs/top.md", VAULT, "notes/parent.md", "cites"),
            ),
            (VAULT, "notes/parent.md"): (
                make_link(VAULT, "notes/parent.md", VAULT, "notes/gp2.md", "cites",
                          dst_lines=(1, 1)),
            ),
        }
        store_l1 = InMemoryEvidence(docs_shift, links_l1)
        cap_l1 = capture_support(NoteRef(VAULT, "briefs/top.md"), store_l1, self.scope)
        self.assertTrue(cap_l1.ok)
        entry_l1 = ApprovedEntry(
            "brief-l1", cap_l1.target,
            support_pins=cap_l1.support_pins, support_edges=cap_l1.support_edges,
        )
        self.assertTrue(check_entry(entry_l1, store_l1, self.scope).eligible)

        docs_l2 = dict(docs_shift)
        docs_l2[(VAULT, "notes/gp2.md")] = replace(gp_two, superseded=(Superseded(1, ()),))
        links_l2 = dict(links_l1)
        links_l2[(VAULT, "notes/parent.md")] = (
            make_link(VAULT, "notes/parent.md", VAULT, "notes/gp2.md", "cites",
                      dst_lines=(2, 2)),
        )
        res_shift = check_entry(entry_l1, InMemoryEvidence(docs_l2, links_l2), self.scope)
        self.assertEqual((res_shift.status, res_shift.reason),
                         (Eligibility.INVALIDATED, "support_changed"))

    def test_independent_evidence_and_non_dependency_relations_stay_eligible(self):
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
        docs = dict(self.docs)
        docs[(VAULT, "briefs/top.md")] = make_doc(VAULT, "briefs/top.md", "Modified top.")
        res = check_entry(self.entry_top_pinned, InMemoryEvidence(docs, self.links), self.scope)
        self.assertEqual((res.status, res.reason, res.failure_depth),
                         (Eligibility.INVALIDATED, "target_changed", 0))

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

        entry_line = ApprovedEntry(
            "brief-line",
            PinnedNote(VAULT, "briefs/top.md", self.top.location.checksum, line=5),
        )
        res_line = check_entry(entry_line, self.store, self.scope)
        self.assertEqual((res_line.status, res_line.reason, res_line.failure_depth),
                         (Eligibility.INVALIDATED, "target_line_missing", 0))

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

        entry_rev = ApprovedEntry("brief-rev", self.entry_top_pinned.target, revoked=True)
        res_rev = check_entry(entry_rev, self.store, self.scope, now=50)
        self.assertEqual((res_rev.status, res_rev.reason), (Eligibility.INVALIDATED, "review_revoked"))

    def test_pinned_line_ids_require_authoritative_verification(self):
        # Finding 7 regression: pinned line_id cannot silently pass without authoritative proof.
        note = make_doc(VAULT, "briefs/obs.md", "# Header\nObs one.\nObs two.")
        entry_missing = ApprovedEntry(
            "obs-missing",
            PinnedNote(VAULT, "briefs/obs.md", note.location.checksum, line_id="missing-obs"),
        )
        entry_ok = ApprovedEntry(
            "obs-ok",
            PinnedNote(VAULT, "briefs/obs.md", note.location.checksum, line_id="obs-2"),
        )

        # Without line_id resolution support -> fails closed as indeterminate/partial.
        no_resolver = InMemoryEvidence({(VAULT, "briefs/obs.md"): note})
        res_unverified = check_entry(entry_missing, no_resolver, self.scope)
        self.assertEqual((res_unverified.status, res_unverified.evidence, res_unverified.reason),
                         (Eligibility.INDETERMINATE, EvidenceState.PARTIAL, "partial_evidence"))

        # With authoritative line_id resolution -> valid line_id passes, missing invalidates.
        with_resolver = InMemoryEvidence(
            {(VAULT, "briefs/obs.md"): note},
            line_ids={(VAULT, "briefs/obs.md"): {"obs-2": 2}},
        )
        self.assertTrue(check_entry(entry_ok, with_resolver, self.scope).eligible)
        res_absent = check_entry(entry_missing, with_resolver, self.scope)
        self.assertEqual((res_absent.status, res_absent.reason),
                         (Eligibility.INVALIDATED, "target_line_missing"))

        # Resolved line_id also honors line-specific Document.superseded!
        sup_note = replace(note, superseded=(Superseded(2, ()),))
        sup_store = InMemoryEvidence(
            {(VAULT, "briefs/obs.md"): sup_note},
            line_ids={(VAULT, "briefs/obs.md"): {"obs-2": 2}},
        )
        res_sup = check_entry(entry_ok, sup_store, self.scope)
        self.assertEqual((res_sup.status, res_sup.reason),
                         (Eligibility.INVALIDATED, "target_superseded"))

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

    def test_restoration_after_review_and_disappeared_replacement_invalidation(self):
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
        links[(VAULT, "notes/correction.md")] = (
            make_link(VAULT, "notes/correction.md", VAULT, "notes/grandparent.md", "supersedes"),
        )
        corrected_store = InMemoryEvidence(docs, links)

        self.assertEqual(
            check_entry(self.entry_top_pinned, corrected_store, self.scope).reason,
            "support_superseded",
        )

        # Path A: Re-approve unchanged top note acknowledging correction@checksum.
        accepted = (
            AcceptedReplacement(
                superseded=NoteRef(VAULT, "notes/grandparent.md"),
                replacement=PinnedNote(
                    VAULT, "notes/correction.md", self.correction.location.checksum,
                ),
            ),
        )
        reapproved = ApprovedEntry(
            "brief-top",
            self.entry_top_pinned.target,
            support_pins=self.entry_top_pinned.support_pins,
            accepted_replacements=accepted,
        )
        restored = check_entry(reapproved, corrected_store, self.scope)
        self.assertTrue(restored.eligible)
        self.assertEqual(restored.checked_nodes, 4)
        self.assertEqual(restored.max_depth_reached, 3)

        # Blocker 1 regression: if the correction / supersession disappears, reapproved
        # entry MUST be invalidated (not silently eligible against the old store)!
        res_disappeared = check_entry(reapproved, self.store, self.scope)
        self.assertEqual((res_disappeared.status, res_disappeared.reason),
                         (Eligibility.INVALIDATED, "support_changed"))

        # Also invalidated if the correction note loses visibility/access.
        docs_lost_corr = dict(docs)
        docs_lost_corr[(VAULT, "notes/correction.md")] = Denied("refused", "read")
        res_lost = check_entry(reapproved, InMemoryEvidence(docs_lost_corr, links), self.scope)
        self.assertEqual((res_lost.status, res_lost.reason, res_lost.failure_depth),
                         (Eligibility.INVALIDATED, "support_inaccessible", 3))

        # If the accepted replacement itself is later edited -> withheld again.
        docs_edited = dict(docs)
        docs_edited[(VAULT, "notes/correction.md")] = make_doc(
            VAULT, "notes/correction.md", "Correction edited again.",
        )
        res_edit = check_entry(reapproved, InMemoryEvidence(docs_edited, links), self.scope)
        self.assertEqual((res_edit.status, res_edit.reason, res_edit.failure_depth),
                         (Eligibility.INVALIDATED, "support_changed", 3))

        # If a newer note supersedes the accepted replacement -> withheld again.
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

        # If a second unreviewed replacement also targets grandparent -> withheld.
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
        entry_v2 = ApprovedEntry(
            "brief-top", cap_v2.target,
            support_pins=cap_v2.support_pins, support_edges=cap_v2.support_edges,
        )
        self.assertTrue(check_entry(entry_v2, store_v2, self.scope).eligible)

    def test_line_specific_approval_cannot_authorize_different_superseded_line(self):
        # Blocker 2 regression: approving correction C for line 1 must NOT authorize Superseded(2, (C,)).
        gp = make_doc(
            VAULT, "notes/grandparent.md", "Line 1.\nLine 2.",
            superseded=(Superseded(2, (Location(note="notes/correction.md", vault=VAULT),)),),
        )
        docs = dict(self.docs)
        docs[(VAULT, "notes/grandparent.md")] = gp
        docs[(VAULT, "notes/correction.md")] = self.correction
        entry_line1_approved = ApprovedEntry(
            "brief-top",
            self.entry_top_unpinned.target,
            accepted_replacements=(
                AcceptedReplacement(
                    superseded=NoteRef(VAULT, "notes/grandparent.md", line=1),
                    replacement=PinnedNote(
                        VAULT, "notes/correction.md", self.correction.location.checksum,
                    ),
                ),
            ),
        )
        res = check_entry(entry_line1_approved, InMemoryEvidence(docs, self.links), self.scope)
        self.assertEqual((res.status, res.reason, res.failure_depth),
                         (Eligibility.INVALIDATED, "support_superseded", 2))

        # Approving line 2 specifically DOES match Superseded(2, (C,)).
        entry_line2_approved = ApprovedEntry(
            "brief-top",
            self.entry_top_unpinned.target,
            accepted_replacements=(
                AcceptedReplacement(
                    superseded=NoteRef(VAULT, "notes/grandparent.md", line=2),
                    replacement=PinnedNote(
                        VAULT, "notes/correction.md", self.correction.location.checksum,
                    ),
                ),
            ),
        )
        self.assertTrue(
            check_entry(entry_line2_approved, InMemoryEvidence(docs, self.links), self.scope).eligible
        )

    def test_line_id_replacement_does_not_suppress_unrelated_live_dependencies(self):
        # Blocker 3 + B3 regression: authoritative line_id reconciliation on replacement
        # and dependency endpoints.
        gp = make_doc(VAULT, "notes/grandparent.md", "Obs 1.\nObs 2.")
        live_retracted = make_doc(
            VAULT, "notes/live.md", "Retracted source.", superseded=(Superseded(1, ()),),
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
                make_link(VAULT, "notes/correction.md", VAULT, "notes/grandparent.md",
                          "supersedes", dst_line_id="obs-1"),
                make_link(VAULT, "notes/grandparent.md", VAULT, "notes/live.md",
                          "cites", src_line_id="obs-2"),
            ),
            (VAULT, "notes/correction.md"): (),
            (VAULT, "notes/live.md"): (),
        }
        entry = ApprovedEntry(
            "brief-top",
            self.entry_top_unpinned.target,
            accepted_replacements=(
                AcceptedReplacement(
                    superseded=NoteRef(VAULT, "notes/grandparent.md", line_id="obs-1"),
                    replacement=PinnedNote(
                        VAULT, "notes/correction.md", self.correction.location.checksum,
                    ),
                ),
            ),
        )
        # With authoritative line_id map: obs-1 -> 1, obs-2 -> 2; obs-2's retracted source is caught.
        auth_store = InMemoryEvidence(
            docs, links,
            line_ids={(VAULT, "notes/grandparent.md"): {"obs-1": 1, "obs-2": 2}},
        )
        res = check_entry(entry, auth_store, self.scope)
        self.assertEqual((res.status, res.reason, res.failure_depth),
                         (Eligibility.INVALIDATED, "support_superseded", 3))

        # Without authoritative line_id map: fails closed as partial_evidence.
        res_no_map = check_entry(entry, InMemoryEvidence(docs, links), self.scope)
        self.assertEqual((res_no_map.status, res_no_map.evidence, res_no_map.reason),
                         (Eligibility.INDETERMINATE, EvidenceState.PARTIAL, "partial_evidence"))

        # B3 failing case: obs-1 maps to line 1, but incoming replacement claims
        # lines=(2, 2) + line_id="obs-1" while line 2 cites retracted live.md -> fails closed!
        links_contradict = dict(links)
        links_contradict[(VAULT, "notes/grandparent.md")] = (
            make_link(VAULT, "notes/correction.md", VAULT, "notes/grandparent.md",
                      "supersedes", dst_lines=(2, 2), dst_line_id="obs-1"),
            make_link(VAULT, "notes/grandparent.md", VAULT, "notes/live.md",
                      "cites", src_lines=(2, 2)),
        )
        store_contradict = InMemoryEvidence(
            docs, links_contradict,
            line_ids={(VAULT, "notes/grandparent.md"): {"obs-1": 1, "obs-2": 2}},
        )
        res_contra = check_entry(entry, store_contradict, self.scope)
        self.assertEqual((res_contra.status, res_contra.evidence, res_contra.reason),
                         (Eligibility.INDETERMINATE, EvidenceState.PARTIAL, "partial_evidence"))

    def test_captured_replacement_edges_detect_partial_disappearance_and_scope_shift(self):
        # B1 regression: both lines of G superseded by C under whole-note approval;
        # if line 1's supersession disappears or shifts scope, entry MUST invalidate.
        gp_two = make_doc(
            VAULT, "notes/grandparent.md", "Line 1.\nLine 2.",
            superseded=(
                Superseded(1, (Location(note="notes/correction.md", vault=VAULT),)),
                Superseded(2, (Location(note="notes/correction.md", vault=VAULT),)),
            ),
        )
        docs_both = dict(self.docs)
        docs_both[(VAULT, "notes/grandparent.md")] = gp_two
        docs_both[(VAULT, "notes/correction.md")] = self.correction
        links_both = dict(self.links)
        links_both[(VAULT, "notes/correction.md")] = ()
        store_both = InMemoryEvidence(docs_both, links_both)

        accepted = (
            AcceptedReplacement(
                superseded=NoteRef(VAULT, "notes/grandparent.md"),
                replacement=PinnedNote(
                    VAULT, "notes/correction.md", self.correction.location.checksum,
                ),
            ),
        )
        cap = capture_support(
            NoteRef(VAULT, "briefs/top.md"), store_both, self.scope,
            accepted_replacements=accepted,
        )
        self.assertTrue(cap.ok)
        entry = ApprovedEntry(
            "brief-both",
            cap.target,
            support_pins=cap.support_pins,
            support_edges=cap.support_edges,
            accepted_replacements=accepted,
        )
        self.assertTrue(check_entry(entry, store_both, self.scope).eligible)

        # Line 1 supersession disappears; line 2 still superseded by C; all checksums unchanged.
        docs_one = dict(docs_both)
        docs_one[(VAULT, "notes/grandparent.md")] = replace(
            gp_two,
            superseded=(Superseded(2, (Location(note="notes/correction.md", vault=VAULT),)),),
        )
        res_drop = check_entry(entry, InMemoryEvidence(docs_one, links_both), self.scope)
        self.assertEqual((res_drop.status, res_drop.reason),
                         (Eligibility.INVALIDATED, "support_changed"))

        # Replacement endpoint scope shifts from whole-note C to line 1 of C.
        corr_two = make_doc(VAULT, "notes/correction.md", "Corr 1.\nCorr 2.",
                            checksum=self.correction.location.checksum)
        docs_shift = dict(docs_both)
        docs_shift[(VAULT, "notes/correction.md")] = corr_two
        docs_shift[(VAULT, "notes/grandparent.md")] = replace(
            gp_two,
            superseded=(
                Superseded(1, (Location(note="notes/correction.md", vault=VAULT, lines=(1, 1)),)),
                Superseded(2, (Location(note="notes/correction.md", vault=VAULT),)),
            ),
        )
        res_shift = check_entry(entry, InMemoryEvidence(docs_shift, links_both), self.scope)
        self.assertEqual((res_shift.status, res_shift.reason),
                         (Eligibility.INVALIDATED, "support_changed"))

    def test_scoped_support_pins_verify_lines_and_line_ids(self):
        # B4 regression: support_pins with line or line_id must be verified on visit.
        entry_bad_line = ApprovedEntry(
            "pin-line",
            self.entry_top_unpinned.target,
            support_pins=(
                PinnedNote(VAULT, "notes/parent.md", self.parent.location.checksum, line=9),
                PinnedNote(VAULT, "notes/grandparent.md", self.grandparent.location.checksum),
            ),
        )
        res_line = check_entry(entry_bad_line, self.store, self.scope)
        self.assertEqual((res_line.status, res_line.reason, res_line.failure_depth),
                         (Eligibility.INVALIDATED, "support_changed", 1))

        entry_bad_lid = ApprovedEntry(
            "pin-lid",
            self.entry_top_unpinned.target,
            support_pins=(
                PinnedNote(VAULT, "notes/parent.md", self.parent.location.checksum,
                           line_id="deleted-obs"),
                PinnedNote(VAULT, "notes/grandparent.md", self.grandparent.location.checksum),
            ),
        )
        # Authoritative map proves deleted-obs is absent -> support_changed.
        store_map = InMemoryEvidence(
            self.docs, self.links,
            line_ids={(VAULT, "notes/parent.md"): {"present-obs": 1}},
        )
        res_lid = check_entry(entry_bad_lid, store_map, self.scope)
        self.assertEqual((res_lid.status, res_lid.reason, res_lid.failure_depth),
                         (Eligibility.INVALIDATED, "support_changed", 1))

        # No line_id resolver -> fails closed as partial_evidence.
        res_unver = check_entry(entry_bad_lid, self.store, self.scope)
        self.assertEqual((res_unver.status, res_unver.evidence, res_unver.reason),
                         (Eligibility.INDETERMINATE, EvidenceState.PARTIAL, "partial_evidence"))

    def test_disjoint_same_note_capture_round_trip_and_line_id_cycle_normalization(self):
        # S2 regression: line 1 cites line 2 of the same note; capture & immediate check succeeds.
        two_line = make_doc(VAULT, "notes/self.md", "Line 1 cites line 2.\nLine 2 standalone.")
        self_links = {
            (VAULT, "notes/self.md"): (
                make_link(VAULT, "notes/self.md", VAULT, "notes/self.md", "cites",
                          src_lines=(1, 1), dst_lines=(2, 2)),
            ),
        }
        self_store = InMemoryEvidence({(VAULT, "notes/self.md"): two_line}, self_links)
        cap = capture_support(NoteRef(VAULT, "notes/self.md", line=1), self_store, self.scope)
        self.assertTrue(cap.ok)
        self.assertEqual(cap.support_pins, ())
        entry = ApprovedEntry(
            "self-roundtrip",
            cap.target,
            support_pins=cap.support_pins,
            support_edges=cap.support_edges,
        )
        self.assertTrue(check_entry(entry, self_store, self.scope).eligible)

        # S3 regression: A line 1 cites A:obs-2, where authoritative map resolves obs-2 -> 2.
        # Must NOT be falsely flagged as cyclic; obs-1 -> 1 IS cyclic.
        lid_links_ok = {
            (VAULT, "notes/self.md"): (
                make_link(VAULT, "notes/self.md", VAULT, "notes/self.md", "cites",
                          src_lines=(1, 1), dst_line_id="obs-2"),
            ),
        }
        lid_store_ok = InMemoryEvidence(
            {(VAULT, "notes/self.md"): two_line},
            lid_links_ok,
            line_ids={(VAULT, "notes/self.md"): {"obs-1": 1, "obs-2": 2}},
        )
        entry_l1 = ApprovedEntry(
            "self-lid-ok",
            PinnedNote(VAULT, "notes/self.md", two_line.location.checksum, line=1),
        )
        self.assertTrue(check_entry(entry_l1, lid_store_ok, self.scope).eligible)

        lid_links_cyc = {
            (VAULT, "notes/self.md"): (
                make_link(VAULT, "notes/self.md", VAULT, "notes/self.md", "cites",
                          src_lines=(1, 1), dst_line_id="obs-1"),
            ),
        }
        lid_store_cyc = InMemoryEvidence(
            {(VAULT, "notes/self.md"): two_line},
            lid_links_cyc,
            line_ids={(VAULT, "notes/self.md"): {"obs-1": 1, "obs-2": 2}},
        )
        res_cyc = check_entry(entry_l1, lid_store_cyc, self.scope)
        self.assertEqual((res_cyc.status, res_cyc.reason),
                         (Eligibility.INVALIDATED, "support_cyclic"))

    def test_line_level_accepted_replacement_still_checks_other_live_lines(self):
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
        self.assertEqual(diamond_store.calls.count(("read", VAULT, "g/d.md")), 1)

        self_store = InMemoryEvidence(
            {(VAULT, "g/a.md"): a},
            {(VAULT, "g/a.md"): (make_link(VAULT, "g/a.md", VAULT, "g/a.md", "cites"),)},
        )
        res_self = check_entry(entry_a, self_store, self.scope)
        self.assertEqual((res_self.status, res_self.reason),
                         (Eligibility.INVALIDATED, "support_cyclic"))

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

    def test_layered_replacement_dag_is_memoized_and_edge_bounded(self):
        # Finding 10 regression: 7 successive replacement layers of 8 shared notes each
        # would cause 8^7 visits without memoizing accepted replacements.
        top = make_doc(VAULT, "dag/top.md", "Top.")
        root = make_doc(VAULT, "dag/root.md", "Root.")
        docs = {(VAULT, "dag/top.md"): top, (VAULT, "dag/root.md"): root}
        links = {
            (VAULT, "dag/top.md"): (make_link(VAULT, "dag/top.md", VAULT, "dag/root.md", "cites"),),
        }
        accepted = []
        layers = []
        for layer in range(7):
            nodes = []
            for idx in range(8):
                name = f"dag/l{layer}_{idx}.md"
                doc = make_doc(VAULT, name, f"Layer {layer} node {idx}.")
                docs[(VAULT, name)] = doc
                nodes.append((name, doc))
            layers.append(nodes)

        # Root superseded by all 8 nodes of layer 0.
        links[(VAULT, "dag/root.md")] = tuple(
            make_link(VAULT, name, VAULT, "dag/root.md", "supersedes")
            for name, _ in layers[0]
        )
        for name, doc in layers[0]:
            accepted.append(AcceptedReplacement(
                NoteRef(VAULT, "dag/root.md"),
                PinnedNote(VAULT, name, doc.location.checksum),
            ))

        # Each node in layer i superseded by all 8 nodes in layer i+1.
        for layer in range(6):
            for src_name, _ in layers[layer]:
                links[(VAULT, src_name)] = tuple(
                    make_link(VAULT, dst_name, VAULT, src_name, "supersedes")
                    for dst_name, _ in layers[layer + 1]
                )
                for dst_name, dst_doc in layers[layer + 1]:
                    accepted.append(AcceptedReplacement(
                        NoteRef(VAULT, src_name),
                        PinnedNote(VAULT, dst_name, dst_doc.location.checksum),
                    ))
        for dst_name, _ in layers[-1]:
            links[(VAULT, dst_name)] = ()

        entry = ApprovedEntry(
            "layered-dag",
            PinnedNote(VAULT, "dag/top.md", top.location.checksum),
            accepted_replacements=tuple(accepted),
        )
        store = InMemoryEvidence(docs, links)
        res = check_entry(entry, store, self.scope)
        self.assertTrue(res.eligible)
        self.assertEqual(res.checked_nodes, 58)
        self.assertEqual(res.max_depth_reached, 8)

        # Tight max_edge_visits cleanly reports traversal_limit without hanging.
        res_lim = check_entry(entry, store, self.scope,
                              limits=TraversalLimits(max_edge_visits=20))
        self.assertEqual((res_lim.status, res_lim.evidence, res_lim.reason),
                         (Eligibility.INDETERMINATE, EvidenceState.PARTIAL, "traversal_limit"))

    def test_huge_span_malformed_depth_cardinality_and_mixed_locations(self):
        # Blocker 4 + B5 + S1 + S4 + Finding 8 regressions.
        top1 = make_doc(VAULT, "m/top1.md", "Single line.")
        top2 = make_doc(VAULT, "m/top2.md", "Single line 2.")
        top3 = make_doc(VAULT, "m/top3.md", "Single line 3.")
        top4 = make_doc(VAULT, "m/top4.md", "Single line 4.")
        top5 = make_doc(
            VAULT, "m/top5.md", "Single line 5.",
            superseded=(Superseded(1, (Location(note="m/corr.md", vault=VAULT),) * 1_000_000),),
        )
        top6 = make_doc(VAULT, "m/top6.md", "Single line 6.")
        top7 = make_doc(VAULT, "m/top7.md", "Single line 7.")
        good = make_doc(VAULT, "m/good.md", "Clean independent note.")
        corr = make_doc(VAULT, "m/corr.md", "Correction.")

        huge_span_link = make_link(
            VAULT, "m/corr.md", VAULT, "m/top1.md", "supersedes",
            dst_lines=(1, 2147483647),
        )
        bad_tuple_link = Link(
            kind="relation",
            source=Location(note="m/top2.md", vault=VAULT),
            target=Location(note="m/corr.md", vault=VAULT, lines=(1,)),
            depth=1,
            name="cites",
            actor="agent:synthetic",
        )
        bad_type_link = Link(
            kind="relation",
            source=Location(note="m/top3.md", vault=VAULT),
            target=Location(note=123, vault=VAULT),
            depth=1,
            name="cites",
            actor="agent:synthetic",
        )
        # B5: unexpected depth=2 in a depth-1 response must NOT be silently ignored.
        bad_depth_link = make_link(
            VAULT, "m/corr.md", VAULT, "m/top4.md", "supersedes", depth=2,
        )
        # S1: oversized link page (> page_limit) fails closed as partial_evidence.
        oversized_page = (
            LinkPage(
                links=(make_link(VAULT, "m/top6.md", VAULT, "m/corr.md", "cites"),) * 5,
                more=False, cursor=None, cut=False,
            ),
        )
        # S1: duplicate edges still charge raw budget (max_edge_visits=3 < 4).
        dup_links = (make_link(VAULT, "m/top7.md", VAULT, "m/corr.md", "cites"),) * 4

        store = InMemoryEvidence(
            {
                (VAULT, "m/top1.md"): top1,
                (VAULT, "m/top2.md"): top2,
                (VAULT, "m/top3.md"): top3,
                (VAULT, "m/top4.md"): top4,
                (VAULT, "m/top5.md"): top5,
                (VAULT, "m/top6.md"): top6,
                (VAULT, "m/top7.md"): top7,
                (VAULT, "m/good.md"): good,
                (VAULT, "m/corr.md"): corr,
            },
            {
                (VAULT, "m/top1.md"): (huge_span_link,),
                (VAULT, "m/top2.md"): (bad_tuple_link,),
                (VAULT, "m/top3.md"): (bad_type_link,),
                (VAULT, "m/top4.md"): (bad_depth_link,),
                (VAULT, "m/top5.md"): (),
                (VAULT, "m/top6.md"): oversized_page,
                (VAULT, "m/top7.md"): dup_links,
                (VAULT, "m/good.md"): (),
            },
        )
        entries = (
            ApprovedEntry("huge-span", PinnedNote(VAULT, "m/top1.md", top1.location.checksum)),
            ApprovedEntry("bad-tuple", PinnedNote(VAULT, "m/top2.md", top2.location.checksum)),
            ApprovedEntry("bad-type", PinnedNote(VAULT, "m/top3.md", top3.location.checksum)),
            ApprovedEntry("bad-depth", PinnedNote(VAULT, "m/top4.md", top4.location.checksum)),
            ApprovedEntry("million-sup", PinnedNote(VAULT, "m/top5.md", top5.location.checksum)),
            ApprovedEntry("over-page", PinnedNote(VAULT, "m/top6.md", top6.location.checksum)),
            ApprovedEntry("dup-budget", PinnedNote(VAULT, "m/top7.md", top7.location.checksum)),
            ApprovedEntry("good-ind", PinnedNote(VAULT, "m/good.md", good.location.checksum)),
        )
        report = check_entries(
            entries, store, self.scope,
            limits=TraversalLimits(page_limit=4, max_edge_visits=3),
        )
        self.assertEqual(report.eligible_ids, ("good-ind",))
        self.assertEqual(report.by_id("huge-span").reason, "partial_evidence")
        self.assertEqual(report.by_id("bad-tuple").reason, "evidence_unavailable")
        self.assertEqual(report.by_id("bad-type").reason, "evidence_unavailable")
        self.assertEqual(report.by_id("bad-depth").reason, "partial_evidence")
        self.assertEqual(report.by_id("million-sup").reason, "traversal_limit")
        self.assertEqual(report.by_id("over-page").reason, "partial_evidence")
        self.assertEqual(report.by_id("dup-budget").reason, "traversal_limit")

        # S4 regression: mixed note + repo location rejected on BOTH dependency and
        # replacement endpoints without traversing the note.
        mixed_loc = Location(note="m/corr.md", vault=VAULT, repo="sample/other", path="src/x.py")
        dep_mixed_store = TrackingEvidence(
            {(VAULT, "m/top1.md"): top1, (VAULT, "m/corr.md"): corr},
            {(VAULT, "m/top1.md"): (Link(
                kind="relation", source=Location(note="m/top1.md", vault=VAULT),
                target=mixed_loc, depth=1, name="cites", actor="agent:synthetic",
            ),)},
        )
        repo_scope = Scope(vaults=frozenset({VAULT}), repositories=frozenset({"sample/allowed"}))
        res_dep_mix = check_entry(
            ApprovedEntry("mix-dep", PinnedNote(VAULT, "m/top1.md", top1.location.checksum)),
            dep_mixed_store, repo_scope,
        )
        self.assertEqual((res_dep_mix.status, res_dep_mix.evidence, res_dep_mix.reason),
                         (Eligibility.INDETERMINATE, EvidenceState.PARTIAL, "partial_evidence"))
        self.assertNotIn(("read", VAULT, "m/corr.md"), dep_mixed_store.calls)

        parent = make_doc(VAULT, "m/parent.md", "Parent.")
        rep_mixed_store = TrackingEvidence(
            {(VAULT, "m/top1.md"): top1, (VAULT, "m/parent.md"): parent, (VAULT, "m/corr.md"): corr},
            {
                (VAULT, "m/top1.md"): (make_link(VAULT, "m/top1.md", VAULT, "m/parent.md", "cites"),),
                (VAULT, "m/parent.md"): (Link(
                    kind="relation", source=mixed_loc,
                    target=Location(note="m/parent.md", vault=VAULT),
                    depth=1, name="supersedes", actor="agent:synthetic",
                ),),
            },
        )
        entry_rep_mix = ApprovedEntry(
            "mix-rep",
            PinnedNote(VAULT, "m/top1.md", top1.location.checksum),
            accepted_replacements=(
                AcceptedReplacement(
                    NoteRef(VAULT, "m/parent.md"),
                    PinnedNote(VAULT, "m/corr.md", corr.location.checksum),
                ),
            ),
        )
        res_rep_mix = check_entry(entry_rep_mix, rep_mixed_store, repo_scope)
        self.assertEqual((res_rep_mix.status, res_rep_mix.evidence, res_rep_mix.reason),
                         (Eligibility.INDETERMINATE, EvidenceState.PARTIAL, "partial_evidence"))
        self.assertNotIn(("read", VAULT, "m/corr.md"), rep_mixed_store.calls)

        # S6 also for mixed location inside Document.superseded.by (without links).
        sup_mixed_store = TrackingEvidence(
            {
                (VAULT, "m/top1.md"): top1,
                (VAULT, "m/parent.md"): replace(parent, superseded=(Superseded(1, (mixed_loc,)),)),
                (VAULT, "m/corr.md"): corr,
            },
            {(VAULT, "m/top1.md"): (make_link(VAULT, "m/top1.md", VAULT, "m/parent.md", "cites"),)},
        )
        res_sup_mix = check_entry(
            ApprovedEntry("sup-mix", PinnedNote(VAULT, "m/top1.md", top1.location.checksum)),
            sup_mixed_store, repo_scope,
        )
        self.assertEqual((res_sup_mix.status, res_sup_mix.evidence, res_sup_mix.reason),
                         (Eligibility.INDETERMINATE, EvidenceState.PARTIAL, "partial_evidence"))
        self.assertNotIn(("read", VAULT, "m/corr.md"), sup_mixed_store.calls)

    def test_round3_regressions_reconciliation_coverage_flags_lazy_and_outage(self):
        # B1: matching Document.location.line_id with lines=None must NOT bypass resolver.
        two = make_doc(VAULT, "r3/note.md", "Line 1.\nLine 2.", line_id="obs-1", lines=None)
        corr = make_doc(VAULT, "r3/corr.md", "Correction.")
        b1_store = InMemoryEvidence(
            {(VAULT, "r3/note.md"): two, (VAULT, "r3/corr.md"): corr},
            {(VAULT, "r3/note.md"): (
                make_link(VAULT, "r3/corr.md", VAULT, "r3/note.md", "supersedes",
                          dst_lines=(2, 2), dst_line_id="obs-1"),
            )},
            line_ids={(VAULT, "r3/note.md"): {"obs-1": 1}},
        )
        b1_entry = ApprovedEntry(
            "b1-entry", PinnedNote(VAULT, "r3/note.md", two.location.checksum, line=1),
        )
        res_b1 = check_entry(b1_entry, b1_store, self.scope)
        self.assertEqual((res_b1.status, res_b1.evidence, res_b1.reason),
                         (Eligibility.INDETERMINATE, EvidenceState.PARTIAL, "partial_evidence"))

        # B2: partially superseded multi-line dependency (lines=(1, 2), line_id="obs-1")
        # must NOT be skipped when only obs-1 (line 1) is superseded.
        top = make_doc(VAULT, "r3/top.md", "Top.")
        gp = make_doc(VAULT, "r3/gp.md", "Line 1.\nLine 2.")
        retracted = make_doc(VAULT, "r3/bad.md", "Bad.", superseded=(Superseded(1, ()),))
        b2_store = InMemoryEvidence(
            {(VAULT, "r3/top.md"): top, (VAULT, "r3/gp.md"): gp,
             (VAULT, "r3/corr.md"): corr, (VAULT, "r3/bad.md"): retracted},
            {
                (VAULT, "r3/top.md"): (make_link(VAULT, "r3/top.md", VAULT, "r3/gp.md", "cites"),),
                (VAULT, "r3/gp.md"): (
                    make_link(VAULT, "r3/corr.md", VAULT, "r3/gp.md", "supersedes",
                              dst_line_id="obs-1"),
                    make_link(VAULT, "r3/gp.md", VAULT, "r3/bad.md", "cites",
                              src_lines=(1, 2), src_line_id="obs-1"),
                ),
            },
            line_ids={(VAULT, "r3/gp.md"): {"obs-1": 1}},
        )
        b2_entry = ApprovedEntry(
            "b2-entry",
            PinnedNote(VAULT, "r3/top.md", top.location.checksum),
            accepted_replacements=(
                AcceptedReplacement(
                    NoteRef(VAULT, "r3/gp.md", line_id="obs-1"),
                    PinnedNote(VAULT, "r3/corr.md", corr.location.checksum),
                ),
            ),
        )
        res_b2 = check_entry(b2_entry, b2_store, self.scope)
        self.assertEqual((res_b2.status, res_b2.reason),
                         (Eligibility.INVALIDATED, "support_superseded"))

        # B3: ID-only approval for G:obs-1 (line 1) must NOT authorize broader (1, 2) supersession.
        b3_store = InMemoryEvidence(
            {(VAULT, "r3/top.md"): top, (VAULT, "r3/gp.md"): gp,
             (VAULT, "r3/corr.md"): corr, (VAULT, "r3/bad.md"): retracted},
            {
                (VAULT, "r3/top.md"): (make_link(VAULT, "r3/top.md", VAULT, "r3/gp.md", "cites"),),
                (VAULT, "r3/gp.md"): (
                    make_link(VAULT, "r3/corr.md", VAULT, "r3/gp.md", "supersedes",
                              dst_lines=(1, 2), dst_line_id="obs-1"),
                    make_link(VAULT, "r3/gp.md", VAULT, "r3/bad.md", "cites",
                              src_lines=(2, 2)),
                ),
            },
            line_ids={(VAULT, "r3/gp.md"): {"obs-1": 1}},
        )
        res_b3 = check_entry(b2_entry, b3_store, self.scope)
        self.assertEqual((res_b3.status, res_b3.reason),
                         (Eligibility.INVALIDATED, "support_superseded"))

        # B4: captured destination & target resolved line scopes detect resolver remapping.
        b4_docs = {(VAULT, "r3/top.md"): top, (VAULT, "r3/gp.md"): gp}
        b4_links = {
            (VAULT, "r3/top.md"): (
                make_link(VAULT, "r3/top.md", VAULT, "r3/gp.md", "cites", dst_line_id="obs-x"),
            ),
        }
        b4_store_v1 = InMemoryEvidence(
            b4_docs, b4_links,
            line_ids={(VAULT, "r3/top.md"): {"top-1": 1}, (VAULT, "r3/gp.md"): {"obs-x": 1}},
        )
        cap_b4 = capture_support(NoteRef(VAULT, "r3/top.md", line_id="top-1"), b4_store_v1, self.scope)
        self.assertTrue(cap_b4.ok)
        self.assertEqual(cap_b4.target.line, 1)
        b4_entry = ApprovedEntry(
            "b4-entry", cap_b4.target,
            support_pins=cap_b4.support_pins, support_edges=cap_b4.support_edges,
        )
        self.assertTrue(check_entry(b4_entry, b4_store_v1, self.scope).eligible)

        # Remap obs-x from line 1 to line 2 and retract line 1; checksums & links unchanged.
        b4_docs_v2 = dict(b4_docs)
        b4_docs_v2[(VAULT, "r3/gp.md")] = replace(gp, superseded=(Superseded(1, ()),))
        b4_store_v2 = InMemoryEvidence(
            b4_docs_v2, b4_links,
            line_ids={(VAULT, "r3/top.md"): {"top-1": 1}, (VAULT, "r3/gp.md"): {"obs-x": 2}},
        )
        res_b4 = check_entry(b4_entry, b4_store_v2, self.scope)
        self.assertEqual((res_b4.status, res_b4.reason),
                         (Eligibility.INVALIDATED, "support_changed"))

        # B5: empty/invalid vault or non-incident edge on link page fails closed as partial_evidence.
        empty_vault_link = Link(
            kind="relation",
            source=Location(note="r3/corr.md", vault=VAULT),
            target=Location(note="r3/gp.md", vault=""),
            depth=1, name="supersedes", actor="agent:synthetic",
        )
        b5_store = InMemoryEvidence(
            {(VAULT, "r3/top.md"): top, (VAULT, "r3/gp.md"): gp},
            {
                (VAULT, "r3/top.md"): (make_link(VAULT, "r3/top.md", VAULT, "r3/gp.md", "cites"),),
                (VAULT, "r3/gp.md"): (empty_vault_link,),
            },
        )
        res_b5 = check_entry(
            ApprovedEntry("b5-entry", PinnedNote(VAULT, "r3/top.md", top.location.checksum)),
            b5_store, self.scope,
        )
        self.assertEqual((res_b5.status, res_b5.evidence, res_b5.reason),
                         (Eligibility.INDETERMINATE, EvidenceState.PARTIAL, "partial_evidence"))

        # S1: scoped support pin for G line 1 must fail when citation moved to G line 2
        # (even with support_edges=None and G line 1 retracted).
        s1_docs = {
            (VAULT, "r3/top.md"): top,
            (VAULT, "r3/gp.md"): replace(gp, superseded=(Superseded(1, ()),)),
        }
        s1_links = {
            (VAULT, "r3/top.md"): (
                make_link(VAULT, "r3/top.md", VAULT, "r3/gp.md", "cites", dst_lines=(2, 2)),
            ),
        }
        s1_entry = ApprovedEntry(
            "s1-entry",
            PinnedNote(VAULT, "r3/top.md", top.location.checksum),
            support_pins=(PinnedNote(VAULT, "r3/gp.md", gp.location.checksum, line=1),),
            support_edges=None,
        )
        res_s1 = check_entry(s1_entry, InMemoryEvidence(s1_docs, s1_links), self.scope)
        self.assertEqual((res_s1.status, res_s1.reason),
                         (Eligibility.INVALIDATED, "support_changed"))

        # S2: equivalent numeric vs ID-only replacement destinations match in both directions.
        corr_two = make_doc(VAULT, "r3/corr2.md", "Corr 1.\nCorr 2.")
        s2_docs = {(VAULT, "r3/top.md"): top, (VAULT, "r3/gp.md"): gp, (VAULT, "r3/corr2.md"): corr_two}
        s2_lids = {(VAULT, "r3/corr2.md"): {"corr-2": 2}}
        # Direction 1: numeric approval (line=2) vs observed ID-only (line_id="corr-2").
        s2_links_id = {
            (VAULT, "r3/top.md"): (make_link(VAULT, "r3/top.md", VAULT, "r3/gp.md", "cites"),),
            (VAULT, "r3/gp.md"): (
                make_link(VAULT, "r3/corr2.md", VAULT, "r3/gp.md", "supersedes",
                          src_line_id="corr-2"),
            ),
        }
        s2_entry_num = ApprovedEntry(
            "s2-num",
            PinnedNote(VAULT, "r3/top.md", top.location.checksum),
            accepted_replacements=(
                AcceptedReplacement(
                    NoteRef(VAULT, "r3/gp.md"),
                    PinnedNote(VAULT, "r3/corr2.md", corr_two.location.checksum, line=2),
                ),
            ),
        )
        self.assertTrue(
            check_entry(s2_entry_num, InMemoryEvidence(s2_docs, s2_links_id, line_ids=s2_lids),
                        self.scope).eligible
        )
        # Direction 2: ID-only approval (line_id="corr-2") vs observed numeric (lines=(2, 2)).
        s2_links_num = {
            (VAULT, "r3/top.md"): (make_link(VAULT, "r3/top.md", VAULT, "r3/gp.md", "cites"),),
            (VAULT, "r3/gp.md"): (
                make_link(VAULT, "r3/corr2.md", VAULT, "r3/gp.md", "supersedes",
                          src_lines=(2, 2)),
            ),
        }
        s2_entry_id = ApprovedEntry(
            "s2-id",
            PinnedNote(VAULT, "r3/top.md", top.location.checksum),
            accepted_replacements=(
                AcceptedReplacement(
                    NoteRef(VAULT, "r3/gp.md"),
                    PinnedNote(VAULT, "r3/corr2.md", corr_two.location.checksum, line_id="corr-2"),
                ),
            ),
        )
        self.assertTrue(
            check_entry(s2_entry_id, InMemoryEvidence(s2_docs, s2_links_num, line_ids=s2_lids),
                        self.scope).eligible
        )

        # S3: non-boolean completeness flags fail closed (never treated as falsy complete).
        s3_pages = (
            LinkPage(links=(), more=None, cursor="next", cut=False),
            LinkPage(
                links=(make_link(VAULT, "r3/corr.md", VAULT, "r3/top.md", "supersedes"),),
                more=False, cursor=None, cut=False,
            ),
        )
        s3_store = InMemoryEvidence({(VAULT, "r3/top.md"): top}, {(VAULT, "r3/top.md"): s3_pages})
        res_s3 = check_entry(
            ApprovedEntry("s3-entry", PinnedNote(VAULT, "r3/top.md", top.location.checksum)),
            s3_store, self.scope,
        )
        self.assertEqual((res_s3.status, res_s3.reason),
                         (Eligibility.INDETERMINATE, "evidence_unavailable"))

        # S4: lazy Sequence of 1_000_000 links must never access beyond requested page.
        class GuardedMillionLinks(Sequence):
            def __init__(self, item):
                self._item = item
                self.max_index = -1

            def __len__(self):
                return 1_000_000

            def __getitem__(self, idx):
                if isinstance(idx, slice) or idx >= 4:
                    raise AssertionError(f"read beyond page_limit: {idx}")
                self.max_index = max(self.max_index, idx)
                return self._item

        lazy_seq = GuardedMillionLinks(make_link(VAULT, "r3/top.md", VAULT, "r3/gp.md", "cites"))
        s4_store = InMemoryEvidence(
            {(VAULT, "r3/top.md"): top, (VAULT, "r3/gp.md"): gp},
            {(VAULT, "r3/top.md"): lazy_seq},
        )
        res_s4 = check_entry(
            ApprovedEntry("s4-entry", PinnedNote(VAULT, "r3/top.md", top.location.checksum)),
            s4_store, self.scope, limits=TraversalLimits(page_limit=4, max_edge_visits=3),
        )
        self.assertEqual((res_s4.status, res_s4.evidence, res_s4.reason),
                         (Eligibility.INDETERMINATE, EvidenceState.PARTIAL, "traversal_limit"))
        self.assertLess(lazy_seq.max_index, 4)

        # S5: link outage must NOT mask an already confirmed bare retraction in Document.
        s5_store = InMemoryEvidence(
            {(VAULT, "r3/top.md"): top, (VAULT, "r3/gp.md"): replace(gp, superseded=(Superseded(1, ()),))},
            {
                (VAULT, "r3/top.md"): (make_link(VAULT, "r3/top.md", VAULT, "r3/gp.md", "cites"),),
                (VAULT, "r3/gp.md"): Unavailable("http_unavailable", "links"),
            },
        )
        res_s5 = check_entry(
            ApprovedEntry("s5-entry", PinnedNote(VAULT, "r3/top.md", top.location.checksum)),
            s5_store, self.scope,
        )
        self.assertEqual((res_s5.status, res_s5.reason, res_s5.reapproval_required),
                         (Eligibility.INVALIDATED, "support_superseded", True))

    def test_round4_regressions_doc_spans_asymmetry_checksums_nodes_cycles_overlaps(self):
        # B1: 2-line document claiming location.lines=(1, 1) and line_id="obs" where
        # authoritative resolver maps obs -> 2 (superseded) MUST NOT return eligible.
        bad_span_doc = make_doc(
            VAULT, "r4/two.md", "Line 1.\nLine 2.",
            lines=(1, 1), line_id="obs", superseded=(Superseded(2, ()),),
        )
        b1_store = InMemoryEvidence(
            {(VAULT, "r4/two.md"): bad_span_doc},
            line_ids={(VAULT, "r4/two.md"): {"obs": 2}},
        )
        res_b1 = check_entry(
            ApprovedEntry("r4-b1", PinnedNote(VAULT, "r4/two.md", bad_span_doc.location.checksum, line_id="obs")),
            b1_store, self.scope,
        )
        self.assertEqual((res_b1.status, res_b1.evidence, res_b1.reason),
                         (Eligibility.INDETERMINATE, EvidenceState.PARTIAL, "partial_evidence"))

        # Normal 2-line document with lines=(1, 2) and line_id=None: resolver maps
        # obs -> 2 and catches Superseded(2, ()) as target_superseded.
        valid_span_doc = make_doc(
            VAULT, "r4/two.md", "Line 1.\nLine 2.",
            lines=(1, 2), line_id=None, superseded=(Superseded(2, ()),),
        )
        res_b1_sup = check_entry(
            ApprovedEntry("r4-b1-sup", PinnedNote(VAULT, "r4/two.md", valid_span_doc.location.checksum, line_id="obs")),
            InMemoryEvidence({(VAULT, "r4/two.md"): valid_span_doc},
                             line_ids={(VAULT, "r4/two.md"): {"obs": 2}}),
            self.scope,
        )
        self.assertEqual((res_b1_sup.status, res_b1_sup.reason),
                         (Eligibility.INVALIDATED, "target_superseded"))

        # B2: asymmetric correction disclosed only on replacer C's incident link page
        # (while G's page is empty) must withhold the briefing.
        top = make_doc(VAULT, "r4/top.md", "Top.")
        g = make_doc(VAULT, "r4/g.md", "G.")
        c = make_doc(VAULT, "r4/c.md", "C.")
        base_docs = {(VAULT, "r4/top.md"): top, (VAULT, "r4/g.md"): g, (VAULT, "r4/c.md"): c}
        base_links = {
            (VAULT, "r4/top.md"): (
                make_link(VAULT, "r4/top.md", VAULT, "r4/g.md", "cites"),
                make_link(VAULT, "r4/top.md", VAULT, "r4/c.md", "cites"),
            ),
            (VAULT, "r4/g.md"): (),
            (VAULT, "r4/c.md"): (),
        }
        cap_b2 = capture_support(NoteRef(VAULT, "r4/top.md"), InMemoryEvidence(base_docs, base_links), self.scope)
        self.assertTrue(cap_b2.ok)
        b2_entry = ApprovedEntry(
            "r4-b2", cap_b2.target,
            support_pins=cap_b2.support_pins, support_edges=cap_b2.support_edges,
        )
        asym_links = dict(base_links)
        asym_links[(VAULT, "r4/c.md")] = (
            make_link(VAULT, "r4/c.md", VAULT, "r4/g.md", "supersedes"),
        )
        res_b2 = check_entry(b2_entry, InMemoryEvidence(base_docs, asym_links), self.scope)
        self.assertEqual((res_b2.status, res_b2.reason),
                         (Eligibility.INVALIDATED, "support_superseded"))

        # B3: contradictory endpoint checksums on replacement and dependency Locations fail closed.
        g_sup_c1 = replace(
            g, superseded=(Superseded(1, (Location(note="r4/c.md", vault=VAULT,
                                                   checksum=c.location.checksum),)),),
        )
        b3_docs_ok = {(VAULT, "r4/top.md"): top, (VAULT, "r4/g.md"): g_sup_c1, (VAULT, "r4/c.md"): c}
        b3_links = {(VAULT, "r4/top.md"): (make_link(VAULT, "r4/top.md", VAULT, "r4/g.md", "cites"),)}
        acc_b3 = (AcceptedReplacement(NoteRef(VAULT, "r4/g.md"), PinnedNote(VAULT, "r4/c.md", c.location.checksum)),)
        cap_b3 = capture_support(
            NoteRef(VAULT, "r4/top.md"), InMemoryEvidence(b3_docs_ok, b3_links),
            self.scope, accepted_replacements=acc_b3,
        )
        self.assertTrue(cap_b3.ok)
        b3_entry = ApprovedEntry(
            "r4-b3", cap_b3.target,
            support_pins=cap_b3.support_pins, support_edges=cap_b3.support_edges,
            accepted_replacements=acc_b3,
        )
        self.assertTrue(check_entry(b3_entry, InMemoryEvidence(b3_docs_ok, b3_links), self.scope).eligible)

        # Change G.superseded.by checksum to "sha256:other" while C still returns original checksum.
        b3_docs_bad = dict(b3_docs_ok)
        b3_docs_bad[(VAULT, "r4/g.md")] = replace(
            g, superseded=(Superseded(1, (Location(note="r4/c.md", vault=VAULT,
                                                   checksum="sha256:other"),)),),
        )
        res_b3_rep = check_entry(b3_entry, InMemoryEvidence(b3_docs_bad, b3_links), self.scope)
        self.assertEqual((res_b3_rep.status, res_b3_rep.evidence, res_b3_rep.reason),
                         (Eligibility.INDETERMINATE, EvidenceState.PARTIAL, "partial_evidence"))

        # Contradictory checksum on a dependency target Location fails closed too.
        dep_bad_links = {
            (VAULT, "r4/top.md"): (Link(
                kind="relation",
                source=Location(note="r4/top.md", vault=VAULT),
                target=Location(note="r4/g.md", vault=VAULT, checksum="sha256:stale"),
                depth=1, name="cites", actor="agent:synthetic",
            ),),
        }
        res_b3_dep = check_entry(
            ApprovedEntry("r4-b3-dep", PinnedNote(VAULT, "r4/top.md", top.location.checksum)),
            InMemoryEvidence({(VAULT, "r4/top.md"): top, (VAULT, "r4/g.md"): g}, dep_bad_links),
            self.scope,
        )
        self.assertEqual((res_b3_dep.status, res_b3_dep.evidence, res_b3_dep.reason),
                         (Eligibility.INDETERMINATE, EvidenceState.PARTIAL, "partial_evidence"))

        # S1: prefetching during line_id normalization MUST NOT exceed max_nodes=3.
        s1_docs = {(VAULT, "r4/top.md"): top, (VAULT, "r4/g.md"): g}
        s1_lids = {}
        s1_rep_links = []
        s1_acc = []
        for idx in range(10):
            rname = f"r4/rep_{idx}.md"
            rdoc = make_doc(VAULT, rname, f"Rep {idx}.")
            s1_docs[(VAULT, rname)] = rdoc
            s1_lids[(VAULT, rname)] = {f"id-{idx}": 1}
            s1_rep_links.append(make_link(
                VAULT, rname, VAULT, "r4/g.md", "supersedes", src_line_id=f"id-{idx}",
            ))
            s1_acc.append(AcceptedReplacement(
                NoteRef(VAULT, "r4/g.md"),
                PinnedNote(VAULT, rname, rdoc.location.checksum, line=1),
            ))
        s1_store = TrackingEvidence(
            s1_docs,
            {(VAULT, "r4/top.md"): (make_link(VAULT, "r4/top.md", VAULT, "r4/g.md", "cites"),),
             (VAULT, "r4/g.md"): tuple(s1_rep_links)},
            line_ids=s1_lids,
        )
        res_s1 = check_entry(
            ApprovedEntry("r4-s1", PinnedNote(VAULT, "r4/top.md", top.location.checksum),
                          accepted_replacements=tuple(s1_acc)),
            s1_store, self.scope,
            limits=TraversalLimits(max_nodes=3, max_calls=100, max_edge_visits=100),
        )
        self.assertEqual((res_s1.status, res_s1.evidence, res_s1.reason),
                         (Eligibility.INDETERMINATE, EvidenceState.PARTIAL, "node_limit"))
        distinct_reads = {(v, n) for op, v, n in s1_store.calls if op == "read"}
        self.assertLessEqual(len(distinct_reads), 3)
        self.assertEqual(res_s1.checked_nodes, len(distinct_reads))

        # S2: scope-aware cycle detection with memoization MUST be lexical-order independent.
        for a_name, b_name in (("r4/a_node.md", "r4/z_node.md"), ("r4/z_node.md", "r4/a_node.md")):
            with self.subTest(a_name=a_name, b_name=b_name):
                a_doc = make_doc(VAULT, a_name, "Line 1.\nLine 2.")
                b_doc = make_doc(VAULT, b_name, "Node B.")
                s2_store = InMemoryEvidence(
                    {(VAULT, "r4/top.md"): top, (VAULT, a_name): a_doc, (VAULT, b_name): b_doc},
                    {
                        (VAULT, "r4/top.md"): (
                            make_link(VAULT, "r4/top.md", VAULT, b_name, "cites"),
                            make_link(VAULT, "r4/top.md", VAULT, a_name, "cites", dst_lines=(1, 2)),
                        ),
                        (VAULT, b_name): (
                            make_link(VAULT, b_name, VAULT, a_name, "cites", dst_lines=(1, 1)),
                        ),
                        (VAULT, a_name): (
                            make_link(VAULT, a_name, VAULT, b_name, "cites", src_lines=(2, 2)),
                        ),
                    },
                )
                res_s2 = check_entry(
                    ApprovedEntry("r4-s2", PinnedNote(VAULT, "r4/top.md", top.location.checksum)),
                    s2_store, self.scope,
                )
                self.assertEqual((res_s2.status, res_s2.reason),
                                 (Eligibility.INVALIDATED, "support_cyclic"))

        # S3: overlapping AcceptedReplacements are order-independent.
        g2 = make_doc(
            VAULT, "r4/g2.md", "Line 1.\nLine 2.",
            superseded=(
                Superseded(1, (Location(note="r4/c.md", vault=VAULT),)),
                Superseded(2, (Location(note="r4/c.md", vault=VAULT),)),
            ),
        )
        s3_store = InMemoryEvidence(
            {(VAULT, "r4/top.md"): top, (VAULT, "r4/g2.md"): g2, (VAULT, "r4/c.md"): c},
            {(VAULT, "r4/top.md"): (make_link(VAULT, "r4/top.md", VAULT, "r4/g2.md", "cites"),)},
        )
        acc_whole = AcceptedReplacement(NoteRef(VAULT, "r4/g2.md"), PinnedNote(VAULT, "r4/c.md", c.location.checksum))
        acc_line1 = AcceptedReplacement(NoteRef(VAULT, "r4/g2.md", line=1), PinnedNote(VAULT, "r4/c.md", c.location.checksum))
        for order in ((acc_whole, acc_line1), (acc_line1, acc_whole)):
            with self.subTest(order=order):
                ent = ApprovedEntry(
                    "r4-s3", PinnedNote(VAULT, "r4/top.md", top.location.checksum),
                    accepted_replacements=order,
                )
                self.assertTrue(check_entry(ent, s3_store, self.scope).eligible)

        # S4: numeric-only approved replacement range (1..99) on a 1-line correction fails.
        g_sup_c_line1 = replace(
            g, superseded=(Superseded(1, (Location(note="r4/c.md", vault=VAULT, lines=(1, 1)),)),),
        )
        s4_store = InMemoryEvidence(
            {(VAULT, "r4/top.md"): top, (VAULT, "r4/g.md"): g_sup_c_line1, (VAULT, "r4/c.md"): c},
            {(VAULT, "r4/top.md"): (make_link(VAULT, "r4/top.md", VAULT, "r4/g.md", "cites"),)},
        )
        s4_entry = ApprovedEntry(
            "r4-s4",
            PinnedNote(VAULT, "r4/top.md", top.location.checksum),
            accepted_replacements=(
                AcceptedReplacement(
                    NoteRef(VAULT, "r4/g.md"),
                    PinnedNote(VAULT, "r4/c.md", c.location.checksum, line=1, end_line=99),
                ),
            ),
        )
        res_s4 = check_entry(s4_entry, s4_store, self.scope)
        self.assertEqual((res_s4.status, res_s4.reason),
                         (Eligibility.INVALIDATED, "support_changed"))

        # S5: malformed replacement metadata gives partial_evidence consistently for
        # capture_support AND for top-note check_entry (not confirmed supersession).
        mixed_loc = Location(note="r4/c.md", vault=VAULT, repo="sample/other")
        s5_parent_store = InMemoryEvidence(
            {(VAULT, "r4/top.md"): top,
             (VAULT, "r4/g.md"): replace(g, superseded=(Superseded(1, (mixed_loc,)),))},
            {(VAULT, "r4/top.md"): (make_link(VAULT, "r4/top.md", VAULT, "r4/g.md", "cites"),)},
        )
        cap_s5 = capture_support(NoteRef(VAULT, "r4/top.md"), s5_parent_store, self.scope)
        self.assertFalse(cap_s5.ok)
        self.assertEqual((cap_s5.status, cap_s5.evidence, cap_s5.reason),
                         (Eligibility.INDETERMINATE, EvidenceState.PARTIAL, "partial_evidence"))

        s5_top_store = InMemoryEvidence(
            {(VAULT, "r4/top.md"): replace(top, superseded=(Superseded(1, (mixed_loc,)),))},
        )
        res_s5_top = check_entry(
            ApprovedEntry("r4-s5-top", PinnedNote(VAULT, "r4/top.md", top.location.checksum)),
            s5_top_store, self.scope,
        )
        self.assertEqual((res_s5_top.status, res_s5_top.evidence, res_s5_top.reason),
                         (Eligibility.INDETERMINATE, EvidenceState.PARTIAL, "partial_evidence"))

    def test_status_outage_does_not_mask_local_revocation_or_expiry(self):
        # S5 regression: local revoked/expired checks precede shared read_status().
        outage_store = TrackingEvidence(
            {}, {}, status=Unavailable("http_unavailable", "status"),
        )
        e_rev = ApprovedEntry("e-rev", PinnedNote(VAULT, "a.md", "sha256:1"), revoked=True)
        e_exp = ApprovedEntry("e-exp", PinnedNote(VAULT, "b.md", "sha256:2"), expires_at=50)
        e_cur = ApprovedEntry("e-cur", PinnedNote(VAULT, "c.md", "sha256:3"), expires_at=200)
        report = check_entries((e_rev, e_exp, e_cur), outage_store, self.scope, now=100)
        self.assertEqual(report.eligible_ids, ())
        self.assertEqual((report.by_id("e-rev").status, report.by_id("e-rev").reason,
                          report.by_id("e-rev").reapproval_required),
                         (Eligibility.INVALIDATED, "review_revoked", True))
        self.assertEqual((report.by_id("e-exp").status, report.by_id("e-exp").reason,
                          report.by_id("e-exp").reapproval_required),
                         (Eligibility.INVALIDATED, "review_expired", True))
        self.assertEqual((report.by_id("e-cur").status, report.by_id("e-cur").evidence,
                          report.by_id("e-cur").reason, report.by_id("e-cur").reapproval_required),
                         (Eligibility.INDETERMINATE, EvidenceState.MISSING,
                          "evidence_unavailable", False))

    def test_depth_limit_is_order_independent_on_shared_dag_nodes(self):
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

        # N1 fix: explicitly test capture_support on a cyclic graph.
        cyc_store = InMemoryEvidence(
            {(VAULT, "c/x.md"): make_doc(VAULT, "c/x.md", "X"),
             (VAULT, "c/y.md"): make_doc(VAULT, "c/y.md", "Y")},
            {(VAULT, "c/x.md"): (make_link(VAULT, "c/x.md", VAULT, "c/y.md", "cites"),),
             (VAULT, "c/y.md"): (make_link(VAULT, "c/y.md", VAULT, "c/x.md", "cites"),)},
        )
        cap_cyc = capture_support(NoteRef(VAULT, "c/x.md"), cyc_store, self.scope)
        self.assertFalse(cap_cyc.ok)
        self.assertIs(cap_cyc.status, Eligibility.INVALIDATED)
        self.assertEqual(cap_cyc.reason, "support_cyclic")
        self.assertIsNone(cap_cyc.target)
        self.assertEqual(cap_cyc.support_pins, ())
        self.assertEqual(cap_cyc.support_edges, ())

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
            entry, repo_store,
            Scope(vaults=frozenset({VAULT}), repositories=frozenset({"sample/allowed"})),
        )
        self.assertEqual((res_out.status, res_out.reason),
                         (Eligibility.INVALIDATED, "out_of_scope"))
        res_in = check_entry(
            entry, repo_store,
            Scope(vaults=frozenset({VAULT}), repositories=frozenset({"sample/other"})),
        )
        self.assertEqual((res_in.status, res_in.evidence, res_in.reason),
                         (Eligibility.INDETERMINATE, EvidenceState.PARTIAL, "partial_evidence"))

    def test_partial_bounds_and_missing_data_are_distinguished_from_negative_results(self):
        a = make_doc(VAULT, "p/a.md", "A")
        b = make_doc(VAULT, "p/b.md", "B")
        c = make_doc(VAULT, "p/c.md", "C")
        d = make_doc(VAULT, "p/d.md", "D")
        entry_a = ApprovedEntry("e-a", PinnedNote(VAULT, "p/a.md", a.location.checksum))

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

        good_pages = (
            LinkPage(links=(), more=True, cursor="p1", cut=False),
            LinkPage(links=(l_ab,), more=False, cursor=None, cut=False),
        )
        ok_store = InMemoryEvidence({(VAULT, "p/a.md"): a, (VAULT, "p/b.md"): b},
                                    {(VAULT, "p/a.md"): good_pages})
        self.assertTrue(check_entry(entry_a, ok_store, self.scope).eligible)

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

        unavail_store = InMemoryEvidence(
            {(VAULT, "p/a.md"): a, (VAULT, "p/b.md"): RuntimeError(ERR_CANARY)},
            {(VAULT, "p/a.md"): (make_link(VAULT, "p/a.md", VAULT, "p/b.md", "cites"),)},
        )
        res_unavail = check_entry(entry_a, unavail_store, self.scope)
        self.assertEqual((res_unavail.status, res_unavail.evidence, res_unavail.reason),
                         (Eligibility.INDETERMINATE, EvidenceState.MISSING, "evidence_unavailable"))
        self.assertNotIn(ERR_CANARY, json.dumps(res_unavail.diagnostic()))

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

        wide_scope = Scope(vaults=frozenset({VAULT, OTHER_VAULT}))
        self.assertEqual(
            check_entries((e_top, e_ind), store, wide_scope).eligible_ids,
            ("e-top", "e-ind"),
        )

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
        base_store = InMemoryEvidence(base_docs, base_links)
        cap = capture_support(NoteRef(top_vault, top_note), base_store, scope)
        self.assertTrue(cap.ok)
        entry = entry_from_assignment_review(
            "handoff-7",
            ASSIGN_REVIEW,
            support_pins=cap.support_pins,
            support_edges=cap.support_edges,
        )

        base_check = check_entry(entry, base_store, scope, now=ASSIGN_NOW)
        self.assertTrue(base_check.eligible)
        released = prepare_assignment(
            task, ASSIGN_QUERY, vault=top_vault, document=ASSIGN_DOC,
            catalog=ASSIGN_CATALOG, review=ASSIGN_REVIEW, now=ASSIGN_NOW,
        )
        self.assertIn("memory_brief", dict(released.request.untrusted))

        # S6 regression: silent in-place ancestor edit (no supersession marker) and
        # deleted citation are both caught when review-time pins and edges are supplied.
        edited_docs = dict(base_docs)
        edited_docs[(top_vault, "notes/calibration.md")] = make_doc(
            top_vault, "notes/calibration.md", "Calibration: 48 units (silent edit).",
        )
        res_silent = check_entry(
            entry, InMemoryEvidence(edited_docs, base_links), scope, now=ASSIGN_NOW,
        )
        self.assertEqual((res_silent.status, res_silent.reason, res_silent.failure_depth),
                         (Eligibility.INVALIDATED, "support_changed", 2))

        dropped_links = dict(base_links)
        dropped_links[(top_vault, "notes/pool-analysis.md")] = ()
        res_dropped = check_entry(
            entry, InMemoryEvidence(base_docs, dropped_links), scope, now=ASSIGN_NOW,
        )
        self.assertEqual((res_dropped.status, res_dropped.reason),
                         (Eligibility.INVALIDATED, "support_changed"))

        retracted_docs = dict(base_docs)
        retracted_docs[(top_vault, "notes/calibration-v2.md")] = correction
        retracted_links = dict(base_links)
        retracted_links[(top_vault, "notes/calibration.md")] = (
            make_link(top_vault, "notes/calibration-v2.md",
                      top_vault, "notes/calibration.md", "corrects"),
        )
        unguarded = prepare_assignment(
            task, ASSIGN_QUERY, vault=top_vault, document=ASSIGN_DOC,
            catalog=ASSIGN_CATALOG, review=ASSIGN_REVIEW, now=ASSIGN_NOW,
        )
        self.assertIn("memory_brief", dict(unguarded.request.untrusted))

        retracted_store = InMemoryEvidence(retracted_docs, retracted_links)
        gated = check_entry(entry, retracted_store, scope, now=ASSIGN_NOW)
        self.assertFalse(gated.eligible)
        self.assertEqual(gated.reason, "support_superseded")
        self.assertEqual(gated.reapproval_reason, "support_replaced_or_retracted")
        self.assertEqual(gated.failure_depth, 2)

        accepted = (
            AcceptedReplacement(
                superseded=NoteRef(top_vault, "notes/calibration.md"),
                replacement=PinnedNote(
                    top_vault, "notes/calibration-v2.md", correction.location.checksum,
                ),
            ),
        )
        cap_reapproved = capture_support(
            NoteRef(top_vault, top_note), retracted_store, scope,
            accepted_replacements=accepted,
        )
        self.assertTrue(cap_reapproved.ok)
        reapproved = entry_from_assignment_review(
            "handoff-7",
            ASSIGN_REVIEW,
            support_pins=cap_reapproved.support_pins,
            support_edges=cap_reapproved.support_edges,
            accepted_replacements=accepted,
        )
        restored = check_entry(reapproved, retracted_store, scope, now=ASSIGN_NOW)
        self.assertTrue(restored.eligible)

    def test_loopback_hosted_client_end_to_end(self):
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
                e_top = ApprovedEntry(
                    "top", cap_top.target,
                    support_pins=cap_top.support_pins, support_edges=cap_top.support_edges,
                )
                e_ind = ApprovedEntry(
                    "ind", cap_ind.target,
                    support_pins=cap_ind.support_pins, support_edges=cap_ind.support_edges,
                )

                rep1 = check_entries((e_top, e_ind), evidence, scope)
                self.assertEqual(rep1.eligible_ids, ("top", "ind"))

                state["corrected"] = True
                rep2 = check_entries((e_top, e_ind), evidence, scope)
                self.assertEqual(rep2.eligible_ids, ("ind",))
                self.assertEqual(rep2.by_id("top").reason, "support_superseded")
                self.assertEqual(rep2.by_id("top").failure_depth, 2)

                corr_checksum = server.memory.location("notes/corr.md")["checksum"]
                accepted = (
                    AcceptedReplacement(
                        NoteRef(FIXTURE_VAULT, "notes/gp.md"),
                        PinnedNote(FIXTURE_VAULT, "notes/corr.md", corr_checksum),
                    ),
                )
                cap_reapproved = capture_support(
                    NoteRef(FIXTURE_VAULT, "briefs/top.md"), evidence, scope,
                    accepted_replacements=accepted,
                )
                self.assertTrue(cap_reapproved.ok)
                e_top_reapproved = ApprovedEntry(
                    "top",
                    cap_reapproved.target,
                    support_pins=cap_reapproved.support_pins,
                    support_edges=cap_reapproved.support_edges,
                    accepted_replacements=accepted,
                )
                rep3 = check_entries((e_top_reapproved, e_ind), evidence, scope)
                self.assertEqual(rep3.eligible_ids, ("top", "ind"))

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
            NoteRef(VAULT, "a.md", line=5, end_line=3)
        with self.assertRaises(ValueError):
            NoteRef(VAULT, "a.md", end_line=3)
        with self.assertRaises(ValueError):
            PinnedNote(VAULT, "a.md", "bad checksum with space")
        with self.assertRaises(ValueError):
            AcceptedReplacement(NoteRef(VAULT, "a.md"), PinnedNote(VAULT, "a.md", "sha256:1"))

        # Finding 9 regression: entry_id rejects paths, vaults, checksums, identities, hex digests.
        for bad_eid in ("bad id", "private/top-secret.md", "team/sample",
                        "sha256:abcdef", "agent:worker-a", "a" * 64, "note.md"):
            with self.subTest(entry_id=bad_eid), self.assertRaises(ValueError):
                ApprovedEntry(bad_eid, PinnedNote(VAULT, "a.md", "sha256:1"))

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
            ApprovedEntry(
                "ok",
                PinnedNote(VAULT, "a.md", "sha256:1"),
                accepted_replacements=(
                    AcceptedReplacement(
                        NoteRef(VAULT, "c.md"),
                        PinnedNote(VAULT, "b.md", "sha256:2"),
                    ),
                    AcceptedReplacement(
                        NoteRef(VAULT, "c.md"),
                        PinnedNote(VAULT, "b.md", "sha256:2"),
                    ),
                ),
            )
        with self.assertRaises(ValueError):
            SupportEdge("not-a-ref", NoteRef(VAULT, "a.md"))
        with self.assertRaises(ValueError):
            Scope(vaults=[VAULT])
        with self.assertRaises(ValueError):
            Scope(vaults=frozenset({VAULT}), note_prefixes=())
        with self.assertRaises(ValueError):
            TraversalLimits(max_depth=-1)
        with self.assertRaises(ValueError):
            TraversalLimits(max_nodes=0)
        with self.assertRaises(ValueError):
            TraversalLimits(max_edge_visits=0)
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
