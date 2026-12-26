"""Offline integration tests using an isolated home and the existing exporter."""
import json
import os
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from integrations.exograph.audit_export import opaque
from integrations.exograph.brief_candidates import Review, Scope, propose
from integrations.exograph.brief_candidates.__main__ import ACCESS, FIX, LIMIT, REVISION, example
from integrations.exograph.reconciliation.reader import located, locator, record_id
from integrations.exograph.worker_write.record import build, sha256


class BriefCandidates(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        home = patch.dict(os.environ, HOME=folder.name)
        home.start()
        self.addCleanup(home.stop)
        self.path, self.args = example(Path(folder.name))
        self.bundle = json.loads(self.path.read_text())
        self.project = self.bundle[ACCESS.project]
        self.row = self.project["audit"][0]
        self.action = self.row["actions"][0]
        self.saved, = self.args["records"]
        self.name, = self.args["support"]
        self.facts = self.args["support"][self.name]
        self.context = self.facts.context

    def result(self, **changes):
        result, = propose(self.path, **dict(self.args, **changes))
        self.assertEqual(result.permissions, ())
        if result.status in ("unknown", "withheld"):
            self.assertIsNone(result.preview)
            self.assertIsNone(result.digest)
        return result

    def edited(self):
        self.path.write_text(json.dumps(self.bundle))
        return self.result()

    def approve(self):
        pending = self.result()
        self.assertEqual(pending.status, "pending")
        review = Review("reviewer", "approve", pending.digest)
        self.args["decisions"][self.name] = review
        self.assertEqual(self.result().status, "approved")
        return review

    def test_verified_fix_needs_separate_review(self):
        original = self.path.read_bytes()
        self.approve()
        result = self.result()
        preview = json.loads(result.preview)
        self.assertEqual(sha256(preview), result.digest)
        self.assertEqual(preview["content"]["finding"], FIX)
        self.assertEqual(preview["scope"], dict(requires=["batch-export"], expires=20,
                                                capability="streaming", issue=None))
        self.assertEqual(preview["revision"], REVISION)
        self.assertEqual(preview["handoff"], locator(self.saved))
        self.assertEqual(preview["evidence"], self.name)
        self.assertEqual(preview["assessment"], self.row["id"])
        self.assertNotIn(FIX, repr(result))
        self.assertEqual(original, self.path.read_bytes())

    def test_constraint_stays_in_one_project(self):
        self.path, self.args = example(self.path.parent, constraint=True)
        self.approve()
        preview = json.loads(self.result().preview)
        self.assertEqual(preview["content"]["finding"], LIMIT)
        self.assertIsNone(preview["scope"]["capability"])
        self.assertEqual(preview["repository"], ACCESS.repository)
        for change in (dict(project="p2"), dict(repository="other/export"),
                       dict(repository="*"), dict(vault="other"), dict(server="other")):
            with self.subTest(change=change):
                self.assertIsNone(self.result(access=replace(ACCESS, **change)).preview)

    def test_approval_bound_to_each_scope_field(self):
        narrow = Scope(("batch-export", "nested"), 20, issue="12")
        self.args["rules"]["buffer"] = narrow
        self.approve()
        for change in (dict(issue=None), dict(issue=None, capability="streaming"),
                       dict(issue="13"), dict(requires=("batch-export",)), dict(expires=30)):
            with self.subTest(change=change):
                result = self.result(rules={"buffer": replace(narrow, **change)})
                self.assertEqual((result.status, result.reason), ("pending", "review_mismatch"))
        for change in (dict(issue="*"), dict(capability="streaming"), dict(requires=()),
                       dict(issue=None, capability="*"), dict(expires=True),
                       dict(requires=("batch-export", "batch-export"))):
            invalid = replace(narrow, **change)
            self.assertIs(invalid.valid(), False)
            self.assertEqual(self.result(rules={"buffer": invalid}).status, "withheld")
        self.assertEqual(self.result(now=20).status, "withheld")

    def test_invalid_or_withdrawn_decision(self):
        review = self.approve()
        for change in (dict(reviewer=self.context.actor), dict(reviewer="outsider"),
                       dict(decision="reject"), dict(decision="maybe"),
                       dict(digest=None), dict(digest=40), dict(digest="missing")):
            self.assertEqual(self.result(decisions={self.name: replace(review, **change)}).status,
                             "withheld")
        self.assertEqual(self.result(decisions={}).status, "pending")

    def test_changed_action_invalidates_review(self):
        self.approve()
        self.action["id"] = "another-edit"
        self.assertEqual(self.edited().reason, "review_mismatch")

    def test_changed_note_same_locator(self):
        self.approve()
        note = dict(self.saved.candidate, finding="Use a different buffer.")
        new = located(build(note, sha256(note)), ACCESS.server)
        self.assertEqual(locator(new), locator(self.saved))
        self.assertEqual(self.result(records=(new,)).reason, "evidence_changed")
        rebound = replace(self.facts, at_use=sha256(asdict(new)))
        self.assertEqual(self.result(records=(new,), support={self.name: rebound}).reason,
                         "review_mismatch")

    def test_policy_rechecks_resolved_sources_and_revision(self):
        self.approve()
        source = self.context.sources["event:check"]
        for change in (dict(digest="b" * 64), dict(shared=False), dict(conversation=True)):
            context = replace(self.context, sources={"event:check": replace(source, **change)})
            self.assertEqual(self.result(support={self.name: replace(self.facts, context=context)})
                             .reason, "policy")
        moved = replace(self.context, revision="cd" * 20)
        self.assertEqual(self.result(support={self.name: replace(self.facts, context=moved)})
                         .reason, "policy")
        missing = replace(self.context, sources={})
        self.assertEqual(self.result(support={self.name: replace(self.facts, context=missing)})
                         .status, "unknown")

    def test_current_history_can_veto_an_approval(self):
        self.approve()
        for changes in (dict(finding="Buffering all rows is fine."),
                        dict(topic="correction", disagrees_with=[record_id(self.saved)])):
            note = dict(self.saved.candidate, attempt="third", **changes)
            other = located(build(note, sha256(note)), ACCESS.server)
            self.assertEqual(self.result(records=(self.saved, other)).status, "withheld")
            unresolved = replace(self.facts, context=replace(self.context, sources={}))
            result = self.result(records=(self.saved, other), support={self.name: unresolved})
            self.assertEqual((result.status, result.reason), ("withheld", "disputed"))

    def test_missing_citation_does_not_mask_policy_rejection(self):
        first, = self.saved.candidate["citations"]
        extra = dict(first, source="event:missing", origin="check-2")
        private = replace(self.context.sources["event:check"], shared=False)
        for changes, context in (
                (dict(citations=[first, extra]), replace(self.context, sources={"event:check": private})),
                ({}, replace(self.context, sources={}, revision="cd" * 20)),
                (dict(revision="branch"), replace(self.context, sources={}, revision="branch")),
                (dict(kind="hypothesis", uncertainty="Untested."), replace(self.context, sources={}))):
            with self.subTest(changes=changes):
                note = dict(self.saved.candidate, **changes)
                saved = located(build(note, sha256(note)), ACCESS.server)
                facts = replace(self.facts, context=context, at_use=sha256(asdict(saved)))
                result = self.result(records=(saved,), support={self.name: facts})
                self.assertEqual((result.status, result.reason), ("withheld", "policy"))

    def test_malformed_support_or_review_is_local_to_its_handoff(self):
        note = dict(self.saved.candidate, topic="order", attempt="third")
        other = located(build(note, sha256(note)), ACCESS.server)
        name = opaque(ACCESS.project, locator(other))
        self.project["audit"].append(dict(self.row, id="other", evidence=name,
                                          actions=[dict(self.action, id="other-edit")]))
        self.path.write_text(json.dumps(self.bundle))
        self.args["records"] = (self.saved, other)
        facts = replace(self.facts, at_use=sha256(asdict(other)),
                        context=replace(self.context, attempt="third"))
        for bad in ({}, replace(facts, context={})):
            self.args["support"][name] = bad
            results = propose(self.path, **self.args)
            self.assertCountEqual([r.status for r in results], ["pending", "unknown"])
        self.args["support"][name] = facts
        self.args["rules"]["order"] = Scope(("batch-export",), 20)
        self.args["decisions"][name] = Review(["reviewer"], "approve", "0" * 64)
        results = propose(self.path, **self.args)
        self.assertCountEqual([r.reason for r in results], ["review_required", "invalid_review"])

    def test_known_controls_and_unknown_support(self):
        self.approve()
        for change in (dict(control=True), dict(current=False), dict(conflicted=True)):
            self.assertEqual(self.result(support={self.name: replace(self.facts, **change)})
                             .status, "withheld")
        for change in (dict(control=None), dict(current=None), dict(conflicted=None),
                       dict(at_use="malformed"), dict(at_use=123)):
            self.assertEqual(self.result(support={self.name: replace(self.facts, **change)})
                             .status, "unknown")
        for change in (dict(records=None), dict(support={}), dict(rules={}), dict(decisions=None)):
            self.assertEqual(self.result(**change).status, "unknown")

    def test_denied_and_fixture_skip_file_access(self):
        with patch("builtins.open", side_effect=AssertionError):
            self.assertEqual(self.result(access="invalid").status, "unknown")
            self.assertEqual(self.result(access=replace(ACCESS, repository="*")).status, "withheld")
            self.assertEqual(self.result(access=replace(ACCESS, repository="*"), records=None)
                             .reason, "invalid_repository")
            for change, reason in ((dict(authorized=False), "denied"),
                                   (dict(authorized=None), "access_unknown"),
                                   (dict(authorized="yes"), "access_unknown"),
                                   (dict(project="p0"), "fixture")):
                self.assertEqual(self.result(access=replace(ACCESS, **change)).reason, reason)

    def test_another_project_in_the_file_cannot_supply_verification(self):
        self.bundle["p2"] = self.project
        self.bundle["p1"] = dict(events=[])
        self.assertEqual(self.edited().status, "unknown")

    def test_unassessed_snapshot_can_establish_exclusion_but_never_approval(self):
        self.approve()
        del self.project["audit"]
        prior = dict(issue=opaque(ACCESS.project, "7"), attempt="first", minute=0)
        self.project["events"].append(dict(prior, id="start", kind="started"))
        self.project["memory"].extend([
            dict(prior, id="assign", kind="assigned", worker=self.row["writer"],
                 memory="on", task="fix", model="sample", size="small", risk="low"),
            dict(prior, id="write", kind="wrote", record="note", evidence=self.name)])
        self.project["memory"][1]["evidence"].insert(0, "unknown-writer")
        self.assertEqual(self.edited().reason, "verification_missing")
        control = replace(self.facts, control=True)
        result = self.result(support={self.name: control})
        self.assertEqual((result.status, result.reason), ("withheld", "ineligible_support"))
        self.project["events"].append(dict(id="reopen", kind="reopened", minute=9,
                                           issue=prior["issue"]))
        self.assertEqual(self.edited().reason, "reopened")

    def test_post_cutoff_reopen_cannot_be_hidden(self):
        self.approve()
        self.project["events"].append(dict(id="reopen", kind="reopened", minute=11,
                                           issue=self.row["issue"]))
        self.assertEqual(self.edited().status, "unknown")
        self.assertEqual(self.result(now=11).reason, "reopened")

    def test_reopen_source_or_accepted_issue(self):
        self.approve()
        for issue in ("7", "8"):
            self.project["events"].append(dict(id="reopen", kind="reopened", minute=10,
                                               issue=opaque(ACCESS.project, issue)))
            self.assertEqual(self.edited().reason, "reopened")
            self.project["events"].pop()

    def test_missing_check_is_not_a_negative_or_a_self_check(self):
        self.approve()
        self.action["check"]["retained"] = False
        self.assertEqual(self.edited().reason, "not_verified")
        self.action["check"].update(retained=True, by=self.row["writer"])
        self.assertEqual(self.edited().status, "unknown")
        del self.action["check"]
        self.assertEqual(self.edited().status, "unknown")
        self.row["actions"] = []
        self.assertEqual(self.edited().reason, "not_verified")
        del self.row["actions"]
        self.assertEqual(self.edited().status, "unknown")

    def test_supersession_checks_even_after_approval(self):
        self.approve()
        del self.action["superseded"]
        self.assertEqual(self.edited().reason, "currency_missing")
        self.action["superseded"] = dict(minute=2, correction="new")
        self.assertEqual(self.edited().reason, "superseded")

    def test_rejects_unlinked_missing_and_ambiguous_proof(self):
        self.approve()
        self.row["writer"] = "other"
        self.assertEqual(self.edited().reason, "evidence_changed")
        self.row["writer"] = opaque(ACCESS.project, self.context.actor)
        self.project["events"].pop()
        self.assertEqual(self.edited().status, "unknown")
        self.path.write_text('{"p1": {}, "p1": {}}')
        self.assertEqual(self.result().status, "unknown")
        self.path.unlink()
        self.assertEqual(self.result().status, "unknown")
